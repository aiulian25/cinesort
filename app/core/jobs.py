"""Who is allowed to mutate, and who owns the run that is doing it.

Three things used to be process-global and anonymous: the progress snapshot,
the cancellation flag, and the right to start work at all. The UI kept them
honest by disabling a button — which is not a control, because the CLI, the
watcher, a second browser tab and a second desktop instance never see it.
What actually happened, measured:

  * two scans ran at once and shared one progress dict, so each client's
    ticker showed the other's numbers;
  * one cancel stopped whichever run was in flight, not the sender's;
  * a cancel arriving after its run finished was accepted and sat in the flag;
  * two processes writing history lost 30 of 50 batches to read-modify-write,
    and collided on the staging file hard enough to raise.

So: admission and identity live in a JobCoordinator (one instance, in
process), and durable state is guarded by a FileLock (between processes). They
are separate on purpose — the coordinator can answer "busy" instantly, while a
lock can only make the second caller wait.
"""

import errno
import fcntl
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# Locks live beside history.json, so two instances pointed at different data
# directories are genuinely independent and two pointed at the same one are
# not. Always acquire library before history. Rename, recovery and Undo
# retain both through history persistence and journal completion.
LIBRARY_LOCK_NAME = "library.lock"
HISTORY_LOCK_NAME = "history.lock"

# A rename batch is refused immediately when another process holds the library:
# telling the user "something else is renaming" beats a request that hangs for
# the length of someone else's multi-gigabyte copy.
LIBRARY_LOCK_TIMEOUT = 0.0
# A history write is milliseconds long, so waiting a moment is right.
HISTORY_LOCK_TIMEOUT = 10.0
# The same holds for the small settings stores (prefs, profiles, remembered
# matches, episode orders): one read-modify-write of a small JSON file.
STORE_LOCK_TIMEOUT = HISTORY_LOCK_TIMEOUT
STORE_LOCK_SUFFIX = ".lock"
LOCK_POLL_SECONDS = 0.05

# How long shutdown waits for the job in flight before giving up on it. The
# journal (app/core/journal.py) already records an operation that never
# reported back, so the cost of the deadline passing is a visible interrupted
# row, not a silent gap.
SHUTDOWN_DRAIN_SECONDS = 10.0

# Errnos that mean "this filesystem does not do locks" rather than "someone
# else holds it": an NFS mount without statd, most CIFS mounts.
_UNSUPPORTED = frozenset({errno.ENOLCK, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS})


class Busy(Exception):
    """Another operation holds what this one needs. Carries a user-facing line."""


@dataclass
class Job:
    """One scan, match, rename or watch run, with an identity its client can
    name. Without the id, a cancel is a guess at whatever is running now."""
    id: str
    kind: str
    started: float
    progress: dict = field(repr=False, default_factory=dict)


class JobCoordinator:
    """One mutating job at a time, within this process.

    Deliberately not a queue. A queue would hold a request open while someone
    else's batch runs, and the honest answer to "rename these now" when the
    library is busy is to say so — the client still has its plan and can ask
    again.
    """

    def __init__(self):
        self._guard = threading.Lock()
        self._active: Optional[Job] = None
        self._accepting = True

    @property
    def active(self) -> Optional[Job]:
        return self._active

    def claim(self, kind: str, progress: dict) -> Job:
        """Take the instance for `kind`, or raise Busy.

        The job's id is written into the progress dict, which is what makes a
        later cancel able to prove it means this run.
        """
        with self._guard:
            if not self._accepting:
                raise Busy("CineSort is shutting down and is not starting new work.")
            if self._active is not None:
                raise Busy(f"A {self._active.kind} is already running "
                           f"({self._active.id}). Wait for it to finish or cancel it.")
            job = Job(id=str(uuid.uuid4()), kind=kind, started=time.time(),
                      progress=progress)
            progress["job_id"] = job.id
            self._active = job
            return job

    def release(self, job: Job) -> None:
        """Give the instance back. Clearing the id here is what makes a cancel
        that arrives a moment too late read as stale instead of arming the
        flag for whatever starts next."""
        with self._guard:
            if self._active is not None and self._active.id == job.id:
                self._active = None
            job.progress["job_id"] = None
            job.progress["cancel_requested"] = False

    @contextmanager
    def claimed(self, kind: str, progress: dict):
        job = self.claim(kind, progress)
        try:
            yield job
        finally:
            self.release(job)

    def cancel(self, kind: str, job_id: Optional[str] = None) -> dict:
        """Ask the running job of `kind` to stop.

        `job_id` is optional for compatibility with clients written before jobs
        had ids, but when it is given it must match: a cancel for a job that
        has already finished must not reach the next one.
        """
        with self._guard:
            job = self._active
            if job is None or job.kind != kind:
                return {"ok": False, "active": False, "reason": "nothing to cancel"}
            if job_id is not None and job_id != job.id:
                return {"ok": False, "active": True, "job_id": job.id,
                        "reason": "that job already finished"}
            job.progress["cancel_requested"] = True
            return {"ok": True, "active": True, "job_id": job.id}

    def snapshot(self, progress: dict) -> dict:
        """A progress payload with the job it belongs to, for polling clients."""
        view = dict(progress)
        view.setdefault("job_id", None)
        return view

    def stop_admission(self) -> None:
        """Refuse new jobs. Shutdown calls this before draining."""
        with self._guard:
            self._accepting = False

    def resume_admission(self) -> None:
        """Only for tests and for a process that survives its own shutdown
        event (the test client runs several app lifecycles in one process)."""
        with self._guard:
            self._accepting = True

    def drain(self, timeout: float = SHUTDOWN_DRAIN_SECONDS) -> bool:
        """Wait for the job in flight. True when the instance is idle."""
        deadline = time.monotonic() + timeout
        while self._active is not None and time.monotonic() < deadline:
            time.sleep(LOCK_POLL_SECONDS)
        return self._active is None


class FileLock:
    """An advisory lock between processes, held through a context manager.

    flock, not a lock *file*: the kernel releases it when the process dies, so
    a crash during a rename cannot leave the next launch permanently convinced
    that something is still running.

    Not every filesystem implements it. When one does not, this says so once
    and continues unlocked rather than refusing to work — the per-file
    no-clobber commits in app/core/renamer.py are what keep data safe either
    way, and this only decides the ORDER of operations. A data directory on
    NFS or CIFS therefore gets no cross-process serialization; keep it local
    (the Docker image's /data volume is).
    """

    def __init__(self, path: Path, *, required: bool = False):
        self.required = required
        self.path = Path(path)
        self.unsupported = False
        self._warned = False

    @contextmanager
    def hold(self, timeout: float, label: str = "operation"):
        handle = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(self.path, "a+")
        except OSError:
            if self.required:
                raise
            # Other stores retain their existing best-effort behavior.
            yield False
            return
        try:
            if not self._acquire(handle, timeout, label):
                yield False
                return
            try:
                yield True
            finally:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            handle.close()

    def _acquire(self, handle, timeout: float, label: str) -> bool:
        """True when this process holds the lock (or locking is unavailable)."""
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError as exc:
                if exc.errno in _UNSUPPORTED:
                    if not self._warned:
                        print(f"[cinesort] {self.path} does not support locking "
                              f"({exc.strerror}); operations will not be "
                              f"serialized between processes.", flush=True)
                        self._warned = True
                    self.unsupported = True
                    return True
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise Busy(f"Another CineSort process is busy with a "
                               f"{label}. Try again when it has finished.")
                time.sleep(LOCK_POLL_SECONDS)


def library_lock(data_dir: Path) -> FileLock:
    return FileLock(Path(data_dir) / LIBRARY_LOCK_NAME, required=True)


def history_lock(history_file: Path) -> FileLock:
    return FileLock(Path(history_file).parent / HISTORY_LOCK_NAME, required=True)


def store_lock(store_file: Path) -> FileLock:
    """The lock for one JSON store's read-modify-write, beside the store.

    Every settings store is load -> change -> replace. A threading.Lock (or
    nothing at all) serialized that within one process only, and the server,
    the CLI and a second container sharing /data are separate processes:
    measured with three processes saving five entries each, profiles kept
    11-15 of 15, episode orders 9-13, remembered matches 6-15, and prefs lost
    up to five revisions — silently. flock contends between processes AND
    between threads (each hold() opens its own file description), so this
    one lock replaces the per-module threading locks too.
    """
    store_file = Path(store_file)
    return FileLock(store_file.with_name(store_file.name + STORE_LOCK_SUFFIX))


# The instance's coordinator. One per process, like the history and journal
# singletons it serializes against.
jobs = JobCoordinator()
