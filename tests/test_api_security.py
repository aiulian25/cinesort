"""The trust boundary in front of the API — FIX-004.

Every endpoint here is an authority over somebody's files. Before this there
was nothing in front of that authority: R15 sent a foreign Origin and Host to
a mutating endpoint and got 200, and a published Docker port handed browse,
scan, rename, settings and history to the whole LAN with no identity at all.

The rules under test, in the order they apply:
  1. a cross-site request is refused whatever else it carries;
  2. a configured token must match;
  3. without a token, loopback is served and everyone else has to sign in
     (the sign-in itself is covered in test_login.py).
"""

import sys
from pathlib import Path

import json
import logging

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                          # noqa: E402
from app.core.auth import (                      # noqa: E402
    ALLOW_UNAUTHENTICATED, TOKEN_HEADER, check_request, host_name, is_loopback,
    is_loopback_peer, redact_token,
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
    # A refused remote request creates the sign-in password; it belongs here.
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CINESORT_TOKEN", raising=False)
    monkeypatch.delenv(ALLOW_UNAUTHENTICATED, raising=False)
    monkeypatch.delenv("CINESORT_ALLOWED_ORIGINS", raising=False)
    return tmp_path


LAN_PEER = ("192.168.1.50", 50000)


def lan_client(host="192.168.1.50:8888", peer=LAN_PEER):
    """A client on another machine: its connection comes from a LAN address,
    and by default it names the server the way a browser would."""
    return TestClient(main.app, base_url=f"http://{host}", client=peer)


# ── rule 1: cross-site ───────────────────────────────────────────────────

@pytest.mark.parametrize("method, path, body", GUARDED)
def test_a_cross_site_request_is_refused(isolated, method, path, body):
    """R15. The victim's own browser holds the access; the attacker only has to
    make it click."""
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    response = client.request(method, path, json=body,
                              headers={"Origin": "https://attacker.example"})

    assert response.status_code == 403
    assert "another site" in response.json()["detail"]


def test_a_cross_site_rename_cannot_move_a_file(isolated):
    """The one that matters: the refusal has to happen before the worker."""
    source = isolated / "Movie.2010.mkv"
    source.write_bytes(b"mine")
    destination = isolated / "lib" / "Movie (2010).mkv"

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/rename",
        json={"operations": [{"original": str(source), "new_path": str(destination)}],
              "action": "move"},
        headers={"Origin": "https://attacker.example"})

    assert response.status_code == 403
    assert source.read_bytes() == b"mine"
    assert not destination.exists()


def test_a_form_post_with_no_origin_is_refused_by_fetch_metadata(isolated):
    """A cross-site form POST carries no Origin; the browser says so instead."""
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/scan-cancel", json={}, headers={"Sec-Fetch-Site": "cross-site"})

    assert response.status_code == 403


def test_the_apps_own_page_is_not_cross_site(isolated):
    """Same-origin requests send an Origin too — refusing those would refuse
    the only legitimate browser client there is."""
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get(
        "/api/history", headers={"Origin": "http://127.0.0.1",
                                 "Sec-Fetch-Site": "same-origin"})

    assert response.status_code == 200


def test_a_cross_site_request_is_refused_even_with_the_right_token(isolated, monkeypatch):
    """Rule 1 is not negotiable: a token in a cross-site request means the
    token leaked, not that the request is legitimate."""
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/scan-cancel", json={},
        headers={"Origin": "https://attacker.example", TOKEN_HEADER: SECRET})

    assert response.status_code == 403


def test_a_proxys_own_origin_can_be_allowed(isolated, monkeypatch):
    """A reverse proxy commonly rewrites Host while the browser sends the
    public name, which would otherwise read as cross-origin."""
    monkeypatch.setenv("CINESORT_ALLOWED_ORIGINS",
                       "https://cinesort.example.com, https://other.example")
    monkeypatch.setenv(ALLOW_UNAUTHENTICATED, "1")

    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get(
        "/api/history", headers={"Origin": "https://cinesort.example.com"})

    assert response.status_code == 200


# ── rule 2: the token ────────────────────────────────────────────────────

@pytest.mark.parametrize("method, path, body", GUARDED)
def test_nothing_is_served_without_the_token(isolated, monkeypatch, method, path, body):
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).request(
        method, path, json=body)

    assert response.status_code == 401
    assert "token" in response.json()["detail"]


@pytest.mark.parametrize("presented", ["", "wrong", OTHER_SECRET, SECRET[:-1]])
def test_a_wrong_token_is_refused(isolated, monkeypatch, presented):
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get(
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
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get(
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

    assert response.status_code == 401
    # What makes the page show its sign-in screen instead of an error.
    assert response.json()["sign_in"] is True


def test_a_rebinding_host_cannot_reach_a_tokenless_instance(isolated):
    """A page that makes the browser resolve its own domain to 127.0.0.1 still
    sends that domain as the Host. The connection really is local — it is the
    victim's own browser — so this is the case only the Host check stops."""
    response = lan_client("attacker.example", peer=LOOPBACK_CLIENT).get("/api/browse")

    assert response.status_code == 401


@pytest.mark.parametrize("method, path, body", GUARDED)
def test_a_spoofed_loopback_host_from_another_machine_is_refused(isolated, method, path, body):
    """C-1. The loopback gate used to read only the Host header, which the
    client writes: `curl -H 'Host: 127.0.0.1'` from the LAN was treated as
    local and could rename files on a token-less instance — demonstrated
    against a real server before this was fixed."""
    response = lan_client("127.0.0.1").request(method, path, json=body)

    assert response.status_code == 401


def test_a_spoofed_host_cannot_reach_the_health_check(isolated, monkeypatch):
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)

    assert lan_client("localhost").get("/api/health").status_code == 403


def test_an_ipv4_client_on_a_dual_stack_socket_is_local(isolated):
    """On a dual-stack listener an IPv4 loopback client arrives as
    ::ffff:127.0.0.1; refusing it would lock out the local user."""
    client = lan_client("127.0.0.1", peer=("::ffff:127.0.0.1", 50000))

    assert client.get("/api/history").status_code == 200


def test_loopback_still_works_without_any_configuration(isolated):
    """The desktop app and a localhost-only Docker install must not need a
    single setting changed."""
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get("/api/history")

    assert response.status_code == 200


def test_a_proxy_deployment_can_opt_out_of_the_loopback_rule(isolated, monkeypatch):
    monkeypatch.setenv(ALLOW_UNAUTHENTICATED, "1")
    response = lan_client().get("/api/history")

    assert response.status_code == 200


def test_a_configured_token_still_applies_when_the_proxy_flag_is_set(isolated, monkeypatch):
    """M-4. The proxy opt-out returned before the token was checked, so with
    both set the token was silently ignored: an operator who added one "for
    safety" to a compose file already carrying the flag was open to anything
    that could reach the port. The stricter setting has to win."""
    monkeypatch.setenv(ALLOW_UNAUTHENTICATED, "1")
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)

    without = lan_client().get("/api/history")
    wrong = lan_client().get("/api/history", headers={TOKEN_HEADER: OTHER_SECRET})
    right = lan_client().get("/api/history", headers={TOKEN_HEADER: SECRET})

    assert without.status_code == 401
    assert wrong.status_code == 401
    assert right.status_code == 200


# ── what stays reachable ─────────────────────────────────────────────────

def test_the_app_shell_is_public(isolated):
    """The page has to load before it can authenticate anything, and it
    carries no data of its own."""
    for path in ("/", "/static/app.js"):
        assert TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get(path).status_code == 200


def test_the_shell_stays_public_with_a_token_configured(isolated, monkeypatch):
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)
    assert TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get("/").status_code == 200


def test_the_health_check_needs_no_token_but_only_answers_locally(isolated, monkeypatch):
    """The container probe runs every 30 s as root-less curl inside the
    container; making it carry a secret is how health checks rot."""
    monkeypatch.setenv("CINESORT_TOKEN", SECRET)

    local = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get("/api/health")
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


@pytest.mark.parametrize("address, expected", [
    ("127.0.0.1", True), ("127.8.9.1", True), ("::1", True),
    ("::ffff:127.0.0.1", True),
    ("192.168.1.5", False), ("172.17.0.1", False), ("::ffff:10.0.0.1", False),
    # Not an address at all — Starlette's TestClient default, a unix socket,
    # an absent peer — is never loopback.
    ("testclient", False), ("", False), (None, False), ("localhost", False),
])
def test_the_peer_address_is_judged_as_an_address(address, expected):
    assert is_loopback_peer(address) is expected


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

    assert check_request("/api/history", "127.0.0.1:8888", origin="null",
                         client_host="127.0.0.1") is None


# ── M-1: the token never reaches a log line ──────────────────────────────

@pytest.mark.parametrize("target, expected", [
    ("/api/prefs?token=abc", "/api/prefs?token=REDACTED"),
    ("/api/x?a=1&token=abc&b=2", "/api/x?a=1&token=REDACTED&b=2"),
    ("/api/x?Token=abc", "/api/x?Token=REDACTED"),
    ("/api/history/export.csv?token=a%2Bb", "/api/history/export.csv?token=REDACTED"),
    # Other parameters that merely contain the word are left alone.
    ("/api/x?tokens=keep&mytoken=keep", "/api/x?tokens=keep&mytoken=keep"),
    ("/api/x", "/api/x"),
])
def test_a_query_token_is_redacted(target, expected):
    assert redact_token(target) == expected


def test_the_access_log_line_carries_no_token():
    """M-1. Uvicorn writes the request target verbatim, and the desktop shell
    has to use `?token=` for the history CSV (the OS browser cannot send a
    header). Before the filter, the secret appeared in the log as written.
    The record is shaped the way uvicorn builds it."""
    record = logging.LogRecord(
        main.ACCESS_LOGGER, logging.INFO, __file__, 0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", "/api/history/export.csv?token=SUPERSECRET123", "1.1", 200),
        None)

    for log_filter in logging.getLogger(main.ACCESS_LOGGER).filters:
        log_filter.filter(record)

    line = record.getMessage()
    assert "SUPERSECRET123" not in line
    assert "token=REDACTED" in line


# ── H-1: a batch is bounded before it costs anything ─────────────────────

@pytest.mark.parametrize("model, field", [
    ("BatchScanRequest", "paths"), ("MatchRequest", "files"),
    ("RenameRequest", "operations"), ("PlanRequest", "rows"),
])
def test_every_batch_list_is_bounded(model, field):
    """These four were unbounded while newer endpoints capped theirs. The
    ceiling is one shared number, so nothing CineSort produces is refused by
    another part of it."""
    constraints = getattr(main, model).model_fields[field].metadata
    limits = [getattr(c, "max_length", None) for c in constraints]

    assert main.MAX_BATCH_FILES in limits


def test_an_oversized_batch_is_refused_with_a_sentence(isolated):
    files = [{"path": f"/m/f{i}.mkv"} for i in range(main.MAX_BATCH_FILES + 1)]
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).post(
        "/api/match", json={"files": files, "datasource": "tmdb"})

    assert response.status_code == 422
    assert str(main.MAX_BATCH_FILES) in json.dumps(response.json()["detail"])


def _echo_body_app(max_bytes):
    """The real middleware around a tiny app that reads the whole body."""
    from fastapi import FastAPI, Request as FastAPIRequest

    inner = FastAPI()

    @inner.post("/echo")
    async def echo(request: FastAPIRequest):
        return {"bytes": len(await request.body())}

    inner.add_middleware(main.LimitRequestBody, max_bytes=max_bytes)
    return TestClient(inner)


def test_a_declared_length_over_the_limit_is_refused_unread():
    response = _echo_body_app(100).post("/echo", content=b"x" * 101)

    assert response.status_code == 413
    assert "larger than CineSort accepts" in response.json()["detail"]


def test_a_streamed_body_is_refused_as_it_crosses_the_limit():
    """No Content-Length: a chunked body has to be counted as it arrives.
    FastAPI turns any other exception during body parsing into a 400, which
    would hide what happened — so the refusal is an HTTPException."""
    def chunks():
        for _ in range(5):
            yield b"x" * 40

    response = _echo_body_app(100).post("/echo", content=chunks())

    assert response.status_code == 413


def test_a_body_within_the_limit_passes_untouched():
    assert _echo_body_app(100).post("/echo", content=b"x" * 100).json() == {"bytes": 100}


def test_the_app_installs_the_limit_at_the_batch_size():
    installed = [middleware for middleware in main.app.user_middleware
                 if middleware.cls is main.LimitRequestBody]

    assert installed and installed[0].kwargs["max_bytes"] == main.MAX_REQUEST_BYTES
    assert main.MAX_REQUEST_BYTES == main.MAX_BATCH_FILES * main.MAX_ITEM_BYTES


# ── Protective headers on every answer ───────────────────────────────────
#
# Only the page carried them. Its stylesheet, its scripts, its logo and every
# JSON answer went out with none, so each could be type-sniffed, framed or
# pulled into another site's page.

@pytest.mark.parametrize("path", ["/", "/static/app.js", "/static/style.css",
                                  "/CineSort.png", "/api/version", "/api/no-such-route"])
def test_every_answer_carries_the_protective_headers(path):
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get(path)

    for name, value in main.RESPONSE_HEADERS.items():
        assert response.headers.get(name) == value, f"{path} lacks {name}"


def test_a_refused_request_carries_them_too(isolated):
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get(
        "/api/history", headers={"Origin": "https://attacker.example"})

    assert response.status_code >= 400
    assert response.headers.get("X-Content-Type-Options") == "nosniff"


def test_the_page_sends_each_header_once_and_keeps_its_policy():
    response = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT).get("/")

    assert response.headers.get_list("X-Content-Type-Options") == ["nosniff"]
    assert response.headers["Content-Security-Policy"] == main.CONTENT_SECURITY_POLICY


@pytest.mark.parametrize("batch", [False, True])
def test_expanded_scan_limit(tmp_path, monkeypatch, batch):
    limit = main.MAX_BATCH_FILES
    assert limit == 50_000
    paths = [tmp_path / f"{i}.mkv" for i in range(limit)]
    paths.extend([paths[0], tmp_path / "sample.mkv"])
    monkeypatch.setattr(Path, "rglob", lambda *args: iter(paths))
    monkeypatch.setattr(Path, "is_file", lambda p: p != tmp_path)
    monkeypatch.setattr(Path, "resolve", lambda p: p)
    monkeypatch.setattr(main, "_file_entry", lambda p: {"path": str(p)})
    monkeypatch.setattr(main, "_add_local_ids", lambda files: None)
    monkeypatch.setattr(main, "scan_progress", {"seen": 0, "media": 0})

    def walk():
        if batch:
            return main._scan_batch_sync([str(paths[0]), str(tmp_path)], True)
        return main._scan_dir_sync(str(tmp_path), True)

    result = walk()
    assert len(main.MatchRequest(files=result["files"]).files) == limit
    assert result["skipped"] == 1
    paths.append(tmp_path / "extra-film.mkv")
    monkeypatch.setattr(main, "_file_entry", lambda p: pytest.fail("decorated oversized scan"))
    with pytest.raises(ValueError, match="50,000"):
        walk()


@pytest.mark.parametrize("batch", [False, True])
def test_scan_overflow_has_no_partial_results(isolated, tmp_path, monkeypatch, batch):
    monkeypatch.setattr(main, "MAX_BATCH_FILES", 2)
    movie = tmp_path / "E10.mkv"
    movie.touch()
    (tmp_path / "E2.mkv").symlink_to(movie)
    (tmp_path / "E3.mkv").touch()
    (tmp_path / "sample.mkv").touch()
    api = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    endpoint = "/api/scan-batch" if batch else "/api/scan"
    body = {"paths": [str(tmp_path), str(movie)]} if batch else {"path": str(tmp_path)}
    result = api.post(endpoint, json=body).json()
    assert [Path(f["path"]).name for f in result["files"]] == ["E2.mkv", "E3.mkv"]
    response = api.post(endpoint, json={**body, "include_extras": True})
    assert response.status_code == 422
    assert "subfolder" in response.json()["detail"] and "MB" in response.json()["detail"]
    assert "files" not in response.json()
