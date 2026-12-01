"""Alternate episode orders — FEAT-012.

The failure this prevents is a confident rename onto the wrong episode: an
anime rip numbered 12 is S02E05 in the DVD order, and the aired list the
provider returns has an S01E12 that fits perfectly. So what matters here is
not that a map can be stored, but that:

  * a map that contradicts itself is refused at save time, naming the row —
    duplicate source positions and two sources claiming one aired episode
    both have no correct interpretation to review later;
  * aired order stays the default: an order that exists but was never
    activated changes nothing;
  * a position the active map does not mention is HELD, not quietly renamed
    by the aired order — the silent fallback is the bug;
  * the name and version of the order travel with the match, so history can
    answer "which order produced this?" after the map has changed;
  * a hand-edited or truncated file degrades to "no orders", never a crash
    in the middle of a match.

No network: the provider client is a stub, and the store is redirected at a
disposable directory.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.api.tmdb import TMDbResult                   # noqa: E402
from app.core import episode_orders                   # noqa: E402
from app.core.cache import provider_cache             # noqa: E402
import app.main as main                               # noqa: E402

SHOW_ID = "1396"
SOURCE = "tmdb"


# ── Stub provider: one show whose AIRED order is two seasons of three ─────

class StubEpisode:
    def __init__(self, season, episode, title):
        self.season, self.episode, self.title = season, episode, title
        self.air_date = f"20{10 + season:02d}-01-{episode:02d}"
        self.overview = ""


AIRED = {1: [StubEpisode(1, 1, "One"), StubEpisode(1, 2, "Two"), StubEpisode(1, 3, "Three")],
         2: [StubEpisode(2, 1, "Four"), StubEpisode(2, 2, "Five"), StubEpisode(2, 3, "Six")]}


class StubTMDb:
    enabled = True

    async def get_tv_details(self, tv_id):
        return {"name": "Test Show", "first_air_date": "2010-01-01",
                "poster_path": "/p.jpg",
                "seasons": [{"season_number": 1}, {"season_number": 2}]}

    async def get_tv_season(self, tv_id, season):
        return AIRED.get(season, [])

    async def get_tv_external_ids(self, tv_id):
        return {"imdb_id": "tt0000001"}

    async def search_tv(self, query, year=None):
        """Findable by title, so a test can exercise the path where the show
        was NOT pinned by id — which is the only way to tell whether the
        order itself carries the consent."""
        return [TMDbResult(id=int(SHOW_ID), title="Test Show", year=2010, overview="",
                           poster_path=None, media_type="tv", vote_average=8.0)]

    async def search_movie(self, query, year=None):
        return []


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """A disposable config dir and a stubbed provider. episode_orders.json is
    written by these tests, so it must never land in ~/.config/cinesort."""
    provider_cache.clear()
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "tmdb", StubTMDb())
    monkeypatch.setattr(main, "cached", lambda key, factory: factory())
    yield
    provider_cache.clear()


def anime_file(number, path=None):
    """What the scanner produces for "Show - 12.mkv": an absolute number and
    no season, which is exactly the shape an alternate order has to fix."""
    path = path or f"/media/tv/Test Show - {number:02d}.mkv"
    return {"path": path, "filename": Path(path).name, "media_type": "series",
            "clean_name": "Test Show", "season": None, "episode": number,
            "absolute": number, "year": None}


def run_match(**kwargs):
    """The show is pinned by id AND name: `selected_show_id` alone has no
    effect without the name, which is a separate finding of its own."""
    kwargs.setdefault("selected_show_name", "Test Show")
    request = main.MatchRequest(**kwargs)
    return asyncio.run(main._match_files_impl(request, progress={}))


def dvd_order(activate=True):
    """A DVD order that deliberately disagrees with the aired absolute
    numbering: absolute 4–6 are aired S02E01–03 by the existing cumulative
    count, and this map says they are S01E01–03. A fixture that agreed with
    the aired order would pass whether the map was consulted or not.""" 
    return episode_orders.save_order(
        SOURCE, SHOW_ID, "DVD order",
        [{"from": "4", "season": 1, "episode": 1},
         {"from": "5", "season": 1, "episode": 2},
         {"from": "6", "season": 1, "episode": 3}],
        provenance="test", activate=activate)


# ── Validation: a map that contradicts itself is refused, not reviewed ────

def test_two_rows_claiming_one_source_position_are_refused():
    with pytest.raises(episode_orders.OrderError) as error:
        episode_orders.validate_entries([{"from": "4", "season": 2, "episode": 1},
                                         {"from": "4", "season": 2, "episode": 2}])
    assert "already mapped" in str(error.value)
    assert "entry 1" in str(error.value)


def test_two_sources_claiming_one_aired_episode_are_refused():
    """Two files would be renamed to one name — a conflict the planner would
    catch far later, with the map already stored and active."""
    with pytest.raises(episode_orders.OrderError) as error:
        episode_orders.validate_entries([{"from": "4", "season": 2, "episode": 1},
                                         {"from": "5", "season": 2, "episode": 1}])
    assert "two files would get one name" in str(error.value).lower()


def test_an_empty_order_is_refused():
    with pytest.raises(episode_orders.OrderError):
        episode_orders.validate_entries([])


@pytest.mark.parametrize("row", [
    {"from": "4", "season": 2, "episode": 0},
    {"from": "4", "season": -1, "episode": 1},
    {"from": "4", "season": 2, "episode": "two"},
    {"from": "0", "season": 2, "episode": 1},
])
def test_out_of_range_positions_are_refused(row):
    with pytest.raises(episode_orders.OrderError):
        episode_orders.validate_entries([row])


def test_a_position_that_is_not_a_position_says_what_one_looks_like():
    with pytest.raises(episode_orders.OrderError) as error:
        episode_orders.parse_position("episode four")
    assert "S01E05" in str(error.value)


@pytest.mark.parametrize("text,expected", [
    ("S01E05", (1, 5)), ("s1e5", (1, 5)), ("1x05", (1, 5)),
    ("12", (None, 12)), ("Season 2 Episode 3", (2, 3)),
])
def test_positions_are_read_the_way_people_write_them(text, expected):
    assert episode_orders.parse_position(text) == expected


# ── CSV import ───────────────────────────────────────────────────────────

def test_a_csv_with_a_header_and_comments_imports():
    rows = episode_orders.parse_csv(
        "source,season,episode\n"
        "# the DVD order, from the sleeve\n"
        "\n"
        "4,2,1\n"
        "S01E05,2,2\n")
    assert len(rows) == 2
    assert episode_orders.validate_entries(rows)[0]["from_season"] is None


def test_a_bad_csv_row_names_its_line_number():
    """A spreadsheet shows line numbers, so an error that says "entry 2" sends
    the author looking in the wrong place."""
    with pytest.raises(episode_orders.OrderError) as error:
        episode_orders.parse_csv("source,season,episode\n4,2,1\nnonsense,2,2\n")
    assert "line 3" in str(error.value)


def test_a_csv_with_too_few_columns_is_refused():
    with pytest.raises(episode_orders.OrderError) as error:
        episode_orders.parse_csv("4,2\n")
    assert "line 1" in str(error.value)


def test_an_empty_csv_is_refused():
    with pytest.raises(episode_orders.OrderError):
        episode_orders.parse_csv("# nothing but a comment\n")


# ── Storage: versions, provenance, activation, survival ──────────────────

def test_saving_the_same_name_bumps_the_version():
    first = dvd_order()
    assert first["version"] == 1
    second = episode_orders.save_order(SOURCE, SHOW_ID, "DVD order",
                                       [{"from": "4", "season": 1, "episode": 1}])
    assert second["version"] == 2
    assert second["provenance"] == episode_orders.MANUAL_PROVENANCE


def test_an_order_survives_a_restart():
    """Nothing is cached in the process: a fresh read of the file is what the
    next match does, and it must find the same map."""
    dvd_order()
    reloaded = episode_orders.active_order(SOURCE, SHOW_ID)
    assert reloaded["name"] == "DVD order"
    assert len(reloaded["entries"]) == 3
    assert episode_orders.orders_file().is_file()


def test_an_order_belongs_to_one_show_only():
    dvd_order()
    assert episode_orders.active_order(SOURCE, "999") is None
    assert episode_orders.active_order("tvmaze", SHOW_ID) is None


def test_an_order_that_was_never_activated_does_not_apply():
    dvd_order(activate=False)
    assert episode_orders.active_order(SOURCE, SHOW_ID) is None


def test_activating_a_name_that_does_not_exist_fails():
    dvd_order()
    assert episode_orders.activate(SOURCE, SHOW_ID, "Netflix order") is False
    assert episode_orders.active_order(SOURCE, SHOW_ID)["name"] == "DVD order"


def test_deleting_the_active_order_returns_the_show_to_aired_order():
    dvd_order()
    assert episode_orders.forget(SOURCE, SHOW_ID, "DVD order") is True
    assert episode_orders.active_order(SOURCE, SHOW_ID) is None


def test_a_truncated_file_degrades_to_no_orders():
    dvd_order()
    episode_orders.orders_file().write_text('{"tmdb:1396": {"orders": {"DVD ord')
    assert episode_orders.load() == {}
    assert episode_orders.active_order(SOURCE, SHOW_ID) is None


def test_one_unusable_map_does_not_discard_the_others():
    dvd_order()
    stored = json.loads(episode_orders.orders_file().read_text())
    stored["tmdb:1396"]["orders"]["Broken"] = {"entries": [{"from": "x"}], "version": 1}
    episode_orders.orders_file().write_text(json.dumps(stored))
    orders = episode_orders.for_show(SOURCE, SHOW_ID)["orders"]
    assert "DVD order" in orders and "Broken" not in orders


def test_the_file_is_written_owner_only():
    """It names shows the user watches, which is not something to leave
    world-readable even though it holds no credential."""
    dvd_order()
    assert episode_orders.orders_file().stat().st_mode & 0o077 == 0


# ── Remapping ────────────────────────────────────────────────────────────

def test_an_explicit_season_and_episode_beat_a_computed_absolute_number():
    """FIX-018: the absolute number is a computed ordinal. When the filename
    states S01E02 the map's S01E02 row is the one that applies, even though
    an absolute row also matches the same file."""
    order = {"entries": episode_orders.validate_entries([
        {"from": "S01E02", "season": 2, "episode": 1},
        {"from": "7", "season": 2, "episode": 2}])}
    assert episode_orders.remap(order, 1, 2, 7) == (2, 1)


def test_a_position_outside_the_map_remaps_to_nothing():
    order = {"entries": episode_orders.validate_entries(
        [{"from": "4", "season": 2, "episode": 1}])}
    assert episode_orders.remap(order, None, 9, 9) is None


# ── The match path: what a rename actually does ──────────────────────────

def test_aired_order_is_the_default():
    """No map at all: absolute 4 is the aired S02E01 by the existing
    cumulative numbering, and nothing about that changes."""
    result = run_match(files=[anime_file(2)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]
    assert result["matched"] is True
    assert result["metadata"]["episode_order"] is None


def test_an_active_order_renames_to_the_mapped_episode():
    dvd_order()
    result = run_match(files=[anime_file(5)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]
    assert result["matched"] is True
    # Aired absolute 5 is S02E02 "Five"; the map says S01E02 "Two".
    assert (result["metadata"]["season"], result["metadata"]["episode"]) == (1, 2)
    assert result["metadata"]["title"] == "Two"


def test_the_order_name_and_version_travel_with_the_match():
    """history.HistoryEntry stores `metadata` with the rename, so this is what
    answers "which order produced this name?" after the map has changed."""
    dvd_order()
    episode_orders.save_order(SOURCE, SHOW_ID, "DVD order",
                              [{"from": "5", "season": 1, "episode": 2}],
                              activate=True)
    result = run_match(files=[anime_file(5)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]
    assert result["metadata"]["episode_order"] == {"name": "DVD order", "version": 2}
    assert result["metadata"]["show_id"] == SHOW_ID


def test_a_position_the_order_does_not_mention_is_held_not_guessed():
    """The silent fallback is the whole bug: absolute 2 exists in the aired
    list as S01E02, so without this the file renames confidently under an
    order that never mentioned it."""
    dvd_order()
    result = run_match(files=[anime_file(2)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]
    assert result["matched"] is False
    assert "DVD order" in result["reason"]
    assert "aired order" in result["reason"]


def test_one_unmapped_file_does_not_hold_its_mapped_neighbours():
    dvd_order()
    results = run_match(files=[anime_file(4), anime_file(2), anime_file(6)],
                        datasource=SOURCE, selected_show_id=SHOW_ID)["results"]
    by_name = {Path(r["original"]).name: r for r in results}
    assert by_name["Test Show - 04.mkv"]["matched"] is True
    assert by_name["Test Show - 06.mkv"]["matched"] is True
    assert by_name["Test Show - 02.mkv"]["matched"] is False


def test_a_mapped_episode_is_flagged_pinned_with_an_honest_score():
    """The filename's numbering disagrees with the episode the map chose —
    that disagreement IS the reason the map exists — so the score drops. The
    selection must not: the confidence gate deselects weak guesses, and a
    position someone wrote into a map is a decision. Same standing as an
    explicit show pick (F4/F5).

    The show is found by title here, NOT pinned by id, so the flag can only
    have come from the order.
    """
    dvd_order()
    result = run_match(files=[anime_file(5)], datasource=SOURCE)["results"][0]
    assert result["matched"] is True
    assert result["pinned"] is True
    assert result["score"] < 0.9


def test_aired_order_does_not_pin_anything():
    """The guard for the test above: without a map the same unpinned route
    leaves `pinned` false, so the flag is not simply always set."""
    result = run_match(files=[anime_file(5)], datasource=SOURCE)["results"][0]
    assert result["matched"] is True
    assert result["pinned"] is False


# ── H-3: a season-qualified file is never read as an absolute number ──────

def test_an_explicit_season_episode_is_not_looked_up_as_an_absolute_row():
    """The map speaks only in absolute numbers and says nothing about S01E12.
    The file states S01E12 — a number within season 1, not absolute 12 — so
    the order has no answer for it, and the contract is to hold it. Before
    the fix it remapped to S02E05."""
    order = {"entries": episode_orders.validate_entries(
        [{"from": "12", "season": 2, "episode": 5}])}

    assert episode_orders.remap(order, 1, 12, None) is None


def test_a_bare_numbered_file_still_maps_by_its_number():
    """The case the bare-episode lookup exists for: "Show - 12" carries
    episode 12 and no season."""
    order = {"entries": episode_orders.validate_entries(
        [{"from": "12", "season": 2, "episode": 5}])}

    assert episode_orders.remap(order, None, 12, None) == (2, 5)
    assert episode_orders.remap(order, None, 12, 12) == (2, 5)


def test_a_file_that_states_its_absolute_number_still_maps_by_it():
    """A name carrying both ("Show - S01E12 - 012") states its absolute number
    outright, which is evidence about this file — unlike reading the season
    episode AS one."""
    order = {"entries": episode_orders.validate_entries(
        [{"from": "12", "season": 2, "episode": 5}])}

    assert episode_orders.remap(order, 1, 12, 12) == (2, 5)


def test_an_unmapped_season_episode_file_is_held_in_a_real_match():
    """End to end: the file is HELD with the order's reason instead of renamed
    to S02E05 and pinned past the confidence gate."""
    episode_orders.save_order(SOURCE, SHOW_ID, "Absolute only",
                              [{"from": "12", "season": 2, "episode": 1}], activate=True)
    # S01E12: its episode number equals the absolute row's, which is exactly
    # the collision the old lookup fell into (S01E02 would be held either way).
    explicit = {"path": "/media/tv/Test Show.S01E12.mkv", "filename": "Test Show.S01E12.mkv",
                "media_type": "series", "clean_name": "Test Show", "season": 1,
                "episode": 12, "absolute": None, "year": None}

    result = run_match(files=[explicit], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]

    assert result["matched"] is False
    assert "Absolute only" in result["reason"]
