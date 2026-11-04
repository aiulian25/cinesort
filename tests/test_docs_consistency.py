"""Documentation that drifts from the code it describes — FIX-031.

Every claim guarded here had already drifted when it was written: the README
advertised Electron 35 against a tree resolving 43.4.0, and a ~180 MB image
that measures 276 MB. A number in prose has nothing holding it to the thing
it describes, so the ones that CAN be derived from a manifest are derived
here instead of trusted.

What this cannot check: whether the prose is *true* of the behaviour, and
anything in docs/PROVENANCE.md beyond "every claimed source is recorded".
Those need a person.
"""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
PROVENANCE = ROOT / "docs" / "PROVENANCE.md"
PACKAGE_LOCK = ROOT / "package-lock.json"
DOCKERFILE = ROOT / "Dockerfile"
SOURCE_DIR = ROOT / "app"

# A module header saying "ported from X" is a provenance claim, and every one
# of them has to appear in the inventory.
ORIGIN_MARKER = "FileBot"


@pytest.fixture(scope="module")
def readme() -> str:
    return README.read_text(encoding="utf-8")


def test_the_readme_names_the_electron_major_the_lock_resolves(readme):
    resolved = json.loads(PACKAGE_LOCK.read_text(encoding="utf-8"))
    major = resolved["packages"]["node_modules/electron"]["version"].split(".")[0]

    claimed = re.findall(r"Electron (\d+)", readme)
    assert claimed, "the README no longer states an Electron version"
    wrong = sorted({version for version in claimed if version != major})
    # The changelog legitimately names older versions in past-tense entries,
    # so only the current-state table is checked.
    table_row = next(line for line in readme.splitlines() if "**Desktop shell**" in line)
    assert f"Electron {major}" in table_row, f"tech stack says {table_row.strip()}, lock resolves {major}"
    assert major not in wrong


def test_the_readme_names_the_python_the_image_is_built_on(readme):
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    default = re.search(r"^ARG PYTHON_VERSION=(\S+)", dockerfile, re.MULTILINE).group(1)
    table_row = next(line for line in readme.splitlines() if "**Docker base**" in line)
    assert f"Python {default}" in table_row, f"tech stack says {table_row.strip()}, Dockerfile builds on {default}"


def test_both_places_quoting_the_image_size_agree(readme):
    """~180 MB was wrong by 96 MB, and it was wrong in two places — a
    corrected measurement must not be half-applied. The RAM rows quote their
    own numbers and are not image sizes."""
    bullet = re.search(r"\*\*Docker Native\*\* — ~(\d+) MB image", readme)
    table = re.search(r"\| \*\*Image size\*\* \| ~(\d+) MB", readme)
    assert bullet and table, "the README no longer states the image size in both places"
    assert bullet.group(1) == table.group(1), \
        f"feature list says {bullet.group(1)} MB, tech stack says {table.group(1)} MB"


def test_every_claimed_source_is_recorded_in_the_provenance_inventory():
    inventory = PROVENANCE.read_text(encoding="utf-8")
    claiming = sorted(
        path.relative_to(ROOT).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if ORIGIN_MARKER.lower() in path.read_text(encoding="utf-8").lower()
    )
    assert claiming, "no module claims an external origin any more — update this test"
    missing = [name for name in claiming if name not in inventory]
    assert not missing, f"modules claiming an external source but absent from docs/PROVENANCE.md: {missing}"


def test_the_inventory_separates_what_is_settled_from_what_is_open():
    """The finding asks for an assessment OR a named unresolved action. A file
    that quietly implies the licence question is answered would be worse than
    none at all."""
    inventory = PROVENANCE.read_text(encoding="utf-8")
    assert "Open — owner:" in inventory
    assert "makes no infringement claim" in inventory


def test_the_build_instructions_create_the_environment_they_then_use(readme):
    """The desktop build ships this checkout's .venv, and the README used to
    assume it already existed."""
    build_section = readme.split("## Building from Source", 1)[1].split("\n## ", 1)[0]
    assert "python3 -m venv .venv" in build_section
    assert "requirements.lock" in build_section
    assert "npm ci" in build_section
    assert "npm test" in build_section


def test_the_generated_token_table_is_documented_as_generated(readme):
    assert "tools/gen_token_table.py" in readme
