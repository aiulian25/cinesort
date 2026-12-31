"""Shared single-retry helper for provider requests.

Only two failure classes are transient enough to deserve a retry:

  - HTTP 429 (rate limited): wait for the provider's ``Retry-After`` when it
    sends one (capped, so a broken/hostile header can never stall a match
    run), else a short fixed backoff.
  - ``httpx.TimeoutException``: one network blip; same fixed backoff.

Everything else — 401 revoked key, 404, 5xx, DNS failure — re-raises
immediately into the existing ``_sanitize_error`` paths: retrying those would
only delay the honest error the user needs to see.

MusicBrainz is deliberately NOT routed through this helper: its client
already throttles itself to 1 req/s and MusicBrainz policy forbids
aggressive automated retries.
"""

import asyncio
import functools
import math
import time
from time import monotonic
from email.utils import parsedate_to_datetime
import weakref
from contextvars import ContextVar
from typing import Optional

import httpx

DEFAULT_BACKOFF = 2.0   # seconds, for timeouts and 429s without Retry-After
MAX_RETRY_AFTER = 5.0   # the longest Retry-After one lookup will wait out


# A provider can refuse new work across jobs. Only deadlines are shared,
# never exceptions containing request URLs or credentials.
_deadlines = {}
_current = ContextVar("request_provider", default=None)


class Deferred(Exception):
    """The provider's requested wait has not elapsed."""


def retry_after(response):
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def defer(provider, delay):
    if provider and delay:
        _deadlines[provider] = max(_deadlines.get(provider, 0), monotonic() + delay)


def remaining(provider):
    return max(0.0, _deadlines.get(provider, 0) - monotonic())


def check_ready(provider):
    wait = remaining(provider)
    if wait:
        raise Deferred(f"{provider} deferred for {math.ceil(wait)} seconds")


def _rate_delay(exc):
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        asked = retry_after(exc.response)
        return DEFAULT_BACKOFF if asked is None else asked
    return None


async def with_retry(coro_factory, *, retries: int = 1, provider=None):
    """Await ``coro_factory()``; on a retryable failure (429 / timeout) wait
    and try again, up to `retries` extra attempts.

    ``coro_factory`` must be a zero-argument callable returning a FRESH
    coroutine on each call (a coroutine object cannot be awaited twice) —
    pass ``lambda: client.search(q)``, never ``client.search(q)`` itself.
    """
    provider = provider or _current.get()
    attempt = 0
    while True:
        if provider:
            check_ready(provider)
        try:
            return await coro_factory()
        except Exception as exc:
            delay = _rate_delay(exc)
            if delay is not None:
                defer(provider, delay)
            elif isinstance(exc, httpx.TimeoutException):
                delay = DEFAULT_BACKOFF
            if delay is None or delay > MAX_RETRY_AFTER or attempt >= retries:
                raise
            attempt += 1
            await asyncio.sleep(delay)


# ── Failure classes ──────────────────────────────────────────────────────
# A caller needs to tell these apart to do the right thing: a revoked key must
# stop the work immediately (broadening the query five more times only hammers
# the provider with the same refusal), a rate limit or timeout is worth one
# more try, and an empty page is not a failure at all. The names are the
# vocabulary the API and the UI use for a provider outcome.
AUTH = "auth"              # 401/403 — the key is wrong, revoked or unauthorized
NOT_FOUND = "not_found"    # 404 — this record does not exist
RATE_LIMIT = "rate_limit"  # 429
TIMEOUT = "timeout"        # the request did not finish in time
UNAVAILABLE = "unavailable"  # 5xx — the provider is having a bad day
MALFORMED = "malformed"    # a 200 whose body is not what the API documents
NETWORK = "network"        # DNS, refused connection, TLS
UNKNOWN = "unknown"

# Failures that will not change by asking again, in any form: the same request
# and every broader variant of it get the same answer.
FATAL_CLASSES = frozenset({AUTH, NOT_FOUND})


class MalformedResponse(Exception):
    """A provider answered 200 with a body the client cannot read.

    Raised by the clients themselves so a shape surprise is a classified
    provider failure rather than a KeyError/TypeError escaping from the middle
    of a parse loop.
    """


def classify(exc: Exception) -> str:
    """Which failure class `exc` belongs to."""
    if isinstance(exc, Deferred):
        return RATE_LIMIT
    if isinstance(exc, MalformedResponse):
        return MALFORMED
    if isinstance(exc, httpx.TimeoutException):
        return TIMEOUT
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status = exc.response.status_code
        if status in (401, 403):
            return AUTH
        if status == 404:
            return NOT_FOUND
        if status == 429:
            return RATE_LIMIT
        if status >= 500:
            return UNAVAILABLE
        return UNKNOWN
    if isinstance(exc, httpx.HTTPError):
        return NETWORK
    if isinstance(exc, (KeyError, TypeError, ValueError)):
        # A parse that walked off the documented shape. Same meaning as
        # MalformedResponse for a client that does not raise it explicitly.
        return MALFORMED
    return UNKNOWN


def is_fatal(exc: Exception) -> bool:
    """True when retrying or rephrasing this request cannot help."""
    return classify(exc) in FATAL_CLASSES


# ── How many requests one provider is sent at once ───────────────────────
# Shared by everything on the event loop — every group of a match, a watch
# rule and the window matching at the same time — so running title groups
# side by side cannot multiply into a burst the provider answers with 429s.
# Conservative on purpose; the benchmark runner is how to tune them.

PROVIDER_CONCURRENCY = {"tmdb": 6, "omdb": 4, "tvmaze": 4, "musicbrainz": 1}
DEFAULT_PROVIDER_CONCURRENCY = 4

# Per event loop: a semaphore belongs to the loop that first waits on it.
_slots: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _slot(provider: str) -> asyncio.Semaphore:
    per_loop = _slots.setdefault(asyncio.get_running_loop(), {})
    if provider not in per_loop:
        per_loop[provider] = asyncio.Semaphore(
            PROVIDER_CONCURRENCY.get(provider, DEFAULT_PROVIDER_CONCURRENCY))
    return per_loop[provider]


async def within_limit(provider: str, coro_factory):
    """Await ``coro_factory()`` once `provider` has a free slot."""
    async with _slot(provider):
        check_ready(provider)
        token = _current.set(provider)
        try:
            return await coro_factory()
        except httpx.HTTPStatusError as exc:
            defer(provider, _rate_delay(exc))
            raise
        finally:
            _current.reset(token)


# ── A refused key ends that provider's part in the job ───────────────────
# A 401 is the same answer for every title in the batch. One group finding
# it out is enough: the others are told what it was told, without asking.

_refusals: ContextVar[Optional[dict]] = ContextVar("cinesort_refused_providers", default=None)


def one_job(function):
    """Run `function` as one job: a provider that refuses the key during it
    is not asked again until it returns."""
    @functools.wraps(function)
    async def scoped(*args, **kwargs):
        token = _refusals.set({})
        try:
            return await function(*args, **kwargs)
        finally:
            _refusals.reset(token)
    return scoped


def refusal(provider: str) -> Optional[Exception]:
    """The credential failure `provider` already gave this job, if any."""
    return (_refusals.get() or {}).get(provider)


def note_failure(provider: str, exc: Exception) -> None:
    refused = _refusals.get()
    if refused is not None and classify(exc) == AUTH:
        refused.setdefault(provider, exc)
