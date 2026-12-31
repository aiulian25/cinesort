"""A read-only look at what is in a library.

Scan-and-review answers "what shall I do with these files". This answers a
different question: **what is in here, and what looks wrong with it** —
before deciding to change anything.

What it reports is deliberately limited to what can be observed:

  * what each file is, by the same detection the rest of CineSort uses;
  * **broken links** — a symlink whose target is gone, which a scan shows as
    an ordinary row and a rename would carry along happily;
  * **orphan companions** — a .srt, .nfo or poster with no video beside it,
    and a video with no subtitle where its neighbours all have one;
  * **naming inconsistency** — files in one folder that do not follow the
    same shape as their neighbours;
  * **unmatchable names** — files detection cannot get a title out of.

What it will NOT report: missing episodes. "Season 2 is missing episode 7"
requires knowing what the season contains, which means asking a provider
about every show in the library, and being wrong about specials, multi-part
episodes and regional orders. A guess dressed as an inventory finding is
worse than no finding.

Nothing here opens a media file, writes anything, or changes a single byte.
"""

import os
import stat
from collections import Counter
from pathlib import Path
from typing import Callable, Iterable, Optional

from app.core.detector import (
    AUDIO_EXTENSIONS, SUBTITLE_EXTENSIONS, VIDEO_EXTENSIONS, detect,
)

# Files that belong TO a video rather than being one.
COMPANION_EXTENSIONS = frozenset({".nfo", ".jpg", ".jpeg", ".png", ".tbn", ".srt",
                                  ".sub", ".ass", ".ssa", ".idx", ".vtt"})
ARTWORK_NAMES = frozenset({"cover", "folder", "poster", "fanart", "banner",
                           "backdrop", "thumb", "season01-poster"})

# Observation kinds. Stable strings: the UI filters on them.
BROKEN_LINK = "broken_link"
ORPHAN_COMPANION = "orphan_companion"
MISSING_SUBTITLE = "missing_subtitle"
UNNAMEABLE = "unnameable"
INCONSISTENT_NAMING = "inconsistent_naming"

MAX_FILES = 50000
# A folder where most files agree and a couple do not is interesting. One
# where everything differs is just a mixed folder, not a finding.
NAMING_MAJORITY = 0.6
MIN_FOLDER_FOR_NAMING = 4


class InventoryCancelled(Exception):
    """The user stopped the walk. Nothing was changed; nothing is returned."""


def _is_media(path: Path) -> bool:
    suffix = path.suffix.lower()
    return suffix in VIDEO_EXTENSIONS or suffix in AUDIO_EXTENSIONS


def _name_shape(name: str) -> str:
    """A coarse shape for a filename, for comparing it with its neighbours.

    Digits become "0" and letter runs become "a", so "Show.S01E01.mkv" and
    "Show.S01E02.mkv" share a shape while "ep1_final_FINAL.mkv" does not.
    """
    shape, previous = [], ""
    for character in Path(name).stem:
        current = "0" if character.isdigit() else "a" if character.isalpha() else character
        if current != previous or current not in ("0", "a"):
            shape.append(current)
        previous = current
    return "".join(shape)[:80]


class WalkResult(list):
    """Paths with coverage information for the observation pass."""
    truncated = False
    skipped = 0


def _checked(items, should_cancel):
    for item in items:
        if should_cancel and should_cancel():
            raise InventoryCancelled()
        yield item


def walk(root: Path, *, recursive: bool = True,
         should_cancel: Optional[Callable[[], bool]] = None) -> WalkResult:
    """Count only files toward the cap and never follow directory links."""
    found = WalkResult()
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in _checked(entries, should_cancel):
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if recursive:
                                pending.append(Path(entry.path))
                            continue
                        if not entry.is_symlink() and not entry.is_file():
                            continue
                    except OSError:
                        found.skipped += 1
                        continue
                    if len(found) == MAX_FILES:
                        found.truncated = True
                        return found
                    found.append(Path(entry.path))
        except OSError:
            found.skipped += 1
    return found


def observe(root: Path, files: Iterable[Path],
            should_cancel: Optional[Callable[[], bool]] = None) -> dict:
    """What is in `root`, and what looks wrong with it."""
    entries, observations = [], []
    by_folder: dict[Path, list[Path]] = {}

    truncated = getattr(files, "truncated", False)
    skipped = getattr(files, "skipped", 0)
    identities = {}
    for path in _checked(files, should_cancel):
        broken = False
        try:
            info = path.lstat()
            linked = stat.S_ISLNK(info.st_mode)
            if linked:
                try:
                    info = path.stat()
                except FileNotFoundError:
                    broken = True
            size = None if broken else info.st_size
        except OSError:
            skipped += 1
            continue
        if not broken:
            by_folder.setdefault(path.parent, []).append(path)

        entry = {"path": str(path), "filename": path.name,
                 "folder": str(path.parent), "size": size,
                 "is_link": linked, "media_type": None,
                 "clean_name": None, "observations": []}

        if broken:
            entry["observations"].append(BROKEN_LINK)
            observations.append({"kind": BROKEN_LINK, "path": str(path),
                                 "detail": f"{path.name} points at something that is not there."})
        elif _is_media(path):
            result = detect(path, read_tags=False)
            if path.suffix.lower() in VIDEO_EXTENSIONS:
                identities[path] = _release_identity(result)
            entry["media_type"] = result.media_type.value
            entry["clean_name"] = result.clean_name
            # A name detection cannot get a title out of will not match, and
            # saying so here costs no provider call. Detection falls back to
            # the folders (FIX-019), so this fires only when neither the file
            # nor the tree above it says anything usable.
            if len(result.clean_name.strip()) < 2:
                entry["observations"].append(UNNAMEABLE)
                observations.append({"kind": UNNAMEABLE, "path": str(path),
                                     "detail": f"Nothing usable as a title in {path.name}."})
        entries.append(entry)

    complete = not truncated and not skipped
    if complete:
        observations.extend(_companion_observations(by_folder, identities, should_cancel))
        observations.extend(_naming_observations(by_folder, should_cancel))

    kinds = Counter(observation["kind"] for observation in observations)
    types = Counter(entry["media_type"] for entry in entries if entry["media_type"])
    return {
        "root": str(root),
        "complete": complete, "truncated": truncated, "skipped": skipped,
        "note": None if complete else (
            "Incomplete inventory. "
            + (f"Stopped at {MAX_FILES} files. " if truncated else "")
            + f"Unreadable entries or folders: {skipped}. "
            + "Companion and naming checks were skipped. Try a smaller readable folder."),
        "files": entries,
        "observations": observations,
        "summary": {
            "files": len(entries),
            "media": sum(1 for e in entries if e["media_type"]),
            "by_type": dict(types),
            "by_kind": dict(kinds),
            "total_size": sum(e["size"] or 0 for e in entries),
        },
    }


def _release_identity(result):
    """Which release this name refers to, or None if it says nothing usable.

    By the same detection the rest of CineSort uses, because a subtitle and
    its video rarely share a stem: "Show.S01E01.en.srt" sits beside
    "Show.S01E01.1080p.BluRay.mkv". Comparing stems reported every tagged
    library's subtitles as orphans AND every video as missing one.
    """
    name = (result.clean_name or "").strip().lower()
    if len(name) < 2:
        return None
    episode = result.episode_info
    season = episode.season if episode else None
    number = episode.episode if episode else None
    return (name, season, number, result.year)


def _companion_observations(by_folder, identities, should_cancel):
    """Compare each companion with the video identities already detected."""
    found = []
    for paths in by_folder.values():
        videos = {p: identities[p] for p in _checked(paths, should_cancel) if p in identities}
        known = set(videos.values()) - {None}
        subtitled = set()
        for path in _checked(paths, should_cancel):
            suffix = path.suffix.lower()
            if suffix not in COMPANION_EXTENSIONS and suffix not in SUBTITLE_EXTENSIONS:
                continue
            if path.stem.lower() in ARTWORK_NAMES:
                continue
            identity = _release_identity(detect(path, read_tags=False))
            if identity not in known:
                found.append({"kind": ORPHAN_COMPANION, "path": str(path),
                              "detail": f"{path.name} has no video beside it."})
            elif suffix in SUBTITLE_EXTENSIONS:
                subtitled.add(identity)
        if len(videos) < MIN_FOLDER_FOR_NAMING or None in videos.values():
            continue
        missing = [p for p in _checked(videos, should_cancel) if videos[p] not in subtitled]
        if len(missing) == 1:
            video = missing[0]
            found.append({"kind": MISSING_SUBTITLE, "path": str(video),
                          "detail": f"{video.name} has no subtitle while every other video here does."})
    return found


def _naming_observations(by_folder: dict, should_cancel) -> list[dict]:
    """Files that do not look like their neighbours.

    Only where there IS a convention to be out of step with: a folder where
    everything differs is a mixed folder, not a finding.
    """
    found = []
    for folder, paths in by_folder.items():
        media = [p for p in _checked(paths, should_cancel) if _is_media(p)]
        if len(media) < MIN_FOLDER_FOR_NAMING:
            continue
        names = {p: _name_shape(p.name) for p in _checked(media, should_cancel)}
        shapes = Counter(names.values())
        majority, count = shapes.most_common(1)[0]
        if count / len(media) < NAMING_MAJORITY:
            continue
        for path in _checked(media, should_cancel):
            if names[path] != majority:
                found.append({"kind": INCONSISTENT_NAMING, "path": str(path),
                              "detail": f"{path.name} is not named like the "
                                        f"{count} other files in this folder."})
    return found
