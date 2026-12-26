"""IMDb tt-ID resolution across providers — the F8 seam.

The id reaches these clients from the user and goes into a query parameter, so
format validation happens before the request is built, not after.
"""

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.api.tvmaze import TVMazeClient, TVMazeShow   # noqa: E402

SHOW_JSON = {
    "id": 169, "name": "Breaking Bad", "premiered": "2008-01-20",
    "summary": "<p>A chemistry teacher…</p>", "status": "Ended",
    "genres": ["Drama"], "image": {"medium": "https://static.tvmaze.com/x.jpg"},
    "externals": {"imdb": "tt0903747", "thetvdb": 81189},
}


def client_with(handler) -> TVMazeClient:
    client = TVMazeClient()
    client._client = httpx.AsyncClient(base_url="https://api.tvmaze.com",
                                       transport=httpx.MockTransport(handler))
    return client


def test_lookup_returns_the_show_and_its_imdb_id():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json=SHOW_JSON)

    show = asyncio.run(client_with(handler).lookup_by_imdb("tt0903747"))
    assert isinstance(show, TVMazeShow)
    assert (show.id, show.name, show.year) == (169, "Breaking Bad", 2008)
    assert show.imdb_id == "tt0903747"
    assert seen == ["https://api.tvmaze.com/lookup/shows?imdb=tt0903747"]


def test_an_unknown_id_is_none_not_an_error():
    """404 is TVmaze's documented "no such show" answer."""
    handler = lambda request: httpx.Response(404, text="Not Found")
    assert asyncio.run(client_with(handler).lookup_by_imdb("tt9999999")) is None


def test_a_server_error_still_raises():
    handler = lambda request: httpx.Response(500, text="boom")
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(client_with(handler).lookup_by_imdb("tt0903747"))


@pytest.mark.parametrize("bad", ["", "0903747", "tt12", "tt0903747/../shows/1",
                                 "tt0903747&x=1", "nope"])
def test_a_malformed_id_never_reaches_the_wire(bad):
    def handler(request):
        raise AssertionError(f"request made for {bad!r}")

    with pytest.raises(ValueError):
        asyncio.run(client_with(handler).lookup_by_imdb(bad))


def test_search_results_carry_the_imdb_id_too():
    handler = lambda request: httpx.Response(200, json=[{"show": SHOW_JSON}])
    shows = asyncio.run(client_with(handler).search_shows("breaking bad"))
    assert shows[0].imdb_id == "tt0903747"


def test_a_show_without_externals_is_not_a_crash():
    bare = {k: v for k, v in SHOW_JSON.items() if k != "externals"}
    handler = lambda request: httpx.Response(200, json=bare)
    show = asyncio.run(client_with(handler).get_show(169))
    assert show.imdb_id is None


def test_the_documented_301_redirect_is_followed():
    """TVmaze answers /lookup/shows with 301 → /shows/{id}. httpx does not
    follow redirects by default, so the first cut of this raised on every
    successful lookup — caught only by hitting the real API."""
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/lookup/shows":
            return httpx.Response(301, headers={"Location": "https://api.tvmaze.com/shows/169"})
        return httpx.Response(200, json=SHOW_JSON)

    show = asyncio.run(client_with(handler).lookup_by_imdb("tt0903747"))
    assert show.id == 169
    assert seen == ["/lookup/shows", "/shows/169"]


def test_a_redirect_off_the_api_host_is_refused():
    """Following redirects is what makes a response able to steer the request.
    It stays inside api.tvmaze.com or it fails."""
    def handler(request):
        if request.url.path == "/lookup/shows":
            return httpx.Response(301, headers={"Location": "https://evil.example/shows/1"})
        return httpx.Response(200, json=SHOW_JSON)

    with pytest.raises(RuntimeError, match="redirected off-site"):
        asyncio.run(client_with(handler).lookup_by_imdb("tt0903747"))


# ── CS-011: resolving an id read from a name ──────────────────────────────

import asyncio                                          # noqa: E402

import app.main as main                                 # noqa: E402
from app.core.cache import provider_cache               # noqa: E402


class Finder:
    """TMDb's /find, answering from a table."""

    enabled = True

    def __init__(self, table=None):
        self.table = table or {}
        self.asked = []

    async def find_by_imdb_id(self, imdb_id):
        self.asked.append(imdb_id)
        return self.table.get(imdb_id, {})


class Disabled:
    enabled = False


class Films:
    enabled = True

    def __init__(self, kind="movie"):
        self.kind = kind

    async def get_by_imdb_id(self, imdb_id):
        from app.api.omdb import OMDbResult
        return OMDbResult(imdb_id=imdb_id, title="Heat", year=1995, media_type=self.kind)


class Shows:
    def __init__(self, show_id=None):
        self.show_id = show_id

    async def lookup_by_imdb(self, imdb_id):
        if self.show_id is None:
            return None
        return TVMazeShow(id=self.show_id, name="Show", genres=[])


@pytest.fixture
def providers(monkeypatch):
    provider_cache.clear()

    def install(tmdb=None, omdb=None, tvmaze=None):
        monkeypatch.setattr(main, "tmdb", tmdb or Disabled())
        monkeypatch.setattr(main, "omdb", omdb or Disabled())
        monkeypatch.setattr(main, "tvmaze", tvmaze or Shows())
    yield install
    provider_cache.clear()


def resolve(ids, media="movie"):
    return asyncio.run(main._resolve_detected_id(ids, media))


def test_a_tmdb_id_is_the_files_own_kind_of_record(providers):
    providers(tmdb=Finder())

    assert resolve({"tmdb": 603}, "movie")[0] == {"media": "movie", "source": "tmdb", "id": 603}
    assert resolve({"tmdb": 95396}, "series")[0] == {"media": "series", "source": "tmdb", "id": 95396}


def test_a_tmdb_id_without_a_key_says_so(providers):
    providers()

    record, why_not = resolve({"tmdb": 603})

    assert record is None and "without a TMDb key" in why_not


@pytest.mark.parametrize("found, expected", [
    ({"movie_results": [{"id": 603}]}, {"media": "movie", "source": "tmdb", "id": 603}),
    ({"tv_results": [{"id": 95396}]}, {"media": "series", "source": "tmdb", "id": 95396}),
    ({"tv_episode_results": [{"id": 1, "show_id": 95396, "season_number": 1,
                              "episode_number": 2}]},
     {"media": "series", "source": "tmdb", "id": 95396}),          # an episode's id → its show
])
def test_an_imdb_id_is_told_apart_as_a_film_a_show_or_an_episode(providers, found, expected):
    providers(tmdb=Finder({"tt0133093": found}))

    assert resolve({"imdb": "tt0133093"})[0] == expected


def test_without_tmdb_a_film_id_is_resolved_by_omdb(providers):
    providers(omdb=Films())

    assert resolve({"imdb": "tt0113277"})[0] == {"media": "movie", "source": "omdb", "id": "tt0113277"}


def test_a_series_id_falls_to_tvmaze_because_omdb_has_no_episodes(providers):
    providers(omdb=Films(kind="series"), tvmaze=Shows(show_id=82))

    assert resolve({"imdb": "tt0903747"}, "series")[0] == {
        "media": "series", "source": "tvmaze", "id": 82}


def test_an_id_nobody_knows_is_reported_not_guessed(providers):
    providers(tmdb=Finder())

    record, why_not = resolve({"imdb": "tt0000001"})

    assert record is None
    assert why_not == "The id tt0000001 in the name was not found by any provider available here."


def test_a_lookup_that_fails_degrades_to_the_next_provider(providers):
    class Broken(Finder):
        async def find_by_imdb_id(self, imdb_id):
            raise ConnectionError("no route")

    providers(tmdb=Broken(), omdb=Films())

    assert resolve({"imdb": "tt0113277"})[0]["source"] == "omdb"
