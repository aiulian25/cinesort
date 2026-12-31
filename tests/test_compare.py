"""Comparing two candidates — FEAT-003 (the backend half).

A list of cards answers "which of these looks right". It does not answer
"what is actually different between these two", which is the whole of a
remake or a same-named reboot.

The risk here is not the HTTP: it is that two providers describe a show
differently, and a comparison that papered over that would be worse than no
comparison. So every provider is reduced to ONE shape, a field a provider
does not carry comes back None (to be labelled, not blanked), and one
candidate failing still leaves the other side on screen.
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                      # noqa: E402

import app.main as main                                     # noqa: E402
from app.api.tvmaze import TVMazeShow                       # noqa: E402

TMDB_SHOW = {
    "id": 1396, "name": "Breaking Bad", "original_name": "Breaking Bad",
    "first_air_date": "2008-01-20", "overview": "A chemistry teacher…",
    "status": "Ended", "genres": [{"name": "Drama"}, {"name": "Crime"}],
    "number_of_seasons": 5, "number_of_episodes": 62, "poster_path": "/x.jpg",
}


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


@pytest.fixture(autouse=True)
def no_cache(monkeypatch):
    """The 15-minute provider cache is process-wide; these tests are not."""
    monkeypatch.setattr(main, "cached", lambda key, factory: factory())


def compare(client, kind, *candidates):
    response = client.post("/api/compare",
                           json={"kind": kind, "candidates": list(candidates)})
    assert response.status_code == 200, response.text
    return response.json()["records"]


# ── one shape, whatever answered ─────────────────────────────────────────

def test_a_tmdb_series_is_reduced_to_the_comparison_shape(client, monkeypatch):
    async def details(show_id):
        return TMDB_SHOW

    async def external(show_id):
        return {"imdb_id": "tt0903747"}

    monkeypatch.setattr(main.tmdb, "get_tv_details", details)
    monkeypatch.setattr(main.tmdb, "get_tv_external_ids", external)

    [record] = compare(client, "tv", {"id": 1396, "source": "tmdb"})

    assert record["title"] == "Breaking Bad"
    assert record["original_title"] == "Breaking Bad"
    assert record["year"] == 2008
    assert record["status"] == "Ended"
    assert record["genres"] == ["Drama", "Crime"]
    assert (record["seasons"], record["episodes"]) == (5, 62)
    assert record["imdb_id"] == "tt0903747"
    assert record["provenance"] == {"provider": "tmdb", "endpoint": "/tv/1396"}


def test_a_tvmaze_series_is_reduced_to_the_same_shape(client, monkeypatch):
    class Episode:
        def __init__(self, season):
            self.season = season

    async def show(show_id):
        return TVMazeShow(id=169, name="Breaking Bad", year=2008,
                          summary="A chemistry teacher…", status="Ended",
                          genres=["Drama", "Crime"], imdb_id="tt0903747")

    async def episodes(show_id):
        return [Episode(season) for season in (1, 1, 2, 2, 3)]

    monkeypatch.setattr(main.tvmaze, "get_show", show)
    monkeypatch.setattr(main.tvmaze, "get_episodes", episodes)

    [record] = compare(client, "tv", {"id": 169, "source": "tvmaze"})

    assert record["title"] == "Breaking Bad"
    assert (record["seasons"], record["episodes"]) == (3, 5)
    assert record["provenance"]["endpoint"] == "/shows/169"


def test_a_field_a_provider_does_not_publish_is_none_not_an_echo(client, monkeypatch):
    """TVmaze serves one name per show. Echoing it into "original title"
    would claim the two agree about something neither was asked."""
    async def show(show_id):
        return TVMazeShow(id=169, name="Breaking Bad", year=2008)

    async def episodes(show_id):
        return []

    monkeypatch.setattr(main.tvmaze, "get_show", show)
    monkeypatch.setattr(main.tvmaze, "get_episodes", episodes)

    [record] = compare(client, "tv", {"id": 169, "source": "tvmaze"})

    assert record["original_title"] is None
    assert record["status"] is None


def test_episode_coverage_is_none_when_the_list_could_not_be_read(client, monkeypatch):
    """None means "we do not know", which is not the same as zero episodes."""
    async def show(show_id):
        return TVMazeShow(id=169, name="Breaking Bad")

    async def episodes(show_id):
        raise RuntimeError("tvmaze is having a bad day")

    monkeypatch.setattr(main.tvmaze, "get_show", show)
    monkeypatch.setattr(main.tvmaze, "get_episodes", episodes)

    [record] = compare(client, "tv", {"id": 169, "source": "tvmaze"})

    assert record["seasons"] is None and record["episodes"] is None
    assert record["title"] == "Breaking Bad"


def test_a_tvmaze_summary_is_stripped_of_its_markup(client, monkeypatch):
    """TVmaze serves HTML. Escaped into a table cell it reads as "<p><b>…",
    which is safe and unreadable — the same stripping every other synopsis in
    the app goes through."""
    async def show(show_id):
        return TVMazeShow(id=169, name="Breaking Bad",
                          summary="<p><b>Breaking Bad</b> follows Walter White.</p>")

    async def episodes(show_id):
        return []

    monkeypatch.setattr(main.tvmaze, "get_show", show)
    monkeypatch.setattr(main.tvmaze, "get_episodes", episodes)

    [record] = compare(client, "tv", {"id": 169, "source": "tvmaze"})

    assert record["overview"] == "Breaking Bad follows Walter White."
    assert "<" not in record["overview"]


def test_an_overview_is_capped_rather_than_pasted_whole(client, monkeypatch):
    async def show(show_id):
        return TVMazeShow(id=169, name="Show", summary="x" * 2000)

    async def episodes(show_id):
        return []

    monkeypatch.setattr(main.tvmaze, "get_show", show)
    monkeypatch.setattr(main.tvmaze, "get_episodes", episodes)

    [record] = compare(client, "tv", {"id": 169, "source": "tvmaze"})

    assert len(record["overview"]) == 300


def test_a_movie_carries_no_episode_coverage_at_all(client, monkeypatch):
    async def details(movie_id):
        return {"id": 27205, "title": "Inception", "original_title": "Inception",
                "release_date": "2010-07-16", "overview": "A thief…",
                "status": "Released", "genres": [{"name": "Action"}],
                "imdb_id": "tt1375666"}

    monkeypatch.setattr(main.tmdb, "get_movie_details", details)

    [record] = compare(client, "movie", {"id": 27205, "source": "tmdb"})

    assert record["year"] == 2010
    assert record["seasons"] is None and record["episodes"] is None
    assert record["provenance"]["endpoint"] == "/movie/27205"


# ── two at once ──────────────────────────────────────────────────────────

def test_two_candidates_come_back_in_the_order_they_were_asked(client, monkeypatch):
    async def details(show_id):
        return dict(TMDB_SHOW, id=show_id, name=f"Show {show_id}")

    async def external(show_id):
        return {}

    monkeypatch.setattr(main.tmdb, "get_tv_details", details)
    monkeypatch.setattr(main.tmdb, "get_tv_external_ids", external)

    records = compare(client, "tv", {"id": 1, "source": "tmdb"}, {"id": 2, "source": "tmdb"})

    assert [r["title"] for r in records] == ["Show 1", "Show 2"]


def test_one_candidate_failing_still_shows_the_other(client, monkeypatch):
    """Half an answer is exactly what the user opened this to resolve."""
    async def details(show_id):
        if show_id == 2:
            raise RuntimeError("that record is gone")
        return dict(TMDB_SHOW, id=show_id)

    async def external(show_id):
        return {}

    monkeypatch.setattr(main.tmdb, "get_tv_details", details)
    monkeypatch.setattr(main.tmdb, "get_tv_external_ids", external)

    first, second = compare(client, "tv", {"id": 1, "source": "tmdb"},
                            {"id": 2, "source": "tmdb"})

    assert first["title"] == "Breaking Bad"
    assert "error" in second and "gone" in second["error"]


def test_an_api_key_never_reaches_a_comparison_error(client, monkeypatch):
    """The same redaction every provider path uses: a failing URL must not
    put the user's key into a dialog."""
    async def details(show_id):
        raise RuntimeError("401 for https://api.themoviedb.org/3/tv/1?api_key=secret-key-value")

    async def external(show_id):
        return {}

    monkeypatch.setattr(main.tmdb, "get_tv_details", details)
    monkeypatch.setattr(main.tmdb, "get_tv_external_ids", external)

    [record] = compare(client, "tv", {"id": 1, "source": "tmdb"})

    assert "secret-key-value" not in record["error"]


# ── what may be asked ────────────────────────────────────────────────────

def test_more_than_two_candidates_is_refused(client):
    response = client.post("/api/compare", json={"kind": "tv", "candidates": [
        {"id": 1, "source": "tmdb"}, {"id": 2, "source": "tmdb"}, {"id": 3, "source": "tmdb"}]})
    assert response.status_code == 422


@pytest.mark.parametrize("candidate", [
    {"id": 1}, {"source": "tmdb"}, {"id": 1, "source": "netflix"},
    {"id": "", "source": "tmdb"}, "not an object",
])
def test_a_candidate_that_is_not_one_is_refused(client, candidate):
    response = client.post("/api/compare",
                           json={"kind": "tv", "candidates": [candidate]})
    assert response.status_code == 422


def test_a_kind_that_is_not_tv_or_movie_is_refused(client):
    response = client.post("/api/compare",
                           json={"kind": "music", "candidates": [{"id": 1, "source": "tmdb"}]})
    assert response.status_code == 422


# ── CS-006: a comparison is of two RECORDS, each from its own provider ────

def test_two_same_named_films_from_two_providers_are_each_fetched_from_their_own(client, monkeypatch):
    """The pair a tie offers: same title, same year, different providers."""
    asked = []

    class TMDb:
        enabled = True

        async def get_movie_details(self, movie_id):
            asked.append(("tmdb", movie_id))
            return {"id": movie_id, "title": "North", "release_date": "2021-03-01",
                    "imdb_id": "tt0000301", "genres": [], "overview": "The TMDb one."}

    class OMDb:
        enabled = True

        async def get_by_imdb_id(self, imdb_id):
            asked.append(("omdb", imdb_id))
            from app.api.omdb import OMDbResult
            return OMDbResult(imdb_id=imdb_id, title="North", year=2021, overview="The OMDb one.")

    monkeypatch.setattr(main, "tmdb", TMDb())
    monkeypatch.setattr(main, "omdb", OMDb())

    records = compare(client, "movie", {"id": 3001, "source": "tmdb"},
                      {"id": "tt0000999", "source": "omdb"})

    assert sorted(asked) == [("omdb", "tt0000999"), ("tmdb", 3001)]
    assert [(record["source"], str(record["id"])) for record in records] == [
        ("tmdb", "3001"), ("omdb", "tt0000999")]
    assert [record["overview"] for record in records] == ["The TMDb one.", "The OMDb one."]


# ── CS-013: the two best candidates of a question can be compared ────────

def test_the_two_closest_candidates_of_a_question_are_what_the_comparison_fetches(client, monkeypatch):
    """A near tie becomes a question whose candidates arrive ranked; the
    comparison is asked about the first two exactly as they were offered."""
    import asyncio
    from app.api.tmdb import TMDbResult
    from app.core.cache import provider_cache

    class Films:
        enabled = True

        async def search_movie(self, query, year=None):
            return [TMDbResult(id=202, title="The Long Nights", year=2015, media_type="movie"),
                    TMDbResult(id=201, title="The Long Night", year=2007, media_type="movie")]

        async def get_movie_details(self, movie_id):
            titles = {201: "The Long Night", 202: "The Long Nights"}
            return {"id": movie_id, "title": titles[movie_id], "release_date": "2007-01-01",
                    "imdb_id": None, "genres": [], "overview": ""}

    monkeypatch.setattr(main, "tmdb", Films())
    monkeypatch.setattr(main.omdb, "enabled", False, raising=False)
    provider_cache.clear()
    file = {"path": "/media/The.Long.Night.mkv", "filename": "The.Long.Night.mkv",
            "media_type": "movie", "clean_name": "The Long Night", "year": None}
    answer = asyncio.run(main._match_files_impl(
        main.MatchRequest(files=[file], datasource="tmdb"), progress={}))
    offered = answer["selections"][0]["candidates"]

    records = compare(client, "movie", *[{"id": c["id"], "source": c["datasource"]}
                                         for c in offered[:2]])

    assert [c["id"] for c in offered] == [201, 202]                 # ranked, not as listed
    assert [record["title"] for record in records] == ["The Long Night", "The Long Nights"]


# ── CS-016: a question built from two simultaneous searches ──────────────

def test_candidates_from_two_providers_arrive_in_one_order_and_compare_from_their_own(client, monkeypatch):
    """TMDb and OMDb each return a different film of one title and year, and
    are searched at the same time. The question lists them in a fixed order
    whichever answered first, and each is compared from its own provider."""
    import asyncio
    from app.api.omdb import OMDbResult
    from app.api.tmdb import TMDbResult
    from app.core.cache import provider_cache

    asked = []

    class TMDb:
        enabled = True

        async def search_movie(self, query, year=None):
            await asyncio.sleep(0.01)                       # answers second
            return [TMDbResult(id=949, title="Heat", year=1995, media_type="movie")]

        async def get_movie_details(self, movie_id):
            asked.append(("tmdb", movie_id))
            return {"id": movie_id, "title": "Heat", "release_date": "1995-12-15",
                    "imdb_id": "tt0113277", "genres": [], "overview": "TMDb's."}

    class OMDb:
        enabled = True

        async def search_movie(self, query, year=None):
            return [OMDbResult(imdb_id="tt0000999", title="Heat", year=1995)]

        async def get_by_imdb_id(self, imdb_id):
            asked.append(("omdb", imdb_id))
            return OMDbResult(imdb_id=imdb_id, title="Heat", year=1995, overview="OMDb's.")

    monkeypatch.setattr(main, "tmdb", TMDb())
    monkeypatch.setattr(main, "omdb", OMDb())
    provider_cache.clear()
    film = {"path": "/media/Heat.1995.mkv", "filename": "Heat.1995.mkv",
            "media_type": "movie", "clean_name": "Heat", "year": 1995}
    answer = asyncio.run(main._match_files_impl(
        main.MatchRequest(files=[film], datasource="tmdb"), progress={}))
    offered = [(c["datasource"], c["id"]) for c in answer["selections"][0]["candidates"]]
    asked.clear()

    records = compare(client, "movie", *[{"id": identifier, "source": source}
                                         for source, identifier in offered])

    assert offered == [("omdb", "tt0000999"), ("tmdb", 949)]
    assert sorted(asked) == [("omdb", "tt0000999"), ("tmdb", 949)]
    assert [record["overview"] for record in records] == ["OMDb's.", "TMDb's."]


@pytest.mark.parametrize("mode", ["appended", "missing", "timeout"])
def test_optional_id_does_not_hide_series(client, monkeypatch, mode):
    async def details(show_id):
        if mode == "appended":
            return dict(TMDB_SHOW, external_ids={"imdb_id": "tt0903747"})
        return TMDB_SHOW

    async def external(show_id):
        if mode == "appended":
            pytest.fail("redundant standalone ID request")
        if mode == "timeout":
            raise TimeoutError("private provider URL")
        return {}

    monkeypatch.setattr(main.tmdb, "get_tv_details", details)
    monkeypatch.setattr(main.tmdb, "get_tv_external_ids", external)
    [record] = compare(client, "tv", {"id": 1396, "source": "tmdb"})
    assert (record["title"], record["year"]) == ("Breaking Bad", 2008)
    assert record["imdb_id"] == ("tt0903747" if mode == "appended" else None)
    assert record.get("imdb_warning") == ("IMDb lookup failed" if mode == "timeout" else None)
    assert record["provenance"]["provider"] == "tmdb"
