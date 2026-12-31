"""Will this batch fit?

CineSort has always known how big the sources are, and reported ENOSPC after
the fact — halfway through a 400 GB copy onto a NAS with 80 GB left. This
answers the question beforehand, which is the only time the answer is useful.

The arithmetic is not "sum of file sizes". What a batch costs depends on
what the action does:

  * **copy** writes every byte at the destination;
  * **move** writes nothing when the source and destination are on the same
    filesystem — it is a rename — and writes everything when they are not.
    Treating every move as a full copy would frighten people out of the one
    operation that is free;
  * **hardlink** and **reflink** cost a directory entry. Both REQUIRE the
    same filesystem and fail loudly otherwise (`cp --reflink=always`, never a
    silent fallback copy), so there is no hidden full copy to warn about;
  * **symlink** costs the link;
  * **rename** is in place.

And the other half is honesty about what free space means. `statvfs` reports
what the kernel says is available on the mount *as this process sees it*. A
quota, a thin-provisioned share, a Docker volume whose host filesystem is
fuller than the container can see — none of those are visible here. So this
never says "it will fit": it says what is being written and what is
currently free, labels what it could not determine, and leaves the execution
path's own disk-full handling exactly where it is.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# What each action actually consumes at the destination.
WRITES_BYTES = "writes"           # copy, or a move across filesystems
SAME_DEVICE_FREE = "free"         # a move that is a rename; a link
IN_PLACE = "in_place"             # rename
UNKNOWN = "unknown"               # the source could not be measured


@dataclass
class Destination:
    """One filesystem the batch writes into."""
    path: str
    device: Optional[int] = None
    bytes_needed: int = 0
    files: int = 0
    free: Optional[int] = None
    total: Optional[int] = None
    # Rows whose cost could not be determined — a source that vanished, a
    # destination whose filesystem could not be read.
    unknown_files: int = 0
    # Which directory's filesystem actually answered — the destination
    # itself, or the nearest ancestor that exists.
    measured_at: Optional[str] = None
    note: Optional[str] = None

    @property
    def fits(self) -> Optional[bool]:
        """True/False, or None when free space could not be read.

        None is a real answer and the caller must show it as one: "unknown"
        and "yes" are not the same promise.
        """
        if self.free is None or self.device is None or self.unknown_files:
            return None
        return self.bytes_needed <= self.free


def device_of(path: Path) -> Optional[int]:
    """The filesystem `path` is on, or would be created on.

    Walks up to the nearest existing ancestor: the destination folder of a
    batch usually does not exist yet, and the device it would live on is the
    one its parent is on.
    """
    current = path
    for _ in range(64):
        try:
            return os.stat(current).st_dev
        except OSError:
            parent = current.parent
            if parent == current:
                return None
            current = parent
    return None


def free_space(path: Path) -> tuple[Optional[int], Optional[int], Optional[Path]]:
    """(available bytes, total bytes, the path that answered).

    `f_bavail`, not `f_bfree`: the reserved blocks are not available to this
    process, and counting them would be the optimistic lie.

    The third value is which directory actually answered. A destination
    folder usually does not exist yet, so the figures come from an ancestor
    — and the caller has to be able to say so, because the case where that
    matters is the one this whole feature exists for: a path under a NAS
    mountpoint that is not mounted answers from the ROOT filesystem, and
    writing there fills the system disk instead of the array.
    """
    current = path
    for _ in range(64):
        try:
            stats = os.statvfs(current)
        except OSError:
            parent = current.parent
            if parent == current:
                return None, None, None
            current = parent
            continue
        return stats.f_bavail * stats.f_frsize, stats.f_blocks * stats.f_frsize, current
    return None, None, None


def operation_cost(source: Path, destination: Path, action: str,
                   size: Optional[int] = None, folder_device=None) -> tuple[str, int]:
    """(kind, bytes this operation adds at the destination).

    `folder_device`, when given, answers "which filesystem is this folder
    on" for the destination's folder — a forecast passes one that remembers
    its answers, since every file bound for one folder asks the same thing.
    The SOURCE is always asked about itself: a link, or a file mounted into
    its folder, is not on its folder's filesystem.
    """
    if action in ("rename", "test"):
        return IN_PLACE, 0
    if action in ("hardlink", "symlink", "reflink"):
        # A link or a clone is a directory entry. Both hardlink and reflink
        # require the same filesystem and FAIL rather than fall back, so
        # there is no concealed full copy here.
        return SAME_DEVICE_FREE, 0

    if size is None:
        try:
            size = source.stat().st_size
        except OSError:
            return UNKNOWN, 0

    if action in ("move", "keeplink"):
        source_device = device_of(source)
        target_device = (folder_device(destination.parent) if folder_device
                         else device_of(destination))
        if source_device is None or target_device is None:
            return UNKNOWN, size
        if source_device == target_device:
            # A rename within one filesystem. Not a copy, and saying it is
            # would scare people off the free operation.
            return SAME_DEVICE_FREE, 0
        return WRITES_BYTES, size

    return WRITES_BYTES, size       # copy, and anything new that behaves like one


def forecast(operations: list, action: str) -> dict:
    """What this batch writes, per destination filesystem.

    `operations` is [{original, new_path, size?}] — the same rows the plan
    already produced, so this costs no extra walk of the tree.
    """
    destinations: dict = {}
    unknown_total = 0
    # For this forecast only: the next one asks the disk again.
    devices: dict = {}

    def folder_device(folder: Path) -> Optional[int]:
        key = str(folder)
        if key not in devices:
            devices[key] = device_of(folder)
        return devices[key]

    for operation in operations:
        source = Path(operation.get("original") or "")
        target = Path(operation.get("new_path") or "")
        if not operation.get("new_path"):
            continue
        folder = target.parent
        kind, cost = operation_cost(source, target, action, operation.get("size"),
                                    folder_device)

        key = str(folder)
        entry = destinations.get(key)
        if entry is None:
            free, total, answered_by = free_space(folder)
            entry = Destination(path=key, device=folder_device(folder),
                                free=free, total=total,
                                measured_at=str(answered_by) if answered_by else None)
            if free is None:
                entry.note = ("This filesystem did not report its free space, "
                              "so there is nothing to compare against.")
            elif answered_by is not None and answered_by != folder:
                # Said plainly, because the dangerous version of this is a
                # NAS mountpoint that is not mounted: the figures below are
                # the root filesystem's, and writing there fills the system
                # disk rather than the array.
                entry.note = (f"{folder} does not exist yet. These figures are "
                              f"for {answered_by}, the filesystem it would be "
                              f"created on — check that is the volume you meant.")
            destinations[key] = entry

        entry.files += 1
        entry.bytes_needed += cost
        if kind == UNKNOWN:
            entry.unknown_files += 1
            unknown_total += 1

    # Folders on a common device compete for one pool. Unknown devices
    # cannot safely be combined. Keep the lowest reported availability.
    pools = {}
    for folder in destinations.values():
        key = folder.device if folder.device is not None else folder.path
        if key not in pools:
            pools[key] = Destination(path=folder.path, device=folder.device,
                                     free=folder.free, total=folder.total)
        pool = pools[key]
        pool.files += folder.files
        pool.bytes_needed += folder.bytes_needed
        pool.unknown_files += folder.unknown_files
        pool.free = (min(pool.free, folder.free)
                     if pool.free is not None and folder.free is not None else None)

    return {
        "action": action,
        "devices": [_as_dict(pool) for pool in pools.values()],
        "destinations": [_as_dict(d) for d in destinations.values()],
        "bytes_needed": sum(d.bytes_needed for d in destinations.values()),
        "unknown_files": unknown_total,
        # Said in the answer rather than implied: free space now is not space
        # reserved, and a quota or a thin-provisioned share is invisible here.
        "caveat": ("Free space is what this filesystem reports right now. It is "
                   "not reserved, and quotas or thin-provisioned shares are not "
                   "visible from here."),
    }


def _as_dict(destination: Destination) -> dict:
    return {"path": destination.path, "device": destination.device,
            "bytes_needed": destination.bytes_needed, "files": destination.files,
            "free": destination.free, "total": destination.total,
            "unknown_files": destination.unknown_files,
            "measured_at": destination.measured_at,
            "fits": destination.fits, "note": destination.note}
