"""Remembered matches — the F2 seam.

The watch-folder log has always promised "match it once manually, then rename
stays automatic". Nothing persisted the pick, so the next cycle asked again,
forever. These tests pin the memory that makes the promise true, and the two
rules that keep it from becoming a liability: only an EXPLICIT pick is
remembered (never an auto-match, never an alias re-saving itself), and a
malformed store degrades to "no aliases" rather than breaking a match.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.aliases import (   # noqa: E402
    MAX_ALIASES, alias_key, aliases_file, context_key, forget_alias, load_aliases,
    lookup_alias, save_alias,
)
from app.core.cache import provider_cache   # noqa: E402
import app.main as main                     # noqa: E402
from tests.test_match_overrides import (     # noqa: E402
    StubOMDb, StubTMDb, episode_file, movie_file,
)

SERIES_ALIAS = {"media": "series", "datasource": "tmdb", "id": 1396,
                "name": "Breaking Bad", "year": 2008}
MOVIE_ALIAS = {"media": "movie", "datasource": "omdb", "id": "tt1375666",
               "name": "Inception", "year": 2010}

# The context episode_file() produces: a series, no year in the filename.
BB_KEY = context_key("Breaking Bad", "series", None)


def remember(name="Breaking Bad", entry=SERIES_ALIAS, media="series", year=None):
    return save_alias(name, media, year, entry)


def write_legacy(key, entry):
    """A pre-FIX-011 store: keyed on the title alone."""
    aliases_file().parent.mkdir(parents=True, exist_ok=True)
    aliases_file().write_text(json.dumps({key: entry}), encoding="utf-8")


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch, tmp_path):
    """config._config_dir() reads CINESORT_DATA_DIR on every call, so this
    redirects aliases.json into tmp for the duration of one test — the suite
    must never write into the developer's ~/.config/cinesort."""
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    provider_cache.clear()
    monkeypatch.setattr(main, "tmdb", StubTMDb())
    monkeypatch.setattr(main, "omdb", StubOMDb())
    yield
    provider_cache.clear()


def run_match(**kwargs):
    return asyncio.run(main._match_files_impl(main.MatchRequest(**kwargs), progress={}))


# ── storage ───────────────────────────────────────────────────────────────

def test_save_and_load_round_trip(tmp_path):
    remember()
    stored = load_aliases()

    assert list(stored) == [BB_KEY] == ["v2:series:-:breakingbad"]
    assert stored[BB_KEY]["id"] == 1396
    assert stored[BB_KEY]["saved"]          # stamped on save
    assert aliases_file().parent == tmp_path / "config"


def test_the_key_survives_punctuation_case_and_accents():
    """A pick made on "Marvel's Daredevil" must be found by the same title
    however the next file spells it."""
    remember("Marvel's Daredevil", {**SERIES_ALIAS, "name": "Daredevil"})
    for spelling in ["marvels   daredevil", "MARVELS DAREDEVIL", "Marvel.s-Daredevil"]:
        assert context_key(spelling, "series", None) in load_aliases(), spelling


@pytest.mark.parametrize("entry", [
    {"media": "movie", "datasource": "tvmaze", "id": 1, "name": "X"},   # films aren't on TVmaze
    {"media": "podcast", "datasource": "tmdb", "id": 1, "name": "X"},
    {"media": "series", "datasource": "tmdb", "id": 1, "name": "   "},
    {"media": "series", "datasource": "tmdb", "id": "", "name": "X"},
    "not a dict",
])
def test_unusable_entries_are_refused(entry):
    assert save_alias("Whatever", "series", None, entry) is None
    assert load_aliases() == {}


def test_a_malformed_store_degrades_to_no_aliases():
    aliases_file().parent.mkdir(parents=True, exist_ok=True)
    aliases_file().write_text("{ this is not json", encoding="utf-8")
    assert load_aliases() == {}


def test_the_store_is_capped():
    for i in range(MAX_ALIASES + 5):
        remember(f"Show {i}", {**SERIES_ALIAS, "id": i})
    stored = load_aliases()
    assert len(stored) == MAX_ALIASES
    assert context_key("Show 0", "series", None) not in stored          # oldest dropped
    assert context_key(f"Show {MAX_ALIASES + 4}", "series", None) in stored


def test_forget_removes_one_entry():
    remember()
    assert forget_alias(BB_KEY) is True
    assert load_aliases() == {}
    assert forget_alias(BB_KEY) is False


def test_forget_still_removes_a_legacy_title_key():
    write_legacy("breakingbad", SERIES_ALIAS)
    assert forget_alias("Breaking Bad") is True      # un-normalized, as before
    assert load_aliases() == {}


# ── the pipeline ──────────────────────────────────────────────────────────

def test_an_explicit_pick_is_remembered():
    run_match(files=[episode_file()], datasource="tmdb",
              selected_show_id=1396, selected_show_name="Breaking Bad")
    stored = load_aliases()
    assert stored[BB_KEY]["id"] == 1396
    assert stored[BB_KEY]["name"] == "Breaking Bad"
    assert stored[BB_KEY]["datasource"] == "tmdb"


def test_a_remembered_show_matches_without_being_asked_again():
    """The headline: no selected_show_id in the request, yet the match resolves
    to the remembered record and is flagged as a deliberate choice."""
    remember()
    data = run_match(files=[episode_file()], datasource="tmdb")

    assert not data.get("needs_selection")
    result = data["results"][0]
    assert result["matched"] is True
    assert result["pinned"] is True
    assert result["new_name"] == "Breaking Bad - S01E01 - Pilot.mkv"


def test_forgetting_restores_the_prompt():
    remember()
    assert run_match(files=[episode_file()], datasource="tmdb")["results"][0]["pinned"] is True

    forget_alias(BB_KEY)
    after = run_match(files=[episode_file()], datasource="tmdb")
    row = after["results"][0] if after.get("results") else None
    if row is not None:
        assert row.get("pinned") is not True


def test_an_auto_match_is_never_remembered():
    """Only a pick the user actually made becomes an alias — otherwise a wrong
    guess would teach itself and never be re-examined."""
    run_match(files=[movie_file(clean_name="xzqvw", year=1955)], datasource="tmdb")
    assert load_aliases() == {}


def test_an_alias_hit_does_not_rewrite_itself():
    remember()
    before = load_aliases()[BB_KEY]["saved"]
    run_match(files=[episode_file()], datasource="tmdb")
    assert load_aliases()[BB_KEY]["saved"] == before


def test_a_live_pick_outranks_a_remembered_one():
    remember(entry={**SERIES_ALIAS, "id": 999, "name": "Wrong Show"})
    data = run_match(files=[episode_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad")

    assert data["results"][0]["new_name"] == "Breaking Bad - S01E01 - Pilot.mkv"
    assert load_aliases()[BB_KEY]["id"] == 1396   # and it replaces the old one


def test_a_movie_alias_routes_a_series_detected_file(tmp_path):
    """The F16 rule applied to memory: a remembered pick outranks detection,
    because it IS a pick — just an older one. It is keyed by the type
    DETECTED for the files the user answered for, so this recovery keeps
    working for exactly those files (and, below, for nothing else)."""
    remember(entry=MOVIE_ALIAS, media="series")
    data = run_match(files=[episode_file()], datasource="tmdb")
    result = data["results"][0]

    assert result["matched"] is True
    assert "Inception" in result["new_name"]


def test_remembering_a_pick_releases_files_a_watch_rule_was_holding():
    """A long-running server keeps held files in the watch rule's in-memory
    done-set, so without this the very next cycle would skip the show the user
    just taught it — the promise would be true only after a restart."""
    main._watch_state["/some/watched/folder"] = {"sizes": {}, "done": {"/some/watched/folder/x.mkv"}}

    run_match(files=[episode_file()], datasource="tmdb",
              selected_show_id=1396, selected_show_name="Breaking Bad")

    assert main._watch_state == {}


def test_an_ordinary_match_leaves_watch_state_alone():
    """Clearing on every match would make the settle check useless — a
    half-copied download would look new on every single cycle."""
    state = {"sizes": {"/x": 1}, "done": {"/x"}}
    main._watch_state["/some/watched/folder"] = state

    run_match(files=[episode_file()], datasource="tmdb")

    assert main._watch_state["/some/watched/folder"] is state


# ── FIX-011: an answer applies to the files it was given for ─────────────

def test_a_pick_for_one_year_is_not_applied_to_another():
    """R13: a file dated 1955 inherited a pick made for the 2010 film."""
    remember("Alpha", MOVIE_ALIAS, media="movie", year=2010)

    entry, exact = lookup_alias("Alpha", "movie", 1955)

    assert entry is None and exact is False


def test_a_film_alias_does_not_apply_to_a_series_of_the_same_name():
    remember("Alpha", MOVIE_ALIAS, media="movie", year=None)

    assert lookup_alias("Alpha", "series", None) == (None, False)


def test_a_context_alias_is_exact_consent():
    remember("Alpha", MOVIE_ALIAS, media="movie", year=2010)

    entry, exact = lookup_alias("Alpha", "movie", 2010)

    assert entry["id"] == "tt1375666" and exact is True


@pytest.mark.parametrize("detected_media, detected_year", [
    ("series", None),      # a legacy MOVIE alias must not route an episode
    ("movie", 1955),       # its year disagrees with the file's
])
def test_a_conflicting_legacy_alias_is_ignored(detected_media, detected_year):
    write_legacy("alpha", MOVIE_ALIAS)

    assert lookup_alias("Alpha", detected_media, detected_year) == (None, False)


def test_a_non_conflicting_legacy_alias_is_used_but_not_as_consent():
    """Existing unambiguous choices stay available — but a key that once meant
    'this title' cannot vouch for contexts nobody was asked about, so the
    result is not pinned and the confidence gate still reviews it."""
    write_legacy("breakingbad", SERIES_ALIAS)

    entry, exact = lookup_alias("Breaking Bad", "series", None)
    assert entry["id"] == 1396 and exact is False

    result = run_match(files=[episode_file()], datasource="tmdb")["results"][0]
    assert result["matched"] is True
    assert result["pinned"] is False


def test_a_legacy_alias_is_never_rewritten_or_expanded():
    write_legacy("breakingbad", SERIES_ALIAS)
    before = aliases_file().read_text(encoding="utf-8")

    run_match(files=[episode_file()], datasource="tmdb")

    assert aliases_file().read_text(encoding="utf-8") == before


def test_a_new_pick_is_stored_beside_a_legacy_entry_not_over_it():
    write_legacy("breakingbad", SERIES_ALIAS)
    run_match(files=[episode_file()], datasource="tmdb",
              selected_show_id=1396, selected_show_name="Breaking Bad")

    stored = load_aliases()
    assert set(stored) == {"breakingbad", BB_KEY}
