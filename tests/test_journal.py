"""Whole-batch validation and the durable operation journal — FIX-003.

Two failures sat behind this. A malformed item halfway down a batch was found
by the worker only when it reached it, with the files before it already moved
and the KeyError escaping before their history entries could be returned. And
history was written once, at the end, by the caller: anything that interrupted
the batch left moved files whose record existed only in a dead process's
memory, so undo had nothing to work with.

The record has to survive the same failures that make undo necessary.
"""

import asyncio
import errno
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                                       # noqa: E402
from app.core.history import HistoryEntry, RenameHistory       # noqa: E402
from app.core.journal import COMMITTED, Journal, PLANNED, STARTED   # noqa: E402
from app.core.renamer import RenameAction                      # noqa: E402

requires_unprivileged = pytest.mark.skipif(
    os.geteuid() == 0, reason="root ignores directory permissions")


@pytest.fixture
def library(tmp_path):
    """An isolated store, its journal, and one file to rename."""
    data = tmp_path / "data"
    data.mkdir()
    # Written first on purpose: RenameHistory migrates ~/.renamer_history.json
    # into an empty location, which would seed the test with whatever log the
    # machine running it happens to have.
    (data / "history.json").write_text("[]", encoding="utf-8")
    store = RenameHistory(data / "history.json")
    source = tmp_path / "in" / "Movie.2010.1080p.mkv"
    source.parent.mkdir()
    source.write_bytes(b"movie bytes")
    return store, source, tmp_path / "lib" / "Movie (2010).mkv"


def run(store, operations, action=RenameAction.MOVE, batch="batch-1"):
    return main._rename_sync(operations, action, batch,
                             {"current": 0, "total": len(operations), "file": ""},
                             None, store.journal)


# ── the plan is checked before the library is touched ────────────────────

def test_a_malformed_item_stops_the_batch_before_the_first_move(library):
    """R07: one valid move followed by {}. The valid one used to run, and its
    record died with the KeyError."""
    store, source, destination = library

    with pytest.raises(ValueError) as refused:
        run(store, [{"original": str(source), "new_path": str(destination)}, {}])

    assert "Operation 2 of 2" in str(refused.value)
    assert source.exists() and not destination.exists()
    assert store.get_recent(10) == []


@pytest.mark.parametrize("bad", [
    {}, {"original": "/a"}, {"new_path": "/b"},
    {"original": "", "new_path": "/b"}, {"original": "/a", "new_path": "   "},
    {"original": None, "new_path": "/b"}, "not an object",
])
def test_every_unusable_shape_is_refused(library, bad):
    store, source, destination = library

    with pytest.raises(ValueError):
        run(store, [{"original": str(source), "new_path": str(destination)}, bad])

    assert source.exists() and not destination.exists()


def test_the_endpoint_rejects_a_malformed_batch_with_422(library, monkeypatch):
    """The HTTP layer refuses the request body outright, so the handler that
    moves files never runs."""
    store, source, destination = library
    monkeypatch.setattr(main, "history", store)

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post("/api/rename", json={
        "operations": [{"original": str(source), "new_path": str(destination)}, {}],
        "action": "move"})

    assert response.status_code == 422
    assert source.exists() and not destination.exists()


def test_a_valid_batch_still_goes_through(library, monkeypatch):
    store, source, destination = library
    monkeypatch.setattr(main, "history", store)

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post("/api/rename", json={
        "operations": [{"original": str(source), "new_path": str(destination)}],
        "action": "move"})

    assert response.status_code == 200
    assert response.json()["success"] == 1
    assert destination.read_bytes() == b"movie bytes"


# ── a batch that cannot be recorded does not run ─────────────────────────

@requires_unprivileged
def test_a_journal_that_cannot_be_written_stops_the_batch(library):
    """The gate: a read-only or full data directory is discovered while the
    library is still exactly as the user left it."""
    store, source, destination = library
    store.journal.path.parent.chmod(0o500)
    try:
        with pytest.raises(OSError):
            run(store, [{"original": str(source), "new_path": str(destination)}])
    finally:
        store.journal.path.parent.chmod(0o700)

    assert source.exists() and not destination.exists()


@requires_unprivileged
def test_the_endpoint_reports_a_journal_failure_as_507(library, monkeypatch):
    store, source, destination = library
    monkeypatch.setattr(main, "history", store)
    store.journal.path.parent.chmod(0o500)
    try:
        response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post("/api/rename", json={
            "operations": [{"original": str(source), "new_path": str(destination)}],
            "action": "move"})
    finally:
        store.journal.path.parent.chmod(0o700)

    assert response.status_code == 507
    assert "could not record" in response.json()["detail"]
    assert source.exists() and not destination.exists()


def test_a_journal_failure_mid_batch_stops_the_rest(library, monkeypatch):
    """The disk filling up halfway through must not leave CineSort moving
    files it can no longer account for."""
    store, source, destination = library
    second = source.parent / "Other.2011.mkv"
    second.write_bytes(b"other")
    real_started = store.journal.started
    calls = []

    def started_until_the_disk_fills(*args):
        calls.append(args)
        if len(calls) > 1:
            raise OSError(28, "No space left on device")
        return real_started(*args)

    monkeypatch.setattr(store.journal, "started", started_until_the_disk_fills)
    results, entries = run(store, [
        {"original": str(source), "new_path": str(destination)},
        {"original": str(second), "new_path": str(destination.parent / "Other (2011).mkv")},
    ])

    assert destination.exists()                      # the first one completed
    assert second.exists()                           # the second never ran
    assert not (destination.parent / "Other (2011).mkv").exists()
    assert results[-1]["success"] is False
    assert "could not record" in results[-1]["error"]
    assert len(entries) == 1


# ── what the journal actually contains ───────────────────────────────────

def test_each_operation_is_recorded_before_and_after_it_runs(library):
    store, source, destination = library
    run(store, [{"original": str(source), "new_path": str(destination)}])

    lines = [json.loads(l) for l in store.journal.path.read_text().splitlines()]
    states = [l["state"] for l in lines]
    assert states == [PLANNED, STARTED, COMMITTED]
    assert lines[0]["count"] == 1 and lines[0]["action"] == "move"
    # The started line names the operation its outcome arrives under, so an
    # interrupted one can be identified.
    assert lines[1]["op"] == lines[2]["op"] == lines[2]["entry"]["id"]
    assert lines[2]["entry"]["destination"] == str(destination)


def test_a_disabled_journal_records_nothing(library, tmp_path):
    """The default for a caller with nothing to recover. It must not reach for
    a path of its own."""
    store, source, destination = library
    main._rename_sync([{"original": str(source), "new_path": str(destination)}],
                      RenameAction.MOVE, "batch-1",
                      {"current": 0, "total": 1, "file": ""})

    assert destination.exists()
    assert not store.journal.path.exists()


def test_the_journal_is_cleared_once_history_holds_the_batch(library):
    store, source, destination = library
    _, entries = run(store, [{"original": str(source), "new_path": str(destination)}])
    assert store.journal.path.exists()

    store.add_batch(entries)

    assert not store.journal.path.exists()
    assert [e.destination for e in store.get_recent(10)] == [str(destination)]


# ── recovery ─────────────────────────────────────────────────────────────

def test_an_interrupted_batch_is_recovered_into_history(library):
    """The crash window: the files moved and the entries were returned, but
    the process died before anything saved them."""
    store, source, destination = library
    run(store, [{"original": str(source), "new_path": str(destination)}])
    assert destination.exists() and store.get_recent(10) == []   # as after a kill

    notes = RenameHistory(store.history_file).recover()

    assert len(notes) == 1 and "recovered 1 recorded operation" in notes[0]
    recovered = RenameHistory(store.history_file).get_recent(10)
    assert [e.destination for e in recovered] == [str(destination)]
    # The whole point: it can be undone now.
    ok, message = RenameHistory(store.history_file).undo(recovered[0].id)
    assert ok, message
    assert source.read_bytes() == b"movie bytes"


def test_an_operation_that_never_reported_back_becomes_a_visible_failure(library):
    """Killed between the mutation and its outcome: whether the file moved is
    genuinely unknown, so the row says so and carries no undo authority."""
    store, source, destination = library
    store.journal.plan("batch-9", "move", 1)
    store.journal.started("batch-9", "op-1", str(source), str(destination))

    notes = store.recover()

    assert "1 interrupted" in notes[0]
    row = store.get_recent(10)[0]
    assert row.action == "interrupted" and row.success is False
    assert "whether the file moved is unknown" in row.error
    assert row.batch_id == "batch-9"
    assert store.undo(row.id)[0] is False       # a failed row is not undoable


def test_recovery_does_not_duplicate_what_history_already_has(library):
    store, source, destination = library
    _, entries = run(store, [{"original": str(source), "new_path": str(destination)}])
    store.add_batch(entries)
    # Put the spent lines back, as a journal that could not be compacted would.
    store.journal.plan("batch-1", "move", 1)
    store.journal.finished("batch-1", entries[0])

    store.recover()

    assert len(store.get_recent(10)) == 1


def test_a_half_written_last_line_is_skipped(library):
    """The final line is exactly the one a power cut truncates; it costs that
    line and nothing else."""
    store, source, destination = library
    run(store, [{"original": str(source), "new_path": str(destination)}])
    with open(store.journal.path, "a", encoding="utf-8") as handle:
        handle.write('{"v": 1, "batch": "batch-1", "state": "comm')

    unfinished = store.journal.unfinished()

    assert len(unfinished) == 1
    assert len(unfinished[0]["entries"]) == 1


def test_a_journal_from_another_version_is_left_alone(library):
    store, source, destination = library
    store.journal.path.write_text(
        json.dumps({"v": 99, "batch": "future", "state": "committed",
                    "entry": {"id": "x"}}) + "\n")

    assert store.journal.unfinished() == []
    assert store.recover() == []


def test_recovery_is_a_no_op_with_no_journal(library):
    store, _, _ = library
    assert store.recover() == []
    assert not store.journal.path.exists()


def test_the_api_reports_what_recovery_found(library, monkeypatch):
    store, source, destination = library
    monkeypatch.setattr(main, "history", store)
    monkeypatch.setattr(main, "_recovery_notes", ["batch abc: recovered 2 of 3"])

    payload = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get("/api/history").json()

    assert payload["warnings"] == ["batch abc: recovered 2 of 3"]


def test_a_dry_run_is_not_journalled(library):
    """It changes nothing, so there is nothing to recover — and a preview must
    not need a writable data directory."""
    store, source, destination = library
    results, entries = run(store, [{"original": str(source), "new_path": str(destination)}],
                           action=RenameAction.TEST)

    assert results[0]["success"] and source.exists() and not destination.exists()
    assert not store.journal.path.exists()
    assert entries[0].action == "test"


def test_a_journal_row_missing_required_fields_is_skipped(library):
    """Recovery runs at startup, so one unusable row must not take the rest of
    the batch down with it — the same tolerance _load has."""
    store, source, destination = library
    store.journal.plan("batch-7", "move", 2)
    store.journal._append({"batch": "batch-7", "state": COMMITTED, "op": "broken",
                           "entry": {"id": "broken"}})      # no timestamp/action/…
    good = HistoryEntry(id="good", timestamp="t", action="move",
                        original=str(source), destination=str(destination),
                        success=True, batch_id="batch-7")
    store.journal.finished("batch-7", good)

    store.recover()

    assert [e.id for e in store.get_recent(10)] == ["good"]


# ── FIX-014: a partial outcome reaches the caller, the API and the log ───

def test_a_partial_keeplink_is_recorded_and_counted_apart(library, monkeypatch):
    """The move happened, so the entry must exist and stay undoable; the
    missing link must be visible in the result, the history entry and the API
    counts rather than folded into `success`."""
    import app.core.renamer as renamer_module
    store, source, destination = library

    def refuse_symlink(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(renamer_module.os, "symlink", refuse_symlink)
    results, entries = run(store, [{"original": str(source),
                                    "new_path": str(destination)}],
                           action=RenameAction.KEEPLINK)

    assert results[0]["success"] is True
    assert "could not be created" in results[0]["partial"]
    assert destination.read_bytes() == b"movie bytes"

    entry = next(e for e in entries if e.action == "keeplink")
    assert entry.success is True
    assert entry.partial == results[0]["partial"]

    # What the client is told: not a clean success, not a failure.
    counted = asyncio.run(main._rename_response(
        RenameAction.KEEPLINK, "batch-1", results, [], [], False, None))
    assert counted == {**counted, "success": 0, "partial": 1, "failed": 0}


def test_an_ordinary_batch_reports_no_partials(library):
    store, source, destination = library
    results, _ = run(store, [{"original": str(source),
                              "new_path": str(destination)}])

    assert results[0]["partial"] is None
    counted = asyncio.run(main._rename_response(
        RenameAction.MOVE, "batch-1", results, [], [], False, None))
    assert (counted["success"], counted["partial"], counted["failed"]) == (1, 0, 0)


@pytest.mark.parametrize("action", [RenameAction.COPY, RenameAction.REFLINK, RenameAction.HARDLINK])
@pytest.mark.parametrize("change", ["replace", "edit", "remove", "unchanged"])
def test_recovered_copy_undo_requires_surviving_source(library, monkeypatch, action, change):
    import os
    import shutil
    from app.core import renamer

    store, source, destination = library
    # Exercise clone staging even on filesystems without native reflink.
    monkeypatch.setattr(renamer, "_reflink_copy", shutil.copy2)
    run(store, [{"original": str(source), "new_path": str(destination)}], action)
    recovered = RenameHistory(store.history_file)
    recovered.recover()
    row, = recovered.get_recent(10)
    if change == "replace":
        other = source.with_suffix(".new")
        other.write_bytes(b"x" * source.stat().st_size)
        os.utime(other, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
        other.replace(source)
    elif change == "edit":
        source.write_bytes(source.read_bytes() + b"edited")
    elif change == "remove":
        source.unlink()

    before = destination.read_bytes()
    original = source.read_bytes() if source.exists() else None
    ok, message = recovered.undo(row.id)
    assert ok == (change == "unchanged"), message
    assert (source.read_bytes() if source.exists() else None) == original
    if ok:
        assert not destination.exists()
        assert not recovered.undo(row.id)[0]
    else:
        assert destination.read_bytes() == before
        assert not recovered.get_recent(10)[0].undone_at


def test_replay_after_missing_saved_marker_is_idempotent(library, monkeypatch):
    store, source, destination = library
    store.journal.started("batch", "unknown", str(source), str(destination))
    monkeypatch.setattr(store.journal, "saved", lambda batches: None)
    assert store.recover()
    assert not store.recover()
    reopened = RenameHistory(store.history_file)
    assert not reopened.recover()
    assert [(e.id, e.action) for e in reopened.get_recent()] == [("unknown", "interrupted")]


def test_replay_preserves_future_journal_lines(library):
    store, source, destination = library
    future = json.dumps({"v": 99, "batch": "later", "state": "planned"})
    store.journal.path.write_text(future + "\n")
    store.journal.started("batch", "unknown", str(source), str(destination))
    assert store.recover()
    assert future in store.journal.path.read_text()
    assert not store.recover()


def test_history_failure_after_move_reports_recovery(library, monkeypatch):
    store, source, destination = library
    monkeypatch.setattr(main, "history", store)

    def fail(entries):
        raise OSError("disk full")

    monkeypatch.setattr(store, "_save", fail)
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    response = client.post("/api/rename", json={
        "operations": [{"original": str(source), "new_path": str(destination)}],
        "action": "move"})
    assert response.status_code == 507
    assert "recovery" in response.json()["detail"].lower()
    assert destination.exists() and not source.exists()
    reopened = RenameHistory(store.history_file)
    assert reopened.recover()
    assert not reopened.recover()
    assert len(reopened.get_recent()) == 1 and reopened.get_recent()[0].success


def test_incomplete_terminal_record_keeps_the_unknown_outcome(library):
    store, source, destination = library
    store.journal.started("batch", "unknown", str(source), str(destination))
    store.journal._append({"batch": "batch", "state": COMMITTED, "op": "unknown",
                           "entry": {"id": "unknown"}})
    store.recover()
    assert [(e.id, e.action) for e in store.get_recent()] == [("unknown", "interrupted")]


def test_repeated_terminal_lines_produce_one_history_entry(library):
    store, source, destination = library
    _, entries = run(store, [{"original": str(source), "new_path": str(destination)}])
    store.journal.finished("batch-1", entries[0])
    assert store.recover()
    assert not store.recover()
    assert [e.id for e in store.get_recent()] == [entries[0].id]


def upgrade_operation(source, destination):
    from app.core.renamer import replacement_review

    destination.parent.mkdir(exist_ok=True)
    destination.write_bytes(b"previous")
    return {"original": str(source), "new_path": str(destination), "replace_existing": True,
            "replacement_review": replacement_review(source, destination, RenameAction.MOVE)}


@pytest.mark.parametrize("phase", ["park", "restore", "art"])
@pytest.mark.parametrize("boundary", ["before", "after", "recorded"])
def test_secondary_moves_have_durable_boundaries(library, monkeypatch, phase, boundary):
    store, source, destination = library
    if phase == "art":
        source = source.rename(source.with_suffix(".flac"))
        destination = destination.with_suffix(".flac")
        (source.parent / "cover.jpg").write_bytes(b"cover")
        (source.parent / "front.jpg").write_bytes(b"front")
        op = {"original": str(source), "new_path": str(destination)}
    else:
        op = upgrade_operation(source, destination)
    if phase == "restore":
        def fail(*args):
            raise OSError("failed incoming move")
        monkeypatch.setattr(main.shutil, "move", fail)

    class PowerLoss(BaseException):
        pass

    append = store.journal._append

    def interrupt(record):
        entry = record.get("entry", record)
        orig = entry.get("original", "")
        selected = {"park": orig == str(destination), "restore": ".replaced-" in orig,
                    "art": orig.endswith("cover.jpg")}[phase]
        if selected and "entry" in record and boundary == "after":
            raise PowerLoss
        append(record)
        if selected and ((boundary == "before" and record["state"] == STARTED)
                         or (boundary == "recorded" and "entry" in record)):
            raise PowerLoss

    monkeypatch.setattr(store.journal, "_append", interrupt)
    with pytest.raises(PowerLoss):
        run(store, [op])
    reopened = RenameHistory(store.history_file)
    assert reopened.recover() and not reopened.recover()
    rows = reopened.get_recent()
    assert len(rows) == len({r.id for r in rows}) == (3 if phase == "restore" else 2)
    related = next(r for r in rows if r.original != str(source) and
                   (phase != "restore" or ".replaced-" in r.original))
    assert related.success == (boundary == "recorded")
    if not related.success:
        assert related.action == "interrupted"
        assert not reopened.undo(related.id)[0]
    assert Path(related.destination).exists() == (boundary != "before")
    if phase == "art":
        assert (source.parent / "front.jpg").read_bytes() == b"front"
    if phase == "restore" and boundary == "recorded":
        assert next(r for r in rows if r.original == str(destination)).undone_at


def test_recovered_upgrade_undo_order(library):
    store, source, destination = library
    run(store, [upgrade_operation(source, destination)])
    assert store.recover()
    rows = store.get_recent()
    assert [r.original for r in rows] == [str(source), str(destination)]
    outcomes = store.undo_batch("batch-1")
    assert [r["success"] for r in outcomes] == [True, True]
    assert source.read_bytes() == b"movie bytes" and destination.read_bytes() == b"previous"


@pytest.mark.parametrize("failure", ["park_start", "park_finish", "art_start", "art_finish", "track_finish"])
def test_recording_failure_stops_secondary_work(library, monkeypatch, failure):
    store, source, destination = library
    source = source.rename(source.with_suffix(".flac"))
    destination = destination.with_suffix(".flac")
    cover = source.parent / "cover.jpg"
    front = source.parent / "front.jpg"
    cover.write_bytes(b"cover")
    front.write_bytes(b"front")
    upgrading = failure.startswith("park")
    op = (upgrade_operation(source, destination) if upgrading else
          {"original": str(source), "new_path": str(destination)})
    append = store.journal._append

    def full(record):
        row = record.get("entry", record)
        if "original" in row:
            which = {str(source): "track", str(destination): "park", str(cover): "art"}
            label = which.get(row["original"], "") + ("_finish" if "entry" in record else "_start")
            if label == failure:
                raise OSError(errno.ENOSPC, "journal full")
        append(record)

    monkeypatch.setattr(store.journal, "_append", full)
    results, entries = run(store, [op])
    assert "could not record" in results[-1]["error"]
    assert front.read_bytes() == b"front"
    assert source.exists() == upgrading
    assert cover.exists() == (failure != "art_finish")
    if failure == "park_finish":
        assert not destination.exists()
        assert Path(entries[0].destination).read_bytes() == b"previous"
    elif failure == "park_start":
        assert destination.read_bytes() == b"previous"
    else:
        assert destination.read_bytes() == b"movie bytes"
    store.add_batch(entries)
    assert not store.recover()
    assert len(store.get_recent()) == len(entries)


def test_history_limit_retains_only_recorded_part_of_upgrade(library):
    store, source, destination = library
    results, entries = run(store, [upgrade_operation(source, destination)])
    later = [HistoryEntry(id=f"later-{i}", timestamp="t", action="test",
                          original="a", destination="b", success=True) for i in range(999)]
    store.add_batch(entries + later)
    assert len(store.get_recent(2000)) == 1000
    assert [r["id"] for r in store.undo_batch("batch-1")] == [entries[1].id]
    assert source.read_bytes() == b"movie bytes"
    assert Path(results[0]["parked"]).read_bytes() == b"previous"
