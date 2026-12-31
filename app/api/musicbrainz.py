"""
MusicBrainz API client — completely free, no API key required.
https://musicbrainz.org/doc/MusicBrainz_API

Two hard requirements from MusicBrainz's terms (violations get the client
IP blocked): a descriptive User-Agent, and at most ONE request per second.
The throttle below serializes requests through a lock and sleeps out the
remainder of the 1 s window, so large batches are slow BY DESIGN — the UI's
match-progress polling keeps that visible.
"""

import asyncio
import re
import time
import httpx
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

from app import __version__
from app.api import retry


API_BASE = "https://musicbrainz.org/ws/2"
# MusicBrainz blocks clients whose UA does not identify a real application
# and version — it must track the shipped build, never a frozen literal.
USER_AGENT = f"CineSort/{__version__} (https://github.com/aiulian25/cinesort)"
MIN_REQUEST_INTERVAL = 1.0   # seconds — MusicBrainz hard rate limit
# When its servers are shedding load MusicBrainz answers 503 with a
# Retry-After (one second, in practice) for anyone, at any request rate.
# Waiting as long as it asks and trying again is following its instruction,
# not hammering it — so it is done, a bounded number of times, and never
# without that header.
BUSY_STATUS = 503
MAX_BUSY_RETRIES = 2
MAX_RETRY_AFTER = retry.MAX_RETRY_AFTER


@dataclass
class MBRecording:
    artist: str
    title: str
    album: Optional[str] = None
    track_no: Optional[int] = None
    year: Optional[int] = None
    score: int = 0   # MusicBrainz's own 0-100 relevance score
    # True when `album` came from an official studio album (release-group
    # primary-type Album, no secondary types like Live/Compilation).
    album_is_studio: bool = False
    # True when this came from an id the FILE carried rather than from a
    # text search, so the caller can stop guessing about identity.
    exact: bool = False
    # Which records this actually is. Without them a match could be repeated
    # but never re-examined: "the album is OK Computer" does not say which of
    # the thirty-nine OK Computers, and a two-disc release has two track 1s.
    recording_id: Optional[str] = None
    release_id: Optional[str] = None
    release_group_id: Optional[str] = None
    album_artist: Optional[str] = None
    disc: Optional[int] = None
    disc_total: Optional[int] = None


@dataclass
class MBTrack:
    """One track on one medium of one release."""
    position: int
    number: str
    title: str
    recording_id: Optional[str] = None
    length_ms: Optional[int] = None
    artist: Optional[str] = None     # differs from the album artist on compilations
    release_track_id: Optional[str] = None


@dataclass
class MBMedium:
    """A disc. `position` is what "Disc 2" means."""
    position: int
    format: Optional[str] = None
    track_count: int = 0
    tracks: list = field(default_factory=list)


@dataclass
class MBRelease:
    """One edition. Two releases of the same album differ in exactly the ways
    a collector cares about: year, country, label, and track layout."""
    id: str
    title: str
    artist: str                      # the album artist, joined credit
    year: Optional[int] = None
    date: Optional[str] = None
    country: Optional[str] = None
    status: Optional[str] = None
    disambiguation: Optional[str] = None
    release_group_id: Optional[str] = None
    track_count: int = 0
    formats: Optional[str] = None    # "CD", "2×CD", "Vinyl + CD"
    media: list = field(default_factory=list)

    @property
    def disc_total(self) -> int:
        return len(self.media) or 1


def _lucene_escape(s: str) -> str:
    """Escape the quote/backslash characters that would break a quoted
    Lucene phrase — filenames feed straight into the query string."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


_MBID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _looks_like_mbid(value: str) -> bool:
    """A UUID shape. The id comes out of a file somebody else wrote, and it
    is about to be interpolated into a URL path."""
    return bool(_MBID_RE.match(value))


def _pick_release(releases: list) -> Optional[dict]:
    """Choose which release supplies the album title (and track number).

    `releases[0]` blindly took whatever MusicBrainz listed first — live
    verification once filed Nirvana under a live bootleg. The search response
    embeds each release's release-group with `primary-type` and
    `secondary-types` (Live/Compilation/Bootleg/… all appear as secondary
    types), so rank lexicographically: primary-type Album first, then no
    secondary types (a studio album), then having a release date. Ties keep
    the original list order (`max` returns the first maximum), so a recording
    whose only releases are live sets still matches exactly as before.
    """
    if not releases:
        return None

    def rank(r: dict):
        rg = r.get("release-group") or {}
        primary = (rg.get("primary-type") or "").lower()
        secondary = rg.get("secondary-types") or []
        return (primary == "album", not secondary, bool(r.get("date")))

    return max(releases, key=rank)


def _credit_name(credits: list) -> str:
    """The joined artist credit — "Artist feat. Other", not just the first."""
    parts = []
    for credit in credits or []:
        parts.append(credit.get("name") or (credit.get("artist") or {}).get("name") or "")
        parts.append(credit.get("joinphrase") or "")
    return "".join(parts).strip()


def _year_of(date: Optional[str]) -> Optional[int]:
    date = date or ""
    return int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None


def _format_summary(media: list) -> Optional[str]:
    """"2×CD", "Vinyl + CD" — what the edition physically is."""
    names = [m.get("format") for m in media or [] if m.get("format")]
    if not names:
        return None
    counted = Counter(names)
    return " + ".join(f"{count}×{name}" if count > 1 else name
                      for name, count in counted.items())


def _release_from(payload: dict, *, with_tracks: bool) -> MBRelease:
    media = payload.get("media") or []
    return MBRelease(
        id=payload.get("id") or "",
        title=payload.get("title") or "",
        artist=_credit_name(payload.get("artist-credit")),
        year=_year_of(payload.get("date")),
        date=payload.get("date") or None,
        country=payload.get("country") or None,
        status=payload.get("status") or None,
        disambiguation=payload.get("disambiguation") or None,
        release_group_id=(payload.get("release-group") or {}).get("id"),
        track_count=payload.get("track-count") or sum(m.get("track-count") or 0 for m in media),
        formats=_format_summary(media),
        media=[_medium_from(m, with_tracks=with_tracks) for m in media],
    )


def _medium_from(payload: dict, *, with_tracks: bool) -> MBMedium:
    tracks = []
    if with_tracks:
        for track in payload.get("tracks") or []:
            recording = track.get("recording") or {}
            tracks.append(MBTrack(
                position=track.get("position") or 0,
                number=str(track.get("number") or track.get("position") or ""),
                title=track.get("title") or recording.get("title") or "",
                recording_id=recording.get("id"),
                release_track_id=track.get("id"),
                length_ms=track.get("length") or recording.get("length"),
                artist=_credit_name(track.get("artist-credit")) or None,
            ))
    return MBMedium(
        position=payload.get("position") or 0,
        format=payload.get("format") or None,
        track_count=payload.get("track-count") or len(tracks),
        tracks=tracks,
    )


def _busy_wait(response: httpx.Response) -> Optional[float]:
    """Seconds to wait before asking again, when `response` is MusicBrainz
    saying it is busy and naming a wait; None for anything else."""
    if response.status_code not in (BUSY_STATUS, 429):
        return None
    return retry.retry_after(response)


class MusicBrainzClient:
    def __init__(self):
        self._client = httpx.AsyncClient(
            base_url=API_BASE,
            timeout=15.0,
            params={"fmt": "json"},
            headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        )
        self._lock = asyncio.Lock()
        self._last_request = 0.0

    async def _spaced_get(self, url: str, params: dict) -> httpx.Response:
        """One GET, at least MIN_REQUEST_INTERVAL after the previous one."""
        wait = MIN_REQUEST_INTERVAL - (time.monotonic() - self._last_request)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            retry.check_ready("musicbrainz")
            return await self._client.get(url, params=params)
        finally:
            self._last_request = time.monotonic()

    async def _throttled_get(self, url: str, params: dict) -> httpx.Response:
        """GET with the mandatory ≥1 s spacing between requests, repeated when
        the server says it is busy and says when to come back."""
        async with self._lock:
            retry.check_ready("musicbrainz")
            for attempt in range(MAX_BUSY_RETRIES + 1):
                response = await self._spaced_get(url, params)
                delay = _busy_wait(response)
                if delay is None:
                    return response
                retry.defer("musicbrainz", delay)
                if delay > MAX_RETRY_AFTER or attempt == MAX_BUSY_RETRIES:
                    return response
                await asyncio.sleep(delay)

    async def search_recording(
        self,
        artist: Optional[str],
        title: str,
        limit: int = 10,
    ) -> list[MBRecording]:
        """Search recordings by (artist,) title. Returns [] when title empty."""
        title = (title or "").strip()
        if not title:
            return []
        if artist:
            query = f'artist:"{_lucene_escape(artist)}" AND recording:"{_lucene_escape(title)}"'
        else:
            query = f'recording:"{_lucene_escape(title)}"'

        # First pass restricts to recordings with an OFFICIAL STUDIO ALBUM
        # release. Without it, popular tracks drown in live-bootleg
        # recordings — "Lithium" returns 25+ concert recordings before the
        # Nevermind one (all scoring 100 on an exact-title query, in unstable
        # order), so no client-side ranking can recover the studio album.
        # Zero results (tracks existing only on singles/lives/compilations)
        # → one unfiltered retry, so nothing that matched before is lost.
        filtered = f"{query} AND primarytype:album AND -secondarytype:* AND status:official"
        resp = await self._throttled_get("/recording", {"query": filtered, "limit": str(limit)})
        resp.raise_for_status()
        data = resp.json()
        if not data.get("recordings"):
            resp = await self._throttled_get("/recording", {"query": query, "limit": str(limit)})
            resp.raise_for_status()
            data = resp.json()

        results: list[MBRecording] = []
        for rec in data.get("recordings", []):
            credits = rec.get("artist-credit") or []
            artist_name = (credits[0].get("name", "") if credits else "") or ""

            album = None
            track_no = None
            album_is_studio = False
            release = _pick_release(rec.get("releases") or [])
            if release:
                album = release.get("title")
                rg = release.get("release-group") or {}
                album_is_studio = ((rg.get("primary-type") or "").lower() == "album"
                                   and not (rg.get("secondary-types") or []))
                media = release.get("media") or []
                if media:
                    # Prefer the explicit track number; fall back to offset+1.
                    tracks = media[0].get("track") or []
                    if tracks and tracks[0].get("number"):
                        try:
                            track_no = int(tracks[0]["number"])
                        except (ValueError, TypeError):
                            track_no = None
                    if track_no is None:
                        offset = media[0].get("track-offset")
                        if isinstance(offset, int):
                            track_no = offset + 1

            frd = rec.get("first-release-date", "") or ""
            year = int(frd[:4]) if len(frd) >= 4 and frd[:4].isdigit() else None

            results.append(MBRecording(
                artist=artist_name,
                title=rec.get("title", ""),
                album=album,
                track_no=track_no,
                year=year,
                score=rec.get("score", 0) or 0,
                album_is_studio=album_is_studio,
                recording_id=rec.get("id"),
                release_id=release.get("id") if release else None,
                release_group_id=((release.get("release-group") or {}).get("id")
                                  if release else None),
                album_artist=_credit_name((release or {}).get("artist-credit")) or None,
            ))

        # Deterministic order for the caller's best-pick loop: relevance
        # first, then studio albums before live/compilation-only recordings,
        # then EARLIEST first-release year — the canonical original album
        # beats deluxe reissues and anniversary boxes. Exact-title queries
        # tie whole pages at score 100, and MusicBrainz returns those ties
        # in unstable order between calls.
        results.sort(key=lambda r: (-r.score, not r.album_is_studio,
                                    r.year if r.year is not None else 9999))
        return results

    # A MusicBrainz id is an identity, not a guess: a file tagged by Picard
    # already knows which recording it is, and searching for its title again
    # can only do worse. Looked up directly, with the same throttle.
    MBID_LENGTH = 36

    async def lookup_recording(self, recording_id: str) -> Optional[MBRecording]:
        """The recording with this MBID, or None when it is not one/not found.

        Only an inferred tag may fall back to text search. A user choice
        must be checked against the ID returned by MusicBrainz.
        """
        recording_id = (recording_id or "").strip()
        if len(recording_id) != self.MBID_LENGTH or not _looks_like_mbid(recording_id):
            return None
        resp = await self._throttled_get(
            f"/recording/{recording_id}",
            {"inc": "artist-credits+releases+release-groups"})
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        rec = resp.json()

        credits = rec.get("artist-credit") or []
        release = _pick_release(rec.get("releases") or [])
        album = release.get("title") if release else None
        album_is_studio = False
        if release:
            rg = release.get("release-group") or {}
            album_is_studio = ((rg.get("primary-type") or "").lower() == "album"
                               and not (rg.get("secondary-types") or []))
        return MBRecording(
            artist=(credits[0].get("name", "") if credits else "") or "",
            title=rec.get("title", "") or "",
            album=album,
            track_no=None,            # a lookup has no track-offset to read
            year=_year_of(rec.get("first-release-date")),
            score=100,
            album_is_studio=album_is_studio,
            exact=True,
            recording_id=rec.get("id"),
            release_id=release.get("id") if release else None,
            release_group_id=((release.get("release-group") or {}).get("id")
                              if release else None),
            album_artist=_credit_name((release or {}).get("artist-credit")) or None,
        )

    # ── releases: which EDITION, not just which recording ────────────────
    # A recording search answers "what song is this"; a collector also needs
    # "which pressing", because that decides the album artist, the track
    # order and whether there is a disc 2 at all.

    RELEASE_SEARCH_LIMIT = 25
    RELEASE_DETAIL_INCLUDES = "artist-credits+recordings+release-groups"

    async def search_releases(self, artist: Optional[str], album: str,
                              limit: int = 10) -> list[MBRelease]:
        """Editions of `album`, best match first. [] when album is empty."""
        album = (album or "").strip()
        if not album:
            return []
        query = f'release:"{_lucene_escape(album)}"'
        if artist:
            query = f'artist:"{_lucene_escape(artist)}" AND {query}'

        limit = max(1, min(limit, self.RELEASE_SEARCH_LIMIT))
        resp = await self._throttled_get("/release", {"query": query, "limit": str(limit)})
        resp.raise_for_status()
        releases = [_release_from(item, with_tracks=False)
                    for item in resp.json().get("releases", [])]
        # Official first, then earliest — the original pressing before the
        # anniversary boxes, which is what "the album" usually means. Search
        # relevance breaks ties; MusicBrainz returns equal scores unordered.
        releases.sort(key=lambda r: ((r.status or "").lower() != "official",
                                     r.year if r.year is not None else 9999))
        return releases

    async def get_release(self, release_id: str) -> Optional[MBRelease]:
        """One edition with its discs and tracks, or None when unknown."""
        release_id = (release_id or "").strip()
        if not _looks_like_mbid(release_id):
            return None
        resp = await self._throttled_get(f"/release/{release_id}",
                                         {"inc": self.RELEASE_DETAIL_INCLUDES})
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return _release_from(resp.json(), with_tracks=True)

    async def close(self):
        await self._client.aclose()
