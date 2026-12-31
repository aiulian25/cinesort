"""The Python runtime a desktop package ships, and who resolves it — FIX-016.

The shell's runtime decisions live in `electron/runtime.js` and run under
`node --test`; they are executed from here so one command covers both halves.
What this file checks on its own is the packaging contract they depend on: the
dependency set is pinned (an unpinned one makes the fingerprint and every
repair meaningless), the build declares what the bundled runtime actually is,
and the GUI and the CLI resolve it the same way instead of the CLI assuming
the packaged venv — which is how an arm64 install ended up with a working
window and a broken `cinesort-cli`.
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

JS_TESTS = ROOT / "tests" / "electron" / "runtime.test.js"
RUNTIME_JS = ROOT / "electron" / "runtime.js"
MAIN_JS = ROOT / "electron" / "main.js"
POSTINST = ROOT / "build" / "postinst.sh"
CLI_SHIM = ROOT / "build" / "cinesort-cli"
REQUIREMENTS = ROOT / "requirements.txt"
PACKAGE_JSON = ROOT / "package.json"

# Everything the backend imports at startup. The shell probes exactly this set
# before it will use a runtime; the CLI shim has to probe the same one.
REQUIRED_IMPORTS = ("pydantic_core", "uvicorn", "httpx", "fastapi")


def test_the_runtime_rules_actually_run():
    """electron/runtime.js's suite, executed — not read."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; run `node --test` where it is")

    result = subprocess.run([node, "--test", str(JS_TESTS)],
                            capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "# fail 0" in result.stdout


# ── the dependency set is an input, so it has to be exact ────────────────

def requirement_lines():
    return [line.strip() for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")]


def test_every_production_dependency_is_pinned():
    """A range cannot be fingerprinted and cannot be reproduced: two machines
    "satisfying" it may hold different code, and a repair built from it is not
    the environment the app was tested against."""
    assert requirement_lines(), "requirements.txt lists nothing"
    for line in requirement_lines():
        assert re.match(r"^[A-Za-z0-9._-]+(\[[a-z0-9,-]+\])?==[0-9][0-9A-Za-z.+-]*$", line), line


def test_the_pins_are_what_this_tree_runs():
    """A pin nobody checks is a comment. These are the versions the suite
    passes against, so a bump that forgets the bundled venv is caught here."""
    import importlib.metadata as metadata
    for line in requirement_lines():
        name, version = line.split("==")
        name = name.split("[")[0]
        assert metadata.version(name) == version, f"{name} installed != pinned {version}"


# ── the build declares what it is shipping ───────────────────────────────

def test_the_build_describes_its_bundled_runtime():
    config = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))["build"]
    assert config["beforePack"] == "build/before-pack.js"
    assert (ROOT / "build" / "before-pack.js").is_file()
    # The manifest is written into .venv, which is copied wholesale, so the
    # package carries the description with the runtime it describes.
    bundled = [entry for entry in config["extraResources"] if entry["from"] == ".venv"]
    assert bundled and bundled[0]["to"] == "venv"
    assert bundled[0]["filter"] == ["**/*"]


def test_the_hook_records_the_architecture_actually_bundled(tmp_path):
    """Run the hook against a venv whose extensions say aarch64 while the
    target is x64: it must record what is THERE, and say so."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")

    venv = tmp_path / ".venv"
    packages = venv / "lib" / "python3.14" / "site-packages" / "pydantic_core"
    packages.mkdir(parents=True)
    (packages / "_pydantic_core.cpython-314-aarch64-linux-gnu.so").write_bytes(b"")
    (tmp_path / "requirements.txt").write_text("fastapi==0.141.1\n", encoding="utf-8")
    # The hook resolves .venv and requirements.txt relative to its own
    # directory, so it runs from a copy of build/ beside this fixture.
    build = tmp_path / "build"
    build.mkdir()
    shutil.copy(ROOT / "build" / "before-pack.js", build / "before-pack.js")
    electron = tmp_path / "electron"
    electron.mkdir()
    shutil.copy(RUNTIME_JS, electron / "runtime.js")

    result = subprocess.run(
        [node, "-e", "require('./build/before-pack.js').default({arch: 1})"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stdout + result.stderr
    manifest = json.loads((venv / "cinesort-runtime.json").read_text(encoding="utf-8"))
    assert manifest["arch"] == "arm64"          # what is on disk
    assert manifest["builtFor"] == "x64"        # what was being packaged
    assert manifest["python"] == {"major": 3, "minor": 14}
    assert "aarch64" in result.stderr + result.stdout     # and it warns


# ── one resolver, no divergence ──────────────────────────────────────────

def test_the_cli_passthrough_asks_the_shared_resolver():
    """`--cli` used to take the packaged venv whenever that file existed."""
    source = MAIN_JS.read_text(encoding="utf-8")
    cli_block = source[:source.index("// ── Linux sandbox")]

    assert "resolveExistingRuntime" in cli_block
    assert 'require("./runtime.js")' in cli_block
    # The old shortcut is gone: no hand-built path into resources/venv.
    assert '"venv", "bin", "python3"' not in cli_block


def test_the_packaged_cli_shim_probes_the_same_imports():
    """The shim runs directly under the system shell, so it cannot call
    runtime.js — but it must make the same decision in the same order."""
    shim = CLI_SHIM.read_text(encoding="utf-8")
    assert '"$py" -I -B "$resources/app/app/runtime_probe.py" "$resources/requirements.txt"' in shim
    probe = (ROOT / "app/runtime_probe.py").read_text()
    for module in REQUIRED_IMPORTS:
        assert module in probe, f"{module} is not in the shim's probe"

    # The user-local runtime is tried first, for the same reason the app tries
    # it first: it only exists when the bundled one could not be used.
    user_venv = shim.index('$HOME/.local/share/cinesort/venv/bin/python3')
    packaged = shim.index("/opt/CineSort/resources/venv/bin/python3", user_venv)
    assert user_venv < packaged
    assert "no usable Python runtime" in shim


def test_the_shim_and_the_app_agree_on_where_a_repair_lives():
    """Two literals that have to match, in two languages."""
    assert '".local", "share", "cinesort", "venv"' in RUNTIME_JS.read_text(encoding="utf-8")
    assert '$HOME/.local/share/cinesort/venv' in CLI_SHIM.read_text(encoding="utf-8")


def test_the_post_install_never_runs_pip_as_root():
    """It used to rebuild the venv from the network during `dpkg --configure`.
    The app repairs its own runtime instead, unprivileged and retryable."""
    # Commands only: the script explains in prose why it no longer does this,
    # and a comment is not an install.
    commands = "\n".join(line for line in POSTINST.read_text(encoding="utf-8").splitlines()
                          if not line.lstrip().startswith("#"))
    assert "pip install" not in commands
    assert "venv --clear" not in commands
    shim = POSTINST.read_text(encoding="utf-8")
    # The no-network symlink repair is still there — that is what the
    # post-install can legitimately do.
    assert "fix_venv_symlinks" in shim
    assert "first" in shim and "launch" in shim        # and it says what will happen


# ── L-2: the root-run install script trusts only root's interpreters ─────

POSTINST = ROOT / "build" / "postinst.sh"


def _postinst_function(name: str) -> str:
    """One shell function, lifted out of postinst.sh — sourcing the script
    would run the install itself."""
    text = POSTINST.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.MULTILINE | re.DOTALL)
    assert match, f"{name} is no longer in postinst.sh"
    return match.group(0)


def _resolve_trusted(path) -> subprocess.CompletedProcess:
    script = _postinst_function("resolve_trusted_executable") + f'\nresolve_trusted_executable "{path}"\n'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True)


SYSTEM_INTERPRETER = Path(shutil.which("python3") or "/usr/bin/python3").resolve()


@pytest.mark.skipif(SYSTEM_INTERPRETER.stat().st_uid != 0,
                    reason="this machine's python3 is not root-owned")
def test_the_systems_own_interpreter_is_trusted():
    result = _resolve_trusted(SYSTEM_INTERPRETER)

    assert result.returncode == 0
    assert result.stdout.strip() == str(SYSTEM_INTERPRETER)


def test_an_interpreter_an_ordinary_user_owns_is_not_trusted(tmp_path):
    """The planted python3: postinst runs as root, and this would have run
    with it at the next install or upgrade."""
    planted = tmp_path / "python3"
    planted.write_text("#!/bin/sh\ntouch /tmp/owned\n")
    planted.chmod(0o755)

    result = _resolve_trusted(planted)

    assert result.returncode != 0
    assert result.stdout == ""


@pytest.mark.skipif(SYSTEM_INTERPRETER.stat().st_uid != 0,
                    reason="this machine's python3 is not root-owned")
def test_a_link_is_answered_with_its_resolved_target(tmp_path):
    """Run the TARGET, never the link: a link in a writable folder could be
    re-pointed between the check and the execution."""
    link = tmp_path / "python3"
    link.symlink_to(SYSTEM_INTERPRETER)

    result = _resolve_trusted(link)

    assert result.returncode == 0
    assert result.stdout.strip() == str(SYSTEM_INTERPRETER)


def test_a_missing_or_non_executable_candidate_is_not_trusted(tmp_path):
    plain = tmp_path / "python3"
    plain.write_text("not a program")

    assert _resolve_trusted(tmp_path / "absent").returncode != 0
    assert _resolve_trusted(plain).returncode != 0


def test_every_interpreter_postinst_runs_goes_through_the_check():
    """No bare `[ -x "$candidate" ]` path to an interpreter may remain in the
    discovery: each one has to be resolved and trusted first."""
    discovery = _postinst_function("find_system_python")

    assert "resolve_trusted_executable" in discovery
    assert '[ -x "$candidate' not in discovery
    assert '[ -x "$generic' not in discovery


def test_package_shim_before_and_after_repair(tmp_path):
    import os

    resources = tmp_path / "package/resources"
    resources.mkdir(parents=True)
    (resources / "app").symlink_to(ROOT, target_is_directory=True)
    (resources / "requirements.txt").symlink_to(REQUIREMENTS)
    shim = tmp_path / "cinesort-cli"
    install = POSTINST.read_text().split("# ── Headless CLI launcher")[1].split("# Refresh icon")[0]
    (resources / "cinesort-cli").write_text(CLI_SHIM.read_text().replace("/opt/CineSort/resources", str(resources)))
    install = install[install.index("install -m"):].replace("/opt/CineSort/resources", str(resources))
    install = install.replace("/usr/bin/cinesort-cli", str(shim))
    cwd = tmp_path / "caller with spaces"
    cwd.mkdir()
    (cwd / "app.py").write_text("raise AssertionError('wrong import')")
    (cwd / "my films").mkdir()
    (cwd / "my films/Movie.2020.mkv").touch()
    env = {**os.environ, "HOME": str(tmp_path), "CINESORT_DATA_DIR": str(tmp_path / "data")}
    for repaired in (False, True):
        subprocess.run(["bash", "-ec", install], check=True, env=env)
        assert shim.is_file()
        if repaired:
            user = tmp_path / ".local/share/cinesort/venv"
            user.parent.mkdir(parents=True)
            user.symlink_to(ROOT / ".venv", target_is_directory=True)
        proc = subprocess.run([shim, "scan", "my films", "--json"], cwd=cwd, env=env,
                              capture_output=True, text=True, timeout=30)
        if not repaired:
            assert proc.returncode == 1 and "Launch the CineSort app" in proc.stderr
        else:
            assert proc.returncode == 0, proc.stderr
            assert json.loads(proc.stdout)["files"][0]["path"] == str(cwd / "my films/Movie.2020.mkv")


def test_native_launcher_upgrade_and_removal(tmp_path):
    launcher = tmp_path / "cli"
    launcher.write_text("installed")
    remove = (ROOT / "build/postrm.sh").read_text().split("if command")[0]
    remove = remove.replace("/usr/bin/cinesort-cli", str(launcher))
    for phase in ("upgrade", "1", "remove", "0"):
        subprocess.run(["bash", "-ec", remove, "postrm", phase], check=True)
        if phase in ("upgrade", "1"):
            assert launcher.read_text() == "installed"
        else:
            assert not launcher.exists()
            restore = (ROOT / "build/cli-posttrans.sh").read_text()
            restore = restore.replace("/usr/bin/cinesort-cli", str(launcher))
            restore = restore.replace("/opt/CineSort/resources/cinesort-cli", str(CLI_SHIM))
            subprocess.run(["sh", "-ec", restore], check=True)
            assert launcher.read_bytes() == CLI_SHIM.read_bytes()
