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
        self.air_date = "2008-01-20"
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
                           "air_date": "2008-01-20", "overview": ""}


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
