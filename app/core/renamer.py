"""
File rename actions: move, copy, reflink, hard link, symlink, move-plus-link,
in-place rename and dry run. Each one either completes or says exactly what
it left on disk.
"""

import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from contextlib import nullcontext
from datetime import datetime
from enum import Enum
from pathlib import Path
from dataclasses import dataclass
from typing import Callable, Optional

from app.core.formatter import validate_components, with_marker
from app.core.scope import canonical, require


class RenameAction(str, Enum):
    RENAME = "rename"    # in-place: atomic kernel rename, same directory, no folder creation
    MOVE = "move"
    COPY = "copy"
    # Copy-on-write clone: instant and free on btrfs/XFS-reflink/ZFS/APFS, and
    # unlike a hard link the two files are INDEPENDENT — editing one does not
    # change the other. The "keep seeding the original, organize a copy"
    # workflow at zero disk cost.
    REFLINK = "reflink"
    HARDLINK = "hardlink"
    SYMLINK = "symlink"
    KEEPLINK = "keeplink"  # move + leave symlink at original
    TEST = "test"  # dry run


@dataclass
class RenameResult:
    original: Path
    destination: Path
    action: RenameAction
    success: bool
    error: Optional[str] = None
    # Where the previous occupant of `destination` was moved to, when this
    # rename replaced one. Never a deletion — see park_existing.
    parked: Optional[Path] = None
    # Source and destination resolved to the same object, so nothing happened.
    # Success alone would hand undo a file to delete — and for a copy or a link
    # that file is the user's ONLY copy. See describe_path.
    noop: bool = False
    # What `destination` was the instant after the operation finished. Undo
    # compares it before deleting anything; see history.RenameHistory.
    identity: Optional[dict] = None
    # Set when the action did part of what it promised and the rest cannot be
    # done: the content is where it should be, something else is missing, and
    # the sentence says what and how to finish it. Success stays True because
    # the file DID move — undo must still be able to put it back — but a
    # caller counting outcomes must not report this as a clean one.
    partial: Optional[str] = None
    source_identity: Optional[dict] = None
    retained_path: Optional[Path] = None
    failure_phase: Optional[str] = None


def describe_path(path: Path) -> Optional[dict]:
    """Fingerprint `path` as it is right now, or None when it is absent.

    lstat, not stat: a symlink's identity is the link itself, not whatever it
    currently points at. Inode and device pin the object on a local
    filesystem; size and mtime catch the replacement a network filesystem
    that recycles or renumbers inodes would otherwise hide.
    """
    try:
        st = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        kind = "symlink"
    elif stat.S_ISDIR(st.st_mode):
        kind = "dir"
    else:
        kind = "file" if stat.S_ISREG(st.st_mode) else "special"
    return {
        "kind": kind,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "inode": st.st_ino,
        "device": st.st_dev,
    }


@dataclass(frozen=True)
class Occupancy:
    noop: bool = False
    review: Optional[str] = None


def occupied_destination(source: Path, destination: Path, action: RenameAction) -> Occupancy:
    """Decide whether an occupied effective path is a no-op, replaceable or blocked."""
    incoming = describe_path(source)
    existing = describe_path(destination)
    if not incoming or not existing or existing["kind"] in ("dir", "special"):
        return Occupancy()
    try:
        paths = [str(p.parent.resolve() / p.name) for p in (source, destination)]
        if paths[0] == paths[1]:
            return Occupancy(noop=True)
        # Never follow a final destination link, even one back to the source.
        if existing["kind"] == "symlink" or action == RenameAction.RENAME:
            return Occupancy()
        if _same_object(incoming, existing):
            return Occupancy(noop=action == RenameAction.HARDLINK)
        if incoming["kind"] == "symlink":
            target = source.resolve(strict=True)
            if str(target) == paths[1]:
                return Occupancy(noop=True)
            incoming["target"] = describe_path(target)
            if not incoming["target"] or _same_object(incoming["target"], existing):
                return Occupancy()
            paths.append(str(target))
    except (OSError, RuntimeError):
        return Occupancy()
    # Preserve 64-bit stat fields without sending them through JS numbers.
    snapshot = json.dumps([paths, action, incoming, existing], sort_keys=True)
    return Occupancy(review=hashlib.sha256(snapshot.encode()).hexdigest())


def replacement_review(source: Path, destination: Path, action: RenameAction) -> Optional[str]:
    return occupied_destination(source, destination, action).review


def claim_path(path: Path) -> None:
    """Reserve `path` for this operation, or raise FileExistsError.

    This single syscall IS the collision check. Testing exists() and then
    writing leaves a window in between, and the window is where the other
    writer lands — a second CineSort tab, a watch run, Sonarr, rsync. O_EXCL
    either creates the name or fails, with nothing in between.

    It also settles three cases exists() gets wrong, because POSIX requires
    O_CREAT|O_EXCL to fail on a symlink *regardless of where it points*:

      * a dangling link at the destination is a conflict, not a redirect that
        quietly creates whatever it aims at,
      * a live link is a conflict rather than a write through it,
      * an existing directory is a conflict rather than a move target.
    """
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))


def release_claim(path: Path) -> None:
    """Drop a reservation whose operation never wrote into it.

    Only an empty regular file is removed: once bytes are there, the file is a
    partial result and evidence of what happened, not litter to tidy away.
    Best-effort — the caller is already reporting the real failure.
    """
    identity = describe_path(path)
    if not identity or identity["kind"] != "file" or identity["size"] != 0:
        return
    try:
        path.unlink()
    except OSError:
        pass


def commit_to(destination: Path, write) -> None:
    """Run `write` with `destination` reserved, or raise FileExistsError.

    The no-clobber commit primitive every action goes through: the name is
    held before the first byte, so the write can only ever land on this
    operation's own placeholder. A failed write gives the reservation back
    instead of leaving an empty file where the user expects media.
    """
    claim_path(destination)
    try:
        write()
    except BaseException:
        release_claim(destination)
        raise


# A staged file is this operation's private workspace in the destination
# directory: same filesystem, so the commit is a rename and never a second
# copy. The prefix makes an abandoned one recognisable to a human.
STAGING_PREFIX = ".cinesort-partial-"


class StageCommitError(OSError):
    """The write completed, but the final name could not be installed."""

    def __init__(self, cause: OSError, staged: Path):
        self.retained_path = staged
        super().__init__(cause.errno, f"{cause.strerror or cause}. The complete file is at "
                         f"{staged}. Check both paths before moving it to finish.")


def _staged_write(destination: Path, write) -> None:
    """Build `destination`'s content in a file this operation owns, then commit.

    Writing straight to the final name leaves incomplete content under the
    name the user reads as finished media when the write fails — and by then
    nothing can distinguish those bytes from another writer's file, so they
    cannot be cleaned up either. A staged file is unambiguously ours: it can
    be deleted on failure, and `os.replace` into the reserved final name is
    atomic within one directory.

    `write(staged)` receives the staged path. It may replace that file (a
    clone needs a name, not a file), as long as the content ends up there.
    """
    handle, name = tempfile.mkstemp(
        prefix=STAGING_PREFIX, dir=destination.parent)
    os.close(handle)
    staged = Path(name)
    try:
        write(staged)
    except BaseException:
        # Ours, created moments ago under a unique name: deleting it can
        # destroy nothing but this operation's own partial output.
        staged.unlink(missing_ok=True)
        raise
    try:
        os.replace(staged, destination)
    except OSError as exc:
        # The content is complete and the source may already be gone (a
        # cross-device move deletes it once the copy lands), so the staged
        # file is the only copy — it stays, and the error says where it is.
        raise StageCommitError(exc, staged) from exc


def _same_object(first: Optional[dict], second: Optional[dict]) -> bool:
    """Are these two fingerprints the same file on disk?

    Device plus inode, so a hard link and a case-only spelling of one name are
    both recognised as the file they really are.
    """
    if not first or not second:
        return False
    return (first["device"], first["inode"]) == (second["device"], second["inode"])


# A parked name carries a timestamp to the second, so collisions need a
# counter. The bound only exists so a directory that somehow refuses every
# name fails instead of spinning.
MAX_PARK_ATTEMPTS = 100


def validate_destination(path: Path, replacing=False) -> None:
    validate_components(path)
    if replacing:
        # Reserve the longest possible timestamp and retry counter.
        with_marker(path, f".replaced-00000000-000000-{MAX_PARK_ATTEMPTS}")


def park_existing(destination: Path, *, reviewed: Optional[Callable[[], bool]] = None,
                  record_move=None) -> Path:
    """Move whatever occupies `destination` aside and return where it went.

    A quality upgrade has to free the destination, and the only acceptable way
    to do that is to MOVE the old file, never to delete it: the user is one
    click from replacing a file they may have curated, and "undo" has to mean
    something. os.replace within the same directory is atomic, so there is no
    window where the old file exists under neither name.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    # A second replacement within the same second would collide — count up
    # rather than clobber the first one. Each free candidate is reserved.
    # The gap between "does this name exist?" and os.replace is long
    # enough for a concurrent upgrade to park its own file there and have it
    # overwritten a moment later.
    for counter in range(1, MAX_PARK_ATTEMPTS + 1):
        suffix = "" if counter == 1 else f"-{counter}"
        parked = with_marker(destination, f".replaced-{stamp}{suffix}")
        if describe_path(parked) is not None:
            continue
        collision = False
        try:
            with record_move(destination, parked, "park") if record_move else nullcontext():
                try:
                    claim_path(parked)
                except FileExistsError:
                    collision = True
                    raise
                try:
                    if reviewed is not None and not reviewed():
                        raise FileExistsError(errno.EEXIST, "Destination changed. Review Replace again.")
                    os.replace(destination, parked)
                except OSError:
                    release_claim(parked)
                    raise
        except FileExistsError:
            if collision:
                continue
            raise
        return parked
    raise OSError(errno.EEXIST,
                  f"Could not reserve a name to move {destination.name} aside "
                  f"after {MAX_PARK_ATTEMPTS} attempts")


def _restore_parked(parked: Optional[Path], destination: Path, record_move=None) -> Optional[str]:
    """Undo a park after the rename that displaced the file failed.

    A failed upgrade must not leave the user with neither file where they left
    it: better the old file back in place than an empty destination and a
    stamped orphan beside it.

    The restore is itself a no-clobber write — the destination may now hold a
    partial copy from the failed operation, or a file another writer won the
    race for, and neither may be overwritten to tidy up. When the old file
    therefore has to stay where it is, this returns a sentence naming it, so
    the error the caller reports says where to find it.
    """
    if parked is None:
        return None
    try:
        with record_move(parked, destination, "restore") if record_move else nullcontext():
            commit_to(destination, lambda: os.replace(parked, destination))
        return None
    except OSError:
        return (f" The file that was replaced could not be put back and is at "
                f"{parked} — the destination is no longer free.")


def _collision_error(source: Path, destination: Path, occupant: dict) -> str:
    """Why this destination cannot be used, in terms of what is actually there.

    "Destination already exists" is true of a file, a folder full of someone's
    data and a broken link alike, and the three need different answers from
    the user.
    """
    if occupant["kind"] == "dir":
        return (f"A folder already exists at {destination} — CineSort will not "
                f"move a folder aside. Rename or remove it first.")
    if _same_object(occupant, describe_path(source)):
        return (f"{destination.name} is the same file as the source under another "
                f"name (a hard link, or a case-only difference on a "
                f"case-insensitive filesystem).")
    if occupant["kind"] == "symlink":
        return (f"A symbolic link already exists at {destination} — writing "
                f"through it would change whatever it points at.")
    return f"Destination already exists: {destination}"


def _dry_run(source: Path, destination: Path, replace_existing: Optional[str]) -> RenameResult:
    """What a move or copy to `destination` would do, without doing it.

    A dry run used to report success before any check ran, so it promised
    that a rename onto an occupied destination would work and the real COPY
    then refused it. These are the same deterministic checks the real actions
    make — the path policy and what is standing at the destination — with
    nothing created. What cannot be known without trying (permissions, free
    space, a file appearing between now and the real run) is not predicted;
    the real run still checks all of it at the commit.
    """
    def refuse(message: str) -> RenameResult:
        return RenameResult(original=source, destination=destination,
                            action=RenameAction.TEST, success=False, error=message)
    try:
        require(destination, "This rename's destination")
    except ValueError as exc:
        return refuse(str(exc))
    occupant = describe_path(destination)
    if occupant is not None:
        decision = occupied_destination(source, destination, RenameAction.TEST)
        if decision.noop:
            return RenameResult(original=source, destination=destination,
                                action=RenameAction.TEST, success=True, noop=True)
        if not replace_existing or replace_existing != decision.review:
            return refuse(_collision_error(source, destination, occupant))
    return RenameResult(original=source, destination=destination,
                        action=RenameAction.TEST, success=True)


def execute_rename(
    source: Path,
    destination: Path,
    action: RenameAction = RenameAction.MOVE,
    replace_existing: Optional[str] = None,
    record_move=None,
) -> RenameResult:
    """Execute a rename operation.

    The review digest in `replace_existing` turns "destination already exists" from a refusal into an
    upgrade: the old file is parked (moved aside, never deleted) and the new one
    takes its place. If the rename then fails, the parked file is put BACK — a
    failed upgrade must not leave the user with neither file where they left it.
    """

    # Set only when this rename displaced an existing file (replace_existing).
    parked: Optional[Path] = None
    # Set when the action succeeded but could not finish every step (KEEPLINK's
    # symlink), so the caller reports an outcome instead of a clean success.
    partial: Optional[str] = None

    # The deployment's path policy, checked here because here is where the
    # bytes move. The same check runs earlier against the whole plan; this one
    # is what a symlink swapped in between the two would still have to pass,
    # and it is the only one the watcher and the CLI used to reach at all. The
    # DESTINATION is checked per action below, because RENAME's effective
    # destination is not the one it was handed. A no-op unless
    # CINESORT_SCOPE_TO_BROWSE_ROOTS is set.
    try:
        effective = source.parent / destination.name if action == RenameAction.RENAME else destination
        validate_destination(effective, replace_existing)
        require(source, "This rename's source")
    except ValueError as exc:
        return RenameResult(
            original=source,
            destination=destination,
            action=action,
            success=False,
            error=str(exc),
        )

    if action == RenameAction.TEST:
        return _dry_run(source, destination, replace_existing)

    try:
        if action == RenameAction.RENAME:
            # Atomic in-place rename: only the filename changes, directory is never touched.
            # Uses os.rename() (POSIX rename(2)) — works on SMB/NFS, no cross-device issue,
            # no new folders created.
            dest_in_place = source.parent / destination.name
            # The effective destination: in-place, so it inherits the source's
            # folder rather than whatever folder the caller named.
            require(dest_in_place, "This rename's destination")
            occupant = describe_path(dest_in_place)
            if occupant and occupied_destination(source, dest_in_place, action).noop:
                return RenameResult(
                    original=source,
                    destination=dest_in_place,
                    action=action,
                    success=True,
                    noop=True,
                )
            if occupant is not None:
                return RenameResult(
                    original=source,
                    destination=dest_in_place,
                    action=action,
                    success=False,
                    error=_collision_error(source, dest_in_place, occupant),
                )
            # The reservation is what makes this safe: os.rename REPLACES its
            # destination, so a file created between the check above and the
            # call below would be silently overwritten. Here the only thing
            # being replaced is the placeholder.
            commit_to(dest_in_place, lambda: os.rename(source, dest_in_place))
            return RenameResult(
                original=source,
                destination=dest_in_place,
                action=action,
                success=True,
                identity=describe_path(dest_in_place),
            )

        else:
            # For all non-RENAME actions, create the destination directory and
            # look at what is standing in the way. lstat, not exists(): a
            # dangling symlink reads as free and then redirects the write to
            # wherever it points.
            #
            # Checked BEFORE the mkdir: a refused destination must not leave a
            # folder tree behind outside the roots. canonical() follows the
            # symlink components that already exist, so a destination named
            # through an in-root link to an outside directory is judged by
            # where the bytes would land.
            require(destination, "This rename's destination")
            # Write through the folder the check judged, not through the name
            # the caller used. require()'s answer used to be discarded, and
            # the mkdir and the write re-walked the unresolved path, so a
            # symlink swapped into it after the check redirected the bytes
            # somewhere the check never looked. The folder is pinned by the
            # value require() RETURNS — canonical, so it contains no link a
            # later swap could exploit — not by resolving again afterwards,
            # which would pin whatever a swap in between had made it. Only
            # the PARENT: the final component is still looked at with lstat
            # below, because a dangling symlink there must stay a collision.
            pinned_parent = require(destination.parent, "This rename's destination folder")
            pinned_parent.mkdir(parents=True, exist_ok=True)
            if canonical(pinned_parent) != pinned_parent:
                # A folder created just now resolves somewhere else: a link
                # was planted while the tree was being made.
                return RenameResult(
                    original=source, destination=destination, action=action,
                    success=False,
                    error=f"The destination folder {pinned_parent} changed while it was "
                          f"being created — refusing to write through it.")
            destination = pinned_parent / destination.name
            occupant = describe_path(destination)
            if occupant is not None:
                decision = occupied_destination(source, destination, action)
                if decision.noop:
                    return RenameResult(original=source, destination=destination,
                                        action=action, success=True, noop=True)
                if not replace_existing or replace_existing != decision.review:
                    return RenameResult(
                        original=source,
                        destination=destination,
                        action=action,
                        success=False,
                        error=_collision_error(source, destination, occupant),
                    )
                # Free the destination and fall through to the ordinary
                # dispatch below; the except clauses restore it on failure.
                parked = park_existing(
                    destination, record_move=record_move, reviewed=lambda: replacement_review(
                        source, destination, action) == replace_existing)

        source_identity = None
        if action in (RenameAction.COPY, RenameAction.REFLINK, RenameAction.HARDLINK,
                      RenameAction.SYMLINK):
            source_identity = describe_path(source)

        # Every action that writes a destination goes through commit_to, which
        # holds the name for the duration: move and copy both replace their
        # destination given one, so the reservation is the only thing standing
        # between a concurrent writer and a silently overwritten file.
        # Content is built in a staged file and committed with a rename, so a
        # copy that runs out of space or a move that falls back to a copy can
        # never leave half a file under the final name.
        if action == RenameAction.MOVE:
            # shutil.move removes the source only once the copy it had to make
            # has landed — in the staged file, which is why the commit below
            # is the only step left after the source is gone.
            commit_to(destination, lambda: _staged_write(
                destination, lambda staged: shutil.move(str(source), str(staged))))

        elif action == RenameAction.COPY:
            commit_to(destination, lambda: _staged_write(
                destination, lambda staged: shutil.copy2(str(source), str(staged))))

        elif action == RenameAction.REFLINK:
            def clone(staged: Path) -> None:
                # cp creates the clone itself, so it needs the NAME to be free;
                # the staged file is ours and was created empty a moment ago.
                staged.unlink()
                _reflink_copy(source, staged)

            commit_to(destination, lambda: _staged_write(destination, clone))

        elif action == RenameAction.HARDLINK:
            # os.link and os.symlink refuse an existing destination themselves,
            # so they need no placeholder — one would only be in their way.
            os.link(str(source), str(destination))

        elif action == RenameAction.SYMLINK:
            _create_symlink(source, destination)

        elif action == RenameAction.KEEPLINK:
            # Two steps, and the second one can fail on its own: the move is
            # done and the data is safe, but the link this action exists to
            # leave behind is what the user's torrent client or player is
            # still looking at. Swallowing that reported a clean success for
            # an action that did half its job.
            commit_to(destination, lambda: _staged_write(
                destination, lambda staged: shutil.move(str(source), str(staged))))
            try:
                _create_symlink(destination, source)
            except OSError as exc:
                partial = (
                    f"Moved to {destination}, but the symbolic link it should "
                    f"have left at {source} could not be created "
                    f"({exc.strerror or exc}). Anything still reading the old "
                    f"path will not find the file. Create the link by hand, or "
                    f"undo this from History and use Move instead."
                )

        return RenameResult(
            original=source,
            destination=destination,
            action=action,
            success=True,
            parked=parked,
            identity=describe_path(destination),
            # A source replaced during the operation cannot authorize deletion.
            source_identity=(source_identity if source_identity and
                             describe_path(source) == source_identity else None),
            partial=partial,
        )

    except OSError as exc:
        note = _restore_parked(parked, destination, record_move)
        retained = exc.retained_path if isinstance(exc, StageCommitError) else None
        if retained is not None:
            msg = exc.strerror
        elif exc.errno == errno.EOPNOTSUPP:
            msg = (
                "The target filesystem does not support symbolic links or "
                "copy-on-write reflinks (e.g. ext4, SMB/CIFS, FAT32, or exFAT). "
                "Reflinks also require the source and destination to be on the "
                "SAME filesystem. Use 'copy' or 'move' instead."
            )
        elif exc.errno == errno.EXDEV:
            msg = (
                "Cannot create a hard link or symlink across different filesystems. "
                "Use 'copy' or 'move' instead."
            )
        elif exc.errno == errno.EACCES:
            msg = f"Permission denied: {exc.filename}"
        elif exc.errno == errno.ENOSPC:
            msg = "No space left on the target device."
        elif exc.errno == errno.EEXIST:
            # The occupant checks above passed, so something created the name
            # while this operation was running. Nothing was overwritten —
            # that is the whole point of the reservation.
            msg = (f"{exc.filename or destination} was created by something else "
                   f"while this operation was running, so nothing was written. "
                   f"Scan again to see the current state.")
        elif exc.errno == errno.ENAMETOOLONG:
            # build_new_path truncates, so reaching this means the name came
            # from somewhere else (a hand-edited operation, a shorter limit on
            # an exotic mount) — say what is wrong instead of "[Errno 36]".
            msg = ("The generated name is longer than the filesystem allows "
                   "(255 bytes). Shorten the template or the manual name.")
        else:
            msg = str(exc)
        return RenameResult(
            original=source,
            destination=destination,
            action=action,
            success=False,
            error=msg + (note or ""),
            retained_path=retained,
            failure_phase="commit" if retained is not None else None,
        )
    except Exception as exc:
        note = _restore_parked(parked, destination, record_move)
        return RenameResult(
            original=source,
            destination=destination,
            action=action,
            success=False,
            error=str(exc) + (note or ""),
        )


# A reflink can take a moment on a very large file the first time metadata is
# touched, but it never copies data — anything beyond this is a hung process,
# not slow hardware.
REFLINK_TIMEOUT_SECONDS = 60


def _reflink_copy(source: Path, destination: Path) -> None:
    """Clone `source` to `destination` share-on-write, or raise.

    Uses `cp --reflink=always` rather than a raw FICLONE ioctl: coreutils ships
    on every target this app builds for, and the ioctl number is encoded
    per-architecture, which is not something to hardcode for a filesystem
    feature that must either work exactly or fail loudly.

    "=always", never "=auto": auto silently falls back to a FULL byte copy, so
    a user who picked this action to save 40 GB would silently spend it. Failing
    with an actionable message is the honest behaviour.
    """
    binary = shutil.which("cp")
    if binary is None:
        raise OSError(errno.ENOENT,
                      "Reflink copy needs the 'cp' command (coreutils), which is "
                      "not on this system's PATH. Use 'copy' instead.")
    try:
        result = subprocess.run(
            [binary, "--reflink=always", "--preserve=mode,timestamps", "--",
             str(source), str(destination)],
            capture_output=True, text=True, timeout=REFLINK_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise OSError(errno.ETIMEDOUT,
                      f"Reflink copy timed out after {REFLINK_TIMEOUT_SECONDS}s") from None
    if result.returncode != 0:
        # EOPNOTSUPP routes into the errno chain above, which explains which
        # filesystems support this and what to use instead.
        raise OSError(errno.EOPNOTSUPP,
                      result.stderr.strip() or "reflink not supported here")


def _create_symlink(source: Path, link_path: Path) -> None:
    """Create a symlink at *link_path* pointing to *source*.

    Prefers a relative target when both paths share a filesystem; falls back to
    an absolute target when ``os.path.relpath`` raises (e.g. on different
    Windows drives).  Propagates ``OSError`` so callers can handle errno-based
    failures (e.g. EOPNOTSUPP on SMB mounts).
    """
    try:
        rel = os.path.relpath(source, link_path.parent)
        os.symlink(rel, str(link_path))
    except ValueError:
        # Different drive roots on Windows — fall back to absolute path
        os.symlink(str(source.resolve()), str(link_path))
