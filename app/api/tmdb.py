"""
TMDb API client — The Movie Database (movies + TV series).
Free API with generous limits. https://www.themoviedb.org/documentation/api
"""

import os
import re
import httpx

from app.api.draining import DrainingClient
from dataclasses import dataclass, field
from typing import Optional

from app.api.retry import MalformedResponse


API_BASE = "https://api.themoviedb.org/3"
IMAGE_BASE = "https://image.tmdb.org/t/p"

# An IMDb id is interpolated into the request PATH (/find/{id}), so its shape
# is validated before it is sent — the same guard omdb.get_by_imdb_id()
# applies to its own query parameter. Callers must not be trusted to have
# checked: a value carrying path separators or a query string would otherwise
# steer the request at a different TMDb endpoint.
_IMDB_ID_RE = re.compile(r"tt\d{7,8}")



@dataclass
class TMDbResult:
    id: int
    title: str
    year: Optional[int] = None
    overview: str = ""
    poster_path: Optional[str] = None
    media_type: str = ""  # "movie" or "tv"
    vote_average: float = 0.0
    original_title: str = ""
    genres: list[str] = field(default_factory=list)

    @property
    def poster_url(self) -> Optional[str]:
        if self.poster_path:
            return f"{IMAGE_BASE}/w342{self.poster_path}"
        return None

    @property
    def poster_url_small(self) -> Optional[str]:
        if self.poster_path:
            return f"{IMAGE_BASE}/w154{self.poster_path}"
        return None


@dataclass
class TMDbEpisode:
    season: int
    episode: int
    title: str
    air_date: Optional[str] = None
    overview: str = ""
    still_path: Optional[str] = None


@dataclass
class _SearchPage:
    """What one search page says about the whole result set.

    TMDb paginates and this app reads page 1 only. Keeping the totals means a
    caller can say the list is a slice instead of presenting twenty of a
    hundred as everything there is.
    """
    returned: int = 0
    total: Optional[int] = None
    pages: Optional[int] = None

    @property
    def truncated(self) -> bool:
        return ((type(self.total) is int and self.total > self.returned)
                or (type(self.pages) is int and self.pages > 1))


class SearchResults(list):
    """Search results, with what their page said about the whole set.

    The page used to be left on the client as `last_search`: one attribute
    for every search in progress, so two searches at once each overwrote the
    other's totals. It belongs to the answer it describes.
    """

    def __init__(self, results=(), page: Optional[_SearchPage] = None):
        super().__init__(results)
        self.page = page or _SearchPage(returned=len(self))


def _page_of(data: dict) -> _SearchPage:
    return _SearchPage(returned=len(data.get("results") or []),
                       total=data.get("total_results"), pages=data.get("total_pages"))


def _payload(resp, expect: str = "") -> dict:
    """The JSON object a TMDb response carries.

    A 200 whose body is not an object — an HTML error page from a proxy, a
    truncated reply — used to walk into `.get("results")` and raise a
    TypeError/AttributeError from the middle of a parse loop, which reached
    the caller as an unclassifiable crash. MalformedResponse is a provider
    failure like any other.
    """
    try:
        data = resp.json()
    except ValueError as exc:
        raise MalformedResponse(f"TMDb sent a body that is not JSON: {exc}") from None
    if not isinstance(data, dict):
        raise MalformedResponse(f"TMDb sent {type(data).__name__}, expected an object")
    if expect and not isinstance(data.get(expect), list):
        raise MalformedResponse(f"TMDb response has no {expect!r} list")
    return data


class TMDbClient(DrainingClient):
    def __init__(self, api_key: Optional[str] = None):
        # Priority: 1) Provided key, 2) Environment variable, 3) None (disabled)
        self.api_key = api_key or os.getenv("TMDB_API_KEY", "")
        self.enabled = bool(self.api_key)
        # Metadata language (ISO code like "de-DE"; empty = TMDb default,
        # en-US). Set as a CLIENT-level param so every request — search,
        # season fetch, details — is localized from one place; httpx merges
        # client params into each request automatically.
        self.language = os.getenv("TMDB_LANGUAGE", "").strip()

        base_params: dict = {}
        if self.api_key:
            base_params["api_key"] = self.api_key
        if self.language:
            base_params["language"] = self.language

        self._client = httpx.AsyncClient(
            base_url=API_BASE,
            params=base_params,
            timeout=15.0,
            headers={"Accept": "application/json"},
        )

    async def search_movie(
        self,
        query: str,
        year: Optional[int] = None,
    ) -> list[TMDbResult]:
        if not self.enabled:
            return []
        # Always unfiltered — CineSort organizes files the user already has, so
        # there is nothing to gate. (TMDb hides adult titles unless asked.)
        params = {"query": query, "include_adult": "true"}
        if year:
            params["year"] = str(year)
        resp = await self._get("/search/movie", params=params)
        resp.raise_for_status()
        data = _payload(resp, "results")
        # One page is what this app asks for and all it uses; the results
        # carry what was left, so a caller can say "the first 20 of 134"
        # instead of implying the list is complete.
        results = SearchResults(page=_page_of(data))
        for item in data.get("results", []):
            if not isinstance(item, dict) or item.get("id") is None:
                continue        # a row this app cannot address is not a result
            release = item.get("release_date", "") or ""
            results.append(TMDbResult(
                id=item["id"],
                title=item.get("title", ""),
                year=int(release[:4]) if len(release) >= 4 else None,
                overview=item.get("overview", ""),
                poster_path=item.get("poster_path"),
                media_type="movie",
                vote_average=item.get("vote_average", 0),
                original_title=item.get("original_title", ""),
            ))
        return results

    async def search_tv(self, query: str, year: Optional[int] = None) -> list[TMDbResult]:
        if not self.enabled:
            return []
        params = {"query": query}
        if year:
            params["first_air_date_year"] = str(year)
        resp = await self._get("/search/tv", params=params)
        resp.raise_for_status()
        data = _payload(resp, "results")
        results = SearchResults(page=_page_of(data))
        for item in data.get("results", []):
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            first_air = item.get("first_air_date", "") or ""
            results.append(TMDbResult(
                id=item["id"],
                title=item.get("name", ""),
                year=int(first_air[:4]) if len(first_air) >= 4 else None,
                overview=item.get("overview", ""),
                poster_path=item.get("poster_path"),
                media_type="tv",
                vote_average=item.get("vote_average", 0),
                original_title=item.get("original_name", ""),
            ))
        return results

    async def get_tv_season(self, tv_id: int, season: int) -> list[TMDbEpisode]:
        resp = await self._get(f"/tv/{tv_id}/season/{season}")
        resp.raise_for_status()
        data = _payload(resp, "episodes")
        episodes = []
        for ep in data.get("episodes", []):
            if not isinstance(ep, dict):
                continue
            episodes.append(TMDbEpisode(
                season=ep.get("season_number", season),
                episode=ep.get("episode_number", 0),
                title=ep.get("name", ""),
                air_date=ep.get("air_date"),
                overview=ep.get("overview", ""),
                still_path=ep.get("still_path"),
            ))
        return episodes

    async def get_episode_groups(self, tv_id: int) -> list[dict]:
        """The alternate orders TMDb publishes for a show — DVD, absolute,
        digital and so on — as summaries. Asked for on demand only: an
        ordinary match never needs it."""
        resp = await self._get(f"/tv/{tv_id}/episode_groups")
        resp.raise_for_status()
        data = _payload(resp, "results")
        return [{
            "id": str(item["id"]),
            "name": item.get("name") or "",
            "description": item.get("description") or "",
            "type": item.get("type"),
            "episode_count": item.get("episode_count") or 0,
            "group_count": item.get("group_count") or 0,
        } for item in data["results"] if isinstance(item, dict) and item.get("id")]

    async def get_episode_group(self, group_id: str) -> dict:
        """One episode group in full: its groups, and in each the episodes
        with their aired season and episode numbers and their order."""
        resp = await self._get(f"/tv/episode_group/{group_id}")
        resp.raise_for_status()
        return _payload(resp, "groups")

    async def get_tv_details(self, tv_id: int) -> dict:
        """A show's record, with its ids on other databases under
        ``external_ids`` — one request for what used to take two."""
        resp = await self._get(
            f"/tv/{tv_id}", params={"append_to_response": "external_ids"})
        resp.raise_for_status()
        return _payload(resp)

    async def get_tv_external_ids(self, tv_id: int) -> dict:
        """A show's ids on other databases: ``{'imdb_id': 'tt0903747', …}``.

        TMDb keeps these off the main /tv record, which is why series matches
        carried an empty {imdbid} while films had one — the id was simply never
        asked for. Empty dict when no key is configured, mirroring the other
        calls here.
        """
        if not self.enabled:
            return {}
        resp = await self._get(f"/tv/{int(tv_id)}/external_ids")
        resp.raise_for_status()
        return _payload(resp)

    async def get_movie_details(self, movie_id: int) -> dict:
        resp = await self._get(f"/movie/{movie_id}")
        resp.raise_for_status()
        return _payload(resp)

    async def find_by_imdb_id(self, imdb_id: str) -> dict:
        """TMDb records for an IMDb tt-ID:
        ``{'movie_results': [...], 'tv_results': [...]}``.

        This is the bridge from an IMDb id to the TMDb id that the TMDb-only
        flows need — episode lists above all, which OMDb cannot serve at any
        price. Empty dict when no key is configured (mirrors search_movie /
        search_tv returning [] while disabled); ValueError on a malformed id.
        """
        if not self.enabled:
            return {}
        if not _IMDB_ID_RE.fullmatch(imdb_id):
            raise ValueError(f"Invalid IMDb ID format: {imdb_id!r}")
        resp = await self._get(
            f"/find/{imdb_id}", params={"external_source": "imdb_id"})
        resp.raise_for_status()
        return _payload(resp)
