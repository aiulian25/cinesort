"""Acoustic identification — FEAT-011.

The only feature in CineSort that derives data from a file's CONTENT and
sends it to somebody else, so the tests that matter most are the ones about
when it does *not* run: no key, no fpcalc, a file nobody asked about.

`fpcalc` is a real external binary. These tests stand in a shell script of
their own making, so they run anywhere and can produce the failures a real
one produces on demand — a non-zero exit, a hang, a truncated answer. One
test uses the real binary when it happens to be installed.

Nothing here contacts AcoustID. No live lookup has ever been made from this
repository: their terms require each application to register its own key, and
their example key is documented as expiring within days.
"""

import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                       # noqa: E402

import app.main as main                                      # noqa: E402
from app.api.fingerprint import (                            # noqa: E402
    AcoustIDCandidate, AcoustIDClient, MIN_SCORE, _candidates_from,
)
from app.core import fingerprint as audio_fingerprint        # noqa: E402

RECORDING_ID = "9f9cf187-d6f9-437f-9d98-d59cdbd52757"
FINGERPRINT = "AQABz0qUkZK4oOfhL-CPc4e5C_wW2H2QH9uDL4cvoT8UNQ-eHtsE8cceeFJx-A"
DURATION = 383


def fake_fpcalc(tmp_path: Path, body: str) -> Path:
    """A stand-in on PATH. fpcalc is one JSON object on stdout, so a shell
    script is a faithful stand-in for every case except the decoding."""
    script = tmp_path / "fpcalc"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def answering_fpcalc(tmp_path: Path, duration: int = DURATION,
                     value: str = FINGERPRINT) -> Path:
    return fake_fpcalc(tmp_path, f'echo \'{{"duration": {duration}, "fingerprint": "{value}"}}\'\n')


@pytest.fixture
def audio(tmp_path: Path) -> Path:
    path = tmp_path / "01.flac"
    path.write_bytes(b"fLaC" + b"\x00" * 64)
    return path


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


@pytest.fixture(autouse=True)
def no_real_key(monkeypatch):
    """Every test starts with the feature OFF, which is also the default a
    user gets."""
    monkeypatch.delenv("ACOUSTID_API_KEY", raising=False)
    monkeypatch.delenv(audio_fingerprint.FPCALC_ENV, raising=False)


# ── capability detection ─────────────────────────────────────────────────

def test_without_fpcalc_there_is_no_fingerprinting(monkeypatch, audio):
    monkeypatch.setattr(audio_fingerprint.shutil, "which", lambda name: None)

    assert audio_fingerprint.available() is False
    with pytest.raises(audio_fingerprint.FingerprintUnavailable) as refused:
        audio_fingerprint.fingerprint(audio)
    assert "libchromaprint-tools" in str(refused.value)


def test_a_configured_fpcalc_is_used_before_the_path(monkeypatch, tmp_path, audio):
    chosen = answering_fpcalc(tmp_path, duration=11, value="CONFIGURED")
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV, str(chosen))
    monkeypatch.setattr(audio_fingerprint.shutil, "which", lambda name: "/usr/bin/fpcalc")

    assert audio_fingerprint.fingerprint(audio) == (11, "CONFIGURED")


def test_a_configured_path_that_is_not_executable_is_not_used(monkeypatch, tmp_path):
    plain = tmp_path / "not-a-binary"
    plain.write_text("")
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV, str(plain))

    assert audio_fingerprint.fpcalc_path() is None


# ── fingerprinting a file ────────────────────────────────────────────────

def test_a_fingerprint_is_a_duration_and_a_value(monkeypatch, tmp_path, audio):
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV, str(answering_fpcalc(tmp_path)))

    assert audio_fingerprint.fingerprint(audio) == (DURATION, FINGERPRINT)


def test_the_file_path_is_an_argument_never_a_shell_string(monkeypatch, tmp_path):
    """A filename can contain anything a filename can contain, and this one
    would be a command substitution if it ever reached a shell."""
    hostile = tmp_path / "$(touch pwned).flac"
    hostile.write_bytes(b"fLaC")
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV, str(answering_fpcalc(tmp_path)))

    audio_fingerprint.fingerprint(hostile)

    assert not (tmp_path / "pwned").exists()
    assert not Path.cwd().joinpath("pwned").exists()


@pytest.mark.parametrize("body, expected", [
    ("echo 'not json'\n", "unreadable"),
    ("echo '{\"duration\": 0, \"fingerprint\": \"x\"}'\n", "no audio"),
    ("echo '{\"duration\": 10}'\n", "unreadable"),
    ("echo 'could not decode' >&2\nexit 2\n", "could not decode"),
])
def test_an_unusable_answer_is_reported_not_raised_as_a_crash(monkeypatch, tmp_path,
                                                              audio, body, expected):
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV, str(fake_fpcalc(tmp_path, body)))

    with pytest.raises(audio_fingerprint.FingerprintFailed) as failed:
        audio_fingerprint.fingerprint(audio)
    assert expected in str(failed.value)


def test_a_hung_fpcalc_is_abandoned_rather_than_waited_on(monkeypatch, tmp_path, audio):
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV, str(fake_fpcalc(tmp_path, "sleep 30\n")))

    with pytest.raises(audio_fingerprint.FingerprintFailed) as failed:
        audio_fingerprint.fingerprint(audio, timeout=0.5)
    assert "did not finish" in str(failed.value)


@pytest.mark.skipif(shutil.which("fpcalc") is None, reason="fpcalc is not installed")
def test_the_real_binary_agrees_with_this_module(tmp_path):
    """Run against the actual Chromaprint when the machine has it."""
    source = Path(__file__).resolve().parent.parent / "requirements.txt"
    not_audio = tmp_path / "text.flac"
    not_audio.write_bytes(source.read_bytes())

    with pytest.raises(audio_fingerprint.FingerprintFailed):
        audio_fingerprint.fingerprint(not_audio)


# ── the lookup client ────────────────────────────────────────────────────

def test_the_client_is_disabled_without_a_key():
    assert AcoustIDClient().enabled is False


def test_a_disabled_client_refuses_before_it_builds_a_request():
    """The point of the whole feature's off switch: no key, no request."""
    import asyncio
    with pytest.raises(RuntimeError) as refused:
        asyncio.run(AcoustIDClient().lookup(FINGERPRINT, DURATION))
    assert "not configured" in str(refused.value)


def test_results_below_the_confidence_floor_are_not_offered():
    low = [{"id": "a", "score": MIN_SCORE - 0.01, "recordings": [{"id": RECORDING_ID}]}]
    assert _candidates_from(low) == []


def test_candidates_carry_their_provenance():
    results = [{
        "id": "acoustid-cluster", "score": 0.97, "sources": 12,
        "recordings": [{"id": RECORDING_ID, "title": "Paranoid Android",
                        "artists": [{"name": "Radiohead"}],
                        "releasegroups": [{"title": "OK Computer"}]}],
    }]

    [candidate] = _candidates_from(results)

    assert candidate.recording_id == RECORDING_ID
    assert candidate.artist == "Radiohead"
    assert candidate.album == "OK Computer"
    assert (candidate.score, candidate.sources) == (0.97, 12)
    assert candidate.acoustid == "acoustid-cluster"


def test_the_best_supported_candidate_comes_first():
    results = [
        {"id": "weak", "score": 0.6, "sources": 99,
         "recordings": [{"id": "1" * 36, "title": "B", "artists": [{"name": "x"}]}]},
        {"id": "strong", "score": 0.95, "sources": 2,
         "recordings": [{"id": "2" * 36, "title": "A", "artists": [{"name": "y"}]}]},
    ]

    assert [c.title for c in _candidates_from(results)] == ["A", "B"]


# ── the endpoint ─────────────────────────────────────────────────────────

def test_the_capability_endpoint_says_what_is_missing(client):
    payload = client.get("/api/music/identify").json()

    assert payload["available"] is False
    assert payload["key_set"] is False
    assert "acoustid.org" in payload["reason"]


def test_identifying_is_refused_with_no_key_and_nothing_is_sent(client, audio, monkeypatch):
    """The acceptance criterion: disabling the feature prevents ALL external
    fingerprint calls — including the local decode, which never starts."""
    calls = []
    monkeypatch.setattr(audio_fingerprint, "fingerprint",
                        lambda *a, **k: calls.append(a) or (DURATION, FINGERPRINT))

    response = client.post("/api/music/identify", json={"files": [{"path": str(audio)}]})

    assert response.status_code == 409
    assert calls == []


def test_identifying_is_refused_when_only_the_key_is_there(client, audio, monkeypatch):
    monkeypatch.setenv("ACOUSTID_API_KEY", "a-key-the-user-registered")
    monkeypatch.setattr(audio_fingerprint, "available", lambda: False)

    response = client.post("/api/music/identify", json={"files": [{"path": str(audio)}]})

    assert response.status_code == 409
    assert "fpcalc" in response.json()["detail"]


@pytest.fixture
def enabled(monkeypatch, tmp_path):
    """Both halves present, with the lookup stubbed — no request leaves."""
    monkeypatch.setenv("ACOUSTID_API_KEY", "a-key-the-user-registered")
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV, str(answering_fpcalc(tmp_path)))
    asked = []

    async def lookup(value, duration):
        asked.append((value, duration))
        return [AcoustIDCandidate(recording_id=RECORDING_ID, title="Paranoid Android",
                                  artist="Radiohead", score=0.97, sources=12,
                                  acoustid="cluster", album="OK Computer")]

    monkeypatch.setattr(main.acoustid, "lookup", lookup)
    return asked


def test_only_the_files_sent_are_fingerprinted_and_looked_up(client, enabled, tmp_path, audio):
    other = tmp_path / "untouched.flac"
    other.write_bytes(b"fLaC")

    payload = client.post("/api/music/identify",
                          json={"files": [{"path": str(audio)}]}).json()

    assert len(enabled) == 1, "exactly one lookup, for exactly one file"
    assert [r["path"] for r in payload["results"]] == [str(audio)]
    assert str(other) not in str(payload)


def test_a_candidate_comes_back_for_review_with_its_provenance(client, enabled, audio):
    payload = client.post("/api/music/identify",
                          json={"files": [{"path": str(audio)}]}).json()
    [candidate] = payload["results"][0]["candidates"]

    assert candidate["recording_id"] == RECORDING_ID
    assert candidate["datasource"] == "acoustid"
    assert candidate["score"] == 0.97
    assert candidate["sources"] == 12
    # Nothing was renamed: this endpoint answers, it does not act.
    assert "new_path" not in candidate and "new_name" not in payload["results"][0]


def test_an_unknown_fingerprint_leaves_the_row_alone(client, monkeypatch, tmp_path, audio):
    monkeypatch.setenv("ACOUSTID_API_KEY", "a-key-the-user-registered")
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV, str(answering_fpcalc(tmp_path)))

    async def nothing(value, duration):
        return []

    monkeypatch.setattr(main.acoustid, "lookup", nothing)
    payload = client.post("/api/music/identify",
                          json={"files": [{"path": str(audio)}]}).json()

    assert payload["results"][0]["candidates"] == []
    assert "does not know" in payload["results"][0]["error"]


def test_a_lookup_failure_is_that_file_s_failure_only(client, monkeypatch, tmp_path, audio):
    monkeypatch.setenv("ACOUSTID_API_KEY", "a-key-the-user-registered")
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV, str(answering_fpcalc(tmp_path)))
    second = tmp_path / "02.flac"
    second.write_bytes(b"fLaC")
    seen = []

    async def flaky(value, duration):
        seen.append(value)
        if len(seen) == 1:
            raise TimeoutError("the service did not answer")
        return [AcoustIDCandidate(recording_id=RECORDING_ID, title="t",
                                  artist="a", score=0.9)]

    monkeypatch.setattr(main.acoustid, "lookup", flaky)
    payload = client.post("/api/music/identify", json={
        "files": [{"path": str(audio)}, {"path": str(second)}]}).json()

    assert payload["results"][0]["candidates"] == []
    assert "lookup failed" in payload["results"][0]["error"]
    assert payload["results"][1]["candidates"], "the second file still got its answer"


def test_a_file_fpcalc_cannot_read_does_not_stop_the_batch(client, monkeypatch, tmp_path, audio):
    monkeypatch.setenv("ACOUSTID_API_KEY", "a-key-the-user-registered")
    monkeypatch.setenv(audio_fingerprint.FPCALC_ENV,
                       str(fake_fpcalc(tmp_path, "echo 'cannot decode' >&2\nexit 2\n")))

    payload = client.post("/api/music/identify",
                          json={"files": [{"path": str(audio)}]}).json()

    assert payload["results"][0]["candidates"] == []
    assert payload["results"][0]["error"]


def test_a_batch_larger_than_the_cap_is_refused(client):
    files = [{"path": f"/media/{i}.flac"} for i in range(main.MAX_IDENTIFY_FILES + 1)]
    assert client.post("/api/music/identify", json={"files": files}).status_code == 422


def test_the_key_is_never_echoed_back(client, monkeypatch):
    secret = "an-acoustid-key-nobody-should-see"
    monkeypatch.setenv("ACOUSTID_API_KEY", secret)

    bodies = [client.get("/api/settings").text, client.get("/api/music/identify").text]

    assert all(secret not in body for body in bodies)
    assert client.get("/api/settings").json()["acoustid_key_set"] is True


# ── the container ships the local half (FEAT-011) ────────────────────────

def test_the_image_does_not_install_fpcalc():
    """Measured and refused: 204 MB (284 -> 488), GPL-2+ binaries in an
    otherwise MIT image, and 85 more HIGH/CRITICAL CVEs with no fix upstream
    (49 -> 134) in media-codec parsers — all paid by every user for a feature
    that is off by default. Guards the apt line, not the comment above it,
    because the comment is not what builds the image. See
    docs/PROVENANCE.md."""
    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text()
    installs = dockerfile.split("apt-get install", 1)[1].split("rm -rf", 1)[0]

    assert "libchromaprint-tools" not in installs
    assert "ffmpeg" not in installs


def test_the_desktop_packages_do_not_carry_it():
    """The image pays 204 MB for fpcalc and the GPL-2+ FFmpeg libraries it
    links. The desktop packages must not: `extraResources` copies .venv
    wholesale into every deb/rpm/AppImage, so anything added there travels
    inside an MIT artifact (docs/PROVENANCE.md)."""
    manifest = json.loads(
        (Path(__file__).resolve().parent.parent / "package.json").read_text())
    build = manifest["build"]

    for section in ("deb", "rpm"):
        depends = " ".join(build.get(section, {}).get("depends", []))
        assert "chromaprint" not in depends, f"{section} now depends on it"
    assert "chromaprint" not in json.dumps(build.get("extraResources", []))


# ── CS-023: matching albums never fingerprints anything ──────────────────

def test_matching_an_album_computes_no_fingerprint_and_asks_acoustid_nothing(monkeypatch,
                                                                            tmp_path):
    """Fingerprinting stays what it was: asked for by a person, for the
    files they chose. An album that cannot be verified falls back to title
    lookups — never to listening to the files."""
    import asyncio
    from tests.test_music_releases import Catalogue, album_release, tracks_on_disk

    def never(*args, **kwargs):
        raise AssertionError("a match fingerprinted a file")

    async def never_asked(*args, **kwargs):
        raise AssertionError("a match asked AcoustID")

    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(audio_fingerprint, "fingerprint", never)
    monkeypatch.setattr(main.acoustid, "lookup", never_asked)
    monkeypatch.setattr(main, "cached", lambda key, factory: factory())
    catalogue = Catalogue(monkeypatch, album_release())
    verified = tracks_on_disk(tmp_path / "In Rainbows")
    unverifiable = tracks_on_disk(tmp_path / "Bootleg", album="Not In The Catalogue")

    data = asyncio.run(main._match_files_impl(
        main.MatchRequest(files=verified + unverifiable, datasource="musicbrainz"), progress={}))

    assert len(data["results"]) == 24
    assert len(catalogue.made("search_recording")) == 12      # the fallback is a title search


def test_unavailable_acoustic_pick_does_not_search_the_filename(client, enabled, audio, monkeypatch):
    answer = client.post("/api/music/identify", json={"files": [{"path": str(audio)}]}).json()
    picked = answer["results"][0]["candidates"][0]["recording_id"]
    searches = []

    async def missing(recording_id):
        return None

    async def search(*args):
        searches.append(args)
        return []

    monkeypatch.setattr(main, "cached", lambda key, factory: factory())
    monkeypatch.setattr(main.mb, "lookup_recording", missing)
    monkeypatch.setattr(main.mb, "search_recording", search)
    response = client.post("/api/match", json={"selected_recording_id": picked,
        "files": [{"path": str(audio), "filename": audio.name, "media_type": "music"}]})
    assert response.status_code == 200
    assert not searches and not response.json()["results"][0]["matched"]
