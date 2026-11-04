"""Which of these files are byte-identical?

"Keep largest" and the destination-conflict dialog compare names and sizes.
Two different encodes of the same episode can be the same size by
coincidence, and a genuine duplicate can have a completely different name —
so size is evidence, not an answer. This reads the bytes.

Three things make that affordable and honest:

  * **Size first.** Two files of different sizes cannot be identical, so only
    sizes with more than one file are ever read. On a normal library that is
    a small fraction of it, and on a library with no duplicates it is
    nothing.
  * **The whole file, always.** Hashing the first few megabytes is how a
    dedupe tool is fast and wrong: two releases of one episode share a header
    and differ in the last reel. Equality here means every byte was read.
  * **Cancellable, between chunks.** Hashing a NAS share is minutes of I/O,
    and the user must be able to stop it and still have their review.

Nothing here deletes, moves or selects anything. It answers a question.
"""

import hashlib
from pathlib import Path
from typing import Callable, Iterable, Optional

# Big enough that the syscall overhead disappears, small enough that cancel
# is responsive on a slow share.
CHUNK_BYTES = 1 << 20
# Identity, not time: a file that has not changed hashes to the same thing.
MAX_CACHED = 5000

ALGORITHM = "sha256"


class HashCancelled(Exception):
    """The user stopped the comparison. Nothing is wrong; nothing is done."""


_cache: dict[tuple, str] = {}


def clear_cache() -> None:
    _cache.clear()


def _identity(path: Path) -> Optional[tuple]:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), stat.st_size, stat.st_mtime_ns)


def file_digest(path: Path, *, should_cancel: Optional[Callable[[], bool]] = None,
                use_cache: bool = True) -> str:
    """The sha256 of the whole file.

    `should_cancel` is consulted between chunks, so stopping a long hash
    costs at most one chunk of reading rather than the rest of the file.
    """
    key = _identity(path)
    if key is None:
        raise OSError(f"{path} is not readable")
    if use_cache and key in _cache:
        return _cache[key]

    digest = hashlib.new(ALGORITHM)
    with open(path, "rb") as handle:
        while True:
            if should_cancel is not None and should_cancel():
                raise HashCancelled()
            chunk = handle.read(CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)

    value = digest.hexdigest()
    if use_cache:
        if len(_cache) >= MAX_CACHED:
            _cache.clear()      # ponytail: whole-cache reset, an LRU if it ever matters
        _cache[key] = value
    return value


def candidates_by_size(files: Iterable[dict]) -> dict[int, list[dict]]:
    """Files grouped by size, keeping only sizes shared by more than one.

    This is what stops a duplicate hunt from reading an entire NAS: two files
    of different sizes cannot be identical, and no byte of a unique size is
    ever read.
    """
    by_size: dict[int, list[dict]] = {}
    for entry in files:
        size = entry.get("size")
        if not isinstance(size, int) or size <= 0:
            continue        # a zero-length or unmeasured file is not a duplicate
        by_size.setdefault(size, []).append(entry)
    return {size: group for size, group in by_size.items() if len(group) > 1}


def estimate(files: Iterable[dict]) -> dict:
    """What a comparison would cost, before doing it.

    A network share is minutes per gigabyte, so the size the hunt would read
    is something to say beforehand rather than discover.
    """
    candidates = candidates_by_size(files)
    rows = [entry for group in candidates.values() for entry in group]
    return {"candidate_files": len(rows),
            "candidate_groups": len(candidates),
            "bytes_to_read": sum(entry.get("size") or 0 for entry in rows)}


def find_identical(files: Iterable[dict],
                   should_cancel: Optional[Callable[[], bool]] = None) -> dict:
    """Groups of byte-identical files, plus what could not be read.

    Raises HashCancelled when the caller asked to stop — the caller keeps
    whatever it had, because this function changes nothing.
    """
    candidates = candidates_by_size(files)
    groups, failures, read_bytes = [], [], 0

    for size, group in sorted(candidates.items(), reverse=True):
        by_digest: dict[str, list[dict]] = {}
        for entry in group:
            path = Path(entry.get("path") or "")
            try:
                digest = file_digest(path, should_cancel=should_cancel)
            except HashCancelled:
                raise
            except OSError as exc:
                failures.append({"path": str(path),
                                 "filename": entry.get("filename") or path.name,
                                 "error": str(exc)})
                continue
            read_bytes += size
            by_digest.setdefault(digest, []).append(entry)

        for digest, identical in by_digest.items():
            if len(identical) < 2:
                continue        # same size, different bytes — not a duplicate
            groups.append({
                "digest": digest,
                "algorithm": ALGORITHM,
                "size": size,
                "files": [{"path": entry.get("path"),
                           "filename": entry.get("filename")} for entry in identical],
            })

    groups.sort(key=lambda group: (-group["size"], group["files"][0]["path"]))
    return {"groups": groups, "failures": failures, "bytes_read": read_bytes,
            # What a user actually gets back by keeping one of each.
            "reclaimable": sum(group["size"] * (len(group["files"]) - 1)
                               for group in groups)}
