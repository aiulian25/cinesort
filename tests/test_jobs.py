"""Admission, ownership and cross-process locking — FIX-007.

What this replaces: a disabled button. Progress snapshots and cancellation
flags were process-global and anonymous, and nothing on the server stopped a
second client — another tab, the CLI, the watcher, a second desktop instance —
from starting work on top of the first. Measured before the change: two scans
shared one progress dict, one cancel stopped whichever run was in flight
rather than the sender's, and two processes writing history kept 20 of 50
batches while colliding on the staging file hard enough to raise.
"""

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                          # noqa: E402
from app.core.history import HistoryEntry, RenameHistory   # noqa: E402
from app.core.jobs import (                      # noqa: E402
    Busy, FileLock, JobCoordinator, LIBRARY_LOCK_TIMEOUT,
)
from app.core.renamer import RenameAction         # noqa: E402


@pytest.fixture
def coordinator():
    return JobCoordinator()


@pytest.fixture
def store(tmp_path):
    (tmp_path / "history.json").write_text("[]", encoding="utf-8")
    return RenameHistory(tmp_path / "history.json")


@pytest.fixture
def idle_instance():
    """The app's own coordinator, left as it was found."""
    main.jobs.resume_admission()
    yield main.jobs
    active = main.jobs.active
    if active is not None:
        main.jobs.release(active)
    main.jobs.resume_admission()


# ── one job at a time, and it says what is running ───────────────────────

def test_a_second_job_is_refused_with_what_is_running(coordinator):
    progress = {}
    with coordinator.claimed("rename", progress) as job:
        with pytest.raises(Busy) as refused:
            coordinator.claim("match", {})

        assert job.id in str(refused.value)
        assert "rename" in str(refused.value)


def test_the_instance_is_free_again_afterwards(coordinator):
    with coordinator.claimed("scan", {}):
        pass
    assert coordinator.active is None
    with coordinator.claimed("match", {}) as second:
        assert coordinator.active.id == second.id


def test_a_failing_job_still_releases_the_instance(coordinator):
    with pytest.raises(ValueError):
        with coordinator.claimed("rename", {}):
            raise ValueError("the batch blew up")

    assert coordinator.active is None


def test_the_progress_dict_carries_the_job_it_belongs_to(coordinator):
    progress = {"current": 0}
    with coordinator.claimed("scan", progress) as job:
        assert progress["job_id"] == job.id
        assert coordinator.snapshot(progress)["job_id"] == job.id
    # Cleared on release: a poll between runs must not look like a live job.
    assert progress["job_id"] is None


# ── cancellation belongs to a job ────────────────────────────────────────

def test_cancelling_one_kind_leaves_another_alone(coordinator):
    scan_progress = {}
    with coordinator.claimed("scan", scan_progress):
        assert coordinator.cancel("match")["ok"] is False
        assert scan_progress.get("cancel_requested") is not True
        assert coordinator.cancel("scan")["ok"] is True
        assert scan_progress["cancel_requested"] is True


def test_a_cancel_naming_a_finished_job_is_refused(coordinator):
    progress = {}
    with coordinator.claimed("rename", progress) as first:
        first_id = first.id
    with coordinator.claimed("rename", progress) as second:
        answer = coordinator.cancel("rename", first_id)

        assert answer["ok"] is False
        assert answer["job_id"] == second.id
        assert progress.get("cancel_requested") is not True


def test_a_cancel_with_no_job_arms_nothing(coordinator):
    progress = {"cancel_requested": False}
    assert coordinator.cancel("scan")["ok"] is False
    assert progress["cancel_requested"] is False


# ── shutdown ─────────────────────────────────────────────────────────────

def test_admission_stops_and_the_instance_drains(coordinator):
    coordinator.stop_admission()
    with pytest.raises(Busy) as refused:
        coordinator.claim("rename", {})
    assert "shutting down" in str(refused.value)
    assert coordinator.drain(timeout=0.2) is True


def test_draining_waits_for_the_job_in_flight(coordinator):
    progress = {}
    job = coordinator.claim("rename", progress)

    def finish_shortly():
        time.sleep(0.3)
        coordinator.release(job)

    threading.Thread(target=finish_shortly, daemon=True).start()
    assert coordinator.drain(timeout=0.05) is False      # still running
    assert coordinator.drain(timeout=3.0) is True        # waited it out


def test_shutdown_closes_every_provider_despite_a_sibling_failure(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from app.api import fingerprint

    acoustic = fingerprint.AcoustIDClient()
    monkeypatch.setattr(main, "acoustid", acoustic)
    monkeypatch.setattr(main, "_watch_task", None)
    siblings = [AsyncMock() for _ in range(4)]
    for name, client in zip(("tmdb", "tvmaze", "omdb", "mb"), siblings):
        monkeypatch.setattr(main, name, client)
    siblings[0].close.side_effect = RuntimeError("pool failed")
    opened = []

    def pool(**kwargs):
        opened.append(AsyncMock())
        return opened[-1]

    monkeypatch.setattr(fingerprint.httpx, "AsyncClient", pool)
    try:
        for lifetime in range(3):
            main.jobs.resume_admission()
            if lifetime:
                acoustic._ensure_client()
                acoustic._ensure_client()
            asyncio.run(main.shutdown())
            assert len(opened) == lifetime
            assert acoustic._client is None
            for client in opened:
                client.aclose.assert_awaited_once()
            for client in siblings:
                assert client.close.await_count == lifetime + 1
    finally:
        main.jobs.resume_admission()


def test_shutdown_awaits_the_watch_task(monkeypatch):
    """It used to cancel without awaiting, so the cancellation was never
    observed and a watch run could be torn down mid-operation."""
    import asyncio
    observed = {}

    async def long_watch():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            observed["cancelled"] = True
            raise

    class Pool:
        async def close(self): pass

    for name in ("tmdb", "tvmaze", "omdb", "mb", "acoustid"):
        monkeypatch.setattr(main, name, Pool())

    async def go():
        task = asyncio.create_task(long_watch())
        await asyncio.sleep(0.05)
        monkeypatch.setattr(main, "_watch_task", task)
        await main.shutdown()
        return task.done()

    assert asyncio.run(go()) is True
    assert observed.get("cancelled") is True
    main.jobs.resume_admission()


# ── the HTTP boundary ────────────────────────────────────────────────────

def test_a_second_scan_request_is_told_the_instance_is_busy(idle_instance):
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    with idle_instance.claimed("match", main.match_progress):
        response = client.post("/api/scan", json={"path": "/tmp"})

    assert response.status_code == 409
    assert "already running" in response.json()["detail"]


def test_a_rename_request_is_refused_while_another_job_runs(idle_instance, tmp_path):
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    source = tmp_path / "Movie.2010.mkv"
    source.write_bytes(b"data")

    with idle_instance.claimed("scan", main.scan_progress):
        response = client.post("/api/rename", json={
            "operations": [{"original": str(source),
                            "new_path": str(tmp_path / "Movie (2010).mkv")}],
            "action": "move"})

    assert response.status_code == 409
    assert source.exists()                  # nothing was touched


def test_progress_endpoints_still_answer_the_old_shape(idle_instance):
    """Clients written before job ids poll these three. They keep every field
    they had and gain job_id."""
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    for path, expected in (("/api/scan-progress", "seen"),
                           ("/api/match-progress", "group"),
                           ("/api/rename-progress", "file")):
        payload = client.get(path).json()
        assert expected in payload
        assert "active" in payload
        assert payload["job_id"] is None


def test_a_rename_reports_the_job_it_ran_as(idle_instance, tmp_path, monkeypatch):
    (tmp_path / "history.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(main, "history", RenameHistory(tmp_path / "history.json"))
    source = tmp_path / "Movie.2010.mkv"
    source.write_bytes(b"data")
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    body = client.post("/api/rename", json={
        "operations": [{"original": str(source),
                        "new_path": str(tmp_path / "lib" / "Movie (2010).mkv")}],
        "action": "move"}).json()

    assert body["success"] == 1
    assert body["job_id"]                   # the client can cancel/poll its own run
    assert main.jobs.active is None          # and the instance is free again


# ── between processes ────────────────────────────────────────────────────

def test_a_held_library_refuses_a_second_batch(tmp_path, store):
    """The in-process coordinator cannot see another process. This is what
    tells the CLI that the desktop app is mid-batch."""
    source = tmp_path / "Movie.2010.mkv"
    source.write_bytes(b"data")
    operations = [{"original": str(source),
                   "new_path": str(tmp_path / "lib" / "Movie (2010).mkv")}]

    holder = FileLock(store.library.path)
    with holder.hold(LIBRARY_LOCK_TIMEOUT, "rename") as held:
        assert held is True
        with pytest.raises(Busy) as refused:
            main._rename_sync(operations, RenameAction.MOVE, "batch-1",
                              {"current": 0, "total": 1, "file": ""},
                              None, None, store.library)

    assert "another cinesort process is busy" in str(refused.value).lower()
    assert source.exists()                  # refused before anything moved


def test_the_batch_runs_once_the_library_is_free(tmp_path, store):
    source = tmp_path / "Movie.2010.mkv"
    source.write_bytes(b"data")
    destination = tmp_path / "lib" / "Movie (2010).mkv"

    results, _ = main._rename_sync(
        [{"original": str(source), "new_path": str(destination)}],
        RenameAction.MOVE, "batch-1", {"current": 0, "total": 1, "file": ""},
        None, None, store.library)

    assert results[0]["success"] is True
    assert destination.read_bytes() == b"data"


def test_concurrent_processes_do_not_lose_history_writes(tmp_path):
    """Measured at 20 of 50 surviving before the lock, with one process
    crashing on the shared staging file."""
    (tmp_path / "history.json").write_text("[]", encoding="utf-8")

    def write_batches(tag):
        inner = RenameHistory(tmp_path / "history.json")
        for index in range(15):
            inner.add_batch([HistoryEntry(
                id=f"{tag}-{index}", timestamp="t", action="move",
                original=f"/a/{tag}{index}", destination=f"/b/{tag}{index}",
                success=True, batch_id=f"{tag}-{index}")])

    children = []
    for tag in ("alpha", "beta", "gamma"):
        pid = os.fork()
        if pid == 0:
            try:
                write_batches(tag)
            finally:
                os._exit(0)
        children.append(pid)
    statuses = [os.waitpid(pid, 0)[1] for pid in children]

    rows = json.loads((tmp_path / "history.json").read_text())
    assert statuses == [0, 0, 0]            # nobody crashed on the staging file
    assert len({row["id"] for row in rows}) == 45


def test_a_filesystem_without_locks_does_not_block_the_work(tmp_path, capsys):
    """An NFS or CIFS data directory may not implement flock. Refusing to work
    would be worse than running unserialized — the per-file no-clobber commits
    are what keep data safe either way."""
    import errno
    import fcntl

    lock = FileLock(tmp_path / "library.lock")

    def unsupported(*args, **kwargs):
        raise OSError(errno.ENOLCK, "No locks available")

    original = fcntl.flock
    fcntl.flock = unsupported
    try:
        with lock.hold(LIBRARY_LOCK_TIMEOUT, "rename") as held:
            assert held is True
    finally:
        fcntl.flock = original

    assert lock.unsupported is True
    assert "does not support locking" in capsys.readouterr().out


# ── CS-017: a watch rule and the window matching at the same time ────────

def test_two_matches_at_once_share_the_provider_limit_and_nothing_else(monkeypatch, tmp_path):
    """Each job runs its groups side by side, and both jobs are on one event
    loop. Together they stay inside the provider's limit; each gets its own
    rows, its own failures and its own progress."""
    import asyncio
    from app.api import retry
    from app.core.cache import provider_cache
    from tests.test_provider_failures import (
        FilmProvider, TitledFilms, http_error, titled_file,
    )

    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    window_titles = [f"Window{chr(65 + index)}" for index in range(8)]
    watch_titles = [f"Watch{chr(65 + index)}" for index in range(8)]
    everything = window_titles + watch_titles
    provider = TitledFilms(everything, latency={title: 0.005 for title in everything},
                           failures={"WatchC": http_error(503)})
    monkeypatch.setattr(main, "tmdb", provider)
    monkeypatch.setattr(main, "omdb", FilmProvider(enabled=False))
    monkeypatch.setitem(retry.PROVIDER_CONCURRENCY, "tmdb", 3)
    provider_cache.clear()

    def request(titles):
        return main.MatchRequest(datasource="tmdb", files=[
            titled_file(title, everything.index(title)) for title in titles])

    window_progress, watch_progress = {}, {}

    async def both():
        return await asyncio.gather(
            main._match_files_impl(request(window_titles), progress=window_progress),
            main._match_files_impl(request(watch_titles), progress=watch_progress))

    window, watch = asyncio.run(both())

    assert 1 < provider.peak <= 3                         # overlapped, inside the shared limit
    assert [row["filename"].split(".")[0] for row in window["results"]] == window_titles
    assert [row["filename"].split(".")[0] for row in watch["results"]] == watch_titles
    assert all(row["matched"] for row in window["results"])
    assert window["provider_failures"] == [] and window["source_errors"] == {}
    assert [row["matched"] for row in watch["results"]].count(False) == 1
    assert watch["provider_failures"] and "tmdb" in watch["source_errors"]
    assert window_progress["current"] == watch_progress["current"] == 8


# ── CS-024: the conflict pass is optional, and never on the event loop ───

def films_to_match(monkeypatch, tmp_path, count=3):
    from app.core.cache import provider_cache
    from tests.test_provider_failures import FilmProvider, TitledFilms, titled_file

    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    titles = [f"Film{chr(65 + index)}" for index in range(count)]
    monkeypatch.setattr(main, "tmdb", TitledFilms(titles))
    monkeypatch.setattr(main, "omdb", FilmProvider(enabled=False))
    provider_cache.clear()
    return [titled_file(title, index) for index, title in enumerate(titles)]


def test_a_match_without_the_conflict_pass_asks_the_disk_about_no_destination(monkeypatch,
                                                                            tmp_path):
    import asyncio
    from app.core import planner

    files = films_to_match(monkeypatch, tmp_path)
    asked = []
    real = planner.describe_path
    monkeypatch.setattr(planner, "describe_path", lambda path: asked.append(path) or real(path))

    data = asyncio.run(main._match_files_impl(
        main.MatchRequest(files=files, datasource="tmdb", skip_conflicts=True), progress={}))

    assert data["conflicts"] == [] and data["conflicts_skipped"] is True
    assert all(row["matched"] for row in data["results"])
    assert asked == []


def test_by_default_a_match_still_reports_its_conflicts(monkeypatch, tmp_path):
    """The CLI and anything else that reads the match's own list get what
    they always got."""
    import asyncio

    files = films_to_match(monkeypatch, tmp_path, count=2)
    library = tmp_path / "library"
    library.mkdir()
    (library / "FilmA (2000)").mkdir()
    (library / "FilmA (2000)" / "FilmA (2000).mkv").write_bytes(b"already here")

    data = asyncio.run(main._match_files_impl(main.MatchRequest(
        files=files, datasource="tmdb", output_dir=str(library),
        template="{n} ({y})/{n} ({y})"), progress={}))

    assert data["conflicts_skipped"] is False
    assert [conflict["type"] for conflict in data["conflicts"]] == ["file_exists"]
    assert data["conflicts"][0]["existing"]["size"] == len(b"already here")


def test_the_conflict_pass_and_the_plan_leave_the_event_loop_free(monkeypatch, tmp_path):
    """Both ask the disk about every destination. On the event loop that
    froze progress polling and the cancel button for as long as it took."""
    import asyncio
    import threading
    import time

    files = films_to_match(monkeypatch, tmp_path)
    loop_thread = threading.current_thread()
    ran_on = {}

    def slow(name, real):
        def run(*args, **kwargs):
            ran_on[name] = threading.current_thread()
            time.sleep(0.15)
            return real(*args, **kwargs)
        return run

    monkeypatch.setattr(main, "_match_conflicts", slow("conflicts", main._match_conflicts))
    monkeypatch.setattr(main, "_plan_operations", slow("plan", main._plan_operations))

    async def scenario():
        turns = 0

        async def heartbeat():
            nonlocal turns
            while True:
                turns += 1
                await asyncio.sleep(0.005)

        beating = asyncio.ensure_future(heartbeat())
        data = await main._match_files_impl(
            main.MatchRequest(files=files, datasource="tmdb"), progress={})
        rows = [main.PlanRow(original=row["original"], file={"path": row["original"]},
                             metadata=row["metadata"]) for row in data["results"]]
        await main.plan_rows(main.PlanRequest(rows=rows, template="{n} ({y})", action="move"))
        beating.cancel()
        return turns

    turns = asyncio.run(scenario())

    assert ran_on["conflicts"] is not loop_thread and ran_on["plan"] is not loop_thread
    assert turns > 20                    # the loop kept turning through 0.3 s of disk work


def test_a_watch_rule_does_not_ask_for_a_conflict_list_it_never_reads(monkeypatch, tmp_path):
    import asyncio
    from app.core.watches import _clean

    folder = tmp_path / "watched"
    folder.mkdir()
    (folder / "Show.S01E01.mkv").write_bytes(b"x")
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    asked_for = []

    async def matched(req, progress=None, **kwargs):
        asked_for.append(req.skip_conflicts)
        return {"results": [], "conflicts": [], "selections": []}

    monkeypatch.setattr(main, "_match_files_impl", matched)
    main._watch_state.clear()
    rule = _clean({"folder": str(folder), "template": "{n}", "datasource": "tmdb",
                   "action": "move"}, check_fs=False)
    for _ in range(main._watch_settle_polls() + 1):
        asyncio.run(main._watch_one(rule))
    main._watch_state.clear()

    assert asked_for == [True]


@pytest.mark.parametrize("phase", ["started", "finished", "saved"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_worker_owns_journal_through_history_commit(tmp_path, store, phase, interrupted):
    import multiprocessing

    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"video")
    ctx = multiprocessing.get_context("fork")
    paused, resume = ctx.Event(), ctx.Event()

    def writer():
        inner = RenameHistory(store.history_file)
        original = getattr(inner.journal, phase)

        def pause(*args):
            if phase != "saved":
                original(*args)
            paused.set()
            assert resume.wait(20)
            if interrupted:
                os._exit(12)
            if phase == "saved":
                original(*args)

        setattr(inner.journal, phase, pause)
        main._rename_sync([{"original": str(source), "new_path": str(target)}],
                          RenameAction.MOVE, "batch", {"current": 0}, store=inner)

    process = ctx.Process(target=writer)
    process.start()
    try:
        assert paused.wait(10)
        before = store.journal.path.read_bytes()
        for operation in (store.recover, lambda: store.undo("id"),
                          lambda: store.undo_batch("batch"), store.clear_history):
            with pytest.raises(Busy):
                operation()
        assert before == store.journal.path.read_bytes()
    finally:
        resume.set()
        process.join(10)
        if process.is_alive():
            process.kill()
            process.join()
    assert process.exitcode == (12 if interrupted else 0)
    store.recover()
    assert not store.recover()
    entries = store.get_recent()
    assert len(entries) == 1
    moved = not interrupted or phase != "started"
    assert entries[0].success == moved == target.exists()
    assert entries[0].action == ("move" if moved else "interrupted")
    assert not store.journal.unfinished()


def test_unavailable_library_lock_refuses_mutation(tmp_path, store, monkeypatch):
    store.library.path.mkdir()
    monkeypatch.setattr(main, "history", store)
    source = tmp_path / "video"
    source.touch()
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    response = client.post("/api/rename", json={
        "operations": [{"original": str(source), "new_path": str(tmp_path / "target")}],
        "action": "move"})
    assert response.status_code == 507
    assert "lock" in response.json()["detail"]
    assert source.exists()


def test_history_endpoints_report_library_contention(store, monkeypatch):
    monkeypatch.setattr(main, "history", store)
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    with store.library.hold(0):
        assert client.post("/api/undo/id").status_code == 409
        assert client.post("/api/undo-batch/id").status_code == 409
        assert client.delete("/api/history").status_code == 409
