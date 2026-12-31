"""Release metadata the desktop updater can actually verify — FIX-015.

The shell refuses to download an asset without a published size and sha256,
so the backend must not hand it one: an asset GitHub describes incompletely is
dropped here, and the COUNT of those is reported, because "no package for your
platform" and "no package we could verify" need different answers.

The download/staging half runs under `node --test`; it is executed from here
so one command covers both sides.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.main as main                       # noqa: E402

JS_TESTS = Path(__file__).resolve().parent / "electron" / "updater.test.js"

DIGEST = "sha256:" + "a" * 64
ASSET = {"name": "cinesort_9_amd64.deb",
         "browser_download_url": "https://github.com/x/y/releases/download/v9/cinesort_9_amd64.deb",
         "size": 99466724, "digest": DIGEST}


def test_the_download_and_staging_rules_actually_run():
    """electron/updater.js's suite, executed — not read."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; run `node --test` where it is")

    result = subprocess.run([node, "--test", str(JS_TESTS)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "# fail 0" in result.stdout


# ── one asset at a time ──────────────────────────────────────────────────

def test_a_complete_asset_is_passed_through():
    out = main._verifiable_asset(ASSET)
    assert out == {"name": ASSET["name"], "url": ASSET["browser_download_url"],
                   "size": 99466724, "digest": DIGEST.lower()}


def test_the_digest_is_normalized_to_lower_case():
    asset = {**ASSET, "digest": "SHA256:" + "A" * 64}
    assert main._verifiable_asset(asset)["digest"] == "sha256:" + "a" * 64


@pytest.mark.parametrize("field, value", [
    ("digest", None),                 # a release from before GitHub published them
    ("digest", ""),
    ("digest", "md5:" + "a" * 32),    # not the algorithm the updater checks
    ("digest", "sha256:tooshort"),
    ("digest", "a" * 64),             # unprefixed: not what the API returns
    ("size", None),
    ("size", 0),
    ("size", -1),
    ("size", "99466724"),             # a string size would compare false forever
    ("size", True),                   # bool is an int in Python; not a size
    ("name", None),
    ("browser_download_url", None),
])
def test_an_asset_that_cannot_be_verified_is_dropped(field, value):
    assert main._verifiable_asset({**ASSET, field: value}) is None


# ── the endpoint's payload ───────────────────────────────────────────────

class StubResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class StubClient:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        return StubResponse(self._payload)


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    monkeypatch.delenv("CINESORT_UPDATE_CHECK", raising=False)
    main._update_cache.update(checked_at=0.0, result=None, failed=False)
    yield
    main._update_cache.update(checked_at=0.0, result=None, failed=False)


def release(assets):
    return {"tag_name": "v99.0.0", "html_url": "https://github.com/x/y/releases/tag/v99.0.0",
            "assets": assets}


def check(monkeypatch, assets):
    monkeypatch.setattr(main.httpx, "AsyncClient",
                        lambda **kwargs: StubClient(release(assets)))
    import asyncio
    update, failed = asyncio.run(main._check_update(force=True))
    assert failed is False
    return update


def test_only_verifiable_assets_are_offered(monkeypatch):
    update = check(monkeypatch, [ASSET, {**ASSET, "name": "old.deb", "digest": None}])

    assert [a["name"] for a in update["assets"]] == ["cinesort_9_amd64.deb"]
    assert update["unverified_assets"] == 1


def test_a_release_whose_assets_all_lack_checksums_offers_none(monkeypatch):
    update = check(monkeypatch, [{**ASSET, "digest": None},
                                 {**ASSET, "name": "b.rpm", "size": None}])

    assert update["assets"] == []
    assert update["unverified_assets"] == 2
    # The release itself is still announced — the user can install by hand.
    assert update["latest"] == "99.0.0"
    assert update["url"].endswith("v99.0.0")


def test_a_fully_described_release_reports_nothing_unverified(monkeypatch):
    update = check(monkeypatch, [ASSET])

    assert len(update["assets"]) == 1
    assert update["unverified_assets"] == 0


def test_junk_in_the_asset_list_does_not_break_the_check(monkeypatch):
    update = check(monkeypatch, [None, "not an asset", 7, ASSET])

    assert [a["name"] for a in update["assets"]] == ["cinesort_9_amd64.deb"]
    assert update["unverified_assets"] == 0      # non-dicts are not assets at all


@pytest.mark.parametrize("tag, expected", [(None, "failed"), ("bad", "failed"),
                                            ("v99.0.0", "newer"), ("v0.0.1", "current")])
def test_overlapping_version_checks_share_the_final_answer(monkeypatch, tag, expected):
    import asyncio
    calls = []

    class Slow(StubClient):
        async def get(self, url):
            calls.append(url)
            await asyncio.sleep(.03)
            if tag is None:
                raise OSError("offline")
            return StubResponse({"tag_name": tag})

    monkeypatch.setattr(main.httpx, "AsyncClient", lambda **kwargs: Slow(None))

    async def run():
        auto, forced = await asyncio.gather(main.get_version(False), main.get_version(True))
        assert auto == forced == await main.get_version(True)
        assert auto["check_state"] == expected
        assert bool(auto.get("check_failed")) == (expected == "failed")
        assert len(calls) == 1
        main._update_cache["checked_at"] -= 60
        assert await main.get_version(False) == auto
        assert len(calls) == 1
        await main.get_version(True)
        assert len(calls) == 2
        monkeypatch.setenv("CINESORT_UPDATE_CHECK", "0")
        for force in (True, False):
            result = await main.get_version(force)
            assert result["check_disabled"] and result["check_state"] == "disabled"
            assert result["update"] is None
        assert len(calls) == 2
    asyncio.run(run())
