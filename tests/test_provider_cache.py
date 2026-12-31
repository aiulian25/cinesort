"""The provider cache: bounded, shared, and never refilled with a stale answer — CS-015.

It was one 256-entry first-in-first-out dictionary. A 300-track batch evicted
its own first tracks, so matching the same batch again cost 300 requests; a
season and a search result competed for the same slots; two callers asking
the same question at the same moment each asked the provider; and an answer
that arrived after the cache had been cleared was stored anyway.
"""

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core import cache as cache_module                     # noqa: E402
from app.core.cache import (                                   # noqa: E402
    CATALOGUE_TIER, JOB_LOCAL_MAX_ENTRIES, LOOKUP_TIER, TIER_LIMITS, TTLCache,
    approximate_size, cached, job_local, tier_of,
)

SEARCH = ("tmdb", "search_tv", "orbit", None)
SEASON = ("tmdb", "season", 1001, 1)


class Provider:
    """Counts requests, and can be made to wait or to fail."""

    def __init__(self, answer="answer"):
        self.answer = answer
        self.calls = 0
        self.release = None

    async def fetch(self):
        self.calls += 1
        if self.release is not None:
            await self.release.wait()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


# ── tiers, budgets and eviction ───────────────────────────────────────────

@pytest.mark.parametrize("key, tier", [
    (("tmdb", "search_tv", "orbit", None), LOOKUP_TIER),
    (("musicbrainz", "recording", "artist", "title"), LOOKUP_TIER),
    (("tmdb", "details", 1001), LOOKUP_TIER),
    (("tmdb", "season", 1001, 1), CATALOGUE_TIER),
    (("tvmaze", "episodes", 82), CATALOGUE_TIER),
    (("musicbrainz", "release", "id"), CATALOGUE_TIER),
    (("probe",), LOOKUP_TIER),
])
def test_small_answers_and_large_ones_are_kept_apart(key, tier):
    assert tier_of(key) == tier


def test_a_season_cannot_push_a_search_out_and_the_reverse():
    cache = TTLCache(ttl=60, max_entries=2)
    cache.set(SEARCH, "search")
    for number in range(10):
        cache.set(("tmdb", "season", 1001, number), ["episodes"])

    assert cache.get(SEARCH) == "search"
    assert len(cache) == 3                       # one search, the two newest seasons


def test_the_lookup_tier_holds_a_300_track_batch_with_room_to_spare():
    assert TIER_LIMITS[LOOKUP_TIER][0] >= 300 * 2


def test_the_least_recently_used_entry_is_the_one_evicted():
    cache = TTLCache(ttl=60, max_entries=2)
    cache.set(("a",), 1)
    cache.set(("b",), 2)
    cache.get(("a",))                            # a is now the more recent
    cache.set(("c",), 3)

    assert cache.get(("a",)) == 1 and cache.get(("c",)) == 3
    assert cache.get(("b",)) is None


def test_a_byte_budget_evicts_as_well_as_a_count():
    cache = TTLCache(ttl=60, max_entries=100, max_bytes=4000)
    for number in range(10):
        cache.set((number,), "x" * 1000)

    assert cache.used_bytes() <= 4000
    assert len(cache) < 10
    assert cache.get((9,)) is not None           # the newest survived


def test_an_answer_larger_than_the_whole_budget_is_not_stored():
    cache = TTLCache(ttl=60, max_bytes=500)
    cache.set(("small",), "kept")
    cache.set(("huge",), "x" * 5000)

    assert cache.get(("huge",)) is None and cache.get(("small",)) == "kept"


def test_the_size_estimate_grows_with_the_payload():
    class Episode:
        def __init__(self, title):
            self.title, self.season, self.episode = title, 1, 1

    one = approximate_size([Episode("Pilot")])
    many = approximate_size([Episode("Pilot " * 20) for _ in range(50)])

    assert many > one * 20
    assert approximate_size({"a": [1, 2, 3], "b": None}) > 0


# ── expiry and the off switch ─────────────────────────────────────────────

def test_an_entry_expires_after_its_ttl(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(cache_module.time, "monotonic", lambda: now[0])
    cache = TTLCache(ttl=60)
    cache.set(SEARCH, "answer")

    now[0] += 59
    assert cache.get(SEARCH) == "answer"
    now[0] += 2
    assert cache.get(SEARCH) is None and len(cache) == 0


def test_a_ttl_of_zero_stores_nothing_and_asks_every_time():
    cache, provider = TTLCache(ttl=0), Provider()

    async def twice():
        await cached(SEARCH, provider.fetch, cache)
        await cached(SEARCH, provider.fetch, cache)

    asyncio.run(twice())

    assert provider.calls == 2 and len(cache) == 0


# ── one request for one question ──────────────────────────────────────────

def test_simultaneous_identical_reads_make_one_request():
    cache, provider = TTLCache(ttl=60), Provider()

    async def together():
        provider.release = asyncio.Event()
        waiting = [asyncio.ensure_future(cached(SEARCH, provider.fetch, cache)) for _ in range(5)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        provider.release.set()
        return await asyncio.gather(*waiting)

    assert asyncio.run(together()) == ["answer"] * 5
    assert provider.calls == 1


def test_different_questions_are_not_merged():
    cache, provider = TTLCache(ttl=60), Provider()

    async def together():
        await asyncio.gather(cached(SEARCH, provider.fetch, cache),
                             cached(SEASON, provider.fetch, cache))

    asyncio.run(together())

    assert provider.calls == 2


def test_one_cancelled_waiter_does_not_cancel_the_request_for_the_others():
    cache, provider = TTLCache(ttl=60), Provider()

    async def scenario():
        provider.release = asyncio.Event()
        first = asyncio.ensure_future(cached(SEARCH, provider.fetch, cache))
        second = asyncio.ensure_future(cached(SEARCH, provider.fetch, cache))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        provider.release.set()
        return await second

    assert asyncio.run(scenario()) == "answer"
    assert provider.calls == 1 and cache.get(SEARCH) == "answer"


def test_a_request_nobody_is_waiting_for_any_more_is_stopped_and_leaves_nothing():
    cache, provider = TTLCache(ttl=60), Provider()

    async def scenario():
        provider.release = asyncio.Event()
        only = asyncio.ensure_future(cached(SEARCH, provider.fetch, cache))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        only.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return cache._flights

    assert asyncio.run(scenario()) == {}
    assert cache.get(SEARCH) is None


def test_a_failure_reaches_every_waiter_and_is_asked_again_next_time():
    cache = TTLCache(ttl=60)
    failing = Provider(RuntimeError("provider down"))

    async def together():
        return await asyncio.gather(cached(SEARCH, failing.fetch, cache),
                                    cached(SEARCH, failing.fetch, cache),
                                    return_exceptions=True)

    outcomes = asyncio.run(together())

    assert [type(outcome) for outcome in outcomes] == [RuntimeError, RuntimeError]
    assert failing.calls == 1 and cache.get(SEARCH) is None and cache._flights == {}

    working = Provider()
    assert asyncio.run(cached(SEARCH, working.fetch, cache)) == "answer"
    assert working.calls == 1


def test_an_empty_answer_is_a_real_answer_and_a_failure_is_not():
    cache, provider = TTLCache(ttl=60), Provider(answer=[])

    async def twice():
        return [await cached(SEARCH, provider.fetch, cache),
                await cached(SEARCH, provider.fetch, cache)]

    assert asyncio.run(twice()) == [[], []]
    assert provider.calls == 1                    # the empty list was cached as itself


def test_each_event_loop_makes_its_own_request_and_the_second_reads_the_cache():
    cache, provider = TTLCache(ttl=60), Provider()

    first = asyncio.run(cached(SEARCH, provider.fetch, cache))
    second = asyncio.run(cached(SEARCH, provider.fetch, cache))

    assert first == second == "answer" and provider.calls == 1


def test_a_request_left_behind_by_a_closed_loop_is_never_joined():
    cache, provider = TTLCache(ttl=0), Provider()

    async def abandon():
        provider.release = asyncio.Event()
        asyncio.ensure_future(cached(SEARCH, provider.fetch, cache))
        await asyncio.sleep(0)
        await asyncio.sleep(0)                    # the loop closes with it still waiting

    asyncio.run(abandon())
    provider.release = None

    assert asyncio.run(cached(SEARCH, provider.fetch, cache)) == "answer"
    assert provider.calls == 2


# ── invalidation ──────────────────────────────────────────────────────────

def test_an_answer_that_arrives_after_a_clear_is_delivered_but_not_stored():
    """The cache was emptied because the language or the key changed. The
    request already on its way was made with the OLD one."""
    cache, provider = TTLCache(ttl=60), Provider("made with the old settings")

    async def scenario():
        provider.release = asyncio.Event()
        waiting = asyncio.ensure_future(cached(SEARCH, provider.fetch, cache))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        cache.clear()
        provider.release.set()
        return await waiting

    assert asyncio.run(scenario()) == "made with the old settings"
    assert cache.get(SEARCH) is None


def test_a_question_asked_after_a_clear_does_not_join_the_old_request():
    cache = TTLCache(ttl=60)
    old, new = Provider("old"), Provider("new")

    async def scenario():
        old.release = asyncio.Event()
        stale = asyncio.ensure_future(cached(SEARCH, old.fetch, cache))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        cache.clear()
        fresh = await cached(SEARCH, new.fetch, cache)
        old.release.set()
        return fresh, await stale

    assert asyncio.run(scenario()) == ("new", "old")
    assert cache.get(SEARCH) == "new"


def test_clear_starts_a_new_generation():
    cache = TTLCache(ttl=60)
    before = cache.generation
    cache.set(SEARCH, "answer")

    cache.clear()

    assert cache.generation == before + 1 and len(cache) == 0


# ── what a running match keeps for itself ─────────────────────────────────

def test_a_match_larger_than_the_cache_does_not_pay_for_its_own_answers_twice():
    cache, provider = TTLCache(ttl=60, max_entries=4), Provider()

    @job_local
    async def match():
        for _pass in range(2):
            for number in range(20):
                await cached(("musicbrainz", "recording", number), provider.fetch, cache)

    asyncio.run(match())

    assert provider.calls == 20                   # the second pass cost nothing
    assert len(cache) == 4                        # and the shared tier stayed bounded


def test_what_a_match_kept_does_not_outlive_it():
    """After a match, only the shared tier remembers anything: the last four
    of its twenty answers. An early one has to be asked for again."""
    cache, provider = TTLCache(ttl=60, max_entries=4), Provider()

    @job_local
    async def match(numbers):
        for number in numbers:
            await cached(("musicbrainz", "recording", number), provider.fetch, cache)

    asyncio.run(match(range(20)))
    asyncio.run(match([19, 18]))                  # still in the shared tier
    assert provider.calls == 20

    asyncio.run(match([0]))                       # kept only by the first match, now gone
    assert provider.calls == 21


def test_a_matchs_own_answers_are_dropped_when_the_cache_is_cleared():
    cache, provider = TTLCache(ttl=60), Provider()

    @job_local
    async def match():
        await cached(SEARCH, provider.fetch, cache)
        cache.clear()
        await cached(SEARCH, provider.fetch, cache)

    asyncio.run(match())

    assert provider.calls == 2


def test_with_the_cache_off_a_match_keeps_nothing_either():
    cache, provider = TTLCache(ttl=0), Provider()

    @job_local
    async def match():
        await cached(SEARCH, provider.fetch, cache)
        await cached(SEARCH, provider.fetch, cache)

    asyncio.run(match())

    assert provider.calls == 2


def test_the_per_match_set_is_bounded():
    assert 300 < JOB_LOCAL_MAX_ENTRIES < 100_000


def test_late_response_cannot_repopulate_running_job():
    cache, old, fresh = TTLCache(ttl=60), Provider("old"), Provider("fresh")

    @job_local
    async def scenario():
        old.release = asyncio.Event()
        waiting = asyncio.create_task(cached(SEARCH, old.fetch, cache))
        while not old.calls:
            await asyncio.sleep(0)
        cache.clear()
        old.release.set()
        assert await waiting == "old"
        assert await cached(SEARCH, fresh.fetch, cache) == "fresh"

    asyncio.run(asyncio.wait_for(scenario(), 3))
    assert fresh.calls == 1
