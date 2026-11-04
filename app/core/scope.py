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

# Mounted volumes, which is what a container has. Extended per deployment by
# BROWSE_ROOTS_VAR, never by the end user.
DEFAULT_ROOTS = ("/mnt", "/media")


class OutsideRoots(ValueError):
    """A path this deployment has not been given. A ValueError subclass so the
    request validators and the CLI keep reporting it the way they already do."""


def browse_roots() -> list[Path]:
    """Directories the server-side HTML file browser is allowed to expose, and
    — when the scope flag is set — the only ones CineSort will touch at all.

    Admins can extend the list via the CINESORT_BROWSE_ROOTS environment
    variable (os.pathsep-separated, e.g. "/srv/media:/data/tv"). This is a
    deployment-layer setting controlled by whoever runs the container or host,
    never by the end user, so it does not weaken the boundary.

    Note: desktop builds (deb/AppImage) use the native OS picker instead of
    this browser, so they reach $HOME and any mount through OS permissions
    without needing this allow-list widened.
    """
    roots = [Path(p) for p in DEFAULT_ROOTS]
    for part in os.environ.get(BROWSE_ROOTS_VAR, "").split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(part))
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


def require(path, action: str) -> Path:
    """Canonicalize `path` and return it, or raise OutsideRoots.

    A no-op beyond canonicalization when the flag is off, which keeps the
    default deployment — and every test that renames inside a tmp directory —
    unaffected.
    """
    resolved = canonical(path)
    if not enforced():
        return resolved
    roots = [root.resolve() for root in browse_roots()]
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
