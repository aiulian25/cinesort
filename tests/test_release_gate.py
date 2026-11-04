"""The release gate, the tracked resolutions, and the test inventory.

None of this is application behavior — it is the machinery that decides what
reaches a user. It was all missing at once: `npm run release` built and
published without running a single test, the only record of which JavaScript
versions a build resolved was an ignored file, and the Python image installed
four pinned direct dependencies plus eighteen transitive ones chosen fresh on
every build.

These tests read the real manifests. They are cheap, and they fail the moment
somebody quietly removes a gate.
"""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGE_JSON = ROOT / "package.json"
LOCK_JSON = ROOT / "package-lock.json"
REQUIREMENTS = ROOT / "requirements.txt"
REQUIREMENTS_LOCK = ROOT / "requirements.lock"
GITIGNORE = ROOT / "gitignore".join(("." , ""))
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
TESTS_README = ROOT / "tests" / "README.md"

# Anything that pushes bytes to somewhere a user can reach them.
PUBLISHING_SCRIPTS = ("docker:release", "gh:upload")
GATE = "verify"


@pytest.fixture(scope="module")
def scripts() -> dict:
    return json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))["scripts"]


# ── the gate ─────────────────────────────────────────────────────────────

def test_the_gate_runs_the_whole_suite(scripts):
    assert "pytest" in scripts["test:python"]
    assert "node --test" in scripts["test:node"]
    assert scripts[GATE] == "npm test"
    assert "test:python" in scripts["test"] and "test:node" in scripts["test"]


@pytest.mark.parametrize("script", PUBLISHING_SCRIPTS)
def test_every_publishing_step_is_gated_on_its_own(scripts, script):
    """npm runs `pre<name>` before `<name>`, so the gate holds even when a
    half-finished release is finished one command at a time — which is
    exactly how an ungated upload used to happen."""
    assert scripts[f"pre{script}"] == f"npm run {GATE}"


def test_the_release_fails_before_it_builds_anything(scripts):
    assert scripts["release"].startswith(f"npm run {GATE} && ")
    for script in PUBLISHING_SCRIPTS:
        assert script in scripts["release"]


# ── tracked resolutions ──────────────────────────────────────────────────

def test_the_javascript_lock_is_tracked_and_matches_the_manifest():
    ignored = GITIGNORE.read_text(encoding="utf-8").splitlines()
    assert "package-lock.json" not in [line.strip() for line in ignored]
    assert "package.json" not in [line.strip() for line in ignored]

    lock = json.loads(LOCK_JSON.read_text(encoding="utf-8"))
    manifest = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    assert lock["version"] == manifest["version"], "the lock is stale"
    assert lock["lockfileVersion"] >= 2


def test_the_python_lock_covers_every_direct_requirement():
    direct = dict(re.findall(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?==(\S+)",
                             REQUIREMENTS.read_text(encoding="utf-8"), re.MULTILINE))
    assert direct, "requirements.txt has no pinned direct dependencies"

    locked = dict(re.findall(r"^([A-Za-z0-9_.-]+)==(\S+?)\s*\\?$",
                             REQUIREMENTS_LOCK.read_text(encoding="utf-8"), re.MULTILINE))
    for name, version in direct.items():
        assert locked.get(name) == version, f"{name} is {locked.get(name)} in the lock, {version} in requirements.txt"


def test_every_locked_version_carries_a_hash():
    """--require-hashes is only worth anything if nothing slipped through
    without one."""
    text = REQUIREMENTS_LOCK.read_text(encoding="utf-8")
    entries = re.findall(r"^([A-Za-z0-9_.-]+==\S+?)\s*\\\n((?:\s+--hash=sha256:[0-9a-f]{64}\s*\\?\n)+)",
                         text, re.MULTILINE)
    assert len(entries) >= len(re.findall(r"^[A-Za-z0-9_.-]+==", text, re.MULTILINE))
    for pin, hashes in entries:
        assert "--hash=sha256:" in hashes, pin


def test_the_image_installs_from_the_lock_and_refuses_unhashed_files():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--require-hashes -r requirements.lock" in dockerfile
    assert "pip install --no-cache-dir -r requirements.txt" not in dockerfile


# ── CI ───────────────────────────────────────────────────────────────────

def test_continuous_integration_runs_the_same_gates():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "pytest tests/ -q" in workflow
    assert "node --test" in workflow
    assert "--require-hashes -r requirements.lock" in workflow
    assert "docker build" in workflow


# ── inventory ────────────────────────────────────────────────────────────

def test_every_test_file_is_listed_in_the_tests_readme():
    """A table that documents three of thirty files is worse than none: it
    reads as the whole list."""
    documented = TESTS_README.read_text(encoding="utf-8")
    suites = sorted(p.name for p in (ROOT / "tests").glob("test_*.py"))
    suites += sorted(p.name for p in (ROOT / "tests").glob("*.sh"))
    suites += sorted(f"{p.parent.name}/{p.name}"
                     for p in (ROOT / "tests").glob("*/*.test.js"))
    missing = [name for name in suites if name not in documented]
    assert not missing, f"undocumented test files: {missing}"
