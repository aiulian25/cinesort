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

from conftest import LOOPBACK_BASE_URL          # noqa: E402

import app.main as main                                          # noqa: E402
from app.core.detector import (                                  # noqa: E402
    AUDIO_EXTENSIONS, SUBTITLE_EXTENSIONS, VIDEO_EXTENSIONS,
)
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
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL)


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
