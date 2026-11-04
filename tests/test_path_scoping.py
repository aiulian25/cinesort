"""Guards for CINESORT_SCOPE_TO_BROWSE_ROOTS (F10).

Two properties matter and pull in opposite directions:
  * OFF (the default, and every desktop install) must behave exactly as before;
  * ON must refuse every way out of the roots — plain paths, `..`, and symlinks.

A security control is only worth having if both halves are pinned down, so both
are asserted here.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.main as main
from app.core import scope   # noqa: E402


@pytest.fixture
def library(tmp_path, monkeypatch):
    """An allowed root, a directory outside it, and a symlink bridging them."""
    inside, outside = tmp_path / "library", tmp_path / "private"
    inside.mkdir(); outside.mkdir()
    (inside / "movie.mkv").write_bytes(b"x")
    (outside / "secret.mkv").write_bytes(b"x")
    (inside / "escape").symlink_to(outside)
    monkeypatch.setenv("CINESORT_BROWSE_ROOTS", str(inside))
    return inside, outside


def enable(monkeypatch):
    monkeypatch.setenv("CINESORT_SCOPE_TO_BROWSE_ROOTS", "1")


def disable(monkeypatch):
    monkeypatch.delenv("CINESORT_SCOPE_TO_BROWSE_ROOTS", raising=False)


# ── OFF: the default must not change desktop behavior ─────────────────────

def test_disabled_by_default_allows_any_existing_path(library, monkeypatch):
    disable(monkeypatch)
    _, outside = library
    assert main.ScanRequest(path=str(outside)).path == str(outside.resolve())


def test_disabled_by_default_allows_any_rename_target(library, monkeypatch):
    disable(monkeypatch)
    _, outside = library
    scope.require(outside.resolve(), "The destination")   # no raise


# ── ON: inside is allowed, everything else is refused ─────────────────────

def test_enabled_allows_paths_inside_the_roots(library, monkeypatch):
    enable(monkeypatch)
    inside, _ = library
    assert main.ScanRequest(path=str(inside)).path == str(inside.resolve())


def test_enabled_rejects_a_path_outside_the_roots(library, monkeypatch):
    enable(monkeypatch)
    _, outside = library
    with pytest.raises(Exception):
        main.ScanRequest(path=str(outside))


def test_enabled_rejects_dot_dot_traversal(library, monkeypatch):
    enable(monkeypatch)
    inside, outside = library
    escape = inside / ".." / outside.name
    with pytest.raises(Exception):
        main.ScanRequest(path=str(escape))


def test_enabled_rejects_a_symlink_that_leaves_the_roots(library, monkeypatch):
    """The link itself lives inside the root; only resolve() reveals otherwise."""
    enable(monkeypatch)
    inside, _ = library
    with pytest.raises(Exception):
        main.ScanRequest(path=str(inside / "escape"))


def test_enabled_rejects_an_out_of_scope_destination(library, monkeypatch):
    enable(monkeypatch)
    _, outside = library
    with pytest.raises(ValueError):
        scope.require(outside.resolve(), "The destination")


def test_batch_scan_refuses_loudly_rather_than_dropping_paths(library, monkeypatch):
    """Silently discarding half a multi-folder selection reads as data loss."""
    enable(monkeypatch)
    inside, outside = library
    with pytest.raises(Exception):
        main.BatchScanRequest(paths=[str(inside), str(outside)])


def test_refusal_names_the_flag_and_the_roots(library, monkeypatch):
    """The message has to be actionable: an admin seeing it must know which
    setting caused it and what the allow-list is."""
    enable(monkeypatch)
    _, outside = library
    with pytest.raises(ValueError) as excinfo:
        scope.require(outside.resolve(), "The destination")
    message = str(excinfo.value)
    assert "CINESORT_SCOPE_TO_BROWSE_ROOTS" in message
    assert str(library[0]) in message


# ── FIX-008: the policy holds at the execution boundary, not just at HTTP ──

def rename_plan(source, destination):
    return [{"original": str(source), "new_path": str(destination)}]


def run_batch(operations, action=None):
    from app.core.renamer import RenameAction
    return main._rename_sync(operations, action or RenameAction.MOVE, "batch-1",
                             {"current": 0, "total": len(operations), "file": ""})


def test_the_worker_refuses_an_out_of_root_destination(library, monkeypatch):
    """The watcher and the CLI call _rename_sync directly, so the check in the
    HTTP request models was one they never reached: with the flag ON, this
    moved a file out of the roots."""
    inside, outside = library
    enable(monkeypatch)
    source = inside / "movie.mkv"
    destination = outside / "taken.mkv"

    with pytest.raises(scope.OutsideRoots) as refused:
        run_batch(rename_plan(source, destination))

    assert "destination is restricted" in str(refused.value)
    assert source.exists() and not destination.exists()


def test_the_worker_refuses_an_out_of_root_source(library, monkeypatch):
    """The other direction: reading somebody else's file into the library."""
    inside, outside = library
    enable(monkeypatch)
    source = outside / "secret.mkv"

    with pytest.raises(scope.OutsideRoots) as refused:
        run_batch(rename_plan(source, inside / "secret.mkv"))

    assert "source is restricted" in str(refused.value)
    assert source.exists() and not (inside / "secret.mkv").exists()


def test_a_destination_through_an_in_root_symlink_is_refused(library, monkeypatch):
    """`library/escape` is inside the roots and points outside them. The name
    passes a string check; the bytes would land outside."""
    inside, outside = library
    enable(monkeypatch)

    with pytest.raises(scope.OutsideRoots):
        run_batch(rename_plan(inside / "movie.mkv", inside / "escape" / "movie.mkv"))

    assert not (outside / "movie.mkv").exists()


def test_the_commit_refuses_even_when_the_plan_check_is_skipped(library, monkeypatch):
    """Two layers on purpose: the plan is checked before anything moves, and
    the commit is checked again, which is what a symlink swapped in between
    the two would still have to pass."""
    from app.core.renamer import RenameAction, execute_rename
    inside, outside = library
    enable(monkeypatch)

    result = execute_rename(inside / "movie.mkv", outside / "taken.mkv",
                            RenameAction.COPY)

    assert result.success is False
    assert "restricted to the configured roots" in result.error
    assert not (outside / "taken.mkv").exists()


def test_an_in_place_rename_is_judged_by_its_effective_destination(library, monkeypatch):
    """RENAME ignores the destination's folder and renames in place, so the
    path to check is the one it will actually use — refusing on the folder the
    caller happened to name would reject a legitimate rename."""
    from app.core.renamer import RenameAction, execute_rename
    inside, outside = library
    enable(monkeypatch)

    result = execute_rename(inside / "movie.mkv", outside / "Movie (2010).mkv",
                            RenameAction.RENAME)

    assert result.success is True
    assert (inside / "Movie (2010).mkv").exists()
    assert not (outside / "Movie (2010).mkv").exists()


def test_the_worker_still_renames_inside_the_roots(library, monkeypatch):
    inside, _ = library
    enable(monkeypatch)

    results, _ = run_batch(rename_plan(inside / "movie.mkv",
                                       inside / "lib" / "Movie (2010).mkv"))

    assert results[0]["success"] is True
    assert (inside / "lib" / "Movie (2010).mkv").exists()


def test_with_the_flag_off_the_worker_renames_anywhere(library, monkeypatch):
    """The default, and every desktop install: unchanged."""
    inside, outside = library
    disable(monkeypatch)

    results, _ = run_batch(rename_plan(inside / "movie.mkv", outside / "fine.mkv"))

    assert results[0]["success"] is True
    assert (outside / "fine.mkv").exists()


# ── undo ─────────────────────────────────────────────────────────────────

def history_with(tmp_path, original, destination):
    from app.core.history import HistoryEntry, RenameHistory
    from app.core.renamer import describe_path
    (tmp_path / "history.json").write_text("[]", encoding="utf-8")
    store = RenameHistory(tmp_path / "history.json")
    store.add_batch([HistoryEntry(id="entry", timestamp="t", action="move",
                                  original=str(original), destination=str(destination),
                                  success=True, batch_id="b1",
                                  identity=describe_path(destination))])
    return store


def test_undo_of_an_out_of_root_entry_is_refused(library, tmp_path, monkeypatch):
    """A log written before the restriction stays readable — that is what an
    audit trail is for — but it is not a way to move files the deployment has
    since been told to leave alone."""
    _, outside = library
    moved = outside / "Legacy (2010).mkv"
    moved.write_bytes(b"out of root")
    store = history_with(tmp_path, outside / "legacy.mkv", moved)
    enable(monkeypatch)

    ok, message = store.undo("entry")

    assert ok is False
    assert "predates the restriction" in message
    assert moved.exists() and not (outside / "legacy.mkv").exists()


def test_undo_inside_the_roots_still_works(library, tmp_path, monkeypatch):
    inside, _ = library
    moved = inside / "lib" / "Movie (2010).mkv"
    moved.parent.mkdir()
    (inside / "movie.mkv").rename(moved)
    store = history_with(tmp_path, inside / "movie.mkv", moved)
    enable(monkeypatch)

    ok, message = store.undo("entry")

    assert ok is True, message
    assert (inside / "movie.mkv").exists()


# ── scanning ─────────────────────────────────────────────────────────────

def test_a_walk_skips_a_child_that_resolves_outside_the_roots(library, monkeypatch):
    """The root the user named was checked; its children were not, so an
    in-root symlink listed a file from outside the roots — and the row it
    produced looked like any other."""
    inside, outside = library
    (inside / "link.mkv").symlink_to(outside / "secret.mkv")
    enable(monkeypatch)
    progress = {"seen": 0, "media": 0, "skipped": 0}

    data = main._scan_dir_sync(str(inside), True, progress, False)

    listed = sorted(Path(f["path"]).name for f in data["files"])
    assert listed == ["movie.mkv"]            # the stray link is gone
    assert progress["skipped"] >= 1           # and counted, not hidden
    assert all(scope.permits(f["path"]) for f in data["files"])


def test_a_walk_with_the_flag_off_lists_the_link(library, monkeypatch):
    inside, outside = library
    (inside / "link.mkv").symlink_to(outside / "secret.mkv")
    disable(monkeypatch)

    data = main._scan_dir_sync(str(inside), True, {"seen": 0, "media": 0}, False)

    assert sorted(Path(f["path"]).name for f in data["files"]) == ["link.mkv", "movie.mkv"]


def test_a_batch_scan_skips_an_out_of_root_child(library, monkeypatch):
    inside, outside = library
    (inside / "link.mkv").symlink_to(outside / "secret.mkv")
    enable(monkeypatch)
    main.scan_progress.update(seen=0, media=0, skipped=0)

    data = main._scan_batch_sync([str(inside)], True, False)

    assert sorted(Path(f["path"]).name for f in data["files"]) == ["movie.mkv"]


# ── sidecars and album art ───────────────────────────────────────────────

def test_a_sidecar_outside_the_roots_is_refused(library, monkeypatch):
    """tvshow.nfo and poster.jpg are derived by walking UP from the video, so
    a sidecar can name a folder the video does not sit in."""
    from app.core.sidecar import write_movie_nfo
    _, outside = library
    enable(monkeypatch)

    with pytest.raises(scope.OutsideRoots):
        write_movie_nfo(outside / "Film (2010).mkv", {"title": "Film", "year": 2010})

    assert not (outside / "Film (2010).nfo").exists()


def test_a_sidecar_inside_the_roots_is_written(library, monkeypatch):
    from app.core.sidecar import write_movie_nfo
    inside, _ = library
    enable(monkeypatch)

    written = write_movie_nfo(inside / "Film (2010).mkv", {"title": "Film", "year": 2010})

    assert written == inside / "Film (2010).nfo"


def test_album_art_is_not_moved_outside_the_roots(library, monkeypatch):
    """Art travels with its tracks into a folder CineSort derived — the user
    never selected it, so it is checked like any other write."""
    from app.core.renamer import RenameAction
    inside, outside = library
    source_album = inside / "album"
    source_album.mkdir()
    (source_album / "01 Track.flac").write_bytes(b"\0" * 8)
    (source_album / "cover.jpg").write_bytes(b"\xff\xd8art")
    enable(monkeypatch)

    entries = main._move_album_art(
        [{"original": str(source_album / "01 Track.flac"),
          "new_path": str(outside / "album" / "01 Track.flac")}],
        [{"success": True, "destination": str(outside / "album" / "01 Track.flac")}],
        RenameAction.MOVE, "batch-1")

    assert entries == []
    assert (source_album / "cover.jpg").exists()
    assert not (outside / "album" / "cover.jpg").exists()


# ── a legitimately symlinked root keeps working ──────────────────────────

def test_a_symlinked_root_is_matched_by_its_real_path(tmp_path, monkeypatch):
    """/media → /srv/media is a normal deployment. The roots are resolved too,
    so a file under the real path is inside the configured root."""
    real = tmp_path / "srv" / "media"
    real.mkdir(parents=True)
    link = tmp_path / "media"
    link.symlink_to(real)
    (real / "movie.mkv").write_bytes(b"x")
    monkeypatch.setenv("CINESORT_BROWSE_ROOTS", str(link))
    enable(monkeypatch)

    assert scope.permits(real / "movie.mkv")
    assert scope.permits(link / "movie.mkv")
    assert scope.require(link / "movie.mkv", "Scanning") == real / "movie.mkv"


def test_the_api_answers_403_wherever_the_refusal_happens(library, tmp_path, monkeypatch):
    """A plan refused inside the worker is the same refusal as one caught in
    the request model, so it gets the same status rather than a 422."""
    from fastapi.testclient import TestClient
    from conftest import LOOPBACK_BASE_URL
    from app.core.history import RenameHistory

    inside, outside = library
    (tmp_path / "history.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(main, "history", RenameHistory(tmp_path / "history.json"))
    main.jobs.resume_admission()
    enable(monkeypatch)

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).post("/api/rename", json={
        "operations": [{"original": str(inside / "movie.mkv"),
                        "new_path": str(inside / "escape" / "movie.mkv")}],
        "action": "move"})

    assert response.status_code == 403
    assert "restricted to the configured roots" in response.json()["detail"]
    assert not (outside / "movie.mkv").exists()
