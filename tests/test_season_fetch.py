"""Concurrent season fetching — the F19 seam.

A 39-season show cost 4.38 s of strictly serial round trips before the first
row could render, and every cache expiry paid it again. Concurrency is only
worth having if it keeps the three properties the serial loop had: identical
episode data, per-season failure isolation, and a bound on how hard the
provider is hit.
"""

import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.main as main                        # noqa: E402
from app.core.cache import provider_cache      # noqa: E402

SEASON_LATENCY = 0.05


class Episode:
    def __init__(self, season, episode):
        self.season, self.episode = season, episode
        self.title = f"S{season}E{episode}"
        # One date per episode: S2E1 is 2008-01-20, the date the tests below use.
        self.air_date = f"{2006 + season}-01-{19 + episode:02d}"
        self.overview = ""


class SlowTMDb:
    """Counts concurrency the way a provider would experience it."""

    enabled = True

    def __init__(self, fail_on=(), latency=SEASON_LATENCY):
        self.fail_on = set(fail_on)
        self.latency = latency
        self.inflight = 0
        self.max_inflight = 0
        self.calls = []

    async def get_tv_season(self, tv_id, season):
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        self.calls.append(season)
        try:
            await asyncio.sleep(self.latency)
            if season in self.fail_on:
                raise RuntimeError(f"season {season} unavailable")
            return [Episode(season, 1), Episode(season, 2)]
        finally:
            self.inflight -= 1


def seasons(count):
    return [{"season_number": n} for n in range(count)]


@pytest.fixture(autouse=True)
def clean_cache():
    provider_cache.clear()
    yield
    provider_cache.clear()


@pytest.fixture
def fetch(monkeypatch):
    """monkeypatch, not a bare assignment: a stub left in main.tmdb leaks into
    every later test in the session — post_settings calls tmdb.close() on
    whatever it finds there."""
    def run(stub, season_list, show_id=1396):
        monkeypatch.setattr(main, "tmdb", stub)
        return asyncio.run(main._fetch_seasons(show_id, season_list))
    return run


def test_every_season_is_fetched_and_flattened(fetch):
    stub = SlowTMDb()
    episodes, failures = fetch(stub, seasons(12))

    assert failures == {}
    assert len(episodes) == 24                      # 12 seasons x 2 episodes
    assert sorted(stub.calls) == list(range(12))
    assert episodes[0] == {"season": 0, "episode": 1, "title": "S0E1",
                           "air_date": "2006-01-20", "overview": ""}


def test_the_fetches_actually_overlap(fetch):
    """The whole point: 12 seasons must not cost 12 x latency."""
    stub = SlowTMDb()
    started = time.monotonic()
    fetch(stub, seasons(12))
    elapsed = time.monotonic() - started

    serial = 12 * SEASON_LATENCY
    assert elapsed < serial / 2, f"{elapsed:.2f}s is not meaningfully faster than {serial:.2f}s"
    assert stub.max_inflight > 1


def test_concurrency_stays_within_the_bound(fetch):
    """Unbounded gather over a 39-season show would open 39 sockets at once."""
    stub = SlowTMDb()
    fetch(stub, seasons(39))
    assert stub.max_inflight <= main.SEASON_FETCH_CONCURRENCY


def test_one_failing_season_loses_only_itself(fetch):
    """gather's default would cancel every sibling on the first exception."""
    stub = SlowTMDb(fail_on={3})
    episodes, failures = fetch(stub, seasons(6))

    assert list(failures) == [3]
    assert "season 3 unavailable" in failures[3]
    assert {e["season"] for e in episodes} == {0, 1, 2, 4, 5}


def test_results_keep_the_order_of_the_seasons_list(fetch):
    stub = SlowTMDb()
    episodes, _ = fetch(stub, [{"season_number": n} for n in (2, 0, 1)])
    assert [e["season"] for e in episodes] == [2, 2, 0, 0, 1, 1]


def test_duplicate_season_numbers_are_fetched_once(fetch):
    """Entries missing "season_number" all collapse to 0 — two concurrent
    fetches for one cache key, harmless but wasted."""
    stub = SlowTMDb()
    fetch(stub, [{}, {}, {"season_number": 1}])
    assert sorted(stub.calls) == [0, 1]


def test_an_empty_season_list_makes_no_calls(fetch):
    stub = SlowTMDb()
    assert fetch(stub, []) == ([], {})
    assert stub.calls == []


def test_a_second_fetch_is_served_from_cache(fetch):
    """Cache keys are unchanged, so a warm match still costs nothing."""
    stub = SlowTMDb()
    fetch(stub, seasons(4))
    assert sorted(stub.calls) == [0, 1, 2, 3]

    stub.calls.clear()
    episodes, failures = fetch(stub, seasons(4))
    assert stub.calls == []
    assert failures == {} and len(episodes) == 8


# ── FIX-018: an absolute number is an ordinal, so it needs every season ──
#
# `_index_episodes` numbered whatever had arrived. With season 1 unavailable
# and season 2 fetched, the first season-2 episode became "absolute 1", and an
# anime file numbered 01 was renamed to S02E01 at 0.938 — above both the
# weak-match warning and the auto-rename gate, so a watch folder would act on
# it. Explicit S01E01 was correctly held by the failed-season guard all along;
# absolute-only files had no such guard.

def episode_rows(*seasons_and_counts, specials=0):
    """Episode dicts shaped like the provider list, for the seasons given."""
    rows = [{"season": 0, "episode": n, "title": f"Special {n}",
             "air_date": f"2007-01-{n:02d}"} for n in range(1, specials + 1)]
    for season, count in seasons_and_counts:
        rows.extend({"season": season, "episode": n, "title": f"S{season}E{n}",
                     "air_date": f"20{10 + season:02d}-01-{n:02d}"}
                    for n in range(1, count + 1))
    return rows


def absolutes(index):
    return {number: (ep["season"], ep["episode"]) for number, ep in index.items()}


def test_a_complete_list_numbers_exactly_as_before():
    """The numbering this fix must not change."""
    rows = episode_rows((1, 2), (2, 2), specials=1)

    _se, abs_index, _date, numbering = main._index_episodes(rows)

    assert absolutes(abs_index) == {1: (1, 1), 2: (1, 2), 3: (2, 1), 4: (2, 2)}
    assert numbering == {"through": 2, "missing": None}


def test_a_missing_first_season_numbers_nothing():
    """The reported failure: absolute 1 must not become season 2's opener."""
    rows = episode_rows((2, 2))

    _se, abs_index, _date, numbering = main._index_episodes(rows)

    assert abs_index == {}
    assert numbering == {"through": 0, "missing": 1}
    assert all("absolute" not in row for row in rows)


def test_a_gap_stops_the_numbering_at_the_gap():
    """Seasons before the gap are still trustworthy — they are what absolute
    numbering counts first — so they keep their numbers."""
    rows = episode_rows((1, 2), (2, 1), (4, 2))

    _se, abs_index, _date, numbering = main._index_episodes(rows)

    assert absolutes(abs_index) == {1: (1, 1), 2: (1, 2), 3: (2, 1)}
    assert numbering == {"through": 2, "missing": 3}
    assert all("absolute" not in row for row in rows if row["season"] == 4)


def test_a_number_from_an_earlier_complete_fetch_is_cleared():
    """These dicts are the cached provider list, mutated in place and reused
    across matches — a number left from a complete fetch would outlive the
    data that justified it."""
    rows = episode_rows((2, 1))
    rows[0]["absolute"] = 99

    _se, abs_index, _date, numbering = main._index_episodes(rows)

    assert "absolute" not in rows[0]
    assert abs_index == {} and numbering["missing"] == 1


def test_specials_never_enter_the_numbering_but_stay_matchable():
    rows = episode_rows((1, 1), specials=2)

    se_index, abs_index, date_index, numbering = main._index_episodes(rows)

    assert absolutes(abs_index) == {1: (1, 1)}
    assert numbering == {"through": 1, "missing": None}
    assert (0, 1) in se_index and "2007-01-01" in date_index


# ── the same thing through the real matching pipeline ────────────────────

class ShowResult:
    id, title, year = 7, "Anime Show", 2010
    poster_url_small, overview, vote_average, original_title = None, "", 0, ""


class OutageTMDb:
    """Answers for `Anime Show`, with `fail_on` seasons unavailable."""

    enabled = True

    def __init__(self, fail_on=(), season_numbers=(1, 2)):
        self.fail_on = set(fail_on)
        self.season_numbers = season_numbers

    async def search_tv(self, query, year=None):
        return [ShowResult()]

    async def search_movie(self, query, year=None):
        return []

    async def get_tv_details(self, tv_id):
        return {"name": "Anime Show", "first_air_date": "2010-01-01", "poster_path": None,
                "seasons": [{"season_number": n} for n in self.season_numbers]}

    async def get_tv_season(self, tv_id, season):
        if season in self.fail_on:
            raise RuntimeError(f"season {season} unavailable")
        return [Episode(season, 1), Episode(season, 2)]

    async def get_tv_external_ids(self, tv_id):
        return {}


class NoOMDb:
    enabled = False

    async def search_movie(self, query, year=None):
        return []

    async def get_by_imdb_id(self, imdb_id):
        return None


@pytest.fixture
def match(monkeypatch, tmp_path):
    """One matching run against a stubbed provider, in an isolated data dir."""
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "omdb", NoOMDb())

    def run(stub, **file_fields):
        monkeypatch.setattr(main, "tmdb", stub)
        provider_cache.clear()
        f = {"path": "/media/anime/x.mkv", "filename": "x.mkv", "media_type": "series",
             "clean_name": "Anime Show", "season": None, "episode": None, "year": None,
             **file_fields}
        request = main.MatchRequest(files=[f], datasource="tmdb",
                                    template="{n} - {s00e00} - {t}")
        return asyncio.run(main._match_files_impl(request, progress={}))["results"][0]
    return run


def test_an_absolute_only_file_is_held_when_an_earlier_season_is_missing(match):
    result = match(OutageTMDb(fail_on={1}), absolute=1)

    assert result["matched"] is False
    assert "Absolute episode 1 cannot be placed" in result["reason"]
    assert "season 1 is missing" in result["reason"]
    assert "season 1 unavailable" in result["reason"]    # the provider's own words
    assert "Match again once that season loads" in result["reason"]


def test_the_held_file_is_not_quietly_renamed_to_a_later_season(match):
    """The regression in one assertion: whatever happens, not S02E01."""
    result = match(OutageTMDb(fail_on={1}), absolute=1)

    assert result["new_name"] is None
    assert result["score"] == 0


def test_a_complete_fetch_still_matches_an_absolute_file(match):
    result = match(OutageTMDb(), absolute=1)

    assert result["matched"] is True
    assert result["new_name"] == "Anime Show - S01E01 - S1E1.mkv"


def test_a_later_season_still_matches_by_season_and_episode(match):
    """The outage must not cost the seasons that DID arrive."""
    result = match(OutageTMDb(fail_on={1}), season=2, episode=1)

    assert result["matched"] is True
    assert result["new_name"] == "Anime Show - S02E01 - S2E1.mkv"


def test_an_air_date_still_matches_during_an_outage(match):
    """Dates do not depend on the numbering, so they are unaffected."""
    result = match(OutageTMDb(fail_on={1}), absolute=1, date="2008-01-20")

    assert result["matched"] is True
    assert result["new_name"].startswith("Anime Show - S02E")


def test_an_explicit_pair_in_the_failed_season_is_still_held(match):
    """The guard that already existed, unchanged."""
    result = match(OutageTMDb(fail_on={1}), season=1, episode=1)

    assert result["matched"] is False
    assert "Season 1 could not be loaded" in result["reason"]


# ── CS-003: the requested episode has to exist ───────────────────────────
#
# An explicit season and episode name ONE episode. When the show does not have
# it, the lookup used to carry on into a search over every episode, where
# "same number, another season" earned positional credit — S02E07 of a show
# whose second season has four episodes became S01E07 at 0.80.

from app.core import decision   # noqa: E402

BIG_SEASONS = 30
BIG_EPISODES_PER_SEASON = 20


class BigShowTMDb(OutageTMDb):
    """A 600-episode show: the size at which scoring every episode for a file
    that names a position the show lacks was measured in most of a second."""

    def __init__(self):
        super().__init__(season_numbers=range(1, BIG_SEASONS + 1))

    async def get_tv_season(self, tv_id, season):
        return [Episode(season, number) for number in range(1, BIG_EPISODES_PER_SEASON + 1)]


@pytest.fixture
def scoring_calls(monkeypatch):
    """How many times an episode was scored against a file."""
    calls = []
    real = main._episode_confidence

    def counted(f, show_data, episode):
        calls.append((episode["season"], episode["episode"]))
        return real(f, show_data, episode)

    monkeypatch.setattr(main, "_episode_confidence", counted)
    return calls


def test_an_episode_past_the_end_of_its_season_is_not_matched(match):
    result = match(OutageTMDb(), season=2, episode=7)

    assert result["matched"] is False
    assert result["metadata"] is None and result["show_context"] == {
        "show_id": "7", "show": "Anime Show", "datasource": "tmdb"}
    assert result["reason_codes"] == [decision.EPISODE_MISSING]
    assert result["reason"] == "S02E07 is not in 'Anime Show': season 2 ends at episode 2."


def test_an_episode_of_a_season_the_show_lacks_is_not_matched(match):
    result = match(OutageTMDb(), season=5, episode=1)

    assert result["matched"] is False
    assert result["reason_codes"] == [decision.EPISODE_MISSING]
    assert result["reason"] == "S05E01 is not in 'Anime Show': it has no season 5."


def test_an_absolute_number_past_a_complete_index_is_not_matched(match):
    """Four episodes arrived, in full. There is no ninth to find, and scoring
    the four for the nearest one is the guess this removes."""
    result = match(OutageTMDb(), absolute=9)

    assert result["matched"] is False
    assert result["reason_codes"] == [decision.EPISODE_MISSING]
    assert result["reason"] == "Absolute episode 9 is not in 'Anime Show': its numbering ends at 4."


def test_a_season_that_failed_to_load_is_named_as_that_and_not_as_a_missing_episode(match):
    pair = match(OutageTMDb(fail_on={1}), season=1, episode=1)
    absolute = match(OutageTMDb(fail_on={1}), absolute=1)

    assert pair["reason_codes"] == [decision.SEASON_UNAVAILABLE]
    assert pair["show_context"]["show_id"] == "7" and not pair["matched"]
    assert absolute["reason_codes"] == [decision.SEASON_UNAVAILABLE]


def test_a_special_is_looked_up_in_season_zero_only(match):
    """Season zero is its own season: S00E02 must not be read as episode 2 of
    anything else."""
    stub = OutageTMDb(season_numbers=(0, 1, 2))

    assert match(stub, season=0, episode=2)["new_name"] == "Anime Show - S00E02 - S0E2.mkv"
    assert match(stub, season=0, episode=9)["reason_codes"] == [decision.EPISODE_MISSING]


@pytest.mark.parametrize("picked", [{}, {"selected_show_id": 7, "selected_show_name": "Anime Show"}],
                         ids=["found by search", "after a show pick"])
@pytest.mark.parametrize("coordinates", [
    {"season": 2, "episode": 99}, {"season": 31, "episode": 1}, {"absolute": 601},
], ids=["episode past the season", "season past the show", "absolute past the show"])
def test_an_explicit_miss_scores_no_episode_at_all(monkeypatch, tmp_path, scoring_calls,
                                                   picked, coordinates):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "omdb", NoOMDb())
    monkeypatch.setattr(main, "tmdb", BigShowTMDb())
    f = {"path": "/media/anime/x.mkv", "filename": "x.mkv", "media_type": "series",
         "clean_name": "Anime Show", "season": None, "episode": None, "year": None,
         **coordinates}
    request = main.MatchRequest(files=[f], datasource="tmdb", **picked)

    result = asyncio.run(main._match_files_impl(request, progress={}))["results"][0]

    assert result["matched"] is False
    assert scoring_calls == []


def test_an_explicit_hit_in_the_big_show_scores_only_its_own_episode(monkeypatch, tmp_path,
                                                                     scoring_calls):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "omdb", NoOMDb())
    monkeypatch.setattr(main, "tmdb", BigShowTMDb())
    f = {"path": "/media/anime/x.mkv", "filename": "x.mkv", "media_type": "series",
         "clean_name": "Anime Show", "season": 27, "episode": 3, "year": None}
    request = main.MatchRequest(files=[f], datasource="tmdb")

    result = asyncio.run(main._match_files_impl(request, progress={}))["results"][0]

    assert result["matched"] is True
    assert set(scoring_calls) == {(27, 3)}


# ── CS-004: a date names one episode, and a range names all of its ───────
#
# The date index held one episode per day, so of two that aired together the
# one listed last won; a date nothing aired on went to the all-episodes search
# and came back as the pilot. A multi-episode file was checked for its FIRST
# episode only, so S02E04-E06 of a season ending at E04 was named as three.

class DatedTMDb(OutageTMDb):
    """One season whose air dates the test chooses, listed in either order."""

    def __init__(self, aired: dict, listed_backwards=False, fail_on=()):
        super().__init__(fail_on=fail_on, season_numbers=(1, 2) if fail_on else (1,))
        self.aired = aired
        self.listed_backwards = listed_backwards

    async def get_tv_season(self, tv_id, season):
        if season in self.fail_on:
            raise RuntimeError(f"season {season} unavailable")
        episodes = []
        for number, air_date in self.aired.items():
            episode = Episode(1, number)
            episode.air_date = air_date
            episodes.append(episode)
        return list(reversed(episodes)) if self.listed_backwards else episodes


BOTH_ORDERS = pytest.mark.parametrize("listed_backwards", [False, True],
                                      ids=["as listed", "provider order reversed"])


@BOTH_ORDERS
def test_a_date_one_episode_aired_on_matches_it(match, listed_backwards):
    stub = DatedTMDb({1: "2024-03-04", 2: "2024-03-05", 3: "2024-03-08"}, listed_backwards)

    assert match(stub, date="2024-03-08")["new_name"] == "Anime Show - S01E03 - S1E3.mkv"


@BOTH_ORDERS
def test_an_exact_date_wins_over_a_neighbouring_one(match, listed_backwards):
    stub = DatedTMDb({1: "2024-03-04", 2: "2024-03-05"}, listed_backwards)

    assert match(stub, date="2024-03-05")["new_name"] == "Anime Show - S01E02 - S1E2.mkv"


@BOTH_ORDERS
def test_a_single_neighbouring_date_matches_across_new_year(match, listed_backwards):
    stub = DatedTMDb({1: "2023-12-20", 2: "2023-12-31"}, listed_backwards)

    result = match(stub, date="2024-01-01")

    assert result["new_name"] == "Anime Show - S01E02 - S1E2.mkv"


@BOTH_ORDERS
def test_two_episodes_on_one_date_are_held_whatever_order_they_arrive_in(match, listed_backwards):
    stub = DatedTMDb({1: "2024-05-01", 2: "2024-05-01", 3: "2024-05-08"}, listed_backwards)

    result = match(stub, date="2024-05-01")

    assert result["matched"] is False
    assert result["show_context"]["show_id"] == "7"
    assert (result["decision"], result["reason_codes"]) == (
        decision.REVIEW, [decision.DATE_AMBIGUOUS])
    assert result["reason"] == ("S01E01 and S01E02 of 'Anime Show' both fit 2024-05-01 — "
                                "the date alone cannot choose between them.")


@BOTH_ORDERS
def test_an_episode_on_each_neighbouring_day_is_held_not_decided_by_which_came_first(
        match, listed_backwards):
    stub = DatedTMDb({1: "2023-12-31", 2: "2024-01-02"}, listed_backwards)

    result = match(stub, date="2024-01-01")

    assert result["matched"] is False
    assert result["reason_codes"] == [decision.DATE_AMBIGUOUS]
    assert "S01E01 and S01E02" in result["reason"]


def test_a_date_nothing_aired_near_is_held_without_scoring_an_episode(match, scoring_calls):
    result = match(DatedTMDb({1: "2024-05-01", 2: "2024-05-08"}), date="2024-06-21")

    assert result["matched"] is False
    assert (result["decision"], result["reason_codes"]) == (
        decision.UNMATCHED, [decision.DATE_UNKNOWN])
    assert result["reason"] == "Nothing in 'Anime Show' aired on 2024-06-21 or the day either side."
    assert scoring_calls == []


def test_an_unknown_date_during_an_outage_is_reported_as_the_outage(match):
    """The date may well belong to the season that did not load."""
    result = match(DatedTMDb({1: "2024-05-01"}, fail_on={2}), date="2024-06-21")

    assert result["reason_codes"] == [decision.SEASON_UNAVAILABLE]
    assert "season 2 could not be loaded" in result["reason"]


def test_a_range_whose_every_episode_exists_is_named_as_the_range(match):
    result = match(BigShowTMDb(), season=1, episode=2, episode_end=4)

    assert result["matched"] is True
    assert result["new_name"].startswith("Anime Show - S01E02-E04 - ")
    assert result["metadata"]["episode_end"] == 4


def test_a_range_that_runs_past_its_season_is_held(match):
    result = match(BigShowTMDb(), season=1, episode=19, episode_end=22)

    assert result["matched"] is False
    assert result["reason_codes"] == [decision.RANGE_INCOMPLETE]
    assert result["reason"] == "S01E19-E22: S01E21, S01E22 not in 'Anime Show'."


@pytest.mark.parametrize("episode, episode_end, words", [
    (5, 3, "runs backwards"),
    (1, 1 + main.MAX_EPISODE_RANGE, "episodes in one file"),
])
def test_a_reversed_or_oversized_range_is_refused_before_it_is_expanded(
        match, episode, episode_end, words):
    result = match(BigShowTMDb(), season=1, episode=episode, episode_end=episode_end)

    assert result["matched"] is False
    assert result["reason_codes"] == [decision.RANGE_INVALID]
    assert words in result["reason"]


def test_a_single_episode_carries_no_range_end(match):
    result = match(BigShowTMDb(), season=1, episode=2, episode_end=2)

    assert result["new_name"].startswith("Anime Show - S01E02 - ")
    assert result["metadata"]["episode_end"] is None


# ── CS-009: fetch the seasons the files name, not the series ─────────────
#
# One S27E03 file of a 30-season show cost 33 requests: search, external ids,
# the show's record, and every season it lists.

class RecordingTMDb(OutageTMDb):
    """A show of `seasons` seasons (plus specials when asked) that writes down
    what it is asked for. `combined` is whether the show's record carries its
    external ids, as the real combined call does."""

    def __init__(self, seasons=30, specials=False, fail_on=(), combined=True):
        numbers = tuple(range(0 if specials else 1, seasons + 1))
        super().__init__(fail_on=fail_on, season_numbers=numbers)
        self.combined = combined
        self.asked = []

    async def search_tv(self, query, year=None):
        self.asked.append("search")
        return await super().search_tv(query, year)

    async def get_tv_details(self, tv_id):
        self.asked.append("details")
        details = await super().get_tv_details(tv_id)
        if self.combined:
            details["external_ids"] = {"imdb_id": "tt7654321"}
        return details

    async def get_tv_external_ids(self, tv_id):
        self.asked.append("external_ids")
        return {"imdb_id": "tt7654321"}

    async def get_tv_season(self, tv_id, season):
        self.asked.append(season)
        if season in self.fail_on:
            raise RuntimeError(f"season {season} unavailable")
        return [Episode(season, number) for number in range(1, 5)]

    def seasons_asked(self):
        return sorted(item for item in self.asked if isinstance(item, int))


def anime_file(name, **fields):
    return {"path": f"/media/anime/{name}", "filename": name, "media_type": "series",
            "clean_name": "Anime Show", "season": None, "episode": None, "year": None, **fields}


@pytest.fixture
def match_group(monkeypatch, tmp_path):
    """Several files of one show through the real matcher."""
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "omdb", NoOMDb())

    def run(stub, files, clear=True, **request):
        monkeypatch.setattr(main, "tmdb", stub)
        if clear:
            provider_cache.clear()
        answer = asyncio.run(main._match_files_impl(
            main.MatchRequest(files=files, datasource="tmdb", **request), progress={}))
        return {Path(r["original"]).name: r for r in answer["results"]}, answer
    return run


def test_an_ordinary_episode_costs_three_requests_and_a_repeat_none(match_group):
    stub = RecordingTMDb()
    files = [anime_file("a.mkv", season=27, episode=3)]

    rows, _ = match_group(stub, files)
    assert stub.asked == ["search", "details", 27]
    assert rows["a.mkv"]["new_name"].startswith("Anime Show")

    stub.asked.clear()
    match_group(stub, files, clear=False)
    assert stub.asked == []


def test_two_needed_seasons_are_fetched_once_each_and_nothing_else(match_group):
    stub = RecordingTMDb()
    files = [anime_file("a.mkv", season=3, episode=1), anime_file("b.mkv", season=7, episode=2),
             anime_file("c.mkv", season=3, episode=4)]

    rows, _ = match_group(stub, files)

    assert stub.seasons_asked() == [3, 7]
    assert all(row["matched"] for row in rows.values())


def test_a_special_fetches_season_zero_only(match_group):
    stub = RecordingTMDb(specials=True)

    rows, _ = match_group(stub, [anime_file("a.mkv", season=0, episode=2)])

    assert stub.seasons_asked() == [0]
    assert rows["a.mkv"]["metadata"]["season"] == 0


def test_a_range_fetches_the_season_its_members_are_in(match_group):
    stub = RecordingTMDb()

    rows, _ = match_group(stub, [anime_file("a.mkv", season=4, episode=1, episode_end=3)])

    assert stub.seasons_asked() == [4]
    assert rows["a.mkv"]["metadata"]["episode_end"] == 3


@pytest.mark.parametrize("coordinates", [{"date": "2011-01-20"}, {"absolute": 6}, {}],
                         ids=["a date", "an absolute number", "no coordinates"])
def test_a_file_only_the_whole_catalogue_can_place_still_gets_it(match_group, coordinates):
    stub = RecordingTMDb(seasons=6)

    match_group(stub, [anime_file("a.mkv", **coordinates)])

    assert stub.seasons_asked() == [1, 2, 3, 4, 5, 6]


def test_one_such_file_in_a_group_fetches_everything_for_the_group(match_group):
    stub = RecordingTMDb(seasons=6)
    files = [anime_file("a.mkv", season=2, episode=1), anime_file("b.mkv", absolute=6)]

    rows, _ = match_group(stub, files)

    assert stub.seasons_asked() == [1, 2, 3, 4, 5, 6]
    assert rows["b.mkv"]["metadata"]["season"] == 2          # absolute 6 = S02E02


def test_a_template_that_prints_the_ordinal_fetches_the_history_before_it(match_group):
    stub = RecordingTMDb()

    rows, _ = match_group(stub, [anime_file("a.mkv", season=3, episode=2)],
                          template="{n} - {absolute} - {t}")

    assert stub.seasons_asked() == [1, 2, 3]
    assert rows["a.mkv"]["new_name"] == "Anime Show - 10 - S3E2.mkv"   # 4 + 4 + 2
    assert rows["a.mkv"]["metadata"]["absolute"] == 10


def test_an_ordinary_template_does_not_pay_for_the_ordinal(match_group):
    stub = RecordingTMDb()

    rows, _ = match_group(stub, [anime_file("a.mkv", season=3, episode=2)])

    assert stub.seasons_asked() == [3]
    assert rows["a.mkv"]["metadata"]["absolute"] is None


def test_a_needed_season_that_fails_is_a_failure_and_a_skipped_one_is_not(match_group):
    stub = RecordingTMDb(fail_on={3})
    files = [anime_file("a.mkv", season=3, episode=1), anime_file("b.mkv", season=7, episode=2)]

    rows, answer = match_group(stub, files)

    assert stub.seasons_asked() == [3, 7]
    assert rows["a.mkv"]["reason_codes"] == [decision.SEASON_UNAVAILABLE]
    assert rows["b.mkv"]["matched"] is True
    assert "season 3" in answer["source_errors"]["tmdb"]


def test_skipping_seasons_reports_no_failure_at_all(match_group):
    _, answer = match_group(RecordingTMDb(), [anime_file("a.mkv", season=3, episode=1)])

    assert answer["source_errors"] == {}
    assert answer["provider_failures"] == []


def test_a_season_the_show_does_not_list_is_not_asked_for(match_group):
    stub = RecordingTMDb(seasons=6)

    rows, _ = match_group(stub, [anime_file("a.mkv", season=9, episode=1)])

    assert stub.seasons_asked() == []
    assert rows["a.mkv"]["reason"] == "S09E01 is not in 'Anime Show': it has no season 9."


def test_the_ids_elsewhere_come_with_the_shows_record(match_group):
    stub = RecordingTMDb()

    rows, _ = match_group(stub, [anime_file("a.mkv", season=1, episode=1)])

    assert "external_ids" not in stub.asked
    assert rows["a.mkv"]["metadata"]["imdbid"] == "tt7654321"


def test_a_record_without_them_falls_back_to_the_separate_call_once(match_group):
    stub = RecordingTMDb(combined=False)

    rows, _ = match_group(stub, [anime_file("a.mkv", season=1, episode=1)])

    assert stub.asked.count("external_ids") == 1
    assert rows["a.mkv"]["metadata"]["imdbid"] == "tt7654321"


def test_the_combined_answer_also_serves_the_old_cache_key(match_group):
    """Anything that still asks for the ids on their own is answered from it."""
    stub = RecordingTMDb()
    match_group(stub, [anime_file("a.mkv", season=1, episode=1)])

    assert asyncio.run(main._tmdb_imdb_id(7)) == "tt7654321"
    assert "external_ids" not in stub.asked


def test_a_show_picked_by_id_fetches_only_the_needed_season_too(match_group):
    stub = RecordingTMDb()

    rows, _ = match_group(stub, [anime_file("a.mkv", season=12, episode=1)],
                          selected_show_id=7, selected_show_name="Anime Show")

    assert stub.asked == ["details", 12]
    assert rows["a.mkv"]["pinned"] is True


def test_the_details_request_asks_tmdb_for_the_external_ids_in_the_same_call():
    import httpx
    from app.api.tmdb import TMDbClient

    sent = []

    class Transport:
        async def get(self, url, params=None):
            sent.append((url, params))
            return httpx.Response(200, json={"name": "Anime Show", "external_ids": {}},
                                  request=httpx.Request("GET", "https://example.invalid"))

    client = TMDbClient(api_key="a-test-key")
    client._client = Transport()

    details = asyncio.run(client.get_tv_details(7))

    assert sent == [("/tv/7", {"append_to_response": "external_ids"})]
    assert details["external_ids"] == {}


# ── CS-014: what verifying a show by its episode titles costs ─────────────

def test_an_ambiguous_group_costs_one_season_per_lookalike_and_no_more(monkeypatch, tmp_path):
    """Two lookalike shows, files in one season: two season requests in all.
    The show that is chosen is then read from the cache, so the group costs
    ONE request more than a show found outright."""
    from tests.test_match_confidence import TwoOffices, UK, US, office_file

    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "omdb", NoOMDb())
    provider = TwoOffices()
    monkeypatch.setattr(main, "tmdb", provider)
    provider_cache.clear()
    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care")]

    answer = asyncio.run(main._match_files_impl(
        main.MatchRequest(files=files, datasource="tmdb"), progress={}))

    assert "selections" not in answer
    assert sorted(provider.season_calls) == [(UK, 1), (US, 1)]
    assert len(provider.season_calls) - 1 == 1          # extra calls for the ambiguous group


# ── CS-015: seasons asked for at once, and whose episodes they are ───────

def test_two_fetches_of_one_show_at_the_same_moment_share_each_season_request(monkeypatch):
    stub = SlowTMDb(latency=0.01)
    monkeypatch.setattr(main, "tmdb", stub)

    async def together():
        return await asyncio.gather(main._fetch_seasons(1396, seasons(4)),
                                    main._fetch_seasons(1396, seasons(4)))

    (first, _), (second, _) = asyncio.run(together())

    assert sorted(stub.calls) == [0, 1, 2, 3]            # four requests, not eight
    assert first == second and len(first) == 8


def test_numbering_one_jobs_episodes_does_not_touch_anothers(fetch):
    """Both jobs read the same cached season; each gets its own episode
    records, so the absolute numbers one job assigns are not seen by the
    other."""
    stub = SlowTMDb()
    whole, _ = fetch(stub, seasons(3))
    partial, _ = fetch(stub, [{"season_number": 2}])

    main._index_episodes(whole)
    main._index_episodes(partial)                        # season 2 alone: numbers nothing

    assert all("absolute" not in episode for episode in partial)
    assert [episode["absolute"] for episode in whole if episode["season"] == 2] == [3, 4]
    assert not any(a is b for a in whole for b in partial)


# ── CS-017: shows fetched side by side share one limit ───────────────────

def test_several_shows_fetching_seasons_at_once_stay_inside_the_provider_limit(monkeypatch):
    """Each fetch allows itself six requests. Three shows at once used to
    mean eighteen; the provider's limit is shared by all of them."""
    from app.api import retry

    stub = SlowTMDb(latency=0.005)
    monkeypatch.setattr(main, "tmdb", stub)

    async def together():
        return await asyncio.gather(*(
            main._fetch_seasons(show_id, seasons(6)) for show_id in (1, 2, 3)))

    fetched = asyncio.run(together())

    assert len(stub.calls) == 18
    assert all(len(episodes) == 12 and failures == {} for episodes, failures in fetched)
    assert stub.max_inflight == retry.PROVIDER_CONCURRENCY["tmdb"]


def test_the_provider_limit_is_per_provider_and_can_be_lowered(monkeypatch):
    from app.api import retry

    monkeypatch.setitem(retry.PROVIDER_CONCURRENCY, "tmdb", 2)
    stub = SlowTMDb(latency=0.005)
    monkeypatch.setattr(main, "tmdb", stub)

    asyncio.run(main._fetch_seasons(1396, seasons(8)))

    assert stub.max_inflight == 2


# ── CS-019: provider orders are asked for on demand, never by a match ────

def order_fixture(monkeypatch, tmp_path):
    from tests.test_episode_orders import GroupedTMDb
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    stub = GroupedTMDb()
    seasons_asked = []
    aired_season = stub._aired.get_tv_season

    async def counted_season(tv_id, season):
        seasons_asked.append(season)
        return await aired_season(tv_id, season)

    stub.get_tv_season = counted_season
    monkeypatch.setattr(main, "tmdb", stub)
    return stub, seasons_asked


def test_an_ordinary_match_never_asks_for_episode_groups(monkeypatch, tmp_path):
    from tests.test_episode_orders import SHOW_ID, disc_file
    stub, _ = order_fixture(monkeypatch, tmp_path)

    data = asyncio.run(main._match_files_impl(main.MatchRequest(
        files=[disc_file(1, 1), disc_file(2, 3)], datasource="tmdb",
        selected_show_id=SHOW_ID), progress={}))

    assert all(row["matched"] for row in data["results"])
    assert stub.calls == []


def test_a_match_under_an_imported_order_fetches_the_seasons_it_maps_to(monkeypatch, tmp_path):
    """Disc 1 episode 3 is aired S02E01: season 2 is what has to be loaded,
    and the order itself is read from disk, not from the provider."""
    from tests.test_episode_orders import SHOW_ID, disc_file, imported
    stub, seasons_asked = order_fixture(monkeypatch, tmp_path)
    imported()
    stub.calls.clear()

    result = asyncio.run(main._match_files_impl(main.MatchRequest(
        files=[disc_file(1, 3)], datasource="tmdb", selected_show_id=SHOW_ID),
        progress={}))["results"][0]

    assert (result["metadata"]["season"], result["metadata"]["episode"]) == (2, 1)
    assert seasons_asked == [2]
    assert stub.calls == []


def test_cancel_during_title_comparison_stops_queued_seasons_and_shows(monkeypatch, tmp_path):
    from tests.test_match_confidence import TwoOffices, office_file

    progress = {}

    class Cancel(TwoOffices):
        async def get_tv_season(self, tv_id, season):
            progress["cancel_requested"] = True
            return await super().get_tv_season(tv_id, season)

    provider = Cancel()
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "tmdb", provider)
    monkeypatch.setattr(main, "SEASON_FETCH_CONCURRENCY", 1)
    provider_cache.clear()
    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care", season=2)]
    answer = asyncio.run(main._match_files_impl(
        main.MatchRequest(files=files, datasource="tmdb"), progress=progress))
    assert len(provider.season_calls) == 1
    assert not answer.get("selections")
    assert all(not r["matched"] for r in answer["results"])


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_partial_episode_claim_requires_unique_complete_position(match, order):
    class Catalogue(OutageTMDb):
        async def get_tv_season(self, tv_id, season):
            items = [Episode(season, n) for n in order]
            for item in items:
                item.title = "Hidden Garden" if item.episode == 1 else "Winter Falls"
            return items

    stub = Catalogue(season_numbers=order)
    for fields in ({}, {"episode": 1}, {"episode": 1, "episode_end": 2},
                   {"episode_title": "Hidden Garden"}):
        row = match(stub, **fields)
        assert not row["matched"] and not row.get("new_path")
    assert match(stub, season=1, episode_title="Hidden Garden")["metadata"]["episode"] == 1
    run = dict(episode=1, episode_end=2)
    assert not match(Catalogue(fail_on=[2]), **run)["matched"]
    one = Catalogue(season_numbers=(1,))
    assert not match(one, episode=1, episode_end=3)["matched"]
    assert match(one, **run)["new_name"].startswith("Anime Show - S01E01-E02 - ")


@pytest.mark.parametrize("failed, seasons, position", [
    ({2}, (1, 2), 3), ({2}, (1, 2, 3), 3), ({1, 2}, (1, 2), 1),
])
def test_failed_ordinal_bounds(match, failed, seasons, position):
    stub = OutageTMDb(fail_on=failed, season_numbers=seasons)
    assert match(stub, absolute=position)["reason_codes"] == [decision.SEASON_UNAVAILABLE]
    if position > 1:
        assert match(stub, absolute=2)["new_name"] == "Anime Show - S01E02 - S1E2.mkv"
    stub.fail_on.clear()
    assert match(stub, absolute=position)["matched"]


def test_failed_special_does_not_extend_regular_numbering(match):
    stub = OutageTMDb(fail_on={0}, season_numbers=(0, 1))
    assert match(stub, absolute=3)["reason_codes"] == [decision.EPISODE_MISSING]


def test_failed_season_with_known_size_does_not_extend_the_show(match):
    class Counted(OutageTMDb):
        async def get_tv_details(self, tv_id):
            details = await super().get_tv_details(tv_id)
            for entry in details["seasons"]:
                entry["episode_count"] = 2
            return details

    stub = Counted(fail_on={2}, season_numbers=(0, 1, 2, 3))
    assert match(stub, absolute=6)["reason_codes"] == [decision.SEASON_UNAVAILABLE]
    beyond = match(stub, absolute=7)
    assert beyond["reason_codes"] == [decision.EPISODE_MISSING]
    assert "ends at 6" in beyond["reason"]


@pytest.mark.parametrize("position, seasons, failed", [
    (0, (1, 2), {2}),
    (3, (1, 3), set()),
])
def test_absolute_misses_that_a_retry_cannot_resolve(match, position, seasons, failed):
    result = match(OutageTMDb(fail_on=failed, season_numbers=seasons), absolute=position)
    assert result["reason_codes"] == [decision.EPISODE_MISSING]
    assert not result["matched"]
    assert not main._is_temporary_miss(result)
