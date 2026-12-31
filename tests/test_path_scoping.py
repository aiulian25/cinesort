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
    """Silently discarding half a multi-folder selection reads as data loss.

    Checked after admission and off the event loop since H-1, so this is
    where the refusal now happens — and the endpoint still answers with it.
    """
    enable(monkeypatch)
    inside, outside = library
    with pytest.raises(ValueError):
        main._validated_scan_paths([str(inside), str(outside)])


def test_the_batch_scan_endpoint_says_why_it_refused(library, monkeypatch):
    from fastapi.testclient import TestClient
    from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT

    enable(monkeypatch)
    inside, outside = library
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/scan-batch", json={"paths": [str(inside), str(outside)]})

    assert response.status_code == 422
    # A sentence, not FastAPI's list of {loc, msg}: the UI shows it as is.
    assert "restricted to the configured roots" in response.json()["detail"]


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


@pytest.mark.parametrize("allowed", [True, False])
def test_album_art_obeys_roots_after_last_track_moves(library, monkeypatch, allowed):
    """Art travels with its tracks into a folder CineSort derived — the user
    never selected it, so it is checked like any other write."""
    from app.core.renamer import RenameAction
    inside, outside = library
    source_album = inside / "album"
    source_album.mkdir()
    target = (inside if allowed else outside) / "organized"
    target.mkdir()
    track = target / "01 Track.flac"
    track.write_bytes(b"track")
    cover = source_album / "cover.jpg"
    cover.write_bytes(b"art")
    enable(monkeypatch)

    entries = main._move_album_art(
        [{"original": str(source_album / track.name), "new_path": str(track)}],
        [{"success": True, "destination": str(track)}], RenameAction.MOVE, "batch-1")

    assert len(entries) == int(allowed)
    assert cover.exists() != allowed
    assert (target / cover.name).exists() == allowed
    assert ((target / cover.name) if allowed else cover).read_bytes() == b"art"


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
    from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT
    from app.core.history import RenameHistory

    inside, outside = library
    (tmp_path / "history.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(main, "history", RenameHistory(tmp_path / "history.json"))
    main.jobs.resume_admission()
    enable(monkeypatch)

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post("/api/rename", json={
        "operations": [{"original": str(inside / "movie.mkv"),
                        "new_path": str(inside / "escape" / "movie.mkv")}],
        "action": "move"})

    assert response.status_code == 403
    assert "restricted to the configured roots" in response.json()["detail"]
    assert not (outside / "movie.mkv").exists()


# ── what counts as a root: the mount, not the place mounts appear ─────────

def test_the_conventional_parents_are_not_themselves_roots(monkeypatch, tmp_path):
    """"/mnt" as a root allowed everything under it — every other volume on
    the host, not the one library that was mounted. What anyone asked for is
    the thing they mounted, e.g. /mnt/disk1/media."""
    library = tmp_path / "mnt" / "disk1" / "media"
    library.mkdir(parents=True)
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(tmp_path / "mnt"),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "mounts"))
    (tmp_path / "mounts").write_text(f"/dev/sdb1 {library} ext4 rw 0 0\n")
    monkeypatch.delenv(scope.BROWSE_ROOTS_VAR, raising=False)
    monkeypatch.setenv(scope.SCOPE_FLAG, "1")

    assert [str(root) for root in scope.browse_roots()] == [str(library)]
    assert scope.permits(library / "show" / "ep.mkv")
    assert not scope.permits(tmp_path / "mnt")
    assert not scope.permits(tmp_path / "mnt" / "other-volume")


def test_a_mount_is_found_at_whatever_depth_it_was_mounted(monkeypatch, tmp_path):
    parent = tmp_path / "mnt"
    (parent / "a").mkdir(parents=True)
    (parent / "deep" / "b" / "media").mkdir(parents=True)
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(parent),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "mounts"))
    (tmp_path / "mounts").write_text(
        f"/dev/sdb1 {parent / 'a'} ext4 rw 0 0\n"
        f"//nas/media {parent / 'deep' / 'b' / 'media'} cifs rw 0 0\n"
        "/dev/sdc1 /somewhere/else ext4 rw 0 0\n")

    found = {str(point) for point in scope.mounted_under()}
    assert found == {str(parent / "a"), str(parent / "deep" / "b" / "media")}


def test_a_mountpoint_with_a_space_is_read_correctly(monkeypatch, tmp_path):
    """/proc/mounts octal-escapes spaces, so "My Disk" arrives as "My\\040Disk"."""
    parent = tmp_path / "mnt"
    (parent / "My Disk").mkdir(parents=True)
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(parent),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "mounts"))
    (tmp_path / "mounts").write_text(f"/dev/sdb1 {parent}/My\\040Disk ext4 rw 0 0\n")

    assert [str(point) for point in scope.mounted_under()] == [str(parent / "My Disk")]


def test_a_media_directory_that_is_not_a_mount_still_counts(monkeypatch, tmp_path):
    """A library on the root filesystem is the same intent, expressed without
    a mount — but its PARENT still is not a root."""
    parent = tmp_path / "mnt"
    (parent / "media").mkdir(parents=True)
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(parent),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "absent"))
    monkeypatch.delenv(scope.BROWSE_ROOTS_VAR, raising=False)
    monkeypatch.setenv(scope.SCOPE_FLAG, "1")

    assert [str(root) for root in scope.browse_roots()] == [str(parent / "media")]
    assert not scope.permits(parent)


def test_configured_roots_replace_the_discovered_ones(monkeypatch, tmp_path):
    """An admin who names the roots has said what the boundary is; adding the
    discovered mounts to their answer would widen it behind their back."""
    parent = tmp_path / "mnt"
    (parent / "disk1").mkdir(parents=True)
    chosen = tmp_path / "srv" / "media"
    chosen.mkdir(parents=True)
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(parent),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "mounts"))
    (tmp_path / "mounts").write_text(f"/dev/sdb1 {parent / 'disk1'} ext4 rw 0 0\n")
    monkeypatch.setenv(scope.BROWSE_ROOTS_VAR, str(chosen))
    monkeypatch.setenv(scope.SCOPE_FLAG, "1")

    assert [str(root) for root in scope.browse_roots()] == [str(chosen)]
    assert scope.permits(chosen / "tv")
    assert not scope.permits(parent / "disk1")


def test_nothing_mounted_means_nothing_is_allowed(monkeypatch, tmp_path):
    """Fail closed. An empty root list used to be impossible because the
    parents were always roots; now it means "no library is mounted", and
    inventing one would be the opposite of what the flag is for."""
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(tmp_path / "absent"),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "absent-too"))
    monkeypatch.delenv(scope.BROWSE_ROOTS_VAR, raising=False)
    monkeypatch.setenv(scope.SCOPE_FLAG, "1")

    assert scope.browse_roots() == []
    assert not scope.permits(tmp_path)


def test_a_mounted_parent_is_a_root_because_it_was_mounted(monkeypatch, tmp_path):
    """The rule is "what you mounted", so mounting the whole parent as one
    volume makes it the root — that IS what was mounted. What must not happen
    is the parent becoming a root when nobody mounted it: the image used to
    declare VOLUME /media, so Docker created an anonymous volume there on
    every run and the kernel reported /media as a mountpoint whether or not
    the user had asked for anything."""
    parent = tmp_path / "media"
    (parent / "tv").mkdir(parents=True)
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(parent),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "mounts"))
    (tmp_path / "mounts").write_text(f"/dev/sdb1 {parent} ext4 rw 0 0\n")
    monkeypatch.delenv(scope.BROWSE_ROOTS_VAR, raising=False)
    monkeypatch.setenv(scope.SCOPE_FLAG, "1")

    assert [str(root) for root in scope.browse_roots()] == [str(parent)]
    assert scope.permits(parent / "tv" / "ep.mkv")


def test_the_image_does_not_declare_a_volume_for_the_media_parent():
    """Guards the Dockerfile change that makes the test above meaningful in
    the deployment that matters: a VOLUME on the parent reinstates it as a
    root for everyone, mounted or not."""
    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text()
    volume = next(line for line in dockerfile.splitlines()
                  if line.startswith("VOLUME"))
    assert "/media" not in volume, volume
    assert "/data" in volume


def test_discovered_roots_come_back_in_a_stable_order(monkeypatch, tmp_path):
    """The kernel's mount order is not stable across restarts, and the first
    root is the folder the browser opens on."""
    parent = tmp_path / "mnt"
    for name in ("zulu", "alpha", "mike"):
        (parent / name).mkdir(parents=True)
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(parent),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "mounts"))
    (tmp_path / "mounts").write_text(
        f"/dev/sdb1 {parent / 'zulu'} ext4 rw 0 0\n"
        f"/dev/sdc1 {parent / 'alpha'} ext4 rw 0 0\n")
    monkeypatch.delenv(scope.BROWSE_ROOTS_VAR, raising=False)

    assert [root.name for root in scope.browse_roots()] == ["alpha", "mike", "zulu"]


# ── M-2: the source check the CLI and the watch loop depend on ───────────

@pytest.mark.parametrize("action", ["COPY", "MOVE", "HARDLINK", "SYMLINK", "REFLINK"])
def test_the_renamer_refuses_a_source_outside_the_roots(library, monkeypatch, action):
    """The CLI and the watch loop call execute_rename directly — no request
    model in front — so this check in the renamer is their ONLY protection
    against pulling a file from outside the roots into the library. Deleting
    it left all 1413 tests passing (mutation testing, 2026-12-01) while a COPY
    then succeeded. Every action that reads a source is covered."""
    from app.core.renamer import RenameAction, execute_rename

    enable(monkeypatch)
    inside, outside = library
    destination = inside / "pulled-in.mkv"

    result = execute_rename(outside / "secret.mkv", destination, RenameAction[action])

    assert result.success is False
    assert "restricted to the configured roots" in (result.error or "")
    assert not destination.exists() and not destination.is_symlink()
    assert (outside / "secret.mkv").exists()      # a MOVE took nothing either


def test_the_renamer_still_allows_a_source_inside_the_roots(library, monkeypatch):
    """The guard for the guard: the same call with an in-root source works,
    so the refusal above is about the source, not the call."""
    from app.core.renamer import RenameAction, execute_rename

    enable(monkeypatch)
    inside, _ = library

    result = execute_rename(inside / "movie.mkv", inside / "copy.mkv", RenameAction.COPY)

    assert result.success is True
    assert (inside / "copy.mkv").exists()


# ── L-1: the folder that is checked is the folder that is written ────────

def _swap_after(monkeypatch, trigger, link, new_target):
    """Run the real scope check, then re-point `link` the moment the check
    for `trigger` has passed — the race L-1 is about, made deterministic."""
    from app.core import renamer as renamer_module

    real_require = renamer_module.require

    def racing_require(path, action):
        result = real_require(path, action)
        if Path(path) == trigger:
            link.unlink()
            link.symlink_to(new_target)
        return result

    monkeypatch.setattr(renamer_module, "require", racing_require)


@pytest.fixture
def in_root_link(library):
    """inside/shows -> inside/real-shows: a legitimate link inside the roots."""
    inside, outside = library
    real = inside / "real-shows"
    real.mkdir()
    link = inside / "shows"
    link.symlink_to(real)
    return inside, outside, real, link


def test_a_link_swapped_after_the_check_does_not_redirect_the_write(in_root_link, monkeypatch):
    """The check used to validate the resolved destination and then mkdir
    and write through the UNRESOLVED path, so re-pointing a link in it after
    the check sent the bytes outside the roots."""
    from app.core.renamer import RenameAction, execute_rename

    enable(monkeypatch)
    inside, outside, real, link = in_root_link
    destination = link / "ep.mkv"
    _swap_after(monkeypatch, destination.parent, link, outside)

    result = execute_rename(inside / "movie.mkv", destination, RenameAction.COPY)

    assert result.success is True
    assert (real / "ep.mkv").exists()               # the folder that was judged
    assert not (outside / "ep.mkv").exists()        # not where the swap pointed


def test_a_link_swapped_before_the_folder_check_is_refused(in_root_link, monkeypatch):
    """A swap earlier, between the destination check and the folder check,
    is caught by the folder check itself."""
    from app.core.renamer import RenameAction, execute_rename

    enable(monkeypatch)
    inside, outside, _, link = in_root_link
    destination = link / "ep.mkv"
    _swap_after(monkeypatch, destination, link, outside)

    result = execute_rename(inside / "movie.mkv", destination, RenameAction.COPY)

    assert result.success is False
    assert not (outside / "ep.mkv").exists()


def test_a_link_planted_while_folders_are_created_is_refused(library, monkeypatch):
    """mkdir(parents=True) follows a component that appeared as a link after
    the check; re-resolving the created folder notices."""
    from app.core import renamer as renamer_module
    from app.core.renamer import RenameAction, execute_rename

    inside, outside = library
    destination = inside / "new" / "sub" / "ep.mkv"
    real_require = renamer_module.require

    def plant_link(path, action):
        result = real_require(path, action)
        if Path(path) == destination.parent:
            (inside / "new").symlink_to(outside)
        return result

    monkeypatch.setattr(renamer_module, "require", plant_link)

    result = execute_rename(inside / "movie.mkv", destination, RenameAction.COPY)

    assert result.success is False
    assert "changed while it was being created" in result.error
    assert not (outside / "sub" / "ep.mkv").exists()


# ── CS-012: a sidecar outside the allowed roots is not read ───────────────

def show_layout(tmp_path):
    """An allowed season folder, with the show's tvshow.nfo one level above it."""
    show = tmp_path / "Severance (2022)"
    season = show / "Season 01"
    season.mkdir(parents=True)
    episode = season / "Severance - S01E01.mkv"
    episode.write_bytes(b"")
    (show / "tvshow.nfo").write_text(
        "<tvshow><uniqueid type='tmdb'>95396</uniqueid></tvshow>", encoding="utf-8")
    return season, episode


def scanned_ids(folder):
    import app.main as main
    files = main._scan_dir_sync(str(folder), True, {"seen": 0, "media": 0})["files"]
    return [entry["provider_ids"] for entry in files]


def test_a_show_nfo_above_the_allowed_root_is_not_read(tmp_path, monkeypatch):
    season, _ = show_layout(tmp_path)
    monkeypatch.setenv("CINESORT_BROWSE_ROOTS", str(season))
    enable(monkeypatch)

    assert scanned_ids(season) == [None]


def test_the_same_nfo_is_read_when_its_folder_is_allowed(tmp_path, monkeypatch):
    season, _ = show_layout(tmp_path)
    monkeypatch.setenv("CINESORT_BROWSE_ROOTS", str(tmp_path))
    enable(monkeypatch)

    assert scanned_ids(season) == [{"tmdb": 95396}]


def test_without_scoping_the_show_folder_is_read_as_the_writer_wrote_it(tmp_path, monkeypatch):
    season, _ = show_layout(tmp_path)
    disable(monkeypatch)

    assert scanned_ids(season) == [{"tmdb": 95396}]


# ── CS-018: the watch loop's own walk keeps every rule the scan has ──────

def survey(folder, recursive=True, include_extras=False, output_dir=""):
    state = {"seen": {}, "done": {}, "retry": {}, "nfo": {}}
    found = main._watch_survey_sync(str(folder), recursive, include_extras, output_dir, state)
    return [Path(walked).relative_to(Path(folder).resolve()).as_posix()
            for walked, _real, _fingerprint in found]


def media_tree(root):
    for relative in ("Show/Show.S01E01.mkv", "Show/Show.S01E02.mkv",
                     "Show/Extras/Making.Of.mkv", "Show/notes.txt",
                     "Heat.1995.mkv", "Heat.1995.sample.mkv"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    return root


def test_the_watch_walk_finds_what_the_scan_finds(tmp_path):
    root = media_tree(tmp_path / "watched")

    scanned = [Path(entry["path"]).relative_to(root).as_posix() for entry in
               main._scan_dir_sync(str(root), True, {"seen": 0, "media": 0})["files"]]

    assert survey(root) == scanned == [
        "Heat.1995.mkv", "Show/Show.S01E01.mkv", "Show/Show.S01E02.mkv"]


def test_the_watch_walk_keeps_the_extras_and_subfolder_options(tmp_path):
    root = media_tree(tmp_path / "watched")

    assert survey(root, recursive=False) == ["Heat.1995.mkv"]
    assert "Show/Extras/Making.Of.mkv" in survey(root, include_extras=True)
    assert "Heat.1995.sample.mkv" in survey(root, include_extras=True)


def test_a_destination_inside_the_watched_folder_is_not_even_entered(tmp_path, monkeypatch):
    """It used to be walked, detected and then filtered out, every poll."""
    root = media_tree(tmp_path / "watched")
    organized = root / "Organized"
    for number in range(50):
        path = organized / "Show" / f"Show - S01E{number:02d}.mkv"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    looked_at = []
    real = main.describe_path
    monkeypatch.setattr(main, "describe_path",
                        lambda path: looked_at.append(str(path)) or real(path))

    found = survey(root, output_dir=str(organized))

    assert found == ["Heat.1995.mkv", "Show/Show.S01E01.mkv", "Show/Show.S01E02.mkv"]
    assert not any("Organized" in path for path in looked_at)


def test_a_destination_elsewhere_or_the_folder_itself_prunes_nothing(tmp_path):
    root = media_tree(tmp_path / "watched")

    assert len(survey(root, output_dir=str(tmp_path / "library"))) == 3
    assert len(survey(root, output_dir=str(root))) == 3


def test_the_watch_walk_does_not_follow_a_linked_folder(tmp_path):
    root = media_tree(tmp_path / "watched")
    elsewhere = tmp_path / "elsewhere"
    (elsewhere).mkdir()
    (elsewhere / "Other.S01E01.mkv").write_bytes(b"x")
    (root / "Linked").symlink_to(elsewhere, target_is_directory=True)

    assert not any(path.startswith("Linked/") for path in survey(root))


def test_a_linked_file_is_watched_as_the_file_it_points_at(tmp_path):
    root = media_tree(tmp_path / "watched")
    target = tmp_path / "elsewhere" / "Ronin.1998.mkv"
    target.parent.mkdir()
    target.write_bytes(b"x")
    (root / "Ronin.1998.mkv").symlink_to(target)
    (root / "Broken.2001.mkv").symlink_to(tmp_path / "nowhere.mkv")
    state = {"seen": {}, "done": {}, "retry": {}, "nfo": {}}

    found = {Path(walked).name: real for walked, real, _fingerprint in
             main._watch_survey_sync(str(root), True, False, "", state)}

    assert found["Ronin.1998.mkv"] == str(target.resolve())
    assert "Broken.2001.mkv" not in found


def test_a_link_out_of_the_roots_is_left_out_of_a_watch_too(tmp_path, monkeypatch):
    root = media_tree(tmp_path / "watched")
    outside = tmp_path / "outside" / "Secret.2020.mkv"
    outside.parent.mkdir()
    outside.write_bytes(b"x")
    (root / "Secret.2020.mkv").symlink_to(outside)
    monkeypatch.setenv(scope.BROWSE_ROOTS_VAR, str(root))
    monkeypatch.setenv(scope.SCOPE_FLAG, "1")

    assert "Secret.2020.mkv" not in survey(root)
    assert "Heat.1995.mkv" in survey(root)

    monkeypatch.delenv(scope.SCOPE_FLAG)
    assert "Secret.2020.mkv" in survey(root)
