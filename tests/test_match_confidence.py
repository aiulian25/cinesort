"""Confidence: which show a file is, versus where in the show it sits — FIX-012.

Every show has an S01E01. Exact episode coordinates used to set the score to
1.0 on their own, so an unrelated show returned by a broad search was declared
certain, renamed by watch folders, and explained by a breakdown that added up
to something else. These pin the rule that replaced it: the headline is the
lower of title identity and all the evidence, and the numbers shown are the
numbers used.
"""

import asyncio
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.cache import provider_cache               # noqa: E402
from app.core.matcher import IDENTITY_METRICS, cascade_breakdown   # noqa: E402
import app.main as main                                 # noqa: E402
from tests.test_match_overrides import StubOMDb, StubTMDb, StubTMDbEpisode   # noqa: E402

UNRELATED_SHOW_ID = 77


class SearchResult:
    def __init__(self, title, year, original_title=""):
        self.id = UNRELATED_SHOW_ID
        self.title, self.year, self.original_title = title, year, original_title
        self.poster_url_small, self.overview, self.vote_average = None, "", 0


class OneShowTMDb(StubTMDb):
    """A TV search that answers every query with one show — the shape of a
    broad search whose single result is accepted without a question."""

    def __init__(self, title, year, original_title="", answers=lambda query: True):
        self.result = SearchResult(title, year, original_title)
        self.answers = answers

    async def search_tv(self, query, year=None):
        return [self.result] if self.answers(query) else []

    async def get_tv_season(self, tv_id, season):
        episode = StubTMDbEpisode(1, 1, "Pilot")
        episode.air_date = "2020-03-01"
        return [episode]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    provider_cache.clear()
    monkeypatch.setattr(main, "omdb", StubOMDb())
    yield
    provider_cache.clear()


def match_one(monkeypatch, provider, **file_fields):
    monkeypatch.setattr(main, "tmdb", provider)
    f = {"path": "/media/tv/x.mkv", "filename": "x.mkv", "media_type": "series",
         "season": 1, "episode": 1, "year": None, **file_fields}
    request = main.MatchRequest(files=[f], datasource="tmdb")
    return asyncio.run(main._match_files_impl(request, progress={}))["results"][0]


def weighted(components):
    total = sum(c["weight"] for c in components)
    return max(0.0, min(1.0, sum(c["value"] * c["weight"] for c in components) / total))


def reconstructed(result):
    """The headline, recomputed from nothing but what the UI is shown."""
    components = result["score_detail"]
    identity = weighted([c for c in components if c["group"] == "identity"])
    return round(min(identity, weighted(components)), 3)


# ── the reported failure ──────────────────────────────────────────────────

def test_an_unrelated_show_is_not_made_certain_by_its_s01e01(monkeypatch):
    """R18, through the real pipeline."""
    result = match_one(monkeypatch, OneShowTMDb("Unrelated Show", 2020),
                       clean_name="FreshUniqueTitle", year=1955)

    assert result["matched"] is True and result["pinned"] is False
    assert result["score"] < main.DEFAULT_LOW_CONFIDENCE
    sxe = next(c for c in result["score_detail"] if c["metric"] == "sxe")
    assert sxe["value"] == 1.0          # the coordinate really did match
    assert result["score_basis"]["identity"] == result["score"]


def test_a_one_word_fallback_query_cannot_vouch_for_its_result(monkeypatch):
    """_query_variants trims to a single word; the result is still compared
    with the WHOLE name from the file."""
    provider = OneShowTMDb("Fresh", 2019, answers=lambda query: query == "Fresh")
    result = match_one(monkeypatch, provider, clean_name="Fresh Unique Title Extra")

    assert result["matched"] is True
    assert result["score"] < main.DEFAULT_REVIEW_CONFIDENCE


@pytest.mark.parametrize("coordinates", [
    {"absolute": 1, "season": None, "episode": None},
    {"date": "2020-03-01", "season": None, "episode": None},
    {"date": "2020-03-02", "season": None, "episode": None},
])
def test_no_episode_route_has_a_fixed_score(monkeypatch, coordinates):
    """Absolute and air-date hits had their own constants (0.9, 0.95, 0.9)."""
    result = match_one(monkeypatch, OneShowTMDb("Unrelated Show", 2020),
                       clean_name="FreshUniqueTitle", **coordinates)

    assert result["matched"] is True
    assert result["score"] < main.DEFAULT_LOW_CONFIDENCE


# ── what must stay strong ─────────────────────────────────────────────────

def test_the_right_show_and_episode_is_still_certain(monkeypatch):
    result = match_one(monkeypatch, OneShowTMDb("Breaking Bad", 2008),
                       clean_name="Breaking Bad")
    assert result["score"] == 1.0


def test_a_conflicting_year_lowers_automatic_trust(monkeypatch):
    agreeing = match_one(monkeypatch, OneShowTMDb("Breaking Bad", 2008),
                         clean_name="Breaking Bad", year=2008)
    provider_cache.clear()
    conflicting = match_one(monkeypatch, OneShowTMDb("Breaking Bad", 2008),
                            clean_name="Breaking Bad", year=1955)

    assert conflicting["score"] < agreeing["score"] == 1.0


def test_a_localized_filename_is_identified_by_the_original_title(monkeypatch):
    result = match_one(monkeypatch,
                       OneShowTMDb("Money Heist", 2017, original_title="La Casa de Papel"),
                       clean_name="La Casa de Papel")

    assert result["score"] == 1.0
    assert result["score_basis"]["compared_name"] == "La Casa de Papel"
    assert result["new_name"].startswith("Money Heist")   # named by the display title


def test_a_movie_original_title_is_scored_by_the_same_calculation():
    """The boost used to be added after the breakdown was built, so the
    breakdown could not explain the score."""
    out = cascade_breakdown("Le Fabuleux Destin", None, None, None, 2001,
                            "Amelie", meta_year=2001,
                            meta_original_name="Le Fabuleux Destin")

    assert out["score"] == 1.0 and out["compared_name"] == "Le Fabuleux Destin"
    assert out["score"] == reconstructed({"score_detail": out["components"]})


# ── the explanation is the calculation ───────────────────────────────────

@pytest.mark.parametrize("clean_name, year, show, show_year", [
    ("FreshUniqueTitle", 1955, "Unrelated Show", 2020),
    ("Breaking Bad", None, "Breaking Bad", 2008),
    ("Breaking Bad", 1955, "Breaking Bad", 2008),
    ("Marvels Daredevil", 2015, "Daredevil", 2015),
])
def test_the_breakdown_reconstructs_the_headline(monkeypatch, clean_name, year, show, show_year):
    result = match_one(monkeypatch, OneShowTMDb(show, show_year),
                       clean_name=clean_name, year=year)

    assert result["score"] == reconstructed(result)
    assert {c["group"] for c in result["score_detail"]} == {"identity", "position"}
    assert all((c["group"] == "identity") == (c["metric"] in IDENTITY_METRICS)
               for c in result["score_detail"])


def test_a_pinned_show_keeps_its_honest_score(monkeypatch):
    """Consent is the pinned flag, not a number: the pick stays selected, the
    score still says the filename resembles nothing."""
    monkeypatch.setattr(main, "tmdb", StubTMDb())
    f = {"path": "/media/tv/x.mkv", "filename": "x.mkv", "media_type": "series",
         "clean_name": "xzqvw", "season": 1, "episode": 1, "year": None}
    request = main.MatchRequest(files=[f], datasource="tmdb",
                                selected_show_id=1396, selected_show_name="Breaking Bad")
    result = asyncio.run(main._match_files_impl(request, progress={}))["results"][0]

    assert result["matched"] is True and result["pinned"] is True
    assert result["score"] < main.DEFAULT_LOW_CONFIDENCE
    assert result["score"] == reconstructed(result)


@pytest.mark.parametrize("meta_name, meta_year, file_year", [
    (None, None, None),
    ("", "not-a-year", 2010),
    ("Show", None, "junk"),
])
def test_missing_fields_stay_in_range(meta_name, meta_year, file_year):
    out = cascade_breakdown("Show", None, None, None, file_year, meta_name,
                            meta_year=meta_year, meta_original_name=None)

    for value in (out["score"], out["identity"], out["evidence"]):
        assert not math.isnan(value) and 0.0 <= value <= 1.0


# ── CS-002: a suggestion is not a decision ────────────────────────────────
#
# `matched` says a name was found and `score` how alike the names are. Neither
# says "rename this unattended", so every consumer answered that for itself.
# These pin the one shared answer: a decision, its reasons, and the gate.

from app.core import decision                           # noqa: E402

FLOOR = main.DEFAULT_REVIEW_CONFIDENCE


def proposal(**fields):
    return {"matched": True, "new_path": "/library/x.mkv", "score": 1.0, **fields}


@pytest.mark.parametrize("result, expected, codes", [
    (proposal(), decision.CONFIRMED, []),
    (proposal(score=0.5), decision.REVIEW, [decision.BELOW_FLOOR]),
    (proposal(score=0.1, pinned=True), decision.CONFIRMED, []),
    (proposal(needs_review=True), decision.REVIEW, [decision.NEEDS_REVIEW]),
    ({"matched": False}, decision.UNMATCHED, [decision.NO_CANDIDATE]),
    ({"matched": False, "reason_codes": [decision.COMPETING_CANDIDATES]},
     decision.REVIEW, [decision.COMPETING_CANDIDATES]),
    ({"matched": False, "reason_codes": [decision.PROVIDER_FAILED]},
     decision.UNMATCHED, [decision.PROVIDER_FAILED]),
    ({"matched": False, "reason_codes": [decision.CANCELLED]},
     decision.UNMATCHED, [decision.CANCELLED]),
    (proposal(new_path=None), decision.UNMATCHED, [decision.NO_CANDIDATE]),
])
def test_every_result_gets_one_decision_and_its_reasons(result, expected, codes):
    assert decision.decide(result, FLOOR) == {"decision": expected, "reason_codes": codes}


def test_reason_codes_are_a_fixed_bounded_vocabulary():
    noisy = proposal(reason_codes=["made_up", decision.NEEDS_REVIEW] * 10)

    decided = decision.decide(noisy, FLOOR)

    assert decided["reason_codes"] == [decision.NEEDS_REVIEW]
    assert len(decided["reason_codes"]) <= decision.MAX_REASON_CODES


def decided(**fields):
    result = proposal(**fields)
    return {**result, **decision.decide(result, FLOOR)}


def test_a_confirmed_match_is_eligible_at_its_floor_and_not_above_it():
    assert decision.eligible(decided(score=0.7), FLOOR) is True
    assert decision.eligible(decided(score=0.7), 0.9) is False


def test_a_lower_floor_lifts_a_low_score_and_nothing_else():
    """--min-confidence is an opinion about scores. It is not allowed to be an
    opinion about a contradiction."""
    low = decided(score=0.5)
    conflict = {**proposal(), "decision": decision.REVIEW,
                "reason_codes": [decision.NEEDS_REVIEW]}

    assert decision.eligible(low, FLOOR) is False
    assert decision.eligible(low, 0.3) is True
    assert decision.eligible(conflict, 0.0) is False


def test_a_result_that_nobody_decided_is_not_eligible():
    """An older payload, or a producer that forgot: nothing has said it is safe."""
    assert decision.eligible(proposal(), 0.0) is False
    assert decision.eligible(None, 0.0) is False


def test_an_unmatched_row_is_never_eligible_whatever_it_claims():
    claimed = {"matched": False, "new_path": "/library/x.mkv", "score": 1.0,
               "decision": decision.CONFIRMED, "reason_codes": []}

    assert decision.eligible(claimed, 0.0) is False


def test_the_pipeline_marks_a_weak_suggestion_for_review(monkeypatch):
    result = match_one(monkeypatch, OneShowTMDb("Unrelated Show", 2020),
                       clean_name="FreshUniqueTitle", year=1955)

    assert result["matched"] is True
    assert result["decision"] == decision.REVIEW
    # 1955 against a 2020 show is a contradiction as well as a weak title.
    assert result["reason_codes"] == [decision.YEAR_CONFLICT, decision.BELOW_FLOOR]


def test_the_pipeline_confirms_an_ordinary_match(monkeypatch):
    result = match_one(monkeypatch, OneShowTMDb("Fresh Unique Title", 2020),
                       clean_name="Fresh Unique Title")

    assert (result["decision"], result["reason_codes"]) == (decision.CONFIRMED, [])


class DownTMDb(StubTMDb):
    async def search_tv(self, query, year=None):
        raise ConnectionError("no route to host")


def test_an_outage_is_told_apart_from_a_miss(monkeypatch):
    monkeypatch.setattr(main, "tvmaze", DownTMDb())
    monkeypatch.setattr(DownTMDb, "search_shows", DownTMDb.search_tv, raising=False)
    outage = match_one(monkeypatch, DownTMDb(), clean_name="Anything")
    provider_cache.clear()
    miss = match_one(monkeypatch, OneShowTMDb("x", 2020, answers=lambda query: False),
                     clean_name="Anything")

    assert outage["reason_codes"] == [decision.PROVIDER_FAILED]
    assert miss["reason_codes"] == [decision.NO_CANDIDATE]
    assert outage["decision"] == miss["decision"] == decision.UNMATCHED


class CountingTMDb(OneShowTMDb):
    searches = 0

    async def search_tv(self, query, year=None):
        type(self).searches += 1
        return await super().search_tv(query, year)


def video_and_subtitle(monkeypatch, provider):
    monkeypatch.setattr(main, "tmdb", provider)
    shared = {"media_type": "series", "season": 1, "episode": 1, "year": None,
              "clean_name": "Fresh Unique Title"}
    files = [{"path": "/media/tv/Fresh.S01E01.mkv", "filename": "Fresh.S01E01.mkv", **shared},
             {"path": "/media/tv/Fresh.S01E01.en.srt", "filename": "Fresh.S01E01.en.srt", **shared}]
    request = main.MatchRequest(files=files, datasource="tmdb")
    results = asyncio.run(main._match_files_impl(request, progress={}))["results"]
    return {Path(r["original"]).suffix: r for r in results}


def test_a_subtitle_is_held_with_its_video_and_not_retried_alone(monkeypatch):
    """The video found nothing. Its subtitle used to be sent round again as an
    orphan — a second search, and a rename that could leave the video behind."""
    monkeypatch.setattr(main, "tvmaze", OneShowTMDb("x", 2020, answers=lambda query: False))
    monkeypatch.setattr(OneShowTMDb, "search_shows",
                        lambda self, query: OneShowTMDb.search_tv(self, query), raising=False)
    CountingTMDb.searches = 0
    rows = video_and_subtitle(monkeypatch, CountingTMDb("x", 2020, answers=lambda query: False))
    searches_for_the_video = CountingTMDb.searches

    assert rows[".srt"]["matched"] is False
    assert rows[".srt"]["decision"] == rows[".mkv"]["decision"] == decision.UNMATCHED
    assert rows[".srt"]["reason_codes"][0] == decision.COMPANION_HELD

    provider_cache.clear()
    CountingTMDb.searches = 0
    monkeypatch.setattr(main, "tmdb", CountingTMDb("x", 2020, answers=lambda query: False))
    video_only = main.MatchRequest(files=[{
        "path": "/media/tv/Fresh.S01E01.mkv", "filename": "Fresh.S01E01.mkv",
        "media_type": "series", "season": 1, "episode": 1, "year": None,
        "clean_name": "Fresh Unique Title"}], datasource="tmdb")
    asyncio.run(main._match_files_impl(video_only, progress={}))
    assert searches_for_the_video == CountingTMDb.searches


def test_a_subtitle_takes_its_videos_review_decision(monkeypatch):
    rows = video_and_subtitle(monkeypatch, OneShowTMDb("Unrelated Show", 2020))

    assert rows[".mkv"]["decision"] == decision.REVIEW
    assert rows[".srt"]["decision"] == decision.REVIEW
    assert decision.COMPANION_HELD in rows[".srt"]["reason_codes"]
    assert decision.eligible(rows[".srt"], 0.0) is False


def test_a_confirmed_video_takes_its_subtitle_with_it(monkeypatch):
    rows = video_and_subtitle(monkeypatch, OneShowTMDb("Fresh Unique Title", 2020))

    assert rows[".mkv"]["decision"] == rows[".srt"]["decision"] == decision.CONFIRMED
    assert decision.eligible(rows[".srt"], FLOOR) is True


# ── CS-003: no credit for the right number in the wrong season ───────────

from app.core.matcher import season_episode_match       # noqa: E402


@pytest.mark.parametrize("file_pair, episode, expected", [
    ((2, 7), (2, 7), 1.0),
    ((2, 7), (1, 7), -1.0),     # was +0.5: "same number, another season"
    ((2, 7), (2, 6), -1.0),
    ((2, 7), (1, 1), -1.0),
])
def test_an_explicit_pair_agrees_exactly_or_counts_against(file_pair, episode, expected):
    assert season_episode_match(*file_pair, *episode) == expected


def test_a_bare_episode_number_keeps_its_partial_credit():
    """No season was claimed, so none was contradicted."""
    assert season_episode_match(None, 7, 1, 7) == 0.8
    assert season_episode_match(None, 7, 1, 6) == -0.5


def test_an_explicit_position_the_show_lacks_is_unmatched_not_a_low_score(monkeypatch):
    """OneShowTMDb has exactly S01E01. S02E01 used to come back matched to it."""
    result = match_one(monkeypatch, OneShowTMDb("Fresh Unique Title", 2020),
                       clean_name="Fresh Unique Title", season=2, episode=1)

    assert result["matched"] is False
    assert result["new_path"] is None
    assert (result["decision"], result["reason_codes"]) == (
        decision.UNMATCHED, [decision.EPISODE_MISSING])


# ── CS-005: which years may be compared, and what a difference means ──────

from app.core.matcher import years_conflict             # noqa: E402


@pytest.mark.parametrize("file_year, record_year, conflict", [
    (1995, 1995, False), (1995, 1996, False), (1995, 1994, False),
    (1995, 1997, True), (1995, 1986, True),
    (None, 1986, False), (1995, None, False), ("1995", "1986", True),
    ("soon", 1986, False),
])
def test_two_known_years_more_than_one_apart_name_different_releases(
        file_year, record_year, conflict):
    assert years_conflict(file_year, record_year) is conflict


@pytest.mark.parametrize("filename, year, date, expected", [
    ("Show.2019.S05E01.mkv", 2019, None, 2019),        # before the marker: the show's
    ("Show (2005) - 1x03.mkv", 2005, None, 2005),
    ("S05E01.mkv", 2005, None, 2005),                  # not in the name: the folder's
    ("Show.S05E01.2019.1080p.mkv", 2019, None, None),  # after the marker: the episode's
    ("Show.2024.05.01.mkv", 2024, "2024-05-01", None), # a broadcast date
    ("Show - 12 (2019).mkv", 2019, None, None),        # no marker to place it by
    ("Show.S01E01.mkv", None, None, None),
])
def test_only_a_year_that_names_the_show_is_its_premiere_year(filename, year, date, expected):
    assert main._premiere_year({"filename": filename, "year": year, "date": date}) == expected


def series_result(monkeypatch, show_year, filename, **fields):
    return match_one(monkeypatch, OneShowTMDb("Fresh Unique Title", show_year),
                     clean_name="Fresh Unique Title", filename=filename,
                     path=f"/media/tv/{filename}", **fields)


def test_a_show_named_with_another_premiere_year_is_held(monkeypatch):
    result = series_result(monkeypatch, 2005, "Fresh.Unique.Title.2019.S01E01.mkv", year=2019)

    assert result["matched"] is True
    assert result["reason_codes"] == [decision.YEAR_CONFLICT]
    assert result["reason"] == "The file says 2019; 'Fresh Unique Title' first aired in 2005."


def test_a_later_seasons_release_year_is_not_set_against_the_premiere(monkeypatch):
    """S01E01 released on disc in 2019, of a show that began in 2005."""
    result = series_result(monkeypatch, 2005, "Fresh.Unique.Title.S01E01.2019.BluRay.mkv",
                           year=2019)

    assert (result["decision"], result["reason_codes"]) == (decision.CONFIRMED, [])
    assert not [c for c in result["score_detail"] if c["metric"] == "year"]


def test_a_broadcast_date_is_not_set_against_the_premiere(monkeypatch):
    result = series_result(monkeypatch, 2005, "Fresh.Unique.Title.2020.03.01.mkv",
                           year=2020, date="2020-03-01", season=None, episode=None)

    assert (result["decision"], result["reason_codes"]) == (decision.CONFIRMED, [])


class Listed:
    def __init__(self, title, year):
        self.title, self.year = title, year


def test_a_unique_year_hit_has_to_be_the_title_that_was_asked_for():
    related = [Listed("Orbit", 1999), Listed("Orbit", 2000)]
    unrelated = [Listed("Orbit", 1999), Listed("Orbital Mechanics for Beginners", 2000)]

    assert main._disambiguate_by_year(related, 2000, "Orbit") == [related[1]]
    assert main._disambiguate_by_year(unrelated, 2000, "Orbit") == unrelated


# ── CS-010: the kept evidence travels with a file and changes no decision ──

OFFICE_PATH = "/media/tv/The.Office.US.S01E02.Diversity.Day.720p.HDTV.x264-LOL.mkv"


def test_a_path_only_request_is_completed_with_the_episode_title():
    entry = main._complete_file_entries([{"path": OFFICE_PATH}])[0]

    assert entry["clean_name"] == "The Office US"
    assert entry["episode_title"] == "Diversity Day"
    assert entry["year_source"] is None


def test_what_a_caller_sent_is_kept_over_what_detection_would_say():
    entry = main._complete_file_entries([{"path": OFFICE_PATH, "episode_title": "My Title"}])[0]

    assert entry["episode_title"] == "My Title"


def test_the_episode_title_is_not_part_of_the_group_or_the_search():
    with_title = main._file_entry(Path(OFFICE_PATH))
    without = main._file_entry(Path("/media/tv/The.Office.US.S01E03.720p.HDTV.x264-LOL.mkv"))

    assert main._group_key(with_title) == main._group_key(without) == (
        "The Office US", "series", None, None)


def test_an_entry_from_before_these_fields_matches_exactly_as_before(monkeypatch):
    """No episode_title, year_source or title_candidates at all."""
    result = match_one(monkeypatch, OneShowTMDb("Fresh Unique Title", 2020),
                       clean_name="Fresh Unique Title")

    assert (result["decision"], result["score"]) == (decision.CONFIRMED, 1.0)


# ── CS-013: search variants and the choice between results ────────────────
#
# tests/fixtures/matching/ranking_examples.json holds two sets of examples:
# the one the query budget and the minimum gap were chosen on, and a separate
# one they are checked against. `evaluate` runs a set through the real
# matcher with a catalogue-driven provider and counts what happened.

import json                                             # noqa: E402

from app.api.tmdb import TMDbEpisode, TMDbResult        # noqa: E402

RANKING = json.loads((Path(__file__).parent / "fixtures" / "matching" / "ranking_examples.json")
                     .read_text(encoding="utf-8"))
ASK = "ask"


def _words(text):
    return set(normalize_title(text).split())


def normalize_title(text):
    from app.core.matcher import normalize
    return normalize(text or "")


class CatalogueTMDb:
    """Searches a list of entries the way the corpus provider does — every
    query word in a title, an exact year when one is given — plus the entries
    a fuzzy provider would return for a query (`also_matches`)."""

    enabled = True

    def __init__(self, entries):
        self.entries = entries
        self.requests = 0

    def _search(self, query, year, media):
        self.requests += 1
        found = []
        for entry in self.entries:
            titles = [entry["title"], entry.get("original_title") or ""]
            by_words = any(_words(query) and _words(query) <= _words(title) for title in titles)
            by_fuzz = normalize_title(query) in [normalize_title(q) for q in entry.get("also_matches", [])]
            if (by_words or by_fuzz) and year in (None, entry["year"]):
                found.append(TMDbResult(id=entry["id"], title=entry["title"], year=entry["year"],
                                        media_type=media,
                                        original_title=entry.get("original_title", "")))
        return found

    async def search_movie(self, query, year=None):
        return self._search(query, year, "movie")

    async def search_tv(self, query, year=None):
        return self._search(query, year, "tv")

    async def get_tv_details(self, tv_id):
        self.requests += 1
        entry = next(e for e in self.entries if e["id"] == tv_id)
        return {"name": entry["title"], "first_air_date": f"{entry['year']}-01-01",
                "seasons": [{"season_number": 1}], "external_ids": {"imdb_id": None}}

    async def get_tv_season(self, tv_id, season):
        self.requests += 1
        return [TMDbEpisode(season=1, episode=1, title="Pilot")]

    async def get_tv_external_ids(self, tv_id):
        self.requests += 1
        return {}

    async def get_movie_details(self, movie_id):
        self.requests += 1
        return {"id": movie_id, "imdb_id": None, "belongs_to_collection": None}


class NothingElse:
    """The other providers, switched off so the examples exercise one path."""

    enabled = False

    async def search_shows(self, query):
        return []

    async def search_movie(self, query, year=None):
        return []


def example_file(example):
    series = example["media"] == "series"
    name = example["name"].replace(" ", ".")
    filename = f"{name}.S01E01.mkv" if series else f"{name}.mkv"
    return {"path": f"/media/{filename}", "filename": filename,
            "media_type": example["media"], "clean_name": example["name"],
            "year": example["year"], "season": 1 if series else None,
            "episode": 1 if series else None}


def outcome_of(example, monkeypatch, reverse=False):
    """What the matcher did with one example: the id it chose automatically,
    "ask" when it prompted, or None — and how many requests it made."""
    entries = list(reversed(example["catalogue"])) if reverse else example["catalogue"]
    provider = CatalogueTMDb(entries)
    monkeypatch.setattr(main, "tmdb", provider)
    monkeypatch.setattr(main, "tvmaze", NothingElse())
    monkeypatch.setattr(main, "omdb", NothingElse())
    provider_cache.clear()
    request = main.MatchRequest(files=[example_file(example)], datasource="tmdb")
    answer = asyncio.run(main._match_files_impl(request, progress={}))
    result = answer["results"][0]
    if answer.get("selections"):
        return ASK, provider.requests
    if result.get("decision") == decision.CONFIRMED:
        return (result["metadata"] or {}).get("tmdbid"), provider.requests
    return None, provider.requests


def evaluate(examples, monkeypatch, reverse=False):
    """Counts over a set: right automatic answers, wrong automatic answers,
    prompts (asked for and not), answers that should have been automatic and
    were not, and requests."""
    totals = {"automatic_correct": 0, "mistakes": 0, "prompts": 0, "needless_prompts": 0,
              "missed": 0, "requests": 0}
    for example in examples:
        chosen, requests = outcome_of(example, monkeypatch, reverse)
        expected = example["expect"]
        totals["requests"] += requests
        if chosen == ASK:
            totals["prompts"] += 1
            totals["needless_prompts"] += expected != ASK
        elif chosen is not None:
            totals["automatic_correct" if chosen == expected else "mistakes"] += 1
        elif expected not in (None, ASK):
            totals["missed"] += 1
    return totals


# The figures `evaluate` gives for the code before CS-013, recorded when the
# change was made (same examples, same provider):
#
#                  right  wrong  prompts  needless  missed  requests
#   development      5      1       4        2        1        21     before
#                    7      0       2        0        0        23     after
#   validation       4      2       1        0        1        20     before
#                    5      0       2        0        0        21     after
#
# "wrong" is an automatic answer that is not the expected one — a different
# record, or any record where the example expects a question or nothing.

@pytest.mark.parametrize("name, year, expected", [
    ("Glass Harbor", 2014, [("Glass Harbor", 2014), ("Glass Harbor", None), ("Glass", None)]),
    ("The Northern Run", None, [("The Northern Run", None), ("The Northern", None)]),   # never "The"
    ("A Simple Plan", None, [("A Simple Plan", None), ("A Simple", None)]),
    ("Iron Tide 3", None, [("Iron Tide 3", None)]),                    # a sequel number stays
    ("Stone Garden II", None, [("Stone Garden II", None)]),
    ("The Bureau UK", None, [("The Bureau UK", None)]),                # a region stays
    ("One Two Three Four Five Six", 2001,
     [("One Two Three Four Five Six", 2001), ("One Two Three Four Five Six", None),
      ("One Two Three Four Five", None), ("One Two Three Four", None)]),                # the budget
    ("", None, []),
])
def test_the_queries_tried_for_a_title(name, year, expected):
    assert main._query_variants(name, year) == expected
    assert len(main._query_variants(name, year)) <= main.MAX_QUERY_VARIANTS


@pytest.fixture
def ranking(monkeypatch, tmp_path):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    return monkeypatch


EXAMPLES = [pytest.param(example, id=f"{kind}:{example['id']}")
            for kind in ("development", "validation") for example in RANKING[kind]]


@pytest.mark.parametrize("example", EXAMPLES)
def test_an_example_gets_its_expected_outcome(ranking, example):
    chosen, _requests = outcome_of(example, ranking)

    assert chosen == example["expect"], example["why"]


@pytest.mark.parametrize("example", EXAMPLES)
def test_the_outcome_does_not_depend_on_the_order_results_are_listed_in(ranking, example):
    assert outcome_of(example, ranking, reverse=True)[0] == outcome_of(example, ranking)[0]


@pytest.mark.parametrize("kind", ["development", "validation"])
def test_no_set_has_a_wrong_automatic_answer_a_needless_prompt_or_a_miss(ranking, kind):
    totals = evaluate(RANKING[kind], ranking)

    assert (totals["mistakes"], totals["needless_prompts"], totals["missed"]) == (0, 0, 0)


def test_the_validation_set_was_not_tuned_to():
    """The two sets share no example and no title, so passing one is not
    passing the other by construction."""
    development = {(e["id"], e["name"]) for e in RANKING["development"]}
    validation = {(e["id"], e["name"]) for e in RANKING["validation"]}

    assert not {name for _id, name in development} & {name for _id, name in validation}
    assert not {i for i, _name in development} & {i for i, _name in validation}


def result_for(ranking, kind, example_id):
    example = next(e for e in RANKING[kind] if e["id"] == example_id)
    provider = CatalogueTMDb(example["catalogue"])
    ranking.setattr(main, "tmdb", provider)
    ranking.setattr(main, "tvmaze", NothingElse())
    ranking.setattr(main, "omdb", NothingElse())
    provider_cache.clear()
    request = main.MatchRequest(files=[example_file(example)], datasource="tmdb")
    return asyncio.run(main._match_files_impl(request, progress={}))


def test_an_automatic_choice_keeps_what_it_was_chosen_over(ranking):
    show = result_for(ranking, "development", "clear-winner-among-several")["results"][0]
    film = result_for(ranking, "validation", "clear-winner-film")["results"][0]

    assert show["runner_up"]["name"] == "In Orbit" and show["runner_up"]["closeness"] < 0.75
    assert film["runner_up"]["name"] in {"Amber Road Trip Diaries", "The Amber Road Back"}
    assert film["decision"] == decision.CONFIRMED


def test_a_single_result_has_no_runner_up(ranking):
    result = result_for(ranking, "validation", "stray-token-then-exact")["results"][0]

    assert result["matched"] is True and result["runner_up"] is None


def test_a_question_lists_its_candidates_best_first_with_how_well_each_fits(ranking):
    answer = result_for(ranking, "validation", "near-tie-series")
    candidates = answer["selections"][0]["candidates"]

    assert [c["name"] for c in candidates] == ["Northern Lights", "Northern Light"]
    assert candidates[0]["closeness"] == 1.0
    assert 0 < candidates[0]["closeness"] - candidates[1]["closeness"] < main.MIN_CHOICE_GAP
    assert answer["selections"][0]["total_candidates"] == 2 and answer["selections"][0]["source"] == "tmdb"


def test_a_same_title_from_the_same_year_does_not_win_on_its_year(ranking):
    result = result_for(ranking, "development", "unrelated-same-year")["results"][0]

    assert result["decision"] != decision.CONFIRMED
    year = next(c for c in result["score_detail"] if c["metric"] == "year")
    assert year["value"] == 1.0                      # the year really did agree


def test_a_localized_file_is_scored_against_the_title_it_resembles(ranking):
    result = result_for(ranking, "development", "localized-title")["results"][0]

    assert result["score_basis"]["compared_name"] == "Luces del Puerto"
    assert result["score"] == 1.0


# ── CS-014: episode titles as evidence ────────────────────────────────────
#
# Two shows called "The Office" with the same positions. Nothing in
# "The.Office.S01E02" says which one a file is from — its episode title does.

from app.api.tmdb import TMDbEpisode as Episode14       # noqa: E402

UK, US = 1, 2
OFFICE_EPISODES = {
    UK: {1: "Pilot", 2: "Work Experience", 3: "The Quiz"},
    US: {1: "Pilot", 2: "Diversity Day", 3: "Health Care"},
}


class TwoOffices:
    """Both shows for any search; their seasons counted as they are fetched."""

    enabled = True

    def __init__(self, titles=None, shows=((UK, 2001), (US, 2005))):
        self.titles = titles or OFFICE_EPISODES
        self.shows = shows
        self.season_calls = []

    async def search_tv(self, query, year=None):
        return [TMDbResult(id=show_id, title="The Office", year=show_year, media_type="tv")
                for show_id, show_year in self.shows]

    async def get_tv_details(self, tv_id):
        return {"name": "The Office", "first_air_date": f"{dict(self.shows)[tv_id]}-01-01",
                "seasons": [{"season_number": n} for n in (1, 2, 3)],
                "external_ids": {"imdb_id": None}}

    async def get_tv_season(self, tv_id, season):
        self.season_calls.append((tv_id, season))
        return [Episode14(season=season, episode=number, title=title or "")
                for number, title in self.titles.get(tv_id, {}).items()]

    async def get_tv_external_ids(self, tv_id):
        return {}


def office_file(episode, title, season=1, folder="The Office", encode="720p"):
    stem = f"The.Office.S{season:02d}E{episode:02d}" + (f".{title.replace(' ', '.')}" if title else "")
    filename = f"{stem}.{encode}.HDTV.x264-GRP.mkv"
    return {"path": f"/media/tv/{folder}/{filename}", "filename": filename,
            "media_type": "series", "clean_name": "The Office", "year": None,
            "season": season, "episode": episode, "episode_title": title or None}


def match_offices(monkeypatch, files, provider=None):
    provider = provider or TwoOffices()
    monkeypatch.setattr(main, "tmdb", provider)
    monkeypatch.setattr(main, "tvmaze", NothingElse())
    provider_cache.clear()
    answer = asyncio.run(main._match_files_impl(
        main.MatchRequest(files=files, datasource="tmdb"), progress={}))
    return answer, provider


def chosen_show(answer):
    """The show every row was matched to, or "ask" when the user was asked."""
    if answer.get("selections"):
        return ASK
    shows = {(r["metadata"] or {}).get("tmdbid") for r in answer["results"]}
    return shows.pop() if len(shows) == 1 else shows


@pytest.mark.parametrize("title, distinctive", [
    ("Diversity Day", True), ("Health Care", True), ("X-Ray", True),
    ("Pilot", False), ("pilot", False), ("Episode 3", False), ("Part 2", False), ("3", False),
    ("Finale", False), ("TBA", False), ("", False), (None, False), ("It", False),
])
def test_only_a_title_that_could_tell_episodes_apart_counts(title, distinctive):
    assert main._is_distinctive_title(title) is distinctive


def test_two_distinctive_titles_together_identify_the_right_show(monkeypatch):
    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care")]

    answer, provider = match_offices(monkeypatch, files)

    assert chosen_show(answer) == US
    for result in answer["results"]:
        assert result["pinned"] is False and result["decision"] == decision.CONFIRMED
        assert result["show_evidence"]["agreed"] == [
            {"position": "S01E02", "title": "Diversity Day"},
            {"position": "S01E03", "title": "Health Care"}]
        assert result["show_evidence"]["over"] == ["The Office"]
    # One season for each of the two candidates; the chosen show's own fetch
    # afterwards is served from the cache. One extra call for this group.
    assert sorted(provider.season_calls) == [(UK, 1), (US, 1)]


def test_pilot_alone_does_not_choose_between_them(monkeypatch):
    answer, provider = match_offices(monkeypatch, [office_file(1, "Pilot")])

    assert chosen_show(answer) == ASK
    assert provider.season_calls == []               # nothing distinctive to check


def test_one_distinctive_title_is_shown_as_evidence_but_does_not_decide(monkeypatch):
    answer, _provider = match_offices(monkeypatch, [office_file(2, "Diversity Day")])

    assert chosen_show(answer) == ASK
    by_id = {c["id"]: c for c in answer["selections"][0]["candidates"]}
    assert (by_id[US]["title_agreements"], by_id[US]["title_disagreements"]) == (1, 0)
    assert (by_id[UK]["title_agreements"], by_id[UK]["title_disagreements"]) == (0, 1)


def test_two_encodes_of_one_episode_are_one_piece_of_evidence(monkeypatch):
    files = [office_file(2, "Diversity Day", encode="720p"),
             office_file(2, "Diversity Day", encode="1080p")]

    assert chosen_show(match_offices(monkeypatch, files)[0]) == ASK


def test_titles_the_provider_does_not_have_are_not_disagreements(monkeypatch):
    """A catalogue with untranslated or missing episode titles."""
    untitled = {UK: {1: "", 2: "", 3: ""}, US: {1: "", 2: "", 3: ""}}
    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care")]

    answer, _provider = match_offices(monkeypatch, files, TwoOffices(untitled))

    assert chosen_show(answer) == ASK
    assert all((c["title_agreements"], c["title_disagreements"]) == (0, 0)
               for c in answer["selections"][0]["candidates"])


def test_files_of_both_shows_in_one_group_stay_a_question(monkeypatch):
    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care"),
             office_file(2, "Work Experience", folder="Other"), office_file(3, "The Quiz", folder="Other")]

    assert chosen_show(match_offices(monkeypatch, files)[0]) == ASK


def test_the_decision_does_not_depend_on_the_order_of_files_or_candidates(monkeypatch):
    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care"), office_file(1, "Pilot")]
    listed_backwards = TwoOffices(shows=((US, 2005), (UK, 2001)))

    forward = chosen_show(match_offices(monkeypatch, files)[0])
    shuffled = chosen_show(match_offices(monkeypatch, list(reversed(files)), listed_backwards)[0])

    assert forward == shuffled == US


def test_only_the_seasons_the_files_name_are_fetched_for_the_shortlist(monkeypatch):
    files = [office_file(2, "Diversity Day", season=3), office_file(3, "Health Care", season=3)]

    _answer, provider = match_offices(monkeypatch, files)

    assert sorted(provider.season_calls) == [(UK, 3), (US, 3)]


def test_a_file_only_a_whole_catalogue_could_place_triggers_no_title_check(monkeypatch):
    dated = dict(office_file(2, "Diversity Day"), season=None, episode=None, date="2005-03-29")

    answer, provider = match_offices(monkeypatch, [dated, office_file(3, "Health Care")])

    assert chosen_show(answer) == ASK and provider.season_calls == []


def test_no_more_than_three_lookalikes_have_their_seasons_fetched(monkeypatch):
    five = tuple((show_id, 2000 + show_id) for show_id in range(1, 6))
    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care")]

    _answer, provider = match_offices(monkeypatch, files, TwoOffices(shows=five))

    assert len({show_id for show_id, _season in provider.season_calls}) == main.MAX_VERIFIED_CANDIDATES


class OneOffice(TwoOffices):
    def __init__(self):
        super().__init__(shows=((US, 2005),))


def one_office(monkeypatch, *files):
    answer, _provider = match_offices(monkeypatch, list(files), OneOffice())
    return answer["results"]


def test_a_title_that_is_another_episodes_holds_the_file_and_keeps_its_number(monkeypatch):
    right, wrong = one_office(monkeypatch, office_file(2, "Diversity Day"),
                              office_file(2, "Health Care", folder="copy"))

    assert (right["decision"], right["title_evidence"]["agreement"]) == (decision.CONFIRMED, "agrees")
    assert wrong["matched"] is True and wrong["metadata"]["episode"] == 2     # not renumbered
    assert (wrong["decision"], wrong["reason_codes"]) == (
        decision.REVIEW, [decision.TITLE_POSITION_CONFLICT])
    assert wrong["title_evidence"]["points_to"] == [1, 3]
    assert wrong["reason"] == ("The file is numbered S01E02 ('Diversity Day') but its title "
                               "'Health Care' is S01E03's.")
    assert decision.eligible(wrong, 0.0) is False


@pytest.mark.parametrize("title, agreement", [
    ("Pilot", "not_comparable"),                 # generic: says nothing either way
    (None, "not_comparable"),
    ("Something Else Entirely", "differs"),      # names no other episode: a retitle, a translation
])
def test_a_title_that_names_no_other_episode_is_not_a_conflict(monkeypatch, title, agreement):
    result = one_office(monkeypatch, office_file(2, title))[0]

    assert result["title_evidence"]["agreement"] == agreement
    assert (result["decision"], result["reason_codes"]) == (decision.CONFIRMED, [])


def test_a_missing_episode_is_not_given_another_episodes_place_for_its_title(monkeypatch):
    """S01E09 does not exist. That its title is S01E03's does not make it S01E03."""
    result = one_office(monkeypatch, office_file(9, "Health Care"))[0]

    assert result["matched"] is False
    assert result["reason_codes"] == [decision.EPISODE_MISSING]


# ── A decision comes with its reason in words ────────────────────────────
#
# Every result has carried a decision and reason codes since CS-002. The
# sentence was missing in the one case nobody wrote one for: a match that
# was merely weak said `reason: None`, so the CLI and any API client had a
# code and the page had to word it. And `cinesort match` printed a held
# suggestion with the same tick as a match it would act on.

from app.core import decision as decisions   # noqa: E402


def test_every_reason_code_has_a_sentence():
    assert set(decisions.SENTENCES) == set(decisions.REASON_CODES)
    assert all(sentence.endswith(".") and len(sentence) > 15
               for sentence in decisions.SENTENCES.values())


def test_a_weak_match_says_how_weak_and_against_what():
    weak = {"matched": True, "new_path": "/x", "score": 0.375, "decision": decisions.REVIEW,
            "reason_codes": [decisions.BELOW_FLOOR], "reason": None}

    assert decisions.reason_for(weak, 0.6) == "Confidence 0.38 is below the review threshold 0.60."


def test_a_confirmed_match_has_no_reason_to_give():
    confirmed = {"matched": True, "score": 0.9, "decision": decisions.CONFIRMED, "reason_codes": []}

    assert decisions.reason_for(confirmed, 0.6) is None


def test_the_matchers_own_sentence_is_kept_and_a_weak_score_is_added_to_it():
    conflict = {"matched": True, "score": 0.9, "decision": decisions.REVIEW,
                "reason_codes": [decisions.YEAR_CONFLICT],
                "reason": "The file says 1995; 'Heat' is from 1986."}
    weak_too = {**conflict, "score": 0.4,
                "reason_codes": [decisions.YEAR_CONFLICT, decisions.BELOW_FLOOR]}

    assert decisions.reason_for(conflict, 0.6) == "The file says 1995; 'Heat' is from 1986."
    assert decisions.reason_for(weak_too, 0.6) == (
        "The file says 1995; 'Heat' is from 1986. "
        "Confidence 0.40 is below the review threshold 0.60.")


def test_codes_with_no_sentence_of_their_own_are_worded():
    assert decisions.explain([decisions.NEEDS_REVIEW, decisions.TRACK_CLAIMED_TWICE]) == (
        "The file could not be placed for certain. Another file was placed on the same track.")
    assert decisions.explain(["not a code"]) == ""


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("missing", ["failure", "empty", "untitled"])
def test_incomplete_rival_cannot_prove_a_unique_show(monkeypatch, reverse, missing):
    class Incomplete(TwoOffices):
        async def get_tv_season(self, tv_id, season):
            if tv_id == UK and season == 2:
                if missing == "failure":
                    raise ValueError("season unavailable")
                if missing == "empty":
                    return []
                return [Episode14(season=2, episode=3, title="")]
            return await super().get_tv_season(tv_id, season)

    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care", season=2)]
    # Ranking sorts by year. Reverse the actual comparison order as well.
    shows = ((US, 2001), (UK, 2005)) if reverse else ((UK, 2001), (US, 2005))
    answer, _ = match_offices(monkeypatch, files[::-1] if reverse else files,
                              Incomplete(shows=shows))
    assert chosen_show(answer) == ASK
    candidates = {c["id"]: c for c in answer["selections"][0]["candidates"]}
    assert candidates[US]["title_agreements"] == 2
    assert candidates[UK]["title_disagreements"] == 1
    assert candidates[UK]["incomplete_seasons"] == [2]
    if missing == "failure":
        assert answer["provider_failures"][0]["provider"] == "tmdb"
    assert all(not r["matched"] for r in answer["results"])


def test_an_unchecked_fourth_lookalike_keeps_the_prompt(monkeypatch):
    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care")]
    shows = ((UK, 2001), (US, 2005), (3, 2008), (4, 2010))
    titles = {**OFFICE_EPISODES, 3: OFFICE_EPISODES[UK], 4: OFFICE_EPISODES[US]}
    answer, provider = match_offices(monkeypatch, files, TwoOffices(titles, shows))
    assert chosen_show(answer) == ASK
    assert len(provider.season_calls) == main.MAX_VERIFIED_CANDIDATES


def test_tvmaze_comparison_failure_keeps_evidence(monkeypatch):
    class Maze:
        async def get_episodes(self, show_id):
            if show_id == UK:
                raise ValueError("unavailable")
            return await TwoOffices().get_tv_season(show_id, 1)

    monkeypatch.setattr(main, "tvmaze", Maze())
    provider_cache.clear()
    prompt = {"source": "tvmaze", "total_candidates": 2,
              "candidates": [{"id": i, "name": "The Office"} for i in (US, UK)]}
    files = [office_file(2, "Diversity Day"), office_file(3, "Health Care")]
    outcome = {"provider_failures": [], "source_errors": {}}
    assert asyncio.run(main._verified_by_titles(prompt, files, "{n}", outcome, {})) is None
    assert outcome["provider_failures"][0]["provider"] == "tvmaze"
    assert prompt["candidates"][0]["title_agreements"] == 2
    assert prompt["candidates"][1]["incomplete_seasons"] == [1]


def test_show_name_alone_cannot_identify_an_episode(monkeypatch):
    row = series_result(monkeypatch, 2005, "Fresh.Unique.Title.mkv", episode=None)
    assert not row["matched"] and not row.get("new_path")
    assert row["metadata"]["show_id"]
