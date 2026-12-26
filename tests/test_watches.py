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
from app.core import decision   # noqa: E402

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


def stub_match(monkeypatch, score=HIGH_SCORE, destination=None, forced=None, **overrides):
    """Replace the whole match step: these tests are about the worker.
    `forced` overrides the decision fields; `overrides` any other field."""
    forced = forced or {}
    async def matched(req, progress=None, **kwargs):
        results = [{"original": f["path"], "filename": f["filename"],
                    "new_path": destination(f) if destination
                                else str(Path(f["path"]).parent / "organized" / f["filename"]),
                    "matched": True, "score": score, "metadata": {},
                    **overrides}
                   for f in req.files]
        # Decided the way the real matcher decides, unless a test forces one.
        for result in results:
            result.update({**decision.decide(result, REVIEW_FLOOR), **forced})
        return {"results": results, "conflicts": [], "source_errors": {}, "selections": []}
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


# ── CS-002: the worker acts on a decision, not on a score ─────────────────

def test_a_conflict_at_full_score_never_reaches_the_rename_worker(watched, monkeypatch):
    """A match held for a reason other than its score is held at 1.00 too."""
    stub_match(monkeypatch, score=1.0,
               forced={"decision": decision.REVIEW,
                       "reason_codes": [decision.NEEDS_REVIEW]})
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched, min_confidence=0.0))

    assert media.exists()
    assert "nothing safe to organize" in messages()[-1]


def test_a_result_without_a_decision_is_left_in_place(watched, monkeypatch):
    """An old-shaped answer says nothing about being safe, so it is not."""
    stub_match(monkeypatch, score=1.0, forced={"decision": None})
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched))

    assert media.exists()


def test_a_stricter_rule_still_wins_over_a_confirmed_match(watched, monkeypatch):
    stub_match(monkeypatch, score=0.7)
    media = watched / "Show.S01E01.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched, min_confidence=0.9))

    assert media.exists()


# ── CS-003: a position the show lacks is left exactly where it is ────────

def test_a_file_whose_episode_does_not_exist_is_left_in_place(watched, monkeypatch):
    """The real matcher's answer for such a file, handed to the worker: no
    destination, no stand-in episode, and nothing for a low floor to release."""
    async def missing(req, progress=None, **kwargs):
        results = [{"original": f["path"], "filename": f["filename"], "new_path": None,
                    "matched": False, "score": 0, "metadata": None,
                    "reason_codes": [decision.EPISODE_MISSING]} for f in req.files]
        for result in results:
            result.update(decision.decide(result, REVIEW_FLOOR))
        return {"results": results, "conflicts": [], "source_errors": {}, "selections": []}

    monkeypatch.setattr(main, "_match_files_impl", missing)
    media = watched / "Show.S02E99.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched, min_confidence=0.0))

    assert media.exists()
    assert "nothing safe to organize" in messages()[-1]


# ── CS-004: a date or a range that names no single answer stays put ──────

@pytest.mark.parametrize("code", [decision.DATE_AMBIGUOUS, decision.DATE_UNKNOWN,
                                  decision.RANGE_INCOMPLETE, decision.RANGE_INVALID])
def test_a_held_date_or_range_is_left_in_place(watched, monkeypatch, code):
    async def held(req, progress=None, **kwargs):
        results = [{"original": f["path"], "filename": f["filename"], "new_path": None,
                    "matched": False, "score": 0, "metadata": None,
                    "reason_codes": [code]} for f in req.files]
        for result in results:
            result.update(decision.decide(result, REVIEW_FLOOR))
        return {"results": results, "conflicts": [], "source_errors": {}, "selections": []}

    monkeypatch.setattr(main, "_match_files_impl", held)
    media = watched / "Show.2024.05.01.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched, min_confidence=0.0))

    assert media.exists()


# ── CS-005: a year conflict is not something a floor can release ──────────

def test_a_year_conflict_above_every_floor_is_left_in_place(watched, monkeypatch):
    stub_match(monkeypatch, score=0.727,
               forced={"decision": decision.REVIEW,
                       "reason_codes": [decision.YEAR_CONFLICT]})
    media = watched / "Heat.1995.mkv"
    media.write_bytes(b"x" * 10)

    settle(rule(watched, min_confidence=0.0))

    assert media.exists()
    assert "nothing safe to organize" in messages()[-1]


# ── CS-012: a corrected sidecar is a reason to look again ─────────────────

def test_a_held_file_is_reconsidered_when_its_sidecar_appears_or_changes(watched, monkeypatch):
    asked = []

    async def weak(req, progress=None, **kwargs):
        asked.append([f.get("provider_ids") for f in req.files])
        results = [{"original": f["path"], "filename": f["filename"],
                    "new_path": str(Path(f["path"]).parent / "organized" / f["filename"]),
                    "matched": True, "score": LOW_SCORE, "metadata": {}} for f in req.files]
        for result in results:
            result.update(decision.decide(result, REVIEW_FLOOR))
        return {"results": results, "conflicts": [], "source_errors": {}, "selections": []}

    monkeypatch.setattr(main, "_match_files_impl", weak)
    media = watched / "Heat (1995).mkv"
    media.write_bytes(b"x" * 10)
    folder_rule = rule(watched)

    settle(folder_rule)
    settle(folder_rule)                       # held: not asked about again
    assert len(asked) == 1 and asked[0] == [None]

    sidecar_file = media.with_suffix(".nfo")
    sidecar_file.write_text("<movie><uniqueid type='tmdb'>949</uniqueid></movie>", encoding="utf-8")
    settle(folder_rule)                       # the sidecar appeared
    assert len(asked) == 2 and asked[1] == [{"tmdb": 949}]

    sidecar_file.write_text("<movie><uniqueid type='tmdb'>1000</uniqueid></movie>", encoding="utf-8")
    settle(folder_rule)                       # ...and was corrected
    assert len(asked) == 3 and asked[2] == [{"tmdb": 1000}]

    settle(folder_rule)                       # unchanged: left alone again
    assert len(asked) == 3


# ── CS-018: a quiet folder costs a walk, not a detection ─────────────────
#
# Every poll used to detect every file — parse its name and folders, open
# audio for tags, read sidecars — and only then ask whether the file was
# ready or already decided. Now the poll surveys names and versions, and
# detects the files it is about to act on.

import errno   # noqa: E402
import os      # noqa: E402


def spy(monkeypatch, name):
    """Record every call to main.<name>, and still make it."""
    calls, real = [], getattr(main, name)

    def recorded(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(main, name, recorded)
    return calls


def counted_match(monkeypatch, **kwargs):
    """stub_match, returning the list of batches (as filename lists) it was asked for."""
    stub_match(monkeypatch, **kwargs)
    batches, stubbed = [], main._match_files_impl

    async def recorded(req, progress=None, **more):
        batches.append([f["filename"] for f in req.files])
        return await stubbed(req, progress=progress, **more)

    monkeypatch.setattr(main, "_match_files_impl", recorded)
    return batches


def video(folder, name="Show.S01E01.mkv", content=b"x" * 10):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def state_of(folder):
    return main._watch_state[str(folder)]


def test_nothing_is_detected_while_files_settle(watched, monkeypatch):
    detections = spy(monkeypatch, "_file_entry")
    stub_match(monkeypatch, score=LOW_SCORE)
    for number in range(1, 4):
        video(watched, f"Show.S01E0{number}.mkv")

    poll(rule(watched), main._watch_settle_polls())
    assert detections == []

    poll(rule(watched))
    assert len(detections) == 3


def test_a_decided_file_that_has_not_changed_is_never_detected_again(watched, monkeypatch):
    stub_match(monkeypatch, score=LOW_SCORE)
    video(watched)
    settle(rule(watched))
    detections = spy(monkeypatch, "_file_entry")
    batches = counted_match(monkeypatch, score=LOW_SCORE)

    poll(rule(watched), 10)

    assert detections == [] and batches == []


def test_only_the_changed_file_is_looked_at_again(watched, monkeypatch):
    stub_match(monkeypatch, score=LOW_SCORE)
    for number in range(1, 4):
        video(watched, f"Show.S01E0{number}.mkv")
    settle(rule(watched))
    batches = counted_match(monkeypatch, score=LOW_SCORE)

    video(watched, "Show.S01E02.mkv", b"a longer file than before")
    settle(rule(watched))

    assert batches == [["Show.S01E02.mkv"]]


def test_a_replacement_of_the_same_size_is_a_new_file(watched, monkeypatch):
    stub_match(monkeypatch, score=LOW_SCORE)
    media = video(watched)
    settle(rule(watched))
    batches = counted_match(monkeypatch, score=LOW_SCORE)

    replacement = watched.parent / "incoming.mkv"
    replacement.write_bytes(b"y" * 10)                     # same size, another file
    os.replace(replacement, media)
    settle(rule(watched))

    assert batches == [["Show.S01E01.mkv"]]


def test_a_deleted_file_is_forgotten(watched, monkeypatch):
    stub_match(monkeypatch, score=LOW_SCORE)
    kept, gone = video(watched, "Show.S01E01.mkv"), video(watched, "Show.S01E02.mkv")
    settle(rule(watched))
    state = state_of(watched)
    assert str(gone) in state["done"]

    gone.unlink()
    poll(rule(watched))

    for part in ("seen", "done", "retry", "nfo"):
        assert str(gone) not in state[part]
    assert str(kept) in state["done"]


def test_a_folder_that_is_gone_keeps_what_was_decided(watched, monkeypatch):
    stub_match(monkeypatch, score=LOW_SCORE)
    media = video(watched)
    settle(rule(watched))
    parked = watched.parent / "unmounted"
    watched.rename(parked)

    poll(rule(watched))

    assert messages()[-1] == "watch folder is missing — skipped"
    assert str(media) in state_of(watched)["done"]

    parked.rename(watched)
    batches = counted_match(monkeypatch, score=LOW_SCORE)
    poll(rule(watched), 5)
    assert batches == []                                   # still decided: not looked up again


def test_an_empty_mountpoint_is_not_read_as_everything_deleted(watched, monkeypatch):
    """The volume went away and left its empty mountpoint: same path, another
    filesystem, no files."""
    stub_match(monkeypatch, score=LOW_SCORE)
    media = video(watched)
    settle(rule(watched))
    state = state_of(watched)
    state["device"] += 1                                   # as if it had been another volume
    media.unlink()

    poll(rule(watched))

    assert "different volume" in messages()[-1]
    assert str(media) in state["done"]


def test_a_folder_emptied_on_the_same_volume_is_simply_empty(watched, monkeypatch):
    stub_match(monkeypatch, score=LOW_SCORE)
    media = video(watched)
    settle(rule(watched))
    media.unlink()

    poll(rule(watched))

    assert state_of(watched)["done"] == {}


def test_storage_failing_during_the_walk_abandons_the_poll_not_the_state(watched, monkeypatch):
    stub_match(monkeypatch, score=LOW_SCORE)
    media = video(watched)
    video(watched / "Season 2", "Show.S02E01.mkv")
    settle(rule(watched))
    real_walk = os.walk

    def failing(top, onerror=None, **kwargs):
        for step in real_walk(top, onerror=onerror, **kwargs):
            yield step
            onerror(OSError(errno.EIO, "Input/output error", str(watched / "Season 2")))

    monkeypatch.setattr(main.os, "walk", failing)
    poll(rule(watched))

    assert "could not be read" in messages()[-1]
    assert str(media) in state_of(watched)["done"]


def test_a_subfolder_that_may_not_be_read_does_not_cost_the_rest(watched, monkeypatch):
    stub_match(monkeypatch)
    media = video(watched)
    real_walk = os.walk

    def one_closed_folder(top, onerror=None, **kwargs):
        onerror(PermissionError(errno.EACCES, "Permission denied", str(watched / "private")))
        yield from real_walk(top, onerror=onerror, **kwargs)

    monkeypatch.setattr(main.os, "walk", one_closed_folder)
    settle(rule(watched))

    assert not media.exists()                              # organized as usual


def test_a_provider_that_did_not_answer_is_asked_again_later(watched, monkeypatch):
    """A lookup that failed has not said "no match". It used to be settled
    as one, and the file ignored until it changed or the app restarted."""
    unanswered = {"matched": False, "new_path": None, "score": 0,
                  "reason": "tmdb error: TMDB did not answer in time"}
    batches = counted_match(monkeypatch, forced={
        "decision": decision.UNMATCHED, "reason_codes": [decision.PROVIDER_FAILED]},
        **unanswered)
    media = video(watched)

    settle(rule(watched))
    state = state_of(watched)

    assert len(batches) == 1
    assert str(media) not in state["done"]
    assert state["retry"][str(media)]["attempts"] == 1
    assert messages()[-1] == "1 file(s) could not be looked up — will retry"

    poll(rule(watched), 3)
    assert len(batches) == 2                               # asked again after the first wait

    organized = watched.parent / "organized"               # the provider is back
    counted = counted_match(
        monkeypatch, destination=lambda f: str(organized / f["filename"]))
    poll(rule(watched), 10)
    assert len(counted) == 1 and (organized / media.name).is_file()


def test_lookups_that_keep_failing_back_off_and_then_stop(watched, monkeypatch):
    batches = counted_match(monkeypatch, forced={
        "decision": decision.UNMATCHED, "reason_codes": [decision.SEASON_UNAVAILABLE]},
        matched=False, new_path=None, score=0, reason="season 3 could not be loaded")
    media = video(watched)

    poll(rule(watched), 200)
    state = state_of(watched)

    assert len(batches) == main.WATCH_RETRY_LIMIT + 1
    assert str(media) in state["done"] and str(media) not in state["retry"]
    assert any("gave up on Show.S01E01.mkv" in message for message in messages())


def test_a_settled_no_match_is_not_retried(watched, monkeypatch):
    batches = counted_match(monkeypatch, forced={
        "decision": decision.UNMATCHED, "reason_codes": [decision.NO_CANDIDATE]},
        matched=False, new_path=None, score=0, reason="No results for 'Show'")
    media = video(watched)

    poll(rule(watched), 50)

    assert len(batches) == 1
    assert str(media) in state_of(watched)["done"]


def test_a_file_that_changes_during_the_lookup_is_not_acted_on_or_marked_done(watched, monkeypatch):
    """The match took a while and the download was still being written. What
    was looked up is not what is there now."""
    media = video(watched)
    stub_match(monkeypatch)
    stubbed = main._match_files_impl

    async def slow_lookup(req, progress=None, **more):
        media.write_bytes(b"the rest of the download arrived")
        return await stubbed(req, progress=progress, **more)

    monkeypatch.setattr(main, "_match_files_impl", slow_lookup)
    settle(rule(watched))
    state = state_of(watched)

    assert media.exists()
    assert str(media) not in state["done"] and str(media) not in state["retry"]
    assert "changed while being looked up" in messages()[-1]

    stub_match(monkeypatch)                                # the file is complete now
    settle(rule(watched))
    assert not media.exists()


def test_a_new_remembered_choice_has_held_files_looked_at_again(watched, monkeypatch):
    stub_match(monkeypatch, score=LOW_SCORE)
    video(watched)
    settle(rule(watched))
    batches = counted_match(monkeypatch, score=LOW_SCORE)
    poll(rule(watched), 5)
    assert batches == []

    main.save_alias("Show", "series", None, {
        "media": "series", "datasource": "tmdb", "id": 1, "name": "Show", "year": None})
    remembered_as = next(iter(main.load_aliases()))
    asyncio.run(main.delete_alias(remembered_as))          # the choices changed
    settle(rule(watched))

    assert batches == [["Show.S01E01.mkv"]]


def test_a_sidecar_added_later_has_the_file_looked_at_once_more(watched, monkeypatch):
    """CS-012: an .nfo that names the film is new information about a held
    file. It is found by a stat, and costs one detection, not one per poll."""
    stub_match(monkeypatch, score=LOW_SCORE)
    media = video(watched, "Heat.1995.mkv")
    settle(rule(watched))
    batches = counted_match(monkeypatch, score=LOW_SCORE)
    detections = spy(monkeypatch, "_file_entry")

    media.with_suffix(".nfo").write_text(
        "<movie><uniqueid type='tmdb'>949</uniqueid></movie>", encoding="utf-8")
    poll(rule(watched), 12)

    assert batches == [["Heat.1995.mkv"]]
    assert len(detections) == 1


def test_a_type_the_rule_ignores_is_detected_once_and_left_alone(watched, monkeypatch):
    batches = counted_match(monkeypatch)
    film = video(watched, "Heat.1995.mkv")
    detections = spy(monkeypatch, "_file_entry")

    poll(rule(watched, media_types=["music"]), 10)

    assert batches == [] and film.exists()
    assert len(detections) == 1


def test_the_live_scan_still_detects_everything_it_is_asked_for(watched, monkeypatch):
    """The watch loop's shortcut is the watch loop's: a scan the user runs
    reads every file, every time."""
    stub_match(monkeypatch, score=LOW_SCORE)
    video(watched)
    settle(rule(watched))
    detections = spy(monkeypatch, "_file_entry")

    for _ in range(2):
        found = main._scan_dir_sync(str(watched), True, {"seen": 0, "media": 0})
        assert found["count"] == 1

    assert len(detections) == 2


# ── CS-021: a watch rule remembers what it organized ─────────────────────

KNOWN = {"show": "Show", "show_id": "42", "datasource": "tmdb", "season": 1, "episode": 1,
         "title": "Pilot"}


@pytest.fixture
def remembering(monkeypatch):
    from app.core import match_store
    monkeypatch.setenv(match_store.ENABLE_KEY, "1")
    return match_store


def test_a_file_a_watch_rule_organized_is_remembered_where_it_went(watched, monkeypatch,
                                                                   remembering):
    library = watched.parent / "library"
    stub_match(monkeypatch, metadata=KNOWN,
               destination=lambda f: str(library / "Show - S01E01 - Pilot.mkv"))
    video(watched)

    settle(rule(watched))

    assert list(remembering.load()) == [str(library / "Show - S01E01 - Pilot.mkv")]


def test_a_move_that_failed_teaches_the_store_nothing(watched, monkeypatch, remembering):
    blocker = watched.parent / "blocker"
    blocker.write_bytes(b"not a directory")
    stub_match(monkeypatch, metadata=KNOWN,
               destination=lambda f: str(blocker / "x" / f["filename"]))
    video(watched)

    settle(rule(watched))

    assert remembering.load() == {}


def test_a_held_file_is_not_remembered(watched, monkeypatch, remembering):
    stub_match(monkeypatch, score=LOW_SCORE, metadata=KNOWN)
    video(watched)

    settle(rule(watched))

    assert remembering.load() == {}


def test_after_a_restart_a_copied_file_is_recognised_without_asking_a_provider(
        watched, monkeypatch, remembering):
    """A copy leaves the source in the watched folder. The rule's own memory
    of having done it is gone after a restart; the store's is not."""
    from app.core.cache import provider_cache
    real_match = main._match_files_impl
    library = watched.parent / "library"
    library.mkdir()
    stub_match(monkeypatch, metadata=KNOWN,
               destination=lambda f: str(library / "Show - S01E01 - Pilot.mkv"))
    media = video(watched, "Show.S01E01.mkv")
    settle(rule(watched, action="copy", output_dir=str(library)))
    assert str(media) in remembering.load()

    # Restart: no watch state, nothing cached, and a provider that is down.
    main._watch_state.clear()
    provider_cache.clear()
    asked = []

    class Down:
        enabled = True

        def __getattr__(self, name):
            async def refuse(*args, **kwargs):
                asked.append(name)
                raise ConnectionError("offline")
            return refuse

    for provider in ("tmdb", "omdb", "tvmaze"):
        monkeypatch.setattr(main, provider, Down())
    matched = []

    async def recorded(req, progress=None, **more):
        data = await real_match(req, progress=progress, **more)
        matched.extend(data["results"])
        return data

    monkeypatch.setattr(main, "_match_files_impl", recorded)
    settle(rule(watched, action="copy", output_dir=str(library), template="{n} - {s00e00} - {t}"))

    assert asked == []
    assert [bool(row.get("reused")) for row in matched] == [True]
