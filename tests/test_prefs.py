"""Shared UI preferences — the F15 seam.

The Docker image is the recommended NAS deployment, so one instance faces many
browsers: presets built on the desktop were invisible on the laptop, and a
preset edited in one browser diverged from the watch rule that copied it.

These values arrive from a browser and are written to a file the server owns,
so the interesting cases are the bounds — an unbounded template is a
disk-filler, and a save from one client must never wipe another's work.
"""

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                                     # noqa: E402
from app.core.jobs import STORE_LOCK_SUFFIX              # noqa: E402
from app.core.prefs import (                                 # noqa: E402
    INITIAL_REVISION, MAX_CUSTOM_PRESETS, MAX_PRESET_LABEL, MAX_TEMPLATE,
    PrefsConflict, load_prefs, prefs_file, save_prefs,
)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


# ── storage ──────────────────────────────────────────────────────────────

def test_a_missing_file_is_no_prefs_not_a_crash():
    assert load_prefs() == {"revision": INITIAL_REVISION}


def test_it_lives_beside_the_other_config(tmp_path):
    assert prefs_file() == tmp_path / "config" / "prefs.json"


def test_a_malformed_file_degrades_to_no_prefs():
    prefs_file().parent.mkdir(parents=True, exist_ok=True)
    prefs_file().write_text("{ not json", encoding="utf-8")
    assert load_prefs() == {}


def test_a_save_merges_rather_than_replaces():
    """One browser saving its template must not wipe the presets another
    browser is about to read."""
    save_prefs({"custom_presets": [{"label": "Mine", "template": "{n}"}]})
    merged = save_prefs({"template": "{n} ({y})"})

    assert merged["template"] == "{n} ({y})"
    assert merged["custom_presets"] == [{"label": "Mine", "template": "{n}"}]


def test_an_empty_destination_is_stored_as_a_cleared_one():
    """Clearing the destination is a choice, not a missing value — a client
    that reads prefs next has to see it gone."""
    save_prefs({"destination": "/library"})
    assert save_prefs({"destination": ""})["destination"] == ""
    assert load_prefs()["destination"] == ""


# ── revisions ────────────────────────────────────────────────────────────

def write_legacy(payload: dict) -> None:
    prefs_file().parent.mkdir(parents=True, exist_ok=True)
    prefs_file().write_text(json.dumps(payload), encoding="utf-8")


def test_a_file_from_before_revisions_loads_as_the_first_one():
    write_legacy({"template": "{n}", "custom_presets": [{"label": "Old", "template": "{n}"}]})
    legacy = load_prefs()

    assert legacy["revision"] == INITIAL_REVISION
    assert legacy["template"] == "{n}"
    assert legacy["custom_presets"] == [{"label": "Old", "template": "{n}"}]


@pytest.mark.parametrize("stored", [0, -3, "7", None, {}])
def test_an_unusable_revision_reads_as_the_first_one(stored):
    write_legacy({"template": "{n}", "revision": stored})
    assert load_prefs()["revision"] == INITIAL_REVISION


def test_every_save_moves_the_revision_on():
    first = save_prefs({"template": "{n}"})["revision"]
    assert save_prefs({"template": "{n} ({y})"})["revision"] == first + 1


def test_a_save_that_quotes_no_revision_still_applies():
    """The CLI and any older client save without one, and neither of them
    edits presets — refusing them would break working deployments."""
    save_prefs({"template": "{n}"})
    assert save_prefs({"action": "move"})["action"] == "move"


def test_a_stale_save_is_refused_with_the_state_that_won():
    save_prefs({"template": "{n}"})
    read = load_prefs()
    save_prefs({"template": "{n} ({y})", "revision": read["revision"]})   # another browser

    with pytest.raises(PrefsConflict) as refused:
        save_prefs({"template": "{n}/{t}", "revision": read["revision"]})

    assert refused.value.current["template"] == "{n} ({y})"
    assert load_prefs()["template"] == "{n} ({y})"


def test_two_independent_preset_additions_both_survive():
    """The lost update this revision exists for: each browser adds one preset
    to the list it read, and the slower save used to delete the other's."""
    save_prefs({"custom_presets": [{"label": "X", "template": "{n}"}]})
    first, second = load_prefs(), load_prefs()

    save_prefs({"custom_presets": first["custom_presets"] + [{"label": "A", "template": "{a}"}],
                "revision": first["revision"]})
    with pytest.raises(PrefsConflict) as refused:
        save_prefs({"custom_presets": second["custom_presets"] + [{"label": "B", "template": "{b}"}],
                    "revision": second["revision"]})

    # What the client then does with the state it was handed back.
    won = refused.value.current
    merged = save_prefs({"custom_presets": won["custom_presets"] + [{"label": "B", "template": "{b}"}],
                         "revision": won["revision"]})
    assert [p["label"] for p in merged["custom_presets"]] == ["X", "A", "B"]


def test_the_write_leaves_no_temporary_file_behind_and_is_owner_only():
    save_prefs({"template": "{n}"})

    assert oct(prefs_file().stat().st_mode & 0o777) == "0o600"
    # The store's lock persists beside it, like history.lock: it is how the
    # next writer, in this process or another, waits its turn. It is not a
    # leftover of the write, so it is the one other name allowed here.
    leftovers = sorted(p.name for p in prefs_file().parent.iterdir()
                       if not p.name.endswith(STORE_LOCK_SUFFIX))
    assert leftovers == ["prefs.json"]


# ── bounds ───────────────────────────────────────────────────────────────

def test_too_many_presets_are_refused():
    presets = [{"label": f"p{i}", "template": "{n}"} for i in range(MAX_CUSTOM_PRESETS + 1)]
    with pytest.raises(ValueError):
        save_prefs({"custom_presets": presets})


@pytest.mark.parametrize("preset", [
    {"label": "x" * (MAX_PRESET_LABEL + 1), "template": "{n}"},
    {"label": "ok", "template": "x" * (MAX_TEMPLATE + 1)},
    {"label": "   ", "template": "{n}"},
    {"label": "ok", "template": ""},
    {"label": 5, "template": "{n}"},
    "not a dict",
])
def test_an_unusable_preset_is_dropped_not_stored(preset):
    assert save_prefs({"custom_presets": [preset]})["custom_presets"] == []


@pytest.mark.parametrize("field, value", [
    ("datasource", "netflix"),
    ("template", "x" * (MAX_TEMPLATE + 1)),
    ("subfolders", "yes"),
])
def test_an_unusable_value_is_dropped_and_the_rest_survives(field, value):
    saved = save_prefs({field: value, "action": "move"})
    assert field not in saved
    assert saved["action"] == "move"


# ── the API ──────────────────────────────────────────────────────────────

def test_the_endpoint_round_trips(client):
    assert client.put("/api/prefs", json={"template": "{n} ({y})"}).status_code == 200
    assert client.get("/api/prefs").json()["template"] == "{n} ({y})"


def test_a_thirteenth_preset_is_rejected_by_the_api(client):
    presets = [{"label": f"p{i}", "template": "{n}"} for i in range(MAX_CUSTOM_PRESETS + 1)]
    assert client.put("/api/prefs", json={"custom_presets": presets}).status_code == 422


def test_a_partial_update_leaves_everything_else_alone(client):
    client.put("/api/prefs", json={"template": "{n}", "action": "copy",
                                   "custom_presets": [{"label": "A", "template": "{n}"}]})
    client.put("/api/prefs", json={"action": "move"})

    prefs = client.get("/api/prefs").json()
    assert prefs["action"] == "move"
    assert prefs["template"] == "{n}"
    assert prefs["custom_presets"] == [{"label": "A", "template": "{n}"}]


def test_a_stale_save_is_refused_by_the_api_with_the_state_that_won(client):
    client.put("/api/prefs", json={"template": "{n}"})
    read = client.get("/api/prefs").json()
    client.put("/api/prefs", json={"template": "{n} ({y})", "revision": read["revision"]})

    refused = client.put("/api/prefs", json={"template": "{n}/{t}", "revision": read["revision"]})

    assert refused.status_code == 409
    assert refused.json()["detail"]["current"]["template"] == "{n} ({y})"


def test_the_file_on_disk_is_readable_json(client, tmp_path):
    client.put("/api/prefs", json={"template": "{n} ({y})"})
    stored = json.loads((tmp_path / "config" / "prefs.json").read_text(encoding="utf-8"))
    assert stored["template"] == "{n} ({y})"


def test_device_local_preferences_are_not_stored_server_side(client):
    """The theme and the last-scanned path describe the device you are sitting
    at; syncing them would fight the user across machines."""
    client.put("/api/prefs", json={"template": "{n}"})
    stored = client.get("/api/prefs").json()
    assert "theme" not in stored and "scanPath" not in stored


@pytest.mark.parametrize("document", ['{"version": 2}', '[]', '{broken', 'unreadable'])
def test_unsafe_preferences_preserve_bytes(client, monkeypatch, document):
    path = prefs_file()
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(document)
    if document == 'unreadable':
        original = Path.read_text

        def deny(self, *args, **kwargs):
            if self == path:
                raise PermissionError("offline")
            return original(self, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", deny)
    assert client.get("/api/prefs").json() == {}
    response = client.put("/api/prefs", json={"action": "move"})
    assert response.status_code == 400 and "prefs.json" in response.json()["detail"]
    assert path.read_bytes() == document.encode()


def test_malformed_neighbor_keeps_valid_preference_and_hidden_data(client):
    write_legacy({"version": 1, "datasource": ["bad"], "template": "{n}",
                  "custom_presets": [42], "extra": "keep"})
    assert client.get("/api/prefs").json()["template"] == "{n}"
    assert client.put("/api/prefs", json={"action": "move"}).status_code == 200
    stored = json.loads(prefs_file().read_text())
    assert stored["custom_presets"] == [42] and stored["extra"] == "keep"


def test_two_new_clients_start_at_same_revision_and_stale_put_is_refused(client):
    first, second = [client.get("/api/prefs").json() for _ in range(2)]
    assert first == second == {"revision": INITIAL_REVISION}
    assert not prefs_file().exists()
    won = client.put("/api/prefs", json={**first, "template": "{n}"}).json()
    lost = client.put("/api/prefs", json={**second, "action": "move"})
    assert lost.status_code == 409 and lost.json()["detail"]["current"] == won
    assert client.put("/api/prefs", json={"revision": won["revision"], "action": "move"}).json() == {
        "revision": won["revision"] + 1, "template": "{n}", "action": "move"}
