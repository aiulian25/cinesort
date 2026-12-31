"""The server-side file browser.

Three things are being held in place here. The picker's media filter has to
agree with what the scanner accepts — it published video and subtitles while
the scanner also takes audio, so "Media only" hid files the very next click
would have renamed. A listing has to run off the event loop, because one slow
share otherwise stalls progress, health and an in-flight match for everyone.
And a listing has to be bounded and say so, rather than presenting the first
slice of a 50,000-entry share as the whole folder.

Every test builds its own tree under tmp_path and points the allow-list at it,
so nothing here touches a real media directory.
"""

import asyncio
import contextlib
import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                                          # noqa: E402
from app.core.detector import (                                  # noqa: E402
    AUDIO_EXTENSIONS, SUBTITLE_EXTENSIONS, VIDEO_EXTENSIONS,
)
from app.core import scope                                   # noqa: E402
from app.core.scope import BROWSE_ROOTS_VAR                      # noqa: E402

SLOW_LISTING_SECONDS = 0.4
TICK_SECONDS = 0.01


@pytest.fixture
def root(monkeypatch, tmp_path):
    """A browsable root of its own, so no test can reach a real library."""
    monkeypatch.setenv(BROWSE_ROOTS_VAR, str(tmp_path))
    return tmp_path


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def browse(client, path):
    response = client.get("/api/browse", params={"path": str(path)})
    assert response.status_code == 200, response.text
    return response.json()


def names(payload):
    return [item["name"] for item in payload["items"]]


# ── the media contract ───────────────────────────────────────────────────

def test_the_media_filter_offers_everything_the_scanner_accepts(client):
    """The scanner takes audio and matches it through MusicBrainz, so a picker
    that filters audio out is hiding supported files."""
    offered = set(client.get("/api/browse-roots").json()["media_extensions"])

    assert AUDIO_EXTENSIONS <= offered
    assert VIDEO_EXTENSIONS <= offered
    assert SUBTITLE_EXTENSIONS <= offered


@pytest.mark.parametrize("filename", ["Song.flac", "Song.mp3", "Song.m4a"])
def test_an_audio_file_passes_the_media_filter(client, filename):
    offered = set(client.get("/api/browse-roots").json()["media_extensions"])
    assert os.path.splitext(filename)[1] in offered


# ── listing behavior ─────────────────────────────────────────────────────

def test_directories_come_first_then_files_by_name(client, root):
    (root / "zeta").mkdir()
    (root / "Alpha").mkdir()
    (root / "b.mkv").touch()
    (root / "A.mkv").touch()

    assert names(browse(client, root)) == ["Alpha", "zeta", "A.mkv", "b.mkv"]


def test_a_file_reports_its_size_and_a_directory_does_not(client, root):
    (root / "film.mkv").write_bytes(b"x" * 11)
    (root / "season").mkdir()

    sizes = {item["name"]: item["size"] for item in browse(client, root)["items"]}
    assert sizes == {"film.mkv": 11, "season": None}


def test_a_child_that_disappears_mid_listing_does_not_cost_the_folder(client, root, monkeypatch):
    """A folder being written while it is browsed is normal, not an error."""
    (root / "keep.mkv").touch()
    (root / "vanishing.mkv").touch()

    real_scandir = os.scandir

    def scandir_then_delete(*args, **kwargs):
        with real_scandir(*args, **kwargs) as scan:
            entries = list(scan)
        (root / "vanishing.mkv").unlink()
        return contextlib.nullcontext(entries)

    monkeypatch.setattr(main.os, "scandir", scandir_then_delete)

    assert names(browse(client, root)) == ["keep.mkv"]


def test_a_broken_symlink_is_skipped_rather_than_raised(client, root):
    (root / "real.mkv").touch()
    (root / "dangling.mkv").symlink_to(root / "gone.mkv")

    assert names(browse(client, root)) == ["real.mkv"]


def test_an_unreadable_directory_is_a_refusal_not_a_crash(client, root):
    locked = root / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        assert client.get("/api/browse", params={"path": str(locked)}).status_code == 403
    finally:
        locked.chmod(0o700)


# ── bounds ───────────────────────────────────────────────────────────────

def test_a_huge_directory_is_capped_and_says_so(client, root, monkeypatch):
    monkeypatch.setattr(main, "BROWSE_ENTRY_LIMIT", 5)
    for index in range(12):
        (root / f"file{index:03d}.mkv").touch()

    payload = browse(client, root)

    assert len(payload["items"]) == 5
    assert payload["total"] == 12
    assert payload["limit"] == 5
    assert payload["truncated"] is True


def test_a_folder_within_the_limit_is_not_reported_as_partial(client, root):
    (root / "one.mkv").touch()

    payload = browse(client, root)
    assert payload["truncated"] is False
    assert payload["total"] == 1


def test_the_parent_link_is_not_counted_against_the_limit(client, root):
    child = root / "season"
    child.mkdir()
    (child / "one.mkv").touch()

    payload = browse(client, child)
    assert payload["items"][0]["name"] == ".."
    assert payload["total"] == 1


# ── responsiveness ───────────────────────────────────────────────────────

def test_a_slow_listing_leaves_the_event_loop_free(root, monkeypatch):
    """The point of the worker thread, measured rather than asserted by shape.

    A listing that blocks the loop for SLOW_LISTING_SECONDS stops every other
    request for that long — progress, health, cancellation. The ticker counts
    how many times the loop got to run while the listing was in flight: on the
    loop thread that number is 0.
    """
    (root / "one.mkv").touch()
    real_scandir = os.scandir

    def slow_scandir(*args, **kwargs):
        time.sleep(SLOW_LISTING_SECONDS)
        with real_scandir(*args, **kwargs) as scan:
            return contextlib.nullcontext(list(scan))

    monkeypatch.setattr(main.os, "scandir", slow_scandir)

    async def measure():
        ticks = 0
        listing = asyncio.ensure_future(main.browse_directory(path=str(root)))
        while not listing.done():
            await asyncio.sleep(TICK_SECONDS)
            ticks += 1
        return ticks, await listing

    ticks, payload = asyncio.run(measure())

    assert ticks > 1, f"the loop only ran {ticks} time(s) during the listing"
    assert names(payload) == ["one.mkv"]


# ── nothing mounted: a real answer, not a 500 ────────────────────────────

@pytest.fixture
def nothing_mounted(monkeypatch, tmp_path):
    """A host with no media volume — which is most CI machines, and any
    deployment before the first `-v` is added."""
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(tmp_path / "absent"),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "absent-either"))
    monkeypatch.delenv(scope.BROWSE_ROOTS_VAR, raising=False)
    assert scope.browse_roots() == []


def test_the_roots_endpoint_answers_when_nothing_is_mounted(client, nothing_mounted):
    """An empty root list became possible when roots stopped being the
    conventional parents and started being what is mounted. Both browse
    endpoints indexed roots[0] unconditionally, so a host with no library
    answered 500 — and every test that merely READ this endpoint failed with
    IndexError, which is how CI caught it on a machine with no /mnt."""
    body = client.get("/api/browse-roots").json()

    assert body["shortcuts"] == []
    assert body["default_path"] == ""
    assert "No media library is mounted" in body["note"]
    # The media-extension contract still has to be served: it is what the
    # "media only" filter is built from, and it does not depend on a mount.
    assert body["media_extensions"]


def test_browsing_with_nothing_mounted_says_so(client, nothing_mounted):
    response = client.get("/api/browse")

    assert response.status_code == 404
    assert "No media library is mounted" in response.json()["detail"]


def test_browsing_a_named_path_with_nothing_mounted_says_so(client, nothing_mounted):
    response = client.get("/api/browse", params={"path": "/tmp"})

    assert response.status_code == 404
    assert "CINESORT_BROWSE_ROOTS" in response.json()["detail"]


def test_a_note_is_absent_once_something_is_mounted(client, monkeypatch, tmp_path):
    """The note is for the empty case only — it must not nag a working one."""
    library = tmp_path / "mnt" / "disk1" / "media"
    library.mkdir(parents=True)
    monkeypatch.setattr(scope, "MOUNT_PARENTS", (str(tmp_path / "mnt"),))
    monkeypatch.setattr(scope, "MOUNT_TABLE", str(tmp_path / "mounts"))
    (tmp_path / "mounts").write_text(f"/dev/sdb1 {library} ext4 rw 0 0\n")
    monkeypatch.delenv(scope.BROWSE_ROOTS_VAR, raising=False)

    body = client.get("/api/browse-roots").json()

    assert body["default_path"] == str(library)
    assert body["note"] == ""


# ── M-3: a root that is itself a symlink ─────────────────────────────────

@pytest.fixture
def symlinked_root(monkeypatch, tmp_path):
    """/media -> /srv/media, the layout the README promises works."""
    real = tmp_path / "srv" / "media"
    (real / "Season 01").mkdir(parents=True)
    (real / "Season 01" / "ep1.mkv").write_bytes(b"x")
    link = tmp_path / "media"
    link.symlink_to(real)
    monkeypatch.setenv(BROWSE_ROOTS_VAR, str(link))
    return link, real


def test_a_folder_inside_a_symlinked_root_can_be_opened(client, symlinked_root):
    """The browser compared a resolved path with unresolved roots, so every
    folder under a symlinked root was judged outside and bounced back to the
    root: listable one level deep and no further."""
    link, real = symlinked_root

    body = client.get("/api/browse", params={"path": str(link / "Season 01")}).json()

    assert body["path"] == str(real / "Season 01")
    assert [item["name"] for item in body["items"]] == ["..", "ep1.mkv"]


def test_a_symlinked_root_still_contains_the_browser(client, symlinked_root, tmp_path):
    """Resolving the roots must not widen them: a folder beside the real
    target is still outside and still bounced to the root."""
    _, real = symlinked_root
    beside = tmp_path / "srv" / "other"
    beside.mkdir()

    body = client.get("/api/browse", params={"path": str(beside)}).json()

    assert body["path"] == str(real)


def test_the_root_of_a_symlinked_root_offers_no_way_up(client, symlinked_root):
    link, _ = symlinked_root

    body = client.get("/api/browse", params={"path": str(link)}).json()

    assert ".." not in [item["name"] for item in body["items"]]


@pytest.mark.parametrize("case", ["roots", "browse", "scan", "match", "missing"])
def test_health_during_path_checks(root, monkeypatch, case):
    import httpx

    target = root / ("absent" if case == "missing" else "library")
    if case != "missing":
        target.mkdir()
    route = {"roots": "browse-roots", "missing": "match"}.get(case, case)
    endpoint = "/api/" + route
    obj, name = ((main, "browse_roots") if case == "roots" else
                 ((Path, "resolve") if case in ("browse", "match") else (os, "stat")))
    original = getattr(obj, name)
    started = []

    def delayed(*args, **kwargs):
        if not started and (case == "roots" or str(args[0]) == str(target)):
            started.append(time.monotonic())
            time.sleep(.3)
        return original(*args, **kwargs)

    monkeypatch.setattr(obj, name, delayed)

    async def run():
        transport = httpx.ASGITransport(app=main.app, client=LOOPBACK_CLIENT)
        async with httpx.AsyncClient(transport=transport, base_url=LOOPBACK_BASE_URL) as api:
            before = time.monotonic()
            assert (await api.get("/api/health")).status_code == 200
            control = time.monotonic() - before
            if route == "match":
                call = api.post(endpoint, json={"files": [{"path": str(root / "Film.2020.mkv")}],
                                                  "output_dir": str(target)})
            elif route == "scan":
                call = api.post(endpoint, json={"path": str(target)})
            else:
                call = api.get(endpoint, params={"path": str(target)})
            task = asyncio.create_task(call)
            while not started and not task.done():
                await asyncio.sleep(.005)
            assert (await api.get("/api/health")).status_code == 200
            elapsed = time.monotonic() - started[0] if started else float("inf")
            cancel = None
            if case in ("scan", "match"):
                busy = await api.post("/api/scan", json={"path": str(root)})
                cancel = await api.post(endpoint + "-cancel")
            response = await task
            print(case, "control and delayed health (ms)", round(control*1000, 2),
                  round(elapsed*1000, 2))
            assert response.status_code == (422 if case == "missing" else 200), response.text
            if case == "missing":
                assert response.json()["detail"][0]["loc"] == ["body", "output_dir"]
            assert elapsed < .2
            if cancel is not None:
                assert busy.status_code == 409 and cancel.json()["ok"]
                if case == "scan":
                    assert response.json()["cancelled"]
                else:
                    assert "Cancelled" in response.json()["results"][0]["reason"]

    asyncio.run(run())
