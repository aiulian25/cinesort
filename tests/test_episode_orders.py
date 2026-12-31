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
    assert result["show_context"]["show_id"] == SHOW_ID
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


# ── CS-003: the order is resolved first, then the position must exist ────

def explicit_file(season, episode):
    name = f"Test Show.S{season:02d}E{episode:02d}.mkv"
    return {"path": f"/media/tv/{name}", "filename": name, "media_type": "series",
            "clean_name": "Test Show", "season": season, "episode": episode,
            "absolute": None, "year": None}


def test_a_position_the_order_does_not_list_carries_its_own_reason_code():
    episode_orders.save_order(SOURCE, SHOW_ID, "Absolute only",
                              [{"from": "12", "season": 2, "episode": 1}], activate=True)

    result = run_match(files=[explicit_file(1, 12)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]

    assert result["matched"] is False
    assert result["reason_codes"] == ["order_unmapped"]


def test_an_order_that_points_at_an_episode_the_show_lacks_is_not_guessed_around():
    """The map says S01E02 is aired S02E09. There is no S02E09, and the aired
    S01E02 the file's own numbers would find is exactly what the map overrode."""
    episode_orders.save_order(SOURCE, SHOW_ID, "Broken order",
                              [{"from": "S01E02", "season": 2, "episode": 9}], activate=True)

    result = run_match(files=[explicit_file(1, 2)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]

    assert result["matched"] is False
    assert result["reason_codes"] == ["episode_missing"]
    assert result["reason"] == "S02E09 is not in 'Test Show': season 2 ends at episode 3."


# ── CS-004: a range is checked, and named, in the order that is in force ──

def range_file(season, first, last):
    name = f"Test Show.S{season:02d}E{first:02d}-E{last:02d}.mkv"
    return {**explicit_file(season, first), "path": f"/media/tv/{name}", "filename": name,
            "episode_end": last}


def match_range(entries, first, last):
    episode_orders.save_order(SOURCE, SHOW_ID, "Range order", entries, activate=True)
    return run_match(files=[range_file(1, first, last)], datasource=SOURCE,
                     selected_show_id=SHOW_ID,
                     template="{n} - {s00e00} - {t}")["results"][0]


def test_a_mapped_range_is_named_with_its_aired_positions_not_the_files_own():
    """The file says S01E05-E06; the order says those are aired S02E01-E02.
    The range end used to stay the file's own 6, giving S02E01-E06."""
    result = match_range([{"from": "S01E05", "season": 2, "episode": 1},
                          {"from": "S01E06", "season": 2, "episode": 2}], 5, 6)

    assert result["new_name"] == "Test Show - S02E01-E02 - Four & Five.mkv"
    assert (result["metadata"]["episode"], result["metadata"]["episode_end"]) == (1, 2)


def test_a_mapped_range_that_crosses_seasons_is_held():
    result = match_range([{"from": "S01E05", "season": 1, "episode": 3},
                          {"from": "S01E06", "season": 2, "episode": 1}], 5, 6)

    assert result["matched"] is False
    assert result["reason_codes"] == ["range_invalid"]
    assert "S01E03, S02E01" in result["reason"]


def test_a_mapped_range_that_skips_or_repeats_an_aired_episode_is_held():
    skipped = match_range([{"from": "S01E05", "season": 2, "episode": 1},
                           {"from": "S01E06", "season": 2, "episode": 3}], 5, 6)

    assert skipped["reason_codes"] == ["range_invalid"]


def test_a_range_with_a_member_the_order_does_not_list_is_held():
    result = match_range([{"from": "S01E05", "season": 2, "episode": 1}], 5, 6)

    assert result["matched"] is False
    assert result["reason_codes"] == ["order_unmapped"]


def test_a_mapped_range_pointing_at_an_episode_the_show_lacks_is_held():
    result = match_range([{"from": "S01E05", "season": 2, "episode": 3},
                          {"from": "S01E06", "season": 2, "episode": 4}], 5, 6)

    assert result["reason_codes"] == ["range_incomplete"]
    assert "S02E04 not in 'Test Show'" in result["reason"]


# ── CS-009: the order is resolved before any season is fetched ───────────

@pytest.fixture
def seasons_fetched(monkeypatch):
    """The seasons asked of the provider during a match."""
    asked = []
    real = main.tmdb.get_tv_season

    async def recording(tv_id, season):
        asked.append(season)
        return await real(tv_id, season)

    monkeypatch.setattr(main.tmdb, "get_tv_season", recording, raising=False)
    return asked


def test_a_mapped_file_fetches_the_season_it_maps_to_not_the_one_it_says(seasons_fetched):
    """The file says S01E05; the order says that is aired S02E01."""
    episode_orders.save_order(SOURCE, SHOW_ID, "Mapped",
                              [{"from": "S01E05", "season": 2, "episode": 1}], activate=True)

    result = run_match(files=[explicit_file(1, 5)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]

    assert seasons_fetched == [2]
    assert (result["metadata"]["season"], result["metadata"]["episode"]) == (2, 1)


def test_a_mapped_range_fetches_only_its_target_season(seasons_fetched):
    result = match_range([{"from": "S01E05", "season": 2, "episode": 1},
                          {"from": "S01E06", "season": 2, "episode": 2}], 5, 6)

    assert sorted(set(seasons_fetched)) == [2]
    assert result["matched"] is True


def test_a_file_the_order_does_not_list_fetches_nothing(seasons_fetched):
    episode_orders.save_order(SOURCE, SHOW_ID, "Sparse",
                              [{"from": "S01E05", "season": 2, "episode": 1}], activate=True)

    result = run_match(files=[explicit_file(1, 9)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]

    assert seasons_fetched == []
    assert result["reason_codes"] == ["order_unmapped"]


def test_without_an_order_the_files_own_season_is_the_one_fetched(seasons_fetched):
    run_match(files=[explicit_file(2, 3)], datasource=SOURCE, selected_show_id=SHOW_ID)

    assert seasons_fetched == [2]


# ── CS-014: a selected order is not second-guessed by an episode title ────

def test_under_an_active_order_a_title_is_not_set_against_the_mapped_episode():
    """The order says S01E05 is aired S02E01 ("Four"). The file's title names
    aired S02E02 ("Five"): with a map in force that is the map's business."""
    episode_orders.save_order(SOURCE, SHOW_ID, "Mapped",
                              [{"from": "S01E05", "season": 2, "episode": 1}], activate=True)
    file = dict(explicit_file(1, 5), episode_title="Five")

    result = run_match(files=[file], datasource=SOURCE, selected_show_id=SHOW_ID)["results"][0]

    assert result["matched"] is True and result["metadata"]["episode"] == 1
    assert result["title_evidence"] == {"agreement": "not_comparable"}
    assert "title_position_conflict" not in result["reason_codes"]


def test_without_an_order_the_same_title_holds_the_file():
    file = dict(explicit_file(2, 1), episode_title="Five")

    result = run_match(files=[file], datasource=SOURCE, selected_show_id=SHOW_ID)["results"][0]

    assert result["reason_codes"] == ["title_position_conflict"]
    assert result["title_evidence"]["points_to"] == [2, 2]


# ── CS-019: orders the provider publishes ────────────────────────────────
#
# TMDb lists DVD, absolute and digital orders as "episode groups". Using one
# meant rebuilding it by hand as a CSV. They are now listed on demand,
# previewed against the show's files, and imported as an ordinary order.

DVD_GROUP = "5acf93e60e0a26346d0000ce"
ABSOLUTE_GROUP = "5acf93efc3a368739a0000a9"
ARC_GROUP = "5b11ba820e0a265847002c6e"
EPISODE_IDS = {(0, 1): 900, (1, 1): 101, (1, 2): 102, (1, 3): 103,
               (2, 1): 201, (2, 2): 202, (2, 3): 203}
TITLES = {(0, 1): "A Special", (1, 1): "The First Morning", (1, 2): "Second Wind",
          (1, 3): "Third Degree", (2, 1): "Four Corners", (2, 2): "Fifth Column",
          (2, 3): "Sixth Sense"}


def listed(position, order, show_id=int(SHOW_ID)):
    """One episode as an episode group lists it: its AIRED numbers, and its
    zero-based place in the group."""
    season, episode = position
    return {"id": EPISODE_IDS[position], "name": TITLES[position], "show_id": show_id,
            "season_number": season, "episode_number": episode, "order": order}


def group(order, *positions, name="Disc"):
    return {"id": f"g{order}", "name": f"{name} {order}", "order": order,
            "episodes": [listed(position, index) for index, position in enumerate(positions)]}


def dvd_detail():
    """The DVD put S01E02 first and moved the season-two opener onto disc
    one. Group 0 is the specials."""
    return {"id": DVD_GROUP, "name": "DVD Order", "type": 3, "groups": [
        group(2, (1, 3), (2, 2), (2, 3)),                   # listed out of order on purpose
        group(0, (0, 1), name="Specials"),
        group(1, (1, 2), (1, 1), (2, 1)),
    ]}


def absolute_detail():
    return {"id": ABSOLUTE_GROUP, "name": "Absolute Order", "type": 2, "groups": [
        group(0, (0, 1), name="Specials"),
        group(1, (1, 1), (1, 2), (1, 3)),
        group(2, (2, 1), (2, 2), (2, 3)),
    ]}


SUMMARIES = [
    {"id": DVD_GROUP, "name": "DVD Order", "description": "As released on disc.",
     "type": 3, "episode_count": 7, "group_count": 3},
    {"id": ABSOLUTE_GROUP, "name": "Absolute Order", "description": "",
     "type": 2, "episode_count": 7, "group_count": 3},
]


class GroupedTMDb:
    """StubTMDb plus episode groups, counting how often each is asked for."""

    def __init__(self, details=None, summaries=None, fail_list=None, fail_detail=()):
        self.details = details if details is not None else {
            DVD_GROUP: dvd_detail(), ABSOLUTE_GROUP: absolute_detail()}
        self.summaries = SUMMARIES if summaries is None else summaries
        self.fail_list, self.fail_detail = fail_list, set(fail_detail)
        self.calls = []
        self._aired = StubTMDb()
        self.enabled = True

    def __getattr__(self, name):
        return getattr(self._aired, name)

    async def get_episode_groups(self, tv_id):
        self.calls.append(("list", tv_id))
        if self.fail_list:
            raise self.fail_list
        return self.summaries

    async def get_episode_group(self, group_id):
        self.calls.append(("detail", group_id))
        if group_id in self.fail_detail:
            raise RuntimeError("group unavailable")
        return self.details[group_id]


@pytest.fixture
def grouped(monkeypatch):
    stub = GroupedTMDb()
    monkeypatch.setattr(main, "tmdb", stub)
    return stub


def disc_file(season, episode, title=None):
    name = f"Test.Show.S{season:02d}E{episode:02d}.mkv"
    return {"path": f"/media/tv/{name}", "filename": name, "media_type": "series",
            "clean_name": "Test Show", "season": season, "episode": episode,
            "absolute": None, "year": None, "episode_title": title}


def offered(files=(), datasource=SOURCE, show_id=SHOW_ID):
    return asyncio.run(main.provider_episode_orders(main.ProviderOrdersRequest(
        datasource=datasource, show_id=show_id, files=list(files))))


def imported(group_id=DVD_GROUP, activate=True, datasource=SOURCE):
    return asyncio.run(main.save_provider_episode_order(main.ProviderOrderSave(
        datasource=datasource, show_id=SHOW_ID, group_id=group_id, activate=activate)))


def mapping(rows):
    return {(row["from_season"], row["from_episode"]): (row["season"], row["episode"])
            for row in rows}


# conversion: the documented ordering fields, and their offsets

def test_a_dvd_group_maps_group_order_and_episode_order_to_the_aired_position():
    """`order` on a group is the disc season; `order` on an episode starts at
    ZERO, so the first episode of a disc is episode 1, not 0."""
    rows, left_out = episode_orders.rows_from_group(dvd_detail(), SHOW_ID)

    assert mapping(rows) == {
        (0, 1): (0, 1),
        (1, 1): (1, 2), (1, 2): (1, 1), (1, 3): (2, 1),
        (2, 1): (1, 3), (2, 2): (2, 2), (2, 3): (2, 3)}
    assert left_out == 0
    assert episode_orders.validate_entries(rows)             # and it is a valid order


def test_an_absolute_group_is_counted_straight_through_and_keeps_its_specials_apart():
    rows, _ = episode_orders.rows_from_group(absolute_detail(), SHOW_ID)

    assert mapping(rows) == {
        (0, 1): (0, 1),
        (None, 1): (1, 1), (None, 2): (1, 2), (None, 3): (1, 3),
        (None, 4): (2, 1), (None, 5): (2, 2), (None, 6): (2, 3)}


def test_an_absolute_group_with_one_group_is_counted_whatever_its_order_says():
    detail = {"type": 2, "groups": [group(0, (1, 1), (1, 2), (2, 1))]}

    rows, _ = episode_orders.rows_from_group(detail, SHOW_ID)

    assert mapping(rows) == {(None, 1): (1, 1), (None, 2): (1, 2), (None, 3): (2, 1)}


def test_provider_episode_ids_are_carried_into_the_stored_entries(grouped):
    imported()
    stored = episode_orders.for_show(SOURCE, SHOW_ID)["orders"]["DVD Order"]

    first_of_disc_one = next(entry for entry in stored["entries"]
                             if (entry["from_season"], entry["from_episode"]) == (1, 1))
    assert first_of_disc_one["episode_id"] == EPISODE_IDS[(1, 2)]


def test_an_episode_without_an_aired_number_is_left_out_and_counted():
    detail = dvd_detail()
    detail["groups"][0]["episodes"].append(
        {"id": 999, "name": "Unaired pilot", "show_id": int(SHOW_ID),
         "season_number": 1, "episode_number": 0, "order": 3})

    rows, left_out = episode_orders.rows_from_group(detail, SHOW_ID)

    assert left_out == 1 and len(rows) == 7


def test_a_group_listing_another_shows_episode_is_refused():
    detail = dvd_detail()
    detail["groups"][0]["episodes"][0]["show_id"] = 4242

    with pytest.raises(episode_orders.OrderError) as error:
        episode_orders.rows_from_group(detail, SHOW_ID)
    assert "another show" in str(error.value)


def test_a_group_naming_one_aired_episode_twice_cannot_be_used(grouped):
    """Story arcs repeat episodes. Two source positions for one aired episode
    is two files with one name."""
    clash = dvd_detail()
    clash["groups"][0]["episodes"].append(listed((1, 2), 3))
    grouped.details[DVD_GROUP] = clash

    shown = offered()["groups"][0]
    assert "preview" not in shown and "already the target" in shown["problem"]

    with pytest.raises(main.HTTPException) as refused:
        imported()
    assert refused.value.status_code == 400
    assert episode_orders.for_show(SOURCE, SHOW_ID)["orders"] == {}


# listing and preview

def test_the_orders_are_listed_with_what_each_would_do_to_these_files(grouped):
    files = [disc_file(1, 1, "Second Wind"), disc_file(1, 2, "The First Morning"),
             disc_file(1, 3), disc_file(3, 1)]

    data = offered(files)
    dvd = data["groups"][0]

    assert data["available"] is True
    assert (dvd["name"], dvd["type_name"], dvd["entries"]) == ("DVD Order", "DVD", 7)
    preview = dvd["preview"]
    assert (preview["files"], preview["covered"], preview["changed"]) == (4, 3, 3)
    assert (preview["gap_count"], preview["gaps"]) == (1, ["S03E01"])
    assert (preview["title_agreements"], preview["aired_title_agreements"]) == (2, 0)
    assert preview["samples"][0] == {
        "filename": "Test.Show.S01E01.mkv", "from": "S01E01", "to": "S01E02",
        "title": "Second Wind", "title_agrees": True}


def test_the_order_the_files_titles_speak_for_is_suggested_and_nothing_is_applied(grouped):
    files = [disc_file(1, 1, "Second Wind"), disc_file(1, 2, "The First Morning")]

    data = offered(files)

    assert data["suggested"] == DVD_GROUP
    assert episode_orders.for_show(SOURCE, SHOW_ID) == {"active": None, "orders": {}}


def test_no_order_is_suggested_when_the_titles_fit_the_numbering_the_files_have(grouped):
    files = [disc_file(1, 1, "The First Morning"), disc_file(1, 2, "Second Wind")]

    assert offered(files)["suggested"] is None


def test_one_title_is_not_enough_to_suggest_an_order(grouped):
    assert offered([disc_file(1, 1, "Second Wind"), disc_file(1, 3)])["suggested"] is None


def test_an_absolute_order_previews_bare_numbered_files(grouped):
    preview = offered([anime_file(5), anime_file(9)])["groups"][1]["preview"]

    assert (preview["covered"], preview["gaps"]) == (1, ["absolute 9"])
    assert preview["samples"][0]["to"] == "S02E02"


def test_a_group_that_cannot_be_loaded_says_so_and_the_others_still_list(grouped):
    grouped.fail_detail.add(DVD_GROUP)

    dvd, absolute = offered([disc_file(1, 1)])["groups"]

    assert "could not load" in dvd["problem"] and "preview" not in dvd
    assert "preview" in absolute


def test_when_the_list_cannot_be_fetched_the_manual_workflow_is_what_is_offered(grouped):
    grouped.fail_list = RuntimeError("503 from the provider")

    data = offered([disc_file(1, 1)])

    assert data["available"] is False and data["groups"] == []
    assert "CSV can still be imported" in data["reason"]


@pytest.mark.parametrize("datasource, enabled, expected", [
    ("tvmaze", True, "TVmaze does not publish"),
    ("tmdb", False, "needs an API key"),
])
def test_a_provider_with_no_orders_to_offer_asks_nothing(grouped, datasource, enabled, expected):
    grouped.enabled = enabled

    data = offered([disc_file(1, 1)], datasource=datasource)

    assert data["available"] is False and expected in data["reason"]
    assert grouped.calls == []


def test_listing_shows_which_orders_this_show_already_has(grouped):
    imported(activate=False)

    dvd, absolute = offered()["groups"]

    assert (dvd["saved_as"], dvd["saved_version"]) == ("DVD Order", 1)
    assert (absolute["saved_as"], absolute["saved_version"]) == (None, None)


# importing, refreshing, deactivating

def test_importing_records_where_the_order_came_from(grouped):
    saved = imported()
    show = episode_orders.for_show(SOURCE, SHOW_ID)
    order = show["orders"]["DVD Order"]

    assert (saved["name"], saved["version"], saved["unchanged"]) == ("DVD Order", 1, False)
    assert show["active"] == "DVD Order"
    assert (order["group_id"], order["group_type"]) == (DVD_GROUP, 3)
    assert order["provenance"] == f"TMDb episode group {DVD_GROUP} (DVD)"


def test_an_order_from_another_show_cannot_be_imported(grouped):
    """Ownership is what the show itself lists, not what the caller sends."""
    grouped.details[ARC_GROUP] = dvd_detail()

    with pytest.raises(main.HTTPException) as refused:
        imported(ARC_GROUP)

    assert refused.value.status_code == 404
    assert ("detail", ARC_GROUP) not in grouped.calls


def test_a_refresh_that_finds_nothing_new_keeps_the_version(grouped):
    imported()

    again = imported()

    assert (again["version"], again["unchanged"]) == (1, True)


def test_a_refresh_after_the_provider_changed_is_a_new_version(grouped):
    imported()
    changed = dvd_detail()
    changed["groups"][2]["episodes"] = [listed((1, 1), 0), listed((1, 2), 1), listed((2, 1), 2)]
    grouped.details[DVD_GROUP] = changed

    again = imported()
    stored = episode_orders.for_show(SOURCE, SHOW_ID)["orders"]

    assert (again["version"], again["unchanged"]) == (2, False)
    assert list(stored) == ["DVD Order"]                      # refreshed in place


def test_the_refresh_asks_the_provider_and_not_the_cache(grouped, monkeypatch):
    offered()
    grouped.calls.clear()

    def no_cache(key, factory):
        raise AssertionError(f"an import read the cache for {key}")

    monkeypatch.setattr(main, "cached", no_cache)
    imported()

    assert grouped.calls == [("list", int(SHOW_ID)), ("detail", DVD_GROUP)]


def test_a_hand_made_order_of_the_same_name_is_not_replaced(grouped):
    by_hand = [{"from": "4", "season": 1, "episode": 1}]
    episode_orders.save_order(SOURCE, SHOW_ID, "DVD Order", by_hand, "imported from CSV")

    saved = imported()
    orders = episode_orders.for_show(SOURCE, SHOW_ID)["orders"]

    assert saved["name"] == "DVD Order (TMDb)"
    assert orders["DVD Order"]["provenance"] == "imported from CSV"
    assert len(orders["DVD Order"]["entries"]) == 1 and "group_id" not in orders["DVD Order"]
    assert orders["DVD Order (TMDb)"]["group_id"] == DVD_GROUP


def test_a_provider_order_can_be_switched_off_again(grouped):
    imported()

    asyncio.run(main.activate_episode_order(main.EpisodeOrderSelection(
        datasource=SOURCE, show_id=SHOW_ID, name=None)))

    assert episode_orders.active_order(SOURCE, SHOW_ID) is None
    assert "DVD Order" in episode_orders.for_show(SOURCE, SHOW_ID)["orders"]   # kept, not deleted


def test_a_provider_failure_while_importing_is_reported_and_stores_nothing(grouped):
    grouped.fail_detail.add(DVD_GROUP)

    with pytest.raises(main.HTTPException) as failed:
        imported()

    assert failed.value.status_code == 502
    assert episode_orders.for_show(SOURCE, SHOW_ID)["orders"] == {}


# what an imported order does afterwards

def test_the_stored_order_survives_a_restart_with_its_origin(grouped):
    imported()

    reread = json.loads(episode_orders.orders_file().read_text(encoding="utf-8"))
    order = episode_orders.load()[f"{SOURCE}:{SHOW_ID}"]["orders"]["DVD Order"]

    assert reread[f"{SOURCE}:{SHOW_ID}"]["active"] == "DVD Order"
    assert (order["group_id"], order["group_type"], order["version"]) == (DVD_GROUP, 3, 1)
    assert all("episode_id" in entry for entry in order["entries"])


def test_a_match_run_by_a_watch_rule_or_the_cli_uses_the_imported_order(grouped):
    """Both call the matcher directly, with no dialog and no session: the
    order they get is the one on disk."""
    imported()

    result = asyncio.run(main._match_files_impl(main.MatchRequest(
        files=[disc_file(1, 1)], datasource=SOURCE, selected_show_id=SHOW_ID),
        progress={}))["results"][0]

    assert (result["metadata"]["season"], result["metadata"]["episode"]) == (1, 2)
    assert result["metadata"]["episode_order"] == {
        "name": "DVD Order", "version": 1, "group_id": DVD_GROUP}


def test_a_file_the_imported_order_does_not_mention_is_held(grouped):
    partial = dvd_detail()
    partial["groups"] = [partial["groups"][2]]                # disc one only
    grouped.details[DVD_GROUP] = partial
    imported()

    held = run_match(files=[disc_file(2, 1)], datasource=SOURCE,
                     selected_show_id=SHOW_ID)["results"][0]

    assert held["matched"] is False and "DVD Order" in held["reason"]


def test_a_special_is_renamed_through_season_zero_of_the_order(grouped, monkeypatch):
    monkeypatch.setitem(AIRED, 0, [StubEpisode(0, 1, "A Special")])
    monkeypatch.setattr(StubTMDb, "get_tv_details", lambda self, tv_id: _with_specials())
    imported()

    result = run_match(files=[disc_file(0, 1)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]

    assert (result["metadata"]["season"], result["metadata"]["episode"]) == (0, 1)


async def _with_specials():
    return {"name": "Test Show", "first_air_date": "2010-01-01", "poster_path": "/p.jpg",
            "seasons": [{"season_number": 0}, {"season_number": 1}, {"season_number": 2}]}


def test_history_keeps_which_order_and_version_named_the_file(grouped):
    """The match has always stamped it; the history filter dropped it."""
    imported()
    result = run_match(files=[disc_file(1, 1)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]

    kept = main._history_metadata(result["metadata"])

    assert kept["episode_order"] == {"name": "DVD Order", "version": 1, "group_id": DVD_GROUP}
    assert (kept["season"], kept["episode"]) == (1, 2)


def test_a_history_order_stamp_is_bounded_and_ignores_junk():
    long_name = "x" * 500

    assert main._history_order({"name": long_name, "version": "9"}) == {"name": "x" * 60}
    assert main._history_order("DVD") is None
    assert main._history_metadata({"show": "X", "episode_order": None}) == {"show": "X"}


# ── The order in use is the one the user chose ───────────────────────────

def by_hand(activate=True):
    return episode_orders.save_order(SOURCE, SHOW_ID, "My order",
                                     [{"from": "S01E01", "season": 1, "episode": 3}],
                                     "entered by hand", activate)


def test_the_listing_says_which_imported_order_is_in_use(grouped):
    imported(DVD_GROUP, activate=True)
    imported(ABSOLUTE_GROUP, activate=False)

    dvd, absolute = offered()["groups"]

    assert (dvd["saved_as"], dvd["active"]) == ("DVD Order", True)
    assert (absolute["saved_as"], absolute["active"]) == ("Absolute Order", False)


def test_an_order_that_was_never_imported_is_not_in_use(grouped):
    assert [group["active"] for group in offered()["groups"]] == [False, False]


def test_refreshing_an_imported_order_leaves_a_hand_made_order_in_use(grouped):
    """The user's own order is active. Updating the TMDb copy beside it —
    which is what Refresh sends — must not take over."""
    imported(DVD_GROUP, activate=False)
    by_hand(activate=True)
    changed = dvd_detail()
    changed["groups"][2]["episodes"] = [listed((1, 1), 0), listed((1, 2), 1), listed((2, 1), 2)]
    grouped.details[DVD_GROUP] = changed

    refreshed = imported(DVD_GROUP, activate=False)
    show = episode_orders.for_show(SOURCE, SHOW_ID)

    assert (refreshed["version"], refreshed["unchanged"]) == (2, False)
    assert show["active"] == "My order"
    result = run_match(files=[disc_file(1, 1)], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"][0]
    assert result["metadata"]["episode"] == 3                 # by the user's order, still
    assert result["metadata"]["episode_order"]["name"] == "My order"


def test_listing_and_previewing_never_change_the_order_in_use(grouped):
    by_hand(activate=True)

    data = offered([disc_file(1, 1, "Second Wind"), disc_file(1, 2, "The First Morning")])

    assert data["suggested"] == DVD_GROUP                     # the titles speak for another order
    assert episode_orders.for_show(SOURCE, SHOW_ID)["active"] == "My order"
    assert list(episode_orders.for_show(SOURCE, SHOW_ID)["orders"]) == ["My order"]


def test_a_per_file_choice_outranks_even_the_order_in_use(grouped, monkeypatch, tmp_path):
    by_hand(activate=True)
    path = tmp_path / "Test.Show.S01E01.mkv"
    path.write_bytes(b"video")
    file = {**disc_file(1, 1), "path": str(path), "size": 5,
            "correction": {"datasource": SOURCE, "show_id": SHOW_ID,
                           "positions": [[2, 2]], "size": 5, "version": main.corrections.file_version(path.stat())}}

    sibling = {**disc_file(1, 1), "path": "/media/tv/second copy/Test.Show.S01E01.mkv"}
    result = run_match(files=[file, sibling], datasource=SOURCE,
                       selected_show_id=SHOW_ID)["results"]
    chosen = next(row for row in result if row.get("corrected"))
    other = next(row for row in result if not row.get("corrected"))

    assert (chosen["metadata"]["season"], chosen["metadata"]["episode"]) == (2, 2)
    assert other["metadata"]["episode"] == 3                  # its sibling still follows the order


def test_picking_a_show_preserves_the_title_hold_on_its_subtitle():
    video = dict(explicit_file(2, 1), episode_title="Five")
    subtitle = {**video, "filename": "Test Show.S02E01.srt",
                "path": "/media/tv/Test Show.S02E01.srt"}
    rows = run_match(files=[video, subtitle], datasource=SOURCE, selected_show_id=SHOW_ID)["results"]
    by_path = {row["original"]: row for row in rows}
    for row in rows:
        assert row["pinned"] and row["decision"] == "review"
        assert "title_position_conflict" in row["reason_codes"]
    assert by_path[subtitle["path"]]["companion"] == video["path"]
    assert "companion_held" in by_path[subtitle["path"]]["reason_codes"]


@pytest.mark.parametrize("season,first,end,covered", [(1, 1, 2, False), (1, 2, 3, False),
                                                       (1, 3, 4, False), (2, 2, 3, True)])
def test_order_preview_checks_the_whole_run(grouped, season, first, end, covered):
    file = dict(disc_file(season, first), episode_end=end)
    preview = offered([file])["groups"][0]["preview"]
    imported()
    row = run_match(files=[file], datasource=SOURCE, selected_show_id=SHOW_ID)["results"][0]
    assert row["matched"] is covered
    assert preview["covered"] == int(covered)
    if not covered:
        assert preview["gaps"] == [f"S{season:02d}E{first:02d}-E{end:02d}"]


def test_order_preview_duplicate_encodes_are_one_vote(grouped):
    file = disc_file(1, 1, "Second Wind")
    data = offered([file, dict(file, filename="another.mkv")])
    assert data["groups"][0]["preview"]["title_agreements"] == 1
    assert data["suggested"] is None


def test_order_rematch_does_not_remember_a_title_or_override_local_conflicts(grouped, monkeypatch):
    picks = []
    monkeypatch.setattr(main, "_remember_pick", lambda *args: picks.append(args))
    file = dict(disc_file(1, 1), provider_id_conflict=True)
    row = run_match(files=[file], datasource=SOURCE, selected_show_id=SHOW_ID,
                    order_rematch=True)["results"][0]
    assert not picks and not row["pinned"]
    assert "id_conflict" in row["reason_codes"]


def test_order_rematch_keeps_a_conflicting_filename_id_held(grouped):
    imported()
    file = dict(disc_file(1, 1), provider_ids={"tmdb": 999999})
    row = run_match(files=[file], datasource=SOURCE, selected_show_id=SHOW_ID,
                    order_rematch=True)["results"][0]
    assert "id_conflict" in row["reason_codes"]
    assert row["decision"] != "confirmed"


@pytest.mark.parametrize("invalid", [{"from_season": "unknown"}, {"from_episode": 1.5},
                                     {"season": True}, {"episode": 2.7}])
def test_invalid_position_rejected_before_order_write(invalid):
    from fastapi.testclient import TestClient
    from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT

    dvd_order()
    path = episode_orders.orders_file()
    before = path.read_bytes()
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    row = {"from_season": 1, "from_episode": 1, "season": 1, "episode": 1, **invalid}
    result = client.post("/api/episode-orders", json={
        "name": "bad", "datasource": SOURCE, "show_id": SHOW_ID, "entries": [row]})
    assert result.status_code == 400 and "entry 1" in result.json()["detail"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("bad", [{"version": "unknown"}, {"version": 1.2}, {"entries": 42}])
def test_invalid_order_skipped_beside_active_map(bad):
    order = dvd_order()
    path = episode_orders.orders_file()
    raw = json.loads(path.read_text())
    show = raw[episode_orders.show_key(SOURCE, SHOW_ID)]
    show["orders"]["bad"] = {**order, **bad}
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    assert list(episode_orders.for_show(SOURCE, SHOW_ID)["orders"]) == ["DVD order"]
    dvd_order()
    assert any(p.read_bytes() == before for p in path.parent.glob("episode_orders.json.recovery-*"))


def test_fractional_first_csv_position_is_not_a_header():
    with pytest.raises(episode_orders.OrderError):
        episode_orders.validate_entries(episode_orders.parse_csv("1,1.5,2\n2,1,3"))


def test_future_order_schema_refuses_save():
    dvd_order()
    path = episode_orders.orders_file()
    path.write_text('{"schema": 99, "shows": {}}')
    with pytest.raises(episode_orders.OrderError):
        dvd_order()
    assert path.read_text() == '{"schema": 99, "shows": {}}'


def test_indexed_order_is_job_local_and_preserves_position_priority():
    episode_orders.save_order(SOURCE, SHOW_ID, "Mixed", [
        {"from": "S00E01", "season": 0, "episode": 3},
        {"from": "1", "season": 2, "episode": 1},
    ], activate=True)
    snapshot = episode_orders.OrderSnapshot()
    indexed = snapshot.active_order(SOURCE, int(SHOW_ID))
    raw = episode_orders.active_order(SOURCE, SHOW_ID)
    for position in [(0, 1, 1), (None, 1, None), (3, 2, 1), (1, 1, None)]:
        assert episode_orders.remap(indexed, *position) == episode_orders.remap(raw, *position)
    episode_orders.activate(SOURCE, SHOW_ID, None)
    assert snapshot.active_order(SOURCE, SHOW_ID) is indexed
    assert episode_orders.OrderSnapshot().active_order(SOURCE, SHOW_ID) is None
