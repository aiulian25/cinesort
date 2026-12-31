"""What a file was confirmed as — kept across restarts.

A title alias says "this title means that record"; the provider cache holds
network answers for a few minutes. Neither records the one thing that makes
a second scan of an organized library free: THIS file was renamed as THAT
film or episode. Without it every restart looks every file up again.

An entry is written only after a rename that succeeded, for the file where
it now is (and, after a copy or link, where it still is). Nothing is learned
from a suggestion, a dry run, a failed operation or a plan that carried no
identity.

It is reused only for the same VERSION of the file, compared on every read,
so a replaced file is a new question. The version is what travels with the
file — what kind of thing it is, its size, and its modification time to the
second — and not its inode or device number: those change when a share is
remounted, and differ between a container and the host looking at the same
disk. For the same reason an entry that is not at the path it was stored
under is looked for by the file's name and version, so a library reached as
/media/tv from Docker and /mnt/nas/tv from the desktop is one library, and
matches.json can be carried between the two installs. The caller also
checks its own hints — an id in the name, the show's active episode order,
the language — and anything that disagrees means a normal lookup.

Deliberately small and optional:

  * off unless CINESORT_REMEMBER_MATCHES=1 — it stores paths;
  * only the fields a name is rendered from. No overview, no artwork, no
    raw provider response, nothing a credential could be read from;
  * bounded in count and in age, private on disk, written under the same
    cross-process lock as the other stores;
  * a missing, unreadable, locked or NEWER file is "no entries": matching
    falls back to the providers, and a store written by a later version is
    never overwritten. No failure here reaches a rename.
"""

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from app.core.config import config_file, preserve_before_rewrite, write_private
from app.core.jobs import Busy, STORE_LOCK_TIMEOUT, store_lock

ENABLE_KEY = "CINESORT_REMEMBER_MATCHES"
SCHEMA_VERSION = 1
MAX_ENTRIES = 5000
MAX_AGE_DAYS = 365
MAX_TEXT = 300

EVIDENCE_RENAMED = "renamed"            # a rename of this match succeeded

# What a name is rendered from, and what says which record it is.
TEXT_FIELDS = ("show", "position_verified", "title", "range_title", "air_date", "tmdbid", "imdbid",
               "collection", "datasource", "show_id", "corrected_from")
NUMBER_FIELDS = ("year", "show_year", "season", "episode", "episode_end", "absolute")
ORDER_FIELDS = ("name", "version", "group_id")
FINGERPRINT_FIELDS = ("kind", "size", "mtime_ns", "inode", "device")
NANOSECONDS = 1_000_000_000


class NewerStore(Exception):
    """The file was written by a later version of this app."""


def enabled() -> bool:
    return os.environ.get(ENABLE_KEY, "0") == "1"


def store_file() -> Path:
    return config_file().parent / "matches.json"


def _text(value) -> Optional[str]:
    if isinstance(value, bool) or value is None or value == "":
        return None
    if isinstance(value, (str, int)):
        return str(value)[:MAX_TEXT]
    return None


def stored_metadata(metadata) -> Optional[dict]:
    """The part of a match's metadata that may be kept: enough to name the
    file again, and to say which record it is. None when it names no record
    — a typed name or an imported plan has nothing to reuse."""
    if not isinstance(metadata, dict) or metadata.get("artist") or metadata.get("album"):
        return None
    kept = {}
    for field in TEXT_FIELDS:
        value = _text(metadata.get(field))
        if value is not None:
            kept[field] = value
    for field in NUMBER_FIELDS:
        value = metadata.get(field)
        if isinstance(value, int) and not isinstance(value, bool):
            kept[field] = value
    order = metadata.get("episode_order")
    if isinstance(order, dict) and isinstance(order.get("name"), str):
        kept["episode_order"] = {field: order[field] for field in ORDER_FIELDS
                                 if isinstance(order.get(field), (str, int))}
    if not record_of(kept) or not (kept.get("show") or kept.get("title")):
        return None
    return kept


def record_of(metadata: dict) -> Optional[tuple]:
    """(provider, id) of the show or film a stored match names."""
    provider = metadata.get("datasource")
    record = (metadata.get("show_id") if metadata.get("show")
              else metadata.get("tmdbid") or metadata.get("imdbid"))
    if not provider or not record:
        return None
    return provider, str(record)


def _fingerprint(raw) -> Optional[dict]:
    # Older records may lack a timestamp. Keep them visible for management,
    # but version_of still refuses reuse without an exact integer timestamp.
    if (not isinstance(raw, dict) or raw.get("kind") != "file"
            or type(raw.get("size")) is not int or raw["size"] < 0
            or (raw.get("mtime_ns") is not None and type(raw["mtime_ns"]) is not int)):
        return None
    return {field: raw.get(field) for field in FINGERPRINT_FIELDS}


def _clean(entry) -> Optional[dict]:
    if not isinstance(entry, dict):
        return None
    metadata = stored_metadata(entry.get("metadata"))
    fingerprint = _fingerprint(entry.get("fingerprint"))
    saved = entry.get("saved")
    if not metadata or not fingerprint or not isinstance(saved, str):
        return None
    try:
        datetime.fromisoformat(saved)
    except ValueError:
        return None
    return {"fingerprint": fingerprint, "metadata": metadata,
            "language": _text(entry.get("language")) or "",
            "evidence": _text(entry.get("evidence")) or EVIDENCE_RENAMED,
            "saved": saved}


def _is_current(entry: dict) -> bool:
    saved = datetime.fromisoformat(entry["saved"])
    return datetime.now(saved.tzinfo) - saved <= timedelta(days=MAX_AGE_DAYS)


def _supported(raw):
    schema = raw.get("schema", SCHEMA_VERSION)
    if type(schema) is not int or schema != SCHEMA_VERSION:
        raise NewerStore("Unsupported matches.json schema. Use a compatible CineSort.")
    return isinstance(raw.get("entries"), dict)


def _read() -> dict:
    """path → entry, as stored. Raises NewerStore; any other problem is an
    empty store."""
    path = store_file()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError):
        return {}
    if not isinstance(raw, dict) or not _supported(raw):
        return {}
    entries = {}
    for key, entry in raw["entries"].items():
        cleaned = _clean(entry)
        if isinstance(key, str) and cleaned and _is_current(cleaned):
            entries[key] = cleaned
    return entries


def load() -> dict:
    """Every usable entry, or none: reading never fails a match."""
    try:
        return _read()
    except (OSError, NewerStore):
        return {}


def version_of(fingerprint: Optional[dict]) -> Optional[tuple]:
    """What identifies a version of a file wherever it is looked at from:
    (kind, size, modification time in whole seconds). Filesystems disagree
    below the second (SMB keeps 100 ns, some FAT-derived shares two seconds
    — a difference this still tolerates only within the same second), and
    about inodes and devices entirely."""
    if (not fingerprint or fingerprint.get("kind") != "file"
            or type(fingerprint.get("size")) is not int or fingerprint["size"] < 0
            or type(fingerprint.get("mtime_ns")) is not int):
        return None
    return (fingerprint.get("kind"), fingerprint.get("size"),
            fingerprint["mtime_ns"] // NANOSECONDS)


def identity_of(path, fingerprint: Optional[dict]) -> Optional[tuple]:
    """A file's name and version: what finds its entry when the path to it
    is not the one the entry was stored under."""
    version = version_of(fingerprint)
    return (Path(str(path)).name, version) if version else None


def _portable_record(entry: dict) -> Optional[tuple]:
    """A portable match names one film or episode run, not just a show."""
    meta = entry["metadata"]
    record = record_of(meta)
    if not record:
        return None
    key = (record, entry.get("language"), meta.get("tmdbid"), meta.get("imdbid"))
    if not meta.get("show"):
        return ("movie", key)
    season, episode, end = meta.get("season"), meta.get("episode"), meta.get("episode_end")
    if (season is None or season < 0 or episode is None or episode < 0
            or (end is not None and end < episode)):
        return None
    return ("series", key, season, episode, end, meta.get("episode_order"),
            meta.get("absolute"), meta.get("air_date"), meta.get("position_verified"))


def by_identity(entries: dict) -> dict:
    """identity → entry, for looking a file up by what it is. Two entries
    with one identity are the same file in two places, confirmed as
    something; if they disagree about what, neither is used."""
    found: dict = {}
    for path, entry in entries.items():
        identity = identity_of(path, entry["fingerprint"])
        if identity is None:
            continue
        if identity not in found:
            found[identity] = entry if _portable_record(entry) is not None else None
        elif found[identity] is not None and (
                _portable_record(found[identity]) != _portable_record(entry)):
            # Keep the conflict for the entire load, including later duplicates.
            found[identity] = None
    return {identity: entry for identity, entry in found.items() if entry is not None}


def usable(entry: Optional[dict], fingerprint: Optional[dict], language: str) -> bool:
    """Is this entry about the file as it is now, in the language in use?"""
    return (entry is not None and version_of(fingerprint) is not None
            and version_of(entry["fingerprint"]) == version_of(fingerprint)
            and entry["language"] == (language or ""))


def find(entries: dict, identities: dict, path: str, fingerprint: Optional[dict],
         language: str) -> Optional[dict]:
    """The usable entry for the file at `path`: the one stored under that
    path, else the one stored for a file of the same name and version."""
    at_path = entries.get(path)
    if at_path is not None:
        return at_path if usable(at_path, fingerprint, language) else None
    elsewhere = identities.get(identity_of(path, fingerprint))
    return elsewhere if usable(elsewhere, fingerprint, language) else None


def _write(entries: dict) -> None:
    kept = dict(list(entries.items())[-MAX_ENTRIES:])      # oldest first out
    path = store_file()
    path.parent.mkdir(parents=True, exist_ok=True)

    def recognized(raw):
        return (_supported(raw) and set(raw) <= {"schema", "entries"}
                and all(row is not None and _clean(row) == row for row in raw["entries"].values()))

    preserve_before_rewrite(path, recognized)
    write_private(path, json.dumps({"schema": SCHEMA_VERSION, "entries": kept}))


def _change(change) -> int:
    """Run `change(entries)` under the store lock and write the result.
    Returns what `change` returns; 0, with a warning, when the store cannot
    be read safely or written — this is a cache of decisions, not a record
    of them, and nothing that calls it may fail because of it."""
    try:
        with store_lock(store_file()).hold(STORE_LOCK_TIMEOUT, "match store write"):
            entries = _read()
            changed = change(entries)
            if changed:
                _write(entries)
            return changed
    except (OSError, Busy, NewerStore) as exc:
        print(f"[WARN] remembered matches were not updated: {exc}", flush=True)
        return 0


def remember(records: list, language: str) -> int:
    """Store confirmed matches: each record is {"path", "fingerprint",
    "metadata"}. Returns how many were stored."""
    saved = datetime.now().isoformat(timespec="seconds")
    wanted = {}
    for record in records:
        metadata = stored_metadata(record.get("metadata"))
        fingerprint = _fingerprint(record.get("fingerprint"))
        if metadata and fingerprint and record.get("path"):
            wanted[str(record["path"])] = {
                "fingerprint": fingerprint, "metadata": metadata,
                "language": language or "", "evidence": EVIDENCE_RENAMED, "saved": saved}
    if not wanted:
        return 0

    def add(entries: dict) -> int:
        for path, entry in wanted.items():
            entries.pop(path, None)             # re-inserted as the newest
            entries[path] = entry
        return len(wanted)

    return _change(add)


def _drop(entries: dict, unwanted) -> int:
    doomed = [path for path, entry in entries.items() if unwanted(path, entry)]
    for path in doomed:
        del entries[path]
    return len(doomed)


def forget_paths(paths, identities=()) -> int:
    """Drop the entries for these files: the ones stored under these paths,
    and the ones stored elsewhere for a file of one of these `identities`
    (identity_of) — the same file reached by another route."""
    named = {str(path) for path in paths}
    same_file = {identity for identity in identities if identity}

    def unwanted(path, entry) -> bool:
        return path in named or identity_of(path, entry["fingerprint"]) in same_file

    return _change(lambda entries: _drop(entries, unwanted))


def forget_record(provider: str, record_id) -> int:
    """Drop every file confirmed as one show or film — the title's answer
    has been withdrawn, so the files that relied on it are asked again."""
    record = (provider, str(record_id))
    return _change(lambda entries: _drop(
        entries, lambda _path, entry: record_of(entry["metadata"]) == record))


def clear() -> int:
    return _change(lambda entries: _drop(entries, lambda _path, _entry: True))


def count() -> int:
    return len(load())
