"""The plan that is shown is the plan that runs.

Before this, a rename's paths were rendered once, at Match time, and every
later step trusted that snapshot:

  * conflicts were checked against the template path, so a RENAME — which
    renames in place, beside the source — was cleared against a path it never
    uses and then refused at the commit;
  * a destination shared by three files produced two pairwise conflict
    records, so resolving one record never resolved the plan;
  * "Rename → (2)" appended a suffix in the browser without looking at the
    disk or at the rest of the batch, so two rows could both become "(2)" —
    or land on a "(2)" that already existed;
  * a dry run reported success before any check ran.

Everything here is a pure function of the operations and the disk, so the UI,
the CLI and the watcher all ask the same question and get the same answer.
"""

from pathlib import Path
from typing import Callable, Iterable, Optional

from app.core.detector import extract_subtitle_lang_tag, is_subtitle_file
from app.core.formatter import with_marker
from app.core.renamer import RenameAction, describe_path, occupied_destination

# How far "Rename → (N)" will count before giving up. A batch that needs more
# than this many copies of one name is not one a suffix will fix.
MAX_UNIQUE_SUFFIX = 99
FIRST_UNIQUE_SUFFIX = 2


def effective_destination(source: Path, destination: Path, action) -> Path:
    """Where `action` will actually put the file.

    RENAME renames in place — only the name changes, never the folder — which
    is what execute_rename does too. Every other action goes where it was told.
    """
    if RenameAction(action) == RenameAction.RENAME:
        return Path(source).parent / Path(destination).name
    return Path(destination)


def suffixed(path: Path, number: int) -> Path:
    """`Name.ext` → `Name (number).ext`."""
    path = Path(path)
    tag = extract_subtitle_lang_tag(path) if is_subtitle_file(path) else ""
    return with_marker(path, f" ({number})", tag)


def unique_destination(source: Path, wanted: Path, action, taken: set,
                       occupied: Callable[[Path], bool]) -> Path:
    """`wanted`, or the first `wanted (N)` that is free on disk AND not already
    claimed by an earlier operation in this plan.

    Judged on the EFFECTIVE path, so a RENAME is made unique in the folder it
    will really land in. Raises ValueError when no suffix up to the cap is
    free, rather than handing back a name it knows collides.
    """
    for number in range(FIRST_UNIQUE_SUFFIX - 1, MAX_UNIQUE_SUFFIX + 1):
        candidate = Path(wanted) if number < FIRST_UNIQUE_SUFFIX else suffixed(wanted, number)
        effective = effective_destination(source, candidate, action)
        if str(effective) in taken:
            continue
        if occupied(effective) and not occupied_destination(source, effective, action).noop:
            continue
        return candidate
    raise ValueError(f"No free name for {Path(wanted).name} after "
                     f"{MAX_UNIQUE_SUFFIX} attempts.")


def occupied_on_disk(path: Path) -> bool:
    return describe_path(Path(path)) is not None


def fresh_occupancy() -> Callable[[Path], bool]:
    """An `occupied` check for ONE plan, and never for the next.

    A batch usually lands in folders that do not exist yet, and asking the
    disk about each of 100 episodes in a season folder that is not there is
    100 questions with one answer. So a folder found missing is remembered
    for the rest of this plan and nothing inside it is looked up. A folder
    that IS there gets every file checked, as before — which is where a
    conflict can actually be.

    Each plan must make its own: what is on disk when the user edits the
    template again, or presses Rename, is a new question.
    """
    absent: set = set()
    present: set = set()

    def folder_is_there(folder: Path) -> bool:
        key = str(folder)
        if key in present:
            return True
        if key not in absent:
            # lstat: a folder that is a link (even a dangling one) is "there",
            # and its files are then looked up one by one.
            (present if occupied_on_disk(folder) else absent).add(key)
        return key in present

    def occupied(path: Path) -> bool:
        path = Path(path)
        return folder_is_there(path.parent) and occupied_on_disk(path)

    return occupied


def find_conflicts(operations: Iterable[dict], action,
                   occupied: Callable[[Path], bool] = occupied_on_disk) -> list:
    """Every reason this plan cannot run as it stands, judged on effective paths.

    `operations` are {"original", "new_path", "replace_existing"?, "replacement_review"?} for the rows
    that will actually be renamed. Two kinds:

      duplicate_destination — ONE record per destination, listing every source
          that lands on it. Pairwise records made a three-way collision look
          resolved as soon as one pair was.
      file_exists — something is already there and the user has not chosen to
          replace it. Consent covers a file, not a folder: a directory at the
          destination stays a conflict (execute_rename refuses it too).
    """
    operations = list(operations)
    by_destination: dict = {}
    for op in operations:
        effective = effective_destination(Path(op["original"]), Path(op["new_path"]), action)
        by_destination.setdefault(str(effective), []).append(op)

    conflicts = []
    for destination, group in by_destination.items():
        if len(group) > 1:
            conflicts.append({
                "type": "duplicate_destination",
                "files": [op["original"] for op in group],
                "destination": destination,
                "message": (f"{len(group)} files would rename to: "
                            f"{Path(destination).name}"),
            })
            continue
        op = group[0]
        effective = Path(destination)
        if not occupied(effective):
            continue
        decision = occupied_destination(Path(op["original"]), effective, action)
        if decision.noop:
            continue
        review = decision.review
        if review and op.get("replace_existing") and op.get("replacement_review") == review:
            continue
        conflicts.append({
            "type": "file_exists",
            "replacement_review": review,
            "file": op["original"],
            "destination": destination,
            "message": f"Destination already exists: {effective.name}",
        })
    return conflicts


def duplicate_destinations(operations: Iterable[dict], action) -> list:
    """The duplicate_destination subset, for callers that only need to refuse
    a plan that would collide with itself."""
    return [c for c in find_conflicts(operations, action, occupied=lambda _p: False)
            if c["type"] == "duplicate_destination"]
