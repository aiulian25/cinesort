"""Shared desktop, package and CLI runtime check. Run by path under -I."""
import sys

if sys.version_info < (3, 11):
    sys.exit("CineSort requires Python 3.11 or later")

import platform
import sysconfig
from importlib.metadata import version
from pathlib import Path


def check(requirements, machine):
    if machine != platform.machine() or machine not in sysconfig.get_platform():
        sys.exit("Incompatible Python architecture")
    pins = {}
    for line in Path(requirements).read_text(encoding="utf-8").splitlines():
        requirement = line.partition("#")[0].strip()
        if requirement:
            name, expected = requirement.split("==")
            pins[name.partition("[")[0]] = expected
    if not {"pydantic", "uvicorn", "httpx", "fastapi"} <= pins.keys():
        sys.exit("Incomplete runtime requirements")
    for name, expected in pins.items():
        if version(name) != expected:
            sys.exit(f"Expected {name}=={expected}")
    import pydantic_core, uvicorn, httpx, fastapi  # noqa: F401


if __name__ == "__main__":
    check(*sys.argv[1:])
