"""Rich history — the F13 seam.

The log recorded what CineSort DID and dropped why: the title, provider, id and
confidence that justified a rename were gone a second after they were computed.
The risky parts of fixing that are the two places untrusted text leaves the
app — a CSV a user opens in Excel, and a stored dict that came from a browser.
"""

import csv
import io
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                                  # noqa: E402
from app.core.history import HistoryEntry, RenameHistory  # noqa: E402

META = {"show": "Breaking Bad", "season": 1, "episode": 1, "title": "Pilot",
        "tmdbid": 1396, "show_year": 2008, "datasource": "tmdb"}


def entry(**overrides):
    base = dict(id="e1", timestamp="2026-09-06T12:00:00", action="move",
                original="/src/Breaking.Bad.S01E01.mkv",
                destination="/lib/Breaking Bad - S01E01 - Pilot.mkv",
                success=True, metadata=dict(META), confidence=0.97,
                datasource="tmdb", template="{n} - {s00e00} - {t}")
    return HistoryEntry(**{**base, **overrides})


@pytest.fixture
def on_disk(tmp_path, monkeypatch):
    """A history entry whose destination is a real file.

    A re-apply now checks that what the entry says about the file is still
    true of the file (FIX-022), so an entry pointing at a path that was never
    there is refused — correctly, and it used to be planned anyway.
    """
    monkeypatch.setattr(main, "history", RenameHistory(tmp_path / "h.json"))
    library = tmp_path / "lib"
    library.mkdir()

    def make(**overrides):
        destination = Path(overrides.get("destination",
                                         library / "Breaking Bad - S01E01 - Pilot.mkv"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"video")
        row = entry(destination=str(destination), **
                    {k: v for k, v in overrides.items() if k != "destination"})
        main.history.add_batch([row])
        return row, destination
    make.library = library
    return make


@pytest.fixture
def store(tmp_path):
    # The empty file is written first on purpose: RenameHistory migrates
    # ~/.renamer_history.json into an empty location, which would otherwise
    # seed every test with whatever log the machine running it happens to have.
    (tmp_path / "history.json").write_text("[]", encoding="utf-8")
    return RenameHistory(tmp_path / "history.json")


# ── the record survives a round trip ─────────────────────────────────────

def test_the_reasoning_persists(store):
    store.add_batch([entry()])
    loaded = store.get_recent(10)[0]

    assert loaded.metadata["show"] == "Breaking Bad"
    assert loaded.confidence == 0.97
    assert loaded.datasource == "tmdb"
    assert loaded.template == "{n} - {s00e00} - {t}"


def test_a_file_written_before_this_feature_still_loads(store):
    store.history_file.write_text(json.dumps([{
        "id": "old", "timestamp": "t", "action": "move",
        "original": "/a", "destination": "/b", "success": True,
    }]), encoding="utf-8")

    loaded = store.get_recent(10)[0]
    assert loaded.metadata is None and loaded.confidence is None


def test_a_file_from_a_NEWER_build_is_not_destroyed(store):
    """HistoryEntry(**entry) used to raise on an unknown key; the except
    returned [] and the next add_batch OVERWROTE the file with just its own
    batch — silently destroying the audit trail on a downgrade."""
    store.history_file.write_text(json.dumps([{
        "id": "old", "timestamp": "t", "action": "move", "original": "/a",
        "destination": "/b", "success": True, "field_from_the_future": 42,
    }]), encoding="utf-8")

    assert len(store.get_recent(10)) == 1
    store.add_batch([entry(id="new")])
    assert {e.id for e in store.get_recent(10)} == {"old", "new"}


# ── what may be stored is bounded ────────────────────────────────────────

def test_only_known_metadata_keys_are_kept():
    kept = main._history_metadata({"show": "X", "junk": "y", "season": 2})
    assert kept == {"show": "X", "season": 2}


def test_long_values_are_truncated():
    kept = main._history_metadata({"show": "x" * 5000, "overview": "y" * 5000})
    assert len(kept["show"]) == main.MAX_HISTORY_TEXT
    assert len(kept["overview"]) == main.MAX_HISTORY_OVERVIEW


@pytest.mark.parametrize("value", ["not a dict", None, 42, []])
def test_an_unusable_metadata_payload_is_dropped(value):
    assert main._history_metadata(value) is None


@pytest.mark.parametrize("value, expected", [
    (0.97, 0.97), ("0.5", 0.5), (2, 1.0), (-1, 0.0), ("junk", None), (None, None),
])
def test_confidence_is_bounded(value, expected):
    assert main._bounded_confidence(value) == expected


# ── CSV export ───────────────────────────────────────────────────────────

def test_the_header_names_every_column():
    header = next(iter(main._history_rows([])))
    assert list(header) == list(main.CSV_COLUMNS)
    for column in ("id", "timestamp", "action", "original", "destination",
                   "success", "title", "season", "episode", "tmdbid", "imdbid",
                   "confidence"):
        assert column in header


def test_metadata_is_flattened_into_columns():
    rows = list(main._history_rows([entry()]))
    row = dict(zip(rows[0], rows[1]))

    assert row["title"] == "Breaking Bad"
    assert (row["season"], row["episode"]) == ("1", "1")
    assert row["tmdbid"] == "1396"
    assert row["confidence"] == "0.97"


@pytest.mark.parametrize("dangerous", [
    '=cmd|"/c calc"!A1',
    '+1+1',
    '-2+3',
    '@SUM(1:9)',
    '=HYPERLINK("http://evil","click")',
])
def test_a_formula_cell_is_neutralized(dangerous):
    """A media file can legitimately be named "=Movie.mkv", and a title comes
    from a provider. "Open it in Excel" is the point of the export, so a cell
    that would EXECUTE is a real hole (CWE-1236)."""
    rows = list(main._history_rows([entry(metadata={"title": dangerous})]))
    row = dict(zip(rows[0], rows[1]))
    assert row["title"].startswith("'")
    assert row["title"][1:] == dangerous


def test_ordinary_values_are_left_alone():
    rows = list(main._history_rows([entry()]))
    row = dict(zip(rows[0], rows[1]))
    assert not row["destination"].startswith("'")


def test_the_endpoint_serves_parseable_csv(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "history", RenameHistory(tmp_path / "h.json"))
    main.history.add_batch([entry()])

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get("/api/history/export.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "cinesort-history.csv" in response.headers["content-disposition"]

    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == list(main.CSV_COLUMNS)
    assert rows[1][rows[0].index("title")] == "Breaking Bad"


# ── re-apply ─────────────────────────────────────────────────────────────

def test_reapply_renders_a_new_name_from_stored_metadata(on_disk):
    """No provider is contacted — the whole point is that it works offline and
    costs nothing."""
    on_disk()

    result = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/history/reapply", json={"id": "e1", "template": "{n} ({y})"}).json()
    assert result["new_name"] == "Breaking Bad (2008).mkv"
    assert result["unchanged"] is False


def test_reapply_reports_an_unchanged_name(on_disk):
    on_disk()

    result = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/history/reapply", json={"id": "e1", "template": "{n} - {s00e00} - {t}"}).json()
    assert result["unchanged"] is True


def test_reapply_on_a_pre_feature_entry_is_a_clean_409(on_disk):
    on_disk(metadata=None)

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/history/reapply", json={"id": "e1", "template": "{n}"})
    assert response.status_code == 409
    assert "predates" in response.json()["detail"]


def test_reapply_on_an_unknown_id_is_404(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "history", RenameHistory(tmp_path / "h.json"))
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/history/reapply", json={"id": "nope", "template": "{n}"})
    assert response.status_code == 404


def test_bindings_cover_every_shipped_template(tmp_path):
    """A stored match must render under any preset the app ships, so a
    re-apply cannot produce an empty component."""
    from app.core.formatter import TEMPLATES, apply_template
    bindings = main.bindings_from_metadata(META)
    for name, template in TEMPLATES.items():
        if name == "music":
            continue
        assert apply_template(template, bindings).strip("/ ")


# ── F22: an upgrade writes two entries that undo in the right order ──────

def test_undoing_an_upgrade_restores_both_files(tmp_path, monkeypatch):
    """The displaced file's entry is appended FIRST, so undo_batch's reverse
    replay moves the incoming file back out of the way BEFORE restoring the
    original on top of it. Wrong order and the restore lands on an occupied
    destination."""
    from app.core.renamer import RenameAction, execute_rename, replacement_review

    library = tmp_path / "lib"
    library.mkdir()
    incoming = tmp_path / "in" / "Movie.2010.2160p.mkv"
    incoming.parent.mkdir()
    incoming.write_bytes(b"new 4k")
    destination = library / "Movie (2010).mkv"
    destination.write_bytes(b"old 720p")

    review = replacement_review(incoming, destination, RenameAction.MOVE)
    result = execute_rename(incoming, destination, RenameAction.MOVE, replace_existing=review)
    assert result.success and result.parked

    store = RenameHistory(tmp_path / "h.json")
    store.add_batch([
        HistoryEntry(id="parked", timestamp="t", action="move",
                     original=str(destination), destination=str(result.parked),
                     success=True, batch_id="b1"),
        HistoryEntry(id="main", timestamp="t", action="move",
                     original=str(incoming), destination=str(destination),
                     success=True, batch_id="b1"),
    ])

    outcomes = store.undo_batch("b1")
    assert [o["success"] for o in outcomes] == [True, True]

    assert destination.read_bytes() == b"old 720p"       # original back in place
    assert incoming.read_bytes() == b"new 4k"            # download back where it was
    assert not list(library.glob("*.replaced-*"))        # no orphan left behind


# ── FIX-001: undo must prove ownership before it deletes or restores ─────

def record(store, result, batch_id="b1", entry_id="op"):
    """Persist a real RenameResult the way _rename_sync does, identity and all.
    Hand-built entries are how the destructive paths went untested."""
    store.add_batch([HistoryEntry(
        id=entry_id, timestamp="2026-11-03T10:00:00", action=result.action.value,
        original=str(result.original), destination=str(result.destination),
        success=result.success, batch_id=batch_id,
        noop=result.noop, identity=result.identity, source_identity=result.source_identity,
    )])
    return entry_id


def test_a_same_path_copy_cannot_delete_the_only_copy(tmp_path, store):
    """R01. A copy onto itself reported success, history recorded a created
    destination, and undo deleted it — the file being the original."""
    from app.core.renamer import RenameAction, execute_rename

    target = tmp_path / "Movie (2010).mkv"
    target.write_bytes(b"the only copy")
    result = execute_rename(target, target, RenameAction.COPY)

    ok, message = store.undo(record(store, result))

    assert ok is False
    assert "never moved" in message
    assert target.read_bytes() == b"the only copy"


def test_undo_refuses_a_destination_that_was_replaced(tmp_path, store):
    """R02. Something else is at that path now; the filename is not proof it
    is the copy this operation made."""
    from app.core.renamer import RenameAction, execute_rename

    source = tmp_path / "a.mkv"
    source.write_bytes(b"original")
    destination = tmp_path / "lib" / "b.mkv"
    result = execute_rename(source, destination, RenameAction.COPY)
    destination.write_bytes(b"a file the user put here afterwards")

    ok, message = store.undo(record(store, result))

    assert ok is False
    assert "not the file this operation left there" in message
    assert str(destination) in message          # recoverable: name the path
    assert destination.read_bytes() == b"a file the user put here afterwards"


def test_an_operation_is_undone_exactly_once(tmp_path, store):
    """Recreating the path must not make the entry replayable — that deletes
    whatever is standing there the second time."""
    from app.core.renamer import RenameAction, execute_rename

    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    destination = tmp_path / "lib" / "b.mkv"
    entry_id = record(store, execute_rename(source, destination, RenameAction.COPY))

    assert store.undo(entry_id)[0] is True
    assert not destination.exists()

    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(b"an unrelated occupant")
    ok, message = store.undo(entry_id)

    assert ok is False
    assert "Already undone" in message
    assert destination.read_bytes() == b"an unrelated occupant"

    undone = next(e for e in store.get_recent(1000) if e.id == entry_id)
    assert undone.undone_at                      # the terminal state persisted


def test_an_untouched_copy_still_undoes(tmp_path, store):
    """The whole point of the guards is that ordinary undo keeps working."""
    from app.core.renamer import RenameAction, execute_rename

    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    destination = tmp_path / "lib" / "b.mkv"
    result = execute_rename(source, destination, RenameAction.COPY)

    ok, message = store.undo(record(store, result))

    assert ok is True and "removed" in message
    assert not destination.exists()
    assert source.read_bytes() == b"data"


def test_an_untouched_move_still_undoes(tmp_path, store):
    from app.core.renamer import RenameAction, execute_rename

    source = tmp_path / "in" / "a.mkv"
    source.parent.mkdir()
    source.write_bytes(b"data")
    result = execute_rename(source, tmp_path / "lib" / "b.mkv", RenameAction.MOVE)

    ok, _ = store.undo(record(store, result))

    assert ok is True
    assert source.read_bytes() == b"data"


def test_a_hardlink_undo_is_not_mistaken_for_a_no_op(tmp_path, store):
    """Source and destination share an inode by design, so samefile() would
    read every hardlink as a same-path operation and refuse it."""
    from app.core.renamer import RenameAction, execute_rename

    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    link = tmp_path / "lib" / "b.mkv"
    result = execute_rename(source, link, RenameAction.HARDLINK)

    ok, _ = store.undo(record(store, result))

    assert ok is True
    assert not link.exists() and source.exists()


def test_a_keeplink_undo_leaves_a_foreign_link_alone(tmp_path, store):
    """The link at the original path is this operation's breadcrumb only while
    it still points at the file being restored."""
    from app.core.renamer import RenameAction, execute_rename

    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    result = execute_rename(source, tmp_path / "lib" / "b.mkv", RenameAction.KEEPLINK)
    assert source.is_symlink()

    elsewhere = tmp_path / "elsewhere.mkv"
    elsewhere.write_bytes(b"someone else's file")
    source.unlink()
    source.symlink_to(elsewhere)

    ok, message = store.undo(record(store, result))

    assert ok is False
    assert "no longer points to" in message
    assert source.resolve() == elsewhere.resolve()      # link untouched


def test_an_untouched_keeplink_still_undoes(tmp_path, store):
    from app.core.renamer import RenameAction, execute_rename

    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    result = execute_rename(source, tmp_path / "lib" / "b.mkv", RenameAction.KEEPLINK)

    ok, _ = store.undo(record(store, result))

    assert ok is True
    assert source.read_bytes() == b"data" and not source.is_symlink()


def test_a_legacy_copy_entry_is_refused_with_its_path(tmp_path, store):
    """An entry written before identity tracking cannot prove the destination
    is still its copy, and a name alone is not authority to delete. The
    refusal has to name the file so the user can finish the job by hand."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    destination = tmp_path / "b.mkv"
    destination.write_bytes(b"data")
    store.add_batch([entry(id="legacy", action="copy", original=str(source),
                           destination=str(destination), identity=None)])

    ok, message = store.undo("legacy")

    assert ok is False
    assert "predates undo identity checks" in message
    assert str(destination) in message
    assert destination.exists()


def test_a_legacy_move_entry_still_undoes(tmp_path, store):
    """Deliberate asymmetry: restoring a move is a move, so the data survives
    a mistake. Refusing these would strand every pre-upgrade entry in a
    history the user has been relying on."""
    source = tmp_path / "in" / "a.mkv"
    source.parent.mkdir()
    destination = tmp_path / "lib" / "b.mkv"
    destination.parent.mkdir()
    destination.write_bytes(b"data")
    store.add_batch([entry(id="legacy", action="move", original=str(source),
                           destination=str(destination), identity=None)])

    ok, _ = store.undo("legacy")

    assert ok is True
    assert source.read_bytes() == b"data"


def test_the_pre_upgrade_file_is_copied_once_before_it_is_rewritten(tmp_path):
    """The first save under the new schema rewrites every row of the user's
    audit trail. Keep the file as it was, exactly once."""
    from app.core.history import BACKUP_SUFFIX

    store = RenameHistory(tmp_path / "history.json")
    store.history_file.write_text(json.dumps([{
        "id": "old", "timestamp": "t", "action": "move",
        "original": "/a", "destination": "/b", "success": True,
    }]), encoding="utf-8")
    original_text = store.history_file.read_text()

    store.add_batch([entry(id="new")])
    backup = store.history_file.with_suffix(store.history_file.suffix + BACKUP_SUFFIX)
    assert backup.read_text() == original_text

    store.add_batch([entry(id="newer")])
    assert backup.read_text() == original_text      # not overwritten later


def test_a_fresh_install_gets_no_backup_of_an_empty_log(tmp_path, monkeypatch):
    """A copy of "[]" is clutter in every new user's data directory."""
    from app.core.history import BACKUP_SUFFIX

    monkeypatch.setattr(Path, "home", lambda: tmp_path / "nohome")
    store = RenameHistory(tmp_path / "fresh.json")
    store.add_batch([entry(id="first")])

    assert not store.history_file.with_suffix(".json" + BACKUP_SUFFIX).exists()


def test_the_api_tells_the_ui_why_a_row_has_no_undo(tmp_path, monkeypatch):
    """The Undo button is hidden on no-op and already-undone rows, so those
    two states have to reach the browser."""
    store = RenameHistory(tmp_path / "h.json")
    store.add_batch([entry(id="noop", noop=True),
                     entry(id="done", undone_at="2026-11-03T10:00:00")])
    monkeypatch.setattr(main, "history", store)

    rows = {r["id"]: r for r in
            TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get("/api/history").json()["history"]}

    assert rows["noop"]["noop"] is True
    assert rows["done"]["undone_at"] == "2026-11-03T10:00:00"


# ── FIX-003: a log that cannot be read is kept, not replaced ─────────────

def test_a_truncated_log_is_quarantined_rather_than_read_as_empty(tmp_path, store):
    """A crash during the old in-place write left JSON that would not parse.
    _load returned [], and the next batch then wrote over the only copy of the
    operations before the damage."""
    from app.core.history import CORRUPT_SUFFIX

    store.history_file.write_text(
        '[{"id": "real", "timestamp": "t", "action": "move", "original": "/a",'
        ' "destination": "/b", "success": true}, {"id": "trunca', encoding="utf-8")

    assert store.get_recent(10) == []
    assert store.problem and "could not be read" in store.problem

    kept = next(p for p in tmp_path.iterdir() if CORRUPT_SUFFIX in p.name)
    assert '"id": "real"' in kept.read_text(encoding="utf-8")
    assert kept.name in store.problem           # actionable: it says where

    store.add_batch([entry(id="after")])
    assert [e.id for e in store.get_recent(10)] == ["after"]
    assert '"id": "real"' in kept.read_text(encoding="utf-8")    # still there


def test_a_log_that_is_not_a_list_is_quarantined_too(store):
    store.history_file.write_text('{"history": []}', encoding="utf-8")

    assert store.get_recent(10) == []
    assert "not a list" in store.problem


def test_an_unreadable_log_is_never_written_over(store, monkeypatch):
    """Unreadable is not corrupt: the content is unknown, so it is neither
    moved aside nor replaced, and the batch stays recoverable in the journal."""
    store.history_file.write_text('[{"id": "real"}]', encoding="utf-8")

    def unreadable(*args, **kwargs):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_text", unreadable)
    assert store.get_recent(10) == []
    assert "Could not read" in store.problem

    with pytest.raises(OSError):
        store.add_batch([entry(id="after")])

    monkeypatch.undo()
    assert '"id": "real"' in store.history_file.read_text(encoding="utf-8")


def test_the_log_is_written_through_a_staged_file(tmp_path, store, monkeypatch):
    """write_text truncates before it writes, so an interruption mid-save is
    what produced the corruption above. The new content is promoted only once
    it is complete and flushed."""
    store.add_batch([entry(id="first")])
    before = store.history_file.read_text(encoding="utf-8")

    real_replace = os.replace

    def fail_before_promoting(src, dst, *args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", fail_before_promoting)
    with pytest.raises(OSError):
        store.add_batch([entry(id="second")])
    monkeypatch.setattr(os, "replace", real_replace)

    # The old log is intact, not a half-written file that would not parse.
    assert store.history_file.read_text(encoding="utf-8") == before
    assert [e.id for e in store.get_recent(10)] == ["first"]
    assert not list(tmp_path.glob("*.writing"))


# ── FIX-022: history records what the name was rendered FROM ─────────────
#
# A re-apply rebuilt its bindings from the match METADATA, which never held
# the file's quality tags, its release group, an episode range, a part number
# or the album actually chosen — so re-rendering a quality-tagged two-parter
# as `{n} - {s00e00} - {t} [{vf}]` dropped all of it, and the saved
# destination's PARENT was used as the base, which re-created the folders the
# file already sat in (Show/Season 1/Show/Season 1/file).

from app.core.renamer import RenameAction      # noqa: E402

NAMED_BINDINGS = {
    "n": "Breaking Bad", "y": 2008, "s": 1, "e": 1, "e_end": 2, "t": "Pilot",
    "vf": "1080p", "source": "WEB-DL", "codec": "x265", "audio": "DTS",
    "group": "GRP", "edition": "Extended", "part": 2, "partN": " - Part 2",
    "absolute": 42, "tmdbid": 1396,
}
FOLDER_TEMPLATE = "{n}/Season {s}/{n} - {s00e00} - {t} [{vf}] [{source}]"


def snapshot(root, template=FOLDER_TEMPLATE, **overrides):
    """A naming record for `root`; `overrides` replace any field, including
    `base` — which is why the parameter is not called that."""
    record = {"version": main.NAMING_SNAPSHOT_VERSION,
              "bindings": dict(NAMED_BINDINGS), "base": str(root),
              "template": template, "action": "move"}
    record.update(overrides)          # a test's own value wins
    return record


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    """An entry carrying a naming snapshot, with its file really on disk."""
    monkeypatch.setattr(main, "history", RenameHistory(tmp_path / "h.json"))
    library = tmp_path / "lib"
    destination = library / "Breaking Bad" / "Season 1" / \
        "Breaking Bad - S01E01-E02 - Pilot [1080p] [WEB-DL].mkv"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"video")

    def make(**overrides):
        row = entry(destination=str(destination),
                    naming=snapshot(library, **overrides.pop("naming_extra", {})),
                    **overrides)
        main.history.add_batch([row])
        return row
    make.library = library
    make.destination = destination
    return make


def reapply(payload):
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/history/reapply", json=payload)


def test_reapplying_the_same_template_changes_nothing(recorded):
    """The headline: the recorded base is used, so the folders the file is
    already in are not created a second time."""
    row = recorded()

    body = reapply({"id": row.id, "template": FOLDER_TEMPLATE}).json()

    assert body["unchanged"] is True
    assert body["new_path"] == str(recorded.destination)
    assert body["source"] == "naming"
    assert body["warnings"] == []
    # The old default — the destination's parent — would have produced this.
    assert "Season 1/Breaking Bad/Season 1" not in body["new_path"]


def test_every_value_the_name_used_survives_a_re_render(recorded):
    """Quality, source, codec, audio, release group, the episode RANGE, the
    part number and the absolute number: none of these were ever in the match
    metadata, so a re-apply used to drop them all."""
    row = recorded()

    body = reapply({"id": row.id, "template":
                    "{n} - {s00e00} - {t} [{vf}] [{source}] [{codec}] [{audio}]"
                    " [{group}] [{edition}]{partN} [{absolute}]"}).json()

    for fragment in ("S01E01-E02", "1080p", "WEB-DL", "x265", "DTS", "GRP",
                     "Extended", " - Part 2", "42"):
        assert fragment in body["new_name"], fragment


def test_a_snapshot_from_a_future_version_is_refused(recorded):
    row = recorded(naming_extra={"version": main.NAMING_SNAPSHOT_VERSION + 1})

    response = reapply({"id": row.id, "template": "{n}"})

    assert response.status_code == 409
    assert "cannot replay" in response.json()["detail"]


def test_a_snapshot_without_a_base_asks_for_a_destination(recorded):
    row = recorded(naming_extra={"base": None})

    refused = reapply({"id": row.id, "template": "{n}"})
    assert refused.status_code == 409
    assert "Destination" in refused.json()["detail"]

    answered = reapply({"id": row.id, "template": "{n}",
                        "output_dir": str(recorded.library)}).json()
    assert answered["new_path"] == str(recorded.library / "Breaking Bad.mkv")


# ── the entry has to still describe the file ─────────────────────────────

def test_an_undone_entry_is_not_replayed(recorded):
    row = recorded(undone_at="2026-09-07T12:00:00")

    response = reapply({"id": row.id, "template": "{n}"})

    assert response.status_code == 409
    assert "undone" in response.json()["detail"]


def test_a_destination_that_is_gone_is_not_replayed(recorded):
    row = recorded()
    recorded.destination.unlink()

    response = reapply({"id": row.id, "template": "{n}"})

    assert response.status_code == 409
    assert "no longer at the path" in response.json()["detail"]


def test_a_replaced_file_is_not_replayed(recorded):
    """The identity FIX-001 records is what says this is still the same file."""
    row = recorded(identity={"kind": "file", "size": 99, "mtime_ns": 1,
                             "inode": 123456789, "device": 1})

    response = reapply({"id": row.id, "template": "{n}"})

    assert response.status_code == 409
    assert "not the one this entry renamed" in response.json()["detail"]


def test_a_template_that_names_nothing_is_refused(recorded):
    row = recorded()

    response = reapply({"id": row.id, "template": "{episode}"})

    assert response.status_code == 422
    assert "produced no filename" in response.json()["detail"]


# ── legacy entries stay readable, and say what they cannot do ───────────

def test_a_legacy_entry_is_re_rendered_but_flagged(on_disk):
    """No snapshot: it can only be rebuilt from the matched title, and the
    caller is told rather than handed a name that quietly differs."""
    on_disk()

    body = reapply({"id": "e1", "template": "{n} ({y})"}).json()

    assert body["new_name"] == "Breaking Bad (2008).mkv"
    assert body["source"] == "metadata"
    assert body["snapshot_version"] is None
    assert any("predates the naming record" in w for w in body["warnings"])


def test_a_legacy_entry_with_a_folder_template_needs_a_destination(on_disk):
    """Without a recorded base, re-using the file's own folder is what nested
    the structure twice — so the choice is the user's."""
    _row, destination = on_disk()

    refused = reapply({"id": "e1", "template": "{n}/Season {s}/{n}"})
    assert refused.status_code == 409
    assert "nest the same structure twice" in refused.json()["detail"]

    answered = reapply({"id": "e1", "template": "{n}/Season {s}/{n}",
                        "output_dir": str(destination.parent)}).json()
    assert answered["new_path"].endswith("Breaking Bad/Season 1/Breaking Bad.mkv")


# ── the snapshot reaches history, and the export says which schema ──────

def test_the_snapshot_is_bounded_and_stamped_with_the_action():
    op_naming = {"version": 1, "bindings": {"n": "x" * 5000, "s": 1, "bad": {"no": 1}},
                 "base": "/lib", "template": "{n}"}

    stamped = main._stamped_naming(op_naming, RenameAction.COPY)

    assert stamped["action"] == "copy"
    assert len(stamped["bindings"]["n"]) == main.MAX_HISTORY_TEXT
    assert "bad" not in stamped["bindings"]          # not a scalar
    assert stamped["version"] == main.NAMING_SNAPSHOT_VERSION


@pytest.mark.parametrize("junk", [None, "string", 42, {"bindings": "not a dict"}])
def test_a_malformed_snapshot_is_dropped_not_stored(junk):
    assert main._stamped_naming(junk, RenameAction.MOVE) is None


def test_the_export_says_which_naming_schema_each_row_carries(store, monkeypatch):
    monkeypatch.setattr(main, "history", store)
    store.add_batch([entry(id="with", naming=snapshot("/lib")),
                     entry(id="without")])

    rows = list(main._history_rows(store.get_recent(10)))

    assert rows[0][17] == "naming_version"
    versions = {row[0]: row[17] for row in rows[1:]}
    assert versions["with"] == str(main.NAMING_SNAPSHOT_VERSION)
    assert versions["without"] == ""


def test_the_history_api_serves_the_snapshot(recorded):
    recorded()

    body = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get("/api/history").json()

    row = next(r for r in body["history"] if r["id"] == "e1")
    assert row["naming"]["bindings"]["vf"] == "1080p"
    assert row["naming"]["action"] == "move"


# ── CS-021: undoing a rename forgets what the file was remembered as ─────

def renamed_and_remembered(tmp_path, monkeypatch, store, names):
    """Really rename files through the worker, record them in history and in
    the match store, and return (sources, destinations)."""
    import asyncio
    from app.core import match_store
    from app.core.renamer import RenameAction

    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(match_store.ENABLE_KEY, "1")
    monkeypatch.setattr(main, "history", store)
    incoming, organized = tmp_path / "incoming", tmp_path / "library"
    incoming.mkdir()
    operations = []
    for number, name in enumerate(names, start=1):
        source = incoming / name
        source.write_bytes(b"x" * (10 + number))
        operations.append({
            "original": str(source), "new_path": str(organized / f"Show - S01E0{number}.mkv"),
            "confirmed_match": True,
            "metadata": {"show": "Show", "show_id": "42", "datasource": "tmdb",
                         "season": 1, "episode": number, "title": f"Episode {number}"}})
    results, entries = main._rename_sync(operations, RenameAction.MOVE, "batch-9",
                                         None, None, store.journal, store.library)
    store.add_batch(entries)
    main._remember_renamed(operations, results, RenameAction.MOVE)
    assert match_store.count() == len(names)
    return [op["original"] for op in operations], [result["destination"] for result in results]


def test_undoing_a_batch_forgets_every_file_it_put_back(tmp_path, monkeypatch, store):
    import asyncio
    from app.core import match_store

    sources, destinations = renamed_and_remembered(
        tmp_path, monkeypatch, store, ["a.mkv", "b.mkv"])

    undone = asyncio.run(main.undo_batch("batch-9"))

    assert undone["success"] == 2
    assert all(Path(source).is_file() for source in sources)
    assert match_store.load() == {}


def test_undoing_one_rename_forgets_that_file_only(tmp_path, monkeypatch, store):
    import asyncio
    from app.core import match_store

    _sources, destinations = renamed_and_remembered(
        tmp_path, monkeypatch, store, ["a.mkv", "b.mkv"])
    first = next(entry for entry in store.get_recent(10) if entry.destination == destinations[0])

    asyncio.run(main.undo_operation(first.id))

    assert list(match_store.load()) == [destinations[1]]


def test_an_undo_that_is_refused_forgets_nothing(tmp_path, monkeypatch, store):
    import asyncio
    from app.core import match_store

    _sources, destinations = renamed_and_remembered(tmp_path, monkeypatch, store, ["a.mkv"])
    Path(destinations[0]).write_bytes(b"replaced by something else since")
    entry = store.get_recent(10)[0]

    with pytest.raises(main.HTTPException):
        asyncio.run(main.undo_operation(entry.id))

    assert list(match_store.load()) == destinations


def test_a_store_failure_during_undo_does_not_fail_the_undo(tmp_path, monkeypatch, store):
    import asyncio
    from app.core import match_store

    sources, _destinations = renamed_and_remembered(tmp_path, monkeypatch, store, ["a.mkv"])

    def broken(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(match_store, "write_private", broken)
    undone = asyncio.run(main.undo_batch("batch-9"))

    assert undone["success"] == 1 and Path(sources[0]).is_file()


def test_retained_stage_survives_journal_recovery(store, tmp_path, monkeypatch):
    import errno
    from app.core.renamer import RenameAction

    source, target = tmp_path / "source", tmp_path / "target"
    source.write_bytes(b"complete")
    replace = os.replace

    def deny(staged, destination):
        if Path(destination) == target:
            raise PermissionError(errno.EACCES, "permission denied")
        replace(staged, destination)

    monkeypatch.setattr(os, "replace", deny)
    results, _ = main._rename_sync([{"original": str(source), "new_path": str(target)}],
                                   RenameAction.MOVE, "batch", {"current": 0}, journal=store.journal)
    assert not results[0]["success"]
    retained = results[0]["retained_path"]
    assert results[0]["failure_phase"] == "commit"
    assert store.recover()
    monkeypatch.setattr(main, "history", RenameHistory(store.history_file))
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    row = client.get("/api/history").json()["history"][0]
    assert row["retained_path"] == retained and row["failure_phase"] == "commit"
    assert retained in row["error"] and not row["success"]
    assert not store.undo(row["id"])[0]
    assert Path(retained).read_bytes() == b"complete"


@pytest.mark.parametrize("action", ["move", "rename", "copy"])
def test_final_plan_replays_actual_root_tag_and_suffix(tmp_path, monkeypatch, store, action):
    monkeypatch.setattr(main, "history", store)
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    source = tmp_path / "incoming.eng.srt"
    source.write_bytes(b"caption")
    target = tmp_path / "B"
    target.mkdir()
    base = tmp_path if action == "rename" else target
    template = "{n} [{vf}]"
    (base / "Film [1080p].en.srt").write_bytes(b"occupied")
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    row = {"original": str(source), "file": {"video_format": "1080p"},
           "metadata": {"title": "Film"}, "unique": True, "naming": snapshot(tmp_path / "A")}
    planned = client.post("/api/plan", json={"rows": [row], "template": template,
                          "action": action, "output_dir": str(target)}).json()["rows"][0]
    assert planned["new_name"] == "Film [1080p].en (2).srt"
    assert planned["naming"]["base"] == str(base)
    assert planned["naming"]["bindings"]["vf"] == "1080p"
    op = {**row, **planned, "template": template, "is_subtitle": True}
    result = client.post("/api/rename", json={"operations": [op], "action": action}).json()
    assert result["success"] == 1
    saved = store.get_recent()[0]
    same = reapply({"id": saved.id, "template": template}).json()
    assert same["unchanged"] and same["action"] == action
    changed = reapply({"id": saved.id, "template": "{n} New", "output_dir": str(tmp_path / "C")}).json()
    assert changed["new_name"] == "Film New.en (2).srt"
    assert changed["naming"]["base"] == str(tmp_path if action == "rename" else tmp_path / "C")


def test_legacy_snapshot_with_wrong_base_requires_local_choice(recorded):
    row = recorded(naming_extra={"version": 1, "base": "/old"})
    assert reapply({"id": row.id, "template": FOLDER_TEMPLATE}).status_code == 409


def test_health_during_reverse_move_and_history_save(tmp_path, store, monkeypatch):
    import asyncio
    import shutil
    import time
    from app.core.renamer import RenameAction, execute_rename

    source = tmp_path / "old.mkv"
    source.write_bytes(b"movie")
    operation = record(store, execute_rename(source, tmp_path / "new.mkv", RenameAction.MOVE))
    monkeypatch.setattr(main, "history", store)
    stages = []

    def slow(fn):
        def delayed(*args, **kwargs):
            stages.append(fn.__name__)
            time.sleep(.15)
            stages.clear()
            return fn(*args, **kwargs)
        return delayed

    import errno
    rename = os.rename

    def cross_device(src, dst, *args, **kwargs):
        if Path(src) == tmp_path / "new.mkv" and Path(dst) == source:
            raise OSError(errno.EXDEV, "cross-device move")
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", cross_device)
    monkeypatch.setattr(shutil, "move", slow(shutil.move))
    monkeypatch.setattr(store, "_save", slow(store._save))

    async def run():
        request = asyncio.create_task(main.undo_operation(operation))
        seen = set()
        while not request.done():
            assert (await main.health())["status"] == "ok"
            seen.update(stages)
            await asyncio.sleep(.01)
        assert (await request)["success"]
        assert {"move", "_save"} <= seen

    asyncio.run(run())
    assert source.read_bytes() == b"movie"
    assert sum(e.action == "undo" for e in store.get_recent(10)) == 1


def test_csv_reports_retained_outcomes_and_preserves_column_order(store, monkeypatch):
    monkeypatch.setattr(main, "history", store)
    legacy = dict(id="legacy", timestamp="2020-01-01", action="copy", original="a",
                  destination="b", success=True)
    store.history_file.write_text(json.dumps([legacy]))
    detail = 'Link refused, "missing"\nsecond line'
    store.add_batch([
        entry(id="partial", action="keeplink", partial=detail),
        entry(id="noop", noop=True),
        entry(id="undo", undone_at="2026-09-07", partial=detail),
        entry(id="reverse", action="undo"),
        entry(id="failed", success=False, failure_phase="restore", error='bad, "file"',
              retained_path="/hold/a,b", watch_rule="@rule"),
    ])
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    api = {row["id"]: row for row in client.get("/api/history").json()["history"]}
    reader = csv.DictReader(io.StringIO(client.get("/api/history/export.csv").text))
    assert reader.fieldnames == (
        "id timestamp action original destination success error batch_id template datasource "
        "confidence title year season episode tmdbid imdbid naming_version "
        "outcome partial noop undone_at failure_phase retained_path watch_rule").split()
    rows = {row["id"]: row for row in reader}
    assert {key: row["outcome"] for key, row in rows.items()} == {
        "legacy": "success", "partial": "partial", "noop": "noop", "undo": "undone",
        "reverse": "success", "failed": "failed"}
    assert rows["reverse"]["action"] == "undo"
    assert rows["partial"]["success"] == "True"
    assert rows["undo"]["partial"] == detail
    assert rows["failed"]["watch_rule"] == "'@rule"
    for key, row in rows.items():
        for field in ("partial", "noop", "error", "undone_at", "failure_phase", "retained_path"):
            value = api[key][field]
            assert row[field] == ("" if value is None else str(value))
