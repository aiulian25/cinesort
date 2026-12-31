"""
Rename history tracking system for undo/redo operations.
Stores all rename operations in a JSON file.
"""

import errno
import json
import os
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime
from typing import List, Optional
from dataclasses import dataclass, asdict, fields as dataclass_fields

from app.core.jobs import HISTORY_LOCK_TIMEOUT, LIBRARY_LOCK_TIMEOUT, history_lock, library_lock
from app.core.journal import Journal
from app.core.renamer import describe_path
from app.core.scope import OutsideRoots, require_pair


def _same_path(a: Path, b: Path) -> bool:
    """Do these two paths spell the same location?

    Deliberately literal — no symlink resolution and no samefile(). A SYMLINK
    or KEEPLINK operation leaves a link pointing at the file it just created,
    and a HARDLINK shares the source's inode outright, so either of those
    comparisons would read every one of them as a no-op and refuse a
    legitimate undo. Resolution-level sameness is the forward operation's
    judgement, carried on the entry as `noop`; this is the fallback for the
    entries written before that flag existed.
    """
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _link_points_at(link: Path, target: Path) -> bool:
    """Does the symlink at `link` still resolve to `target`?"""
    return os.path.realpath(link) == os.path.realpath(target)


def _identity_matches(recorded: Optional[dict], current: Optional[dict]) -> bool:
    """Is the object at a recorded path still the one the operation created?

    Compares only the keys the entry actually carries, so a record written by
    an older or newer build is judged on what it knows rather than rejected
    outright. Both sides must be present: an absent path is a different
    question, answered by the caller's existence checks.
    """
    if not isinstance(recorded, dict) or not recorded or not current:
        return False
    return all(current.get(key) == value for key, value in recorded.items())


def _common_ancestor(a: Path, b: Path) -> Path:
    """Deepest directory containing both paths. Fallback: `a`'s parent —
    which makes the caller's prune a no-op (start == stop), the safe answer
    when the paths can't be related."""
    try:
        return Path(os.path.commonpath([str(a), str(b)]))
    except ValueError:
        return a.parent


def _prune_empty_dirs(start: Path, stop: Path, max_levels: int = 3) -> None:
    """Remove `start` and then its parents while they are empty — the folder
    skeleton a forward move created (destination.parent.mkdir(parents=True))
    should disappear with the undo. Walks up at most `max_levels` directories
    and never removes `stop` (the common ancestor of source and destination)
    or anything above it. rmdir() refuses non-empty directories, so this can
    never delete data: the walk simply stops at the first directory still in
    use. Best-effort by design — a failure leaves the husk, never breaks the
    undo that already succeeded."""
    p = start
    for _ in range(max_levels):
        if p == stop or p == p.parent:
            break
        try:
            p.rmdir()
        except OSError:
            break   # not empty / gone / no permission — leave the rest alone
        p = p.parent


# Suffix of the one-time copy _save keeps of the history file as it stood
# before the undo-identity fields were introduced.
BACKUP_SUFFIX = ".pre-identity.bak"

# An empty log, as a fresh install writes it. Nothing in it is worth a backup.
EMPTY_HISTORY = "[]"

# Where an unparseable log is moved. Returning [] for one and then letting the
# next batch overwrite the file destroys the only copy of an audit trail; the
# bytes are kept under this suffix instead, and the error names them.
CORRUPT_SUFFIX = ".corrupt"


@dataclass
class HistoryEntry:
    """A single rename operation."""
    id: str  # Unique ID for this operation
    timestamp: str  # ISO format datetime
    action: str  # "move", "copy", or "test"
    original: str  # Original file path
    destination: str  # New file path
    success: bool  # Whether the operation succeeded
    error: Optional[str] = None  # Error message if failed
    # One Rename click = one batch; lets the UI group entries and offer
    # "Undo all". Default None keeps pre-upgrade JSON loading unchanged.
    batch_id: Optional[str] = None

    # ── What CineSort DECIDED, not just what it did. Without these the log is
    # a bare from→to list: the title, provider, id and confidence that justified
    # the rename were dropped a second after they were computed, so the history
    # could not answer "why is this file called that?" — nor be re-applied under
    # a new template without asking the provider all over again.
    # All default None: a file written before this loads unchanged.
    metadata: Optional[dict] = None
    template: Optional[str] = None
    confidence: Optional[float] = None
    datasource: Optional[str] = None

    # ── Undo safety (all default to the pre-upgrade meaning, so existing JSON
    # keeps loading and keeps undoing).
    # The operation resolved to a single file and changed nothing: there is no
    # created destination, and undoing a "copy" onto itself would delete the
    # user's only copy.
    noop: bool = False
    # When this entry was undone. One-way: an entry is undone exactly once, so
    # a path that has since been recreated cannot be deleted by replaying it.
    undone_at: Optional[str] = None
    # renamer.describe_path of `destination` just after the operation. Undo
    # deletes nothing unless the object still matches.
    identity: Optional[dict] = None
    # Set when the action moved the file but could not complete a further step
    # it promised — a KEEPLINK whose symlink the filesystem refused. The file
    # is where this entry says it is; something beside it is missing, and this
    # says what. Undo is unaffected: it already treats a missing leftover link
    # as nothing to remove.
    partial: Optional[str] = None
    # What this name was actually rendered FROM: the resolved bindings, the
    # base they were rooted at, and the action that placed the file. `metadata`
    # is the audit record of the MATCH and cannot stand in for it — the quality
    # tags, the episode range, the part number and the chosen album come from
    # the file and from naming decisions that metadata never held, so
    # re-applying a template rebuilt from it dropped them. Versioned, and None
    # for every entry written before this existed: a reapply says so rather
    # than inventing the missing values.
    naming: Optional[dict] = None
    source_identity: Optional[dict] = None
    retained_path: Optional[str] = None
    failure_phase: Optional[str] = None
    watch_rule: Optional[str] = None


class HistoryCommitError(Exception):
    """Operations ran, but their history could not be persisted."""


class RenameHistory:
    """Manages rename history with undo capability."""
    
    def __init__(self, history_file: Path = Path.home() / ".renamer_history.json",
                 journal: Optional[Journal] = None):
        self.history_file = history_file
        # Beside the log by default, so an isolated store (a test, a second
        # data directory) gets an isolated journal without being asked.
        self.journal = journal or Journal(history_file.parent / "journal.jsonl")
        # Every write here is read-modify-write, and the writers are separate
        # PROCESSES: the desktop app, the CLI, a watch run in another instance.
        # Measured without this, two processes writing 25 batches each kept 20
        # of 50 — and collided on the staging file hard enough to raise.
        self.lock = history_lock(history_file)
        # The library this instance is allowed to rename into, held for the
        # length of a batch. It lives here because this object is the one that
        # knows where the data directory is; a rename batch takes it through
        # _rename_sync, and a second process is told the library is busy
        # instead of interleaving with it.
        self.library = library_lock(history_file.parent)
        # Set when a load could not be trusted: the quarantine path for a file
        # that would not parse, or the error for one that could not be read.
        # Surfaced by the API so the user is told rather than quietly starting
        # from an empty log.
        self.problem: Optional[str] = None
        self._ensure_file()
    
    def _ensure_file(self):
        """Create the history file if it doesn't exist.

        One-time migration: when the configured location is empty but the
        legacy per-user file exists (pre-CINESORT_DATA_DIR installs), copy it
        over so no undo history is lost. No-op for everyone else.
        """
        if self.history_file.exists():
            return
        legacy = Path.home() / ".renamer_history.json"
        try:
            self.history_file.parent.mkdir(parents=True, exist_ok=True)
            if legacy.exists() and legacy != self.history_file:
                shutil.copy2(legacy, self.history_file)
                return
        except OSError:
            pass  # fall through to creating an empty file
        try:
            self.history_file.write_text(EMPTY_HISTORY)
        except OSError:
            pass  # unwritable location — _load() degrades to empty history
    
    def _load(self) -> List[HistoryEntry]:
        """Load all history entries.

        Unknown keys are dropped rather than raising. A file written by a NEWER
        build would otherwise make HistoryEntry(**entry) throw, the except below
        return [], and the next add_batch OVERWRITE the file with only its own
        batch — silently destroying the user's audit trail on a downgrade.

        A file that will not parse at all gets the same treatment one step
        earlier: it is moved aside, not read as empty, because "empty" is a
        licence for the next save to replace it.
        """
        try:
            text = self.history_file.read_text()
        except OSError as exc:
            # Unreadable is not the same as corrupt: the content is unknown, so
            # nothing is moved and _save refuses to write over it.
            self.problem = f"Could not read {self.history_file}: {exc}"
            return []
        try:
            data = json.loads(text)
            if not isinstance(data, list):
                raise ValueError("history file is not a list of operations")
        except ValueError as exc:
            self._quarantine(exc)
            return []
        fields = {f.name for f in dataclass_fields(HistoryEntry)}
        entries = []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            try:
                entries.append(HistoryEntry(**{k: v for k, v in entry.items() if k in fields}))
            except TypeError:
                continue   # missing a required field — skip the row, keep the rest
        return entries
    
    def _quarantine(self, reason: Exception) -> None:
        """Move an unparseable log aside and start a fresh one.

        A truncated file is what a crash during a write looks like, and the
        rows before the truncation are still the user's audit trail. They are
        preserved under a timestamped name and named in `problem`, so the
        error the UI shows says where to find them.
        """
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        kept = self.history_file.with_name(
            f"{self.history_file.name}{CORRUPT_SUFFIX}-{stamp}")
        try:
            os.replace(self.history_file, kept)
            self.history_file.write_text(EMPTY_HISTORY)
            self.problem = (f"{self.history_file.name} could not be read ({reason}) "
                            f"and was kept as {kept.name}. A new log was started; "
                            f"the operations recorded before the damage are in that "
                            f"file.")
        except OSError as exc:
            self.problem = (f"{self.history_file.name} could not be read ({reason}) "
                            f"and could not be moved aside ({exc}). Nothing was "
                            f"written over it.")

    def _save(self, entries: List[HistoryEntry]):
        """Save all history entries, keeping one copy of the pre-upgrade file.

        The undo-identity fields are additive, so nothing here is a destructive
        migration — but this is the first write that rewrites every row under a
        new schema, and an audit trail is exactly the file to keep a copy of
        before doing that. Written once; best-effort, because failing to make a
        souvenir must never fail the operation that was actually asked for.
        """
        if self.problem and self.history_file.exists() and CORRUPT_SUFFIX not in self.problem:
            # The current content could not be read, so it cannot be replaced:
            # the batch is safe in the journal and recoverable from there.
            raise OSError(errno.EIO, self.problem)

        backup = self.history_file.with_suffix(self.history_file.suffix + BACKUP_SUFFIX)
        try:
            worth_keeping = (not backup.exists()
                             and self.history_file.stat().st_size > len(EMPTY_HISTORY))
            if worth_keeping:
                shutil.copy2(self.history_file, backup)
        except OSError:
            pass    # missing, unreadable or unwritable — not worth failing a save

        # Staged and promoted, not written in place: write_text truncates
        # first, so an interruption halfway through leaves a log that will not
        # parse — the very corruption this class now has to quarantine.
        # A fixed staging name, unlike the sidecar writers: this directory is
        # CineSort's own and has a single writer, and an exclusive name left
        # behind by a crash would block every save that followed.
        data = json.dumps([asdict(entry) for entry in entries], indent=2)
        staged = self.history_file.with_name(self.history_file.name + ".writing")
        try:
            with open(staged, "w", encoding="utf-8") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(staged, self.history_file)
            # Persist the directory entry before journal.saved can retire the batch.
            directory = os.open(self.history_file.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                    raise
            finally:
                os.close(directory)
        except OSError:
            staged.unlink(missing_ok=True)
            raise
    
    @contextmanager
    def transaction(self, label: str, timeout: float = LIBRARY_LOCK_TIMEOUT):
        """Single ownership order shared by all journal and history writers."""
        with self.library.hold(timeout, label):
            with self.lock.hold(HISTORY_LOCK_TIMEOUT, "history write"):
                yield

    def add_batch(self, operations: List[HistoryEntry]):
        with self.transaction("history write", HISTORY_LOCK_TIMEOUT):
            self.commit_locked(operations)

    def commit_locked(self, operations: List[HistoryEntry]):
        """Caller owns transaction(). Save before retiring any journal lines."""
        entries = self._load()
        entries.extend(operations)
        # A rollback is a separate durable outcome. Recovery may have only
        # the original (pre-rollback) snapshot of the parking operation.
        restored = {e.id[5:]: e.timestamp for e in operations
                    if e.success and e.action == "undo" and e.id.startswith("undo-")}
        for entry in entries:
            if entry.id in restored:
                entry.undone_at = restored[entry.id]
        self._save(entries[-1000:])
        self.journal.saved({op.batch_id for op in operations if op.batch_id})

    def get_recent(self, limit: int = 50) -> List[HistoryEntry]:
        """Get recent rename operations."""
        entries = self._load()
        return entries[-limit:][::-1]  # Most recent first
    
    def _undo_entry(self, entries: List["HistoryEntry"], op: "HistoryEntry") -> tuple[bool, str]:
        """Guards + filesystem work for undoing ONE entry — action-aware.

        move / rename : move the file back (EXDEV-safe: falls back to
                        shutil.move when the reverse rename crosses devices,
                        matching the forward direction's behavior).
        keeplink      : remove the leftover symlink at the original path,
                        then move the file back.
        copy / hardlink / symlink : the original was never touched — undo
                        removes the created destination. For copy/hardlink the
                        original must still exist (deleting the destination
                        otherwise destroys the only copy of the data); a
                        symlink is just a pointer, so it is removed even when
                        dangling.
        test / undo   : never undoable.

        Before any of that, three identity guards, because a filename is not
        proof of ownership: a no-op operation created nothing to undo, an entry
        is undone exactly once, and a destination that is no longer the object
        the operation left there is somebody else's file.

        On success an "undo" record is APPENDED to *entries* and the entry is
        marked undone, but NOTHING is saved — undo() persists once per call,
        undo_batch() once per batch.
        """
        if not op.success:
            return False, "Cannot undo failed operation"

        if op.action in ("test", "undo"):
            return False, "Cannot undo test/dry-run or undo operations"

        if op.undone_at:
            # Without this, an entry stays replayable forever: recreate the
            # path under the old name and undo deletes whatever is there now.
            return False, f"Already undone on {op.undone_at[:19].replace('T', ' ')}"

        # The CURRENT path policy, not the one in force when the entry was
        # written. A log older than the restriction is still readable — that
        # is the point of an audit trail — but it is not a way to move files
        # the deployment has since been told to leave alone. A no-op unless
        # CINESORT_SCOPE_TO_BROWSE_ROOTS is set.
        try:
            require_pair(op.original, op.destination, "This undo")
        except OutsideRoots as exc:
            return False, (f"{exc} This entry predates the restriction, so it is "
                           f"shown for reference but cannot be undone here.")

        def record():
            # Mark the source entry first: the one-way state has to be part of
            # the same save as the undo record, or a crash between them leaves
            # the entry replayable.
            op.undone_at = datetime.now().isoformat()
            entries.append(HistoryEntry(
                id=f"undo-{op.id}",
                timestamp=op.undone_at,
                action="undo",
                original=op.destination,
                destination=op.original,
                success=True,
                batch_id=op.batch_id,
            ))

        dest = Path(op.destination)
        orig = Path(op.original)

        if op.noop or _same_path(orig, dest):
            # A same-path operation moved nothing and copied nothing. The file
            # at `destination` IS the original, so "remove the created
            # destination" would delete the only copy of the data.
            return False, f"Nothing to undo: {dest.name} never moved"

        # The recorded fingerprint, when the entry carries one, decides every
        # action: undoing onto a file that has changed since the operation
        # would hand somebody else's file to a rename or a delete.
        if op.identity and not _identity_matches(op.identity, describe_path(dest)):
            return False, (f"{dest.name} is not the file this operation left there "
                           f"(it has been changed, replaced or deleted since) — "
                           f"refusing to undo. Full path: {dest}")

        # ── copy / hardlink / symlink: undo = delete the created destination ──
        if op.action in ("copy", "reflink", "hardlink", "symlink"):
            # is_symlink() first: a dangling symlink fails exists().
            if not (dest.is_symlink() or dest.exists()):
                return False, f"Destination no longer exists: {dest.name}"
            # Deleting a copy/hardlink when the original is gone would destroy
            # the only remaining copy of the data. A symlink holds no data, so
            # it is safe to remove even when its target has been deleted.
            if op.action != "symlink" and not orig.exists():
                return False, "Original file is gone; refusing to delete the only copy"
            if not op.identity:
                # Deleting a file on the strength of a remembered name alone is
                # exactly what this guard exists to prevent. Entries written
                # before identity tracking cannot prove the destination is
                # still theirs, so they are refused — with the path, so the
                # user can look and delete it themselves if it is the copy
                # they meant to remove.
                return False, (f"This entry predates undo identity checks, so CineSort "
                               f"cannot confirm {dest.name} is still the copy it made. "
                               f"Delete it manually if it is: {dest}")
            if op.action != "symlink":
                source = describe_path(orig)
                target = describe_path(dest)
                if (not source or source["kind"] != "file" or not source["inode"]
                        or source != op.source_identity or not target
                        or target["kind"] != "file" or target != op.identity):
                    return False, (f"Cannot verify the original and copy are unchanged. "
                                   f"Keeping {dest}")
                if op.action == "hardlink":
                    try:
                        linked = source == target and orig.lstat().st_nlink >= 2
                    except OSError:
                        linked = False
                    if not linked:
                        return False, f"Cannot verify both hard links. Keeping {dest}"
            try:
                dest.unlink()
            except OSError as e:
                return False, f"Undo failed: {e}"
            record()
            # A copy/link into a fresh folder also created that folder.
            _prune_empty_dirs(dest.parent, _common_ancestor(dest, orig))
            return True, f"Reverted: removed {dest.name} (original kept)"

        # ── move / rename / keeplink: move the file back ──────────────────────
        if not dest.exists():
            return False, f"Destination file no longer exists: {dest.name}"

        # keeplink left a symlink at the original path — remove it so the real
        # file can move back in.
        if op.action == "keeplink" and orig.is_symlink():
            if not _link_points_at(orig, dest):
                # The link at the original path points somewhere else now, so
                # it is not the breadcrumb this operation left — removing it
                # would destroy a link the user made.
                return False, (f"The link at {orig.name} no longer points to "
                               f"{dest.name}; refusing to remove it. Full path: {orig}")
            try:
                orig.unlink()
            except OSError as e:
                return False, f"Undo failed removing leftover link: {e}"

        if orig.exists() or orig.is_symlink():
            return False, f"Original path already exists: {orig.name}"

        try:
            # Ensure parent directory exists
            orig.parent.mkdir(parents=True, exist_ok=True)
            try:
                dest.rename(orig)
            except OSError as e:
                if e.errno == errno.EXDEV:
                    # Reverse move crosses filesystems (forward direction used
                    # shutil.move, which handles this; mirror it on the way back).
                    shutil.move(str(dest), str(orig))
                else:
                    raise

            record()
            # Remove the now-empty folder skeleton the forward move created,
            # stopping at the common ancestor (which pre-existed the rename).
            _prune_empty_dirs(dest.parent, _common_ancestor(dest, orig))
            return True, f"Reverted: {dest.name} → {orig.name}"
        except Exception as e:
            return False, f"Undo failed: {str(e)}"

    def undo(self, operation_id: str) -> tuple[bool, str]:
        """Undo a single rename operation. Returns (success, message)."""
        with self.transaction("undo"):
            entries = self._load()
            op = next((e for e in entries if e.id == operation_id), None)
            if not op:
                return False, "Operation not found in history"
            ok, msg = self._undo_entry(entries, op)
            if ok:
                self._save(entries)
            return ok, msg

    def undo_batch(self, batch_id: str) -> List[dict]:
        """Undo every undoable entry of a batch, in REVERSE insertion order
        (later operations may depend on earlier ones — e.g. files moved into
        a folder created by an earlier op). Persists once at the end.

        Returns [] when the batch id is unknown/has nothing undoable, else a
        per-entry list of {"id", "success", "message"}.
        """
        with self.transaction("undo"):
            entries = self._load()
            ops = [
                e for e in entries
                if e.batch_id == batch_id and e.success and e.action not in ("test", "undo")
            ]
            if not ops:
                return []
            results = []
            changed = False
            for op in reversed(ops):
                ok, msg = self._undo_entry(entries, op)
                changed = changed or ok
                results.append({"id": op.id, "success": ok, "message": msg})
            if changed:
                self._save(entries)
            return results
    
    def recover(self) -> List[str]:
        """Reconcile an interrupted batch, and say what was found.

        Called at startup. A batch whose operations were journalled but never
        saved is written to history now, so the files that moved are undoable;
        an operation that announced itself and never reported back becomes a
        visible failed row, because its state on disk is genuinely unknown and
        a failed row carries no authority to undo anything.
        """
        with self.transaction("recovery"):
            return self._recover_locked()

    def _recover_locked(self) -> List[str]:
        notes: List[str] = []
        for batch in self.journal.unfinished():
            known = {entry.id for entry in self._load()}
            fields = {f.name for f in dataclass_fields(HistoryEntry)}
            restored = []
            for row in batch["entries"]:
                if row.get("id") in known:
                    continue
                try:
                    restored.append(HistoryEntry(
                        **{k: v for k, v in row.items() if k in fields}))
                except TypeError:
                    continue   # missing a required field — the same tolerance _load has
                known.add(restored[-1].id)
            for started in batch["interrupted"]:
                operation_id = started.get("op") or str(uuid.uuid4())
                if operation_id in known:
                    continue
                known.add(operation_id)
                restored.append(HistoryEntry(
                    id=operation_id,
                    timestamp=started.get("ts") or datetime.now().isoformat(),
                    action="interrupted",
                    original=started.get("original", ""),
                    destination=started.get("destination", ""),
                    success=False,
                    error=("CineSort stopped while this operation was running — "
                           "whether the file moved is unknown. Check both paths."),
                    batch_id=batch["batch"],
                ))
            if not restored:
                self.journal.saved([batch["batch"]])
                continue
            self.commit_locked(restored)
            notes.append(
                f"batch {batch['batch']}: recovered {len(batch['entries'])} "
                f"recorded operation(s), {len(batch['interrupted'])} interrupted")
        return notes

    def clear_history(self):
        """Clear all history."""
        with self.transaction("history clear"):
            self._save([])


# Global instance.
# CINESORT_DATA_DIR (set to /data by the Docker image — a persistent volume)
# wins so history survives container recreation; unset (deb/AppImage/dev) keeps
# the per-user home location. Deployment-layer knob, single shared code path.
_dd = os.environ.get("CINESORT_DATA_DIR")
history = RenameHistory(Path(_dd) / "history.json") if _dd else RenameHistory()
