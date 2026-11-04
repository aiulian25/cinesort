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
from typing import Optional

import httpx

DEFAULT_BACKOFF = 2.0   # seconds, for timeouts and 429s without Retry-After
MAX_RETRY_AFTER = 5.0   # honor Retry-After only up to this cap


def _retry_delay(exc: Exception) -> Optional[float]:
    """Seconds to wait before retrying `exc`, or None when it isn't retryable."""
    if isinstance(exc, httpx.TimeoutException):
        return DEFAULT_BACKOFF
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None \
            and exc.response.status_code == 429:
        try:
            return max(0.0, min(float(exc.response.headers.get("Retry-After")), MAX_RETRY_AFTER))
        except (TypeError, ValueError):
            return DEFAULT_BACKOFF
    return None


async def with_retry(coro_factory, *, retries: int = 1):
    """Await ``coro_factory()``; on a retryable failure (429 / timeout) wait
    and try again, up to `retries` extra attempts.

    ``coro_factory`` must be a zero-argument callable returning a FRESH
    coroutine on each call (a coroutine object cannot be awaited twice) —
    pass ``lambda: client.search(q)``, never ``client.search(q)`` itself.
    """
    attempt = 0
    while True:
        try:
            return await coro_factory()
        except Exception as exc:
            delay = _retry_delay(exc)
            if delay is None or attempt >= retries:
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
