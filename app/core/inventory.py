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


def walk(root: Path, *, recursive: bool = True,
         should_cancel: Optional[Callable[[], bool]] = None) -> list[Path]:
    """Every file under `root`, bounded and cancellable.

    `os.scandir` via rglob's own iteration, checked between entries so a walk
    of a slow share can be stopped.
    """
    found: list[Path] = []
    walker = root.rglob("*") if recursive else root.iterdir()
    for entry in walker:
        if should_cancel is not None and should_cancel():
            raise InventoryCancelled()
        if len(found) >= MAX_FILES:
            break
        try:
            # is_file() follows symlinks, so a BROKEN link answers False —
            # and a broken link is the thing most worth reporting, so it is
            # kept explicitly rather than filtered away here.
            if entry.is_file() or entry.is_symlink():
                found.append(entry)
        except OSError:
            continue
    return found


def observe(root: Path, files: Iterable[Path],
            should_cancel: Optional[Callable[[], bool]] = None) -> dict:
    """What is in `root`, and what looks wrong with it."""
    entries, observations = [], []
    by_folder: dict[Path, list[Path]] = {}

    for path in files:
        if should_cancel is not None and should_cancel():
            raise InventoryCancelled()
        by_folder.setdefault(path.parent, []).append(path)

        broken = path.is_symlink() and not path.exists()
        try:
            size = None if broken else path.stat().st_size
        except OSError:
            size = None

        entry = {"path": str(path), "filename": path.name,
                 "folder": str(path.parent), "size": size,
                 "is_link": path.is_symlink(), "media_type": None,
                 "clean_name": None, "observations": []}

        if broken:
            entry["observations"].append(BROKEN_LINK)
            observations.append({"kind": BROKEN_LINK, "path": str(path),
                                 "detail": f"{path.name} points at something that is not there."})
        elif _is_media(path):
            result = detect(path)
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

    observations.extend(_companion_observations(by_folder))
    observations.extend(_naming_observations(by_folder))

    kinds = Counter(observation["kind"] for observation in observations)
    types = Counter(entry["media_type"] for entry in entries if entry["media_type"])
    return {
        "root": str(root),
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


def _release_identity(path: Path):
    """Which release this name refers to, or None if it says nothing usable.

    By the same detection the rest of CineSort uses, because a subtitle and
    its video rarely share a stem: "Show.S01E01.en.srt" sits beside
    "Show.S01E01.1080p.BluRay.mkv". Comparing stems reported every tagged
    library's subtitles as orphans AND every video as missing one.
    """
    result = detect(path)
    name = (result.clean_name or "").strip().lower()
    if len(name) < 2:
        return None
    episode = result.episode_info
    season = episode.season if episode else None
    number = episode.episode if episode else None
    return (name, season, number, result.year)


def _companion_observations(by_folder: dict) -> list[dict]:
    """Subtitles and artwork with nothing to belong to, and the reverse."""
    found = []
    for paths in by_folder.values():
        videos = {_release_identity(p) for p in paths
                  if p.suffix.lower() in VIDEO_EXTENSIONS} - {None}

        for path in paths:
            suffix = path.suffix.lower()
            if suffix not in COMPANION_EXTENSIONS:
                continue
            if path.stem.lower() in ARTWORK_NAMES:
                continue          # cover.jpg belongs to the folder, not a file
            if _release_identity(path) in videos:
                continue
            found.append({"kind": ORPHAN_COMPANION, "path": str(path),
                          "detail": f"{path.name} has no video beside it."})

    # A video with no subtitle in a folder where everything else has one.
    for paths in by_folder.values():
        videos = [p for p in paths if p.suffix.lower() in VIDEO_EXTENSIONS]
        if len(videos) < MIN_FOLDER_FOR_NAMING:
            continue
        subtitled = {_release_identity(p) for p in paths
                     if p.suffix.lower() in SUBTITLE_EXTENSIONS} - {None}
        if not subtitled:
            continue
        for video in videos:
            if _release_identity(video) not in subtitled:
                found.append({"kind": MISSING_SUBTITLE, "path": str(video),
                              "detail": f"{video.name} has no subtitle, "
                                        f"while others in this folder do."})
    return found


def _naming_observations(by_folder: dict) -> list[dict]:
    """Files that do not look like their neighbours.

    Only where there IS a convention to be out of step with: a folder where
    everything differs is a mixed folder, not a finding.
    """
    found = []
    for folder, paths in by_folder.items():
        media = [p for p in paths if _is_media(p)]
        if len(media) < MIN_FOLDER_FOR_NAMING:
            continue
        shapes = Counter(_name_shape(p.name) for p in media)
        majority, count = shapes.most_common(1)[0]
        if count / len(media) < NAMING_MAJORITY:
            continue
        for path in media:
            if _name_shape(path.name) != majority:
                found.append({"kind": INCONSISTENT_NAMING, "path": str(path),
                              "detail": f"{path.name} is not named like the "
                                        f"{count} other files in this folder."})
    return found
