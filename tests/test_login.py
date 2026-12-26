"""Sign-in by password — what a browser on another machine goes through.

The password is the app's own: generated on the first sign-in anyone needs,
replaceable in Settings, and held to the same strength rules either way.
"""

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                          # noqa: E402
from app.core import login                       # noqa: E402
from app.core.auth import ALLOW_UNAUTHENTICATED, TOKEN_HEADER    # noqa: E402

LAN_PEER = ("192.168.1.50", 50000)
STRONG = "Corr3ct-Horse-Battery!"
ANOTHER_STRONG = "An0ther-Stapl3-Entirely?"


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CINESORT_TOKEN", raising=False)
    monkeypatch.delenv(ALLOW_UNAUTHENTICATED, raising=False)
    monkeypatch.setattr(login, "_attempts", login._Attempts())
    return tmp_path


def remote():
    return TestClient(main.app, base_url="http://192.168.1.50:8888", client=LAN_PEER)


def local():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def generated_password(capsys) -> str:
    """Make a remote request and read the password off the log, as a user does."""
    remote().get("/api/prefs")
    announced = [line for line in capsys.readouterr().err.splitlines()
                 if "Sign-in password" in line]
    assert len(announced) == 1
    return announced[0].rsplit(" ", 1)[1]


# ── the policy ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("password, missing", [
    ("Sh0rt-pw!", "at least 12 characters"),
    ("alllowercase-123!", "an uppercase letter"),
    ("ALLUPPERCASE-123!", "a lowercase letter"),
    ("NoDigitsInHere-!!", "a digit"),
    ("NoSymbols1234567", "a symbol"),
    ("Aa1!" * 40, "no more than 128 characters"),
])
def test_a_weak_password_is_told_what_it_lacks(password, missing):
    assert login.weaknesses(password) == [missing]


def test_a_space_does_not_count_as_the_symbol():
    assert login.weaknesses("Twelve Chars 12") == ["a symbol"]


def test_a_generated_password_meets_the_policy_and_is_never_repeated():
    passwords = {login.generate_password() for _ in range(50)}

    assert len(passwords) == 50
    assert all(not login.weaknesses(password) for password in passwords)


# ── first sign-in ────────────────────────────────────────────────────────

def test_the_password_is_generated_once_and_only_its_hash_is_kept(state, capsys):
    password = generated_password(capsys)
    stored = (state / "config" / "password.json")

    assert not login.weaknesses(password)
    assert password not in stored.read_text()
    assert stored.stat().st_mode & 0o777 == 0o600

    remote().get("/api/prefs")
    assert "Sign-in password" not in capsys.readouterr().err


def test_signing_in_with_the_generated_password_opens_the_api(state, capsys):
    password = generated_password(capsys)

    token = remote().post("/api/login", json={"password": password}).json()["token"]

    assert remote().get("/api/prefs").status_code == 401
    assert remote().get("/api/prefs", headers={TOKEN_HEADER: token}).status_code == 200
    assert remote().get("/api/prefs", headers={TOKEN_HEADER: token + "x"}).status_code == 401


def test_a_wrong_password_is_refused_without_looking_like_a_sign_in_prompt(state, capsys):
    """401 is what makes the page show the sign-in screen; a wrong password
    on that screen must not be mistaken for it."""
    generated_password(capsys)

    response = remote().post("/api/login", json={"password": "not-the-password"})

    assert response.status_code == 403
    assert "token" not in response.json()


def test_a_non_ascii_token_is_refused_rather_than_crashing(state, capsys):
    generated_password(capsys)

    # As bytes: a real client can send one, the test client's str path cannot.
    response = remote().get("/api/prefs", headers={TOKEN_HEADER: "caf\u00e9".encode("latin-1")})

    assert response.status_code == 401


def test_repeated_wrong_passwords_lock_sign_in_even_for_the_right_one(state, capsys):
    password = generated_password(capsys)
    for _ in range(login.MAX_FAILURES):
        remote().post("/api/login", json={"password": "wrong"})

    locked = remote().post("/api/login", json={"password": password})

    assert locked.status_code == 429
    assert "Try again in" in locked.json()["detail"]


def test_a_cross_site_page_cannot_use_the_sign_in(state, capsys):
    password = generated_password(capsys)

    response = remote().post("/api/login", json={"password": password},
                             headers={"Origin": "https://attacker.example"})

    assert response.status_code == 403
    assert "token" not in response.json()


def test_a_corrupt_password_file_is_replaced_not_trusted(state, capsys):
    generated_password(capsys)
    (state / "config" / "password.json").write_text(json.dumps({"session": "guessable"}))

    assert remote().get("/api/prefs", headers={TOKEN_HEADER: "guessable"}).status_code == 401
    assert "Sign-in password" in capsys.readouterr().err


# ── changing it ──────────────────────────────────────────────────────────

def signed_in(capsys):
    password = generated_password(capsys)
    token = remote().post("/api/login", json={"password": password}).json()["token"]
    return password, {TOKEN_HEADER: token}


def test_changing_the_password_signs_other_devices_out(state, capsys):
    password, headers = signed_in(capsys)

    changed = remote().post("/api/password", headers=headers,
                            json={"current": password, "new": STRONG})

    assert changed.status_code == 200
    assert remote().get("/api/prefs", headers=headers).status_code == 401
    assert remote().get("/api/prefs",
                        headers={TOKEN_HEADER: changed.json()["token"]}).status_code == 200
    assert remote().post("/api/login", json={"password": password}).status_code == 403
    assert remote().post("/api/login", json={"password": STRONG}).status_code == 200


def test_changing_the_password_needs_the_current_one(state, capsys):
    _, headers = signed_in(capsys)

    response = remote().post("/api/password", headers=headers,
                             json={"current": "a guess", "new": STRONG})

    assert response.status_code == 403


@pytest.mark.parametrize("weak", ["short", "nouppercase-123!", "NoSymbolsAtAll123"])
def test_a_weak_new_password_is_refused_and_the_old_one_stays(state, capsys, weak):
    password, headers = signed_in(capsys)

    response = remote().post("/api/password", headers=headers,
                             json={"current": password, "new": weak})

    assert response.status_code == 400
    assert response.json()["detail"].startswith("The new password needs ")
    assert remote().get("/api/prefs", headers=headers).status_code == 200


def test_the_new_password_must_differ_from_the_current_one(state, capsys):
    password, headers = signed_in(capsys)

    response = remote().post("/api/password", headers=headers,
                             json={"current": password, "new": password})

    assert response.status_code == 400


def test_changing_the_password_needs_a_signed_in_client(state, capsys):
    password = generated_password(capsys)

    response = remote().post("/api/password", json={"current": password, "new": STRONG})

    assert response.status_code == 401


# ── where sign-in does not apply ─────────────────────────────────────────

def test_this_machine_is_never_asked_to_sign_in(state):
    assert local().get("/api/prefs").status_code == 200
    assert not (state / "config" / "password.json").exists()


def test_settings_offer_the_password_only_once_there_is_one(state, capsys):
    assert local().get("/api/settings").json()["sign_in_enabled"] is False

    generated_password(capsys)

    assert local().get("/api/settings").json()["sign_in_enabled"] is True


@pytest.mark.parametrize("variable, value", [("CINESORT_TOKEN", "an-operators-own-secret"),
                                             (ALLOW_UNAUTHENTICATED, "1")])
def test_a_deployment_that_manages_access_itself_has_no_password(state, monkeypatch,
                                                                 variable, value):
    monkeypatch.setenv(variable, value)
    headers = {TOKEN_HEADER: value}

    assert remote().post("/api/login", headers=headers,
                         json={"password": STRONG}).status_code == 404
    assert remote().post("/api/password", headers=headers,
                         json={"current": STRONG, "new": ANOTHER_STRONG}).status_code == 404
    assert local().get("/api/settings", headers=headers).json()["sign_in_enabled"] is False
    assert not (state / "config" / "password.json").exists()
