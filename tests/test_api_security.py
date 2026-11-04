"""The trust boundary in front of the API — FIX-004.

Every endpoint here is an authority over somebody's files. Before this there
was nothing in front of that authority: R15 sent a foreign Origin and Host to
a mutating endpoint and got 200, and a published Docker port handed browse,
scan, rename, settings and history to the whole LAN with no identity at all.

The rules under test, in the order they apply:
  1. a cross-site request is refused whatever else it carries;
  2. a configured token must match;
  3. without a token, only loopback is served.
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL          # noqa: E402

import app.main as main                          # noqa: E402
from app.core.auth import (                      # noqa: E402
    ALLOW_UNAUTHENTICATED, TOKEN_HEADER, check_request, host_name, is_loopback,
)

SECRET = "a9f3c1d7e5b2" * 4
OTHER_SECRET = "deadbeef" * 8

# One read, one enumeration, one configuration read and three mutations: the
# finding is that ALL of them were open, not just rename.
GUARDED = [
    ("GET", "/api/history", None),
    ("GET", "/api/browse", None),
    ("GET", "/api/settings", None),
    ("POST", "/api/scan-cancel", {}),
    ("POST", "/api/scan", {"path": "/tmp"}),
    ("DELETE", "/api/history", None),
]


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """A store of its own, so a refused-request test cannot touch real state."""
    from app.core.history import RenameHistory
    (tmp_path / "history.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(main, "history", RenameHistory(tmp_path / "history.json"))
    monkeypatch.delenv("CINESORT_TOKEN", raising=False)
    monkeypatch.delenv(ALLOW_UNAUTHENTICATED, raising=False)
    monkeypatch.delenv("CINESORT_ALLOWED_ORIGINS", raising=False)
    return tmp_path


def lan_client(host="192.168.1.50:8888"):
    """A client that reaches CineSort under a non-loopback name, as a browser
    on another machine does."""
    return TestClient(main.app, base_url=f"http://{host}")


# ── rule 1: cross-site ───────────────────────────────────────────────────

@pytest.mark.parametrize("method, path, body", GUARDED)
def test_a_cross_site_request_is_refused(isolated, method, path, body):
    """R15. The victim's own browser holds the access; the attacker only has to
    make it click."""
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL)
    response = client.request(method, path, json=body,
                              headers={"Origin": "https://attacker.example"})

    assert response.status_code == 403
    assert "another site" in response.json()["detail"]


def test_a_cross_site_rename_cannot_move_a_file(isolated):
    """The one that matters: the refusal has to happen before the worker."""
    source = isolated / "Movie.2010.mkv"
    source.write_bytes(b"mine")
    destination = isolated / "lib" / "Movie (2010).mkv"

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).post(
        "/api/rename",
        json={"operations": [{"original": str(source), "new_path": str(destination)}],
              "action": "move"},
        headers={"Origin": "https://attacker.example"})

    assert response.status_code == 403
    assert source.read_bytes() == b"mine"
    assert not destination.exists()


def test_a_form_post_with_no_origin_is_refused_by_fetch_metadata(isolated):
    """A cross-site form POST carries no Origin; the browser says so instead."""
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).post(
        "/api/scan-cancel", json={}, headers={"Sec-Fetch-Site": "cross-site"})

    assert response.status_code == 403


def test_the_apps_own_page_is_not_cross_site(isolated):
    """Same-origin requests send an Origin too — refusing those would refuse
    the only legitimate browser client there is."""
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).get(
        "/api/history", headers={"Origin": "http://127.0.0.1",
                                 "Sec-Fetch-Site": "same-origin"})

    assert response.status_code == 200


def test_a_cross_site_request_is_refused_even_with_the_right_token(isolated, monkeypatch):
    """Rule 1 is not negotiable: a token in a cross-site request means the
    token leaked, not that the request is legitimate."""
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).post(
        "/api/scan-cancel", json={},
        headers={"Origin": "https://attacker.example", TOKEN_HEADER: SECRET})

    assert response.status_code == 403


def test_a_proxys_own_origin_can_be_allowed(isolated, monkeypatch):
    """A reverse proxy commonly rewrites Host while the browser sends the
    public name, which would otherwise read as cross-origin."""
    monkeypatch.setenv("CINESORT_ALLOWED_ORIGINS",
                       "https://cinesort.example.com, https://other.example")
    monkeypatch.setenv(ALLOW_UNAUTHENTICATED, "1")

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).get(
        "/api/history", headers={"Origin": "https://cinesort.example.com"})

    assert response.status_code == 200


# ── rule 2: the token ────────────────────────────────────────────────────

@pytest.mark.parametrize("method, path, body", GUARDED)
def test_nothing_is_served_without_the_token(isolated, monkeypatch, method, path, body):
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).request(
        method, path, json=body)

    assert response.status_code == 401
    assert "token" in response.json()["detail"]


@pytest.mark.parametrize("presented", ["", "wrong", OTHER_SECRET, SECRET[:-1]])
def test_a_wrong_token_is_refused(isolated, monkeypatch, presented):
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).get(
        "/api/history", headers={TOKEN_HEADER: presented})

    assert response.status_code == 401


@pytest.mark.parametrize("headers, params", [
    ({TOKEN_HEADER: SECRET}, None),
    ({"Authorization": f"Bearer {SECRET}"}, None),
    ({}, {"token": SECRET}),
])
def test_every_carrier_of_the_token_works(isolated, monkeypatch, headers, params):
    """Header for the app, bearer for scripts, query for a browser download —
    which cannot set a header."""
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).get(
        "/api/history", headers=headers, params=params)

    assert response.status_code == 200


def test_a_token_lets_a_remote_client_in(isolated, monkeypatch):
    """The supported server deployment: published port, token set."""
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)
    response = lan_client().get("/api/history", headers={TOKEN_HEADER: SECRET})

    assert response.status_code == 200


# ── rule 3: loopback when there is no token ──────────────────────────────

@pytest.mark.parametrize("method, path, body", GUARDED)
def test_a_remote_client_without_a_token_is_refused(isolated, method, path, body):
    response = lan_client().request(method, path, json=body)

    assert response.status_code == 403
    detail = response.json()["detail"]
    # The migration path has to be in the refusal itself: this is what an
    # existing LAN install sees after upgrading.
    assert "CINESORT_TOKEN" in detail
    assert ALLOW_UNAUTHENTICATED in detail


def test_a_rebinding_host_cannot_reach_a_tokenless_instance(isolated):
    """A page that makes the browser resolve its own domain to 127.0.0.1 still
    sends that domain as the Host."""
    response = lan_client("attacker.example").get("/api/browse")

    assert response.status_code == 403


def test_loopback_still_works_without_any_configuration(isolated):
    """The desktop app and a localhost-only Docker install must not need a
    single setting changed."""
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL).get("/api/history")

    assert response.status_code == 200


def test_a_proxy_deployment_can_opt_out_of_both(isolated, monkeypatch):
    monkeypatch.setenv(ALLOW_UNAUTHENTICATED, "1")
    response = lan_client().get("/api/history")

    assert response.status_code == 200


# ── what stays reachable ─────────────────────────────────────────────────

def test_the_app_shell_is_public(isolated):
    """The page has to load before it can authenticate anything, and it
    carries no data of its own."""
    for path in ("/", "/static/app.js"):
        assert TestClient(main.app, base_url=LOOPBACK_BASE_URL).get(path).status_code == 200


def test_the_shell_stays_public_with_a_token_configured(isolated, monkeypatch):
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)
    assert TestClient(main.app, base_url=LOOPBACK_BASE_URL).get("/").status_code == 200


def test_the_health_check_needs_no_token_but_only_answers_locally(isolated, monkeypatch):
    """The container probe runs every 30 s as root-less curl inside the
    container; making it carry a secret is how health checks rot."""
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)

    local = TestClient(main.app, base_url=LOOPBACK_BASE_URL).get("/api/health")
    remote = lan_client().get("/api/health")

    assert local.status_code == 200
    assert local.json()["status"] == "ok"
    # The instance digest the desktop shell checks (FIX-006) rides along; the
    # secret itself never does.
    assert SECRET not in local.text
    assert remote.status_code == 403


# ── the policy itself ────────────────────────────────────────────────────

@pytest.mark.parametrize("header, expected", [
    ("127.0.0.1", "127.0.0.1"),
    ("127.0.0.1:8888", "127.0.0.1"),
    ("LOCALHOST:47299", "localhost"),
    ("[::1]:8888", "[::1]"),
    ("192.168.1.5:8888", "192.168.1.5"),
    ("", ""),
])
def test_the_host_header_is_parsed_the_way_a_browser_sends_it(header, expected):
    assert host_name(header) == expected


@pytest.mark.parametrize("header", ["127.0.0.1:8888", "localhost", "[::1]:1", "::1"])
def test_loopback_names_are_recognised(header):
    assert is_loopback(header)


@pytest.mark.parametrize("header", ["192.168.1.5:8888", "cinesort.lan", "", "0.0.0.0:8888"])
def test_everything_else_is_not_loopback(header):
    assert not is_loopback(header)


def test_a_null_origin_is_not_treated_as_cross_site(monkeypatch):
    """A sandboxed iframe and some privacy extensions send Origin: null. It
    carries no information, so rules 2 and 3 decide — not a blanket refusal
    that would break a legitimate local client."""
    monkeypatch.delenv("CINESORT_TOKEN", raising=False)
    monkeypatch.delenv(ALLOW_UNAUTHENTICATED, raising=False)

    assert check_request("/api/history", "127.0.0.1:8888", origin="null") is None
