"""In-memory cache for provider responses, and one request for one question.

Matching the same show across batches (or re-matching after a disambiguation
click) used to refetch every season from the provider each time. This cache
remembers successful provider responses for a short window so a second Match
on the same show costs zero HTTP requests — freshly-aired episodes still
appear once the entry expires.

Deliberate properties:

  - Memory-only. Nothing is written to /data or ~/.config, so there are no
    file-permission or persistence differences between Docker, deb, rpm and
    AppImage — and API-derived data never outlives the process.
  - Only SUCCESSFUL responses are stored. A failure propagates to whoever
    asked and leaves nothing behind, so it is always retried next time.
  - Monotonic clock — immune to wall-clock jumps (NTP, suspend/resume).
  - Two tiers, each least-recently-used with an entry limit AND a byte
    budget. Small answers (searches, single records, recordings) and large
    ones (a season, a show's whole episode list, a release) used to share one
    256-slot first-in-first-out dictionary: a 300-track batch evicted its own
    first tracks, and a few seasons could crowd out every search.
  - One request per question. Callers asking for the same key at the same
    moment, on the same event loop and under the same settings, wait on one
    request instead of each making their own.
  - A generation. `clear()` starts a new one, and an answer that was
    requested under an earlier generation is delivered to whoever is waiting
    but never stored — a response to the old language or the old key must not
    refill a cache that was emptied because of the change.
  - Keys never contain a credential: they name the provider, the kind of
    request and its parameters.

``CINESORT_CACHE_TTL`` (seconds) overrides the 15-minute default at process
start; ``0`` stores nothing at all. Deployment-layer, identical default on
every build target.
"""

import asyncio
import functools
import os
import sys
import time
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Optional


def _ttl_env(default: float = 900.0) -> float:
    """TTL from CINESORT_CACHE_TTL, clamped to >= 0; garbage → default."""
    try:
        ttl = float(os.environ.get("CINESORT_CACHE_TTL", default))
    except (TypeError, ValueError):
        return default
    return max(0.0, ttl)


MEBIBYTE = 1024 * 1024

LOOKUP_TIER = "lookup"
CATALOGUE_TIER = "catalogue"
# The request kinds (second element of a key) whose answers are large: every
# episode of a season, of a show, or every track of a release.
CATALOGUE_KINDS = frozenset({"season", "episodes", "release", "episode_group"})
# (entries, bytes). The lookup tier holds a 300-track batch several times
# over; the catalogue tier holds a long-running show's seasons without being
# able to grow past a few tens of megabytes whatever is matched.
TIER_LIMITS = {
    LOOKUP_TIER: (2048, 8 * MEBIBYTE),
    CATALOGUE_TIER: (512, 32 * MEBIBYTE),
}
# What one running match may keep of its own answers, whatever the shared
# tiers evict meanwhile.
JOB_LOCAL_MAX_ENTRIES = 4096

# Rough sizes, in bytes, for the estimate below. Exactness is not the point:
# the budget only has to stop the cache growing without bound.
_OBJECT_OVERHEAD = 56
_SCALAR_SIZE = 28
_STRING_OVERHEAD = 49


def approximate_size(value) -> int:
    """About how many bytes a cached answer holds."""
    if value is None or isinstance(value, (bool, int, float)):
        return _SCALAR_SIZE
    if isinstance(value, (str, bytes)):
        return _STRING_OVERHEAD + len(value)
    if isinstance(value, dict):
        return _OBJECT_OVERHEAD + sum(approximate_size(key) + approximate_size(item)
                                      for key, item in value.items())
    if isinstance(value, (list, tuple, set, frozenset)):
        return _OBJECT_OVERHEAD + sum(approximate_size(item) for item in value)
    if hasattr(value, "__dict__"):
        return _OBJECT_OVERHEAD + approximate_size(vars(value))
    return sys.getsizeof(value)


def tier_of(key) -> str:
    kind = key[1] if isinstance(key, tuple) and len(key) > 1 else None
    return CATALOGUE_TIER if kind in CATALOGUE_KINDS else LOOKUP_TIER


class _Tier:
    """One least-recently-used store with an entry limit and a byte budget."""

    def __init__(self, max_entries: int, max_bytes: int):
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.used_bytes = 0
        # key -> (expires_at, value, size); the order is recency, oldest first.
        self.entries: OrderedDict = OrderedDict()

    def get(self, key):
        item = self.entries.get(key)
        if item is None:
            return None
        if time.monotonic() >= item[0]:
            self.discard(key)
            return None
        self.entries.move_to_end(key)
        return item[1]

    def discard(self, key) -> None:
        item = self.entries.pop(key, None)
        if item is not None:
            self.used_bytes -= item[2]

    def put(self, key, value, expires_at: float) -> None:
        size = approximate_size(value)
        self.discard(key)
        if size > self.max_bytes:
            return          # larger than the whole budget: not worth the rest
        self.entries[key] = (expires_at, value, size)
        self.used_bytes += size
        while len(self.entries) > self.max_entries or self.used_bytes > self.max_bytes:
            self.discard(next(iter(self.entries)))

    def clear(self) -> None:
        self.entries.clear()
        self.used_bytes = 0


@dataclass
class _Flight:
    """One request in progress, and how many callers are waiting on it."""
    task: asyncio.Task
    loop: asyncio.AbstractEventLoop
    waiters: int = 0


class TTLCache:
    """`max_entries` and `max_bytes`, when given, apply to both tiers — for a
    cache deliberately made small."""

    def __init__(self, ttl: float = None, max_entries: Optional[int] = None,
                 max_bytes: Optional[int] = None):
        self.ttl = _ttl_env() if ttl is None else ttl
        self.generation = 0
        self._tiers = {
            name: _Tier(max_entries or entries, max_bytes or budget)
            for name, (entries, budget) in TIER_LIMITS.items()}
        self._flights: dict = {}

    def get(self, key):
        """Return the cached value, or None on miss/expiry (providers never
        return None, so None is unambiguous)."""
        return self._tiers[tier_of(key)].get(key)

    def set(self, key, value, generation: Optional[int] = None) -> None:
        """Store `value`. With `generation`, only if nothing has cleared the
        cache since that generation — a late answer to an old question."""
        if self.ttl <= 0:
            return
        if generation is not None and generation != self.generation:
            return
        self._tiers[tier_of(key)].put(key, value, time.monotonic() + self.ttl)

    def clear(self) -> None:
        """Forget everything, and everything still on its way."""
        for tier in self._tiers.values():
            tier.clear()
        self.generation += 1

    def used_bytes(self) -> int:
        return sum(tier.used_bytes for tier in self._tiers.values())

    def __len__(self) -> int:
        return sum(len(tier.entries) for tier in self._tiers.values())


# Shared singleton for all provider responses, keyed (source, kind, *args).
provider_cache = TTLCache()


def configure_provider_cache() -> None:
    """Apply the loaded configuration without replacing imported references."""
    ttl = _ttl_env()
    if ttl != provider_cache.ttl:
        provider_cache.ttl = ttl
        provider_cache.clear()


# ── what one running match keeps for itself ───────────────────────────────

@dataclass
class _JobEntries:
    generation: int = -1
    entries: OrderedDict = field(default_factory=OrderedDict)

    def for_generation(self, generation: int) -> OrderedDict:
        if generation != self.generation:
            self.entries.clear()
            self.generation = generation
        return self.entries


_job: ContextVar[Optional[_JobEntries]] = ContextVar("cinesort_cache_job", default=None)


def job_local(function):
    """Give one run of `function` its own bounded set of answers.

    A batch larger than a tier would otherwise evict the entries it fetched
    at its start before it reached its end, and pay for them again on every
    pass. What a match has already been told, it keeps until it finishes.
    """
    @functools.wraps(function)
    async def scoped(*args, **kwargs):
        token = _job.set(_JobEntries())
        try:
            return await function(*args, **kwargs)
        finally:
            _job.reset(token)
    return scoped


def _job_entries(cache: TTLCache) -> Optional[OrderedDict]:
    job = _job.get()
    if job is None or cache.ttl <= 0:
        return None
    return job.for_generation(cache.generation)


def _remember_for_job(cache: TTLCache, key, value) -> None:
    entries = _job_entries(cache)
    if entries is None:
        return
    entries[key] = value
    entries.move_to_end(key)
    while len(entries) > JOB_LOCAL_MAX_ENTRIES:
        entries.popitem(last=False)


# ── one request for one question ──────────────────────────────────────────

def _forget_flight(cache: TTLCache, flight_key, task: asyncio.Task) -> None:
    cache._flights.pop(flight_key, None)
    if not task.cancelled():
        task.exception()        # retrieved, so an abandoned failure is not logged as lost


def _flight_for(cache: TTLCache, key, coro_factory) -> _Flight:
    """The request in progress for `key`, started if there is none."""
    loop = asyncio.get_running_loop()
    generation = cache.generation
    flight_key = (id(loop), generation, key)
    flight = cache._flights.get(flight_key)
    if flight is not None and flight.loop is loop:
        return flight

    async def fetch():
        value = await coro_factory()
        cache.set(key, value, generation)
        return value

    task = loop.create_task(fetch())
    task.add_done_callback(functools.partial(_forget_flight, cache, flight_key))
    flight = _Flight(task=task, loop=loop)
    cache._flights[flight_key] = flight
    return flight


async def _shared(cache: TTLCache, key, coro_factory):
    """Wait for the one request for `key`. Cancelling this caller leaves the
    request running for the others; when nobody is left waiting, it stops."""
    flight = _flight_for(cache, key, coro_factory)
    flight.waiters += 1
    try:
        return await asyncio.shield(flight.task)
    finally:
        flight.waiters -= 1
        if flight.waiters == 0 and not flight.task.done():
            flight.task.cancel()


async def cached(key, coro_factory, cache: TTLCache = provider_cache):
    """Return the cached value for `key`, or await ``coro_factory()`` — once,
    however many callers ask at the same time — and store its result.
    Exceptions propagate to every caller and leave nothing in the cache."""
    hit = cache.get(key)
    if hit is None:
        hit = (_job_entries(cache) or {}).get(key)
    if hit is not None:
        _remember_for_job(cache, key, hit)
        return hit
    generation = cache.generation
    value = await _shared(cache, key, coro_factory)
    if generation == cache.generation:
        _remember_for_job(cache, key, value)
    return value
