"""Saved review sessions.

A review is the expensive part: a scan, a match, then every manual
correction, remap, rename-by-hand and selection decision a person made over
it. All of that lived in three arrays in the page, so closing the tab threw
it away — preferences and completed history survived, the work in progress
did not.

A session is a named snapshot of that work, stored server-side so the
desktop app and a browser on another machine see the same list, beside the
other state CineSort owns.

What it is NOT: a queue, a schedule, or anything that acts. Loading one fills
the review and stops. The rows come back exactly as they were saved, and
whether they can still be executed is decided by looking at the disk again
(main.py revalidates every path on load) — never by trusting the snapshot.

Bounds exist because this is a browser-supplied document written to a file
the server owns: a cap on sessions, on files per session, on the name, and
on the stored size. The fields are an allow-list — a session carries scan
rows and match results, and nothing here will persist anything else, which
is also why no API key can end up in one.
"""

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

from app.core import corrections
from app.core.config import config_file, write_private

SESSION_VERSION = 1

# One person's unfinished work, not an archive. Oldest is evicted past this.
MAX_SESSIONS = 20
MAX_FILES = 5000
MAX_NAME = 60
# A 5000-row session with match metadata is a few MB; past this something is
# wrong with the caller, not with the user's library.
MAX_SESSION_BYTES = 32 << 20

# The only keys a stored row may carry. Anything else a client sends is
# dropped rather than written — the store holds review state, and an
# allow-list is what keeps that true as the payload shape grows.
FILE_FIELDS = frozenset({
    "path", "filename", "size", "file_version", "media_type", "clean_name", "season", "episode",
    "episode_end", "absolute", "date", "special", "year", "group", "source",
    "video_format", "codec", "audio", "edition", "part",
    "artist", "album", "track", "title", "tags", "filename_evidence",
    "tag_conflicts",
    # Detection evidence kept beside the search name; a review saved before
    # these existed simply has none of them.
    "episode_title", "year_source", "title_candidates",
    "provider_ids", "provider_id_source", "provider_id_conflict",
    "provider_id_conflict_source",
    # What the file WAS when the review was saved (renamer.describe_path).
    # Without it a resumed row cannot tell a file that changed from one that
    # did not, which is half of what resuming has to answer.
    "identity",
})
MATCH_FIELDS = frozenset({
    "original", "filename", "matched", "score", "score_detail", "metadata", "show_context",
    "new_path", "new_name", "preview", "naming", "reason", "manual", "stale",
    "plan_error", "execution_error", "fixed_path", "imported_path", "needs_review",
    "conflict", "selected_show_id", "selected_show_source",
    # Whether a row may be renamed without a person, why not, and whether a
    # person has since approved it — a resumed review must not forget any of
    # the three, or a held suggestion comes back looking ready.
    "decision", "reason_codes", "approved", "runner_up", "title_evidence", "show_evidence",
    "corrected", "decision_reason", "unique", "is_subtitle", "companion", "pinned", "score_basis",
})
SETTING_FIELDS = frozenset({"template", "action", "destination", "subfolders",
                            "include_extras", "write_sidecars", "datasource"})

_NAME_SAFE = re.compile(r"[^\w .,'()\[\]-]", re.UNICODE)
_ID_SAFE = re.compile(r"\A[0-9a-f]{16}\Z")

# One process writes these; a save reads the directory to enforce the quota
# and then writes, and two savers interleaving there would evict the wrong
# file.
_lock = threading.Lock()


class SessionError(ValueError):
    """The session cannot be stored as given."""


def sessions_dir() -> Path:
    return config_file().parent / "sessions"


def clean_name(name) -> str:
    """A name a person typed, reduced to something safe to show and store.

    Not used as a filename — the id is — so this only has to be readable and
    bounded. Control characters and markup are out because this string goes
    straight back into a list in the page.
    """
    if not isinstance(name, str):
        raise SessionError("A session needs a name.")
    cleaned = _NAME_SAFE.sub(" ", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:MAX_NAME]
    if not cleaned:
        raise SessionError("A session needs a name.")
    return cleaned


def _pick(row, allowed: frozenset) -> dict:
    return {key: value for key, value in row.items()
            if key in allowed and value is not None} if isinstance(row, dict) else {}


def _clean_payload(raw: dict) -> dict:
    """The review state, reduced to the fields a session may hold."""
    files = raw.get("files")
    if not isinstance(files, list) or not files:
        raise SessionError("There is nothing to save — scan some files first.")
    if len(files) > MAX_FILES:
        raise SessionError(f"A session holds at most {MAX_FILES} files.")

    cleaned_files = []
    for row in files:
        entry = _pick(row, FILE_FIELDS)
        if not entry.get("path"):
            raise SessionError("Every file in a session needs a path.")
        # A person's episode choice for this file. Kept in its bounded shape,
        # or not at all: it is replayed into a match when the review resumes.
        correction = corrections.clean(row.get("correction")) if isinstance(row, dict) else None
        if correction:
            entry["correction"] = correction
        cleaned_files.append(entry)

    matches = raw.get("matches")
    matches = matches if isinstance(matches, list) else []
    if len(matches) > len(cleaned_files):
        raise SessionError("More matches than files.")
    # Index-aligned with `files`, with None for a row that was never matched;
    # padded so the two lists always answer for the same rows.
    cleaned_matches = [(_pick(row, MATCH_FIELDS) or None) if row else None
                       for row in matches]
    cleaned_matches += [None] * (len(cleaned_files) - len(cleaned_matches))

    paths = {entry["path"] for entry in cleaned_files}
    selected = [p for p in (raw.get("selected") or []) if isinstance(p, str) and p in paths]

    return {
        "files": cleaned_files,
        "matches": cleaned_matches,
        # Paths, not indices: an index means nothing once a row is removed,
        # and the selection is the decision most worth not corrupting.
        "selected": selected,
        "settings": _pick(raw.get("settings") or {}, SETTING_FIELDS),
    }


def save_session(raw: dict) -> dict:
    """Store a snapshot. Returns its summary.

    A name that already exists is REPLACED rather than duplicated: "save
    again under the same name" is what a person means by saving twice.
    """
    if not isinstance(raw, dict):
        raise SessionError("A session must be an object.")
    name = clean_name(raw.get("name"))
    payload = _clean_payload(raw)

    with _lock:
        existing = {record["name"]: record for record in _read_all()}
        previous = existing.get(name)
        session_id = previous["id"] if previous else secrets.token_hex(8)

        record = {
            "version": SESSION_VERSION,
            "id": session_id,
            "name": name,
            "saved_at": time.time(),
            "counts": {
                "files": len(payload["files"]),
                "matched": sum(1 for m in payload["matches"] if m and m.get("matched")),
                "selected": len(payload["selected"]),
            },
            **payload,
        }
        text = json.dumps(record, indent=2)
        if len(text.encode("utf-8")) > MAX_SESSION_BYTES:
            raise SessionError("This review is too large to save.")

        directory = sessions_dir()
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        write_private(directory / f"{session_id}.json", text)
        _evict_oldest(existing, keep=session_id)
        return summary(record)


def summary(record: dict) -> dict:
    """What a listing shows — never the rows themselves."""
    return {key: record.get(key) for key in ("id", "name", "saved_at", "counts", "version")}


def list_sessions() -> list[dict]:
    """Saved sessions, newest first."""
    return [summary(record) for record in _read_all()]


def load_session(session_id: str) -> Optional[dict]:
    record = _read_one(session_id)
    if record is None or record.get("version") != SESSION_VERSION:
        # A record from a future version is not guessed at: a half-understood
        # review is worse than none.
        return None
    # Older sessions persisted the decision even across destination edits.
    for match in record.get("matches") or []:
        if isinstance(match, dict):
            match.pop("replace_existing", None)
            match.pop("replacement_review", None)
    return record


def delete_session(session_id: str) -> bool:
    path = _path_for(session_id)
    if path is None or not path.is_file():
        return False
    path.unlink()
    return True


# ── storage ──────────────────────────────────────────────────────────────

def _path_for(session_id) -> Optional[Path]:
    """The file for this id, or None when the id is not one.

    The id reaches here from a URL, and it names a file: nothing but sixteen
    hex characters is accepted, so there is no path to traverse with.
    """
    if not isinstance(session_id, str) or not _ID_SAFE.match(session_id):
        return None
    return sessions_dir() / f"{session_id}.json"


def _read_one(session_id) -> Optional[dict]:
    path = _path_for(session_id)
    if path is None or not path.is_file():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None     # a corrupt session is a missing session, never a crash
    return record if isinstance(record, dict) and record.get("id") == session_id else None


def _read_all() -> list[dict]:
    directory = sessions_dir()
    if not directory.is_dir():
        return []
    records = []
    for path in directory.glob("*.json"):
        record = _read_one(path.stem)
        if record and record.get("name"):
            records.append(record)
    records.sort(key=lambda record: record.get("saved_at") or 0, reverse=True)
    return records


def _evict_oldest(existing: dict, *, keep: str) -> None:
    """Hold the quota. Oldest goes, and the one just written never does."""
    others = (row for row in existing.values() if row["id"] != keep)
    records = sorted(others, key=lambda r: r.get("saved_at") or 0, reverse=True)
    for record in records[MAX_SESSIONS - 1:]:
        delete_session(record["id"])
