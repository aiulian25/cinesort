"""Install the bundled runtime's packages, built for ANOTHER architecture.

    python tools/cross_site_packages.py <build-venv> <destination> --arch arm64

The desktop packages ship the build machine's .venv. Built on x86_64, the
arm64 packages used to carry x86_64 extensions, so the runtime refused them
and rebuilt from the network on first launch — an offline arm64 install did
not start. This installs the same runtime for the target architecture:

  * the EXACT versions the build venv holds (pip freeze), not a fresh
    resolution — the arm64 package must run the code the x64 one runs, and
    the desktop venv does not resolve like the Docker lock does;
  * every sha256 PyPI publishes for those versions (the same source
    tools/gen_requirements_lock.py uses), with --require-hashes;
  * --only-binary and --no-deps: no source build, no resolver, nothing that
    was not pinned and verified.

Needs network access to PyPI. Exits non-zero, saying why, when any package has
no wheel for the target — the caller then keeps the documented fallback.
"""

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gen_requirements_lock import hashes  # noqa: E402

# The glibc-based Linux wheel tags each architecture can use, newest last.
# manylinux_2_28 needs glibc 2.28 (Debian 10, Ubuntu 18.10 and later), well
# below every distribution the desktop packages support.
PLATFORM_TAGS = {
    "arm64": ["manylinux2014_aarch64", "manylinux_2_17_aarch64", "manylinux_2_28_aarch64"],
    "x64": ["manylinux2014_x86_64", "manylinux_2_17_x86_64", "manylinux_2_28_x86_64"],
}


def frozen(venv: Path) -> list[tuple[str, str]]:
    """(name, version) of everything the venv holds, exactly."""
    listing = subprocess.run(
        [str(venv / "bin" / "python3"), "-m", "pip", "freeze", "--exclude-editable"],
        check=True, capture_output=True, text=True).stdout
    pinned = []
    for line in listing.splitlines():
        if "==" not in line or line.startswith("#"):
            continue
        name, version = line.split("==", 1)
        pinned.append((name.strip(), version.strip()))
    return pinned


def hashed_requirements(pinned: list[tuple[str, str]]) -> str:
    return "".join(f"{name}=={version} "
                   + " ".join(f"--hash=sha256:{digest}" for digest in hashes(name, version))
                   + "\n"
                   for name, version in pinned)


def install(venv: Path, destination: Path, arch: str, python_version: str) -> None:
    pinned = frozen(venv)
    if not pinned:
        raise SystemExit(f"{venv} holds no packages to cross-install")
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as requirements:
        requirements.write(hashed_requirements(pinned))
    command = [str(venv / "bin" / "python3"), "-m", "pip", "install",
               "--quiet", "--disable-pip-version-check",
               "--target", str(destination),
               "--python-version", python_version, "--implementation", "cp",
               "--only-binary=:all:", "--no-deps", "--require-hashes",
               "-r", requirements.name]
    for tag in PLATFORM_TAGS[arch]:
        command += ["--platform", tag]
    try:
        subprocess.run(command, check=True)
    finally:
        Path(requirements.name).unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("venv", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--arch", required=True, choices=sorted(PLATFORM_TAGS))
    parser.add_argument("--python-version", required=True, help="e.g. 3.14")
    arguments = parser.parse_args()
    install(arguments.venv, arguments.destination, arguments.arch, arguments.python_version)


if __name__ == "__main__":
    main()
