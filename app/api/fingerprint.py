"""AcoustID lookup — the only part of acoustic identification that leaves
this machine.

What is sent, and nothing else: the Chromaprint fingerprint and the track's
duration. Not the filename, not the path, not the tags, not anything about
the library. A fingerprint is derived from the audio and cannot be turned
back into it.

The service's own terms, read from https://acoustid.org/webservice rather
than from memory, and the reasons this client looks the way it does:

  * **An application must register for its own key.** CineSort ships none,
    and will not: their documented example key "will automatically expire
    after a few days, so don't use it in your actual application". No key
    configured means this client is disabled and makes no requests at all.
  * **No more than 3 requests per second.** Throttled below that, serialized
    through a lock, the same shape as the MusicBrainz client's 1 req/s.
  * **Non-commercial use only.** Stated in the README beside the setting, so
    the person turning it on is the person who agreed to it.

The answer is candidates, never a decision: AcoustID returns recording ids
with a confidence score, and resolving one into a name goes back through the
MusicBrainz client the rest of music matching already uses.
"""

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Optional

import httpx

from app import __version__

API_BASE = "https://api.acoustid.org/v2"
USER_AGENT = f"CineSort/{__version__} (https://github.com/aiulian25/cinesort)"
API_KEY_ENV = "ACOUSTID_API_KEY"

# Their documented ceiling is 3/s. Sitting at 2/s leaves room for a second
# CineSort on the same address and costs a batch nothing that matters.
MIN_REQUEST_INTERVAL = 0.5
REQUEST_TIMEOUT = 20.0
# What to ask for: enough to show a user which recording this is, without
# pulling every release of every match.
LOOKUP_META = "recordings+releasegroups+compress"
# AcoustID returns results already sorted by score; past the first few they
# are noise, and a long list is a worse review than a short one.
MAX_CANDIDATES = 8
# Below this, "identified" would be a lie.
MIN_SCORE = 0.5


@dataclass
class AcoustIDCandidate:
    """One recording AcoustID believes this audio is."""
    recording_id: str
    title: str
    artist: str
    score: float                      # AcoustID's own 0-1 confidence
    acoustid: Optional[str] = None    # the fingerprint cluster's own id
    album: Optional[str] = None
    year: Optional[int] = None
    sources: int = 0                  # how many people submitted this pairing


class AcoustIDClient:
    """Disabled until a key is configured. There is no other state."""

    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None
        self._lock = asyncio.Lock()
        self._last_request = 0.0

    @property
    def api_key(self) -> str:
        # Read per call rather than cached at import: Settings can add the
        # key while the process runs, exactly like the other providers.
        return (os.environ.get(API_KEY_ENV) or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=API_BASE, timeout=REQUEST_TIMEOUT,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT})
        return self._client

    async def lookup(self, fingerprint: str, duration: int) -> list[AcoustIDCandidate]:
        """Recordings matching this fingerprint, best first. [] when unknown.

        Raises only on a transport or service failure; an answer with no
        matches is an empty list, because "we do not know this track" is a
        result and not an error.
        """
        if not self.enabled:
            raise RuntimeError(
                "AcoustID is not configured. Register an application at "
                "https://acoustid.org/new-application for a free key and add "
                "it in Settings.")
        if not fingerprint or duration <= 0:
            return []

        client = self._ensure_client()
        async with self._lock:
            wait = MIN_REQUEST_INTERVAL - (time.monotonic() - self._last_request)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                # POST, not GET: a fingerprint is long enough to be an
                # awkward URL, and their service documents POST as preferred.
                # It also keeps the key out of any URL that might be logged.
                resp = await client.post("/lookup", data={
                    "client": self.api_key,
                    "duration": str(int(duration)),
                    "fingerprint": fingerprint,
                    "meta": LOOKUP_META,
                    "format": "json",
                })
            finally:
                self._last_request = time.monotonic()

        resp.raise_for_status()
        payload = resp.json()
        if payload.get("status") != "ok":
            raise RuntimeError(f"AcoustID refused the lookup: {payload.get('error', {}).get('message', 'unknown reason')}")
        return _candidates_from(payload.get("results") or [])

    async def close(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _candidates_from(results: list) -> list[AcoustIDCandidate]:
    """Flatten AcoustID's result/recording nesting into one ranked list."""
    candidates: list[AcoustIDCandidate] = []
    for result in results:
        score = float(result.get("score") or 0.0)
        if score < MIN_SCORE:
            continue
        for recording in result.get("recordings") or []:
            if not recording.get("id"):
                continue
            groups = recording.get("releasegroups") or []
            candidates.append(AcoustIDCandidate(
                recording_id=recording["id"],
                title=recording.get("title") or "",
                artist=_artist_of(recording),
                score=score,
                acoustid=result.get("id"),
                album=(groups[0].get("title") if groups else None),
                year=None,
                sources=int(result.get("sources") or 0),
            ))
    candidates.sort(key=lambda c: (-c.score, -c.sources))
    return candidates[:MAX_CANDIDATES]


def _artist_of(recording: dict) -> str:
    return ", ".join(a.get("name", "") for a in (recording.get("artists") or [])
                     if a.get("name")).strip()
