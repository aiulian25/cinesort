"""Runtime tuning through Settings — the F14 seam.

These four knobs gate an unattended, destructive path (watch folders rename on
their own), so the interesting cases are the ones that could WIDEN a gate: a
blank field, an inverted pair, an out-of-range number, a hand-edited config
file. None of them may quietly lower the bar.
"""

import asyncio
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                              # noqa: E402
from app.core.cache import provider_cache            # noqa: E402
from app.core import config as user_config           # noqa: E402
from app.core.config import _validate_for            # noqa: E402


# Declared before `isolated` and deliberately NOT requesting monkeypatch, so
# it is set up first and therefore torn down LAST — after monkeypatch has
# undone its own changes. Ordering matters here: a test that sets a tuning key
# through the app and THEN monkeypatches it makes monkeypatch record the
# app-written value and replant it on undo, so a cleanup running inside
# monkeypatch's lifetime is overwritten by it.
@pytest.fixture(autouse=True)
def tuning_environment():
    """Leave the process environment exactly as it was found.

    Save-and-restore rather than monkeypatch.delenv: these tests make the app
    WRITE the tuning keys (POST /api/settings and user_config.load_config set
    os.environ directly), and monkeypatch cannot undo a value it did not set —
    deleting an absent key records nothing to restore. Measured, this file
    leaked CINESORT_LOW_CONFIDENCE=0.4, REVIEW_CONFIDENCE=0.9,
    WATCH_INTERVAL=300 and CACHE_TTL=120 into every test that ran after it,
    which silently moves the confidence gate those tests are judged against.
    """
    before = {key: os.environ.get(key) for key in main.TUNING_KEYS}
    for key in main.TUNING_KEYS:
        os.environ.pop(key, None)
    # config._env_supplied is process state too: a test that snapshots an
    # environment-supplied key leaves every later save believing the
    # environment owns it, so a perfectly valid save is reported as
    # "not applied". Same save-and-restore.
    supplied = user_config.env_supplied()
    yield
    user_config._env_supplied = supplied
    for key, value in before.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Never touch the developer's ~/.config/cinesort."""
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    original_ttl = provider_cache.ttl
    clients = (main.TMDbClient(), main.OMDbClient())
    monkeypatch.setattr(main, "tmdb", clients[0])
    monkeypatch.setattr(main, "omdb", clients[1])
    yield
    for provider in {*clients, main.tmdb, main.omdb}:
        if isinstance(provider, (main.TMDbClient, main.OMDbClient)):
            asyncio.run(provider.close())
    provider_cache.ttl = original_ttl
    provider_cache.clear()


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


# ── validation ───────────────────────────────────────────────────────────

def test_defaults_are_reported_when_nothing_is_set(client):
    settings = client.get("/api/settings").json()
    assert settings["low_confidence"] == main.DEFAULT_LOW_CONFIDENCE
    assert settings["review_confidence"] == main.DEFAULT_REVIEW_CONFIDENCE
    assert settings["watch_interval"] == 60
    assert settings["cache_ttl"] == provider_cache.ttl


def test_an_inverted_threshold_pair_is_refused(client):
    """Inverted, every match is both "weak" and "auto-renameable" — the gate
    reads as broken rather than misconfigured."""
    assert client.post("/api/settings",
                       json={"low_confidence": 0.8, "review_confidence": 0.6}).status_code == 422


@pytest.mark.parametrize("payload", [
    {"low_confidence": 1.5}, {"review_confidence": -0.1},
    {"watch_interval": 1.99}, {"cache_ttl": -1},
])
def test_out_of_range_values_are_refused(client, payload):
    assert client.post("/api/settings", json=payload).status_code == 422


def test_a_valid_pair_is_saved_and_takes_effect_immediately(client):
    assert client.post("/api/settings",
                       json={"low_confidence": 0.4, "review_confidence": 0.9}).status_code == 200

    assert main._thresholds() == (0.4, 0.9)
    settings = client.get("/api/settings").json()
    assert (settings["low_confidence"], settings["review_confidence"]) == (0.4, 0.9)


def test_the_value_is_persisted_to_the_config_file(client, tmp_path):
    client.post("/api/settings", json={"review_confidence": 0.95})
    keys_env = tmp_path / "config" / "keys.env"

    assert "CINESORT_REVIEW_CONFIDENCE=0.95" in keys_env.read_text(encoding="utf-8")
    assert oct(keys_env.stat().st_mode)[-3:] == "600"


# ── a blank field must never reset a gate ────────────────────────────────

def test_saving_only_an_api_key_leaves_the_thresholds_alone(client):
    client.post("/api/settings", json={"review_confidence": 0.95})
    client.post("/api/settings", json={"tmdb_language": "de"})
    assert main._thresholds()[1] == 0.95


def test_omitting_a_field_is_not_the_same_as_zero(client):
    client.post("/api/settings", json={"watch_interval": 300})
    client.post("/api/settings", json={"review_confidence": 0.8})
    assert main._watch_interval() == 300


# ── cache TTL ────────────────────────────────────────────────────────────

def test_changing_the_ttl_applies_and_drops_stale_entries(client):
    provider_cache.set(("probe",), "value")
    assert provider_cache.get(("probe",)) == "value"

    client.post("/api/settings", json={"cache_ttl": 120})

    assert provider_cache.ttl == 120
    # Entries stored under the OLD ttl keep the old expiry, which would make a
    # shortened window a lie.
    assert provider_cache.get(("probe",)) is None


# ── the config layer is its own gate ─────────────────────────────────────

@pytest.mark.parametrize("value", ["abc", "", "1.5", "-1", "0.5\nTMDB_API_KEY=stolen"])
def test_the_config_file_refuses_a_bad_threshold(value):
    """keys.env is hand-editable and shares a file with API keys: a value that
    smuggles a newline would inject a second key=value line."""
    assert _validate_for("CINESORT_REVIEW_CONFIDENCE", value) is False


@pytest.mark.parametrize("key, value", [
    ("CINESORT_REVIEW_CONFIDENCE", "0.95"), ("CINESORT_LOW_CONFIDENCE", "0"),
    ("CINESORT_WATCH_INTERVAL", "60"), ("CINESORT_CACHE_TTL", "0"),
])
def test_the_config_file_accepts_sane_values(key, value):
    assert _validate_for(key, value) is True


# ── environment precedence is reported, not hidden ───────────────────────

def test_an_env_managed_knob_is_flagged_to_the_ui(client, monkeypatch):
    """load_config never overwrites an existing env var, so a Settings edit to
    one is saved but never takes effect after a restart. The UI is told rather
    than left to present a field that silently does nothing.

    The flag is captured at import — once load_config has run, a value from the
    environment and one from keys.env are indistinguishable in os.environ.
    """
    monkeypatch.setattr(main, "_ENV_SUPPLIED_TUNING",
                        frozenset({"CINESORT_REVIEW_CONFIDENCE"}))
    managed = client.get("/api/settings").json()["tuning_managed_in_env"]

    assert managed["review_confidence"] is True
    assert managed["watch_interval"] is False


def test_an_environment_value_still_wins_over_the_saved_one(client, monkeypatch):
    """Documented precedence, unchanged: "Existing env vars (e.g. Docker
    compose) always win" (config.load_config). A deployment's admin is not
    overridden by a click in the UI."""
    # The environment is set FIRST, deliberately. The other way round,
    # monkeypatch records the value the save had just written and replants it
    # on undo, which is how this file used to leak REVIEW_CONFIDENCE=0.95
    # into every test that ran after it.
    monkeypatch.setenv("CINESORT_REVIEW_CONFIDENCE", "0.7")
    user_config.snapshot_environment()

    client.post("/api/settings", json={"review_confidence": 0.95})

    assert main._thresholds()[1] == 0.7


# ── F17: the tray preference the Electron shell reads ────────────────────

def test_the_tray_preference_round_trips(client, tmp_path):
    """One value, owned by the backend, so the shell and the page can never
    disagree about whether tray mode is on."""
    assert client.get("/api/settings").json()["keep_in_tray"] is False

    assert client.post("/api/settings", json={"keep_in_tray": True}).status_code == 200
    assert client.get("/api/settings").json()["keep_in_tray"] is True
    assert "CINESORT_TRAY=1" in (tmp_path / "config" / "keys.env").read_text(encoding="utf-8")

    client.post("/api/settings", json={"keep_in_tray": False})
    assert client.get("/api/settings").json()["keep_in_tray"] is False


def test_saving_something_else_leaves_the_tray_setting_alone(client):
    client.post("/api/settings", json={"keep_in_tray": True})
    client.post("/api/settings", json={"review_confidence": 0.8})
    assert client.get("/api/settings").json()["keep_in_tray"] is True


@pytest.mark.parametrize("value", ["yes", "2", "", "true"])
def test_the_config_file_only_accepts_a_boolean_flag(value):
    assert _validate_for("CINESORT_TRAY", value) is False


# ── the runtime watch pause the tray toggles ─────────────────────────────

def test_pausing_is_runtime_only_and_never_rewrites_the_rules(client, monkeypatch):
    """The tray's "Pause watching" must not express itself by disabling every
    saved rule — that state would outlive the session with no memory of having
    chosen it."""
    monkeypatch.setattr(main, "_watch_paused", False)

    assert client.post("/api/watch-pause", json={"paused": True}).json()["paused"] is True
    assert main._watch_paused is True
    assert client.get("/api/watches").json()["paused"] is True

    client.post("/api/watch-pause", json={"paused": False})
    assert main._watch_paused is False


def test_a_paused_loop_skips_its_cycle(monkeypatch):
    """The pause is honoured where it matters — before any rule is examined."""
    import asyncio

    monkeypatch.setattr(main, "_watch_paused", True)
    monkeypatch.setattr(main, "_watch_interval", lambda: 0.01)
    monkeypatch.setattr(main, "load_watches",
                        lambda: (_ for _ in ()).throw(AssertionError("rules were read")))

    async def run_briefly():
        task = asyncio.create_task(main._watch_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_briefly())   # no AssertionError → the cycle was skipped


# ── FIX-024: the settings are one configuration, validated as one ────────
#
# Each knob was checked on its own, so a save that sent only `low_confidence`
# could put it ABOVE the review threshold in force (R11: 0.95 accepted against
# a 0.6 review) and every match then read as both weak and auto-renameable.
# Three more seams behind the same finding: the API's bounds were looser than
# the file's, so an out-of-range value returned success and was discarded;
# os.environ was updated before the file write, so a failed write left runtime
# on a value no restart would reproduce; and a hand-edited file was injected
# without being checked at all.



TUNING_FIELDS = ("low_confidence", "review_confidence", "watch_interval", "cache_ttl")


def effective(client):
    body = client.get("/api/settings").json()
    return {field: body[field] for field in TUNING_FIELDS}


def test_only_the_low_threshold_is_judged_against_the_one_in_force(client):
    """R11, the reported case."""
    before = effective(client)
    assert before["review_confidence"] == 0.6

    response = client.post("/api/settings", json={"low_confidence": 0.95})

    assert response.status_code == 422
    errors = response.json()["detail"]["errors"]
    assert "low_confidence" in errors
    assert "0.6" in errors["low_confidence"]
    # Nothing moved, and the refusal says what is in force.
    assert effective(client) == before
    assert response.json()["detail"]["effective"]["review_confidence"] == 0.6


def test_only_the_review_threshold_is_judged_the_same_way(client):
    """The mirror image: lowering review under the low threshold in force."""
    assert client.post("/api/settings", json={"low_confidence": 0.5}).status_code == 200

    response = client.post("/api/settings", json={"review_confidence": 0.4})

    assert response.status_code == 422
    assert effective(client)["review_confidence"] == 0.6


def test_a_coherent_pair_in_one_request_is_accepted(client):
    body = client.post("/api/settings",
                       json={"low_confidence": 0.7, "review_confidence": 0.9}).json()

    assert body["effective"]["low_confidence"] == 0.7
    assert body["effective"]["review_confidence"] == 0.9
    assert effective(client)["low_confidence"] == 0.7


def test_moving_both_past_each_other_in_one_request_is_refused(client):
    response = client.post("/api/settings",
                           json={"low_confidence": 0.9, "review_confidence": 0.5})
    assert response.status_code == 422
    assert effective(client)["low_confidence"] == 0.4


@pytest.mark.parametrize("field, value", [
    ("watch_interval", 999_999),      # above the file's upper bound
    ("cache_ttl", 999_999),
])
def test_a_value_the_file_cannot_hold_is_refused_not_dropped(client, field, value):
    """It used to answer 200 and discard the value: the card then showed the
    old number while the user believed the new one."""
    before = effective(client)

    response = client.post("/api/settings", json={field: value})

    assert response.status_code == 422
    assert field in response.json()["detail"]["errors"]
    assert effective(client) == before


def test_the_api_and_the_file_agree_on_the_bounds():
    """The two layers disagreed, which is how a success could be a no-op."""
    for key, (low, high) in user_config._NUMERIC_KEYS.items():
        assert user_config._validate_for(key, str(low))
        assert user_config._validate_for(key, str(high))
        assert not user_config._validate_for(key, str(high + 1))


# ── a failed write changes nothing ──────────────────────────────────────

requires_unprivileged = pytest.mark.skipif(
    os.geteuid() == 0, reason="root ignores directory permissions")


@requires_unprivileged
def test_a_failed_write_leaves_the_running_process_alone(client, tmp_path):
    """os.environ was updated BEFORE the file write, so an unwritable config
    directory left runtime on a value the next restart would undo."""
    before = effective(client)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "keys.env").write_text("# existing\n", encoding="utf-8")
    config_dir.chmod(0o500)
    try:
        response = client.post("/api/settings", json={"cache_ttl": 123})
    finally:
        config_dir.chmod(0o700)

    assert response.status_code == 500
    assert "could not be written" in response.json()["detail"]["errors"]["file"]
    assert effective(client) == before
    assert "CINESORT_CACHE_TTL" not in os.environ


def test_a_valid_save_reaches_both_the_file_and_the_process(client, tmp_path):
    client.post("/api/settings", json={"watch_interval": 120})

    assert os.environ["CINESORT_WATCH_INTERVAL"] == "120"
    saved = (tmp_path / "config" / "keys.env").read_text(encoding="utf-8")
    assert "CINESORT_WATCH_INTERVAL=120" in saved
    # And a restart would read the same thing back.
    for key in main.TUNING_KEYS:
        os.environ.pop(key, None)
    user_config.load_config()
    assert main._watch_interval() == 120


# ── the environment wins, and says so ───────────────────────────────────

def test_an_environment_supplied_value_is_saved_but_not_applied(client, monkeypatch, tmp_path):
    """The documented precedence, now true of writes as well: the endpoint's
    docstring claimed env values were left alone while save_config overwrote
    them, so a UI edit "worked" until the next restart undid it."""
    monkeypatch.setenv("CINESORT_WATCH_INTERVAL", "300")
    user_config.snapshot_environment()

    body = client.post("/api/settings", json={"watch_interval": 45}).json()

    assert "watch_interval" in body["not_applied"]
    assert "environment" in body["not_applied"]["watch_interval"]
    assert os.environ["CINESORT_WATCH_INTERVAL"] == "300"      # unchanged
    assert body["effective"]["watch_interval"] == 300
    # Saved anyway, so it applies wherever that variable is not set.
    assert "CINESORT_WATCH_INTERVAL=45" in (tmp_path / "config" / "keys.env").read_text()


def test_a_file_supplied_value_is_applied_immediately(client, monkeypatch):
    user_config.snapshot_environment()      # nothing from the environment

    body = client.post("/api/settings", json={"watch_interval": 45}).json()

    assert body["not_applied"] == {}
    assert body["effective"]["watch_interval"] == 45


# ── a hand-edited file cannot widen a gate ──────────────────────────────

def write_config(tmp_path, text):
    config_dir = tmp_path / "config"
    # 0700, as the app creates it (FIX-025) — a looser mode is a finding of
    # its own and would add its own diagnostic to the ones under test here.
    config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    config_dir.chmod(0o700)
    (config_dir / "keys.env").write_text(text, encoding="utf-8")


def test_an_inverted_pair_in_the_file_falls_back_to_the_defaults(tmp_path, monkeypatch):
    """Each value is in range on its own; together they open the auto-rename
    gate for everything a watch rule matches."""
    write_config(tmp_path, "CINESORT_LOW_CONFIDENCE=0.9\nCINESORT_REVIEW_CONFIDENCE=0\n")

    user_config.load_config()

    assert main._thresholds() == (main.DEFAULT_LOW_CONFIDENCE,
                                  main.DEFAULT_REVIEW_CONFIDENCE)
    assert any("inconsistent" in problem for problem in user_config.load_problems)


def test_an_out_of_range_value_in_the_file_is_ignored_with_a_reason(tmp_path):
    write_config(tmp_path, "CINESORT_WATCH_INTERVAL=0\nCINESORT_CACHE_TTL=notanumber\n")

    user_config.load_config()

    assert "CINESORT_WATCH_INTERVAL" not in os.environ
    assert "CINESORT_CACHE_TTL" not in os.environ
    assert len(user_config.load_problems) == 2
    assert all("is not" in problem for problem in user_config.load_problems)


def test_a_rejected_value_is_never_echoed(tmp_path):
    """That file holds API keys, so a diagnostic about it must not quote it."""
    write_config(tmp_path, "TMDB_API_KEY=short\nTMDB_LANGUAGE=Klingon\n")

    user_config.load_config()

    joined = " ".join(user_config.load_problems)
    assert "short" not in joined and "Klingon" not in joined
    assert "TMDB_API_KEY" in joined and "TMDB_LANGUAGE" in joined


def test_a_coherent_file_is_loaded_as_written(tmp_path):
    write_config(tmp_path, "CINESORT_LOW_CONFIDENCE=0.3\nCINESORT_REVIEW_CONFIDENCE=0.8\n")

    user_config.load_config()

    assert main._thresholds() == (0.3, 0.8)
    assert user_config.load_problems == []


def test_the_api_reports_what_the_file_got_wrong(client, tmp_path):
    write_config(tmp_path, "CINESORT_WATCH_INTERVAL=1\n")
    user_config.load_config()

    problems = client.get("/api/settings").json()["config_problems"]

    assert problems and any("CINESORT_WATCH_INTERVAL" in p for p in problems)


def test_a_malformed_line_is_reported_rather_than_skipped_silently(tmp_path):
    write_config(tmp_path, "this is not a setting\nCINESORT_CACHE_TTL=300\n")

    user_config.load_config()

    assert os.environ.get("CINESORT_CACHE_TTL") == "300"
    assert any("not KEY=value" in problem for problem in user_config.load_problems)


# ── FIX-025: the key file is private from the first byte ────────────────
#
# The final file was 0600, but nothing before the rename was: `Path.write_text`
# created the temporary file with the process umask — measured at **0666** with
# the key already in it — and the chmod came afterwards. The temporary name was
# derived from the real one (`keys.env.tmp`), so on a host where another
# account can write that directory a symlink planted there in advance was
# followed: the key landed on the attacker's path, and the rename then made
# that symlink the config file, so every later save wrote through it too.

import stat                                          # noqa: E402

# Obviously not a credential. Asserted to stay out of every message below.
SYNTHETIC_KEY = "SYNTHETIC-TEST-TOKEN-0000000000"


@pytest.fixture
def permissive_umask():
    """The host this finding is about: nothing is private by default."""
    previous = os.umask(0o000)
    yield
    os.umask(previous)


def config_dir(tmp_path):
    directory = tmp_path / "config"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_the_key_bytes_are_never_written_world_readable(tmp_path, permissive_umask,
                                                        monkeypatch):
    """Watched at the moment the bytes reach the disk, not after the chmod."""
    seen = {}
    real_fsync = os.fsync

    def watch(fd):
        info = os.fstat(fd)
        seen["mode"] = stat.S_IMODE(info.st_mode)
        seen["others"] = sorted(p.name for p in config_dir(tmp_path).iterdir()
                                if p.name != "keys.env")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", watch)
    user_config.save_config({"TMDB_API_KEY": SYNTHETIC_KEY})

    assert seen["mode"] == 0o600, f"created {seen['mode']:04o} under umask 000"
    # And the name it was created under is not derivable from the real one.
    assert seen["others"] and all(name != "keys.env.tmp" for name in seen["others"])
    assert mode_of(config_dir(tmp_path) / "keys.env") == 0o600


def test_the_bytes_are_flushed_before_the_rename(tmp_path, monkeypatch):
    """A crash between write and rename must not leave the new name pointing
    at an empty file."""
    order = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (order.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda a, b: (order.append("replace"), real_replace(a, b))[1])

    user_config.save_config({"TMDB_API_KEY": SYNTHETIC_KEY})

    assert order == ["fsync", "replace"]


def test_a_planted_temporary_symlink_is_not_followed(tmp_path, permissive_umask):
    """The reported attack: the old temporary name was predictable."""
    directory = config_dir(tmp_path)
    victim = tmp_path / "attacker-reads-this"
    (directory / "keys.env.tmp").symlink_to(victim)      # the old name

    user_config.save_config({"TMDB_API_KEY": SYNTHETIC_KEY})

    assert not victim.exists(), "the key was written through the planted link"
    saved = directory / "keys.env"
    assert not saved.is_symlink()
    assert SYNTHETIC_KEY in saved.read_text(encoding="utf-8")


def test_a_symlinked_config_file_is_refused_before_anything_is_written(tmp_path):
    """And if a link already occupies the config path — planted, or left by
    the bug above — the keys do not go through it."""
    directory = config_dir(tmp_path)
    victim = tmp_path / "attacker-reads-this"
    (directory / "keys.env").symlink_to(victim)

    with pytest.raises(OSError) as raised:
        user_config.save_config({"TMDB_API_KEY": SYNTHETIC_KEY})

    assert "symbolic link" in str(raised.value)
    assert SYNTHETIC_KEY not in str(raised.value)
    assert not victim.exists()


def test_the_api_refuses_that_save_without_changing_the_process(client, tmp_path):
    directory = config_dir(tmp_path)
    (directory / "keys.env").symlink_to(tmp_path / "elsewhere")
    os.environ.pop("TMDB_API_KEY", None)

    response = client.post("/api/settings", json={"tmdb_key": SYNTHETIC_KEY})

    assert response.status_code == 500
    # The reason reaches the client, so the person can fix it.
    assert "symbolic link" in response.json()["detail"]["errors"]["file"]
    assert "Nothing was changed" in response.json()["detail"]["errors"]["file"]
    assert SYNTHETIC_KEY not in response.text
    assert os.environ.get("TMDB_API_KEY") in (None, "")


def test_an_interrupted_write_keeps_the_previous_file_and_leaves_no_copy(tmp_path,
                                                                        monkeypatch):
    directory = config_dir(tmp_path)
    user_config.save_config({"TMDB_API_KEY": SYNTHETIC_KEY})
    before = (directory / "keys.env").read_text(encoding="utf-8")

    def interrupted(source, target):
        raise KeyboardInterrupt("killed between write and rename")

    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(KeyboardInterrupt):
        user_config.save_config({"TMDB_API_KEY": "SECOND-SYNTHETIC-TOKEN-1111"})

    assert (directory / "keys.env").read_text(encoding="utf-8") == before
    # No key-bearing leftovers, at any permission.
    assert sorted(p.name for p in directory.iterdir()) == ["keys.env", "keys.env.lock"]
    assert (directory / "keys.env.lock").read_bytes() == b""


def test_the_config_directory_is_created_private(tmp_path):
    user_config.save_config({"TMDB_API_KEY": SYNTHETIC_KEY})

    assert mode_of(tmp_path / "config") == 0o700


def test_an_operators_existing_directory_mode_is_not_rewritten(tmp_path):
    """A shared volume may use group access deliberately — this app protects
    the file it writes and reports the directory rather than chmod-ing it."""
    directory = config_dir(tmp_path)
    directory.chmod(0o750)

    user_config.save_config({"TMDB_API_KEY": SYNTHETIC_KEY})

    assert mode_of(directory) == 0o750
    assert mode_of(directory / "keys.env") == 0o600


@pytest.mark.parametrize("mode, fragment", [
    (0o777, "writable by other accounts"),
    (0o755, "readable by other accounts"),
    (0o700, None),
])
def test_an_exposed_directory_is_reported(tmp_path, mode, fragment):
    directory = config_dir(tmp_path)
    (directory / "keys.env").write_text(f"TMDB_API_KEY={SYNTHETIC_KEY}\n", encoding="utf-8")
    directory.chmod(mode)
    try:
        user_config.load_config()
    finally:
        directory.chmod(0o700)

    if fragment is None:
        assert user_config.load_problems == []
    else:
        assert any(fragment in problem for problem in user_config.load_problems)
    assert SYNTHETIC_KEY not in " ".join(user_config.load_problems)


def test_the_synthetic_key_never_appears_in_a_response_or_a_diagnostic(client, tmp_path):
    """The acceptance criterion in one place: a key reaches the file and
    nothing else."""
    client.post("/api/settings", json={"tmdb_key": SYNTHETIC_KEY})

    assert SYNTHETIC_KEY in (tmp_path / "config" / "keys.env").read_text(encoding="utf-8")
    assert SYNTHETIC_KEY not in client.get("/api/settings").text
    assert SYNTHETIC_KEY not in " ".join(user_config.load_problems)
    # read_config_status/read_file_keys report presence, never values.
    assert SYNTHETIC_KEY not in str(user_config.read_config_status())
    assert SYNTHETIC_KEY not in str(user_config.read_file_keys())


def test_the_suite_leaves_the_environment_as_it_found_it():
    """The leak this file used to have, asserted from inside it: these knobs
    gate an unattended destructive path, and a value left in os.environ moves
    the confidence gate every LATER test file is judged against — silently,
    and differently depending on test order."""
    leaked = {key: os.environ[key] for key in main.TUNING_KEYS if key in os.environ}

    assert leaked == {}
    assert user_config.env_supplied() == frozenset()


# ── the AcoustID key is saved like the other two ─────────────────────────
#
# The page has always sent `acoustid_key` and `clear_acoustid`. The request
# model had neither field, so both were dropped without a word: the key was
# never written and the save still answered "success".

FAKE_ACOUSTID_KEY = "test-acoustid-key-not-real"


@pytest.fixture
def no_acoustid_key(monkeypatch):
    monkeypatch.delenv("ACOUSTID_API_KEY", raising=False)
    yield
    os.environ.pop("ACOUSTID_API_KEY", None)


def test_an_acoustid_key_typed_into_settings_is_saved_and_in_force(client, tmp_path, no_acoustid_key):
    answer = client.post("/api/settings", json={"acoustid_key": FAKE_ACOUSTID_KEY}).json()

    assert answer["acoustid_key_set"] is True and answer["acoustid_enabled"] is True
    assert f"ACOUSTID_API_KEY={FAKE_ACOUSTID_KEY}" in (
        tmp_path / "config" / "keys.env").read_text(encoding="utf-8")
    settings = client.get("/api/settings").json()
    assert settings["acoustid_key_set"] is True and settings["acoustid_key_removable"] is True


def test_a_blank_acoustid_field_keeps_the_saved_key(client, no_acoustid_key):
    client.post("/api/settings", json={"acoustid_key": FAKE_ACOUSTID_KEY})

    client.post("/api/settings", json={"acoustid_key": "", "tmdb_language": "de"})

    assert client.get("/api/settings").json()["acoustid_key_set"] is True


def test_the_remove_button_removes_the_acoustid_key(client, tmp_path, no_acoustid_key):
    client.post("/api/settings", json={"acoustid_key": FAKE_ACOUSTID_KEY})

    answer = client.post("/api/settings", json={"clear_acoustid": True}).json()

    assert answer["acoustid_key_set"] is False and answer["acoustid_enabled"] is False
    assert "ACOUSTID_API_KEY" not in (tmp_path / "config" / "keys.env").read_text(encoding="utf-8")


def test_a_malformed_acoustid_key_is_refused_like_the_others(client, no_acoustid_key):
    response = client.post("/api/settings", json={"acoustid_key": "has spaces in it"})

    assert response.status_code == 422
    assert client.get("/api/settings").json()["acoustid_key_set"] is False


def test_the_saved_key_never_comes_back_in_a_response(client, no_acoustid_key):
    saved = client.post("/api/settings", json={"acoustid_key": FAKE_ACOUSTID_KEY})

    assert FAKE_ACOUSTID_KEY not in saved.text
    assert FAKE_ACOUSTID_KEY not in client.get("/api/settings").text


# ── CS-015: a settings change and the answers still on their way ─────────

def test_saving_settings_starts_a_new_cache_generation(client):
    """Whatever was requested with the old key or language is no longer
    welcome in the cache, whenever it arrives."""
    before = provider_cache.generation
    provider_cache.set(("tmdb", "search_tv", "orbit", None), "old answer")

    client.post("/api/settings", json={"tmdb_language": "de"})

    assert provider_cache.generation > before
    assert provider_cache.get(("tmdb", "search_tv", "orbit", None)) is None
    provider_cache.set(("tmdb", "search_tv", "orbit", None), "late, from before", before)
    assert provider_cache.get(("tmdb", "search_tv", "orbit", None)) is None


def test_a_ttl_of_zero_turns_the_cache_off(client):
    client.post("/api/settings", json={"cache_ttl": 0})
    provider_cache.set(("probe",), "value")

    assert provider_cache.ttl == 0 and provider_cache.get(("probe",)) is None


def test_no_cache_key_carries_a_credential(client, monkeypatch):
    """Keys name the provider, the request and its parameters. The API key
    travels in the request, never in what the answer is filed under."""
    import asyncio
    secret = "a-test-key-that-must-not-appear"
    monkeypatch.setenv("TMDB_API_KEY", secret)

    class Films:
        enabled = True

        async def search_movie(self, query, year=None):
            return []

    monkeypatch.setattr(main, "tmdb", Films())
    monkeypatch.setattr(main.omdb, "enabled", False, raising=False)
    provider_cache.clear()
    film = {"path": "/media/Heat.1995.mkv", "filename": "Heat.1995.mkv",
            "media_type": "movie", "clean_name": "Heat", "year": 1995}
    asyncio.run(main._match_files_impl(
        main.MatchRequest(files=[film], datasource="tmdb"), progress={}))

    keys = [key for tier in provider_cache._tiers.values() for key in tier.entries]
    assert keys and secret not in repr(keys)


# ── CS-021: remembering file matches is a setting, off until chosen ──────

def test_remembering_matches_is_off_by_default_and_can_be_switched_on(client, monkeypatch):
    from app.core import match_store
    # setenv, not delenv: monkeypatch restores only what it set, and the app
    # is about to write this key into the process environment.
    monkeypatch.setenv(match_store.ENABLE_KEY, "0")

    assert client.get("/api/settings").json()["remember_matches"] is False

    client.post("/api/settings", json={"remember_matches": True})
    assert match_store.enabled() is True
    assert client.get("/api/settings").json()["remember_matches"] is True

    client.post("/api/settings", json={"remember_matches": False})
    assert match_store.enabled() is False


def test_saving_other_settings_leaves_the_choice_alone(client, monkeypatch):
    from app.core import match_store
    # setenv, not delenv: monkeypatch restores only what it set, and the app
    # is about to write this key into the process environment.
    monkeypatch.setenv(match_store.ENABLE_KEY, "0")
    client.post("/api/settings", json={"remember_matches": True})

    client.post("/api/settings", json={"cache_ttl": 300})

    assert match_store.enabled() is True


def test_the_setting_accepts_only_on_or_off_in_the_config_file():
    from app.core import config, match_store

    assert config._validate_for(match_store.ENABLE_KEY, "1")
    assert config._validate_for(match_store.ENABLE_KEY, "0")
    assert not config._validate_for(match_store.ENABLE_KEY, "yes")
    assert match_store.ENABLE_KEY in config.MANAGED_KEYS


def test_clearing_the_response_cache_does_not_forget_file_matches(client, monkeypatch):
    """Two different memories: provider answers kept for minutes, and what a
    file was confirmed as. Changing the first one's settings — which empties
    it — leaves the second alone, and clearing the second leaves the first."""
    from app.core import match_store
    monkeypatch.setenv(match_store.ENABLE_KEY, "1")
    match_store.remember([{"path": "/library/A.mkv",
                           "fingerprint": {"kind": "file", "size": 1},
                           "metadata": {"title": "A", "tmdbid": 5, "datasource": "tmdb"}}], "")

    client.post("/api/settings", json={"cache_ttl": 120})
    assert client.get("/api/match-store").json()["entries"] == 1

    provider_cache.set(("probe",), "value")
    assert client.post("/api/match-store/clear").json() == {"removed": 1}
    assert provider_cache.get(("probe",)) == "value"
    assert client.get("/api/match-store").json()["entries"] == 0


@pytest.mark.parametrize("key,value,payload", [
    ("REVIEW", "0.6", {"low_confidence": .7, "review_confidence": .8}),
    ("LOW", "0.4", {"low_confidence": .05, "review_confidence": .1}),
    ("REVIEW", "0.9", {"low_confidence": .7}),
    ("LOW", "0.1", {"review_confidence": .3}),
])
def test_override_cannot_invert_live_or_saved_pair(client, monkeypatch, tmp_path, key, value, payload):
    monkeypatch.setenv(f"CINESORT_{key}_CONFIDENCE", value)
    user_config.snapshot_environment()
    write_config(tmp_path, "CINESORT_WATCH_INTERVAL=5\n")
    path = user_config.config_file()
    before = path.read_bytes(), main._thresholds()
    response = client.post("/api/settings", json=payload)
    assert response.status_code == 422
    assert "low_confidence" in response.json()["detail"]["errors"]
    assert (path.read_bytes(), main._thresholds()) == before
    assert main._watch_floor({})[0] == before[1][1]


@pytest.mark.parametrize("key,value", [("REVIEW", "0.7"), ("LOW", "0.3")])
def test_valid_override_restart(client, monkeypatch, key, value):
    monkeypatch.setenv(f"CINESORT_{key}_CONFIDENCE", value)
    user_config.snapshot_environment()
    response = client.post("/api/settings", json={"low_confidence": .5, "review_confidence": .8})
    assert response.status_code == 200
    assert main._thresholds() == ((.5, .7) if key == "REVIEW" else (.3, .8))
    for name in user_config.THRESHOLD_KEYS:
        os.environ.pop(name, None)
    user_config.snapshot_environment()
    user_config.load_config()
    assert main._thresholds() == (.5, .8)


@pytest.mark.parametrize("seconds", [1, 2, 2.5, 5, 9, 10, 86400, 86401])
def test_interval_agreement(client, monkeypatch, seconds):
    key = "CINESORT_WATCH_INTERVAL"
    valid = 2 <= seconds <= 86400
    assert _validate_for(key, str(seconds)) is valid
    response = client.post("/api/settings", json={"watch_interval": seconds})
    assert response.status_code == (200 if valid else 422)
    monkeypatch.setenv(key, str(seconds))
    assert main._watch_interval() == (seconds if valid else 60)
    if valid:
        assert client.post("/api/settings", json={"tmdb_language": "de"}).status_code == 200
        assert effective(client)["watch_interval"] == seconds


@pytest.mark.parametrize("ttl,override", [(0, False), (120, False), (120, True), (None, False)])
def test_isolated_settings_cold_start(tmp_path, ttl, override):
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in main.user_config.MANAGED_KEYS}
    env.pop("CINESORT_DATA_DIR", None)
    env.update(HOME=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path / "xdg"))
    folder = tmp_path / "xdg/cinesort"
    if ttl == 120:
        env["CINESORT_DATA_DIR"] = str(tmp_path)
        folder = tmp_path / "config"
    folder.mkdir(parents=True, mode=0o700)
    if ttl is not None:
        (folder / "keys.env").write_text(
            f"CINESORT_CACHE_TTL={ttl}\nTMDB_LANGUAGE=de\nTMDB_API_KEY=synthetic123\n")
    if override:
        env.update(CINESORT_CACHE_TTL="45", CINESORT_TRAY="0", TMDB_LANGUAGE="it",
                   TMDB_API_KEY="overridden123")
    script = """
import asyncio, sys
from app.core.cache import provider_cache
import app.main as main
ttl, lang, enabled, phase = sys.argv[1:]
async def check():
    assert provider_cache is main.provider_cache
    state = await main.get_settings()
    assert state['cache_ttl'] == provider_cache.ttl == float(ttl)
    assert state['tmdb_language'] == main.tmdb.language == lang
    assert state['tmdb_enabled'] == (enabled == 'yes')
    provider_cache.set('cold', 'value')
    assert provider_cache.get('cold') == ('value' if float(ttl) else None)
    if phase == 'edit':
        saved = await main.post_settings(main.SettingsRequest(
            clear_tmdb=True, tmdb_language='fr', keep_in_tray=True))
        current = await main.get_settings()
        for key in ('tmdb_language', 'keep_in_tray', 'cache_ttl', 'tmdb_enabled'):
            assert saved['effective'][key] == current[key], key
        assert current['keep_in_tray'] == (lang != 'it')
        assert current['tmdb_language'] == main.tmdb.language == ('it' if lang == 'it' else 'fr')
        assert current['tmdb_enabled'] == (lang == 'it')
        assert not current['tmdb_key_removable']
        assert bool(saved['not_applied']) == (lang == 'it')
asyncio.run(check())
"""
    expected = str(45 if override else ttl if ttl is not None else 900)
    for phase in ("edit", "restart"):
        lang = "it" if override else "fr" if phase == "restart" else "de" if ttl is not None else ""
        enabled = override or (phase == "edit" and ttl is not None)
        subprocess.run([sys.executable, "-c", script, expected, lang, "yes" if enabled else "no", phase],
                       env=env, check=True, timeout=45)


def test_settings_handoff_during_active_job(monkeypatch):
    from app.core.cache import job_local
    import httpx

    old = main.tmdb
    started, release = asyncio.Event(), asyncio.Event()
    key = ("tmdb", "details", 1001)
    provider_cache.clear()

    async def get(*args, **kwargs):
        started.set()
        await release.wait()
        return httpx.Response(200, request=httpx.Request("GET", "https://example.invalid"),
                              json={"external_ids": {"imdb_id": "tt0000001"}})

    monkeypatch.setattr(old._client, "get", get)

    async def fresh():
        return {"name": "fresh"}

    @job_local
    async def job():
        generation = provider_cache.generation
        pending = asyncio.create_task(main.cached(key, lambda: old.get_tv_details(1001)))
        await started.wait()
        await main.post_settings(main.SettingsRequest(tmdb_language="de"))
        assert not old._client.is_closed
        release.set()
        details = await pending
        assert old._client.is_closed
        assert await main._show_imdb_id(1001, details, generation) == "tt0000001"
        assert provider_cache.get(("tmdb", "external_ids", 1001)) is None
        assert provider_cache.get(key) is None
        assert await main.cached(key, fresh) == {"name": "fresh"}

    asyncio.run(asyncio.wait_for(job(), 3))
    assert asyncio.run(job_local(main.cached)(key, fresh)) == {"name": "fresh"}
