"""Quality upgrades that displace an existing file — the F22 seam.

This is the most destructive thing the app does: it puts a new file where one
the user already had is sitting. The whole feature rests on one invariant —
the old file is MOVED aside, never deleted — and on the failure paths keeping
that promise.
"""

import errno
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.renamer import (   # noqa: E402
    RenameAction, describe_path, execute_rename, park_existing, replacement_review,
)


@pytest.fixture
def upgrade(tmp_path):
    """A 2160p download and the 720p copy already in the library."""
    source = tmp_path / "in" / "Movie.2010.2160p.mkv"
    source.parent.mkdir()
    source.write_bytes(b"new 4k content")
    destination = tmp_path / "lib" / "Movie (2010).mkv"
    destination.parent.mkdir()
    destination.write_bytes(b"old 720p content")
    return source, destination


# ── the invariant ────────────────────────────────────────────────────────

def test_the_old_file_is_moved_aside_never_deleted(upgrade):
    source, destination = upgrade
    review = replacement_review(source, destination, RenameAction.MOVE)
    result = execute_rename(source, destination, RenameAction.MOVE, replace_existing=review)

    assert result.success
    assert destination.read_bytes() == b"new 4k content"
    assert result.parked is not None
    assert result.parked.read_bytes() == b"old 720p content"
    assert result.parked.parent == destination.parent
    assert ".replaced-" in result.parked.name
    assert result.parked.suffix == ".mkv"


def test_without_the_flag_nothing_is_touched(upgrade):
    """The default is still a refusal — an upgrade is opt-in per operation."""
    source, destination = upgrade
    result = execute_rename(source, destination, RenameAction.MOVE)

    assert result.success is False
    assert "already exists" in result.error
    assert destination.read_bytes() == b"old 720p content"
    assert source.exists()
    assert result.parked is None


def test_a_second_upgrade_in_the_same_second_does_not_clobber_the_first(tmp_path):
    destination = tmp_path / "Movie.mkv"
    destination.write_bytes(b"first")
    first = park_existing(destination)

    destination.write_bytes(b"second")
    second = park_existing(destination)

    assert first != second
    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"


# ── the failure paths keep the promise ───────────────────────────────────

def test_a_failed_upgrade_puts_the_original_back(upgrade, monkeypatch):
    """Better the old file back in place than an empty destination and a
    stamped orphan beside it."""
    source, destination = upgrade

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("app.core.renamer.shutil.move", boom)
    review = replacement_review(source, destination, RenameAction.MOVE)
    result = execute_rename(source, destination, RenameAction.MOVE, replace_existing=review)

    assert result.success is False
    assert destination.read_bytes() == b"old 720p content"
    assert not list(destination.parent.glob("*.replaced-*"))


def test_a_non_oserror_failure_also_restores(upgrade, monkeypatch):
    source, destination = upgrade
    monkeypatch.setattr("app.core.renamer.shutil.move",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))

    review = replacement_review(source, destination, RenameAction.MOVE)
    result = execute_rename(source, destination, RenameAction.MOVE, replace_existing=review)

    assert result.success is False
    assert destination.read_bytes() == b"old 720p content"
    assert not list(destination.parent.glob("*.replaced-*"))


def test_the_errno_message_still_survives_the_restore(upgrade, monkeypatch):
    """The restore must not shadow the friendly error: OSError has to reach its
    own handler, not a catch-all above it."""
    source, destination = upgrade
    monkeypatch.setattr("app.core.renamer.shutil.move",
                        lambda *a, **k: (_ for _ in ()).throw(OSError(28, "nope")))

    review = replacement_review(source, destination, RenameAction.MOVE)
    result = execute_rename(source, destination, RenameAction.MOVE, replace_existing=review)
    assert "No space left on the target device." == result.error


# ── unaffected paths ─────────────────────────────────────────────────────

def test_renaming_a_file_onto_itself_is_still_a_no_op(tmp_path):
    path = tmp_path / "Movie.mkv"
    path.write_bytes(b"same")
    result = execute_rename(path, path, RenameAction.MOVE, replace_existing=True)

    assert result.success and result.parked is None
    assert path.read_bytes() == b"same"


def test_a_free_destination_never_parks_anything(tmp_path):
    source = tmp_path / "a.mkv"
    source.write_bytes(b"x")
    result = execute_rename(source, tmp_path / "b.mkv", RenameAction.MOVE,
                            replace_existing=True)
    assert result.success and result.parked is None


@pytest.mark.parametrize("action", [RenameAction.COPY, RenameAction.HARDLINK])
def test_the_upgrade_works_for_copies_and_links_too(upgrade, action):
    source, destination = upgrade
    review = replacement_review(source, destination, action)
    result = execute_rename(source, destination, action, replace_existing=review)

    assert result.success
    assert destination.read_bytes() == b"new 4k content"
    assert result.parked.read_bytes() == b"old 720p content"
    assert source.exists()      # copy/link leave the source alone


# ── F10: copy-on-write reflink ───────────────────────────────────────────
#
# The point of this action is saving disk: "=always" must fail rather than
# silently fall back to a full byte copy, because a user who chose it to avoid
# duplicating 40 GB would otherwise spend it without being told.

def test_on_a_filesystem_without_reflinks_it_fails_actionably(tmp_path):
    """ext4/tmpfs — where most of these tests run, and where a NAS user on the
    wrong volume will land."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    result = execute_rename(source, tmp_path / "b.mkv", RenameAction.REFLINK)

    assert result.success is False
    assert "reflink" in result.error.lower()
    assert not (tmp_path / "b.mkv").exists()   # nothing half-created
    assert source.exists()


def test_the_error_names_what_to_use_instead(tmp_path):
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    error = execute_rename(source, tmp_path / "b.mkv", RenameAction.REFLINK).error
    assert "copy" in error.lower() and "move" in error.lower()


def test_it_never_silently_falls_back_to_a_full_copy(tmp_path, monkeypatch):
    """The guard that matters: `--reflink=always`, never `=auto`."""
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        class Result:
            returncode = 0
            stderr = ""
        return Result()

    monkeypatch.setattr("app.core.renamer.subprocess.run", fake_run)
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    execute_rename(source, tmp_path / "b.mkv", RenameAction.REFLINK)

    assert "--reflink=always" in seen["argv"]
    assert not any(a.startswith("--reflink=auto") for a in seen["argv"])
    # "--" before the operands: a filename beginning with "-" is a file, not a flag.
    assert seen["argv"].index("--") < seen["argv"].index(str(source))


def test_a_successful_clone_reports_success(tmp_path, monkeypatch):
    """The success path cannot be exercised for real here (no btrfs/XFS on this
    machine), so the wiring is verified against a stubbed clone."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    destination = tmp_path / "b.mkv"

    def fake_run(argv, **kwargs):
        Path(argv[-1]).write_bytes(Path(argv[-2]).read_bytes())
        class Result:
            returncode = 0
            stderr = ""
        return Result()

    monkeypatch.setattr("app.core.renamer.subprocess.run", fake_run)
    result = execute_rename(source, destination, RenameAction.REFLINK)

    assert result.success and result.error is None
    assert destination.read_bytes() == b"data"
    assert source.exists()          # a copy, not a move


def test_a_missing_cp_is_reported_not_a_traceback(tmp_path, monkeypatch):
    monkeypatch.setattr("app.core.renamer.shutil.which", lambda name: None)
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")

    result = execute_rename(source, tmp_path / "b.mkv", RenameAction.REFLINK)
    assert result.success is False
    assert "coreutils" in result.error


def test_a_hung_clone_does_not_wedge_the_batch(tmp_path, monkeypatch):
    import subprocess as sp

    def fake_run(argv, **kwargs):
        raise sp.TimeoutExpired(argv, kwargs.get("timeout", 60))

    monkeypatch.setattr("app.core.renamer.subprocess.run", fake_run)
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")

    result = execute_rename(source, tmp_path / "b.mkv", RenameAction.REFLINK)
    assert result.success is False
    assert "timed out" in result.error.lower()


def test_every_action_has_a_label(tmp_path):
    """The UI builds its dropdown from ACTION_LABELS; a new action missing one
    is how KEEPLINK stayed unreachable for months."""
    import app.main as main
    assert {a for a in RenameAction} == set(main.ACTION_LABELS)


def test_undo_of_a_reflink_removes_the_clone(tmp_path):
    """A reflink creates a new INDEPENDENT file, so undo deletes it — the same
    rule as copy, not the move rule that would restore an original."""
    from app.core.history import HistoryEntry, RenameHistory
    from app.core.renamer import describe_path

    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    clone = tmp_path / "b.mkv"
    clone.write_bytes(b"data")

    store = RenameHistory(tmp_path / "h.json")
    store.add_batch([HistoryEntry(id="r1", timestamp="t", action="reflink",
                                  original=str(source), destination=str(clone),
                                  success=True, batch_id="b1",
                                  source_identity=describe_path(source),
                                  identity=describe_path(clone))])
    outcomes = store.undo_batch("b1")

    assert outcomes[0]["success"] is True
    assert not clone.exists()
    assert source.exists()


# ── FIX-001: a no-op is not a success that undo can act on ───────────────

@pytest.mark.parametrize("action", [
    RenameAction.MOVE, RenameAction.COPY, RenameAction.HARDLINK,
    RenameAction.SYMLINK, RenameAction.KEEPLINK, RenameAction.REFLINK,
])
def test_a_same_path_action_reports_a_no_op(tmp_path, action):
    """Source == destination changes nothing on disk. Reporting a bare success
    tells history a destination was CREATED, and undoing a created copy means
    deleting it — which for a same-path copy is the user's only file."""
    target = tmp_path / "Movie (2010).mkv"
    target.write_bytes(b"the only copy")

    result = execute_rename(target, target, action)

    assert result.success is True
    assert result.noop is True
    assert result.identity is None      # nothing created, no deletion authority
    assert target.read_bytes() == b"the only copy"


def test_a_rename_to_the_same_name_reports_a_no_op(tmp_path):
    """The in-place branch has its own same-path case: os.rename(p, p) succeeds
    and does nothing."""
    target = tmp_path / "Movie (2010).mkv"
    target.write_bytes(b"data")

    result = execute_rename(target, target, RenameAction.RENAME)

    assert result.success and result.noop and result.identity is None
    assert target.exists()


def test_a_real_rename_still_happens_and_is_fingerprinted(tmp_path):
    source = tmp_path / "ugly.name.mkv"
    source.write_bytes(b"data")

    result = execute_rename(source, tmp_path / "Movie (2010).mkv", RenameAction.RENAME)

    assert result.success and not result.noop
    assert result.destination.name == "Movie (2010).mkv"
    assert result.identity["kind"] == "file"
    assert result.identity["size"] == 4


def test_a_copy_fingerprints_what_it_created(tmp_path):
    """The identity undo later checks is the DESTINATION's, taken after the
    copy — not the source's."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    destination = tmp_path / "out" / "b.mkv"

    result = execute_rename(source, destination, RenameAction.COPY)

    assert result.identity == describe_path(destination)
    assert result.identity["inode"] != describe_path(source)["inode"]


def test_a_symlink_is_fingerprinted_as_the_link_not_its_target(tmp_path):
    """lstat, not stat: a link that is later retargeted must read as changed."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"much longer than the link target")
    link = tmp_path / "b.mkv"

    result = execute_rename(source, link, RenameAction.SYMLINK)

    assert result.identity["kind"] == "symlink"
    assert result.identity["size"] != 32


# ── FIX-002: the collision check has to be the write itself ──────────────

def competitor(monkeypatch, destination: Path, content: bytes = b"another writer"):
    """Make the destination appear in the gap the old code left open: between
    deciding it was free and writing to it. Patching claim_path puts the
    creation at the last possible instant before the commit."""
    import app.core.renamer as module
    real_claim = module.claim_path

    def claim_after_a_competitor(path: Path) -> None:
        if path == destination:
            path.write_bytes(content)
        real_claim(path)

    monkeypatch.setattr(module, "claim_path", claim_after_a_competitor)


@pytest.mark.parametrize("action", [
    RenameAction.MOVE, RenameAction.COPY, RenameAction.RENAME,
])
def test_a_destination_that_appears_before_the_write_is_not_overwritten(
        tmp_path, monkeypatch, action):
    """The reproduction the audit recorded as R03: exists() ran, said free, and
    os.rename/shutil.move happily replaced what turned up in between."""
    source = tmp_path / "Movie.2010.1080p.mkv"
    source.write_bytes(b"incoming")
    destination = tmp_path / "Movie (2010).mkv"
    competitor(monkeypatch, destination)

    result = execute_rename(source, destination, action)

    assert result.success is False
    assert "while this operation was running" in result.error
    assert destination.read_bytes() == b"another writer"
    assert source.read_bytes() == b"incoming"          # nothing was consumed


def test_a_competing_writer_cannot_take_a_reserved_destination(tmp_path, monkeypatch):
    """The other half of the race: when CineSort gets there first, the other
    writer's own exclusive create is the one that fails. Neither file is lost
    whichever order they arrive in."""
    import app.core.renamer as module
    source = tmp_path / "a.mkv"
    source.write_bytes(b"incoming")
    destination = tmp_path / "b.mkv"
    outcomes = []
    real_move = module.shutil.move

    def move_while_someone_else_tries(src, dst, *args, **kwargs):
        try:
            module.claim_path(Path(dst))
            outcomes.append("competitor won")
        except FileExistsError:
            outcomes.append("competitor refused")
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr(module.shutil, "move", move_while_someone_else_tries)
    result = execute_rename(source, destination, RenameAction.MOVE)

    assert outcomes == ["competitor refused"]
    assert result.success and destination.read_bytes() == b"incoming"


def test_a_copy_refuses_a_dangling_link_instead_of_writing_through_it(tmp_path):
    """R04. exists() follows links, so a broken link read as free and the copy
    created whatever it pointed at — outside the destination folder."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"source bytes")
    elsewhere = tmp_path / "elsewhere" / "victim.txt"
    elsewhere.parent.mkdir()
    link = tmp_path / "b.mkv"
    link.symlink_to(elsewhere)

    result = execute_rename(source, link, RenameAction.COPY)

    assert result.success is False
    assert "symbolic link" in result.error
    assert not elsewhere.exists()
    assert link.is_symlink()


def test_a_copy_leaves_a_live_link_and_its_target_alone(tmp_path):
    source = tmp_path / "a.mkv"
    source.write_bytes(b"source bytes")
    target = tmp_path / "curated.mkv"
    target.write_bytes(b"curated")
    link = tmp_path / "b.mkv"
    link.symlink_to(target)

    result = execute_rename(source, link, RenameAction.COPY)

    assert result.success is False
    assert target.read_bytes() == b"curated"
    assert link.is_symlink()


def test_a_folder_at_the_destination_is_a_conflict_even_with_replace_consent(tmp_path):
    """Replace consent covers a file the user can see in the conflict dialog,
    not a directory of theirs that the dialog never described."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"incoming")
    destination = tmp_path / "b.mkv"
    destination.mkdir()
    (destination / "keep.txt").write_text("user data")

    review = replacement_review(source, destination, RenameAction.MOVE)
    result = execute_rename(source, destination, RenameAction.MOVE, replace_existing=review)

    assert result.success is False
    assert "folder already exists" in result.error
    assert result.parked is None
    assert (destination / "keep.txt").read_text() == "user data"
    assert source.exists()


def test_a_hardlink_that_already_exists_is_a_no_op(tmp_path):
    """Same inode, different name: the link this action would create is there.
    A collision would be wrong, and a plain success would let undo delete a
    link CineSort never made."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    link = tmp_path / "b.mkv"
    os.link(source, link)

    result = execute_rename(source, link, RenameAction.HARDLINK)

    assert result.success and result.noop and result.identity is None
    assert link.stat().st_ino == source.stat().st_ino


def test_a_copy_onto_a_hardlink_of_the_source_says_so(tmp_path):
    """Not "destination already exists" — the destination IS the source, and
    copying a file over itself is the one case that destroys the data."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    link = tmp_path / "b.mkv"
    os.link(source, link)

    result = execute_rename(source, link, RenameAction.COPY)

    assert result.success is False
    assert "same file as the source under another name" in result.error
    assert link.read_bytes() == b"data"


def test_parking_reserves_its_name_rather_than_testing_it(tmp_path, monkeypatch):
    """Two upgrades in the same second: the first parked name was tested with
    exists() and then handed to os.replace, so a second parker was erased."""
    import app.core.renamer as module
    destination = tmp_path / "Movie (2010).mkv"
    destination.write_bytes(b"curated 720p")
    real_claim = module.claim_path
    first = []

    def claim_after_a_competitor(path: Path) -> None:
        if ".replaced-" in path.name and not first:
            first.append(path)
            path.write_bytes(b"another upgrade parked here")
        real_claim(path)

    monkeypatch.setattr(module, "claim_path", claim_after_a_competitor)
    parked = park_existing(destination)

    assert parked != first[0]
    assert parked.name.endswith("-2.mkv")
    assert first[0].read_bytes() == b"another upgrade parked here"
    assert parked.read_bytes() == b"curated 720p"


def test_three_sources_aiming_at_one_destination_keep_all_three(tmp_path):
    """The batch case: only the first may land, and the other two have to stay
    where they are rather than overwrite it or each other."""
    destination = tmp_path / "Movie (2010).mkv"
    sources = []
    for index in range(3):
        source = tmp_path / f"in{index}.mkv"
        source.write_bytes(f"candidate {index}".encode())
        sources.append(source)

    results = [execute_rename(s, destination, RenameAction.COPY) for s in sources]

    assert [r.success for r in results] == [True, False, False]
    assert destination.read_bytes() == b"candidate 0"
    assert all(s.exists() for s in sources)


def test_a_failed_upgrade_puts_the_replaced_file_back(tmp_path, monkeypatch):
    """The half-written bytes now land in a staged file this operation owns, so
    the destination is still free and the file the upgrade displaced goes back
    where the user left it (FIX-014; before, the partial occupied the final
    name, the restore could not clobber it, and the old file stayed parked)."""
    import app.core.renamer as module
    source = tmp_path / "in" / "Movie.2010.2160p.mkv"
    source.parent.mkdir()
    source.write_bytes(b"new 4k")
    destination = tmp_path / "Movie (2010).mkv"
    destination.write_bytes(b"old 720p")

    def move_that_dies_halfway(src, dst, *args, **kwargs):
        Path(dst).write_bytes(b"half a file")
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(module.shutil, "move", move_that_dies_halfway)
    review = replacement_review(source, destination, RenameAction.MOVE)
    result = execute_rename(source, destination, RenameAction.MOVE, replace_existing=review)

    assert result.success is False
    assert "No space left" in result.error
    assert destination.read_bytes() == b"old 720p"      # restored, not partial
    assert list(tmp_path.glob("*.replaced-*")) == []    # nothing stranded
    assert list(tmp_path.glob(f"{module.STAGING_PREFIX}*")) == []


def test_a_restore_onto_an_occupied_destination_says_where_the_file_is(tmp_path):
    """The note itself: when the destination is NOT free — another writer won
    the name while the failed operation was unwinding — the replaced file stays
    parked rather than being forced back over somebody else's file."""
    from app.core.renamer import _restore_parked
    destination = tmp_path / "Movie (2010).mkv"
    destination.write_bytes(b"somebody else's file")
    parked = tmp_path / "Movie (2010).replaced-20260101-000000.mkv"
    parked.write_bytes(b"old 720p")

    note = _restore_parked(parked, destination)

    assert str(parked) in note
    assert destination.read_bytes() == b"somebody else's file"
    assert parked.read_bytes() == b"old 720p"


def test_a_rename_reports_what_is_in_the_way(tmp_path):
    source = tmp_path / "ugly.name.mkv"
    source.write_bytes(b"data")
    occupied = tmp_path / "Movie (2010).mkv"
    occupied.write_bytes(b"theirs")

    result = execute_rename(source, occupied, RenameAction.RENAME)

    assert result.success is False
    assert "already exists" in result.error
    assert occupied.read_bytes() == b"theirs"


def test_a_reservation_is_given_back_when_the_write_fails(tmp_path, monkeypatch):
    """A failed copy must not leave an empty file where the user expects
    media — the next scan would list it as a real one."""
    import app.core.renamer as module
    source = tmp_path / "a.mkv"
    source.write_bytes(b"data")
    destination = tmp_path / "out" / "b.mkv"

    def copy_that_fails(*args, **kwargs):
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(module.shutil, "copy2", copy_that_fails)
    result = execute_rename(source, destination, RenameAction.COPY)

    assert result.success is False
    assert not destination.exists()


def test_a_failed_park_leaves_no_empty_file_behind(tmp_path, monkeypatch):
    """The parked name is reserved before the move aside, so a failure there
    must give the reservation back — an empty `.replaced-` file looks like a
    backup that isn't one."""
    import app.core.renamer as module
    destination = tmp_path / "Movie (2010).mkv"
    destination.write_bytes(b"curated")

    def replace_that_fails(*args, **kwargs):
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(module.os, "replace", replace_that_fails)

    with pytest.raises(OSError):
        park_existing(destination)

    assert not list(tmp_path.glob("*.replaced-*"))
    assert destination.read_bytes() == b"curated"


# ── FIX-014: a partial write is never presented as finished media ────────
#
# A copy that writes straight to the final name leaves incomplete bytes under
# the name the user reads as a finished file, and nothing can clean them up
# afterwards — by then they are indistinguishable from another writer's file.
# Content is therefore built in a staged file this operation owns, then
# committed with a rename into the reserved final name.

import shutil   # noqa: E402

from app.core.renamer import STAGING_PREFIX, _staged_write   # noqa: E402

PARTIAL_BYTES = b"half a file"
COMPLETE_BYTES = b"COMPLETE-MOVIE-DATA"


def staged_files(folder):
    return list(folder.glob(f"{STAGING_PREFIX}*"))


@pytest.fixture
def movie(tmp_path):
    """A source, an empty destination folder, and the path between them."""
    source = tmp_path / "in" / "Movie.2010.2160p.mkv"
    source.parent.mkdir()
    source.write_bytes(COMPLETE_BYTES)
    out = tmp_path / "out"
    out.mkdir()
    return source, out / "Movie (2010).mkv"


def out_of_space_after_writing(destination_bytes=PARTIAL_BYTES):
    def fail(src, dst, *args, **kwargs):
        Path(dst).write_bytes(destination_bytes)
        raise OSError(errno.ENOSPC, "No space left on device")
    return fail


@pytest.mark.parametrize("action, patched", [
    (RenameAction.COPY, "copy2"),
    (RenameAction.MOVE, "move"),
])
def test_running_out_of_space_leaves_no_file_at_the_final_name(movie, monkeypatch,
                                                               action, patched):
    """R05: the failure was reported, and a 7-byte file sat at the destination
    under the finished name."""
    import app.core.renamer as module
    source, destination = movie
    monkeypatch.setattr(module.shutil, patched, out_of_space_after_writing())

    result = execute_rename(source, destination, action)

    assert result.success is False
    assert "No space left" in result.error
    assert not destination.exists()
    assert staged_files(destination.parent) == []
    assert result.retained_path is None and result.failure_phase is None
    assert source.read_bytes() == COMPLETE_BYTES       # original intact


def test_a_failed_reflink_leaves_no_file_at_the_final_name(movie, monkeypatch):
    """Same guarantee for the clone path, which also wrote to the final name."""
    import app.core.renamer as module
    source, destination = movie

    def half_a_clone(src, dst):
        Path(dst).write_bytes(PARTIAL_BYTES)
        raise OSError(errno.EOPNOTSUPP, "reflink not supported here")

    monkeypatch.setattr(module, "_reflink_copy", half_a_clone)
    result = execute_rename(source, destination, RenameAction.REFLINK)

    assert result.success is False
    assert not destination.exists()
    assert staged_files(destination.parent) == []
    assert result.retained_path is None and result.failure_phase is None


def test_a_reflink_gets_a_free_name_to_clone_into(movie, monkeypatch):
    """`cp --reflink=always` creates the clone itself, so the staged file must
    be out of its way — otherwise every reflink on a supporting filesystem
    would be a clone into an existing file."""
    import app.core.renamer as module
    source, destination = movie
    seen = {}

    def record_and_clone(src, dst):
        seen["existed"] = Path(dst).exists()
        Path(dst).write_bytes(COMPLETE_BYTES)

    monkeypatch.setattr(module, "_reflink_copy", record_and_clone)
    result = execute_rename(source, destination, RenameAction.REFLINK)

    assert result.success is True
    assert seen["existed"] is False
    assert destination.read_bytes() == COMPLETE_BYTES


def test_a_cross_device_move_keeps_the_source_until_the_copy_lands(movie, monkeypatch):
    """shutil.move falls back to copy-then-delete across filesystems. The copy
    now lands in the staged file, so a failure cannot leave the user with a
    partial destination and no source."""
    import app.core.renamer as module
    source, destination = movie
    monkeypatch.setattr(module.shutil, "move", out_of_space_after_writing())

    result = execute_rename(source, destination, RenameAction.MOVE)

    assert result.success is False
    assert source.read_bytes() == COMPLETE_BYTES
    assert not destination.exists()


def test_a_commit_that_fails_says_where_the_complete_file_is(tmp_path):
    """The one case where the staged file must survive: the content is whole
    and the source may already be gone, so deleting it would destroy the only
    copy. The error has to name it."""
    destination = tmp_path / "Movie (2010).mkv"

    def write_then_block_the_commit(staged):
        staged.write_bytes(COMPLETE_BYTES)
        destination.mkdir()        # a directory cannot be replaced by a file

    with pytest.raises(OSError) as raised:
        _staged_write(destination, write_then_block_the_commit)

    leftover = staged_files(tmp_path)
    assert len(leftover) == 1
    assert leftover[0].read_bytes() == COMPLETE_BYTES
    assert str(leftover[0]) in str(raised.value)
    assert "finish" in str(raised.value)


def test_a_staged_write_that_succeeds_leaves_only_the_destination(tmp_path):
    destination = tmp_path / "Movie (2010).mkv"

    _staged_write(destination, lambda staged: staged.write_bytes(COMPLETE_BYTES))

    assert destination.read_bytes() == COMPLETE_BYTES
    assert staged_files(tmp_path) == []


def test_the_final_name_is_held_while_the_staged_copy_runs(movie):
    """Staging must not reopen the race the reservation closed: the final name
    is claimed before the first byte and is still unavailable to anyone else
    while the copy is in flight."""
    source, destination = movie
    witness = {}

    def copy_and_look(staged):
        from app.core.renamer import claim_path
        shutil.copy2(source, staged)
        try:
            claim_path(destination)
            witness["free"] = True
        except FileExistsError:
            witness["free"] = False

    from app.core.renamer import commit_to
    commit_to(destination, lambda: _staged_write(destination, copy_and_look))

    assert witness["free"] is False
    assert destination.read_bytes() == COMPLETE_BYTES


# ── FIX-014: Move + Keep Link is two steps, and says so ──────────────────

def refuse_symlinks(monkeypatch, module):
    def refuse(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")
    monkeypatch.setattr(module.os, "symlink", refuse)


def test_a_keeplink_whose_symlink_fails_is_not_a_clean_success(movie, monkeypatch):
    """R06: success=true, the file moved, and the link the action exists to
    leave behind was never created — nothing said so."""
    import app.core.renamer as module
    source, destination = movie
    refuse_symlinks(monkeypatch, module)

    result = execute_rename(source, destination, RenameAction.KEEPLINK)

    # The move happened and must stay undoable, so this is not a failure…
    assert result.success is True
    assert destination.read_bytes() == COMPLETE_BYTES
    assert not source.exists()
    # …but it is not clean either, and the sentence says what is missing and
    # what to do about it.
    assert result.partial
    assert str(destination) in result.partial and str(source) in result.partial
    assert "Move instead" in result.partial


def test_a_keeplink_that_works_reports_no_partial(movie):
    source, destination = movie

    result = execute_rename(source, destination, RenameAction.KEEPLINK)

    assert result.success is True and result.partial is None
    assert source.is_symlink() and source.resolve() == destination.resolve()


@pytest.mark.parametrize("action", [RenameAction.MOVE, RenameAction.COPY])
def test_an_ordinary_action_never_reports_a_partial(movie, action):
    source, destination = movie
    assert execute_rename(source, destination, action).partial is None


def test_an_unsupported_hardlink_is_still_an_actionable_failure(movie, monkeypatch):
    """The errno chain that explains which filesystems support what must keep
    working: a link failure is a refusal, not a partial outcome."""
    import app.core.renamer as module

    def refuse(*args, **kwargs):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(module.os, "link", refuse)
    source, destination = movie
    result = execute_rename(source, destination, RenameAction.HARDLINK)

    assert result.success is False and result.partial is None
    assert "different filesystems" in result.error
    assert source.read_bytes() == COMPLETE_BYTES


def test_replace_rechecks_after_reserving_parking_name(upgrade, monkeypatch):
    from app.core import renamer

    source, destination = upgrade
    review = replacement_review(source, destination, RenameAction.MOVE)
    claim = renamer.claim_path

    def change_during_claim(path):
        claim(path)
        destination.write_bytes(b"new occupant")

    monkeypatch.setattr(renamer, "claim_path", change_during_claim)
    result = execute_rename(source, destination, RenameAction.MOVE, replace_existing=review)
    assert not result.success and source.exists()
    assert destination.read_bytes() == b"new occupant"
    assert not list(destination.parent.glob("*.replaced-*"))


def test_copy_review_tracks_incoming_link_target(upgrade):
    source, destination = upgrade
    link = source.with_name("linked.mkv")
    link.symlink_to(source)
    review = replacement_review(link, destination, RenameAction.COPY)
    assert review
    source.write_bytes(b"changed content")
    result = execute_rename(link, destination, RenameAction.COPY, replace_existing=review)
    assert not result.success
    assert destination.read_bytes() == b"old 720p content"
    assert not list(destination.parent.glob("*.replaced-*"))


@pytest.mark.parametrize("action", [RenameAction.MOVE, RenameAction.KEEPLINK])
@pytest.mark.parametrize("code", [errno.EACCES, errno.ENOSPC])
def test_final_commit_failure_names_complete_file(movie, monkeypatch, action, code):
    source, destination = movie
    replace = os.replace

    def deny(staged, target):
        if Path(target) == destination:
            raise OSError(code, os.strerror(code))
        replace(staged, target)

    monkeypatch.setattr(os, "replace", deny)
    result = execute_rename(source, destination, action)
    assert not result.success and not result.partial
    assert result.failure_phase == "commit"
    assert result.retained_path.read_bytes() == COMPLETE_BYTES
    assert str(result.retained_path) in result.error
    assert not source.exists() and not destination.exists()


@pytest.mark.parametrize("stem", ["x" * 251, "猫" * 83 + "ab"])
@pytest.mark.parametrize("action", [RenameAction.COPY, RenameAction.MOVE])
def test_full_length_name_survives_staging_and_upgrade(tmp_path, stem, action):
    from app.core.history import RenameHistory
    import app.main as main

    source = tmp_path / "input.mkv"
    target = tmp_path / (stem + ".mkv")
    source.write_bytes(b"new")
    assert len(target.name.encode()) == 255
    assert execute_rename(source, target, RenameAction.TEST).success
    target.write_bytes(b"old")
    store = RenameHistory(tmp_path / "history.json")
    results, _ = main._rename_sync(
        [{"original": str(source), "new_path": str(target), "replace_existing": True,
          "replacement_review": replacement_review(source, target, action)}],
        action, "upgrade", {"current": 0, "total": 1, "file": ""}, store=store)
    assert results[0]["success"], results
    assert target.read_bytes() == b"new"
    [parked] = tmp_path.glob("*.replaced-*.mkv")
    assert len(parked.name.encode()) <= 255 and parked.read_bytes() == b"old"
    assert all(row["success"] for row in store.undo_batch("upgrade"))
    assert target.read_bytes() == b"old" and source.read_bytes() == b"new"
    assert not parked.exists() and not list(tmp_path.glob(STAGING_PREFIX + "*"))


def test_invalid_component_refused_before_mkdir_or_dry_run(tmp_path):
    source = tmp_path / "source.mkv"
    source.write_bytes(b"new")
    target = tmp_path / "unused" / ("猫" * 84 + ".mkv")
    for action in (RenameAction.TEST, RenameAction.MOVE):
        result = execute_rename(source, target, action)
        assert not result.success and "255" in result.error
    assert not target.parent.exists() and source.read_bytes() == b"new"
