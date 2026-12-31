"""Will this batch fit? — FEAT-006.

CineSort has always known how big the sources are and reported the disk
being full AFTER filling it. This answers beforehand, which is the only time
the answer is useful.

The arithmetic is the whole feature, and the easy way to get it wrong is to
sum file sizes: a **move within one filesystem is a rename** and writes
nothing, and telling somebody a 400 GB move needs 400 GB free would scare
them off the one operation that is free. The other half is not promising —
free space is what the kernel reports now, not space reserved, and a quota
is invisible from here.
"""

import os
import sys
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                      # noqa: E402

import app.main as main                                     # noqa: E402
from app.core import capacity                               # noqa: E402

GIGABYTE = 1 << 30


@pytest.fixture
def library(tmp_path):
    source = tmp_path / "downloads"
    source.mkdir()
    (tmp_path / "library").mkdir()
    return tmp_path


def operation(source: Path, target: Path, size: int = GIGABYTE) -> dict:
    return {"original": str(source), "new_path": str(target), "size": size}


# ── what each action costs ───────────────────────────────────────────────

def test_a_copy_writes_every_byte(library):
    kind, cost = capacity.operation_cost(library / "downloads" / "a.mkv",
                                         library / "library" / "a.mkv",
                                         "copy", size=GIGABYTE)
    assert (kind, cost) == (capacity.WRITES_BYTES, GIGABYTE)


def test_a_move_within_one_filesystem_writes_nothing(library):
    """The acceptance criterion: no false full-copy estimate. Both paths are
    under tmp_path, so they really are on one device."""
    kind, cost = capacity.operation_cost(library / "downloads" / "a.mkv",
                                         library / "library" / "a.mkv",
                                         "move", size=GIGABYTE)
    assert (kind, cost) == (capacity.SAME_DEVICE_FREE, 0)


def test_a_move_across_filesystems_writes_every_byte(library, monkeypatch):
    devices = {str(library / "downloads"): 1, str(library / "library"): 2}

    def device_of(path):
        return devices.get(str(path), devices.get(str(path.parent), 1))

    monkeypatch.setattr(capacity, "device_of", device_of)

    kind, cost = capacity.operation_cost(library / "downloads" / "a.mkv",
                                         library / "library" / "a.mkv",
                                         "move", size=GIGABYTE)
    assert (kind, cost) == (capacity.WRITES_BYTES, GIGABYTE)


@pytest.mark.parametrize("action", ["hardlink", "symlink", "reflink"])
def test_a_link_or_a_clone_costs_a_directory_entry(library, action):
    """Both hardlink and reflink require one filesystem and FAIL rather than
    fall back to a copy (`cp --reflink=always`), so there is no concealed
    full copy to warn about."""
    kind, cost = capacity.operation_cost(library / "downloads" / "a.mkv",
                                         library / "library" / "a.mkv",
                                         action, size=GIGABYTE)
    assert (kind, cost) == (capacity.SAME_DEVICE_FREE, 0)


def test_an_in_place_rename_costs_nothing(library):
    kind, cost = capacity.operation_cost(library / "a.mkv", library / "b.mkv",
                                         "rename", size=GIGABYTE)
    assert (kind, cost) == (capacity.IN_PLACE, 0)


def test_a_source_that_cannot_be_measured_is_unknown_not_zero(library):
    kind, cost = capacity.operation_cost(library / "downloads" / "gone.mkv",
                                         library / "library" / "gone.mkv", "copy")
    assert kind == capacity.UNKNOWN


# ── the filesystem questions ─────────────────────────────────────────────

def test_the_device_of_a_folder_that_does_not_exist_yet_is_its_parent_s(library):
    """A destination usually does not exist when the forecast runs."""
    future = library / "library" / "Show" / "Season 1"
    assert capacity.device_of(future) == os.stat(library / "library").st_dev


def test_free_space_comes_from_the_nearest_readable_ancestor(library):
    future = library / "library" / "not" / "created" / "yet"
    free, total, answered_by = capacity.free_space(future)

    assert free is not None and total is not None
    assert 0 < free <= total
    assert answered_by == library / "library"


def test_available_is_what_this_process_can_use_not_what_is_unused(library):
    """f_bavail, not f_bfree: reserved blocks are not available here, and
    counting them is the optimistic lie."""
    stats = os.statvfs(library)
    free, _, _ = capacity.free_space(library)

    assert free == stats.f_bavail * stats.f_frsize


def test_a_destination_that_does_not_exist_says_whose_space_it_is_reporting(library):
    """The dangerous case this catches: a NAS mountpoint that is not mounted
    answers from the ROOT filesystem, and writing there fills the system disk
    instead of the array. Reporting that figure silently is the failure."""
    missing = library / "not-mounted" / "library"
    ops = [operation(library / "downloads" / "a.mkv", missing / "a.mkv")]

    [destination] = capacity.forecast(ops, "copy")["destinations"]

    assert destination["free"] is not None
    assert destination["measured_at"] == str(library)
    assert "does not exist yet" in destination["note"]
    assert "the volume you meant" in destination["note"]


def test_a_destination_that_exists_is_not_second_guessed(library):
    ops = [operation(library / "downloads" / "a.mkv", library / "library" / "a.mkv")]

    [destination] = capacity.forecast(ops, "copy")["destinations"]

    assert destination["measured_at"] == str(library / "library")
    assert destination["note"] is None


# ── the forecast ─────────────────────────────────────────────────────────

def test_a_copy_batch_reports_the_total_per_destination(library):
    ops = [operation(library / "downloads" / f"{i}.mkv",
                     library / "library" / f"{i}.mkv") for i in range(3)]

    result = capacity.forecast(ops, "copy")

    assert len(result["destinations"]) == 1
    [destination] = result["destinations"]
    assert destination["files"] == 3
    assert destination["bytes_needed"] == 3 * GIGABYTE
    assert result["bytes_needed"] == 3 * GIGABYTE


def test_two_destinations_are_forecast_apart(library):
    (library / "other").mkdir()
    ops = [operation(library / "downloads" / "a.mkv", library / "library" / "a.mkv"),
           operation(library / "downloads" / "b.mkv", library / "other" / "b.mkv")]

    result = capacity.forecast(ops, "copy")

    assert len(result["destinations"]) == 2
    assert all(d["bytes_needed"] == GIGABYTE for d in result["destinations"])


def test_a_same_device_move_batch_forecasts_nothing(library):
    ops = [operation(library / "downloads" / f"{i}.mkv",
                     library / "library" / f"{i}.mkv") for i in range(5)]

    result = capacity.forecast(ops, "move")

    assert result["bytes_needed"] == 0
    assert result["destinations"][0]["files"] == 5


def test_the_forecast_says_whether_it_fits(library, monkeypatch):
    monkeypatch.setattr(capacity, "free_space",
                        lambda path: (10 * GIGABYTE, 20 * GIGABYTE, path))
    ops = [operation(library / "downloads" / "a.mkv", library / "library" / "a.mkv",
                     size=2 * GIGABYTE)]

    [destination] = capacity.forecast(ops, "copy")["destinations"]

    assert destination["fits"] is True
    assert destination["free"] == 10 * GIGABYTE


def test_a_batch_larger_than_the_free_space_says_so(library, monkeypatch):
    monkeypatch.setattr(capacity, "free_space",
                        lambda path: (1 * GIGABYTE, 20 * GIGABYTE, path))
    ops = [operation(library / "downloads" / "a.mkv", library / "library" / "a.mkv",
                     size=5 * GIGABYTE)]

    [destination] = capacity.forecast(ops, "copy")["destinations"]

    assert destination["fits"] is False


def test_a_filesystem_that_does_not_answer_is_unknown_not_fine(library, monkeypatch):
    """The acceptance criterion about quota-limited and missing mounts:
    "unknown" and "yes" are not the same promise."""
    monkeypatch.setattr(capacity, "free_space", lambda path: (None, None, None))
    ops = [operation(library / "downloads" / "a.mkv", library / "library" / "a.mkv")]

    [destination] = capacity.forecast(ops, "copy")["destinations"]

    assert destination["fits"] is None
    assert destination["free"] is None
    assert "nothing to compare against" in destination["note"]


def test_a_file_that_cannot_be_measured_is_counted_as_unknown(library):
    ops = [{"original": str(library / "downloads" / "gone.mkv"),
            "new_path": str(library / "library" / "gone.mkv")}]

    result = capacity.forecast(ops, "copy")

    assert result["unknown_files"] == 1
    assert result["destinations"][0]["unknown_files"] == 1


def test_the_forecast_never_promises_reservation(library):
    result = capacity.forecast(
        [operation(library / "downloads" / "a.mkv", library / "library" / "a.mkv")], "copy")

    assert "not reserved" in result["caveat"]
    assert "quota" in result["caveat"]


def test_a_row_with_no_destination_is_not_forecast(library):
    result = capacity.forecast([{"original": str(library / "a.mkv"), "new_path": None}], "copy")
    assert result["destinations"] == []


# ── through the plan ─────────────────────────────────────────────────────

@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def test_the_plan_carries_the_forecast(client, library):
    source = library / "downloads" / "Show.S01E01.mkv"
    source.write_bytes(b"x" * 2048)

    plan = client.post("/api/plan", json={
        "rows": [{"original": str(source), "selected": True,
                  "path": str(library / "library" / "Show - S01E01.mkv"),
                  "file": {"path": str(source), "size": 2048}}],
        "action": "copy", "template": "{n}",
        "output_dir": str(library / "library"),
    }).json()

    assert plan["capacity"]["action"] == "copy"
    [destination] = plan["capacity"]["destinations"]
    assert destination["bytes_needed"] == 2048
    assert destination["files"] == 1


def test_an_unselected_row_is_not_in_the_forecast(client, library):
    source = library / "downloads" / "Show.S01E01.mkv"
    source.write_bytes(b"x" * 2048)

    plan = client.post("/api/plan", json={
        "rows": [{"original": str(source), "selected": False,
                  "path": str(library / "library" / "x.mkv"),
                  "file": {"path": str(source), "size": 2048}}],
        "action": "copy", "template": "{n}",
    }).json()

    assert plan["capacity"]["destinations"] == []


def test_a_move_plan_within_one_filesystem_forecasts_nothing(client, library):
    source = library / "downloads" / "Show.S01E01.mkv"
    source.write_bytes(b"x" * 4096)

    plan = client.post("/api/plan", json={
        "rows": [{"original": str(source), "selected": True,
                  "path": str(library / "library" / "Show - S01E01.mkv"),
                  "file": {"path": str(source), "size": 4096}}],
        "action": "move", "template": "{n}",
        "output_dir": str(library / "library"),
    }).json()

    assert plan["capacity"]["bytes_needed"] == 0


# ── CS-024: a forecast asks about each destination folder once ───────────

def counted_devices(monkeypatch, devices=None):
    """Record every path whose filesystem is asked for. `devices` maps a
    path prefix to a device number; anything else is asked for real."""
    asked, real = [], capacity.device_of

    def device_of(path):
        asked.append(str(path))
        for prefix, device in (devices or {}).items():
            if str(path).startswith(prefix):
                return device
        return real(path)

    monkeypatch.setattr(capacity, "device_of", device_of)
    return asked


def test_files_bound_for_one_folder_ask_which_filesystem_it_is_on_once(library, monkeypatch):
    sources, target = library / "downloads", library / "library"
    asked = counted_devices(monkeypatch)
    operations = [operation(sources / f"{n}.mkv", target / "Show" / f"E{n:02d}.mkv")
                  for n in range(1, 41)]

    capacity.forecast(operations, "move")

    folder = str(target / "Show")
    assert asked.count(folder) == 1
    assert len(asked) == 40 + 1                              # each source, and the folder


def test_every_source_is_still_asked_about_itself(library, monkeypatch):
    """Two files in one folder, one of them a link to another disk: the
    folder's filesystem is not the file's, so nothing is assumed for it."""
    sources, target = library / "downloads", library / "library"
    asked = counted_devices(monkeypatch, {str(sources / "linked.mkv"): 777})
    operations = [operation(sources / "plain.mkv", target / "plain.mkv"),
                  operation(sources / "linked.mkv", target / "linked.mkv")]

    forecast = capacity.forecast(operations, "move")

    assert str(sources / "plain.mkv") in asked and str(sources / "linked.mkv") in asked
    assert forecast["bytes_needed"] == GIGABYTE              # only the one that crosses


def test_a_filesystem_mounted_inside_the_destination_is_its_own_answer(library, monkeypatch):
    """/library and /library/Archive on different devices: a folder's answer
    is never borrowed by a folder below it."""
    sources, target = library / "downloads", library / "library"
    counted_devices(monkeypatch, {str(target / "Archive"): 555})
    operations = [operation(sources / "a.mkv", target / "Show" / "a.mkv"),
                  operation(sources / "b.mkv", target / "Archive" / "Old" / "b.mkv")]

    forecast = capacity.forecast(operations, "move")
    by_folder = {entry["path"]: entry for entry in forecast["destinations"]}

    assert by_folder[str(target / "Show")]["bytes_needed"] == 0
    assert by_folder[str(target / "Archive" / "Old")]["bytes_needed"] == GIGABYTE
    assert by_folder[str(target / "Archive" / "Old")]["device"] == 555


def test_a_folder_whose_filesystem_cannot_be_read_stays_unknown(library, monkeypatch):
    sources, target = library / "downloads", library / "library"
    counted_devices(monkeypatch, {str(target): None})
    operations = [operation(sources / f"{n}.mkv", target / f"{n}.mkv") for n in (1, 2, 3)]

    forecast = capacity.forecast(operations, "move")

    assert forecast["unknown_files"] == 3


def test_the_next_forecast_asks_again(library, monkeypatch):
    sources, target = library / "downloads", library / "library"
    asked = counted_devices(monkeypatch)
    operations = [operation(sources / "a.mkv", target / "Show" / "a.mkv")]

    capacity.forecast(operations, "move")
    capacity.forecast(operations, "move")

    assert asked.count(str(target / "Show")) == 2


def test_the_cost_of_one_operation_is_what_it_was_without_a_forecast(library):
    """operation_cost on its own — the CLI and tests call it directly — still
    works the destination's filesystem out for itself."""
    sources, target = library / "downloads", library / "library"
    source = sources / "a.mkv"
    source.write_bytes(b"x")

    assert capacity.operation_cost(source, target / "a.mkv", "move", GIGABYTE) == (
        capacity.SAME_DEVICE_FREE, 0)
    assert capacity.operation_cost(source, target / "a.mkv", "copy", GIGABYTE) == (
        capacity.WRITES_BYTES, GIGABYTE)


@pytest.mark.parametrize("second", [1, 2, None])
def test_space_is_spent_once_per_known_device(library, monkeypatch, second):
    monkeypatch.setattr(capacity, "free_space", lambda folder: (100, 200, folder))
    monkeypatch.setattr(capacity, "device_of", lambda folder: 1 if folder.name == "a" else second)
    rows = [operation(library / name, library / name / "out", 70) for name in ("a", "b")]
    report = capacity.forecast(rows, "copy")
    assert len(report["destinations"]) == 2
    if second == 1:
        [device] = report["devices"]
        assert device["bytes_needed"] == 140 and device["fits"] is False
    else:
        assert len(report["devices"]) == 2
        assert report["devices"][0]["fits"] is True
        assert report["devices"][1]["fits"] is (True if second else None)


def test_unknown_cost_and_keeplink(library, monkeypatch):
    row = operation(library / "missing", library / "library" / "out", None)
    report = capacity.forecast([row], "copy")
    assert report["destinations"][0]["fits"] is None
    assert report["devices"][0]["fits"] is None
    row["size"] = 100
    assert capacity.forecast([row], "keeplink")["bytes_needed"] == 0
    counted_devices(monkeypatch, {str(library / "library"): 999})
    assert capacity.forecast([row], "keeplink")["bytes_needed"] == 100
    assert capacity.forecast([row], "test")["bytes_needed"] == 0
