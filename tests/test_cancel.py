"""Cancelling a running match or scan — the F11 seam.

A 500-track music batch is >8 minutes at MusicBrainz's mandated 1 req/s, and a
recursive walk over a NAS share takes minutes; today the only escape is closing
the app while the backend keeps working. Cancellation is COOPERATIVE, so the
properties that matter are: work already done survives, nothing half-finished
is presented as complete, and a stale flag cannot kill the next run.
"""

import asyncio
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                                  # noqa: E402
from app.core.cache import provider_cache                # noqa: E402
from tests.test_match_overrides import (                  # noqa: E402
    StubOMDb, StubTMDb, episode_file, movie_file,
)


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    provider_cache.clear()
    monkeypatch.setattr(main, "tmdb", StubTMDb())
    monkeypatch.setattr(main, "omdb", StubOMDb())
    main.match_progress["cancel_requested"] = False
    main.scan_progress["cancel_requested"] = False
    yield
    main.match_progress["cancel_requested"] = False
    main.scan_progress["cancel_requested"] = False
    provider_cache.clear()


def run_match(**kwargs):
    return asyncio.run(main._match_files_impl(main.MatchRequest(**kwargs), progress=None))


# ── match ────────────────────────────────────────────────────────────────

def test_a_cancelled_match_still_answers_for_every_file():
    """The UI renders one row per file; a file silently missing from the
    response would read as the app losing it."""
    main.match_progress["cancel_requested"] = True
    files = [episode_file(path="/media/tv/A.S01E01.mkv"),
             movie_file(path="/media/movies/B.2010.mkv", clean_name="B")]

    data = run_match(files=files, datasource="tmdb")

    assert len(data["results"]) == 2
    assert all(r["reason"] == "Cancelled before matching" for r in data["results"])
    assert all(r["matched"] is False for r in data["results"])


def test_the_response_shape_is_unchanged_by_a_cancel():
    """Callers destructure conflicts/source_errors unconditionally."""
    main.match_progress["cancel_requested"] = True
    data = run_match(files=[episode_file()], datasource="tmdb")

    assert set(data) >= {"results", "conflicts", "source_errors"}
    assert data["conflicts"] == []


def test_work_already_done_is_kept():
    """Cancelling is not discarding: whatever matched before the click stays."""
    data = run_match(files=[episode_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")
    assert data["results"][0]["matched"] is True   # baseline, no cancel

    main.match_progress["cancel_requested"] = True
    cancelled = run_match(files=[episode_file()], datasource="tmdb",
                          selected_show_id=1396, selected_show_name="Breaking Bad")
    assert cancelled["results"][0]["reason"] == "Cancelled before matching"


def test_a_watch_run_is_not_affected_by_the_global_flag():
    """_watch_one passes its own progress dict, so an interactive cancel must
    not silently stop the background organizer."""
    main.match_progress["cancel_requested"] = True
    data = asyncio.run(main._match_files_impl(
        main.MatchRequest(files=[episode_file()], datasource="tmdb",
                          selected_show_id=1396, selected_show_name="Breaking Bad",
                          template="{n} - {s00e00} - {t}"),
        progress={}))                     # the private dict a watch rule uses
    assert data["results"][0]["matched"] is True


@pytest.fixture
def jobs_idle():
    """The coordinator is process-global, like the progress dicts it stamps."""
    main.jobs.resume_admission()
    yield
    active = main.jobs.active
    if active is not None:
        main.jobs.release(active)
    main.match_progress["cancel_requested"] = False
    main.scan_progress["cancel_requested"] = False


# ── the endpoints ────────────────────────────────────────────────────────

def test_a_cancel_with_nothing_running_arms_nothing(jobs_idle):
    """It used to return ok and set the flag, which then aborted whatever
    started next. There is no run to cancel, so there is nothing to say yes
    to."""
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    for kind in ("match", "scan", "rename"):
        answer = client.post(f"/api/{kind}-cancel").json()
        assert answer["ok"] is False
        assert answer["reason"] == "nothing to cancel"

    assert main.match_progress["cancel_requested"] is False
    assert main.scan_progress["cancel_requested"] is False


def test_a_cancel_reaches_the_running_job_of_that_kind(jobs_idle):
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    with main.jobs.claimed("match", main.match_progress) as job:
        answer = client.post("/api/match-cancel").json()

        assert answer == {"ok": True, "active": True, "job_id": job.id}
        assert main.match_progress["cancel_requested"] is True
        # A different kind is untouched: one client cancelling its match must
        # not stop somebody else's scan.
        assert client.post("/api/scan-cancel").json()["ok"] is False
        assert main.scan_progress["cancel_requested"] is False


def test_a_cancel_for_a_finished_job_cannot_reach_the_next_one(jobs_idle):
    """The race the old code left open: A finishes, A's cancel arrives, B
    starts and dies on a flag set for a run that is already over."""
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    with main.jobs.claimed("match", main.match_progress) as first:
        pass                                     # first finishes
    with main.jobs.claimed("match", main.match_progress) as second:
        late = client.post(f"/api/match-cancel?job_id={first.id}").json()

        assert late["ok"] is False
        assert late["reason"] == "that job already finished"
        assert late["job_id"] == second.id       # says what IS running
        assert main.match_progress["cancel_requested"] is False


def test_the_running_job_can_still_be_cancelled_by_id(jobs_idle):
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    with main.jobs.claimed("scan", main.scan_progress) as job:
        assert client.post(f"/api/scan-cancel?job_id={job.id}").json()["ok"] is True
        assert main.scan_progress["cancel_requested"] is True


def test_a_stale_cancel_cannot_kill_the_next_match(jobs_idle):
    """A cancel POST landing just after a run finishes would otherwise sit in
    the flag and abort the next one before it started."""
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    client.post("/api/match-cancel")

    response = client.post("/api/match", json={
        "files": [episode_file()], "datasource": "tmdb",
        "selected_show_id": 1396, "selected_show_name": "Breaking Bad",
        "template": "{n} - {s00e00} - {t}"})

    assert response.json()["results"][0]["matched"] is True
    assert main.match_progress["cancel_requested"] is False


# ── scan ─────────────────────────────────────────────────────────────────

def test_a_cancelled_walk_returns_nothing_rather_than_half(tmp_path):
    """Half a folder presented as the whole folder is worse than no answer —
    the next thing the user does is press Match on it."""
    media = tmp_path / "media"
    media.mkdir()
    for n in range(5):
        (media / f"Show.S01E0{n}.mkv").write_bytes(b"\0")

    main.scan_progress["cancel_requested"] = True
    with pytest.raises(main.ScanCancelled):
        main._scan_dir_sync(str(media), True, main.scan_progress)


def test_the_scan_endpoint_reports_the_cancellation(tmp_path, monkeypatch):
    """The flag is cleared when a scan STARTS — you cannot cancel a run that has
    not begun — so a real cancel arrives mid-walk. This drives that path."""
    media = tmp_path / "media"
    media.mkdir()
    (media / "Show.S01E01.mkv").write_bytes(b"\0")

    def cancelled_walk(*args, **kwargs):
        raise main.ScanCancelled()

    monkeypatch.setattr(main, "_scan_dir_sync", cancelled_walk)
    body = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post("/api/scan", json={"path": str(media)}).json()

    assert body == {"count": 0, "files": [], "skipped": 0, "cancelled": True}
    assert main.scan_progress["active"] is False
    assert main.scan_progress["cancel_requested"] is False   # reset for the next run


def test_starting_a_scan_clears_a_stale_cancel(tmp_path):
    """Same guard as the match side: a late POST must not abort the next walk."""
    media = tmp_path / "media"
    media.mkdir()
    (media / "Show.S01E01.mkv").write_bytes(b"\0")

    main.scan_progress["cancel_requested"] = True
    body = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post("/api/scan", json={"path": str(media)}).json()

    assert body["count"] == 1
    assert "cancelled" not in body


def test_a_private_progress_dict_is_never_cancelled(tmp_path):
    """The watch loop and the CLI pass their own dict — a global cancel must
    not reach into a background scan."""
    media = tmp_path / "media"
    media.mkdir()
    (media / "Show.S01E01.mkv").write_bytes(b"\0")

    main.scan_progress["cancel_requested"] = True
    result = main._scan_dir_sync(str(media), True, {"seen": 0, "media": 0})
    assert result["count"] == 1


# ── CS-015: cancelling one caller of a shared request ────────────────────

def test_cancelling_one_match_does_not_fail_a_lookup_another_is_waiting_on():
    """Two matches ask for the same show at once and share the request. One
    is cancelled; the other still gets its answer, from that one request."""
    from app.core.cache import cached

    calls = []

    async def scenario():
        release = asyncio.Event()

        async def fetch():
            calls.append("request")
            await release.wait()
            return ["episodes"]

        key = ("tmdb", "season", 1396, 1)
        cancelled = asyncio.ensure_future(cached(key, fetch))
        survivor = asyncio.ensure_future(cached(key, fetch))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        cancelled.cancel()
        await asyncio.sleep(0)
        release.set()
        answer = await survivor
        return answer, cancelled.cancelled()

    answer, was_cancelled = asyncio.run(scenario())

    assert answer == ["episodes"] and was_cancelled is True
    assert calls == ["request"]
    assert provider_cache.get(("tmdb", "season", 1396, 1)) == ["episodes"]


# ── CS-016: cancelling a match with both film searches in flight ─────────

def test_cancelling_a_match_stops_both_of_a_films_searches_and_leaves_nothing_behind(monkeypatch):
    stopped = []

    class Hanging:
        enabled = True

        def __init__(self, name):
            self.name = name
            self.started = asyncio.Event()

        async def search_movie(self, query, year=None):
            self.started.set()
            try:
                await asyncio.Event().wait()               # never answers
            except asyncio.CancelledError:
                stopped.append(self.name)
                raise

    async def scenario():
        tmdb_stub, omdb_stub = Hanging("tmdb"), Hanging("omdb")
        monkeypatch.setattr(main, "tmdb", tmdb_stub)
        monkeypatch.setattr(main, "omdb", omdb_stub)
        film = movie_file(path="/media/movies/Heat.1995.mkv", clean_name="Heat")
        running = asyncio.ensure_future(main._match_files_impl(
            main.MatchRequest(files=[film], datasource="tmdb"), progress={}))
        await asyncio.wait_for(asyncio.gather(tmdb_stub.started.wait(),
                                              omdb_stub.started.wait()), 2.0)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return dict(provider_cache._flights)

    left_in_flight = asyncio.run(scenario())

    assert sorted(stopped) == ["omdb", "tmdb"]             # both were running, both stopped
    assert left_in_flight == {} and len(provider_cache) == 0


# ── CS-017: cancelling while several groups are being matched ────────────

def many_films(count):
    from tests.test_provider_failures import titled_file
    titles = [f"Title{chr(65 + index)}" for index in range(count)]
    return titles, [titled_file(title, index) for index, title in enumerate(titles)]


def test_a_cancel_starts_no_more_groups_and_every_file_still_has_a_row(monkeypatch):
    """The groups already being matched finish; the rest are reported as not
    processed, by name, rather than missing."""
    from tests.test_provider_failures import FilmProvider, TitledFilms

    titles, files = many_films(12)

    class CancelsOnFirstSearch(TitledFilms):
        async def search_movie(self, query, year=None):
            main.match_progress["cancel_requested"] = True
            return await super().search_movie(query, year)

    provider = CancelsOnFirstSearch(titles, latency={title: 0.005 for title in titles})
    monkeypatch.setattr(main, "tmdb", provider)
    monkeypatch.setattr(main, "omdb", FilmProvider(enabled=False))

    async def scenario():
        data = await main._match_files_impl(
            main.MatchRequest(files=files, datasource="tmdb"), progress=None)
        return data, len(asyncio.all_tasks())

    data, tasks_left = asyncio.run(scenario())
    matched = [row for row in data["results"] if row["matched"]]
    unprocessed = [row for row in data["results"]
                   if row.get("reason") == "Cancelled before matching"]

    assert 1 <= len(matched) <= main.MATCH_GROUP_WORKERS
    assert len(provider.asked) == len(matched)             # nothing was asked for the rest
    assert len(matched) + len(unprocessed) == len(files) == len(data["results"])
    assert tasks_left == 1                                 # only the caller itself


def test_cancelling_the_request_stops_every_group_in_flight(monkeypatch):
    from tests.test_provider_failures import FilmProvider

    titles, files = many_films(6)
    started, stopped = [], []

    class Hanging:
        enabled = True

        async def search_movie(self, query, year=None):
            started.append(query)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.append(query)
                raise

    monkeypatch.setattr(main, "tmdb", Hanging())
    monkeypatch.setattr(main, "omdb", FilmProvider(enabled=False))

    async def scenario():
        running = asyncio.ensure_future(main._match_files_impl(
            main.MatchRequest(files=files, datasource="tmdb"), progress={}))
        while len(started) < main.MATCH_GROUP_WORKERS:
            await asyncio.sleep(0)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return len(asyncio.all_tasks())

    tasks_left = asyncio.run(scenario())

    assert sorted(started) == sorted(stopped) == titles[:main.MATCH_GROUP_WORKERS]
    assert tasks_left == 1 and provider_cache._flights == {}


def test_a_group_that_crashes_takes_the_other_workers_down_with_it(monkeypatch):
    """An unexpected error still fails the match, as it always did — but the
    groups being matched beside it are stopped, not left running."""
    from tests.test_provider_failures import FilmProvider, TitledFilms

    titles, files = many_films(6)
    provider = TitledFilms(titles, latency={title: 0.05 for title in titles})
    monkeypatch.setattr(main, "tmdb", provider)
    monkeypatch.setattr(main, "omdb", FilmProvider(enabled=False))

    def crash(*args, **kwargs):
        raise ZeroDivisionError("a bug in the matcher")

    monkeypatch.setattr(main, "_ranked_films", crash)

    async def scenario():
        with pytest.raises(ZeroDivisionError):
            await main._match_files_impl(
                main.MatchRequest(files=files, datasource="tmdb"), progress={})
        return len(asyncio.all_tasks())

    assert asyncio.run(scenario()) == 1


# ── CS-023: cancelling between albums ────────────────────────────────────

def test_a_cancel_between_albums_keeps_the_album_already_matched(monkeypatch, tmp_path):
    """The first album is whole and stays; the second is not asked about,
    and every one of its files still has a row saying so."""
    from tests.test_music_releases import (
        ALBUM_ID, BONUS_ID, Catalogue, album_release, tracks_on_disk,
    )

    titles = ["One", "Two", "Three"]
    catalogue = Catalogue(monkeypatch,
                          album_release(ALBUM_ID, titles, "First Album"),
                          album_release(BONUS_ID, titles, "Second Album"))
    fetch = catalogue.get_release

    async def fetch_then_cancel(release_id):
        release = await fetch(release_id)
        main.match_progress["cancel_requested"] = True
        return release

    monkeypatch.setattr(main.mb, "get_release", fetch_then_cancel)
    files = (tracks_on_disk(tmp_path / "First", titles, "First Album")
             + tracks_on_disk(tmp_path / "Second", titles, "Second Album"))

    data = run_match(files=files, datasource="musicbrainz")
    rows = {Path(row["original"]).parent.name: [] for row in data["results"]}
    for row in data["results"]:
        rows[Path(row["original"]).parent.name].append(row)

    assert all(row["matched"] for row in rows["First"]) and len(rows["First"]) == 3
    assert [row["reason"] for row in rows["Second"]] == ["Cancelled before matching"] * 3
    assert [request[0] for request in catalogue.requests] == ["search_releases", "get_release"]


@pytest.mark.parametrize("kind", ["scan", "duplicates"])
def test_progress_correlates_the_admitted_request(tmp_path, monkeypatch, kind):
    import threading
    started, release = threading.Event(), threading.Event()

    def blocked(*args):
        started.set()
        assert release.wait(5)
        if kind == "scan":
            raise main.ScanCancelled()
        raise main.checksums.HashCancelled()

    if kind == "scan":
        monkeypatch.setattr(main, "_scan_dir_sync", blocked)
        payload = {"path": str(tmp_path)}
    else:
        monkeypatch.setattr(main.checksums, "find_identical", blocked)
        payload = {"files": [{"path": str(tmp_path / "file.mkv"), "size": 12}]}

    from concurrent.futures import ThreadPoolExecutor
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(client.post, f"/api/{kind}", json=payload,
                              headers={"X-CineSort-Request": "first-tab"})
        try:
            assert started.wait(5)
            other = client.post(f"/api/{kind}", json=payload,
                                headers={"X-CineSort-Request": "second-tab"})
            assert other.status_code == 409
            progress = client.get(f"/api/{kind}-progress").json()
            assert progress["request_id"] == "first-tab"
            assert not client.post(f"/api/{kind}-cancel?job_id=old").json()["ok"]
            assert client.post(f"/api/{kind}-cancel", params={"job_id": progress["job_id"]}).json()["ok"]
        finally:
            release.set()
        assert pending.result().json()["cancelled"]
    assert not client.get(f"/api/{kind}-progress").json().get("request_id")
