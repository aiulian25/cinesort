"""Which paths this deployment is allowed to touch, in one place.

`CINESORT_SCOPE_TO_BROWSE_ROOTS=1` confines CineSort to its mounted roots. The
check for it used to live in the HTTP request models — which is where requests
arrive, but not where files are touched. Everything that reached the worker by
another route therefore ignored it, and all of this was measured with the flag
ON:

  * `_rename_sync` moved a file from inside the roots to outside them, and
    read a file from outside them into the library — the watcher and the CLI
    call it directly, so neither ever saw the request-model check;
  * a destination written through an in-root symlink to an outside directory
    landed outside;
  * undo of a history entry whose paths are outside the roots moved that file;
  * a walk listed an in-root symlink whose target is outside the roots.

So the policy lives here, and the filesystem primitives ask it directly:
app/core/renamer.py before each commit, app/core/history.py before each undo,
app/core/sidecar.py before each sidecar, and the scan walk per file. A
restriction that only one entry point honours is not a restriction.

Off by default, deliberately: on desktop the boundary is the OS user's own
permissions — the native picker reaches $HOME by design — and a token now
answers *who* may call the API (app/core/auth.py). This answers *how much*,
for the deployment that publishes its port to a network.
"""

import os
from pathlib import Path
from typing import Iterable, Optional

SCOPE_FLAG = "CINESORT_SCOPE_TO_BROWSE_ROOTS"
BROWSE_ROOTS_VAR = "CINESORT_BROWSE_ROOTS"

# Where mounted volumes conventionally appear. These are the places to LOOK
# for roots — never roots themselves. Handing out "/mnt" as a root allowed
# everything under it, including every other volume on the host; what anyone
# actually asked for is the thing they mounted, e.g. /mnt/disk1/media.
MOUNT_PARENTS = ("/mnt", "/media")

MOUNT_TABLE = "/proc/mounts"


class OutsideRoots(ValueError):
    """A path this deployment has not been given. A ValueError subclass so the
    request validators and the CLI keep reporting it the way they already do."""


def _unescape_mount_field(field: str) -> str:
    """/proc/mounts octal-escapes space, tab, newline and backslash, so a
    volume mounted at "/mnt/My Disk" is written "/mnt/My\\040Disk"."""
    for escape, character in (("\\040", " "), ("\\011", "\t"),
                              ("\\012", "\n"), ("\\134", "\\")):
        field = field.replace(escape, character)
    return field


def mounted_under(parents: Optional[Iterable[str]] = None) -> list[Path]:
    """Every mountpoint at or under `parents`, read from the kernel.

    This is what "what the user mounted" means, at whatever depth they
    mounted it: a container started with `-v /host/media:/mnt/disk1/media`
    gets /mnt/disk1/media, not /mnt. Unreadable or absent mount table (not
    Linux) yields nothing, and the caller falls back.
    """
    try:
        table = Path(MOUNT_TABLE).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    # Read at call time, not bound as a default: the module globals are the
    # seam a test (and a future deployment override) moves.
    bases = [Path(parent) for parent in (parents or MOUNT_PARENTS)]
    found: list[Path] = []
    for line in table.splitlines():
        fields = line.split(" ")
        if len(fields) < 2:
            continue
        point = Path(_unescape_mount_field(fields[1]))
        if any(point == base or base in point.parents for base in bases):
            found.append(point)
    return found


def _mount_candidates() -> list[Path]:
    """The roots to offer when nobody has configured any.

    Two sources, because a media library is not always a mount: the
    mountpoints the kernel reports, and the immediate children of the
    conventional parents (a plain /mnt/media directory on the root
    filesystem is the same intent, expressed without a mount). The parents
    themselves are deliberately absent — that is the breadth this replaced.
    """
    mounts = mounted_under()
    candidates = list(mounts)
    for parent in MOUNT_PARENTS:
        try:
            with os.scandir(parent) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir():
                            continue
                    except OSError:
                        continue
                    child = Path(entry.path)
                    # The kernel's answer wins; plain directories fill only
                    # the gaps. A directory that CONTAINS a mount is not the
                    # root (the mount is: /mnt/disk1 beside the mounted
                    # /mnt/disk1/media would widen the boundary straight back
                    # past the library), and one INSIDE a mount is already
                    # covered by it (mounting a whole library at /media must
                    # not list every folder in it beside /media).
                    covered = any(child == point
                                  or child in point.parents
                                  or point in child.parents
                                  for point in mounts)
                    if covered:
                        continue
                    candidates.append(child)
        except OSError:
            continue        # parent absent or unreadable: nothing to offer
    return candidates


def browse_roots() -> list[Path]:
    """Directories the server-side HTML file browser is allowed to expose, and
    — when the scope flag is set — the only ones CineSort will touch at all.

    A root is a mounted volume or a media directory, never the conventional
    parent it sits in: /mnt/disk1/media, not /mnt. Scoping to /mnt meant
    scoping to every other volume on the host as well, which is not what
    mounting one library asks for.

    CINESORT_BROWSE_ROOTS (os.pathsep-separated, e.g. "/srv/media:/data/tv")
    REPLACES the discovered list rather than extending it: an admin who names
    the roots has said what the boundary is, and adding to their answer would
    widen it behind their back. It is a deployment-layer setting controlled by
    whoever runs the container or host, never by the end user.

    Note: desktop builds (deb/AppImage) use the native OS picker instead of
    this browser, so they reach $HOME and any mount through OS permissions
    without needing this allow-list widened.
    """
    configured = [part.strip() for part
                  in os.environ.get(BROWSE_ROOTS_VAR, "").split(os.pathsep)]
    configured = [Path(part) for part in configured if part]
    # Discovered roots are sorted: the kernel's mount order is not stable 
    # across restarts, and it decides which root the browser opens on. An 
    # admin's own list keeps the order they wrote it in.
    roots = configured or sorted(_mount_candidates())
    # De-duplicate while preserving order
    seen: set[str] = set()
    unique: list[Path] = []
    for root in roots:
        key = str(root)
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def enforced() -> bool:
    return os.environ.get(SCOPE_FLAG, "0") == "1"


def within_roots(path: Path, roots: Iterable[Path]) -> bool:
    """True if `path` is one of the roots or sits inside one of them."""
    return any(path == root or root in path.parents for root in roots)


def canonical(path) -> Path:
    """The real location of `path`, whether or not it exists yet.

    resolve() is non-strict, so it follows every symlink component that does
    exist and leaves the rest alone. That is the whole point here: a
    destination named through an in-root symlink to an outside directory
    resolves to where the bytes would actually land, not to the name the
    caller used.
    """
    return Path(path).expanduser().resolve()


def resolved_roots() -> list[Path]:
    """The roots as the filesystem sees them — what every containment check
    has to compare against, because the path being checked is resolved too.

    The browser compared a resolved path with UNRESOLVED roots while
    require() resolved both, so for a root that is itself a symlink
    (/media -> /srv/media) every folder inside resolved to /srv/media/...,
    was judged outside, and bounced the user back to the root: the library
    was listable one level deep and no further. One helper, so the two
    checks cannot drift apart again.
    """
    return [root.resolve() for root in browse_roots()]


def require(path, action: str) -> Path:
    """Canonicalize `path` and return it, or raise OutsideRoots.

    A no-op beyond canonicalization when the flag is off, which keeps the
    default deployment — and every test that renames inside a tmp directory —
    unaffected.
    """
    resolved = canonical(path)
    if not enforced():
        return resolved
    roots = resolved_roots()
    if within_roots(resolved, roots):
        return resolved
    allowed = ", ".join(str(root) for root in roots)
    raise OutsideRoots(
        f"{action} is restricted to the configured roots ({allowed}) "
        f"because {SCOPE_FLAG} is enabled: {resolved}"
    )


def permits(path) -> bool:
    """True when `path` may be touched. For the places that skip rather than
    refuse — a walk must not abandon a folder because one symlink leaves it."""
    try:
        require(path, "This path")
        return True
    except OutsideRoots:
        return False


def require_pair(source, destination, action: str = "This operation") -> None:
    """Both ends of one operation, which is the unit that matters: reading a
    file from outside the roots into the library and writing one from inside
    them to the outside are the same mistake in opposite directions."""
    require(source, f"{action}'s source")
    require(destination, f"{action}'s destination")
