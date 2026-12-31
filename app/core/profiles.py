"""Named organization profiles.

Switching between a film library and a music library means changing the
action, the destination, the template, the source and how sure CineSort has
to be — five controls, in the right order, every time. A profile is that
bundle under a name, so it is one choice instead of five and there is no
half-applied state in between.

What a profile may NOT do, and the reason it is written down here: **loosen
the confidence gate**. A profile's review threshold is optional and may only
make CineSort *stricter* than the instance-wide setting. The gate is what
stands between a weak guess and a renamed file, and a saved bundle that
could lower it would be a way to disable a safety check by picking it from a
dropdown once and forgetting.

Stored beside the other state CineSort owns, written the same way: whole
file, unpredictable temporary name, fsync, 0600 (config.write_private).
"""

import json
import re
from pathlib import Path
from typing import Optional

from app.core.config import config_file, write_private, read_document, StoredDocumentError
from app.core import scope
from app.core.jobs import STORE_LOCK_TIMEOUT, store_lock

PROFILE_VERSION = 1

MAX_PROFILES = 20
MAX_NAME = 40
MAX_PATH = 4096
MAX_TEMPLATE = 500

MEDIA_KINDS = ("any", "series", "movie", "music")
ALLOWED_DATASOURCES = {"tmdb", "tvmaze", "omdb", "musicbrainz"}
MAX_ACTION = 32

# A name a person typed, shown back in a dropdown.
_NAME_SAFE = re.compile(r"[^\w .,'()\[\]-]", re.UNICODE)

class ProfileError(ValueError):
    """The profile cannot be stored as given."""


def profiles_file() -> Path:
    return config_file().parent / "profiles.json"


def _write_lock():
    """Held across load -> change -> write, between processes as well as
    threads. A threading.Lock covered one process only; measured with
    three processes saving five profiles each, 11-15 of 15 survived."""
    return store_lock(profiles_file()).hold(STORE_LOCK_TIMEOUT, "profile write")


def clean_name(name) -> str:
    if not isinstance(name, str):
        raise ProfileError("A profile needs a name.")
    cleaned = re.sub(r"\s+", " ", _NAME_SAFE.sub(" ", name)).strip()[:MAX_NAME]
    if not cleaned:
        raise ProfileError("A profile needs a name.")
    return cleaned


def _clean_threshold(value) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ProfileError("The review threshold must be a number from 0 to 1.")
    if not 0.0 <= number <= 1.0:
        raise ProfileError("The review threshold must be between 0 and 1.")
    return number


def _clean_destination(value) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or len(value) > MAX_PATH:
        raise ProfileError("That destination is not a usable path.")
    destination = value.strip()
    if not destination:
        return ""
    # A profile is a saved instruction to write somewhere. When this
    # deployment confines CineSort to its roots, a profile may not name a
    # path outside them — otherwise the restriction would last exactly until
    # somebody saved a profile.
    try:
        allowed = scope.permits(Path(destination))
    except (ValueError, OSError, RuntimeError) as exc:
        raise ProfileError("That destination is unavailable.") from exc
    if not allowed:
        raise ProfileError(
            f"{destination} is outside the folders this deployment allows "
            f"(CINESORT_SCOPE_TO_BROWSE_ROOTS is set).")
    return destination


def clean_profile(raw: dict) -> dict:
    """One profile, validated. Raises ProfileError with a reason."""
    if not isinstance(raw, dict):
        raise ProfileError("A profile is an object.")

    for key in ("media_type", "template", "action", "datasource"):
        if raw.get(key) is not None and not isinstance(raw[key], str):
            raise ProfileError(f"Invalid {key} in profile.")
    for key in ("subfolders", "include_extras", "write_sidecars"):
        if raw.get(key) is not None and not isinstance(raw[key], bool):
            raise ProfileError(f"Invalid {key} in profile.")
    if isinstance(raw.get("review_confidence"), bool):
        raise ProfileError("A review threshold must be numeric.")

    media = raw.get("media_type") or "any"
    if media not in MEDIA_KINDS:
        raise ProfileError(f"Media type must be one of {MEDIA_KINDS}.")

    template = raw.get("template") or ""
    if not isinstance(template, str) or len(template) > MAX_TEMPLATE:
        raise ProfileError(f"A template is at most {MAX_TEMPLATE} characters.")

    action = raw.get("action") or ""
    if action and (not isinstance(action, str) or len(action) > MAX_ACTION):
        raise ProfileError("That action is not a usable value.")

    datasource = raw.get("datasource") or ""
    if datasource and datasource not in ALLOWED_DATASOURCES:
        raise ProfileError(f"Source must be one of {sorted(ALLOWED_DATASOURCES)}.")

    return {
        "name": clean_name(raw.get("name")),
        "media_type": media,
        "template": template.strip(),
        "action": action,
        "datasource": datasource,
        "destination": _clean_destination(raw.get("destination")),
        # Optional, and only ever stricter — see the module docstring.
        "review_confidence": _clean_threshold(raw.get("review_confidence")),
        "subfolders": bool(raw.get("subfolders")) if raw.get("subfolders") is not None else None,
        "include_extras": bool(raw.get("include_extras")) if raw.get("include_extras") is not None else None,
        "write_sidecars": bool(raw.get("write_sidecars")) if raw.get("write_sidecars") is not None else None,
    }


def effective_threshold(profile: Optional[dict], instance_review: float) -> float:
    """What this profile's review threshold actually means.

    `max`, never the profile's value alone: a profile may raise the bar for a
    library it does not trust, and may not lower the one the instance set.
    """
    if not profile or profile.get("review_confidence") is None:
        return instance_review
    return max(float(profile["review_confidence"]), instance_review)


# ── storage ──────────────────────────────────────────────────────────────

def _document() -> dict:
    try:
        doc = read_document(profiles_file(), version=PROFILE_VERSION)
    except StoredDocumentError as exc:
        raise ProfileError(str(exc)) from exc
    if doc is None:
        return {"version": PROFILE_VERSION, "profiles": []}
    if not isinstance(doc.get("profiles"), list):
        raise ProfileError("Restore the profile list in profiles.json before saving.")
    return doc


def load_profiles() -> list[dict]:
    try:
        stored = _document()["profiles"]
    except ProfileError:
        return []
    out = []
    for entry in stored:
        try:
            out.append(clean_profile(entry))
        except ProfileError:
            continue  # one unusable row must not cost the rest of the file
    return out[:MAX_PROFILES]


def _write(document: dict) -> None:
    path = profiles_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private(path, json.dumps(document, indent=2))


def _name(row) -> str:
    try:
        return clean_name(row.get("name")).casefold() if isinstance(row, dict) else ""
    except ProfileError:
        return ""


def _target(rows: list, name: str) -> int | None:
    """Never replace a hidden row or guess between duplicate names."""
    matches = [i for i, row in enumerate(rows) if _name(row) == name.casefold()]
    if not matches:
        return None
    if len(matches) > 1:
        raise ProfileError("Resolve duplicate names in profiles.json before saving.")
    try:
        clean_profile(rows[matches[0]])
    except ProfileError as exc:
        raise ProfileError("Restore access to the unavailable profile in profiles.json first.") from exc
    return matches[0]


def save_profile(raw: dict) -> dict:
    """Edit only the named row. Keep hidden rows and unfamiliar fields intact."""
    profile = clean_profile(raw)
    with _write_lock():
        document = _document()
        rows = document["profiles"]
        index = _target(rows, profile["name"])
        if index is not None:
            rows[index] = {**rows[index], **profile}
        elif len(rows) >= MAX_PROFILES:
            raise ProfileError(f"At most {MAX_PROFILES} profiles are supported.")
        else:
            rows.append(profile)
        rows.sort(key=_name)
        _write(document)
    return profile


def delete_profile(name: str) -> bool:
    with _write_lock():
        document = _document()
        rows = document["profiles"]
        index = _target(rows, name)
        if index is None:
            return False
        rows.pop(index)
        _write(document)
    return True
