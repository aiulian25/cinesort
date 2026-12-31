"""Shared UI preferences and custom template presets.

Persisted as prefs.json beside watches.json and aliases.json via the same
config-dir abstraction (config.py): /data/config in Docker (survives container
recreation on the /data volume), ~/.config/cinesort on desktop.

Why server-side at all: the Docker image is the recommended NAS deployment, so
"the app" is one instance with many browsers in front of it. Presets built on
the desktop were invisible on the laptop, and a preset edited in one browser
silently diverged from the watch rule that had copied its template.

What is deliberately NOT here: the theme and the last-scanned path. Those
describe the device you are sitting at, not how you organize your library, and
syncing them would fight the user across machines.

Validation is shape-only and mirrors the caps the UI already enforces. The
values arrive from a browser and are written to a file the server owns, so
every one of them is bounded — an unbounded "template" is a disk-filler.
"""

import json
from pathlib import Path
from typing import Optional

from app.core.config import config_file, write_private, read_document, StoredDocumentError
from app.core.jobs import STORE_LOCK_TIMEOUT, store_lock

# Matches CUSTOM_PRESETS_MAX in app/static/app.js — the UI refuses a 13th, and
# so does this, so a hand-edited file cannot smuggle more in.
MAX_CUSTOM_PRESETS = 12
MAX_PRESET_LABEL = 24
MAX_TEMPLATE = 500
MAX_PATH = 4096

ALLOWED_DATASOURCES = {"tmdb", "tvmaze", "omdb", "musicbrainz"}
# Deliberately not imported from renamer.RenameAction: prefs are shape-checked,
# and an action this build does not know should be dropped on load rather than
# rejected — a newer client's preference must not brick an older backend.
MAX_ACTION = 32

# Every stored file carries one. A save may quote the revision it read, and a
# quote that no longer matches is refused rather than applied — the previous
# behavior merged top-level fields but REPLACED the preset list, so of two
# browsers that each added a preset to the same list, the slower one's save
# silently deleted the other's.
INITIAL_REVISION = 1

# The refusal above only means something if the read-compare-write between
# two savers cannot interleave — and the savers are not all in one process:
# the CLI and a second container sharing /data are others. A threading.Lock
# held this together within the server only; measured with three processes
# saving five times each, up to five revisions were lost, which is also five
# stale-edit checks that never happened. See jobs.store_lock.


class PrefsConflict(Exception):
    """A save quoted a revision that is no longer the stored one.

    Carries the current preferences, because the client cannot resolve
    anything without them: it has to merge its own change into this state and
    quote the revision that came with it.
    """

    def __init__(self, current: dict):
        super().__init__("These preferences were changed somewhere else since "
                         "this browser read them")
        self.current = current


def prefs_file() -> Path:
    return config_file().parent / "prefs.json"


def _clean_preset(entry) -> Optional[dict]:
    if not isinstance(entry, dict):
        return None
    label = entry.get("label")
    template = entry.get("template")
    if not isinstance(label, str) or not isinstance(template, str):
        return None
    label, template = label.strip(), template.strip()
    if not label or not template:
        return None
    if len(label) > MAX_PRESET_LABEL or len(template) > MAX_TEMPLATE:
        return None
    return {"label": label, "template": template}


def _clean(raw: dict) -> dict:
    """Normalized prefs dict. Unknown and unusable values are dropped, never
    rejected: a preference file is a convenience, and one bad field must not
    cost the user the rest of it."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out

    datasource = raw.get("datasource")
    if isinstance(datasource, str) and datasource in ALLOWED_DATASOURCES:
        out["datasource"] = datasource

    action = raw.get("action")
    if isinstance(action, str) and 0 < len(action) <= MAX_ACTION:
        out["action"] = action

    template = raw.get("template")
    if isinstance(template, str) and 0 < len(template) <= MAX_TEMPLATE:
        out["template"] = template

    destination = raw.get("destination")
    if isinstance(destination, str) and len(destination) <= MAX_PATH:
        out["destination"] = destination

    for flag in ("subfolders", "include_extras", "write_sidecars"):
        if isinstance(raw.get(flag), bool):
            out[flag] = raw[flag]

    presets = raw.get("custom_presets")
    if isinstance(presets, list):
        cleaned = [p for p in (_clean_preset(e) for e in presets) if p]
        out["custom_presets"] = cleaned[:MAX_CUSTOM_PRESETS]

    return out


def _stored_revision(raw: dict) -> int:
    """The revision in `raw`, or the initial one.

    A file written before revisions existed is current, not suspect: it loads
    as revision 1 rather than being discarded or treated as a conflict.
    """
    revision = raw.get("revision")
    if type(revision) is int and revision > 0:
        return revision
    return INITIAL_REVISION


def load_prefs() -> dict:
    try:
        raw = read_document(prefs_file(), version=1, legacy=True)
    except StoredDocumentError:
        return {}
    if raw is None:
        return {"revision": INITIAL_REVISION}
    return {**_clean(raw), "revision": _stored_revision(raw)}


def save_prefs(raw: dict) -> dict:
    """Merge into what is stored and persist atomically. Returns the result.

    A MERGE, not a replace: one browser saving its template must not wipe the
    custom presets another browser is about to read.

    When `raw` carries a "revision", it is the revision the caller read, and a
    stale one raises PrefsConflict instead of overwriting. A save without one
    still applies — the CLI and older clients do not track revisions, and
    neither of them edits presets.
    """
    if not isinstance(raw, dict):
        raise ValueError("prefs must be an object")
    if isinstance(raw.get("custom_presets"), list) and \
            len(raw["custom_presets"]) > MAX_CUSTOM_PRESETS:
        raise ValueError(f"At most {MAX_CUSTOM_PRESETS} custom presets are supported")

    quoted = raw.get("revision")
    with store_lock(prefs_file()).hold(STORE_LOCK_TIMEOUT, "preferences write"):
        original = read_document(prefs_file(), version=1, legacy=True) or {}
        current = _stored_revision(original)
        stored = {**_clean(original), "revision": current}
        if isinstance(quoted, int) and quoted != current:
            raise PrefsConflict(stored)

        changes = _clean(raw)
        if "custom_presets" in changes and "custom_presets" in original:
            if original["custom_presets"] != stored.get("custom_presets", []):
                raise StoredDocumentError("Repair the unavailable presets in prefs.json before replacing them.")
        merged = {**original, **changes, "revision": current + 1}
        f = prefs_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        write_private(f, json.dumps(merged, indent=2))
    return {**_clean(merged), "revision": current + 1}
