"""Saved review sessions — FEAT-001.

The scan and the match are repeatable. The review is not: every manual
correction, remap, hand-written name and selection decision lived in three
arrays in the page and died with the tab.

Two things decide whether this feature is safe rather than merely useful,
and both are tested here harder than the happy path:

  * **resuming executes nothing** — it fills the review, and a row whose file
    moved or changed comes back held, so a decision made about a file that no
    longer exists cannot be acted on;
  * **the store is a file the server owns**, written from a browser payload —
    so the fields are an allow-list, the quota holds, and the id in the URL
    names a file.

Every test works under `tmp_path`, with `CINESORT_DATA_DIR` redirected, so
nothing here can see or touch a real session.
"""

import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                      # noqa: E402

import app.main as main                                     # noqa: E402
from app.core import sessions                               # noqa: E402


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


@pytest.fixture
def media(tmp_path):
    """Three real files, because a session is about what is on disk."""
    folder = tmp_path / "media"
    folder.mkdir()
    paths = []
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        path = folder / name
        path.write_text("x" * 10)
        paths.append(path)
    return paths


def rows(paths):
    files = [{"path": str(p), "filename": p.name, "media_type": "series",
              "clean_name": p.stem} for p in paths]
    matches = [{"original": str(p), "matched": True, "score": 0.9,
                "new_name": f"new-{p.name}", "new_path": str(p.parent / f"new-{p.name}")}
               for p in paths]
    return files, matches


def save(client, paths, *, name="Friday batch", selected=None, matches=None,
         settings=None, files=None):
    built_files, built_matches = rows(paths)
    response = client.post("/api/sessions", json={
        "name": name,
        "files": files if files is not None else built_files,
        "matches": built_matches if matches is None else matches,
        "selected": [str(p) for p in (paths if selected is None else selected)],
        "settings": settings or {"template": "{n}/{s00e00}", "action": "move"},
    })
    assert response.status_code == 200, response.text
    return response.json()


# ── the round trip ───────────────────────────────────────────────────────

def test_a_reviewed_batch_comes_back_with_identical_decisions(client, media):
    """The acceptance criterion: save, come back, same decisions."""
    saved = save(client, media, selected=media[:2],
                 settings={"template": "{n} ({y})", "action": "copy"})

    resumed = client.get(f"/api/sessions/{saved['id']}").json()

    assert [f["filename"] for f in resumed["files"]] == ["a.mkv", "b.mkv", "c.mkv"]
    assert [m["new_name"] for m in resumed["matches"]] == ["new-a.mkv", "new-b.mkv", "new-c.mkv"]
    assert resumed["selected"] == [str(p) for p in media[:2]]
    assert resumed["settings"] == {"template": "{n} ({y})", "action": "copy"}
    assert resumed["held"] == 0


def test_a_manual_name_survives_the_round_trip(client, media):
    """The decisions worth saving are the ones that cost something: a name
    typed by hand is not recoverable by matching again."""
    files, matches = rows(media)
    matches[1] = {"original": str(media[1]), "matched": True, "manual": True,
                  "new_name": "The Thing I Typed.mkv", "score": 1.0}
    saved = save(client, media, matches=matches)

    resumed = client.get(f"/api/sessions/{saved['id']}").json()

    assert resumed["matches"][1]["manual"] is True
    assert resumed["matches"][1]["new_name"] == "The Thing I Typed.mkv"


def test_an_unmatched_row_stays_unmatched(client, media):
    files, matches = rows(media)
    matches[2] = None
    saved = save(client, media, matches=matches)

    resumed = client.get(f"/api/sessions/{saved['id']}").json()

    assert resumed["matches"][2] is None
    assert len(resumed["matches"]) == len(resumed["files"])


def test_the_listing_shows_what_is_in_a_session_without_its_rows(client, media):
    save(client, media, name="Friday batch", selected=media[:1])

    [listed] = client.get("/api/sessions").json()["sessions"]

    assert listed["name"] == "Friday batch"
    assert listed["counts"] == {"files": 3, "matched": 3, "selected": 1}
    assert "files" not in listed and "matches" not in listed


# ── files that moved or changed ──────────────────────────────────────────

def test_a_file_that_is_gone_comes_back_held(client, media):
    saved = save(client, media)
    media[0].unlink()

    resumed = client.get(f"/api/sessions/{saved['id']}").json()

    assert resumed["held"] == 1
    assert resumed["files"][0]["state"] == "missing"
    assert resumed["matches"][0]["stale"] is True
    assert "no longer where it was" in resumed["matches"][0]["plan_error"]


def test_a_file_that_changed_comes_back_held(client, media):
    """Same path, different file. The decision was made about the old one."""
    saved = save(client, media)
    media[1].write_text("something else entirely")

    resumed = client.get(f"/api/sessions/{saved['id']}").json()

    assert resumed["held"] == 1
    assert resumed["files"][1]["state"] == "changed"
    assert resumed["matches"][1]["stale"] is True
    assert "match it again" in resumed["matches"][1]["plan_error"]


def test_an_untouched_file_is_not_held(client, media):
    saved = save(client, media)
    media[0].unlink()

    resumed = client.get(f"/api/sessions/{saved['id']}").json()

    assert resumed["files"][2]["state"] == "ok"
    assert not resumed["matches"][2].get("stale")


def test_a_held_row_carries_the_flag_that_already_blocks_execution(client, media):
    """`stale` is the existing contract for "in the review, not executable" —
    planRow() skips it and the rename preflight reports it. A resumed row
    uses the same flag rather than a new one nothing else checks."""
    saved = save(client, media)
    media[0].unlink()

    held = client.get(f"/api/sessions/{saved['id']}").json()["matches"][0]

    assert held["stale"] is True
    assert held["plan_error"]


def test_resuming_renames_nothing(client, media):
    """Nothing on disk may move because a review was loaded."""
    saved = save(client, media)
    before = {p.name: p.read_text() for p in media}

    client.get(f"/api/sessions/{saved['id']}")

    assert {p.name: p.read_text() for p in media if p.exists()} == before
    assert all(p.exists() for p in media)


# ── saving again, and deleting ───────────────────────────────────────────

def test_saving_under_the_same_name_replaces_rather_than_duplicates(client, media):
    first = save(client, media, name="Friday batch", selected=media)
    second = save(client, media, name="Friday batch", selected=media[:1])

    listed = client.get("/api/sessions").json()["sessions"]

    assert len(listed) == 1
    assert second["id"] == first["id"]
    assert listed[0]["counts"]["selected"] == 1


def test_a_session_can_be_deleted_and_is_then_gone(client, media):
    saved = save(client, media)

    assert client.delete(f"/api/sessions/{saved['id']}").status_code == 200
    assert client.get("/api/sessions").json()["sessions"] == []
    assert client.get(f"/api/sessions/{saved['id']}").status_code == 404


def test_deleting_something_that_is_not_there_is_a_404(client):
    assert client.delete(f"/api/sessions/{'a' * 16}").status_code == 404


def test_the_oldest_session_is_evicted_past_the_quota(client, media, monkeypatch):
    monkeypatch.setattr(sessions, "MAX_SESSIONS", 3)
    for index in range(4):
        save(client, media, name=f"batch {index}")
        time.sleep(0.01)      # distinct saved_at, so "oldest" is well defined

    names = [s["name"] for s in client.get("/api/sessions").json()["sessions"]]

    assert len(names) == 3
    assert "batch 0" not in names
    assert "batch 3" in names


# ── what a session may hold ──────────────────────────────────────────────

def test_a_field_the_store_does_not_know_is_dropped_not_written(client, media, tmp_path):
    """The payload comes from a browser and is written to a file the server
    owns. An allow-list is also why no API key can end up in one."""
    files, _ = rows(media)
    files[0]["api_key"] = "sk-not-a-real-key-but-still-not-stored"
    files[0]["note"] = "something the client invented"
    saved = save(client, media, files=files)

    stored = (tmp_path / "config" / "sessions" / f"{saved['id']}.json").read_text(encoding="utf-8")

    assert "sk-not-a-real-key" not in stored
    assert "something the client invented" not in stored
    assert "a.mkv" in stored


def test_a_selection_naming_a_file_not_in_the_session_is_dropped(client, media):
    saved = save(client, media, selected=[media[0], Path("/media/somewhere-else.mkv")])

    resumed = client.get(f"/api/sessions/{saved['id']}").json()

    assert resumed["selected"] == [str(media[0])]


def test_an_empty_review_is_refused(client):
    response = client.post("/api/sessions", json={"name": "nothing", "files": []})
    assert response.status_code in (400, 422)


def test_a_file_without_a_path_is_refused(client):
    response = client.post("/api/sessions",
                           json={"name": "broken", "files": [{"filename": "a.mkv"}]})
    assert response.status_code == 400


def test_more_files_than_the_cap_are_refused(client, monkeypatch):
    monkeypatch.setattr(sessions, "MAX_FILES", 2)
    files = [{"path": f"/media/{i}.mkv", "filename": f"{i}.mkv"} for i in range(3)]
    response = client.post("/api/sessions", json={"name": "big", "files": files})
    assert response.status_code == 400


@pytest.mark.parametrize("name, expected", [
    ("  Friday   batch  ", "Friday batch"),
    ("Season 2 (fixed)", "Season 2 (fixed)"),      # brackets are part of names
    ("x" * 200, "x" * sessions.MAX_NAME),
])
def test_a_name_is_reduced_to_something_safe_to_store_and_show(name, expected):
    assert sessions.clean_name(name) == expected


@pytest.mark.parametrize("name", [
    "<script>alert(1)</script>",
    'batch" onerror="x',
    "batch\u0000null",
    "line\nbreak",
])
def test_nothing_markup_shaped_survives_a_name(name):
    """The name goes straight back into a list in the page. esc() escapes it
    there too, but a name that cannot carry markup in the first place is one
    less thing depending on that."""
    cleaned = sessions.clean_name(name)
    assert not set(cleaned) & set("<>\"&\u0000\n\r")


@pytest.mark.parametrize("name", ["", "   ", "\n", None, 7])
def test_a_session_without_a_usable_name_is_refused(name):
    with pytest.raises(sessions.SessionError):
        sessions.clean_name(name)


# ── the id names a file ──────────────────────────────────────────────────

@pytest.mark.parametrize("session_id", [
    "../../../etc/passwd", "..", "", "a" * 15, "a" * 17, "ZZZZZZZZZZZZZZZZ",
    "a/../../b", "0123456789abcdeg",
])
def test_an_id_that_is_not_an_id_reaches_no_file(session_id):
    assert sessions._path_for(session_id) is None
    assert sessions.load_session(session_id) is None
    assert sessions.delete_session(session_id) is False


def test_a_traversal_id_over_http_is_refused(client, media, tmp_path):
    secret = tmp_path / "config" / "keys.env"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("TMDB_API_KEY=not-a-real-key")
    save(client, media)

    response = client.get("/api/sessions/..%2F..%2Fconfig%2Fkeys.env")

    assert response.status_code == 404
    assert "not-a-real-key" not in response.text


def test_a_corrupt_session_file_is_a_missing_one(client, media, tmp_path):
    saved = save(client, media)
    (tmp_path / "config" / "sessions" / f"{saved['id']}.json").write_text("{ not json")

    assert client.get(f"/api/sessions/{saved['id']}").status_code == 404
    assert client.get("/api/sessions").json()["sessions"] == []


def test_a_session_from_a_future_version_is_not_guessed_at(client, media, tmp_path):
    """Half-understanding a review is worse than refusing it."""
    saved = save(client, media)
    path = tmp_path / "config" / "sessions" / f"{saved['id']}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["version"] = sessions.SESSION_VERSION + 1
    path.write_text(json.dumps(record))

    assert client.get(f"/api/sessions/{saved['id']}").status_code == 404


def test_the_session_directory_is_owner_only(client, media, tmp_path):
    saved = save(client, media)
    directory = tmp_path / "config" / "sessions"

    assert oct(directory.stat().st_mode & 0o777) == "0o700"
    assert oct((directory / f"{saved['id']}.json").stat().st_mode & 0o777) == "0o600"
