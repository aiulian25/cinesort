"""Alternate episode orders — "this release numbers them differently".

Anime and DVD releases are numbered in an order the provider does not
publish: a file called `Show - 12.mkv` is S02E05 in the DVD order and
something else entirely in the aired order the provider returns. The
detector reads what the filename says, the matcher looks that up in the
aired list, and the result is a confident rename onto the wrong episode.

What exists already does not solve it. **Shift episode numbers** applies one
offset to one group in one browser tab: it is lost on reload, cannot express
a per-episode mapping, and the CLI and watch rules never see it. An absolute
number is a computed ordinal over the aired order (see FIX-018), so it cannot
express a different order either — it IS the aired order, counted.

So an order is stated explicitly, per show, and nothing is guessed:

  * a map is a list of source positions and the aired position each one
    means, imported from a CSV or written by hand;
  * it is tied to one provider show (`source:show_id`), because an order for
    a show says nothing about any other;
  * it applies only when it has been **activated** for that show. Aired
    order remains the default, and a watch rule renames in the alternate
    order only after someone associated the map with the show;
  * duplicate source positions and two sources claiming one target are
    refused at save time rather than becoming a review item later — a map
    that contradicts itself has no correct interpretation to review;
  * a file whose position the active map does not mention is held for
    review. Falling back to the aired order would be a silent guess, which
    is the behaviour this exists to remove.

Each save bumps a version and records where the map came from, so history —
which stores the name and version with the rename — can answer "which order
produced this name?" years later.
"""

import csv
import io
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from app.core.config import config_file, write_private
from app.core.jobs import STORE_LOCK_TIMEOUT, store_lock

# Bounds. A show has tens of episodes, not thousands, and the file is read on
# every match — an unbounded one is a hand-edit away from a slow rename.
MAX_ENTRIES = 2000
MAX_ORDERS_PER_SHOW = 20
MAX_SHOWS = 500
MAX_NAME_LENGTH = 60
MAX_PROVENANCE_LENGTH = 200

MAX_SEASON = 200
MAX_EPISODE = 10000

KEY_SEPARATOR = ":"
MANUAL_PROVENANCE = "entered by hand"

# "S01E05", "1x05", "s1e5" — a source position that names its season.
SEASON_EPISODE = re.compile(r"^s(?:eason\s*)?(\d{1,3})\s*(?:e|x|ep|episode\s*)(\d{1,4})$",
                            re.IGNORECASE)
BARE_EPISODE = re.compile(r"^(\d{1,4})$")
LOOSE_SEASON_EPISODE = re.compile(r"^(\d{1,3})x(\d{1,4})$")

CSV_COLUMNS = 3


class OrderError(ValueError):
    """A map that cannot be stored, with a message naming the offending row.
    A ValueError subclass so the request validators report it as they already
    report every other bad input."""


def orders_file() -> Path:
    return config_file().parent / "episode_orders.json"


def show_key(source: str, show_id) -> str:
    """Which show an order belongs to. Empty when either half is missing —
    callers must treat that as "no order possible", never as a wildcard."""
    source = (source or "").strip().lower()
    identifier = str(show_id or "").strip()
    if not source or not identifier:
        return ""
    return f"{source}{KEY_SEPARATOR}{identifier}"


def parse_position(text: str) -> tuple[Optional[int], int]:
    """A source position as (season, episode); season None means an absolute
    number, which is how an anime release names a file."""
    text = (text or "").strip()
    match = SEASON_EPISODE.match(text) or LOOSE_SEASON_EPISODE.match(text)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = BARE_EPISODE.match(text)
    if match:
        return None, int(match.group(1))
    raise OrderError(f"{text!r} is not a position — use S01E05, 1x05 or a bare "
                     f"number for absolute numbering.")


def format_position(season: Optional[int], episode: int) -> str:
    if season is None:
        return str(episode)
    return f"S{season:02d}E{episode:02d}"


def _check_target(season, episode, where: str) -> tuple[int, int]:
    try:
        season, episode = int(season), int(episode)
    except (TypeError, ValueError):
        raise OrderError(f"{where}: the target season and episode must be whole numbers.")
    if not 0 <= season <= MAX_SEASON:
        raise OrderError(f"{where}: season {season} is out of range (0–{MAX_SEASON}).")
    if not 1 <= episode <= MAX_EPISODE:
        raise OrderError(f"{where}: episode {episode} is out of range (1–{MAX_EPISODE}).")
    return season, episode


def validate_entries(rows) -> list[dict]:
    """The entries of a map, checked as a whole.

    Row-level checks cannot catch what actually breaks a rename: two rows
    claiming the same source position (which one wins?) or two sources
    pointing at one aired episode (two files, one destination). Both are
    refused here, where there is still a person to tell.
    """
    rows = list(rows or [])
    if not rows:
        raise OrderError("An order needs at least one entry.")
    if len(rows) > MAX_ENTRIES:
        raise OrderError(f"An order holds at most {MAX_ENTRIES} entries ({len(rows)} given).")

    entries, sources, targets = [], {}, {}
    for index, row in enumerate(rows, start=1):
        where = f"entry {index}"
        if not isinstance(row, dict):
            raise OrderError(f"{where}: expected an entry, got {type(row).__name__}.")

        if "from" in row:
            from_season, from_episode = parse_position(str(row.get("from")))
        else:
            raw_season = row.get("from_season")
            from_season = None if raw_season in (None, "", "-") else int(raw_season)
            try:
                from_episode = int(row.get("from_episode"))
            except (TypeError, ValueError):
                raise OrderError(f"{where}: the source position is missing.")
        if not 1 <= from_episode <= MAX_EPISODE:
            raise OrderError(f"{where}: source episode {from_episode} is out of "
                             f"range (1–{MAX_EPISODE}).")
        if from_season is not None and not 0 <= from_season <= MAX_SEASON:
            raise OrderError(f"{where}: source season {from_season} is out of "
                             f"range (0–{MAX_SEASON}).")

        season, episode = _check_target(row.get("season"), row.get("episode"), where)

        source = (from_season, from_episode)
        if source in sources:
            raise OrderError(f"{where}: {format_position(*source)} is already mapped on "
                             f"entry {sources[source]} — a position cannot mean two episodes.")
        target = (season, episode)
        if target in targets:
            raise OrderError(f"{where}: S{season:02d}E{episode:02d} is already the target of "
                             f"entry {targets[target]} — two files would get one name.")
        sources[source] = index
        targets[target] = index
        entries.append({"from_season": from_season, "from_episode": from_episode,
                        "season": season, "episode": episode})
    return entries


def parse_csv(text: str) -> list[dict]:
    """`source, season, episode` per line. A header row is optional, blank
    lines and `#` comments are ignored, and an error names the line number
    rather than the row index, because that is what a spreadsheet shows."""
    rows = []
    for number, raw in enumerate(io.StringIO(text or ""), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = next(csv.reader([line]), [])
        fields = [field.strip() for field in fields]
        if len(fields) < CSV_COLUMNS:
            raise OrderError(f"line {number}: expected "
                             f"\"source, season, episode\", got {line!r}.")
        if number == 1 and not fields[1].lstrip("-").isdigit():
            continue        # a header row, named however the author liked
        try:
            parse_position(fields[0])
        except OrderError as exc:
            raise OrderError(f"line {number}: {exc}")
        rows.append({"from": fields[0], "season": fields[1], "episode": fields[2]})
    if not rows:
        raise OrderError("Nothing to import — the file holds no entries.")
    return rows


def load() -> dict:
    """Every stored order. A malformed or hand-truncated file degrades to "no
    orders" rather than failing a match, exactly as aliases.json does."""
    path = orders_file()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}

    shows = {}
    for key, show in list(raw.items())[:MAX_SHOWS]:
        cleaned = _clean_show(show)
        if key and cleaned:
            shows[str(key)] = cleaned
    return shows


def _clean_show(show) -> Optional[dict]:
    if not isinstance(show, dict) or not isinstance(show.get("orders"), dict):
        return None
    orders = {}
    for name, order in list(show["orders"].items())[:MAX_ORDERS_PER_SHOW]:
        if not isinstance(order, dict):
            continue
        try:
            entries = validate_entries(order.get("entries"))
        except OrderError:
            continue        # one unusable map does not discard the others
        orders[str(name)[:MAX_NAME_LENGTH]] = {
            "entries": entries,
            "version": int(order.get("version") or 1),
            "provenance": str(order.get("provenance") or "")[:MAX_PROVENANCE_LENGTH],
            "updated": str(order.get("updated") or "")[:32],
        }
    if not orders:
        return None
    active = show.get("active")
    active = str(active) if active in orders else None
    return {"active": active, "orders": orders}


def _write_lock():
    """Held across load -> change -> write, between processes as well as
    threads: see jobs.store_lock for what losing that cost."""
    return store_lock(orders_file()).hold(STORE_LOCK_TIMEOUT, "episode-order write")


def _write(shows: dict) -> None:
    path = orders_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private(path, json.dumps(shows, indent=2))


def for_show(source: str, show_id) -> dict:
    """The orders stored for one show, and which of them is active."""
    key = show_key(source, show_id)
    if not key:
        return {"active": None, "orders": {}}
    return load().get(key) or {"active": None, "orders": {}}


def save_order(source: str, show_id, name: str, rows, provenance: str = "",
               activate: bool = False) -> dict:
    """Store one named order for one show, bumping its version.

    Raises OrderError when the map cannot be stored — a caller never ends up
    with a half-written order, because the entries are validated before
    anything is read from disk.
    """
    key = show_key(source, show_id)
    if not key:
        raise OrderError("An order must name the provider and the show it belongs to.")
    name = (name or "").strip()[:MAX_NAME_LENGTH]
    if not name:
        raise OrderError("An order needs a name, e.g. \"DVD order\".")
    entries = validate_entries(rows)

    with _write_lock():
        shows = load()
        show = shows.setdefault(key, {"active": None, "orders": {}})
        previous = show["orders"].get(name)
        if previous is None and len(show["orders"]) >= MAX_ORDERS_PER_SHOW:
            raise OrderError(f"This show already has {MAX_ORDERS_PER_SHOW} orders — "
                             f"delete one first.")
        if len(shows) > MAX_SHOWS:
            raise OrderError(f"At most {MAX_SHOWS} shows can carry orders.")

        show["orders"][name] = {
            "entries": entries,
            "version": int((previous or {}).get("version") or 0) + 1,
            "provenance": (provenance or MANUAL_PROVENANCE).strip()[:MAX_PROVENANCE_LENGTH],
            "updated": datetime.now().isoformat(timespec="seconds"),
        }
        if activate:
            show["active"] = name
        _write(shows)
        return show["orders"][name]


def activate(source: str, show_id, name: Optional[str]) -> bool:
    """Make one order the active one for a show, or None for aired order.
    False when there is nothing by that name to activate."""
    key = show_key(source, show_id)
    with _write_lock():
        shows = load()
        show = shows.get(key)
        if not show:
            return False
        if name is not None and name not in show["orders"]:
            return False
        show["active"] = name
        _write(shows)
    return True


def forget(source: str, show_id, name: str) -> bool:
    """Drop one order. Deleting the active one returns the show to aired
    order rather than leaving it pointing at nothing."""
    key = show_key(source, show_id)
    with _write_lock():
        shows = load()
        show = shows.get(key)
        if not show or name not in show["orders"]:
            return False
        del show["orders"][name]
        if show.get("active") == name:
            show["active"] = None
        if not show["orders"]:
            del shows[key]
        _write(shows)
    return True


def active_order(source: str, show_id) -> Optional[dict]:
    """The order to rename this show by, or None for the provider's aired
    order. Returns the stored map plus its name, so a caller can record which
    order produced a name."""
    show = for_show(source, show_id)
    name = show.get("active")
    if not name:
        return None
    order = show["orders"].get(name)
    if not order:
        return None
    return {"name": name, **order}


def remap(order: dict, season, episode, absolute) -> Optional[tuple[int, int]]:
    """Where this file's numbering lands in the aired order, or None when the
    map does not mention it.

    An explicit season/episode is looked up first: a file that says S02E05
    is making a claim about the source order, and the absolute number the
    detector also computed is weaker evidence about the same file.
    """
    entries = (order or {}).get("entries") or []
    wanted = []
    if season is not None and episode is not None:
        wanted.append((int(season), int(episode)))
    if absolute is not None:
        wanted.append((None, int(absolute)))
    if episode is not None and season is None:
        # A bare number in the map means absolute numbering, and a file
        # detected as "Show - 12" carries episode 12 with no season. With a
        # season the episode is a number WITHIN it: looked up as an absolute
        # row, Show.S01E12 was renamed to whatever "absolute 12" meant — and
        # pinned past the confidence gate, because an order supplied it.
        wanted.append((None, int(episode)))

    for key in wanted:
        for entry in entries:
            if (entry["from_season"], entry["from_episode"]) == key:
                return entry["season"], entry["episode"]
    return None
