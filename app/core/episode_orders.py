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
import threading
import io
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from app.core.config import config_file, preserve_before_rewrite, write_private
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

# TMDb's episode group types, as its API documents them.
ABSOLUTE_GROUP_TYPE = 2
GROUP_TYPE_NAMES = {1: "Original air date", 2: "Absolute", 3: "DVD", 4: "Digital",
                    5: "Story arc", 6: "Production", 7: "TV"}
UNKNOWN_GROUP_TYPE = "Alternate"
# Within an episode group, the group ordered 0 is its specials.
SPECIALS_GROUP_ORDER = 0
MAX_GROUP_ID_LENGTH = 64
PROVIDER_NAME_SUFFIX = " (TMDb)"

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


def _whole(value, where):
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,18}", value.strip()):
        return int(value)
    raise OrderError(f"{where}: positions and versions must be whole numbers.")


def _check_target(season, episode, where: str) -> tuple[int, int]:
    season, episode = _whole(season, where), _whole(episode, where)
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
    if not isinstance(rows, (list, tuple)):
        raise OrderError("An order needs a list of entries.")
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
            from_season = None if raw_season in (None, "", "-") else _whole(raw_season, where)
            from_episode = _whole(row.get("from_episode"), where)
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
        entry = {"from_season": from_season, "from_episode": from_episode,
                 "season": season, "episode": episode}
        # The provider's own id for the aired episode, where the map came
        # from a provider: numbers get renumbered, an id does not.
        episode_id = row.get("episode_id")
        if isinstance(episode_id, int) and not isinstance(episode_id, bool) and episode_id > 0:
            entry["episode_id"] = episode_id
        entries.append(entry)
    return entries


# ── Orders a provider publishes ───────────────────────────────────────────

def group_type_name(group_type) -> str:
    return GROUP_TYPE_NAMES.get(group_type, UNKNOWN_GROUP_TYPE)


def _ordered(items) -> list:
    """The dict items of a provider list, by their documented `order`."""
    usable = [item for item in (items or []) if isinstance(item, dict)]
    return sorted(usable, key=lambda item: item.get("order") or 0)


def _numbered_groups(groups: list, group_type) -> set:
    """Indexes of the groups an ABSOLUTE order counts straight through. Its
    specials group (order 0, when there are other groups) keeps season 0."""
    if group_type != ABSOLUTE_GROUP_TYPE:
        return set()
    counted = {index for index, group in enumerate(groups)
               if (group.get("order") or 0) != SPECIALS_GROUP_ORDER}
    return counted or set(range(len(groups)))


def rows_from_group(detail: dict, show_id) -> tuple[list[dict], int]:
    """(rows for validate_entries, episodes left out) for one TMDb episode
    group.

    The source position is where the GROUP puts an episode: its group's
    `order` is the season and the episode's own zero-based `order`, plus
    one, is the number within it. An absolute order has no seasons: its
    episodes are counted straight through, as files numbered that way are.
    The target is the aired position the same record carries
    (`season_number`, `episode_number`).

    An episode that names another show refuses the whole group: an order for
    one show says nothing about any other. An episode with no usable aired
    number is left out and counted.
    """
    groups = _ordered((detail or {}).get("groups"))
    counted_through = _numbered_groups(groups, (detail or {}).get("type"))
    rows, left_out, running = [], 0, 0
    for index, group in enumerate(groups):
        for episode in _ordered(group.get("episodes")):
            owner = episode.get("show_id")
            if owner is not None and str(owner) != str(show_id):
                raise OrderError("This order lists an episode of another show "
                                 f"({owner}) — it cannot be used for this one.")
            if index in counted_through:
                running += 1
                source = (None, running)
            else:
                source = (group.get("order") or 0, (episode.get("order") or 0) + 1)
            season, number = episode.get("season_number"), episode.get("episode_number")
            if not isinstance(season, int) or not isinstance(number, int) or number < 1:
                left_out += 1
                continue
            rows.append({"from_season": source[0], "from_episode": source[1],
                         "season": season, "episode": number,
                         "episode_id": episode.get("id"),
                         "title": episode.get("name") or ""})
    return rows, left_out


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
            try:
                parse_position(fields[0])
            except OrderError:
                continue        # header, not a numbered source with a bad target
        try:
            parse_position(fields[0])
        except OrderError as exc:
            raise OrderError(f"line {number}: {exc}")
        rows.append({"from": fields[0], "season": fields[1], "episode": fields[2]})
    if not rows:
        raise OrderError("Nothing to import — the file holds no entries.")
    return rows


def load(*, writing=False) -> dict:
    """Every stored order. A malformed or hand-truncated file degrades to "no
    orders" rather than failing a match, exactly as aliases.json does."""
    path = orders_file()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        if writing:
            raise
        return {}
    except (ValueError, RecursionError):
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
            version = _whole(order.get("version", 1), "order version")
            if version < 1:
                continue
            entries = validate_entries(order.get("entries"))
        except OrderError:
            continue        # one unusable map does not discard the others
        orders[str(name)[:MAX_NAME_LENGTH]] = {
            "entries": entries,
            "version": version,
            "provenance": str(order.get("provenance") or "")[:MAX_PROVENANCE_LENGTH],
            "updated": str(order.get("updated") or "")[:32],
            **_group_fields(order),
        }
    if not orders:
        return None
    active = show.get("active")
    active = active if isinstance(active, str) and active in orders else None
    return {"active": active, "orders": orders}


def _group_fields(order: dict) -> dict:
    """Which provider group an order was imported from, when it was."""
    group_id = order.get("group_id")
    if not group_id:
        return {}
    return {"group_id": str(group_id)[:MAX_GROUP_ID_LENGTH],
            "group_type": order.get("group_type") if isinstance(order.get("group_type"), int)
            else None}


def _write_lock():
    """Held across load -> change -> write, between processes as well as
    threads: see jobs.store_lock for what losing that cost."""
    return store_lock(orders_file()).hold(STORE_LOCK_TIMEOUT, "episode-order write")


def _write(shows: dict) -> None:
    path = orders_file()
    path.parent.mkdir(parents=True, exist_ok=True)

    def recognized(raw):
        if "schema" in raw or "version" in raw:
            raise OrderError("Unsupported episode order format. Open it with a compatible CineSort.")
        return len(raw) <= MAX_SHOWS and all(
            key and row is not None and _clean_show(row) == row for key, row in raw.items())

    preserve_before_rewrite(path, recognized)
    write_private(path, json.dumps(shows, indent=2))


def for_show(source: str, show_id) -> dict:
    """The orders stored for one show, and which of them is active."""
    key = show_key(source, show_id)
    if not key:
        return {"active": None, "orders": {}}
    return load().get(key) or {"active": None, "orders": {}}


def _stored(show: dict, name: str, entries: list, provenance: str,
            group: Optional[dict] = None) -> dict:
    """Put one order into `show` under `name`, as its next version."""
    previous = show["orders"].get(name)
    show["orders"][name] = {
        "entries": entries,
        "version": int((previous or {}).get("version") or 0) + 1,
        "provenance": (provenance or MANUAL_PROVENANCE).strip()[:MAX_PROVENANCE_LENGTH],
        "updated": datetime.now().isoformat(timespec="seconds"),
        **_group_fields(group or {}),
    }
    return show["orders"][name]


def _room_for(shows: dict, show: dict, name: str) -> None:
    if name not in show["orders"] and len(show["orders"]) >= MAX_ORDERS_PER_SHOW:
        raise OrderError(f"This show already has {MAX_ORDERS_PER_SHOW} orders — "
                         f"delete one first.")
    if len(shows) > MAX_SHOWS:
        raise OrderError(f"At most {MAX_SHOWS} shows can carry orders.")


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
        shows = load(writing=True)
        show = shows.setdefault(key, {"active": None, "orders": {}})
        _room_for(shows, show, name)
        order = _stored(show, name, entries, provenance)
        if activate:
            show["active"] = name
        _write(shows)
        return order


def name_of_group(show: dict, group_id: str) -> Optional[str]:
    """The name this show's copy of a provider group is stored under."""
    return next((name for name, order in show["orders"].items()
                 if order.get("group_id") == group_id), None)


def _name_for_group(show: dict, group: dict) -> str:
    """Where to store a provider group: where it already is, else under its
    own name — and never over a map that came from somewhere else. A CSV
    someone built by hand is not replaced because a provider happens to use
    the same name."""
    existing = name_of_group(show, group["id"])
    if existing:
        return existing
    name = (group.get("name") or "").strip() or f"{group_type_name(group.get('type'))} order"
    name = name[:MAX_NAME_LENGTH]
    if name not in show["orders"]:
        return name
    marked = name[:MAX_NAME_LENGTH - len(PROVIDER_NAME_SUFFIX)] + PROVIDER_NAME_SUFFIX
    if marked in show["orders"]:
        raise OrderError(f"This show already has orders named {name!r} and {marked!r} "
                         f"that did not come from this provider order — delete or rename one.")
    return marked


def save_provider_order(source: str, show_id, group: dict, rows,
                        activate: bool = False) -> dict:
    """Store, or refresh, the order imported from one provider group:
    {"name", "unchanged", **order}.

    `group` is its summary — id, name, type. A refresh that finds the same
    entries keeps the stored version: the version says the MAP changed, and
    history records it against every rename.
    """
    key = show_key(source, show_id)
    if not key or not group.get("id"):
        raise OrderError("An order must name the provider, the show and the group it came from.")
    entries = validate_entries(rows)
    provenance = f"TMDb episode group {group['id']} ({group_type_name(group.get('type'))})"

    with _write_lock():
        shows = load(writing=True)
        show = shows.setdefault(key, {"active": None, "orders": {}})
        name = _name_for_group(show, group)
        _room_for(shows, show, name)
        previous = show["orders"].get(name)
        unchanged = bool(previous) and previous["entries"] == entries
        order = previous if unchanged else _stored(
            show, name, entries, provenance,
            {"group_id": group["id"], "group_type": group.get("type")})
        if activate:
            show["active"] = name
        _write(shows)
        return {"name": name, "unchanged": unchanged, **order}


def activate(source: str, show_id, name: Optional[str]) -> bool:
    """Make one order the active one for a show, or None for aired order.
    False when there is nothing by that name to activate."""
    key = show_key(source, show_id)
    with _write_lock():
        shows = load(writing=True)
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
        shows = load(writing=True)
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


class OrderSnapshot:
    """One lazy, read-only view shared by stored rows and concurrent groups."""

    def __init__(self):
        self._orders = None
        self._lock = threading.Lock()

    def active_order(self, source, show_id):
        key = show_key(source, show_id)
        if not key:
            return None
        if self._orders is None:
            with self._lock:
                if self._orders is None:
                    self._orders = self._index(load())
        return self._orders.get(key)

    @staticmethod
    def _index(shows):
        result = {}
        for key, show in shows.items():
            name = show.get("active")
            order = show["orders"].get(name)
            if order:
                positions = {(e["from_season"], e["from_episode"]): (e["season"], e["episode"])
                             for e in order["entries"]}
                result[key] = {**order, "name": name, "_positions": positions}
        return result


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

    positions = (order or {}).get("_positions")
    if positions is not None:
        return next((positions[key] for key in wanted if key in positions), None)
    for key in wanted:
        for entry in entries:
            if (entry["from_season"], entry["from_episode"]) == key:
                return entry["season"], entry["episode"]
    return None
