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
