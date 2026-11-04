"""Per-rule watch intent — the F16 seam.

A rule could not say "movies only", "don't recurse", or "be surer than that
before touching my library", so one rule for ~/Downloads had to mean
"everything, everywhere, at the global threshold". Defaults here must
reproduce exactly the old behaviour: this is an unattended, destructive path,
and a config typo must never silently widen it.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.watches import (   # noqa: E402
    ALLOWED_MEDIA_TYPES, MAX_WATCHES, _clean, load_watches, save_watches,
)

BASE = {"folder": "/x", "template": "{n}", "datasource": "tmdb", "action": "move"}


def clean(**overrides):
    return _clean({**BASE, **overrides}, check_fs=False)


# ── defaults reproduce the old behaviour ─────────────────────────────────

def test_a_rule_without_the_new_fields_behaves_as_before():
    rule = clean()
    assert rule["recursive"] is True
    assert rule["include_extras"] is False
    assert rule["min_confidence"] is None      # follow the global gate
    assert rule["media_types"] is None         # every type


def test_every_field_round_trips():
    rule = clean(recursive=False, datasource="tvmaze", min_confidence=0.9,
                 media_types=["movie", "bogus"], include_extras=True)
    assert rule["recursive"] is False
    assert rule["datasource"] == "tvmaze"
    assert rule["min_confidence"] == 0.9
    assert rule["media_types"] == ["movie"]    # unknown type dropped
    assert rule["include_extras"] is True


# ── the confidence floor is the unattended-safety gate ───────────────────

@pytest.mark.parametrize("value, expected", [
    (0.9, 0.9), ("0.75", 0.75), (0, 0.0), (1, 1.0),
    (2.5, 1.0), (-1, 0.0),                     # clamped, not rejected
])
def test_confidence_is_clamped_into_range(value, expected):
    assert clean(min_confidence=value)["min_confidence"] == expected


@pytest.mark.parametrize("value", ["nonsense", None, "", [], {}])
def test_an_unparseable_confidence_falls_back_to_the_global_gate(value):
    """Never 0.0: a typo must not turn a rule into "rename anything you
    matched, at any confidence" on an unattended path."""
    assert clean(min_confidence=value)["min_confidence"] is None


# ── media types ──────────────────────────────────────────────────────────

def test_all_known_types_are_accepted():
    assert clean(media_types=list(ALLOWED_MEDIA_TYPES))["media_types"] == list(ALLOWED_MEDIA_TYPES)


@pytest.mark.parametrize("value", [[], ["bogus"], None, "movie"])
def test_an_empty_or_unusable_selection_means_every_type(value):
    """A rule that matches nothing is a broken rule, not an intent."""
    assert clean(media_types=value)["media_types"] is None


# ── the existing contract is untouched ───────────────────────────────────

@pytest.mark.parametrize("bad", [
    {"folder": ""}, {"datasource": "netflix"}, {"action": "delete"},
    {"template": ""}, {"template": "x" * 501},
])
def test_an_invalid_rule_is_still_refused(bad):
    assert clean(**bad) is None


def test_the_file_survives_a_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    folder = tmp_path / "watched"
    folder.mkdir()

    saved = save_watches([{**BASE, "folder": str(folder), "recursive": False,
                           "min_confidence": 0.95, "media_types": ["movie"]}])
    assert saved[0]["recursive"] is False

    loaded = load_watches()
    assert loaded[0]["min_confidence"] == 0.95
    assert loaded[0]["media_types"] == ["movie"]
    assert loaded[0]["recursive"] is False


def test_a_rule_saved_before_this_feature_still_loads(tmp_path, monkeypatch):
    """Forward compatibility both ways: the file on disk has no new keys."""
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    config = tmp_path / "config"
    config.mkdir()
    (config / "watches.json").write_text(
        '[{"folder": "/old", "template": "{n}", "datasource": "tmdb",'
        ' "action": "move", "output_dir": "", "enabled": true}]', encoding="utf-8")

    rule = load_watches()[0]
    assert rule["recursive"] is True and rule["min_confidence"] is None


def test_the_rule_cap_still_holds(tmp_path, monkeypatch):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    folder = tmp_path / "w"
    folder.mkdir()
    with pytest.raises(ValueError):
        save_watches([{**BASE, "folder": str(folder)}] * (MAX_WATCHES + 1))


# ── FIX-013: the unattended floor, readiness, and retries ────────────────
#
# These drive the real worker (`_watch_one`) over a disposable folder with the
# match step stubbed, because the reported failures were all in what the worker
# DOES with a result, not in how the result was produced.

import asyncio   # noqa: E402

import app.main as main   # noqa: E402
from app.core.history import RenameHistory   # noqa: E402

LOW_SCORE = 0.2
HIGH_SCORE = 0.95
# Pinned rather than read from the environment: _thresholds() is live, and
# another module's test can leave a different value behind in os.environ.
REVIEW_FLOOR = 0.6


@pytest.fixture(autouse=True)
def app_wide_floor(monkeypatch):
    monkeypatch.setenv("CINESORT_REVIEW_CONFIDENCE", str(REVIEW_FLOOR))


@pytest.fixture
def watched(tmp_path, monkeypatch):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    # The worker renames for real, and `main.history` is a module-level
    # singleton bound to its path at import time — so without this the batches
    # below append to the developer's own ~/.renamer_history.json. Pre-written
    # empty: an absent store migrates that same home file into itself.
    store = tmp_path / "history.json"
    store.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(main, "history", RenameHistory(store))
    folder = tmp_path / "watched"
    folder.mkdir()
    main._watch_state.clear()
    main._watch_log.clear()
    main._watch_status.clear()
    yield folder
    main._watch_state.clear()
    main._watch_log.clear()
    main._watch_status.clear()


def rule(folder, **overrides):
    return _clean({**BASE, "folder": str(folder), **overrides}, check_fs=False)


def stub_match(monkeypatch, score=HIGH_SCORE, destination=None):
    """Replace the whole match step: these tests are about the worker."""
    async def matched(req, progress=None, **kwargs):
        return {
            "results": [{"original": f["path"], "filename": f["filename"],
                          "new_path": destination(f) if destination
                                      else str(Path(f["path"]).parent / "organized" / f["filename"]),
                          "matched": True, "score": score, "metadata": {}}
                         for f in req.files],
            "conflicts": [], "source_errors": {}, "selections": [],
        }
    monkeypatch.setattr(main, "_match_files_impl", matched)


def poll(folder_rule, times=1):
    for _ in range(times):
        asyncio.run(main._watch_one(folder_rule))


def settle(folder_rule):
    """Enough polls for a file whose fingerprint never changes to be ready."""
    poll(folder_rule, main._watch_settle_polls() + 1)


def messages():
    return [entry["message"] for entry in main._watch_log]


# ── the floor can only be raised ─────────────────────────────────────────

@pytest.mark.parametrize("requested", [0.0, 0.1, None])
def test_a_rule_cannot_rename_below_the_app_wide_floor(watched, monkeypatch, requested):
    """R16: min_confidence=0 moved a 0.2 match while the global floor was 0.6
    and both the UI and the README promised that never happens."""
    stub_match(monkeypatch, score=LOW_SCORE)
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched, min_confidence=requested))

    assert media.exists()
    assert "nothing safe to organize" in messages()[-1]


def test_the_log_explains_which_floor_applied(watched, monkeypatch):
    stub_match(monkeypatch, score=LOW_SCORE)
    (watched / "Show.S01E01.mkv").write_bytes(b"x" * 10)

    settle(rule(watched, min_confidence=0.0))

    assert "the app-wide floor 0.60 applies" in messages()[-1]


def test_a_rule_asking_for_more_still_gets_more(watched, monkeypatch):
    stub_match(monkeypatch, score=0.7)
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched, min_confidence=0.9))

    assert media.exists()
    assert "minimum 0.90" in messages()[-1]


def test_the_effective_floor_is_the_higher_of_the_two():
    assert main._watch_floor({"min_confidence": None}) == (REVIEW_FLOOR, REVIEW_FLOOR)
    assert main._watch_floor({"min_confidence": 0.0}) == (REVIEW_FLOOR, REVIEW_FLOOR)
    assert main._watch_floor({"min_confidence": 0.9}) == (0.9, REVIEW_FLOOR)


def test_a_rule_at_the_floor_is_not_explained_as_lowered():
    assert main._watch_floor_note({"min_confidence": REVIEW_FLOOR}) == ""
    assert main._watch_floor_note({"min_confidence": None}) == ""
    assert "app-wide floor" in main._watch_floor_note({"min_confidence": 0.2})


# ── readiness is a fingerprint, over a window ────────────────────────────

def test_a_file_rewritten_at_the_same_size_is_not_ready(watched, monkeypatch):
    """Size alone was the whole check, so a preallocated download — or any
    writer that keeps the size constant — looked settled immediately."""
    stub_match(monkeypatch)
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"a" * 100)

    for _ in range(main._watch_settle_polls() + 1):
        poll(rule(watched))
        media.write_bytes(b"b" * 100)        # same size, new content

    assert media.exists()


def test_one_quiet_poll_is_not_enough(watched, monkeypatch):
    """An interrupted copy that pauses for a single poll must not be accepted."""
    stub_match(monkeypatch)
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"a" * 10)

    poll(rule(watched))        # first sighting
    poll(rule(watched))        # unchanged once

    assert media.exists()
    assert main._watch_settle_polls() >= 2


def test_a_file_that_stays_still_is_organized(watched, monkeypatch):
    """The contrast that makes the guards above meaningful."""
    stub_match(monkeypatch)
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"a" * 10)

    settle(rule(watched))

    assert not media.exists()
    assert (watched / "organized" / "Show.S01E01.mkv").is_file()


def test_the_settling_window_can_only_be_raised(monkeypatch):
    monkeypatch.setenv("CINESORT_WATCH_SETTLE_POLLS", "5")
    assert main._watch_settle_polls() == 5
    monkeypatch.setenv("CINESORT_WATCH_SETTLE_POLLS", "1")
    assert main._watch_settle_polls() == main.DEFAULT_WATCH_SETTLE_POLLS
    monkeypatch.setenv("CINESORT_WATCH_SETTLE_POLLS", "nonsense")
    assert main._watch_settle_polls() == main.DEFAULT_WATCH_SETTLE_POLLS


# ── a decision belongs to the file it was made about ─────────────────────

def test_a_replaced_file_is_reconsidered(watched, monkeypatch):
    """`done` held resolved PATHS, so a file left in place at low confidence
    was never looked at again — not even after the user replaced it with a
    correctly-named release."""
    stub_match(monkeypatch, score=LOW_SCORE)
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)
    settle(rule(watched))
    assert media.exists()

    stub_match(monkeypatch, score=HIGH_SCORE)
    media.write_bytes(b"y" * 5000)           # a different release, same name
    settle(rule(watched))

    assert not media.exists()


def test_an_unchanged_held_file_is_not_re_matched(watched, monkeypatch):
    """The reason `done` exists: one unmatchable file must not re-query the
    providers on every single poll."""
    calls = []

    async def counting(req, progress=None, **kwargs):
        calls.append(len(req.files))
        return {"results": [{"original": f["path"], "filename": f["filename"],
                              "new_path": None, "matched": False, "score": 0,
                              "metadata": None} for f in req.files],
                "conflicts": [], "source_errors": {}, "selections": []}

    monkeypatch.setattr(main, "_match_files_impl", counting)
    (watched / "Show.S01E01.mkv").write_bytes(b"x" * 10)

    settle(rule(watched))
    settle(rule(watched))

    assert calls == [1]


# ── failures retry instead of disappearing ───────────────────────────────

def unwritable_destination(folder):
    return lambda f: str(folder / "blocked" / f["filename"])


def test_a_failed_operation_is_retried_not_forgotten(watched, monkeypatch):
    """Every result — success or failure — used to be marked done, so one
    transient failure meant the file was ignored until the next restart."""
    blocker = watched.parent / "blocker"
    blocker.write_bytes(b"not a directory")
    stub_match(monkeypatch, destination=lambda f: str(blocker / "x" / f["filename"]))
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched))
    assert media.exists()
    assert "will retry" in messages()[-1]

    state = main._watch_state[str(watched.resolve())]
    assert str(media.resolve()) not in state["done"]
    assert state["retry"][str(media.resolve())]["attempts"] == 1


def test_a_retry_succeeds_once_the_obstacle_is_gone(watched, monkeypatch):
    blocker = watched.parent / "blocker"
    blocker.write_bytes(b"not a directory")
    stub_match(monkeypatch, destination=lambda f: str(blocker / "x" / f["filename"]))
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)
    settle(rule(watched))

    blocker.unlink()                          # the destination becomes creatable
    settle(rule(watched))

    assert not media.exists()
    assert (blocker / "x" / "Show.S01E01.mkv").is_file()


def test_retries_back_off_and_then_stop(watched, monkeypatch):
    blocker = watched.parent / "blocker"
    blocker.write_bytes(b"not a directory")
    stub_match(monkeypatch, destination=lambda f: str(blocker / "x" / f["filename"]))
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)

    # Generous: each attempt waits longer than the last, so the poll count has
    # to cover the whole doubling sequence.
    poll(rule(watched), 200)

    state = main._watch_state[str(watched.resolve())]
    assert str(media.resolve()) in state["done"]      # stopped trying
    assert str(media.resolve()) not in state["retry"]
    assert any("gave up on Show.S01E01.mkv" in m for m in messages())
    assert sum("will retry" in m for m in messages()) == main.WATCH_RETRY_LIMIT


# ── a rule does not re-organize its own output ───────────────────────────

def test_a_destination_inside_the_watched_folder_is_not_rescanned(watched, monkeypatch):
    stub_match(monkeypatch)
    output = watched / "library"
    output.mkdir()
    (output / "Already.S01E01.mkv").write_bytes(b"x" * 10)
    fresh = watched / "Fresh.S01E01.mkv"
    fresh.write_bytes(b"x" * 10)

    settle(rule(watched, output_dir=str(output)))

    assert (output / "Already.S01E01.mkv").is_file()
    assert not fresh.exists()


def test_a_file_already_at_its_destination_is_not_renamed_again(watched, monkeypatch):
    """With no destination of its own, a rule's output lands inside the folder
    it watches; after a restart it is scanned again. Renaming it a second time
    is not work — and under a different template it would shuffle the library."""
    stub_match(monkeypatch, destination=lambda f: f["path"])
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched))

    assert media.is_file()
    assert "already organized" in messages()[-1]
    assert not any("organized 1 of" in m for m in messages())
