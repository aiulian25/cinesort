"""One file's episode, chosen by a person.

A wrongly numbered file could be fixed only by shifting its whole group,
remapping rows or typing a name. A correction says "this file is these
episodes of this show" — for that file and nothing else.

It travels with the file through the review: the client sends it back with
every match, a saved review keeps it, and the file's own detected numbers
are left as they were, so reverting is deleting the correction. What it
names is checked on the server each time it is used.

  * bound to a provider and a show — positions mean nothing without them;
  * bound to the file it was made for by a scan-time version, so a file
    replaced since does not inherit a choice made for another;
  * one episode, or one continuous run within a season: that is all a
    filename can say. Anything else is held, with the reason.
"""

from pathlib import Path
from typing import Optional

from app.core import scope

PROVIDERS = ("tmdb", "tvmaze")
MAX_SHOW_ID_LENGTH = 64
MAX_POSITIONS = 50          # the longest run one file may be named for
MAX_SEASON = 200
MAX_EPISODE = 10000


def _whole(value, lowest: int, highest: int) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if lowest <= value <= highest else None


def _position(raw) -> Optional[tuple]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    season, episode = _whole(raw[0], 0, MAX_SEASON), _whole(raw[1], 1, MAX_EPISODE)
    if season is None or episode is None:
        return None
    return season, episode


def clean(raw) -> Optional[dict]:
    """The correction in `raw`, bounded and in a fixed shape — or None when
    it is not one. Unknown keys are dropped; nothing here is trusted because
    it came back from a browser or out of a saved file."""
    if not isinstance(raw, dict):
        return None
    datasource, show_id = raw.get("datasource"), raw.get("show_id")
    if datasource not in PROVIDERS:
        return None
    if isinstance(show_id, int) and not isinstance(show_id, bool):
        show_id = str(show_id)
    if not isinstance(show_id, str) or not 0 < len(show_id) <= MAX_SHOW_ID_LENGTH:
        return None
    listed = raw.get("positions")
    if not isinstance(listed, list) or not 0 < len(listed) <= MAX_POSITIONS:
        return None
    positions = [_position(item) for item in listed]
    if None in positions:
        return None
    version = raw.get("version")
    return {
        **({"version": version} if isinstance(version, str) and 0 < len(version) <= 160 else {}),
        "datasource": datasource,
        "show_id": show_id,
        "positions": [list(position) for position in sorted(set(positions))],
        "size": _whole(raw.get("size"), 0, 2 ** 62),
    }


def file_version(info) -> str:
    """Keep inode and nanosecond precision through browser JSON."""
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def made_for(correction: dict, path: Path) -> bool:
    """Compare with disk, never with a second copy of the scan response."""
    if not scope.permits(path):
        return False
    try:
        info = path.stat()
    except (OSError, ValueError):
        return False
    return (correction["size"] == info.st_size
            and correction.get("version") == file_version(info))


def label(position) -> str:
    return f"S{position[0]:02d}E{position[1]:02d}"


def as_run(correction: dict) -> tuple:
    """((season, first episode, last episode), None) for a choice a filename
    can express, else (None, why not)."""
    positions = [tuple(position) for position in correction["positions"]]
    seasons = {season for season, _episode in positions}
    episodes = [episode for _season, episode in positions]
    continuous = episodes == list(range(episodes[0], episodes[0] + len(episodes)))
    if len(seasons) == 1 and continuous:
        return (positions[0][0], episodes[0], episodes[-1]), None
    chosen = ", ".join(label(position) for position in positions)
    return None, (f"The chosen episodes ({chosen}) are not one continuous run in one "
                  f"season — a file can be named for one episode or for a run like "
                  f"E03-E04. Choose again, or split the file.")
