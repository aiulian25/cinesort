"""Portable review plans — FEAT-002.

A plan is a review written down so somebody else, or another machine, can
read it. Everything interesting about it is a refusal:

  * it carries paths RELATIVE to a named root, so the same document places
    correctly against /mnt/media here and /Volumes/media there — and a row's
    identity does not change when the root does;
  * its fingerprints are the portable ones (size, kind, mtime), because inode
    and device mean nothing on the machine that receives it;
  * it may not carry an absolute path to act on, consent to replace a file,
    or any claim that a row is fine. All of that is decided on import.

Fixtures are built under `tmp_path` — two of them, standing in for two
machines with different mount points.
"""

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                      # noqa: E402

import app.main as main                                     # noqa: E402
from app.core import plan_io                                # noqa: E402

EPISODES = ("Show.S01E01.mkv", "Show.S01E02.mkv", "Show.S01E03.mkv")


@pytest.fixture
def here(tmp_path):
    """"This machine": /…/here/media/Show/*.mkv plus an empty library."""
    root = tmp_path / "here" / "media"
    (root / "Show").mkdir(parents=True)
    for index, name in enumerate(EPISODES, 1):
        (root / "Show" / name).write_text(f"episode {index}")
    (tmp_path / "here" / "library").mkdir()
    return root


@pytest.fixture
def there(tmp_path, here):
    """"The other machine": the same files under a completely different root,
    with their timestamps preserved the way a copy that keeps mtime would."""
    root = tmp_path / "there" / "Volumes" / "media"
    (root / "Show").mkdir(parents=True)
    for name in EPISODES:
        source = here / "Show" / name
        target = root / "Show" / name
        target.write_text(source.read_text())
        stat = source.stat()
        import os
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    (tmp_path / "there" / "library").mkdir()
    return root


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def review(here: Path, library: Path):
    files = [{"path": str(here / "Show" / name), "filename": name} for name in EPISODES]
    matches = [{"matched": True, "score": 0.95,
                "new_path": str(library / "Show" / f"Show - S01E0{i}.mkv"),
                "new_name": f"Show - S01E0{i}.mkv",
                "metadata": {"show": "Show", "season": 1, "episode": i}}
               for i, _ in enumerate(EPISODES, 1)]
    return files, matches


def exported(here: Path, library: Path, **overrides) -> dict:
    files, matches = review(here, library)
    return plan_io.build_plan(overrides.get("files", files),
                              overrides.get("matches", matches),
                              {"template": "{n}/{s00e00}", "action": "move",
                               "datasource": "tmdb"},
                              here, library)


# ── what a plan contains ─────────────────────────────────────────────────

def test_a_plan_stores_paths_relative_to_its_roots(here, tmp_path):
    document = exported(here, tmp_path / "here" / "library")

    assert [row["source"] for row in document["rows"]] == [f"Show/{n}" for n in EPISODES]
    assert all(not row["destination"].startswith("/") for row in document["rows"])
    assert document["format"] == plan_io.PLAN_FORMAT
    assert document["version"] == plan_io.PLAN_VERSION


def test_the_absolute_roots_travel_only_as_a_hint(here, tmp_path):
    document = exported(here, tmp_path / "here" / "library")

    assert document["roots"]["source"] == str(here)
    # Nothing in a row depends on them.
    assert all("/" != row["source"][0] for row in document["rows"])


def test_a_fingerprint_is_the_portable_kind(here, tmp_path):
    document = exported(here, tmp_path / "here" / "library")
    identity = document["rows"][0]["identity"]

    assert set(identity) == {"kind", "size", "mtime_ns"}
    assert "inode" not in identity and "dev" not in identity


def test_a_file_outside_the_source_root_is_left_out_and_counted(here, tmp_path):
    outsider = tmp_path / "elsewhere.mkv"
    outsider.write_text("not under the root")
    files, matches = review(here, tmp_path / "here" / "library")
    files.append({"path": str(outsider), "filename": outsider.name})
    matches.append({"matched": True, "new_path": str(outsider)})

    document = exported(here, tmp_path / "here" / "library", files=files, matches=matches)

    assert len(document["rows"]) == len(EPISODES)
    assert document["skipped"] == ["elsewhere.mkv"]


def test_a_review_with_nothing_inside_the_root_is_refused(here, tmp_path):
    outsider = tmp_path / "elsewhere.mkv"
    outsider.write_text("x")
    with pytest.raises(plan_io.PlanError):
        plan_io.build_plan([{"path": str(outsider), "filename": "elsewhere.mkv"}],
                           [None], {}, here, None)


# ── the acceptance criterion: across machines ────────────────────────────

def test_a_plan_places_correctly_under_a_completely_different_root(here, there, tmp_path):
    """Exported against …/here/media, imported against …/there/Volumes/media,
    with no row changing identity."""
    document = exported(here, tmp_path / "here" / "library")

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    assert resolved["held"] == 0 and resolved["refused"] == 0
    assert [entry["filename"] for entry in resolved["files"]] == list(EPISODES)
    assert [entry["path"] for entry in resolved["files"]] == \
        [str(there / "Show" / name) for name in EPISODES]
    assert resolved["matches"][0]["new_path"] == \
        str(tmp_path / "there" / "library" / "Show" / "Show - S01E01.mkv")


def test_the_settings_travel_with_the_plan(here, there, tmp_path):
    document = exported(here, tmp_path / "here" / "library")

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    assert resolved["settings"]["template"] == "{n}/{s00e00}"
    assert resolved["settings"]["action"] == "move"


# ── rows that cannot be trusted ──────────────────────────────────────────

def test_a_file_that_is_not_there_comes_back_held(here, there, tmp_path):
    document = exported(here, tmp_path / "here" / "library")
    (there / "Show" / EPISODES[1]).unlink()

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    assert resolved["held"] == 1
    assert resolved["files"][1]["state"] == "missing"
    assert resolved["matches"][1]["stale"] is True
    assert "No file at this path" in resolved["matches"][1]["plan_error"]


def test_a_file_that_is_not_the_same_file_comes_back_held(here, there, tmp_path):
    document = exported(here, tmp_path / "here" / "library")
    (there / "Show" / EPISODES[0]).write_text("a different episode entirely")

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    assert resolved["held"] == 1
    assert resolved["files"][0]["state"] == "changed"
    assert "match it again" in resolved["matches"][0]["plan_error"]


@pytest.mark.parametrize("escape", [
    "../../etc/passwd", "/etc/passwd", "Show/../../../etc/passwd", "", "   ",
])
def test_a_source_path_that_escapes_its_root_is_refused(here, there, tmp_path, escape):
    document = exported(here, tmp_path / "here" / "library")
    document["rows"][0]["source"] = escape

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    assert resolved["refused"] == 1
    assert len(resolved["files"]) == len(EPISODES) - 1


def test_a_destination_that_escapes_its_root_is_held_not_followed(here, there, tmp_path):
    document = exported(here, tmp_path / "here" / "library")
    document["rows"][0]["destination"] = "../../../../tmp/escaped.mkv"

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    assert resolved["files"][0]["state"] == "outside"
    assert resolved["matches"][0]["stale"] is True
    assert "escaped.mkv" not in str(resolved["matches"][0].get("new_path"))


def test_consent_to_replace_a_file_cannot_arrive_in_a_document(here, there, tmp_path):
    """A plan can reach a machine by email. Deleting somebody's file is not a
    decision a document gets to make."""
    document = exported(here, tmp_path / "here" / "library")
    document["rows"][0]["replace_existing"] = True

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    assert "replace_existing" not in resolved["matches"][0]
    assert "replace_existing" not in json.dumps(resolved)


def test_an_absolute_path_in_a_row_is_never_used_as_one(here, there, tmp_path):
    document = exported(here, tmp_path / "here" / "library")
    document["rows"][0]["new_path"] = "/etc/shadow"
    document["rows"][0]["original"] = "/etc/passwd"

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    assert resolved["matches"][0]["new_path"].startswith(str(tmp_path / "there"))
    assert resolved["matches"][0]["original"].startswith(str(there))


# ── documents that are not plans ─────────────────────────────────────────

@pytest.mark.parametrize("text, expected", [
    ("not json at all", "readable JSON"),
    ('"a string"', "JSON object"),
    ('{"format": "something-else", "version": 1}', "not a CineSort plan"),
    ('{"format": "cinesort-plan", "version": 99}', "version 99"),
    ('{"format": "cinesort-plan", "version": 1}', "no rows"),
    ('{"format": "cinesort-plan", "version": 1, "rows": []}', "no rows"),
])
def test_a_document_that_is_not_a_usable_plan_says_why(text, expected):
    with pytest.raises(plan_io.PlanError) as refused:
        plan_io.parse_plan(text)
    assert expected in str(refused.value)


def test_an_implausibly_large_document_is_refused_before_parsing():
    with pytest.raises(plan_io.PlanError) as refused:
        plan_io.parse_plan("x" * (plan_io.MAX_PLAN_BYTES + 1))
    assert "too large" in str(refused.value)


def test_a_plan_with_more_rows_than_the_cap_is_refused(monkeypatch):
    monkeypatch.setattr(plan_io, "MAX_ROWS", 2)
    document = {"format": plan_io.PLAN_FORMAT, "version": plan_io.PLAN_VERSION,
                "rows": [{"source": f"{i}.mkv"} for i in range(3)]}
    with pytest.raises(plan_io.PlanError):
        plan_io.parse_plan(json.dumps(document))


# ── the endpoints ────────────────────────────────────────────────────────

def exported_text(client, here: Path, library: Path) -> str:
    files, matches = review(here, library)
    response = client.post("/api/plan/export", json={
        "files": files, "matches": matches,
        "settings": {"template": "{n}", "action": "move"},
        "source_root": str(here), "destination_root": str(library)})
    assert response.status_code == 200, response.text
    return response.json()["document"]


def test_the_endpoint_round_trips_a_plan_between_two_roots(client, here, there, tmp_path):
    plan = exported_text(client, here, tmp_path / "here" / "library")

    resolved = client.post("/api/plan/import", json={
        "plan": plan,
        "source_root": str(there),
        "destination_root": str(tmp_path / "there" / "library"),
    }).json()

    assert resolved["held"] == 0
    assert [f["filename"] for f in resolved["files"]] == list(EPISODES)


def test_the_document_is_returned_as_text_the_client_never_reparses(client, here, tmp_path):
    """A fingerprint's mtime_ns is a nanosecond count past 2^53. A client that
    parsed this response and re-serialized it would round every one of them —
    measured in a browser, 1793795528750291403 comes back as …291500 — and
    every row of the saved plan would then import as "changed"."""
    plan = exported_text(client, here, tmp_path / "here" / "library")

    assert isinstance(plan, str)
    # The exact digits are present in the bytes the client saves.
    recorded = json.loads(plan)["rows"][0]["identity"]["mtime_ns"]
    assert str(recorded) in plan
    assert recorded == (here / "Show" / EPISODES[0]).stat().st_mtime_ns


def test_a_fingerprint_rounded_by_a_client_is_caught_rather_than_ignored(client, here, there, tmp_path):
    """The failure the line above prevents, made explicit: a plan whose
    mtime_ns lost its last digits describes a different file, and saying so
    is better than renaming on it."""
    plan = json.loads(exported_text(client, here, tmp_path / "here" / "library"))
    exact = plan["rows"][0]["identity"]["mtime_ns"]
    # What JSON.parse does to it — the last digits gone. Written as an
    # explicit offset rather than round(exact, -3): on a filesystem whose
    # timestamps are already multiples of 1000, rounding changes nothing and
    # the test passes for the wrong reason (seen once, intermittently).
    plan["rows"][0]["identity"]["mtime_ns"] = exact - (exact % 1000) + 1000

    resolved = client.post("/api/plan/import", json={
        "plan": json.dumps(plan), "source_root": str(there),
        "destination_root": str(tmp_path / "there" / "library")}).json()

    assert resolved["files"][0]["state"] == "changed"


def test_importing_renames_nothing(client, here, there, tmp_path):
    plan = exported_text(client, here, tmp_path / "here" / "library")
    before = sorted(p.name for p in (there / "Show").iterdir())

    client.post("/api/plan/import", json={
        "plan": plan, "source_root": str(there),
        "destination_root": str(tmp_path / "there" / "library")})

    assert sorted(p.name for p in (there / "Show").iterdir()) == before
    assert not any((tmp_path / "there" / "library").iterdir())


def test_a_root_that_does_not_exist_is_refused(client, here):
    response = client.post("/api/plan/import", json={
        "plan": '{"format": "cinesort-plan", "version": 1, "rows": [{"source": "a.mkv"}]}',
        "source_root": "/nowhere/at/all"})
    assert response.status_code == 400
    assert "does not exist" in response.json()["detail"]


def test_a_bad_document_over_http_is_a_400_with_a_reason(client, here):
    response = client.post("/api/plan/import",
                           json={"plan": "nonsense", "source_root": str(here)})
    assert response.status_code == 400
    assert "readable JSON" in response.json()["detail"]


# ── CS-002: a document proposes, it does not approve ─────────────────────

def test_every_imported_row_arrives_as_a_suggestion(here, there, tmp_path):
    from app.core import decision
    document = exported(here, tmp_path / "here" / "library")

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    proposed = [match for match in resolved["matches"] if match]
    assert proposed
    assert all(match["decision"] == decision.REVIEW for match in proposed)
    assert all(match["reason_codes"] == [decision.IMPORTED_PLAN] for match in proposed)
    assert not any(decision.eligible(match, 0.0) for match in proposed)


def test_a_document_cannot_declare_its_own_rows_confirmed(here, there, tmp_path):
    from app.core import decision
    document = exported(here, tmp_path / "here" / "library")
    for row in document["rows"]:
        row.update(decision=decision.CONFIRMED, reason_codes=[], approved=True)

    resolved = plan_io.resolve_plan(document, there, tmp_path / "there" / "library")

    for match in (m for m in resolved["matches"] if m):
        assert match["decision"] == decision.REVIEW
        assert "approved" not in match


@pytest.mark.parametrize("kind", ["manual", "split", "music"])
@pytest.mark.parametrize("mapped", [True, False])
def test_local_proposal_survives_plan_refresh(client, here, there, tmp_path, kind, mapped):
    source = here / "Show" / EPISODES[0]
    base = tmp_path / "here/library" if mapped else source.parent
    target = tmp_path / "there/library" if mapped else there / "Show"
    entry = {"path": str(source), "part": 2, "video_format": "1080p"}
    match = {"matched": True, "manual": kind == "manual", "new_path": str(base / "Picked.mkv"),
             "metadata": {"artist": "A"} if kind == "music" else {"title": "Film"},
             "naming": {"version": 1, "base": str(base), "bindings": {"part": 2, "vf": "1080p"},
                        "template": "{n}{partN} {vf}"}, "approved": True, "replace_existing": True}
    doc = plan_io.build_plan([entry], [match], {"action": "move"}, here, base if mapped else None)
    result = plan_io.resolve_plan(doc, there, target if mapped else None)
    row, file = result["matches"][0], result["files"][0]
    assert not result["held"] and row["new_path"] == str(target / "Picked.mkv")
    assert row["naming"]["base"] == str(target)
    assert not row.get("approved") and not row.get("replace_existing")
    assert file["part"] == 2 and file["video_format"] == "1080p"
    planned = client.post("/api/plan", json={"template": "{n}", "rows": [
        {"original": file["path"], "path": row["imported_path"], "selected": False}]}).json()
    assert planned["rows"][0]["new_path"] == row["new_path"]
    assert not (target / "Picked.mkv").exists()
    if kind == "split":
        rerender = client.post("/api/plan", json={"template": "{n}{partN} {vf}", "rows": [
            {"original": file["path"], "file": file, "metadata": row["metadata"]}]}).json()
        assert rerender["rows"][0]["new_name"] == "Film - Part 2 1080p.mkv"


@pytest.mark.parametrize("field,value", [("identity", [1]), ("settings", [1]),
                                          ("naming", {"bindings": []}), ("metadata", ["x"])])
def test_bad_nested_plan_input_is_controlled(client, here, field, value):
    doc = exported(here, here.parent / "library")
    (doc if field == "settings" else doc["rows"][0])[field] = value
    response = client.post("/api/plan/import", json={"plan": json.dumps(doc), "source_root": str(here)})
    assert response.status_code == 400
