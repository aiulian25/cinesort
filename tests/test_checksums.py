"""Byte-identical duplicates — FEAT-007.

"Keep largest" and the conflict dialog compare names and sizes. Two
different encodes of one episode can be the same size by coincidence, and a
real duplicate can be named nothing like its twin.

Three properties decide whether this is evidence or a new way to lose a
file, and all three are tested harder than the happy path:

  * **same size is not identical** — the whole point;
  * **the whole file is read**, because hashing a prefix is how a dedupe
    tool is fast and wrong: two releases of one episode share a header;
  * **nothing is deleted, moved or deselected.** It answers a question.
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                      # noqa: E402

import app.main as main                                     # noqa: E402
from app.core import checksums                              # noqa: E402


@pytest.fixture(autouse=True)
def fresh():
    checksums.clear_cache()
    main.duplicate_progress.update(active=False, cancel_requested=False,
                                   done=0, total=0, bytes_read=0)


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def write(path: Path, content: bytes) -> dict:
    path.write_bytes(content)
    return {"path": str(path), "filename": path.name, "size": len(content)}


@pytest.fixture
def library(tmp_path):
    """Two identical files, one same-size impostor, one unique."""
    body = b"the same bytes" * 100
    return {
        "first": write(tmp_path / "Show.S01E01.1080p.mkv", body),
        "copy": write(tmp_path / "another-name-entirely.mkv", body),
        # Same length, different content — the case size alone gets wrong.
        "impostor": write(tmp_path / "Show.S01E01.720p.mkv", b"other bytes!!!" * 100),
        "unique": write(tmp_path / "Show.S01E02.mkv", b"short"),
    }


# ── what counts as identical ─────────────────────────────────────────────

def test_two_equal_files_are_grouped_whatever_they_are_called(library):
    result = checksums.find_identical(library.values())

    assert len(result["groups"]) == 1
    names = sorted(f["filename"] for f in result["groups"][0]["files"])
    assert names == ["Show.S01E01.1080p.mkv", "another-name-entirely.mkv"]


def test_same_size_different_bytes_is_not_a_duplicate(library):
    """The acceptance criterion, and the reason size alone is not an answer."""
    result = checksums.find_identical(library.values())

    grouped = {f["filename"] for group in result["groups"] for f in group["files"]}
    assert "Show.S01E01.720p.mkv" not in grouped


def test_a_file_whose_size_nothing_shares_is_never_read(library, monkeypatch):
    """What stops a duplicate hunt from reading an entire NAS."""
    read = []
    real = checksums.file_digest
    monkeypatch.setattr(checksums, "file_digest",
                        lambda path, **kw: read.append(path.name) or real(path, **kw))

    checksums.find_identical(library.values())

    assert "Show.S01E02.mkv" not in read
    assert sorted(read) == ["Show.S01E01.1080p.mkv", "Show.S01E01.720p.mkv",
                            "another-name-entirely.mkv"]


def test_files_that_differ_only_at_the_very_end_are_not_identical(tmp_path):
    """Hashing a prefix is how a dedupe tool is fast and wrong: two releases
    of one episode share a header and differ in the last reel."""
    shared = b"x" * (checksums.CHUNK_BYTES * 2)
    files = [write(tmp_path / "a.mkv", shared + b"ending A"),
             write(tmp_path / "b.mkv", shared + b"ending B")]

    assert checksums.find_identical(files)["groups"] == []


def test_three_copies_are_one_group(tmp_path):
    body = b"identical" * 50
    files = [write(tmp_path / f"{i}.mkv", body) for i in range(3)]

    [group] = checksums.find_identical(files)["groups"]

    assert len(group["files"]) == 3
    assert group["algorithm"] == "sha256"


def test_what_keeping_one_of_each_would_reclaim(tmp_path):
    body = b"y" * 1000
    files = [write(tmp_path / f"{i}.mkv", body) for i in range(3)]

    result = checksums.find_identical(files)

    assert result["reclaimable"] == 2000      # two of the three are redundant


def test_an_empty_file_is_not_a_duplicate(tmp_path):
    files = [write(tmp_path / "a.mkv", b""), write(tmp_path / "b.mkv", b"")]
    assert checksums.find_identical(files)["groups"] == []


def test_a_file_that_cannot_be_read_is_reported_not_skipped(tmp_path):
    body = b"same" * 100
    files = [write(tmp_path / "a.mkv", body), write(tmp_path / "b.mkv", body)]
    files.append({"path": str(tmp_path / "gone.mkv"), "filename": "gone.mkv",
                  "size": len(body)})

    result = checksums.find_identical(files)

    assert len(result["failures"]) == 1
    assert result["failures"][0]["filename"] == "gone.mkv"
    assert len(result["groups"]) == 1, "the readable pair still answered"


# ── the cost, said beforehand ────────────────────────────────────────────

def test_an_estimate_counts_only_what_would_be_read(library):
    estimate = checksums.estimate(library.values())

    assert estimate["candidate_files"] == 3
    assert estimate["candidate_groups"] == 1
    assert estimate["bytes_to_read"] == 3 * library["first"]["size"]


def test_a_library_with_no_shared_sizes_costs_nothing(tmp_path):
    files = [write(tmp_path / f"{i}.mkv", b"x" * (i + 1)) for i in range(4)]

    assert checksums.estimate(files)["bytes_to_read"] == 0


# ── cancelling ───────────────────────────────────────────────────────────

def test_a_cancelled_hash_stops_between_chunks(tmp_path):
    big = write(tmp_path / "big.mkv", b"x" * (checksums.CHUNK_BYTES * 3))

    with pytest.raises(checksums.HashCancelled):
        checksums.file_digest(Path(big["path"]), should_cancel=lambda: True)


def test_a_cancelled_comparison_raises_rather_than_returning_half_an_answer(tmp_path):
    body = b"z" * (checksums.CHUNK_BYTES + 10)
    files = [write(tmp_path / f"{i}.mkv", body) for i in range(3)]

    with pytest.raises(checksums.HashCancelled):
        checksums.find_identical(files, should_cancel=lambda: True)


# ── cached by identity ───────────────────────────────────────────────────

def test_an_unchanged_file_is_hashed_once(tmp_path, monkeypatch):
    target = write(tmp_path / "a.mkv", b"stable" * 100)
    opened = []
    real_open = open

    def counting_open(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)
    checksums.file_digest(Path(target["path"]))
    checksums.file_digest(Path(target["path"]))

    assert opened.count(target["path"]) == 1


def test_a_file_that_changed_is_hashed_again(tmp_path):
    path = tmp_path / "a.mkv"
    write(path, b"before")
    first = checksums.file_digest(path)
    write(path, b"after!")

    assert checksums.file_digest(path) != first


# ── through the API ──────────────────────────────────────────────────────

def test_the_endpoint_groups_duplicates_and_deletes_nothing(client, library, tmp_path):
    before = sorted(p.name for p in tmp_path.iterdir())

    payload = client.post("/api/duplicates",
                          json={"files": list(library.values())}).json()

    assert payload["cancelled"] is False
    assert len(payload["groups"]) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == before, "nothing was removed"


def test_the_estimate_endpoint_answers_before_any_reading(client, library):
    payload = client.post("/api/duplicates/estimate",
                          json={"files": list(library.values())}).json()

    assert payload["candidate_files"] == 3
    assert payload["bytes_to_read"] > 0


def test_a_cancelled_run_answers_without_groups_and_without_touching_anything(
        client, library, tmp_path, monkeypatch):
    """The acceptance criterion: cancel preserves the plan. This endpoint
    never had the plan, which is the point — it changes nothing, so there is
    nothing to put back."""
    before = sorted(p.name for p in tmp_path.iterdir())

    def cancelling(files, should_cancel=None):
        raise checksums.HashCancelled()

    monkeypatch.setattr(checksums, "find_identical", cancelling)
    payload = client.post("/api/duplicates",
                          json={"files": list(library.values())}).json()

    assert payload["cancelled"] is True
    assert payload["groups"] == []
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_a_second_comparison_while_one_runs_is_refused(client, library, monkeypatch):
    """One long read at a time, through the same admission every other job
    uses — so the Cancel button means one thing."""
    from app.core.jobs import Busy

    def busy(kind, progress):
        raise Busy("A duplicates comparison is already running.")

    monkeypatch.setattr(main.jobs, "claim", busy)
    response = client.post("/api/duplicates", json={"files": list(library.values())})

    assert response.status_code == 409


def test_a_batch_larger_than_the_cap_is_refused(client):
    files = [{"path": f"/media/{i}.mkv", "size": 1} for i in range(main.MAX_DUPLICATE_FILES + 1)]
    assert client.post("/api/duplicates", json={"files": files}).status_code == 422


def test_cancelling_nothing_is_not_an_error(client):
    assert client.post("/api/duplicates-cancel").status_code == 200


def test_linked_names_cached_reads_and_preserved_timestamp_replacement(tmp_path):
    import os
    a, b = tmp_path / "a", tmp_path / "b"
    first = write(a, b"same")
    os.link(a, b)
    pair = [first, dict(first, path=str(b), filename="b")]
    report = checksums.find_identical(pair)
    assert report["bytes_read"] == 4
    assert report["reclaimable"] == 0
    assert report["logical_duplicate_bytes"] == 4
    assert checksums.find_identical(pair)["bytes_read"] == 0
    stamp = a.stat().st_mtime_ns
    b.unlink()
    b.write_bytes(b"else")
    os.utime(b, ns=(stamp, stamp))
    assert checksums.find_identical(pair)["groups"] == []


def test_file_changed_during_read_is_unknown(tmp_path, monkeypatch):
    paths = [tmp_path / name for name in ("a", "b")]
    files = [write(path, b"same") for path in paths]
    original = checksums.file_digest

    def replace(path, **options):
        digest = original(path, **options)
        if path == paths[0]:
            path.write_bytes(b"else")
        return digest

    monkeypatch.setattr(checksums, "file_digest", replace)
    report = checksums.find_identical(files)
    assert not report["groups"]
    assert report["failures"][0]["filename"] == "a"
