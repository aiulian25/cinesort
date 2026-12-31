"""Named organization profiles — FEAT-004.

Switching between a film library and a music one means changing five
controls in the right order. A profile is that bundle under a name.

The property worth testing hardest is the one that is not about convenience:
**a profile may not loosen the confidence gate**. The review threshold is
what stands between a weak guess and a renamed file, and a saved bundle that
could lower it would be a way to turn a safety check off by picking it from
a dropdown once and forgetting.
"""

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                      # noqa: E402

import app.main as main                                     # noqa: E402
from app.core import profiles                               # noqa: E402
from app.core.scope import BROWSE_ROOTS_VAR, SCOPE_FLAG     # noqa: E402

MOVIES = {"name": "Movies", "action": "move", "datasource": "tmdb",
          "template": "{n} ({y})/{n} ({y})", "destination": "/mnt/films"}
MUSIC = {"name": "Music", "action": "copy", "datasource": "musicbrainz",
         "template": "{artist}/{album}/{track} - {title}", "destination": "/mnt/music"}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv(SCOPE_FLAG, raising=False)


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def save(client, profile, expect=200):
    response = client.post("/api/profiles", json=profile)
    assert response.status_code == expect, response.text
    return response.json()


def names(client):
    return [p["name"] for p in client.get("/api/profiles").json()["profiles"]]


# ── the round trip ───────────────────────────────────────────────────────

def test_a_profile_comes_back_as_it_was_saved(client):
    save(client, MOVIES)

    [stored] = client.get("/api/profiles").json()["profiles"]

    assert stored["name"] == "Movies"
    assert stored["action"] == "move"
    assert stored["template"] == "{n} ({y})/{n} ({y})"
    assert stored["destination"] == "/mnt/films"
    assert stored["datasource"] == "tmdb"


def test_two_profiles_are_both_kept_and_listed_by_name(client):
    """The acceptance criterion: apply Movies, then Music, and get the
    bundle each one meant."""
    save(client, MOVIES)
    save(client, MUSIC)

    stored = {p["name"]: p for p in client.get("/api/profiles").json()["profiles"]}

    assert sorted(stored) == ["Movies", "Music"]
    assert stored["Movies"]["action"] == "move"
    assert stored["Music"]["action"] == "copy"
    assert stored["Music"]["template"].startswith("{artist}")


def test_a_name_is_unique_and_saving_again_replaces(client):
    save(client, MOVIES)
    save(client, dict(MOVIES, action="copy"))

    stored = client.get("/api/profiles").json()["profiles"]

    assert len(stored) == 1
    assert stored[0]["action"] == "copy"


def test_a_name_differing_only_in_case_is_the_same_profile(client):
    save(client, MOVIES)
    save(client, dict(MOVIES, name="MOVIES", action="test"))

    assert names(client) == ["MOVIES"]


def test_a_profile_can_be_deleted(client):
    save(client, MOVIES)
    save(client, MUSIC)

    assert client.delete("/api/profiles/Movies").status_code == 200
    assert names(client) == ["Music"]


def test_deleting_one_that_is_not_there_is_a_404(client):
    assert client.delete("/api/profiles/Nothing").status_code == 404


# ── the gate a profile may not lower ─────────────────────────────────────

def test_a_profile_may_raise_the_review_threshold(client, monkeypatch):
    monkeypatch.setenv("CINESORT_REVIEW_CONFIDENCE", "0.6")

    stored = save(client, dict(MOVIES, review_confidence=0.9))

    assert stored["review_confidence"] == 0.9
    assert stored["effective_review_confidence"] == 0.9


def test_a_profile_cannot_lower_the_review_threshold(client, monkeypatch):
    """Saved as asked, applied as the stricter of the two: the dropdown is
    not a way to disable a safety check."""
    monkeypatch.setenv("CINESORT_REVIEW_CONFIDENCE", "0.75")

    stored = save(client, dict(MOVIES, review_confidence=0.1))

    assert stored["review_confidence"] == 0.1
    assert stored["effective_review_confidence"] == 0.75


def test_a_profile_without_a_threshold_uses_the_instance_one(client, monkeypatch):
    monkeypatch.setenv("CINESORT_REVIEW_CONFIDENCE", "0.55")

    stored = save(client, MOVIES)

    assert stored["review_confidence"] is None
    assert stored["effective_review_confidence"] == 0.55


@pytest.mark.parametrize("value", [-0.1, 1.5, "soon", [0.5]])
def test_a_threshold_that_is_not_a_fraction_is_refused(client, value):
    response = client.post("/api/profiles", json=dict(MOVIES, review_confidence=value))
    assert response.status_code in (400, 422)


def test_the_effective_threshold_rule_on_its_own():
    assert profiles.effective_threshold({"review_confidence": 0.9}, 0.6) == 0.9
    assert profiles.effective_threshold({"review_confidence": 0.2}, 0.6) == 0.6
    assert profiles.effective_threshold({"review_confidence": None}, 0.6) == 0.6
    assert profiles.effective_threshold(None, 0.6) == 0.6


# ── what a profile may name ──────────────────────────────────────────────

def test_a_destination_outside_the_allowed_roots_is_refused(client, monkeypatch, tmp_path):
    """A profile is a saved instruction to write somewhere. If this
    deployment is confined to its roots, a saved bundle cannot escape them —
    otherwise the restriction lasts until somebody saves a profile."""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    monkeypatch.setenv(SCOPE_FLAG, "1")
    monkeypatch.setenv(BROWSE_ROOTS_VAR, str(allowed))

    refused = client.post("/api/profiles", json=dict(MOVIES, destination="/etc"))
    accepted = client.post("/api/profiles", json=dict(MOVIES, destination=str(allowed)))

    assert refused.status_code == 400
    assert "outside the folders" in refused.json()["detail"]
    assert accepted.status_code == 200


def test_an_unscoped_deployment_accepts_any_destination(client):
    assert save(client, dict(MOVIES, destination="/anywhere/at/all"))["destination"] \
        == "/anywhere/at/all"


@pytest.mark.parametrize("field, value", [
    ("datasource", "netflix"),
    ("media_type", "podcast"),
    ("template", "x" * (profiles.MAX_TEMPLATE + 1)),
])
def test_a_value_outside_the_contract_is_refused(client, field, value):
    assert client.post("/api/profiles", json={**MOVIES, field: value}).status_code == 400


@pytest.mark.parametrize("name", ["", "   ", None, 5])
def test_a_profile_without_a_usable_name_is_refused(name):
    with pytest.raises(profiles.ProfileError):
        profiles.clean_name(name)


def test_a_name_cannot_carry_markup():
    cleaned = profiles.clean_name('<script>alert(1)</script>')
    assert not set(cleaned) & set("<>\"&")


def test_more_profiles_than_the_cap_are_refused(client, monkeypatch):
    monkeypatch.setattr(profiles, "MAX_PROFILES", 2)
    save(client, dict(MOVIES, name="one"))
    save(client, dict(MOVIES, name="two"))

    assert client.post("/api/profiles", json=dict(MOVIES, name="three")).status_code == 400


# ── storage ──────────────────────────────────────────────────────────────

def test_the_file_is_owner_only(client, tmp_path):
    save(client, MOVIES)
    assert oct(profiles.profiles_file().stat().st_mode & 0o777) == "0o600"


def test_a_malformed_file_is_no_profiles_rather_than_a_crash(client, tmp_path):
    save(client, MOVIES)
    profiles.profiles_file().write_text("{ not json", encoding="utf-8")

    assert client.get("/api/profiles").json()["profiles"] == []


def test_a_file_from_a_future_version_is_not_guessed_at(client):
    save(client, MOVIES)
    path = profiles.profiles_file()
    document = json.loads(path.read_text(encoding="utf-8"))
    document["version"] = profiles.PROFILE_VERSION + 1
    path.write_text(json.dumps(document), encoding="utf-8")

    assert client.get("/api/profiles").json()["profiles"] == []


def test_one_unusable_row_does_not_cost_the_rest_of_the_file(client):
    save(client, MOVIES)
    save(client, MUSIC)
    path = profiles.profiles_file()
    document = json.loads(path.read_text(encoding="utf-8"))
    document["profiles"].insert(0, {"name": "", "action": "move"})
    path.write_text(json.dumps(document), encoding="utf-8")

    assert names(client) == ["Movies", "Music"]


def test_template_presets_are_a_separate_store_and_are_untouched(client):
    """The acceptance criterion about migration: profiles are new, and the
    template-only presets people already have keep working."""
    client.put("/api/prefs", json={"custom_presets": [{"label": "Mine", "template": "{n}"}]})
    save(client, MOVIES)

    assert client.get("/api/prefs").json()["custom_presets"] == [
        {"label": "Mine", "template": "{n}"}]
    assert names(client) == ["Movies"]


def test_profile_list_rechecks_instance_without_rewriting_profile(client, monkeypatch):
    save(client, dict(MOVIES, review_confidence=.9))
    before = profiles.profiles_file().read_bytes()
    for threshold in (.95, .6):
        monkeypatch.setenv("CINESORT_REVIEW_CONFIDENCE", str(threshold))
        current = client.get("/api/profiles").json()["profiles"][0]
        assert current["review_confidence"] == .9
        assert current["effective_review_confidence"] == max(.9, threshold)
        assert profiles.profiles_file().read_bytes() == before


@pytest.mark.parametrize("document", ['{"version": 2, "profiles": []}', '{"version":1}', '{broken', 'unreadable'])
def test_unsafe_profiles_preserve_bytes(client, monkeypatch, document):
    path = profiles.profiles_file()
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(document)
    if document == 'unreadable':
        original = Path.read_text

        def deny(self, *args, **kwargs):
            if self == path:
                raise PermissionError("offline")
            return original(self, *args, **kwargs)
        monkeypatch.setattr(Path, "read_text", deny)
    assert client.get("/api/profiles").json()["profiles"] == []
    for response in (client.post("/api/profiles", json=MOVIES), client.delete("/api/profiles/Music")):
        assert response.status_code == 400 and "profiles.json" in response.json()["detail"]
        assert path.read_bytes() == document.encode()


def test_malformed_neighbor_and_temporarily_hidden_root_survive_edits(client, monkeypatch, tmp_path):
    path = profiles.profiles_file()
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    save(client, MUSIC)
    bad = [{"name": "Bad", "datasource": [1]}, {"name": "Broken", "destination": "a\x00b"},
           {"name": "Unsafe", "subfolders": "false"}, {"name": "Unknown", "action": []}]
    doc = json.loads(path.read_text())
    doc["profiles"].extend(bad)
    doc["other"] = "kept"
    path.write_text(json.dumps(doc))
    monkeypatch.setenv(SCOPE_FLAG, "1")
    monkeypatch.setenv(BROWSE_ROOTS_VAR, str(allowed))
    save(client, dict(MOVIES, destination=str(allowed)))
    assert [p["name"] for p in profiles.load_profiles()] == [MOVIES["name"]]
    before = path.read_bytes()
    assert client.post("/api/profiles", json={"name": "music"}).status_code == 400
    assert client.delete("/api/profiles/Music").status_code == 400
    assert path.read_bytes() == before
    assert client.delete("/api/profiles/" + MOVIES["name"]).status_code == 200
    monkeypatch.delenv(SCOPE_FLAG)
    assert [p["name"] for p in profiles.load_profiles()] == ["Music"]
    stored = json.loads(path.read_text())
    assert stored["other"] == "kept" and all(row in stored["profiles"] for row in bad)
