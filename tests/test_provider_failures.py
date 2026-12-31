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


def match(files, monkeypatch, tmdb_stub, **options):
    monkeypatch.setattr(main, "tmdb", tmdb_stub)
    monkeypatch.setattr(main, "omdb", NoOMDb())
    request = main.MatchRequest(files=files, datasource="tmdb", **options)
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
    from tests.test_matching_corpus import FakeTVmaze
    fallback = FakeTVmaze({}, [])
    monkeypatch.setattr(main, "tvmaze", fallback)
    requested = []

    class Mixed(PickedShowFails):
        async def get_tv_details(self, tv_id):
            requested.append(tv_id)
            return await super().get_tv_details(tv_id)

        async def search_movie(self, query, year=None):
            return [TMDbResult(id=77, title="Other", year=2001, media_type="movie")]

        async def get_movie_details(self, movie_id):
            return {}

    data = match([EPISODE, FILM], monkeypatch, Mixed(lambda: http_error(status)),
                 selected_show_id=101, selected_show_name="Show", selected_show_source="tmdb",
                 selected_group=main.context_key("Show", "series", None))
    rows = {row["original"]: row for row in data["results"]}
    assert requested == [101]
    assert not rows[EPISODE["path"]]["matched"]
    film = rows[FILM["path"]]
    assert film["matched"] and not film.get("pinned")
    assert film["metadata"]["tmdbid"] == 77
    assert data["source_errors"]["tmdb"]
    assert fallback.calls == []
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


# ── CS-005: the year outlives the query that dropped it ──────────────────

class Film1986:
    id, title, year = 1, "Heat", 1986
    original_title, overview, poster_url_small, vote_average = "Heat", "", None, 0


class YearSearchTimesOut:
    """The search WITH the year fails; the broader one without it answers."""

    enabled = True

    async def search_movie(self, query, year=None):
        if year is not None:
            raise httpx.ConnectError("connection reset")
        return [Film1986()]


def test_a_year_dropped_after_a_failed_search_still_holds_the_wrong_remake(monkeypatch):
    """The broadened query finds the 1986 film. That the first search failed
    rather than came back empty changes nothing: the file still says 1995."""
    monkeypatch.setattr(main, "omdb", NoOMDb())
    file = {"path": "/media/movies/Heat.1995.mkv", "filename": "Heat.1995.mkv",
            "media_type": "movie", "clean_name": "Heat", "year": 1995}

    data = match([file], monkeypatch, YearSearchTimesOut())
    result = data["results"][0]

    assert result["reason_codes"] == ["year_conflict"]
    assert result["decision"] == "review"
    # ...and the failure is still reported as a failure, beside the suggestion.
    assert "tmdb" in data["source_errors"]


# ── CS-013: when the cascade carries on, and when it stops ───────────────

class Titled:
    def __init__(self, title):
        self.title = title


def run_cascade(answers, query="Glass Harbor Proper", year=None):
    """The cascade over a table of query → titles. Returns (queries, titles)."""
    asked = []

    async def search(q, y):
        asked.append(q)
        return [Titled(title) for title in answers.get(q, [])]

    with redirect_stderr(io.StringIO()):
        results, _failures = asyncio.run(
            main._cascade_search(search, query, year, provider="tmdb"))
    return asked, [result.title for result in results]


def test_a_first_hit_that_resembles_nothing_does_not_end_the_search():
    asked, titles = run_cascade({"Glass Harbor Proper": ["Proper Glass"],
                                 "Glass Harbor": ["Glass Harbor"]})

    assert asked == ["Glass Harbor Proper", "Glass Harbor"]
    assert titles == ["Glass Harbor"]


def test_the_search_stops_at_the_first_plausible_answer():
    asked, titles = run_cascade({"Glass Harbor Proper": ["Glass Harbor Proper"],
                                 "Glass Harbor": ["Glass Harbor"]})

    assert asked == ["Glass Harbor Proper"]
    assert titles == ["Glass Harbor Proper"]


def test_when_nothing_plausible_is_ever_found_the_first_results_are_still_returned():
    """They will not score well, and the caller is the one who says so."""
    asked, titles = run_cascade({"Glass Harbor Proper": ["Proper Glass"],
                                 "Glass Harbor": ["Harbor of Glass Things"], "Glass": []})

    assert titles == ["Proper Glass"]
    assert len(asked) <= main.MAX_QUERY_VARIANTS


def test_a_title_is_never_searched_for_by_its_article_alone():
    asked, _titles = run_cascade({}, query="The Qwertyuiop Zxcv")

    assert "The" not in asked
    assert asked == ["The Qwertyuiop Zxcv", "The Qwertyuiop"]


def test_a_provider_that_cannot_answer_is_not_asked_the_broader_queries():
    calls, _results, failures, _stderr = cascade(lambda: http_error(401),
                                                 query="One Two Three Four Five")

    assert len(calls) == 1 and failures[0]["fatal"] is True


def test_a_flaky_provider_is_asked_no_more_than_the_budget():
    calls, _results, _failures, _stderr = cascade(lambda: http_error(503),
                                                  query="One Two Three Four Five Six Seven")

    assert len(calls) == main.MAX_QUERY_VARIANTS


# ── MusicBrainz says it is busy, and when to come back ───────────────────
#
# Its servers shed load with a 503 and a Retry-After of one second, for any
# client at any rate. The app made one request, showed the raw HTTP error on
# the row, and the user went looking for an API key MusicBrainz does not have.

from app.api import musicbrainz                          # noqa: E402

RECORDINGS = {"recordings": [{"id": "r1", "title": "I Know", "score": 100,
                              "artist-credit": [{"name": "Wolfskald"}]}]}
BUSY = {"error": "The MusicBrainz web server is currently busy. Please try again later."}


def musicbrainz_answering(monkeypatch, answers):
    """A client whose transport plays `answers` in turn. Returns (client,
    requests made, waits slept)."""
    made, slept = [], []
    monkeypatch.setattr(retry, "monotonic", lambda: sum(slept))

    class Transport:
        async def get(self, url, params=None):
            status, headers, body = answers[min(len(made), len(answers) - 1)]
            made.append(url)
            return httpx.Response(status, headers=headers, json=body,
                                  request=httpx.Request("GET", "https://musicbrainz.invalid" + url))

    async def recorded_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(musicbrainz, "MIN_REQUEST_INTERVAL", 0.0)
    monkeypatch.setattr(musicbrainz.asyncio, "sleep", recorded_sleep)
    client = musicbrainz.MusicBrainzClient()
    client._client = Transport()
    return client, made, slept


def test_a_busy_answer_is_waited_out_and_asked_again(monkeypatch):
    client, made, slept = musicbrainz_answering(monkeypatch, [
        (503, {"Retry-After": "1"}, BUSY), (200, {}, RECORDINGS)])

    found = asyncio.run(client.search_recording("Wolfskald", "I Know"))

    assert [recording.title for recording in found] == ["I Know"]
    assert len(made) == 2 and slept == [1.0]


def test_a_server_that_stays_busy_is_given_up_on_after_a_bounded_wait(monkeypatch):
    client, made, slept = musicbrainz_answering(monkeypatch, [(503, {"Retry-After": "1"}, BUSY)])

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(client.search_recording("Wolfskald", "I Know"))

    assert len(made) == 1 + musicbrainz.MAX_BUSY_RETRIES
    assert slept == [1.0] * musicbrainz.MAX_BUSY_RETRIES


def test_it_is_never_asked_again_without_being_told_when(monkeypatch):
    """No Retry-After is an outage, not an invitation."""
    client, made, slept = musicbrainz_answering(monkeypatch, [(503, {}, BUSY)])

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(client.search_recording("Wolfskald", "I Know"))

    assert len(made) == 1 and slept == []


def test_long_music_wait_defers_even_the_next_track(monkeypatch):
    client, made, slept = musicbrainz_answering(monkeypatch, [
        (503, {"Retry-After": "600"}, BUSY), (200, {}, RECORDINGS)])
    now = 0
    monkeypatch.setattr(retry, "monotonic", lambda: now)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(client.search_recording("Wolfskald", "I Know"))
    now = 599
    with pytest.raises(retry.Deferred):
        asyncio.run(client.search_recording("Wolfskald", "Next"))
    assert len(made) == 1 and slept == []
    now = 600
    assert asyncio.run(client.search_recording("Wolfskald", "I Know"))
    assert len(made) == 2


def test_a_busy_musicbrainz_is_explained_on_the_row_not_shown_as_a_raw_error(monkeypatch, tmp_path):
    class Busy:
        async def search_recording(self, artist, title, limit=10):
            response = httpx.Response(503, request=httpx.Request(
                "GET", "https://musicbrainz.org/ws/2/recording"))
            raise httpx.HTTPStatusError("Server error '503 Service Temporarily Unavailable'",
                                        request=response.request, response=response)

    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "mb", Busy())
    track = {"path": "/media/music/Wolfskald - I Know.mp3", "filename": "Wolfskald - I Know.mp3",
             "media_type": "music", "clean_name": "Wolfskald - I Know", "artist": "Wolfskald",
             "title": "I Know"}

    with redirect_stderr(io.StringIO()):
        data = asyncio.run(main._match_files_impl(
            main.MatchRequest(files=[track], datasource="musicbrainz"), progress={}))
    result = data["results"][0]

    assert "having a problem on their side" in result["reason"]
    assert "nothing to change here" in result["reason"]
    assert result["reason_codes"] == ["provider_failed"]
    assert [failure["kind"] for failure in data["provider_failures"]] == [retry.UNAVAILABLE]


# ── CS-016: a film's providers are asked at the same time ────────────────
#
# TMDb's search ran to completion before OMDb's began, though neither needs
# the other's answer. The film branch also filed a search failure as the raw
# failure record instead of its sentence, and never among the classified
# failures.

from app.api.omdb import OMDbResult                      # noqa: E402
from app.api.tmdb import SearchResults, TMDbClient, TMDbResult   # noqa: E402
from app.core.cache import provider_cache as shared_cache        # noqa: E402

OVERLAP_TIMEOUT = 2.0


class FilmProvider:
    """A film search that can wait for a signal, fail a number of times, or
    be switched off — and writes down every query it is asked."""

    def __init__(self, films=(), enabled=True, failures=(), before=None):
        self.films = list(films)
        self.enabled = enabled
        self.failures = list(failures)
        self.before = before
        self.queries = []

    async def search_movie(self, query, year=None):
        self.queries.append((query, year))
        if self.before:
            await self.before()
        if self.failures:
            raise self.failures.pop(0)
        return [film for film in self.films if year in (None, film.year)]

    async def get_movie_details(self, movie_id):
        return {"id": movie_id, "imdb_id": None, "belongs_to_collection": None}

    async def get_by_imdb_id(self, imdb_id):
        return None


def tmdb_heat(movie_id=949):
    return TMDbResult(id=movie_id, title="Heat", year=1995, media_type="movie")


def omdb_heat(imdb_id="tt0113277"):
    return OMDbResult(imdb_id=imdb_id, title="Heat", year=1995)


HEAT_FILE = {"path": "/m/Heat.1995.mkv", "filename": "Heat.1995.mkv", "media_type": "movie",
             "clean_name": "Heat", "year": 1995, "season": None, "episode": None}


def match_film(monkeypatch, tmdb_stub, omdb_stub, **request):
    monkeypatch.setattr(main, "tmdb", tmdb_stub)
    monkeypatch.setattr(main, "omdb", omdb_stub)
    monkeypatch.setattr(retry, "DEFAULT_BACKOFF", 0.0)
    shared_cache.clear()
    with redirect_stderr(io.StringIO()):
        return asyncio.run(main._match_files_impl(
            main.MatchRequest(files=[HEAT_FILE], datasource="tmdb", **request), progress={}))


def test_the_two_first_requests_are_in_flight_together(monkeypatch):
    """Each search refuses to answer until the OTHER has started. Run one
    after the other, neither could ever finish."""
    started = {"tmdb": asyncio.Event(), "omdb": asyncio.Event()}

    def waits_for(me, other):
        async def barrier():
            started[me].set()
            await asyncio.wait_for(started[other].wait(), OVERLAP_TIMEOUT)
        return barrier

    tmdb_stub = FilmProvider([tmdb_heat()], before=waits_for("tmdb", "omdb"))
    omdb_stub = FilmProvider([], before=waits_for("omdb", "tmdb"))

    data = match_film(monkeypatch, tmdb_stub, omdb_stub)

    assert data["results"][0]["metadata"]["tmdbid"] == 949
    assert data["provider_failures"] == [] and data["source_errors"] == {}


def answer_with(monkeypatch, slow_provider):
    """Two different films of one title and year, one per provider, with the
    named provider answering last."""
    gate = asyncio.Event()

    async def held_back():
        await asyncio.wait_for(gate.wait(), OVERLAP_TIMEOUT)

    async def lets_go():
        gate.set()

    tmdb_stub = FilmProvider([tmdb_heat()], before=held_back if slow_provider == "tmdb" else lets_go)
    omdb_stub = FilmProvider([omdb_heat("tt0000999")],
                             before=held_back if slow_provider == "omdb" else lets_go)
    return match_film(monkeypatch, tmdb_stub, omdb_stub)


def test_the_answer_does_not_depend_on_which_provider_finishes_first(monkeypatch):
    tmdb_last = answer_with(monkeypatch, "tmdb")
    omdb_last = answer_with(monkeypatch, "omdb")

    def essentials(data):
        prompt = data["selections"][0]
        return ([(c["datasource"], c["id"]) for c in prompt["candidates"]],
                [(r["decision"], r["reason_codes"], r["reason"]) for r in data["results"]],
                data["source_errors"], data["provider_failures"])

    assert essentials(tmdb_last) == essentials(omdb_last)
    assert essentials(tmdb_last)[0] == [("omdb", "tt0000999"), ("tmdb", 949)]


def test_a_disabled_provider_is_not_asked(monkeypatch):
    tmdb_stub, omdb_stub = FilmProvider([tmdb_heat()]), FilmProvider([omdb_heat()], enabled=False)

    data = match_film(monkeypatch, tmdb_stub, omdb_stub)

    assert omdb_stub.queries == [] and len(tmdb_stub.queries) == 1
    assert data["results"][0]["metadata"]["datasource"] == "tmdb"


def test_one_provider_timing_out_leaves_the_others_answer_usable(monkeypatch):
    timeouts = [httpx.ReadTimeout("slow") for _ in range(20)]
    tmdb_stub, omdb_stub = FilmProvider(failures=timeouts), FilmProvider([omdb_heat()])

    data = match_film(monkeypatch, tmdb_stub, omdb_stub)
    result = data["results"][0]

    assert result["matched"] is True and result["metadata"]["datasource"] == "omdb"
    assert {failure["provider"] for failure in data["provider_failures"]} == {"tmdb"}
    assert {failure["kind"] for failure in data["provider_failures"]} == {retry.TIMEOUT}
    # The sentence, not the failure record: this is what the status line shows.
    assert isinstance(data["source_errors"]["tmdb"], str)
    assert "TMDB did not answer in time" in data["source_errors"]["tmdb"]
    assert "omdb" not in data["source_errors"]


def test_a_short_rate_limit_is_waited_out_once_and_the_search_succeeds(monkeypatch):
    limited = [http_error(429, {"status_message": "slow down"})]
    limited[0].response.headers["Retry-After"] = "0"
    tmdb_stub = FilmProvider([tmdb_heat()], failures=limited)

    data = match_film(monkeypatch, tmdb_stub, FilmProvider(enabled=False))

    assert len(tmdb_stub.queries) == 2                       # the refusal, then the retry
    assert data["results"][0]["matched"] is True and data["provider_failures"] == []


def test_a_rate_limit_longer_than_the_lookup_can_wait_defers_that_provider(monkeypatch):
    """Ten minutes is not slept through, shortened or retried: this lookup
    goes on without TMDb, and the row is OMDb's."""
    slept = []

    async def recorded(seconds):
        slept.append(seconds)

    monkeypatch.setattr(retry.asyncio, "sleep", recorded)
    limited = [http_error(429, {"status_message": "slow down"}) for _ in range(10)]
    for refusal in limited:
        refusal.response.headers["Retry-After"] = "600"
    tmdb_stub, omdb_stub = FilmProvider(failures=limited), FilmProvider([omdb_heat()])

    data = match_film(monkeypatch, tmdb_stub, omdb_stub)

    assert data["results"][0]["metadata"]["datasource"] == "omdb"
    assert [failure["kind"] for failure in data["provider_failures"]][0] == retry.RATE_LIMIT
    assert slept == []
    assert len(tmdb_stub.queries) == 1
    assert data["provider_failures"][0]["retry_after"] == 600
    assert not data["provider_failures"][0]["fatal"]


def test_a_revoked_key_on_one_provider_is_asked_once_and_the_other_still_answers(monkeypatch):
    tmdb_stub = FilmProvider(failures=[http_error(401) for _ in range(10)])
    omdb_stub = FilmProvider([omdb_heat()])

    data = match_film(monkeypatch, tmdb_stub, omdb_stub)

    assert len(tmdb_stub.queries) == 1
    assert data["provider_failures"][0]["kind"] == retry.AUTH
    assert data["provider_failures"][0]["fatal"] is True
    assert data["results"][0]["metadata"]["datasource"] == "omdb"


def test_an_exact_pick_searches_nothing_on_either_provider(monkeypatch):
    class Picked(FilmProvider):
        async def get_movie_details(self, movie_id):
            return {"id": movie_id, "title": "Heat", "release_date": "1995-12-15",
                    "imdb_id": None, "belongs_to_collection": None}

    tmdb_stub, omdb_stub = Picked([tmdb_heat()]), FilmProvider([omdb_heat()])

    data = match_film(monkeypatch, tmdb_stub, omdb_stub,
                      selected_movie_id="949", selected_movie_source="tmdb")

    assert tmdb_stub.queries == [] and omdb_stub.queries == []
    assert data["results"][0]["pinned"] is True


def test_search_page_totals_travel_with_the_results_they_describe():
    """Two searches at once used to overwrite one shared `last_search`."""
    pages = {"heat": {"results": [{"id": 1, "title": "Heat"}], "total_results": 134, "total_pages": 7},
             "ronin": {"results": [{"id": 2, "title": "Ronin"}], "total_results": 1, "total_pages": 1}}

    class Transport:
        async def get(self, url, params=None):
            await asyncio.sleep(0)
            return httpx.Response(200, json=pages[params["query"]],
                                  request=httpx.Request("GET", "https://tmdb.invalid" + url))

    client = TMDbClient(api_key="a-test-key")
    client._client = Transport()

    async def together():
        return await asyncio.gather(client.search_movie("heat"), client.search_movie("ronin"))

    heat, ronin = asyncio.run(together())

    assert isinstance(heat, SearchResults) and [film.title for film in heat] == ["Heat"]
    assert (heat.page.total, heat.page.truncated) == (134, True)
    assert (ronin.page.total, ronin.page.truncated) == (1, False)
    assert not hasattr(client, "last_search")


# ── CS-017: title groups are matched side by side ────────────────────────
#
# One group's provider calls used to finish before the next group's began.
# Groups now run in a small pool, and what they find is merged in the order
# the files were given — so nothing here may depend on who finished first.

class TitledFilms:
    """A film provider that answers by title, so every group finds its own
    film. Per title it can wait, fail, or return several records; it counts
    how many searches are in flight at once."""

    enabled = True

    def __init__(self, titles, latency=None, failures=None, twins=()):
        self.titles = list(titles)
        self.latency = latency or {}
        self.failures = failures or {}
        self.twins = set(twins)
        self.asked = []
        self.inflight = 0
        self.peak = 0

    def records(self, title):
        index = self.titles.index(title)
        film = TMDbResult(id=1000 + index, title=title, year=2000 + index, media_type="movie")
        if title not in self.twins:
            return [film]
        return [film, TMDbResult(id=5000 + index, title=title, year=2000 + index,
                                 media_type="movie")]

    async def search_movie(self, query, year=None):
        self.asked.append(query)
        self.inflight += 1
        self.peak = max(self.peak, self.inflight)
        try:
            await asyncio.sleep(self.latency.get(query, 0))
            if query in self.failures:
                raise self.failures[query]
            return self.records(query) if query in self.titles else []
        finally:
            self.inflight -= 1

    async def get_movie_details(self, movie_id):
        return {"id": movie_id, "imdb_id": None, "belongs_to_collection": None}


def titled_file(title, index):
    name = f"{title}.{2000 + index}.mkv"
    return {"path": f"/m/{name}", "filename": name, "media_type": "movie",
            "clean_name": title, "year": 2000 + index, "season": None, "episode": None}


def match_titles(monkeypatch, provider, titles, workers, progress=None):
    monkeypatch.setattr(main, "tmdb", provider)
    monkeypatch.setattr(main, "omdb", FilmProvider(enabled=False))
    monkeypatch.setattr(main, "MATCH_GROUP_WORKERS", workers)
    monkeypatch.setattr(retry, "DEFAULT_BACKOFF", 0.0)
    shared_cache.clear()
    files = [titled_file(title, index) for index, title in enumerate(titles)]
    with redirect_stderr(io.StringIO()):
        return asyncio.run(main._match_files_impl(
            main.MatchRequest(files=files, datasource="tmdb"),
            progress={} if progress is None else progress))


GROUP_TITLES = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot"]


def test_one_groups_outage_is_that_groups_reason_and_nobody_elses(monkeypatch):
    """Bravo's search fails. Delta is simply not in the catalogue. Delta's
    row used to borrow the batch's first error as its own reason."""
    provider = TitledFilms([title for title in GROUP_TITLES if title != "Delta"],
                           failures={"Bravo": http_error(503)})

    data = match_titles(monkeypatch, provider, GROUP_TITLES, workers=4)
    rows = {row["filename"].split(".")[0]: row for row in data["results"]}

    assert [title for title, row in rows.items() if row["matched"]] == [
        "Alpha", "Charlie", "Echo", "Foxtrot"]
    assert "tmdb error" in rows["Bravo"]["reason"]
    assert rows["Bravo"]["reason_codes"] == [main.decision.PROVIDER_FAILED]
    assert "error" not in rows["Delta"]["reason"]
    assert rows["Delta"]["reason_codes"] == [main.decision.NO_CANDIDATE]
    assert {failure["kind"] for failure in data["provider_failures"]} == {retry.UNAVAILABLE}
    assert list(data["source_errors"]) == ["tmdb"]


@pytest.mark.parametrize("workers", [1, 4])
def test_a_refused_key_is_found_out_once_per_worker_not_once_per_title(monkeypatch, workers):
    refused = {title: http_error(401) for title in GROUP_TITLES}
    provider = TitledFilms(GROUP_TITLES, failures=refused)

    data = match_titles(monkeypatch, provider, GROUP_TITLES, workers=workers)

    assert len(provider.asked) <= workers            # six titles, and it was six requests
    assert all(row["matched"] is False for row in data["results"])
    assert all(row["reason_codes"] == [main.decision.PROVIDER_FAILED] for row in data["results"])
    assert {failure["kind"] for failure in data["provider_failures"]} == {retry.AUTH}


def test_the_next_job_asks_the_provider_again(monkeypatch):
    """The key may have been fixed in between: a refusal is remembered for
    the job that received it and no longer."""
    refused = {title: http_error(401) for title in GROUP_TITLES}
    provider = TitledFilms(GROUP_TITLES, failures=refused)
    match_titles(monkeypatch, provider, GROUP_TITLES, workers=1)
    provider.failures.clear()
    provider.asked.clear()

    data = match_titles(monkeypatch, provider, GROUP_TITLES, workers=1)

    assert len(provider.asked) == len(GROUP_TITLES)
    assert all(row["matched"] for row in data["results"])


def test_a_refusal_outside_a_job_stops_nothing():
    retry.note_failure("tmdb", http_error(401))

    assert retry.refusal("tmdb") is None


def test_what_the_cache_already_holds_is_still_served_after_a_refusal(monkeypatch):
    calls = []

    @retry.one_job
    async def job():
        async def answer():
            calls.append("request")
            return ["cached answer"]

        async def refuse():
            raise http_error(401)

        first = await main.cached(("tmdb", "search_movie", "known", None), answer)
        with pytest.raises(httpx.HTTPStatusError):
            await main.cached(("tmdb", "search_movie", "other", None), refuse)
        with pytest.raises(httpx.HTTPStatusError):
            await main.cached(("tmdb", "search_movie", "third", None), answer)
        again = await main.cached(("tmdb", "search_movie", "known", None), answer)
        other_provider = await main.cached(("omdb", "search_movie", "known", None), answer)
        return first, again, other_provider

    shared_cache.clear()
    first, again, other_provider = asyncio.run(job())

    assert first == again == other_provider == ["cached answer"]
    assert calls == ["request", "request"]           # "third" was never sent


def test_unpicked_empty_search_uses_one_offline_fallback(monkeypatch):
    from tests.test_matching_corpus import FakeTVmaze
    fallback = FakeTVmaze({}, [])
    monkeypatch.setattr(main, "tvmaze", fallback)
    data = match([EPISODE, FILM], monkeypatch, PickedShowFails(lambda: http_error(500)))
    assert fallback.calls == ["tvmaze.search_shows"]
    assert len(data["results"]) == 2


def test_short_wait_then_exhaustion_stops_variants_until_deadline(monkeypatch):
    clock = [0]
    monkeypatch.setattr(retry, "monotonic", lambda: clock[0])
    calls = []

    async def sleep(delay):
        clock[0] += delay

    async def search(query, year):
        calls.append((query, year, clock[0]))
        limited = http_error(429)
        limited.response.headers["Retry-After"] = "2"
        raise limited

    monkeypatch.setattr(retry.asyncio, "sleep", sleep)
    for now in (0, 3, 4):
        clock[0] = now
        _, failures = asyncio.run(main._cascade_search(search, "Heat", 1995, provider="tmdb"))
        assert failures[0]["kind"] == retry.RATE_LIMIT
    assert calls == [("Heat", 1995, t) for t in (0, 2, 4, 6)]


def test_cancelled_wait_still_protects_queued_requests(monkeypatch):
    monkeypatch.setattr(retry, "monotonic", lambda: 0)

    async def cancel(delay):
        raise asyncio.CancelledError

    async def limited():
        error = http_error(429)
        error.response.headers["Retry-After"] = "2"
        raise error

    monkeypatch.setattr(retry.asyncio, "sleep", cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(retry.within_limit("tmdb", lambda: retry.with_retry(limited)))
    with pytest.raises(retry.Deferred):
        asyncio.run(retry.within_limit("tmdb", lambda: pytest.fail("sent during cooldown")))


def test_queued_search_defers_but_cached_film_remains_available(monkeypatch):
    monkeypatch.setitem(retry.PROVIDER_CONCURRENCY, "tmdb", 1)
    shared_cache.clear()

    async def run():
        async def search(q, y):
            return ["Heat"]

        async def limited():
            await asyncio.sleep(0)
            error = http_error(429)
            error.response.headers["Retry-After"] = "600"
            raise error

        def unexpected(*args):
            pytest.fail("sent during cooldown")

        await main._film_search("tmdb", search, str, "Heat", 1995)
        first, second = await asyncio.gather(
            retry.within_limit("tmdb", limited),
            retry.within_limit("tmdb", unexpected), return_exceptions=True)
        assert isinstance(first, httpx.HTTPStatusError)
        assert isinstance(second, retry.Deferred)
        assert await main._film_search("tmdb", unexpected, str, "Heat", 1995) == (["Heat"], [])

    asyncio.run(run())


def test_pagination_is_separate_from_merged_choices(monkeypatch, capsys):
    from app import cli

    class Paged(FilmProvider):
        async def search_movie(self, query, year=None):
            rows = await super().search_movie(query, year)
            return SearchResults(rows, _SearchPage(returned=len(rows), total=134, pages=7))

    movies = Paged([tmdb_heat(), tmdb_heat(), tmdb_heat(950)])
    other = FilmProvider([omdb_heat()])
    prompt = match_film(monkeypatch, movies, other)["selections"][0]
    assert prompt["total_candidates"] == len(prompt["candidates"]) == 3
    assert prompt["tmdb_more_available"]
    assert len(movies.queries) == len(other.queries) == 1
    cli._print_candidates(prompt, True)
    output = capsys.readouterr()
    assert "TMDb reports more search results" in output.err
    assert not output.out


def test_duplicate_show_records_are_counted_once_before_slicing():
    shows = [{"id": i, "name": "Orbit"} for i in range(12)]
    prompt = main._selection_payload("Orbit", "tvmaze", [shows[0], *shows])
    assert prompt["total_candidates"] == 12
    assert len({c["id"] for c in prompt["candidates"]}) == 10
    assert not prompt.get("tmdb_more_available")


def test_tv_prompt_keeps_page_notice_after_deduplication(monkeypatch):
    class Paged(TwoShows):
        calls = 0

        async def search_tv(self, query, year=None):
            self.calls += 1
            return SearchResults([TMDbResult(id=i, title="Show", year=2000, media_type="tv")
                                  for i in (1, 1, 2)], _SearchPage(returned=3, pages=2))

    provider = Paged()
    shared_cache.clear()
    prompt = match([EPISODE], monkeypatch, provider)["selections"][0]
    assert prompt["total_candidates"] == 2
    assert prompt["tmdb_more_available"]
    assert provider.calls == 1
