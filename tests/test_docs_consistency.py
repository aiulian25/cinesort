"""Documentation that drifts from the code it describes — FIX-031.

Every claim guarded here had already drifted when it was written: the README
advertised Electron 35 against a tree resolving 43.4.0, and a ~180 MB image
that measures 276 MB. A number in prose has nothing holding it to the thing
it describes, so the ones that CAN be derived from a manifest are derived
here instead of trusted.

The checks compare declarations. Artifact inspection, size measurements
and licence review are separate steps.
"""

import ast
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

# A provenance claim lives in a module's HEADER docstring ("ported from X"),
# which is where a reader looks for one. Keyed on the wording rather than on a
# vendor name, so a claim about any source cannot slip in unrecorded — and on
# the docstring rather than the whole file, because "derived from the audio"
# and "imported from a CSV" are ordinary English that appears in prose.
# \b matters: "imported from a CSV" contains "ported from".
ORIGIN_CLAIM = re.compile(
    r"\b(?:ported|adapted|translated|copied) from\b|\bbased on code\b",
    re.IGNORECASE)


@pytest.fixture(scope="module")
def readme() -> str:
    return README.read_text(encoding="utf-8")


def test_the_readme_names_the_electron_major_the_lock_resolves(readme):
    resolved = json.loads(PACKAGE_LOCK.read_text(encoding="utf-8"))
    major = resolved["packages"]["node_modules/electron"]["version"].split(".")[0]

    # The changelog legitimately names older versions in past-tense entries,
    # so only the current-state table is checked.
    table_row = next(line for line in readme.splitlines() if "**Desktop shell**" in line)
    assert f"Electron {major}" in table_row, f"tech stack says {table_row.strip()}, lock resolves {major}"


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
    """No module claims an external origin today — the logic is original work
    (docs/PROVENANCE.md section 1). If one ever does, it has to be recorded
    there in the same change, because the header is the only place a reader
    would otherwise see it."""
    inventory = PROVENANCE.read_text(encoding="utf-8")
    claiming = sorted(
        path.relative_to(ROOT).as_posix()
        for path in SOURCE_DIR.rglob("*.py")
        if ORIGIN_CLAIM.search(ast.get_docstring(
            ast.parse(path.read_text(encoding="utf-8"))) or "")
    )
    missing = [name for name in claiming if name not in inventory]
    assert not missing, f"modules claiming an external source but absent from docs/PROVENANCE.md: {missing}"


def test_the_inventory_still_disclaims_and_dates_itself():
    """It states a position on origin, so it must keep saying that it asserts
    no obligation and when it was last checked — an undated provenance file
    reads as a current claim however old it is."""
    inventory = PROVENANCE.read_text(encoding="utf-8")
    assert "makes no infringement claim" in inventory
    assert re.search(r"Last reviewed: \d{4}-\d{2}-\d{2}", inventory)


def test_the_inventory_records_every_redistributed_dependency():
    """Section 2 is the one a package maintainer acts on: the shipped Electron
    and the licence of every Python distribution inside the bundled venv."""
    inventory = PROVENANCE.read_text(encoding="utf-8")
    resolved = json.loads(PACKAGE_LOCK.read_text(encoding="utf-8"))
    electron = resolved["packages"]["node_modules/electron"]["version"]
    assert electron in inventory, f"PROVENANCE does not name the shipped Electron {electron}"
    builder = resolved["packages"]["node_modules/electron-builder"]["version"]
    assert f"`electron-builder` ({builder}," in inventory
    assert not missing_distributions(PROVENANCE)


def missing_distributions(path):
    def normalize(name):
        return re.sub(r"[-_.]+", "-", name.strip().lower())

    section = path.read_text().split("### The Python tree", 1)[1].split("### Deliberately", 1)[0]
    declared = {normalize(name) for row in section.splitlines() if row.startswith("| ")
                for name in row.split("|")[1].split(",")}
    lock = (ROOT / "requirements.lock").read_text()
    pinned = re.findall(r"^([\w.-]+)==", lock, re.M)
    assert pinned
    return set(map(normalize, pinned)) - declared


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


def test_missing_locked_declaration(tmp_path):
    copy = tmp_path / "inventory.md"
    copy.write_text(PROVENANCE.read_text().replace(", PyYAML,", ","))
    assert missing_distributions(copy) == {"pyyaml"}
