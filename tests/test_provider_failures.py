"""Provider failures, classified — FIX-023.

A service outage must not look like a poor match, and a revoked key must not
look like either. Three things were inconsistent: a 401 was answered by
broadening the query five more times (same refusal, five more requests), a
details call outside the per-provider handling took the WHOLE batch down with
it, and the warnings those paths printed went to stdout — where `--json` puts
the document automation reads.

No network: every client call is a stub that raises the status this app would
see, and the two HTTP-shaped helpers are fed httpx responses built here.
"""

import asyncio
import io
import sys
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.main as main                              # noqa: E402
from app.api import retry                            # noqa: E402
from app.api.omdb import raise_if_auth_error         # noqa: E402
from app.api.retry import MalformedResponse, classify, is_fatal   # noqa: E402
from app.api.tmdb import _SearchPage, _payload       # noqa: E402
from app.api.tvmaze import _rows                     # noqa: E402
from app.core.cache import provider_cache            # noqa: E402


def response(status, **kwargs):
    request = httpx.Request("GET", "https://api.example.invalid/search")
    return httpx.Response(status, request=request, **kwargs)


def http_error(status, body=None):
    request = httpx.Request("GET", "https://api.example.invalid/search?api_key=SECRET")
    return httpx.HTTPStatusError(
        "boom", request=request,
        response=httpx.Response(status, request=request, json=body or {}))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    provider_cache.clear()
    yield
    provider_cache.clear()


# ── the classes ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("status, kind, fatal", [
    (401, retry.AUTH, True),
    (403, retry.AUTH, True),
    (404, retry.NOT_FOUND, True),
    (429, retry.RATE_LIMIT, False),
    (500, retry.UNAVAILABLE, False),
    (503, retry.UNAVAILABLE, False),
    (418, retry.UNKNOWN, False),
])
def test_each_status_has_one_meaning(status, kind, fatal):
    error = http_error(status)
    assert classify(error) == kind
    assert is_fatal(error) is fatal


@pytest.mark.parametrize("exc, kind", [
    (httpx.ReadTimeout("slow"), retry.TIMEOUT),
    (httpx.ConnectError("refused"), retry.NETWORK),
    (MalformedResponse("not json"), retry.MALFORMED),
    (KeyError("id"), retry.MALFORMED),
    (RuntimeError("?"), retry.UNKNOWN),
])
def test_the_non_status_failures_are_classified_too(exc, kind):
    assert classify(exc) == kind


def test_a_revoked_key_is_worded_for_the_person_who_can_fix_it():
    failure = main._provider_failure("tmdb", http_error(401))

    assert failure["kind"] == retry.AUTH and failure["fatal"] is True
    assert "API key" in failure["message"] and "Settings" in failure["message"]
    assert "SECRET" not in failure["message"] + failure["detail"]


def test_a_url_bearing_message_has_its_key_redacted():
    """httpx puts the request URL in the message, and for these providers the
    URL is where the key is. Same guard `_sanitize_error` has always had, now
    on the path a classified failure takes."""
    request = httpx.Request("GET", "https://api.themoviedb.org/3/search/tv")
    error = httpx.HTTPStatusError(
        "Client error '401 Unauthorized' for url "
        "'https://api.themoviedb.org/3/search/tv?api_key=SECRETKEY&query=x'",
        request=request, response=httpx.Response(401, request=request))

    failure = main._provider_failure("tmdb", error)

    assert "SECRETKEY" not in failure["detail"]
    assert "api_key=***" in failure["detail"]


@pytest.mark.parametrize("status, fragment", [
    (429, "rate-limiting"),
    (500, "problem on their side"),
    (404, "no such record"),
])
def test_the_other_classes_say_what_happened(status, fragment):
    assert fragment in main._provider_failure("tmdb", http_error(status))["message"]


# ── a fatal failure stops the cascade ───────────────────────────────────

def cascade(exc_factory, query="The Daily Show With Someone", year=2024):
    """Run the search cascade with a stub that always raises, counting calls."""
    calls = []

    async def search(q, y):
        calls.append((q, y))
        raise exc_factory()

    errors = io.StringIO()
    with redirect_stderr(errors):
        results, failures = asyncio.run(
            main._cascade_search(search, query, year, provider="tmdb"))
    return calls, results, failures, errors.getvalue()


def test_a_revoked_key_is_asked_exactly_once():
    """Measured before the fix: six requests, each refused identically, and
    the row then read "no results"."""
    calls, results, failures, _ = cascade(lambda: http_error(401))

    assert len(calls) == 1
    assert results == []
    assert [f["kind"] for f in failures] == [retry.AUTH]


def test_a_missing_record_also_stops_the_cascade():
    calls, _results, failures, _ = cascade(lambda: http_error(404))
    assert len(calls) == 1 and failures[0]["kind"] == retry.NOT_FOUND


def test_a_transient_failure_still_tries_the_broader_queries():
    """The cascade exists because a noisy filename needs trimming — an outage
    must not switch that off."""
    calls, _results, failures, _ = cascade(lambda: http_error(500))

    assert len(calls) > 1
    assert {f["kind"] for f in failures} == {retry.UNAVAILABLE}


def test_a_later_query_variant_can_still_succeed():
    attempts = []

    async def search(q, y):
        attempts.append(q)
        if len(attempts) < 3:
            raise http_error(500)
        return ["a show"]

    with redirect_stderr(io.StringIO()):
        results, failures = asyncio.run(
            main._cascade_search(search, "Noisy Release Name Here", None, provider="tmdb"))

    assert results == ["a show"]
    assert len(failures) == 2      # reported, and not fatal


# ── diagnostics do not go where the protocol goes ───────────────────────

def test_search_warnings_go_to_stderr():
    out, err = io.StringIO(), io.StringIO()

    async def search(q, y):
        raise http_error(500)

    with redirect_stdout(out), redirect_stderr(err):
        asyncio.run(main._cascade_search(search, "Show", None, provider="tmdb"))

    assert out.getvalue() == ""
    assert "[WARN]" in err.getvalue() and "tmdb" in err.getvalue()
    assert "SECRET" not in err.getvalue()


# ── one failing call does not take the batch with it ────────────────────

class ShowFound:
    """A search that succeeds, so the caller proceeds to the details call."""
    id, title, year = 7, "Show", 2001
    poster_url_small = None
    overview = ""
    vote_average = 0
    original_title = ""


class DetailsFails:
    enabled = True

    def __init__(self, exc_factory):
        self.exc_factory = exc_factory

    async def search_tv(self, query, year=None):
        return [ShowFound()]

    async def get_tv_details(self, tv_id):
        raise self.exc_factory()

    async def get_tv_external_ids(self, tv_id):
        return {}

    async def search_movie(self, query, year=None):
        return []


class NoOMDb:
    enabled = False

    async def search_movie(self, query, year=None):
        return []

    async def get_by_imdb_id(self, imdb_id):
        return None


def match(files, monkeypatch, tmdb_stub):
    monkeypatch.setattr(main, "tmdb", tmdb_stub)
    monkeypatch.setattr(main, "omdb", NoOMDb())
    request = main.MatchRequest(files=files, datasource="tmdb")
    with redirect_stderr(io.StringIO()):
        return asyncio.run(main._match_files_impl(request, progress={}))


EPISODE = {"path": "/m/Show.S01E01.mkv", "filename": "Show.S01E01.mkv",
           "media_type": "series", "clean_name": "Show", "season": 1,
           "episode": 1, "year": None}
FILM = {"path": "/m/Other.2001.mkv", "filename": "Other.2001.mkv",
        "media_type": "movie", "clean_name": "Other", "year": 2001,
        "season": None, "episode": None}


@pytest.mark.parametrize("status", [500, 401, 404])
def test_a_details_failure_leaves_every_other_row_alive(monkeypatch, status):
    """It used to raise out of the whole match: the unrelated film lost its
    row too, and the client saw a 500 instead of two answers."""
    data = match([EPISODE, FILM], monkeypatch, DetailsFails(lambda: http_error(status)))

    assert len(data["results"]) == 2
    rows = {r["filename"]: r for r in data["results"]}
    assert rows["Show.S01E01.mkv"]["matched"] is False
    assert rows["Show.S01E01.mkv"]["reason"]
    assert "tmdb" in data["source_errors"]


def test_the_failure_reaches_the_response_classified(monkeypatch):
    data = match([EPISODE], monkeypatch, DetailsFails(lambda: http_error(500)))

    kinds = [f["kind"] for f in data["provider_failures"]]
    assert retry.UNAVAILABLE in kinds
    assert all({"provider", "kind", "fatal", "message", "detail"} <= set(f)
               for f in data["provider_failures"])


def test_a_malformed_details_body_is_a_provider_failure_not_a_crash(monkeypatch):
    data = match([EPISODE], monkeypatch,
                 DetailsFails(lambda: MalformedResponse("TMDb sent list")))

    assert data["results"][0]["matched"] is False
    assert [f["kind"] for f in data["provider_failures"]] == [retry.MALFORMED]


# ── the clients refuse a body they cannot read ─────────────────────────

@pytest.mark.parametrize("body, kwargs", [
    (None, {"content": b"<html>Gateway timeout</html>"}),
    ([1, 2, 3], {}),
    ({"no_results_key": True}, {}),
])
def test_tmdb_refuses_a_response_that_is_not_the_documented_shape(body, kwargs):
    resp = response(200, json=body, **kwargs) if body is not None else response(200, **kwargs)
    with pytest.raises(MalformedResponse):
        _payload(resp, "results")


def test_tmdb_accepts_the_documented_shape():
    assert _payload(response(200, json={"results": []}), "results") == {"results": []}


@pytest.mark.parametrize("body, kwargs", [
    (None, {"content": b"not json"}),
    ({"an": "object"}, {}),
])
def test_tvmaze_refuses_anything_but_an_array(body, kwargs):
    resp = response(200, json=body, **kwargs) if body is not None else response(200, **kwargs)
    with pytest.raises(MalformedResponse):
        _rows(resp)


def test_tvmaze_accepts_an_array():
    assert _rows(response(200, json=[{"show": {"id": 1}}])) == [{"show": {"id": 1}}]


def test_omdbs_200_with_an_invalid_key_becomes_an_auth_failure():
    """OMDb reports a bad key with HTTP 200 and a body flag, so the status
    code cannot classify it — and "no results" sent the cascade on to broaden
    a query that could never succeed."""
    with pytest.raises(httpx.HTTPStatusError) as raised:
        raise_if_auth_error({"Response": "False", "Error": "Invalid API key!"})

    assert classify(raised.value) == retry.AUTH


@pytest.mark.parametrize("error", ["Movie not found!", "Incorrect IMDb ID.", ""])
def test_an_ordinary_omdb_miss_is_not_an_auth_failure(error):
    assert raise_if_auth_error({"Response": "False", "Error": error}) is None


# ── a slice says it is a slice ─────────────────────────────────────────

def test_a_search_page_reports_what_it_left_behind():
    assert _SearchPage(returned=20, total=134, pages=7).truncated is True
    assert _SearchPage(returned=3, total=3, pages=1).truncated is False
    assert _SearchPage(returned=0, total=None).truncated is False


def test_a_selection_prompt_names_its_source_and_its_total():
    candidates = [{"id": n, "name": f"Show {n}"} for n in range(23)]

    payload = main._selection_payload("Show", "tvmaze", candidates)

    assert payload["source"] == "tvmaze"
    assert payload["total_candidates"] == 23
    assert len(payload["candidates"]) == main.MAX_SELECTION_CANDIDATES


# ── a pick carries the provider its id came from ───────────────────────

class TwoShows:
    """TMDb finds nothing; the request's own source is ambiguous on TVmaze."""
    enabled = True

    async def search_tv(self, query, year=None):
        return []

    async def search_movie(self, query, year=None):
        return []


def test_a_fallback_ambiguity_is_offered_with_its_own_source(monkeypatch):
    """The prompt used to be discarded: its ids belong to the fallback, and
    answering would have queried the request's datasource with them."""
    from app.api.tvmaze import TVMazeShow

    async def search_shows(query):
        return [TVMazeShow(id=101, name="Show", year=2001),
                TVMazeShow(id=102, name="Show", year=2011)]

    monkeypatch.setattr(main, "tmdb", TwoShows())
    monkeypatch.setattr(main, "omdb", NoOMDb())
    monkeypatch.setattr(main.tvmaze, "search_shows", search_shows)
    request = main.MatchRequest(files=[EPISODE], datasource="tmdb")
    with redirect_stderr(io.StringIO()):
        data = asyncio.run(main._match_files_impl(request, progress={}))

    selection = (data.get("selections") or [None])[0]
    assert selection, "the fallback's ambiguity was discarded"
    assert selection["source"] == "tvmaze"
    assert {c["id"] for c in selection["candidates"]} == {101, 102}


def test_a_picked_id_is_fetched_from_the_provider_that_produced_it(monkeypatch):
    """The reason the prompt needs a source at all: the id is only meaningful
    there."""
    from app.api.tvmaze import TVMazeEpisode, TVMazeShow
    asked = []

    async def get_show(show_id):
        asked.append(("tvmaze", show_id))
        return TVMazeShow(id=show_id, name="Show", year=2001)

    async def get_episodes(show_id):
        return [TVMazeEpisode(season=1, episode=1, title="Pilot")]

    class TMDbWatcher(TwoShows):
        async def get_tv_details(self, tv_id):
            asked.append(("tmdb", tv_id))
            return {"name": "Wrong Show", "seasons": []}

    monkeypatch.setattr(main, "tmdb", TMDbWatcher())
    monkeypatch.setattr(main, "omdb", NoOMDb())
    monkeypatch.setattr(main.tvmaze, "get_show", get_show)
    monkeypatch.setattr(main.tvmaze, "get_episodes", get_episodes)

    request = main.MatchRequest(files=[EPISODE], datasource="tmdb",
                                selected_show_id=101, selected_show_name="Show",
                                selected_show_source="tvmaze")
    with redirect_stderr(io.StringIO()):
        data = asyncio.run(main._match_files_impl(request, progress={}))

    assert asked == [("tvmaze", 101)], asked
    assert data["results"][0]["matched"] is True


def test_without_a_source_a_pick_still_uses_the_request_datasource(monkeypatch):
    """Unchanged for every existing caller, including the CLI's --show-id."""
    asked = []

    class TMDbPick(TwoShows):
        async def get_tv_details(self, tv_id):
            asked.append(tv_id)
            return {"name": "Show", "first_air_date": "2001-01-01", "seasons": []}

        async def get_tv_external_ids(self, tv_id):
            return {}

    monkeypatch.setattr(main, "tmdb", TMDbPick())
    monkeypatch.setattr(main, "omdb", NoOMDb())
    request = main.MatchRequest(files=[EPISODE], datasource="tmdb",
                                selected_show_id=55, selected_show_name="Show")
    with redirect_stderr(io.StringIO()):
        asyncio.run(main._match_files_impl(request, progress={}))

    assert asked == [55]


# ── the selected path is contained like the automatic one ──────────────

class PickedShowFails:
    """The provider refuses the show the user picked by id."""
    enabled = True

    def __init__(self, exc_factory):
        self.exc_factory = exc_factory

    async def get_tv_details(self, tv_id):
        raise self.exc_factory()

    async def get_tv_external_ids(self, tv_id):
        return {}

    async def search_tv(self, query, year=None):
        return []

    async def search_movie(self, query, year=None):
        return []


@pytest.mark.parametrize("status", [401, 500])
def test_a_picked_show_that_cannot_be_fetched_does_not_sink_the_batch(monkeypatch, status):
    """`--show-id` with a provider outage used to raise out of the whole match:
    the CLI printed a traceback and no JSON document at all."""
    data = match([EPISODE, FILM], monkeypatch, PickedShowFails(lambda: http_error(status)))
    assert len(data["results"]) == 2       # the film still got an answer


def test_the_picked_failure_is_reported_against_its_own_provider(monkeypatch):
    """The id belongs to the provider that produced it, so blaming the
    request's datasource for ITS outage is wrong."""
    from app.api.tvmaze import TVMazeShow

    async def get_show(show_id):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(main, "tmdb", PickedShowFails(lambda: http_error(500)))
    monkeypatch.setattr(main, "omdb", NoOMDb())
    monkeypatch.setattr(main.tvmaze, "get_show", get_show)
    request = main.MatchRequest(files=[EPISODE], datasource="tmdb",
                                selected_show_id=101, selected_show_name="Picked Show",
                                selected_show_source="tvmaze")
    with redirect_stderr(io.StringIO()):
        data = asyncio.run(main._match_files_impl(request, progress={}))

    assert list(data["source_errors"]) == ["tvmaze"]
    assert [f["provider"] for f in data["provider_failures"]] == ["tvmaze"]
    # And the row says what actually happened, not "add a TMDb key".
    reason = data["results"][0]["reason"]
    assert "Picked Show" in reason and "tvmaze" in reason
    assert "key not configured" not in reason
