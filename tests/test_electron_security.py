"""The desktop shell's trust boundary, from the Python suite — FIX-006.

The shell holds authority the page does not: native pickers, the OS file
manager, a package install under polkit. Three things decide who gets it —
which URL the window may be at, which frame an IPC call came from, and whether
the process answering on the chosen port is actually ours.

The predicates run under `node --test`; the handshake with the backend is
checked here, because both halves have to agree or the app never starts.
"""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                          # noqa: E402
from app.core.auth import instance_id            # noqa: E402

ELECTRON = Path(__file__).resolve().parent.parent / "electron"
MAIN_JS = ELECTRON / "main.js"
JS_TESTS = Path(__file__).resolve().parent / "electron" / "security.test.js"

# Every privileged bridge the preload exposes, by channel.
IPC_CHANNELS = ("dialog:open", "shell:showItem", "shell:openExternal", "shell:openHelp",
                "update:supports",
                "update:download", "update:install", "update:pending", "update:restart", "tray:set")


def test_the_shell_trust_rules_actually_run():
    """The predicate suite for electron/security.js, executed — not read."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; run `node --test` where it is")

    result = subprocess.run([node, "--test", str(JS_TESTS)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "# fail 0" in result.stdout


def test_both_halves_of_the_readiness_handshake_agree(monkeypatch):
    """The shell will not accept a backend whose digest it cannot reproduce, so
    a mismatch between these two implementations is a desktop app that never
    finishes starting."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")

    token = "a-token-for-this-launch"
    monkeypatch.setenv("CINESORT_TOKEN", token)
    from_node = subprocess.run(
        [node, "-e",
         f'process.stdout.write(require({str(ELECTRON / "security.js")!r})'
         f'.instanceId({token!r}))'],
        capture_output=True, text=True, timeout=60)

    assert from_node.returncode == 0, from_node.stderr
    assert from_node.stdout == instance_id()
    assert re.fullmatch(r"[0-9a-f]{32}", from_node.stdout)


def test_the_health_endpoint_carries_the_instance_digest(monkeypatch):
    monkeypatch.setenv("CINESORT_TOKEN", "a-token-for-this-launch")
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    payload = client.get("/api/health").json()

    assert payload == {"status": "ok", "instance": instance_id()}
    # One-way: the token itself must never travel.
    assert "a-token-for-this-launch" not in json.dumps(payload)


def test_the_digest_is_empty_when_no_token_is_configured(monkeypatch):
    """A server deployment without a token still answers the container probe."""
    monkeypatch.delenv("CINESORT_TOKEN", raising=False)
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    assert client.get("/api/health").json() == {"status": "ok", "instance": ""}


def test_every_privileged_channel_validates_its_sender():
    """Electron delivers an IPC call from whatever frame made it. A handler
    added without this check is a native capability handed to any frame."""
    source = MAIN_JS.read_text()
    missing = []
    for channel in IPC_CHANNELS:
        start = source.index(f'ipcMain.handle("{channel}"')
        # The guard has to be the first thing the handler does.
        body = source[start:start + 400]
        if "fromOwnPage(" not in body.split("\n")[1] + body.split("\n")[2]:
            missing.append(channel)

    assert missing == [], f"IPC handlers without a sender check: {missing}"


def test_every_ipc_handler_is_one_of_the_known_channels():
    """A new channel is a new capability; it should be a deliberate addition to
    this list, not a silent one."""
    found = set(re.findall(r'ipcMain\.handle\("([^"]+)"', MAIN_JS.read_text()))
    assert found == set(IPC_CHANNELS)


def test_navigation_is_locked_down_for_every_web_contents():
    source = MAIN_JS.read_text()
    for guard in ("will-navigate", "setWindowOpenHandler",
                  "will-attach-webview", "will-frame-navigate"):
        assert guard in source, guard
    # Registered once for all contents rather than per window, so a window
    # added later cannot be added without it.
    assert 'app.on("web-contents-created"' in source


def test_the_sandbox_is_not_disabled_unconditionally():
    """The deb and rpm postinst make chrome-sandbox setuid root; disabling the
    sandbox regardless threw that away."""
    source = MAIN_JS.read_text()
    assert "sandboxStatus(" in source
    disable = source.index('appendSwitch("no-sandbox")')
    decision = source.index("sandboxStatus(")
    assert decision < disable, "the flag is appended before the capability check"
    assert "sandbox: true" in source


def test_the_desktop_entry_only_gets_the_flag_as_a_fallback():
    postinst = (Path(__file__).resolve().parent.parent
                / "build" / "postinst.sh").read_text()
    assert 'SANDBOX_READY=yes' in postinst
    assert '[ -u "$CHROME_SANDBOX" ]' in postinst
    # The old script added --no-sandbox whenever it was absent, which undid the
    # chmod above it. Now the branch that adds it sits inside the fallback.
    guard = postinst.index('if [ "$SANDBOX_READY" = "yes" ]')
    flag_add = postinst.index("--no-sandbox\\2|", guard)
    assert guard < flag_add
