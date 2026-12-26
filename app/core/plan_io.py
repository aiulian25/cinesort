"""Portable review plans.

A review that lives in one browser cannot be checked by anybody else. This
is the same decisions written down as a document: what CineSort proposes to
do, in a form you can read, keep, send to the machine that actually holds the
media, or hand to someone before anything is touched.

Portable means two specific things, and both of them are about not trusting
the document:

  * **Paths are relative to named roots.** A plan made against `/mnt/media`
    imports against `/Volumes/media` or `/srv/tv` without any row changing
    identity, because a row is identified by where it sits inside its root,
    not by a string that only means something on one machine. The absolute
    roots the exporter happened to use travel along as a HINT and are never
    used as paths.
  * **The fingerprint is portable too.** `renamer.describe_path` pins a file
    with inode and device, which is right for undo on one machine and
    meaningless on another. A plan records size, kind and mtime — what
    survives a copy to another host — so "is this still the file the plan was
    made about" is a question the importer can actually answer.

What a plan may NOT carry: an absolute path to act on, a consent flag, or a
command. Replacing an existing file is a decision made in front of the person
who owns it, in the session that does it; a document that could arrive by
email cannot grant it.
"""

import json
import re
import stat
import time
from pathlib import Path, PurePosixPath
from typing import Optional

from app import __version__
from app.core import decision

PLAN_FORMAT = "cinesort-plan"
PLAN_VERSION = 1

MAX_PLAN_BYTES = 32 << 20
MAX_ROWS = 10000
MAX_TEXT = 4096

# Fields a row may carry about its match. Everything outside this is dropped
# on export and ignored on import — including `replace_existing`, which is a
# consent a document is not allowed to give.
ROW_MATCH_FIELDS = frozenset({
    "matched", "score", "metadata", "naming", "manual", "reason",
})
SETTING_FIELDS = frozenset({"template", "action", "datasource"})

SOURCE_ROOT = "source"
DESTINATION_ROOT = "destination"


class PlanError(ValueError):
    """The document is not a plan this build can use."""


# ── portable identity ────────────────────────────────────────────────────

def portable_identity(path: Path) -> Optional[dict]:
    """What survives being carried to another machine, or None when absent.

    Deliberately NOT inode or device: they pin an object on one filesystem,
    which is what undo needs and exactly what a portable plan cannot use.
    """
    try:
        st = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        kind = "symlink"
    elif stat.S_ISDIR(st.st_mode):
        kind = "dir"
    else:
        kind = "file"
    return {"kind": kind, "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def identity_matches(recorded: Optional[dict], current: Optional[dict]) -> bool:
    """Compares only the keys the record carries, so a plan from an older or
    newer build is judged on what it knows rather than refused."""
    if not recorded or not current:
        return False
    return all(current.get(key) == value for key, value in recorded.items())


# ── relative paths ───────────────────────────────────────────────────────

def relative_to_root(path: Path, root: Path) -> Optional[str]:
    """`path` as a POSIX path under `root`, or None when it is not under it.

    POSIX separators regardless of host, because the document is read
    somewhere else.
    """
    try:
        return PurePosixPath(path.resolve().relative_to(root.resolve())).as_posix()
    except (ValueError, OSError):
        return None


def resolve_under(root: Path, relative: str) -> Optional[Path]:
    """`relative` joined onto `root`, or None when it escapes.

    The relative path comes out of a document. "../.." is a path, and
    checking after joining is the only way to be sure what was joined.
    """
    if not isinstance(relative, str) or not relative.strip():
        return None
    candidate = PurePosixPath(relative)
    if candidate.is_absolute() or any(part == ".." for part in candidate.parts):
        return None
    try:
        root = root.resolve()
        joined = (root / Path(*candidate.parts)).resolve()
    except OSError:
        return None
    return joined if joined == root or root in joined.parents else None


# ── export ───────────────────────────────────────────────────────────────

def _trim(value, limit: int = MAX_TEXT):
    return value[:limit] if isinstance(value, str) else value


def build_plan(files: list, matches: list, settings: dict,
               source_root: Path, destination_root: Optional[Path]) -> dict:
    """The document for this review. Rows outside the roots are left out and
    counted — a plan that silently dropped them would be a lie about what it
    covers."""
    matches = list(matches) + [None] * (len(files) - len(matches))
    rows, skipped = [], []

    for entry, match in zip(files, matches):
        path = Path(entry.get("path") or "")
        relative = relative_to_root(path, source_root)
        if relative is None:
            skipped.append(entry.get("filename") or str(path))
            continue

        row = {
            "source": relative,
            "filename": entry.get("filename") or path.name,
            "identity": portable_identity(path),
        }
        if match and match.get("matched"):
            destination = Path(match.get("new_path") or "")
            target_root = destination_root or path.parent
            row["destination"] = relative_to_root(destination, target_root)
            row.update({key: _trim(match.get(key)) for key in ROW_MATCH_FIELDS
                        if match.get(key) is not None})
        rows.append(row)

    if not rows:
        raise PlanError("None of these files are inside the source root.")
    if len(rows) > MAX_ROWS:
        raise PlanError(f"A plan holds at most {MAX_ROWS} rows.")

    return {
        "format": PLAN_FORMAT,
        "version": PLAN_VERSION,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "app_version": __version__,
        # Where this was made. A HINT for whoever imports it, never a path
        # the importer uses: the whole point is that the media is somewhere
        # else by then.
        "roots": {
            SOURCE_ROOT: str(source_root),
            DESTINATION_ROOT: str(destination_root) if destination_root else None,
        },
        "settings": {key: _trim(settings.get(key)) for key in SETTING_FIELDS
                     if settings.get(key) is not None},
        "counts": {"rows": len(rows),
                   "matched": sum(1 for row in rows if row.get("matched"))},
        "skipped": skipped,
        "rows": rows,
    }


# ── import ───────────────────────────────────────────────────────────────

def parse_plan(text: str) -> dict:
    """A document, checked to be one. Raises PlanError with a reason."""
    if len(text.encode("utf-8", "ignore")) > MAX_PLAN_BYTES:
        raise PlanError("That file is too large to be a plan.")
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise PlanError(f"That is not a readable JSON document ({exc}).") from exc
    if not isinstance(document, dict):
        raise PlanError("A plan is a JSON object.")
    if document.get("format") != PLAN_FORMAT:
        raise PlanError("That file is not a CineSort plan.")
    if document.get("version") != PLAN_VERSION:
        raise PlanError(
            f"That plan is version {document.get('version')}; this build reads "
            f"version {PLAN_VERSION}.")
    rows = document.get("rows")
    if not isinstance(rows, list) or not rows:
        raise PlanError("That plan has no rows.")
    if len(rows) > MAX_ROWS:
        raise PlanError(f"A plan holds at most {MAX_ROWS} rows.")
    return document


HELD_OUTSIDE = ("This row points outside the folder you mapped it to, so it was "
                "not loaded.")
HELD_MISSING = "No file at this path under the source folder you chose."
HELD_CHANGED = ("This file is not the one the plan was made about — match it "
                "again before renaming it.")


def resolve_plan(document: dict, source_root: Path,
                 destination_root: Optional[Path]) -> dict:
    """Place a plan's rows onto THIS machine's paths.

    Returns rows in the review's own shape, each already judged: a row whose
    file is missing, changed, or outside the chosen roots comes back held,
    which is the only state in which a plan from elsewhere may arrive.
    """
    resolved, held, refused = [], 0, 0

    for row in document.get("rows", []):
        if not isinstance(row, dict):
            refused += 1
            continue
        path = resolve_under(source_root, row.get("source"))
        if path is None:
            refused += 1
            continue

        current = portable_identity(path)
        if current is None:
            state, reason = "missing", HELD_MISSING
        elif not identity_matches(row.get("identity"), current):
            state, reason = "changed", HELD_CHANGED
        else:
            state, reason = "ok", None

        destination = None
        if row.get("destination") and destination_root is not None:
            destination = resolve_under(destination_root, row["destination"])
            if destination is None:
                state, reason = "outside", HELD_OUTSIDE

        entry = {"path": str(path), "filename": row.get("filename") or path.name,
                 "state": state}
        match = None
        if row.get("matched"):
            match = {key: row.get(key) for key in ROW_MATCH_FIELDS
                     if row.get(key) is not None}
            match["original"] = str(path)
            match["matched"] = True
            if destination is not None:
                match["new_path"] = str(destination)
                match["new_name"] = destination.name
            # Never carried over from a document: consent to replace a file,
            # and any claim that a row is fine. Both are decided here.
            match.pop("replace_existing", None)
            # A document proposes; it cannot approve. Every imported row is a
            # suggestion until someone here chooses it, whatever score the
            # document gave it.
            match["decision"] = decision.REVIEW
            match["reason_codes"] = [decision.IMPORTED_PLAN]
            match["decision_reason"] = decision.SENTENCES[decision.IMPORTED_PLAN]
            if state != "ok":
                match["stale"] = True
                match["plan_error"] = reason
        if state != "ok":
            held += 1
        resolved.append((entry, match))

    if not resolved:
        raise PlanError("None of that plan's rows could be placed under the "
                        "folder you chose.")

    return {
        "files": [entry for entry, _ in resolved],
        "matches": [match for _, match in resolved],
        "settings": {key: value for key, value in (document.get("settings") or {}).items()
                     if key in SETTING_FIELDS},
        "roots": document.get("roots") or {},
        "created_at": document.get("created_at"),
        "app_version": document.get("app_version"),
        "held": held,
        "refused": refused,
    }
