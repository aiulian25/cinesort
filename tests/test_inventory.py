"""A read-only look at a library — FEAT-008.

Scan-and-review answers "what shall I do with these files". This answers
"what is in here, and what looks wrong with it", before deciding to change
anything — so the properties that matter are about restraint:

  * **it changes nothing**, and opens no media file;
  * **a missing mount is not a deleted folder.** An empty mountpoint is the
    symptom of a volume that failed to mount, and reporting "0 files" as if
    the library were empty is how somebody reorganizes nothing and believes
    they are done;
  * **it does not guess.** No missing-episode claim, because knowing what a
    season contains means asking a provider about every show and being wrong
    about specials, two-parters and regional orders.
"""

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                      # noqa: E402

import app.main as main                                     # noqa: E402
from app.core import inventory                              # noqa: E402
from app.core.scope import BROWSE_ROOTS_VAR                 # noqa: E402


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setenv(BROWSE_ROOTS_VAR, str(tmp_path))
    main.inventory_progress.update(active=False, seen=0, cancel_requested=False)


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def make(path: Path, content: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def take(root: Path, **kwargs) -> dict:
    files = inventory.walk(root, **kwargs)
    return inventory.observe(root, files)


def kinds(result: dict, kind: str) -> list[str]:
    return [Path(o["path"]).name for o in result["observations"] if o["kind"] == kind]


# ── what it sees ─────────────────────────────────────────────────────────

def test_it_reports_what_each_media_file_is(tmp_path):
    make(tmp_path / "Show" / "Show.S01E01.mkv")
    make(tmp_path / "Film (2010)" / "Film (2010).mkv")

    result = take(tmp_path)

    types = {Path(f["path"]).name: f["media_type"] for f in result["files"]}
    assert types["Show.S01E01.mkv"] == "series"
    assert types["Film (2010).mkv"] == "movie"
    assert result["summary"]["media"] == 2


def test_it_counts_what_it_found(tmp_path):
    for index in range(3):
        make(tmp_path / "Show" / f"Show.S01E0{index}.mkv", b"xyz")

    summary = take(tmp_path)["summary"]

    assert summary["files"] == 3
    assert summary["by_type"] == {"series": 3}
    assert summary["total_size"] == 9


# ── broken links ─────────────────────────────────────────────────────────

def test_a_link_whose_target_is_gone_is_reported(tmp_path):
    """A scan shows this as an ordinary row and a rename carries it along."""
    target = make(tmp_path / "real" / "Show.S01E01.mkv")
    link = tmp_path / "library" / "Show.S01E01.mkv"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    target.unlink()

    result = take(tmp_path)

    assert kinds(result, inventory.BROKEN_LINK) == ["Show.S01E01.mkv"]


def test_a_link_that_still_works_is_not_reported(tmp_path):
    target = make(tmp_path / "real" / "Show.S01E01.mkv")
    link = tmp_path / "library" / "Show.S01E01.mkv"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    result = take(tmp_path)

    assert kinds(result, inventory.BROKEN_LINK) == []
    assert any(f["is_link"] for f in result["files"])


# ── companions ───────────────────────────────────────────────────────────

def test_a_subtitle_with_no_video_is_reported(tmp_path):
    make(tmp_path / "Show" / "Show.S01E01.mkv")
    make(tmp_path / "Show" / "Show.S01E99.srt")

    assert kinds(take(tmp_path), inventory.ORPHAN_COMPANION) == ["Show.S01E99.srt"]


def test_a_subtitle_beside_its_video_is_not_reported(tmp_path):
    make(tmp_path / "Show" / "Show.S01E01.mkv")
    make(tmp_path / "Show" / "Show.S01E01.srt")
    make(tmp_path / "Show" / "Show.S01E01.en.srt")

    assert kinds(take(tmp_path), inventory.ORPHAN_COMPANION) == []


def test_folder_artwork_belongs_to_the_folder_not_to_a_file(tmp_path):
    make(tmp_path / "Film (2010)" / "Film (2010).mkv")
    make(tmp_path / "Film (2010)" / "poster.jpg")
    make(tmp_path / "Film (2010)" / "fanart.jpg")

    assert kinds(take(tmp_path), inventory.ORPHAN_COMPANION) == []


def test_the_one_episode_without_a_subtitle_is_noticed(tmp_path):
    for index in range(1, 5):
        make(tmp_path / "Show" / f"Show.S01E0{index}.mkv")
        if index != 3:
            make(tmp_path / "Show" / f"Show.S01E0{index}.srt")

    assert kinds(take(tmp_path), inventory.MISSING_SUBTITLE) == ["Show.S01E03.mkv"]


def test_a_folder_with_no_subtitles_at_all_is_not_a_finding(tmp_path):
    """Nothing to be out of step with."""
    for index in range(1, 5):
        make(tmp_path / "Show" / f"Show.S01E0{index}.mkv")

    assert kinds(take(tmp_path), inventory.MISSING_SUBTITLE) == []


# ── naming ───────────────────────────────────────────────────────────────

def test_the_file_that_is_not_named_like_its_neighbours_is_reported(tmp_path):
    for index in range(1, 6):
        make(tmp_path / "Show" / f"Show.S01E0{index}.mkv")
    make(tmp_path / "Show" / "episode six FINAL (copy).mkv")

    assert kinds(take(tmp_path), inventory.INCONSISTENT_NAMING) == \
        ["episode six FINAL (copy).mkv"]


def test_a_folder_where_everything_differs_is_not_a_finding(tmp_path):
    """A mixed folder is mixed, not inconsistent."""
    for name in ("a one.mkv", "B_TWO.mkv", "three-3.mkv", "4 four [x].mkv"):
        make(tmp_path / "mixed" / name)

    assert kinds(take(tmp_path), inventory.INCONSISTENT_NAMING) == []


def test_a_small_folder_is_left_alone(tmp_path):
    make(tmp_path / "Show" / "Show.S01E01.mkv")
    make(tmp_path / "Show" / "whatever.mkv")

    assert kinds(take(tmp_path), inventory.INCONSISTENT_NAMING) == []


def test_a_name_with_nothing_usable_as_a_title_is_reported(tmp_path):
    """Detection falls back to the folders, so this fires only when neither
    the file nor the tree above it says anything — which is exactly the file
    that will never match."""
    make(tmp_path / "x" / "-.mkv")

    assert "-.mkv" in kinds(take(tmp_path), inventory.UNNAMEABLE)


def test_a_bare_number_inside_a_named_folder_is_nameable(tmp_path):
    """`Show/1.mkv` is episode 1 of Show. Reporting it as unnameable would
    contradict the folder-aware detection the rest of the app relies on."""
    make(tmp_path / "Show" / "Show.S01E01.mkv")
    make(tmp_path / "Show" / "1.mkv")

    assert kinds(take(tmp_path), inventory.UNNAMEABLE) == []


# ── what it refuses to claim ─────────────────────────────────────────────

def test_it_never_claims_an_episode_is_missing(tmp_path):
    """Knowing what a season contains means asking a provider about every
    show and being wrong about specials and two-parters."""
    for index in (1, 2, 4, 5):
        make(tmp_path / "Show" / f"Show.S01E0{index}.mkv")

    result = take(tmp_path)

    assert all("missing_episode" not in o["kind"] for o in result["observations"])
    assert not any("episode 3" in o["detail"].lower() for o in result["observations"])


def test_taking_an_inventory_changes_nothing(tmp_path):
    paths = [make(tmp_path / "Show" / f"Show.S01E0{i}.mkv", b"content") for i in range(1, 4)]
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}

    take(tmp_path)

    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths} == before


def test_no_media_file_is_opened(tmp_path, monkeypatch):
    """Detection reads names. An inventory of a NAS must not stream it."""
    make(tmp_path / "Show" / "Show.S01E01.mkv")
    opened = []
    real_open = open

    def watching(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", watching)
    take(tmp_path)

    assert not any(name.endswith(".mkv") for name in opened)


# ── cancelling and bounds ────────────────────────────────────────────────

def test_a_cancelled_walk_returns_nothing_rather_than_half(tmp_path):
    make(tmp_path / "Show" / "Show.S01E01.mkv")

    with pytest.raises(inventory.InventoryCancelled):
        inventory.walk(tmp_path, should_cancel=lambda: True)


def test_the_walk_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(inventory, "MAX_FILES", 3)
    for index in range(6):
        make(tmp_path / "Show" / f"{index}.mkv")

    assert len(inventory.walk(tmp_path)) == 3


def test_a_non_recursive_walk_stays_in_the_folder(tmp_path):
    make(tmp_path / "top.mkv")
    make(tmp_path / "Show" / "deep.mkv")

    names = [p.name for p in inventory.walk(tmp_path, recursive=False)]

    assert "top.mkv" in names and "deep.mkv" not in names


# ── through the API ──────────────────────────────────────────────────────

def test_the_endpoint_reports_the_library(client, tmp_path):
    make(tmp_path / "Show" / "Show.S01E01.mkv")
    make(tmp_path / "Show" / "orphan.srt")

    payload = client.post("/api/inventory", json={"path": str(tmp_path)}).json()

    assert payload["cancelled"] is False
    assert payload["summary"]["files"] == 2
    assert payload["summary"]["by_kind"].get(inventory.ORPHAN_COMPANION) == 1


def test_an_empty_folder_says_the_mount_may_be_missing(client, tmp_path):
    """The acceptance criterion: a missing mount is not a deleted file.
    Reporting "0 files" as if the library were empty is how somebody
    reorganizes nothing and believes they are done."""
    mountpoint = tmp_path / "nas"
    mountpoint.mkdir()

    payload = client.post("/api/inventory", json={"path": str(mountpoint)}).json()

    assert payload["summary"]["files"] == 0
    assert "may not be mounted" in payload["note"]


def test_a_folder_that_is_not_there_is_a_404_not_an_empty_inventory(client, tmp_path):
    response = client.post("/api/inventory", json={"path": str(tmp_path / "nowhere")})

    assert response.status_code == 404
    assert "check it is mounted" in response.json()["detail"]


def test_a_file_is_not_a_folder(client, tmp_path):
    target = make(tmp_path / "a.mkv")
    assert client.post("/api/inventory", json={"path": str(target)}).status_code == 400


def test_a_path_outside_the_roots_is_refused(client, tmp_path, monkeypatch):
    monkeypatch.setenv("CINESORT_SCOPE_TO_BROWSE_ROOTS", "1")
    assert client.post("/api/inventory", json={"path": "/etc"}).status_code == 403


def test_a_second_inventory_while_one_runs_is_refused(client, tmp_path, monkeypatch):
    from app.core.jobs import Busy
    make(tmp_path / "a.mkv")

    def busy(kind, progress):
        raise Busy("An inventory is already running.")

    monkeypatch.setattr(main.jobs, "claim", busy)

    assert client.post("/api/inventory", json={"path": str(tmp_path)}).status_code == 409


def test_cancelling_nothing_is_not_an_error(client):
    assert client.post("/api/inventory-cancel").status_code == 200


def test_a_subtitle_matches_a_video_carrying_quality_tags(tmp_path):
    """The real-world shape: "Show.S01E01.en.srt" beside
    "Show.S01E01.1080p.BluRay.mkv". Matching stems exactly reported the
    subtitle as an orphan and the video as missing one — both wrong, on
    every library that keeps release tags in its filenames."""
    folder = tmp_path / "Season 01"
    folder.mkdir()
    for index in range(1, 5):
        (folder / f"Show.S01E{index:02d}.1080p.BluRay.mkv").write_bytes(b"x")
        (folder / f"Show.S01E{index:02d}.en.srt").write_text("1")

    result = inventory.observe(tmp_path, inventory.walk(tmp_path))
    kinds = result["summary"]["by_kind"]
    assert inventory.ORPHAN_COMPANION not in kinds
    assert inventory.MISSING_SUBTITLE not in kinds


# ── CS-012: the inventory stays read-only and reads no sidecars ──────────

def test_the_inventory_never_opens_an_nfo(tmp_path, monkeypatch):
    """It reports what a folder contains from names alone. A sidecar there is
    somebody's metadata, and reading it is the matcher's business."""
    from app.core import sidecar

    def refuse(*args, **kwargs):
        raise AssertionError("the inventory read a sidecar")

    monkeypatch.setattr(sidecar, "read_nfo_ids", refuse)
    make(tmp_path / "Heat (1995)" / "Heat (1995).mkv")
    make(tmp_path / "Heat (1995)" / "Heat (1995).nfo",
         b"<movie><uniqueid type='tmdb'>949</uniqueid></movie>")

    result = take(tmp_path)

    assert result["observations"] is not None


def test_inventory_names_only_and_one_detection_per_file(tmp_path, monkeypatch):
    from app.core import audio_tags
    audio = [make(tmp_path / f"Band - Song.{ext}") for ext in ("flac", "mp3", "ogg")]
    for n in range(4):
        for ext in ("mkv", "srt"):
            make(tmp_path / f"Film.S01E0{n+1}.{ext}")
    calls, tags = [], []
    original = inventory.detect

    def counted(path, **kwargs):
        calls.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(inventory, "detect", counted)
    monkeypatch.setattr(audio_tags, "read_tags", lambda path: tags.append(path) or {})
    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", lambda *a, **kw: pytest.fail("opened media"))
        take(tmp_path)
    assert not tags
    assert len(calls) == len(set(calls)) == 11
    main._file_entry(audio[0])
    assert tags == [audio[0]]


def test_inventory_discloses_limit_only_for_extra_file(tmp_path, client, monkeypatch):
    monkeypatch.setattr(inventory, "MAX_FILES", 2)
    for name in ("A.srt", "B.srt"):
        make(tmp_path / name)
    def report():
        return client.post("/api/inventory", json={"path": str(tmp_path)}).json()
    assert report()["complete"]
    make(tmp_path / "A.mkv")
    data = report()
    assert data["truncated"] and not data["complete"]
    assert data["summary"]["files"] == 2 and data["note"]
    assert not kinds(data, inventory.ORPHAN_COMPANION)


def test_failed_listing_is_not_an_empty_mount(tmp_path, client, monkeypatch):
    original = inventory.os.scandir

    def denied(folder):
        if folder == tmp_path:
            raise PermissionError("unreadable")
        return original(folder)

    monkeypatch.setattr(inventory.os, "scandir", denied)
    data = client.post("/api/inventory", json={"path": str(tmp_path)}).json()
    assert data["skipped"] == 1 and not data["complete"]
    assert "empty" not in data["note"]


def test_one_subtitle_is_not_a_convention(tmp_path):
    for n in range(1, 5):
        make(tmp_path / f"Show.S01E0{n}.mkv")
    make(tmp_path / "Show.S01E01.srt")
    assert not kinds(take(tmp_path), inventory.MISSING_SUBTITLE)
    make(tmp_path / "Show.S01E02.srt")
    (tmp_path / "Show.S01E03.srt").symlink_to(tmp_path / "missing")
    assert not kinds(take(tmp_path), inventory.MISSING_SUBTITLE)


def test_secondary_inventory_pass_can_stop(tmp_path):
    files = [make(tmp_path / f"Show.S01E0{n}.mkv") for n in range(1, 5)]
    remaining = iter([False] * len(files) + [True])
    with pytest.raises(inventory.InventoryCancelled):
        inventory.observe(tmp_path, files, lambda: next(remaining))
