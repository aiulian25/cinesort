"""Manual-override guards — the F4/F5 seam.

The `pinned` flag is the contract between "the pipeline guessed this" and "the
user chose this by id". It exists because an explicit pick honest-scored at
0.049 was refused outright (F4), and because rows that survived that were then
silently deselected by the confidence gate on the next Match click (F5).

No network: the provider clients are replaced with stubs, so these run offline
and identically on every platform.
"""

import asyncio
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.cache import provider_cache   # noqa: E402
import app.main as main                     # noqa: E402


# ── Stubs standing in for TMDb / OMDb ─────────────────────────────────────

class StubOMDbResult:
    def __init__(self):
        self.imdb_id = "tt1375666"
        self.title = "Inception"
        self.year = 2010
        self.overview = "A thief who steals corporate secrets…"
        self.poster_url = "https://example.invalid/poster.jpg"
        self.media_type = "movie"
        self.imdb_rating = 8.8


class StubOMDb:
    enabled = True

    async def get_by_imdb_id(self, imdb_id):
        return StubOMDbResult()

    async def search_movie(self, query, year=None):
        return []


class StubTMDbEpisode:
    def __init__(self, season, episode, title):
        self.season, self.episode, self.title = season, episode, title
        self.air_date = "2008-01-20"
        self.overview = ""


class StubTMDb:
    enabled = True

    async def get_tv_details(self, tv_id):
        return {"name": "Breaking Bad", "first_air_date": "2008-01-20",
                "poster_path": "/p.jpg", "seasons": [{"season_number": 1}]}

    async def get_tv_season(self, tv_id, season):
        return [StubTMDbEpisode(1, 1, "Pilot")]

    async def get_tv_external_ids(self, tv_id):
        return {"imdb_id": "tt0903747", "tvdb_id": 81189}

    async def search_movie(self, query, year=None):
        return []

    async def search_tv(self, query, year=None):
        return []

    async def get_movie_details(self, movie_id):
        return {"id": movie_id, "title": "Inception",
                "belongs_to_collection": None, "imdb_id": "tt1375666"}


@pytest.fixture(autouse=True)
def stub_providers(monkeypatch, tmp_path):
    """Swap the module-level clients and clear the shared response cache so
    one test's stubbed answer can never leak into another.

    CINESORT_DATA_DIR is redirected at a tmp dir for the same reason and one
    more: matching now WRITES remembered picks (aliases.json), and a test suite
    must never leave anything in the developer's ~/.config/cinesort.
    config._config_dir() reads the variable on every call, so this takes effect
    immediately and only for this test.
    """
    provider_cache.clear()
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "tmdb", StubTMDb())
    monkeypatch.setattr(main, "omdb", StubOMDb())
    from tests.test_matching_corpus import FakeTVmaze, FakeMusicBrainz
    monkeypatch.setattr(main, "tvmaze", FakeTVmaze({}, []))
    monkeypatch.setattr(main, "mb", FakeMusicBrainz({}, []))
    yield
    provider_cache.clear()


def run_match(**kwargs):
    """Call the real matching pipeline with a private progress dict."""
    request = main.MatchRequest(**kwargs)
    return asyncio.run(main._match_files_impl(request, progress={}))


def movie_file(clean_name="tt9887687", year=None, path="/media/movies/tt9887687.mkv"):
    return {"path": path, "filename": Path(path).name, "media_type": "movie",
            "clean_name": clean_name, "year": year}


def episode_file(path="/media/tv/Breaking.Bad.S01E01.mkv"):
    return {"path": path, "filename": Path(path).name, "media_type": "series",
            "clean_name": "Breaking Bad", "season": 1, "episode": 1, "year": None}


def subtitle_file(path="/media/tv/Breaking.Bad.S01E01.en.srt"):
    """What the scanner produces for a subtitle: detect() runs on it too, so it
    carries the same clean_name/season/episode a video does."""
    return {"path": path, "filename": Path(path).name, "media_type": "series",
            "clean_name": "Breaking Bad", "season": 1, "episode": 1, "year": None}


# ── F4: an explicit pick must never be refused by the scoring floor ───────

def test_exact_movie_pick_matches_despite_a_conflicting_year():
    """The filename resembles nothing and carries a year that contradicts the
    picked record, so every metric scores 0. Before the fix this fell through
    to "No close match", discarding the choice the user had just made."""
    data = run_match(files=[movie_file(clean_name="xzqvw", year=1955)],
                     datasource="tmdb",
                     selected_movie_id="tt1375666", selected_movie_source="omdb")
    result = data["results"][0]

    assert result["matched"] is True
    assert result["pinned"] is True
    assert result["new_name"] == "Inception (2010).mkv"
    # The score stays honest — the flag carries the consent, not the evidence.
    assert result["score"] < 0.4


def test_exact_movie_pick_is_flagged_pinned():
    data = run_match(files=[movie_file()], datasource="tmdb",
                     selected_movie_id="tt1375666", selected_movie_source="omdb")
    assert data["results"][0]["pinned"] is True


def test_series_pick_by_show_id_is_flagged_pinned():
    data = run_match(files=[episode_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad")
    result = data["results"][0]
    assert result["matched"] is True
    assert result["pinned"] is True
    assert result["new_name"] == "Breaking Bad - S01E01 - Pilot.mkv"


# ── The flag must NOT appear on ordinary guesses ──────────────────────────

def test_auto_matched_series_is_not_pinned():
    """Order matters: the plain match runs FIRST, because a pick is now
    remembered and would legitimately pin every match after it (F2)."""
    plain = run_match(files=[episode_file()], datasource="tmdb")
    row = plain["results"][0] if plain.get("results") else None
    if row is not None:
        assert row.get("pinned") is not True

    data = run_match(files=[episode_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad")
    assert data["results"][0]["pinned"] is True


def test_unmatched_rows_carry_no_pinned_flag():
    """Nothing was chosen and nothing matched — the flag must be absent, not
    False-y-by-accident, so the frontend gate treats it as an ordinary miss."""
    data = run_match(files=[movie_file(clean_name="nothing will match this")],
                     datasource="tmdb")
    result = data["results"][0]
    assert result["matched"] is False
    assert "pinned" not in result


# ── Subtitles inherit consent along with the score ────────────────────────

def test_subtitle_companion_inherits_pinned_from_its_video():
    """A subtitle carries no evidence of its own — it is renamed BECAUSE its
    video was. Without inheritance the gate keeps a pinned low-score video
    selected and drops its .srt, renaming the video and orphaning the subtitle
    beside it under the old name."""
    video = movie_file(path="/media/movies/tt9887687.mkv")
    subtitle = movie_file(path="/media/movies/tt9887687.en.srt")
    data = run_match(files=[video, subtitle], datasource="tmdb",
                     selected_movie_id="tt1375666", selected_movie_source="omdb")

    by_name = {r["filename"]: r for r in data["results"]}
    assert by_name["tt9887687.mkv"]["pinned"] is True
    assert by_name["tt9887687.en.srt"]["matched"] is True
    assert by_name["tt9887687.en.srt"]["pinned"] is True


def test_generated_names_respect_the_filesystem_byte_limit():
    """End-to-end guard for F7: whatever the template asks for, no component
    the rename will attempt may exceed 255 bytes."""
    data = run_match(files=[movie_file()], datasource="tmdb",
                     template="{n} " * 40,
                     selected_movie_id="tt1375666", selected_movie_source="omdb")
    for part in Path(data["results"][0]["new_path"]).parts:
        assert len(part.encode("utf-8")) <= 255


# ── A provider year of the wrong TYPE must not 500 the whole batch ───────

def test_year_match_tolerates_a_string_year():
    """TMDb's show-details path hands back first_air_date[:4] — a STRING.
    Subtracting it from the file's int year raised TypeError inside
    year_match and 500'd the entire match: every file failed, and the manual
    override (which is what reaches that path) appeared to do nothing."""
    from app.core.matcher import year_match, cascade_breakdown
    assert year_match(2026, "2026") == 1.0
    assert year_match("2026", 2026) == 1.0
    assert year_match(2026, "not-a-year") == 0.0
    # The breakdown is what actually crashed — it must survive too.
    out = cascade_breakdown("Lucky", 1, 1, None, 2026, "Lucky",
                            meta_season=1, meta_episode=1, meta_year="2026")
    assert out["score"] > 0


def test_selected_show_year_reaches_scoring_as_an_int(monkeypatch):
    """Guard the source, not just the symptom: a show picked BY ID must put an
    int in show_data["year"], like every other producer does."""
    data = run_match(files=[dict(episode_file(), year=2008)], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad")
    result = data["results"][0]
    assert result["matched"] is True
    year_rows = [c for c in result["score_detail"] if c["metric"] == "year"]
    assert year_rows, "the year metric must have contributed, not been skipped"


# ── F16: an explicit pick outranks detection, in both directions ──────────

def test_movie_pick_on_a_series_detected_file_is_honored():
    """The recovery path for a misdetected film: routing on media_type alone
    threw the pick away in exactly the case it exists for."""
    data = run_match(files=[episode_file(path="/media/tv/Deep4K.Inception.mkv")],
                     datasource="tmdb",
                     selected_movie_id="tt1375666", selected_movie_source="omdb")
    result = data["results"][0]
    assert result["matched"] is True
    assert result["pinned"] is True
    assert "Inception" in result["new_name"]


def test_show_pick_on_a_movie_detected_file_is_honored():
    """The mirror image — a series file with no SxE in its name is detected as
    a movie, and picking the show by id must route it to the series branch."""
    movie_detected = {"path": "/media/tv/Breaking.Bad.S01E01.mkv",
                      "filename": "Breaking.Bad.S01E01.mkv",
                      "media_type": "movie", "clean_name": "Breaking Bad",
                      "season": 1, "episode": 1, "year": None}
    data = run_match(files=[movie_detected], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad")
    result = data["results"][0]
    assert result["matched"] is True
    assert "Pilot" in result["new_name"]


def test_no_pick_still_routes_on_detection():
    """Guard against the override leaking into ordinary matches."""
    data = run_match(files=[episode_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad")
    assert data["results"][0]["matched"] is True


# ── F6: a subtitle with no companion is matched on its own ───────────────
#
# The scanner already ran full detection on every subtitle, so a season of
# .srt files downloaded after the videos were renamed has everything it needs
# to match — it was simply never tried, and all twenty rows read "companion
# video not in this batch".

def test_a_lone_subtitle_matches_on_its_own():
    data = run_match(files=[subtitle_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{name} - {s00e00} - {title}")
    result = data["results"][0]

    assert result["matched"] is True
    assert result["is_subtitle"] is True
    assert result["new_name"] == "Breaking Bad - S01E01 - Pilot.en.srt"


def test_a_companion_in_the_batch_still_wins():
    """Pairing runs first and is unchanged: a mixed batch must produce exactly
    the names it produced before this feature existed."""
    data = run_match(files=[episode_file(), subtitle_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{name} - {s00e00} - {title}")
    by_name = {r["filename"]: r for r in data["results"]}
    video = by_name["Breaking.Bad.S01E01.mkv"]
    subtitle = by_name["Breaking.Bad.S01E01.en.srt"]

    assert subtitle["is_subtitle"] is True
    assert subtitle["new_path"] == video["new_path"].replace(".mkv", ".en.srt")
    # The subtitle inherits the video's score rather than scoring on its own.
    assert subtitle["score"] == video["score"]


def test_a_lone_subtitle_normalizes_its_language_tag():
    data = run_match(files=[subtitle_file("/media/tv/Breaking.Bad.S01E01.forced.eng.srt")],
                     datasource="tmdb", selected_show_id=1396,
                     selected_show_name="Breaking Bad",
                     template="{name} - {s00e00} - {title}")
    assert data["results"][0]["new_name"] == "Breaking Bad - S01E01 - Pilot.en.forced.srt"


def test_a_lone_subtitle_with_no_language_tag_keeps_a_clean_name():
    data = run_match(files=[subtitle_file("/media/tv/Breaking.Bad.S01E01.srt")],
                     datasource="tmdb", selected_show_id=1396,
                     selected_show_name="Breaking Bad",
                     template="{name} - {s00e00} - {title}")
    assert data["results"][0]["new_name"] == "Breaking Bad - S01E01 - Pilot.srt"


def test_ambiguous_subtitles_are_still_refused_rather_than_guessed():
    """Two quality doubles claiming the same episode: renaming the subtitle
    against either one would be a guess, so it stays skipped."""
    data = run_match(
        files=[episode_file("/media/tv/Breaking.Bad.S01E01.1080p.mkv"),
               episode_file("/media/tv/Breaking.Bad.S01E01.720p.mkv"),
               subtitle_file("/media/tv/Breaking.Bad.S01E01.different.release.en.srt")],
        datasource="tmdb", selected_show_id=1396, selected_show_name="Breaking Bad",
        template="{name} - {s00e00} - {title}")
    subtitle = next(r for r in data["results"] if r["filename"].endswith(".srt"))

    assert subtitle["matched"] is False
    assert "multiple videos match" in subtitle["reason"]


# ── F8: series carry their IMDb id ───────────────────────────────────────
#
# The binding was hardcoded empty, so every "[imdbid-…]" agent hint the README
# advertises collapsed to nothing for TV while working for films — the
# documented feature was a no-op for half the library.

def test_a_series_match_carries_its_imdb_id():
    data = run_match(files=[episode_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} [imdbid-{imdbid}]")
    assert data["results"][0]["new_name"] == "Breaking Bad - S01E01 [imdbid-tt0903747].mkv"


def test_the_hint_still_collapses_when_the_provider_has_no_id(monkeypatch):
    """A show TMDb has no external ids for must render the same clean name it
    always did — never a dangling "[imdbid-]"."""
    class NoIds(StubTMDb):
        async def get_tv_external_ids(self, tv_id):
            return {}

    monkeypatch.setattr(main, "tmdb", NoIds())
    data = run_match(files=[episode_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} [imdbid-{imdbid}]")
    assert data["results"][0]["new_name"] == "Breaking Bad - S01E01.mkv"


def test_a_failing_external_ids_call_never_fails_the_match(monkeypatch):
    """The id is a template convenience; losing a whole batch because an extra
    lookup timed out would trade a real feature for a cosmetic one."""
    class Broken(StubTMDb):
        async def get_tv_external_ids(self, tv_id):
            raise RuntimeError("network down")

    monkeypatch.setattr(main, "tmdb", Broken())
    data = run_match(files=[episode_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")
    result = data["results"][0]
    assert result["matched"] is True
    assert result["new_name"] == "Breaking Bad - S01E01 - Pilot.mkv"


# ── F9: the extra TMDb record is fetched only when a template asks ───────
#
# get_movie_details costs ~91 ms on top of a ~142 ms search — +64% on every
# movie match. Nobody on the default Film preset should pay that for a token
# they never typed.

def test_movie_details_are_not_fetched_for_an_ordinary_template(monkeypatch):
    calls = []

    class Counting(StubTMDb):
        async def get_movie_details(self, movie_id):
            calls.append(movie_id)
            return await StubTMDb.get_movie_details(self, movie_id)

    monkeypatch.setattr(main, "tmdb", Counting())
    run_match(files=[movie_file(clean_name="xzqvw", year=1955)], datasource="tmdb",
              selected_movie_id="tt1375666", selected_movie_source="omdb",
              template="{n} ({y})")
    assert calls == []


@pytest.mark.parametrize("template", ["{collectionN}{n} ({y})", "{n} ({y}) [{collection}]",
                                      "{n} ({y}) [imdbid-{imdbid}]"])
def test_a_template_that_needs_the_record_triggers_the_fetch(template):
    assert main._template_needs_movie_details(template) is True


@pytest.mark.parametrize("template", ["{n} ({y})", "{n} ({y}){partN}", "{n} - {s00e00} - {t}"])
def test_an_ordinary_template_does_not(template):
    assert main._template_needs_movie_details(template) is False


def test_a_failing_details_call_never_fails_the_match(monkeypatch):
    class Broken(StubTMDb):
        async def get_movie_details(self, movie_id):
            raise RuntimeError("network down")

    monkeypatch.setattr(main, "tmdb", Broken())
    data = run_match(files=[movie_file(clean_name="xzqvw", year=1955)], datasource="tmdb",
                     selected_movie_id="tt1375666", selected_movie_source="omdb",
                     template="{collectionN}{n} ({y})")
    assert data["results"][0]["matched"] is True


# ── F12: the backend path a batch episode shift relies on ────────────────
#
# Anime rips carry ABSOLUTE numbers ("Show - 105.mkv") and some packs start at
# E00, so a whole season lands on the wrong episode. MatchRequest already
# honours per-file season/episode — the UI just had no way to rewrite them in
# bulk, so this pins the contract the Shift action depends on.

def test_shifted_episode_numbers_are_honoured():
    """What the UI posts after subtracting 100 from absolute numbering. The
    stub show has one episode, so 101 lands on it and 102 lands on nothing —
    it used to be named "Pilot" as well (CS-003)."""
    files = [dict(episode_file(path=f"/media/tv/Show.10{n}.mkv"), season=1, episode=n)
             for n in (1, 2)]
    data = run_match(files=files, datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")

    assert [r["new_name"] for r in data["results"]] == [
        "Breaking Bad - S01E01 - Pilot.mkv", None]


def test_a_shift_onto_a_nonexistent_episode_fails_loudly():
    """A wrong shift used to be named from the nearest episode at a low score,
    with only the score between it and a rename. It is now simply not matched,
    and the row says which position the show does not have (CS-003)."""
    shifted = dict(episode_file(), season=5, episode=5)
    data = run_match(files=[shifted], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")
    result = data["results"][0]

    assert result["matched"] is False
    assert result["reason_codes"] == ["episode_missing"]
    assert "S05E05 is not in 'Breaking Bad': it has no season 5." == result["reason"]


def test_a_correct_shift_scores_at_the_top():
    """The contrast that makes the guard above meaningful."""
    data = run_match(files=[dict(episode_file(), season=1, episode=1)], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")
    assert data["results"][0]["score"] >= main.DEFAULT_REVIEW_CONFIDENCE


def test_an_absolute_number_does_not_override_the_shifted_pair():
    """shiftEpisodes clears `absolute` for exactly this reason: left in place
    it can out-vote the season/episode the user just corrected."""
    shifted = dict(episode_file(), season=1, episode=1, absolute=None)
    data = run_match(files=[shifted], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")
    assert data["results"][0]["new_name"] == "Breaking Bad - S01E01 - Pilot.mkv"


# ── FIX-011: a pick answers for the group it was made for ────────────────

def two_films():
    return [movie_file(clean_name="Alpha", path="/media/movies/Alpha.mkv"),
            movie_file(clean_name="Beta", path="/media/movies/Beta.mkv")]


def test_a_pick_named_for_one_group_leaves_the_others_alone(monkeypatch):
    """R12: one selected id applied inside every group — Alpha AND Beta became
    Inception, both pinned, both remembered."""
    from app.core.aliases import context_key, load_aliases

    alpha_group = context_key("Alpha", "movie", None)
    data = run_match(files=two_films(), datasource="tmdb",
                     selected_movie_id="tt1375666", selected_movie_source="omdb",
                     selected_group=alpha_group)
    by_name = {Path(r["original"]).name: r for r in data["results"]}

    assert by_name["Alpha.mkv"]["new_name"].startswith("Inception")
    assert by_name["Alpha.mkv"]["pinned"] is True
    assert by_name["Beta.mkv"].get("pinned") is not True
    assert not (by_name["Beta.mkv"].get("new_name") or "").startswith("Inception")
    assert list(load_aliases()) == [alpha_group]


def test_without_a_named_group_a_pick_applies_to_the_whole_request():
    """What the CLI's --movie-id means: "these files are this title"."""
    data = run_match(files=two_films(), datasource="tmdb",
                     selected_movie_id="tt1375666", selected_movie_source="omdb")
    assert all(r["new_name"].startswith("Inception") for r in data["results"])


def test_two_remakes_in_one_request_are_two_groups():
    """Same title, different years: grouping by title alone searched with the
    first file's year and applied one answer to both."""
    from app.core.aliases import context_key

    files = [movie_file(clean_name="Alpha", year=1955, path="/m/Alpha.1955.mkv"),
             movie_file(clean_name="Alpha", year=2010, path="/m/Alpha.2010.mkv")]
    data = run_match(files=files, datasource="tmdb",
                     selected_movie_id="tt1375666", selected_movie_source="omdb",
                     selected_group=context_key("Alpha", "movie", 2010))
    by_name = {Path(r["original"]).name: r for r in data["results"]}

    assert by_name["Alpha.2010.mkv"]["pinned"] is True
    assert by_name["Alpha.1955.mkv"].get("pinned") is not True


def test_a_film_and_a_series_with_one_name_are_two_groups():
    from app.core.aliases import context_key

    files = [movie_file(clean_name="Breaking Bad", path="/m/Breaking.Bad.mkv"),
             episode_file()]
    data = run_match(files=files, datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     selected_group=context_key("Breaking Bad", "series", None))
    by_name = {Path(r["original"]).name: r for r in data["results"]}

    assert by_name["Breaking.Bad.S01E01.mkv"]["pinned"] is True
    assert by_name["Breaking.Bad.mkv"].get("pinned") is not True


class AmbiguousShow:
    def __init__(self, show_id, year):
        self.id, self.title, self.year = show_id, "Ambiguous", year
        self.poster_url_small, self.overview, self.vote_average = None, "", 0.0


class StubTMDbWithTwoAmbiguousShows(StubTMDb):
    async def search_tv(self, query, year=None):
        if "ambiguous" in query.lower():
            return [AmbiguousShow(1, 2001), AmbiguousShow(2, 2011)]
        return []


def test_a_prompt_no_longer_discards_the_other_groups(monkeypatch):
    """One ambiguous title used to return from the whole match, so every
    other group's answer was thrown away and had to be re-requested — with
    the pick then applied to all of it."""
    monkeypatch.setattr(main, "tmdb", StubTMDbWithTwoAmbiguousShows())
    ambiguous = {"path": "/media/tv/Ambiguous.S01E01.mkv",
                 "filename": "Ambiguous.S01E01.mkv", "media_type": "series",
                 "clean_name": "Ambiguous", "season": 1, "episode": 1, "year": None}
    film = movie_file(clean_name="xzqvw", year=1955)

    data = run_match(files=[ambiguous, film], datasource="tmdb",
                     selected_movie_id="tt1375666", selected_movie_source="omdb",
                     selected_group=main.context_key("xzqvw", "movie", 1955))

    by_name = {Path(r["original"]).name: r for r in data["results"]}
    assert by_name[Path(film["path"]).name]["matched"] is True       # kept
    assert by_name["Ambiguous.S01E01.mkv"]["needs_selection"] is True
    assert data["needs_selection"] is True                          # top level, for old clients
    [selection] = data["selections"]
    assert selection["group_files"] == [ambiguous["path"]]
    assert selection["group_key"] == main.context_key("Ambiguous", "series", None)


# ── FIX-019: a detected multi-episode span reaches the filename ───────────
#
# The detector's episode_end is what {s00e00} ranges and the joined {t} are
# built from. `Show.S01E01E02.mkv` detected no end at all, so a two-parter was
# scanned, matched and renamed as a single episode — the span never reached
# the template because it was lost one layer earlier.

class StubTMDbTwoParter(StubTMDb):
    """A season whose first two episodes are the halves of one story."""

    async def get_tv_season(self, tv_id, season):
        return [StubTMDbEpisode(1, 1, "Pilot"), StubTMDbEpisode(1, 2, "Cat's in the Bag")]


def scanned(path):
    """What the scanner hands the matcher, from the real detector."""
    from app.core.detector import detect
    result = detect(Path(path))
    info = result.episode_info
    return {"path": path, "filename": Path(path).name, "media_type": "series",
            "clean_name": result.clean_name, "season": info.season,
            "episode": info.episode, "episode_end": info.episode_end, "year": None}


def test_a_two_parter_is_named_as_a_range(monkeypatch):
    monkeypatch.setattr(main, "tmdb", StubTMDbTwoParter())
    data = run_match(files=[scanned("/media/tv/Breaking.Bad.S01E01E02.mkv")],
                     datasource="tmdb", selected_show_id=1396,
                     selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")
    result = data["results"][0]

    assert result["matched"] is True
    # Both bounds survive detection, matching and rendering.
    assert result["new_name"] == "Breaking Bad - S01E01-E02 - Pilot & Cat's in the Bag.mkv"
    assert result["metadata"]["episode"] == 1


def test_the_same_file_without_the_second_episode_is_named_singly(monkeypatch):
    """The contrast that makes the range meaningful."""
    monkeypatch.setattr(main, "tmdb", StubTMDbTwoParter())
    data = run_match(files=[scanned("/media/tv/Breaking.Bad.S01E01.mkv")],
                     datasource="tmdb", selected_show_id=1396,
                     selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")

    assert data["results"][0]["new_name"] == "Breaking Bad - S01E01 - Pilot.mkv"


def test_the_end_token_carries_the_detected_end(monkeypatch):
    monkeypatch.setattr(main, "tmdb", StubTMDbTwoParter())
    data = run_match(files=[scanned("/media/tv/Breaking.Bad.S01E01E02.mkv")],
                     datasource="tmdb", selected_show_id=1396,
                     selected_show_name="Breaking Bad",
                     template="{n} S{s}E{e}-E{e_end}")

    assert data["results"][0]["new_name"] == "Breaking Bad S1E1-E2.mkv"


# ── FIX-020: a subtitle belongs to one video, in one folder ──────────────
#
# The stem lookup held ONE result per lowercase stem, so a recursive scan over
# a library laid out as one folder per film — `/A/Movie.mkv`, `/B/Movie.mkv` —
# let whichever video arrived last win: `/A/Movie.en.srt` was renamed into
# `/B`'s film, carrying `/B`'s metadata. These drive `_pair_subtitles`
# directly, because the defect is in the pairing rather than in the matching.

def paired(subtitles, videos, results):
    """`_pair_subtitles` with the rows it appends split back out."""
    unpaired = main._pair_subtitles(subtitles, videos, results)
    rows = {r["original"]: r for r in results if r.get("is_subtitle")}
    return rows, [u["path"] for u in unpaired]


def video(path, clean_name, destination, season=None, episode=None):
    return (
        {"path": path, "filename": Path(path).name, "clean_name": clean_name,
         "season": season, "episode": episode},
        {"original": path, "filename": Path(path).name, "matched": True,
         "new_path": destination, "score": 1.0, "pinned": False,
         "metadata": {"title": clean_name}},
    )


def subtitle(path, clean_name, season=None, episode=None):
    return {"path": path, "filename": Path(path).name, "clean_name": clean_name,
            "season": season, "episode": episode}


def test_two_films_with_the_same_basename_keep_their_own_subtitles():
    first_file, first_result = video("/fixture/A/Movie.mkv", "Movie A",
                                     "/library/Movie A (2001)/Movie A (2001).mkv")
    second_file, second_result = video("/fixture/B/Movie.mkv", "Movie B",
                                       "/library/Movie B (2009)/Movie B (2009).mkv")
    rows, unpaired = paired(
        [subtitle("/fixture/A/Movie.en.srt", "Movie A"),
         subtitle("/fixture/B/Movie.en.srt", "Movie B")],
        [first_file, second_file], [first_result, second_result])

    assert rows["/fixture/A/Movie.en.srt"]["new_path"] == \
        "/library/Movie A (2001)/Movie A (2001).en.srt"
    assert rows["/fixture/B/Movie.en.srt"]["new_path"] == \
        "/library/Movie B (2009)/Movie B (2009).en.srt"
    assert unpaired == []
    # Each row carries ITS OWN film's metadata, not the last one indexed.
    assert rows["/fixture/A/Movie.en.srt"]["metadata"]["title"] == "Movie A"


def test_a_subtitle_whose_own_folder_has_no_video_is_refused_when_ambiguous():
    """The broader lookup must refuse what it cannot tell apart: two films
    named `Movie` and a loose `Movie.en.srt` elsewhere is not a pairing."""
    first_file, first_result = video("/fixture/A/Movie.mkv", "Movie A",
                                     "/library/Movie A (2001)/Movie A (2001).mkv")
    second_file, second_result = video("/fixture/B/Movie.mkv", "Movie B",
                                       "/library/Movie B (2009)/Movie B (2009).mkv")
    rows, unpaired = paired([subtitle("/fixture/Subs/Movie.en.srt", "Movie")],
                            [first_file, second_file], [first_result, second_result])
    row = rows["/fixture/Subs/Movie.en.srt"]

    assert row["matched"] is False and row["new_path"] is None
    assert "2 videos in different folders are named 'Movie'" in row["reason"]
    assert unpaired == []


def test_a_unique_match_in_another_folder_is_still_honoured():
    """Subtitles kept in a sibling folder are a real layout, and one candidate
    is not an ambiguity."""
    video_file, result = video("/fixture/Film/Movie.mkv", "Movie",
                               "/library/Movie (2001)/Movie (2001).mkv")
    rows, unpaired = paired([subtitle("/fixture/Subs/Movie.en.srt", "Movie")],
                            [video_file], [result])

    assert rows["/fixture/Subs/Movie.en.srt"]["new_path"] == \
        "/library/Movie (2001)/Movie (2001).en.srt"
    assert unpaired == []


def test_two_videos_in_one_folder_sharing_a_stem_are_refused():
    """`Movie.mkv` beside `Movie.avi`: the strongest lookup is ambiguous too,
    and it used to silently keep whichever came last."""
    mkv_file, mkv_result = video("/fixture/A/Movie.mkv", "Movie",
                                 "/library/Movie (2001)/Movie (2001).mkv")
    avi_file, avi_result = video("/fixture/A/Movie.avi", "Movie",
                                 "/library/Movie (2001)/Movie (2001).avi")
    rows, _unpaired = paired([subtitle("/fixture/A/Movie.en.srt", "Movie")],
                             [mkv_file, avi_file], [mkv_result, avi_result])
    row = rows["/fixture/A/Movie.en.srt"]

    assert row["matched"] is False
    assert "2 videos in this folder are named 'Movie'" in row["reason"]


def test_an_episode_subtitle_prefers_the_video_in_its_own_folder():
    """Two quality doubles of one episode, in different folders: the detection
    fallback used to see both and refuse. The one sitting beside the subtitle
    is not a guess."""
    here_file, here_result = video("/fixture/S01/Show.S01E01.1080p.mkv", "Show",
                                   "/library/Show/Season 1/Show - S01E01.mkv", 1, 1)
    there_file, there_result = video("/fixture/Old/Show.S01E01.720p.mkv", "Show",
                                     "/library/Old/Show - S01E01.mkv", 1, 1)
    rows, _unpaired = paired(
        [subtitle("/fixture/S01/Show.S01E01.different.release.en.srt", "Show", 1, 1)],
        [here_file, there_file], [here_result, there_result])
    row = rows["/fixture/S01/Show.S01E01.different.release.en.srt"]

    assert row["matched"] is True
    assert row["new_path"] == "/library/Show/Season 1/Show - S01E01.en.srt"


def test_quality_doubles_in_the_same_folder_are_still_refused():
    """The pre-existing guard, unchanged: both candidates sit beside the
    subtitle, so neither is more plausible than the other."""
    one_file, one_result = video("/fixture/S01/Show.S01E01.1080p.mkv", "Show",
                                 "/library/Show - S01E01 1080p.mkv", 1, 1)
    two_file, two_result = video("/fixture/S01/Show.S01E01.720p.mkv", "Show",
                                 "/library/Show - S01E01 720p.mkv", 1, 1)
    rows, _unpaired = paired(
        [subtitle("/fixture/S01/Show.S01E01.different.release.en.srt", "Show", 1, 1)],
        [one_file, two_file], [one_result, two_result])
    row = rows["/fixture/S01/Show.S01E01.different.release.en.srt"]

    assert row["matched"] is False
    assert "multiple videos match S01E01" in row["reason"]


def test_a_subtitle_with_no_candidate_at_all_is_left_to_match_itself():
    """Unchanged: nothing in the batch claims it, so the caller runs it
    through the normal pipeline rather than abandoning it."""
    video_file, result = video("/fixture/A/Other.mkv", "Other",
                               "/library/Other (2001)/Other (2001).mkv")
    rows, unpaired = paired([subtitle("/fixture/A/Movie.en.srt", "Movie")],
                            [video_file], [result])

    assert rows == {}
    assert unpaired == ["/fixture/A/Movie.en.srt"]


# ── A request that carries only paths (the 500 nobody saw) ────────────────

def test_a_file_entry_of_only_a_path_is_completed():
    """`MatchRequest.files` is a list of plain dicts, and the pipeline reads
    the fields /api/scan produces. A hand-made request — the CLI, a script, an
    imported plan — carrying only a path reached `f["filename"]` deep inside
    the matcher and failed the WHOLE request with `KeyError: 'filename'`, so
    one partial entry lost the answer for every other file with it."""
    entry = main._complete_file_entries(
        [{"path": "/media/tv/Breaking.Bad.S01E01.1080p.mkv"}])[0]

    assert entry["filename"] == "Breaking.Bad.S01E01.1080p.mkv"
    assert entry["clean_name"] == "Breaking Bad"
    assert entry["media_type"] == "series"
    assert (entry["season"], entry["episode"]) == (1, 1)
    assert entry["size"] is None          # not on disk, and that is not an error


def test_a_partial_entry_does_not_lose_the_whole_batch():
    data = run_match(files=[{"path": "/media/tv/Breaking.Bad.S01E01.mkv"}, episode_file()],
                     datasource="tmdb")
    assert len(data["results"]) == 2
    assert all(result["filename"] for result in data["results"])


def test_what_the_caller_sent_is_never_overwritten():
    """A corrected season or a shifted episode number is a decision, not a
    gap to fill — detection must not win over it."""
    entry = main._complete_file_entries(
        [{"path": "/media/tv/Breaking.Bad.S01E01.mkv", "season": 4, "episode": 7}])[0]

    assert (entry["season"], entry["episode"]) == (4, 7)
    assert entry["clean_name"] == "Breaking Bad"       # still filled in


def test_validating_a_request_runs_no_detection(monkeypatch):
    """H-1. Completion used to happen in the validator, which runs on the
    event loop BEFORE the job gate: a 3 MB body of bare paths bought 3.9 s of
    detection and stalled every other request. The validator now only checks
    shape; the detection happens in _match_files_impl, after admission and in
    a worker thread."""
    calls = []
    monkeypatch.setattr(main, "_file_entry", lambda path: calls.append(path) or {})

    request = main.MatchRequest(files=[{"path": f"/m/Show.S01E{i:02d}.mkv"} for i in range(50)],
                                datasource="tmdb")

    assert calls == []
    assert "filename" not in request.files[0]


def test_matching_still_completes_bare_path_entries():
    """...and the completion still happens, end to end."""
    data = run_match(files=[{"path": "/media/tv/Breaking.Bad.S01E01.mkv"}], datasource="tmdb")

    assert data["results"][0]["filename"] == "Breaking.Bad.S01E01.mkv"


@pytest.mark.parametrize("files", [[{}], [{"path": "  "}], ["/media/tv/x.mkv"]])
def test_an_entry_with_no_usable_path_is_refused(files):
    """Refused while refusing is free: a 422 before the endpoint body runs,
    not a 500 from inside the matching loop."""
    with pytest.raises(ValidationError):
        main.MatchRequest(files=files, datasource="tmdb")


def test_a_show_picked_by_id_alone_is_used():
    """`--show-id` without `--show-name` fell through to a title search and
    the pick did nothing — silently, which is the worst way for an override to
    fail. This stub's search_tv returns nothing, so a match here can only have
    come from the id."""
    data = run_match(files=[episode_file()], datasource="tmdb", selected_show_id=1396)
    result = data["results"][0]

    assert result["matched"] is True
    assert result["pinned"] is True
    assert result["metadata"]["show"] == "Breaking Bad"


def test_a_show_pick_still_overrides_a_movie_detection_without_a_name():
    """The media_type override was gated on the name too, so the one case the
    override exists for — detection got the type wrong — needed a name to
    work."""
    movie_detected = {"path": "/media/x/Deep4K/Something.mkv", "filename": "Something.mkv",
                      "media_type": "movie", "clean_name": "Something", "year": None,
                      "season": 1, "episode": 1}
    data = run_match(files=[movie_detected], datasource="tmdb", selected_show_id=1396)

    assert data["results"][0]["matched"] is True
    assert data["results"][0]["metadata"]["show"] == "Breaking Bad"


# ── CS-005: a year that names a different release is a fact, not a weight ──
#
# `Heat.1995.mkv`, a search with the year that finds nothing, a retry without
# it that finds Heat (1986): the title is perfect, the year metric is one
# weight among several, and the file was renamed to the wrong film at 0.727.

class Film:
    def __init__(self, movie_id, title, year):
        self.id, self.title, self.year = movie_id, title, year
        self.original_title, self.overview = title, ""
        self.poster_url_small, self.vote_average = None, 0


class FilmsTMDb(StubTMDb):
    """A catalogue of films. A search with a year returns only that year's,
    which is how a year search comes back empty for a title that exists."""

    def __init__(self, *films):
        self.films = films

    async def search_movie(self, query, year=None):
        return [film for film in self.films
                if query.lower() in film.title.lower() and year in (None, film.year)]


class NoFilmsOMDb(StubOMDb):
    enabled = False


def match_film(monkeypatch, catalogue, clean_name="Heat", year=1995, **request):
    monkeypatch.setattr(main, "tmdb", catalogue)
    monkeypatch.setattr(main, "omdb", NoFilmsOMDb())
    path = f"/media/movies/{clean_name}.{year}.mkv" if year else f"/media/movies/{clean_name}.mkv"
    return run_match(files=[movie_file(clean_name=clean_name, year=year, path=path)],
                     datasource="tmdb", **request)["results"][0]


def test_the_only_film_of_another_year_is_a_suggestion_not_an_answer(monkeypatch):
    result = match_film(monkeypatch, FilmsTMDb(Film(1, "Heat", 1986)))

    assert result["matched"] is True                       # still offered
    assert result["score"] >= main.DEFAULT_REVIEW_CONFIDENCE   # and the score alone would pass
    assert result["decision"] == "review"
    assert result["reason_codes"] == ["year_conflict"]
    assert result["reason"] == "The file says 1995; 'Heat' is from 1986."


def test_the_remake_of_the_files_own_year_is_chosen_and_confirmed(monkeypatch):
    result = match_film(monkeypatch, FilmsTMDb(Film(1, "Heat", 1986), Film(2, "Heat", 1995)))

    assert result["metadata"]["tmdbid"] == 2
    assert (result["decision"], result["reason_codes"]) == ("confirmed", [])


@pytest.mark.parametrize("record_year", [1994, 1996])
def test_a_one_year_regional_difference_is_still_the_same_film(monkeypatch, record_year):
    result = match_film(monkeypatch, FilmsTMDb(Film(1, "Heat", record_year)))

    assert (result["decision"], result["reason_codes"]) == ("confirmed", [])
    assert "reason" not in result


@pytest.mark.parametrize("file_year, record_year", [(None, 1986), (1995, None)])
def test_an_unknown_year_is_missing_evidence_not_a_conflict(monkeypatch, file_year, record_year):
    result = match_film(monkeypatch, FilmsTMDb(Film(1, "Heat", record_year)), year=file_year)

    assert result["matched"] is True
    assert "year_conflict" not in result["reason_codes"]


def test_an_unrelated_title_from_the_right_year_is_not_confirmed_by_its_year(monkeypatch):
    """The year agreeing is no reason to believe a title that does not."""
    result = match_film(monkeypatch, FilmsTMDb(Film(1, "Heatwave in the Northern Suburbs", 1995)))

    assert result["decision"] != "confirmed"
    assert "year_conflict" not in result["reason_codes"]


def test_picking_the_film_by_id_resolves_the_conflict_and_keeps_the_score_honest(monkeypatch):
    unpicked = match_film(monkeypatch, FilmsTMDb(Film(27205, "Inception", 2010)),
                          clean_name="Inception", year=1955)
    provider_cache.clear()
    monkeypatch.setattr(main, "omdb", StubOMDb())
    picked = run_match(files=[movie_file(clean_name="Inception", year=1955,
                                         path="/media/movies/Inception.1955.mkv")],
                       datasource="tmdb", selected_movie_id="tt1375666",
                       selected_movie_source="omdb")["results"][0]

    assert unpicked["reason_codes"] == ["year_conflict"]
    assert picked["pinned"] is True
    assert (picked["decision"], picked["reason_codes"]) == ("confirmed", [])
    assert picked["score"] == unpicked["score"]                 # honest, not raised
    assert picked["reason"] == "The file says 1955; 'Inception' is from 2010."   # both years, still shown


# ── CS-006: a title and a year are a display name, not an identity ────────
#
# Candidates were de-duplicated on (title, year), keeping the first. Two
# different films called "North" from 2021 became one, and whichever the
# provider listed first was renamed at 1.00 with no question asked.

class Imdb:
    def __init__(self, imdb_id, title, year):
        self.imdb_id, self.title, self.year = imdb_id, title, year
        self.overview, self.poster_url = "", None


class FilmsOMDb(StubOMDb):
    def __init__(self, *films):
        self.films = films

    async def search_movie(self, query, year=None):
        return [film for film in self.films
                if query.lower() in film.title.lower() and year in (None, film.year)]

    async def get_by_imdb_id(self, imdb_id):
        return next((film for film in self.films if film.imdb_id == imdb_id), None)


class LinkedTMDb(FilmsTMDb):
    """TMDb films that know their IMDb ids, and count how often they are asked."""

    def __init__(self, *films, imdb_ids=None):
        super().__init__(*films)
        self.imdb_ids = imdb_ids or {}
        self.detail_requests = []

    async def get_movie_details(self, movie_id):
        self.detail_requests.append(movie_id)
        film = next(film for film in self.films if film.id == movie_id)
        return {"id": movie_id, "title": film.title, "imdb_id": self.imdb_ids.get(movie_id),
                "release_date": f"{film.year}-01-01", "belongs_to_collection": None}


def match_north(monkeypatch, tmdb_stub, omdb_stub=None, files=None, **request):
    monkeypatch.setattr(main, "tmdb", tmdb_stub)
    monkeypatch.setattr(main, "omdb", omdb_stub or NoFilmsOMDb())
    files = files or [movie_file(clean_name="North", year=2021, path="/media/movies/North.2021.mkv")]
    return run_match(files=files, datasource="tmdb", **request)


@pytest.mark.parametrize("order", [(3001, 3002), (3002, 3001)], ids=["as listed", "reversed"])
def test_two_films_with_one_title_and_year_are_asked_about_once(monkeypatch, order):
    films = [Film(movie_id, "North", 2021) for movie_id in order]
    files = [movie_file(clean_name="North", year=2021, path=f"/media/movies/{folder}/North.2021.mkv")
             for folder in ("a", "b")]

    data = match_north(monkeypatch, LinkedTMDb(*films), files=files)

    assert len(data["selections"]) == 1                      # one question for the group
    prompt = data["selections"][0]
    assert sorted(c["id"] for c in prompt["candidates"]) == [3001, 3002]
    assert {c["datasource"] for c in prompt["candidates"]} == {"tmdb"}
    assert {c["year"] for c in prompt["candidates"]} == {2021}
    assert len(prompt["group_files"]) == 2
    for result in data["results"]:
        assert result["matched"] is False
        assert (result["decision"], result["reason_codes"]) == ("review", ["competing_candidates"])


def test_the_same_record_listed_twice_is_one_film(monkeypatch):
    data = match_north(monkeypatch, LinkedTMDb(Film(3001, "North", 2021), Film(3001, "North", 2021)))

    assert "selections" not in data
    assert data["results"][0]["metadata"]["tmdbid"] == 3001


def test_a_tmdb_and_an_omdb_entry_proven_to_be_one_film_merge(monkeypatch):
    tmdb_stub = LinkedTMDb(Film(3001, "North", 2021), imdb_ids={3001: "tt0000301"})

    data = match_north(monkeypatch, tmdb_stub, FilmsOMDb(Imdb("tt0000301", "North", 2021)))

    assert "selections" not in data
    result = data["results"][0]
    assert result["metadata"]["datasource"] == "tmdb"        # the richer record is kept
    assert result["decision"] == "confirmed"


def test_a_tmdb_and_an_omdb_entry_that_are_different_films_are_both_offered(monkeypatch):
    tmdb_stub = LinkedTMDb(Film(3001, "North", 2021), imdb_ids={3001: "tt0000301"})

    data = match_north(monkeypatch, tmdb_stub, FilmsOMDb(Imdb("tt0000999", "North", 2021)))

    choices = {(c["datasource"], c["id"]) for c in data["selections"][0]["candidates"]}
    assert choices == {("tmdb", 3001), ("omdb", "tt0000999")}


def test_an_unverifiable_pair_is_shown_rather_than_assumed_equal(monkeypatch):
    """TMDb has no IMDb id on record for it: nothing proves they are one film."""
    data = match_north(monkeypatch, LinkedTMDb(Film(3001, "North", 2021)),
                       FilmsOMDb(Imdb("tt0000301", "North", 2021)))

    assert len(data["selections"][0]["candidates"]) == 2


def test_the_identity_lookup_is_spent_on_the_tied_finalists_only(monkeypatch):
    tmdb_stub = LinkedTMDb(Film(3001, "North", 2021), Film(3005, "North by Something Else", 2021),
                           Film(3006, "Northern Lights Over Nowhere", 2021),
                           imdb_ids={3001: "tt0000301"})

    match_north(monkeypatch, tmdb_stub, FilmsOMDb(Imdb("tt0000301", "North", 2021),
                                                   Imdb("tt0000777", "North by Something Else", 2021)))

    assert tmdb_stub.detail_requests == [3001]


def test_a_mixed_provider_choice_fetches_the_record_from_its_own_provider(monkeypatch):
    from app.core.aliases import load_aliases
    tmdb_stub = LinkedTMDb(Film(3001, "North", 2021), imdb_ids={3001: "tt0000301"})
    omdb_stub = FilmsOMDb(Imdb("tt0000999", "North", 2021))
    asked = match_north(monkeypatch, tmdb_stub, omdb_stub)
    choice = next(c for c in asked["selections"][0]["candidates"] if c["datasource"] == "omdb")

    provider_cache.clear()
    picked = match_north(monkeypatch, tmdb_stub, omdb_stub,
                         selected_movie_id=str(choice["id"]),
                         selected_movie_source=choice["datasource"],
                         selected_group=asked["selections"][0]["group_key"])["results"][0]

    assert picked["pinned"] is True
    assert picked["metadata"]["datasource"] == "omdb"
    assert picked["metadata"]["imdbid"] == "tt0000999"
    remembered = next(iter(load_aliases().values()))
    assert (remembered["datasource"], remembered["id"]) == ("omdb", "tt0000999")


def test_a_tie_in_one_group_does_not_stop_the_others(monkeypatch):
    tmdb_stub = LinkedTMDb(Film(3001, "North", 2021), Film(3002, "North", 2021),
                           Film(4001, "South", 2019))
    files = [movie_file(clean_name="North", year=2021, path="/media/movies/North.2021.mkv"),
             movie_file(clean_name="South", year=2019, path="/media/movies/South.2019.mkv")]

    data = match_north(monkeypatch, tmdb_stub, files=files)
    by_name = {Path(r["original"]).name: r for r in data["results"]}

    assert by_name["North.2021.mkv"]["needs_selection"] is True
    assert by_name["South.2019.mkv"]["decision"] == "confirmed"


def test_the_no_year_remake_prompt_still_offers_every_year(monkeypatch):
    data = match_north(monkeypatch, LinkedTMDb(Film(1, "North", 1994), Film(2, "North", 2021)),
                       files=[movie_file(clean_name="North", path="/media/movies/North.mkv")])

    prompt = data["selections"][0]
    assert sorted(c["year"] for c in prompt["candidates"]) == [1994, 2021]
    assert prompt["media"] == "movie" and prompt["total_candidates"] == 2


def test_weak_guesses_that_happen_to_tie_are_not_turned_into_a_question(monkeypatch):
    films = [Film(1, "Northern Lights Over Nowhere At All", 2021),
             Film(2, "Northern Lights Over Nowhere At All", 2021)]

    data = match_north(monkeypatch, LinkedTMDb(*films))

    assert "selections" not in data


# ── CS-009: a remembered or picked show is fetched by the same plan ──────

class FiveSeasons(StubTMDb):
    def __init__(self):
        self.seasons_asked = []

    async def get_tv_details(self, tv_id):
        return {"name": "Breaking Bad", "first_air_date": "2008-01-20", "poster_path": None,
                "seasons": [{"season_number": number} for number in range(1, 6)],
                "external_ids": {"imdb_id": "tt0903747"}}

    async def get_tv_season(self, tv_id, season):
        self.seasons_asked.append(season)
        return [StubTMDbEpisode(season, number, f"Episode {number}") for number in (1, 2)]


def season_four_file():
    return dict(episode_file(path="/media/tv/Breaking.Bad.S04E02.mkv"), season=4, episode=2)


def test_an_explicit_pick_fetches_only_the_season_the_file_names(monkeypatch):
    stub = FiveSeasons()
    monkeypatch.setattr(main, "tmdb", stub)

    result = run_match(files=[season_four_file()], datasource="tmdb",
                       selected_show_id=1396, selected_show_name="Breaking Bad")["results"][0]

    assert stub.seasons_asked == [4]
    assert result["pinned"] is True and result["metadata"]["imdbid"] == "tt0903747"


def test_a_remembered_show_fetches_only_the_season_the_file_names(monkeypatch):
    from app.core.aliases import save_alias
    stub = FiveSeasons()
    monkeypatch.setattr(main, "tmdb", stub)
    save_alias("Breaking Bad", "series", None,
               {"media": "series", "datasource": "tmdb", "id": 1396, "name": "Breaking Bad"})

    result = run_match(files=[season_four_file()], datasource="tmdb")["results"][0]

    assert stub.seasons_asked == [4]
    assert result["new_name"].startswith("Breaking Bad")


# ── CS-011: an id in the name is looked up, not searched for ─────────────
#
# `The Matrix (1999) [imdbid-tt0133093].mkv` is a name CineSort itself wrote.
# It was cleaned to "The Matrix" and searched by title like any other file.

class IdAwareTMDb(LinkedTMDb):
    """Films by id and by IMDb id, counting every title search."""

    def __init__(self, *films, imdb_ids=None):
        super().__init__(*films, imdb_ids=imdb_ids)
        self.searches = 0

    async def search_movie(self, query, year=None):
        self.searches += 1
        return await super().search_movie(query, year)

    async def search_tv(self, query, year=None):
        self.searches += 1
        return []

    async def find_by_imdb_id(self, imdb_id):
        hits = [{"id": movie_id} for movie_id, known in self.imdb_ids.items() if known == imdb_id]
        return {"movie_results": hits, "tv_results": []}


def id_file(path, clean_name="The Matrix", year=1999, **ids):
    return dict(movie_file(clean_name=clean_name, year=year, path=path), provider_ids=ids)


MATRIX = "/media/movies/The Matrix (1999) [imdbid-tt0133093].mkv"


def matrix_catalogue():
    return IdAwareTMDb(Film(603, "The Matrix", 1999), imdb_ids={603: "tt0133093"})


def test_a_film_with_an_id_in_its_name_is_fetched_without_a_title_search(monkeypatch):
    stub = matrix_catalogue()

    result = match_north(monkeypatch, stub, files=[id_file(MATRIX, imdb="tt0133093")])["results"][0]

    assert stub.searches == 0
    assert result["metadata"]["tmdbid"] == 603
    assert result["pinned"] is False                       # evidence, never a pin
    assert (result["decision"], result["reason_codes"]) == ("confirmed", [])


def test_a_tmdb_id_in_the_name_needs_no_lookup_at_all(monkeypatch):
    stub = matrix_catalogue()

    result = match_north(monkeypatch, stub, files=[id_file(
        "/media/movies/The Matrix (1999) {tmdb-603}.mkv", tmdb=603)])["results"][0]

    assert stub.searches == 0 and stub.detail_requests == [603]
    assert result["new_name"] == "The Matrix (1999).mkv"


def test_the_id_wins_even_when_the_name_carries_no_year(monkeypatch):
    stub = matrix_catalogue()

    result = match_north(monkeypatch, stub, files=[id_file(
        "/media/movies/The Matrix [imdbid-tt0133093].mkv", year=None, imdb="tt0133093")])["results"][0]

    assert stub.searches == 0
    assert result["metadata"]["year"] == 1999 and result["decision"] == "confirmed"


def test_an_id_does_not_excuse_a_year_that_names_another_release(monkeypatch):
    """Evidence, not a pin: the checks a pick is exempt from still apply."""
    stub = matrix_catalogue()

    result = match_north(monkeypatch, stub, files=[id_file(
        "/media/movies/The Matrix (2021) [imdbid-tt0133093].mkv", year=2021,
        imdb="tt0133093")])["results"][0]

    assert result["reason_codes"] == ["year_conflict"]
    assert result["decision"] == "review"


def test_two_folders_with_different_ids_never_share_an_answer(monkeypatch):
    stub = IdAwareTMDb(Film(949, "Heat", 1995), Film(1000, "Heat", 1986),
                       imdb_ids={949: "tt0113277", 1000: "tt0091183"})
    files = [id_file("/media/movies/Heat {imdb-tt0113277}/Heat.mkv", "Heat", None, imdb="tt0113277"),
             id_file("/media/movies/Heat {imdb-tt0091183}/Heat.mkv", "Heat", None, imdb="tt0091183")]

    data = match_north(monkeypatch, stub, files=files)
    by_folder = {Path(r["original"]).parent.name: r for r in data["results"]}

    assert stub.searches == 0 and "selections" not in data
    assert by_folder["Heat {imdb-tt0113277}"]["metadata"]["tmdbid"] == 949
    assert by_folder["Heat {imdb-tt0091183}"]["metadata"]["tmdbid"] == 1000


def test_a_pick_for_one_id_group_leaves_the_other_alone(monkeypatch):
    stub = IdAwareTMDb(Film(949, "Heat", 1995), Film(1000, "Heat", 1986),
                       imdb_ids={949: "tt0113277", 1000: "tt0091183"})
    files = [id_file("/media/movies/a/Heat.mkv", "Heat", None, imdb="tt0113277"),
             id_file("/media/movies/b/Heat.mkv", "Heat", None, imdb="tt0091183")]
    first_group = main.context_key("Heat", "movie", None) + "#imdb:tt0113277"

    data = match_north(monkeypatch, stub, files=files, selected_movie_id="1000",
                       selected_movie_source="tmdb", selected_group=first_group)
    by_folder = {Path(r["original"]).parent.name: r for r in data["results"]}

    assert by_folder["a"]["pinned"] is True and by_folder["a"]["metadata"]["tmdbid"] == 1000
    assert by_folder["b"]["pinned"] is False and by_folder["b"]["metadata"]["tmdbid"] == 1000


def test_a_folder_id_that_contradicts_the_files_is_held(monkeypatch):
    stub = matrix_catalogue()
    conflicted = dict(id_file(MATRIX, imdb="tt0133093"),
                      provider_id_conflict={"imdb": "tt9999999"})

    result = match_north(monkeypatch, stub, files=[conflicted])["results"][0]

    assert result["matched"] is True and result["decision"] == "review"
    assert result["reason_codes"] == ["id_conflict"]
    assert "its folder carries a different id" in result["reason"]


def test_an_id_that_cannot_be_found_leaves_the_title_search_as_a_suggestion(monkeypatch):
    stub = matrix_catalogue()

    result = match_north(monkeypatch, stub, files=[id_file(
        "/media/movies/The Matrix (1999) [imdbid-tt7777777].mkv", imdb="tt7777777")])["results"][0]

    assert stub.searches > 0                               # the text fallback ran
    assert result["matched"] is True and result["metadata"]["tmdbid"] == 603
    assert (result["decision"], result["reason_codes"]) == ("review", ["id_unresolved"])
    assert "tt7777777" in result["reason"] and "title search" in result["reason"]


def test_an_id_with_no_provider_to_ask_degrades_to_an_ordinary_miss(monkeypatch):
    class Off(StubTMDb):
        enabled = False

    result = match_north(monkeypatch, Off(), files=[id_file(MATRIX, tmdb=603)])["results"][0]

    assert result["matched"] is False
    assert "No metadata source configured" in result["reason"]


class ShowById(StubTMDb):
    """Breaking Bad, reachable by id only: every title search is counted."""

    def __init__(self):
        self.searches = 0

    async def search_tv(self, query, year=None):
        self.searches += 1
        return []

    async def find_by_imdb_id(self, imdb_id):
        return {"tv_results": [{"id": 1396}]} if imdb_id == "tt0903747" else {}


def show_file(season=1, episode=1, **ids):
    name = f"Breaking Bad - S{season:02d}E{episode:02d}.mkv"
    return dict(episode_file(path=f"/media/tv/Breaking Bad [imdbid-tt0903747]/Season 01/{name}"),
                season=season, episode=episode, provider_ids=ids)


def test_a_show_id_on_the_folder_fetches_the_show_without_a_search(monkeypatch):
    stub = ShowById()
    monkeypatch.setattr(main, "tmdb", stub)

    result = run_match(files=[show_file(imdb="tt0903747")], datasource="tmdb",
                       template="{n} - {s00e00} - {t}")["results"][0]

    assert stub.searches == 0
    assert result["new_name"] == "Breaking Bad - S01E01 - Pilot.mkv"
    assert result["pinned"] is False and result["decision"] == "confirmed"


def test_a_show_id_does_not_make_an_episode_that_is_not_there_exist(monkeypatch):
    monkeypatch.setattr(main, "tmdb", ShowById())

    result = run_match(files=[show_file(episode=9, imdb="tt0903747")],
                       datasource="tmdb")["results"][0]

    assert result["matched"] is False
    assert result["reason_codes"] == ["episode_missing"]


def test_a_film_id_on_a_file_that_looks_like_an_episode_is_held(monkeypatch):
    stub = matrix_catalogue()
    episode = dict(episode_file(path="/media/tv/The.Matrix.S01E01.mkv"),
                   clean_name="The Matrix", provider_ids={"imdb": "tt0133093"})

    result = match_north(monkeypatch, stub, files=[episode])["results"][0]

    assert result["reason_codes"] == ["id_conflict"]
    assert "the id is a film's" in result["reason"]


def test_a_pick_made_now_outranks_an_id_in_the_name(monkeypatch):
    stub = IdAwareTMDb(Film(603, "The Matrix", 1999), Film(604, "The Matrix Reloaded", 2003),
                       imdb_ids={603: "tt0133093"})

    result = match_north(monkeypatch, stub, files=[id_file(MATRIX, imdb="tt0133093")],
                         selected_movie_id="604", selected_movie_source="tmdb")["results"][0]

    assert result["pinned"] is True and result["metadata"]["tmdbid"] == 604


# ── CS-017: one worker and several give the same answer ──────────────────

def many_groups(monkeypatch, workers):
    """Eight films. The first is the slowest to answer and the last the
    fastest, so with several workers they finish in roughly reverse order.
    Two are ambiguous, one fails and one is not in the catalogue."""
    from tests.test_provider_failures import TitledFilms, http_error, match_titles

    titles = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel"]
    provider = TitledFilms(
        [title for title in titles if title != "Golf"],
        latency={title: 0.002 * (len(titles) - index) for index, title in enumerate(titles)},
        failures={"Delta": http_error(503)},
        twins={"Bravo", "Foxtrot"})
    progress = {}
    data = match_titles(monkeypatch, provider, titles, workers, progress)
    return titles, provider, progress, data


def test_one_worker_and_several_give_the_same_rows_questions_and_errors(monkeypatch):
    titles, _, _, alone = many_groups(monkeypatch, workers=1)
    _, provider, _, together = many_groups(monkeypatch, workers=4)

    assert provider.peak > 1                                  # they really did overlap
    assert together == alone
    assert [row["filename"].split(".")[0] for row in together["results"]] == titles
    assert [question["group_name"] for question in together["selections"]] == ["Bravo", "Foxtrot"]


def test_every_file_is_answered_exactly_once(monkeypatch):
    titles, _, progress, data = many_groups(monkeypatch, workers=4)

    assert sorted(row["original"] for row in data["results"]) == sorted(
        f"/m/{title}.{2000 + index}.mkv" for index, title in enumerate(titles))
    assert (progress["current"], progress["total"]) == (len(titles), len(titles))


def test_a_pick_made_while_groups_run_together_is_remembered_once(monkeypatch, tmp_path):
    """The coordinator writes the store; the groups only say what was picked."""
    from tests.test_provider_failures import FilmProvider, TitledFilms, titled_file
    from app.core.aliases import context_key, load_aliases

    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    titles = ["Alpha", "Bravo", "Charlie", "Delta"]

    class Picked(TitledFilms):
        async def get_movie_details(self, movie_id):
            return {"id": movie_id, "title": "Bravo", "release_date": "2001-05-05",
                    "imdb_id": None, "belongs_to_collection": None}

    saves = []
    real_save = main.save_alias
    monkeypatch.setattr(main, "save_alias",
                        lambda *args: saves.append(args[0]) or real_save(*args))
    monkeypatch.setattr(main, "tmdb", Picked(titles))
    monkeypatch.setattr(main, "omdb", FilmProvider(enabled=False))
    monkeypatch.setattr(main, "MATCH_GROUP_WORKERS", 4)
    provider_cache.clear()
    files = [titled_file(title, index) for index, title in enumerate(titles)]
    token = context_key("Bravo", "movie", 2001, None)

    data = asyncio.run(main._match_files_impl(main.MatchRequest(
        files=files, datasource="tmdb", selected_group=token,
        selected_movie_id="1001", selected_movie_source="tmdb"), progress={}))

    assert saves == ["Bravo"]
    assert token in load_aliases()
    assert [row["pinned"] for row in data["results"]] == [False, True, False, False]


# ── CS-020: one file's episode, chosen by a person ───────────────────────
#
# A wrongly numbered file could only be fixed by shifting its whole group or
# typing a name. A correction rides on the file: provider, show and the
# chosen positions, checked here each time it is used.

from app.core import aliases, corrections, decision, episode_orders   # noqa: E402

SEASONS = {
    1: ["Pilot", "Cat's in the Bag", "And the Bag's in the River", "Cancer Man"],
    2: ["Seven Thirty-Seven", "Grilled"],
}


class SeasonsTMDb(StubTMDb):
    def __init__(self):
        self.searches = 0

    async def get_tv_details(self, tv_id):
        return {"name": "Breaking Bad", "first_air_date": "2008-01-20", "poster_path": "/p.jpg",
                "seasons": [{"season_number": number} for number in SEASONS]}

    async def get_tv_season(self, tv_id, season):
        return [StubTMDbEpisode(season, index, title)
                for index, title in enumerate(SEASONS.get(season, []), start=1)]

    async def search_tv(self, query, year=None):
        from app.api.tmdb import TMDbResult
        self.searches += 1
        return [TMDbResult(id=1396, title="Breaking Bad", year=2008, media_type="tv")]


@pytest.fixture
def seasons(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    stub = SeasonsTMDb()
    monkeypatch.setattr(main, "tmdb", stub)
    return stub


def numbered(episode, season=1, size=1000, **extra):
    media = Path.cwd() / f"Breaking.Bad.S{season:02d}E{episode:02d}.mkv"
    if not media.exists():
        media.write_bytes(b"x" * size)
    path = str(media)
    if "correction" in extra and isinstance(extra["correction"], dict):
        extra["correction"] = {**extra["correction"], "version": corrections.file_version(media.stat())}
    return {"path": path, "filename": Path(path).name, "media_type": "series",
            "clean_name": "Breaking Bad", "season": season, "episode": episode,
            "year": None, "size": size, **extra}


def choice(*positions, show_id="1396", datasource="tmdb", size=1000):
    return {"datasource": datasource, "show_id": show_id,
            "positions": [list(position) for position in positions], "size": size}


def by_name(data):
    return {row["filename"]: row for row in data["results"]}


def test_one_of_three_episodes_is_corrected_and_its_siblings_are_untouched(seasons):
    """The middle file is really S02E01. The other two keep the answer, the
    path and the decision they had."""
    files = [numbered(1), numbered(2), numbered(3)]
    before = by_name(run_match(files=files, datasource="tmdb"))

    files[1] = numbered(2, correction=choice((2, 1)))
    after = by_name(run_match(files=files, datasource="tmdb"))

    fixed = after["Breaking.Bad.S01E02.mkv"]
    assert fixed["new_name"] == "Breaking Bad - S02E01 - Seven Thirty-Seven.mkv"
    assert (fixed["metadata"]["season"], fixed["metadata"]["episode"]) == (2, 1)
    assert fixed["pinned"] is True and fixed["decision"] == decision.CONFIRMED
    for sibling in ("Breaking.Bad.S01E01.mkv", "Breaking.Bad.S01E03.mkv"):
        assert after[sibling] == before[sibling]


def test_the_detected_position_and_the_chosen_one_are_kept_apart(seasons):
    file = numbered(2, correction=choice((2, 1)))

    row = run_match(files=[file], datasource="tmdb")["results"][0]

    assert row["corrected"]["positions"] == [[2, 1]]
    assert row["corrected"]["detected"] == "S01E02"
    assert row["metadata"]["corrected_from"] == "S01E02"
    assert (file["season"], file["episode"]) == (1, 2)        # the scan's own numbers stand


def test_a_two_part_file_is_named_for_the_run_that_was_chosen(seasons):
    file = numbered(1, episode_end=2, correction=choice((1, 3), (1, 4)))

    row = run_match(files=[file], datasource="tmdb",
                    template="{n} - {s00e00} - {t}")["results"][0]

    assert row["matched"] is True
    assert row["new_name"].startswith("Breaking Bad - S01E03-E04 - ")
    assert (row["metadata"]["episode"], row["metadata"]["episode_end"]) == (3, 4)


def test_a_single_file_can_be_made_a_range_and_a_range_a_single_file(seasons):
    widened = run_match(files=[numbered(1, correction=choice((1, 1), (1, 2)))],
                        datasource="tmdb")["results"][0]
    narrowed = run_match(files=[numbered(1, episode_end=2, correction=choice((1, 4)))],
                         datasource="tmdb")["results"][0]

    assert widened["metadata"]["episode_end"] == 2
    assert narrowed["new_name"] == "Breaking Bad - S01E04 - Cancer Man.mkv"
    assert not narrowed["metadata"].get("episode_end")


@pytest.mark.parametrize("positions", [
    [(1, 1), (1, 3)],            # a gap
    [(1, 4), (2, 1)],            # across a season boundary
])
def test_episodes_that_are_not_one_run_stay_held_and_say_why(seasons, positions):
    row = run_match(files=[numbered(1, correction=choice(*positions))],
                    datasource="tmdb")["results"][0]

    assert row["matched"] is False and row["new_path"] is None
    assert row["reason_codes"] == [decision.RANGE_INVALID]
    assert "not one continuous run" in row["reason"]
    assert corrections.label(positions[0]) in row["reason"]
    assert row["corrected"]["positions"] == [list(position) for position in positions]


def test_an_episode_the_show_does_not_have_is_refused(seasons):
    row = run_match(files=[numbered(1, correction=choice((1, 9)))],
                    datasource="tmdb")["results"][0]

    assert row["matched"] is False
    assert row["reason_codes"] == [decision.EPISODE_MISSING]


def test_a_run_reaching_past_the_season_is_refused_whole(seasons):
    row = run_match(files=[numbered(1, correction=choice((1, 4), (1, 5)))],
                    datasource="tmdb")["results"][0]

    assert row["matched"] is False
    assert decision.RANGE_INCOMPLETE in row["reason_codes"]


@pytest.mark.parametrize("broken", [
    {"datasource": "imdb", "show_id": "1396", "positions": [[1, 1]]},
    {"datasource": "tmdb", "show_id": "", "positions": [[1, 1]]},
    {"datasource": "tmdb", "show_id": "1396", "positions": []},
    {"datasource": "tmdb", "show_id": "1396", "positions": [[1, 0]]},
    {"datasource": "tmdb", "show_id": "1396", "positions": [[1, 1, 1]]},
    {"datasource": "tmdb", "show_id": "1396", "positions": [[True, 1]]},
    {"datasource": "tmdb", "show_id": "1396", "positions": [[1, 1]] * 51},
    "S01E01", None,
])
def test_something_that_is_not_a_correction_is_ignored(seasons, broken):
    assert corrections.clean(broken) is None

    row = run_match(files=[numbered(1, correction=broken)], datasource="tmdb")["results"][0]

    assert row["new_name"] == "Breaking Bad - S01E01 - Pilot.mkv" and "corrected" not in row


def test_a_correction_is_stored_in_one_bounded_shape():
    cleaned = corrections.clean({"datasource": "tmdb", "show_id": 1396, "size": 12,
                                 "positions": [[1, 4], [1, 3], [1, 3]],
                                 "note": "x" * 10_000})

    assert cleaned == {"datasource": "tmdb", "show_id": "1396",
                       "positions": [[1, 3], [1, 4]], "size": 12}


def test_a_correction_made_for_a_file_that_has_been_replaced_is_not_used(seasons):
    """Same path, another file: the choice was about the old one."""
    file = numbered(2, size=2222, correction=choice((2, 1), size=1000))

    row = run_match(files=[file], datasource="tmdb")["results"][0]

    assert row["correction_outdated"] is True and "corrected" not in row
    assert row["new_name"] == "Breaking Bad - S01E02 - Cat's in the Bag.mkv"


def test_a_correction_is_not_remembered_for_the_title_and_searches_nothing(seasons):
    run_match(files=[numbered(2, correction=choice((2, 1)))], datasource="tmdb")

    assert aliases.load_aliases() == {}
    assert seasons.searches == 0                      # the show was named, not looked for


def test_the_shows_active_order_is_neither_applied_to_nor_changed_by_a_correction(seasons):
    episode_orders.save_order("tmdb", "1396", "DVD order",
                              [{"from": "S01E01", "season": 1, "episode": 2},
                               {"from": "S01E03", "season": 1, "episode": 1}], activate=True)
    stored = episode_orders.for_show("tmdb", "1396")

    rows = by_name(run_match(files=[numbered(1), numbered(3, correction=choice((1, 3)))],
                             datasource="tmdb", selected_show_id="1396"))

    assert rows["Breaking.Bad.S01E01.mkv"]["metadata"]["episode"] == 2      # sibling: by the order
    corrected = rows["Breaking.Bad.S01E03.mkv"]
    assert corrected["metadata"]["episode"] == 3                             # as chosen, aired
    assert corrected["metadata"]["episode_order"] is None
    assert episode_orders.for_show("tmdb", "1396") == stored


def test_a_subtitle_follows_the_corrected_video(seasons):
    video = numbered(2, correction=choice((2, 1)))
    subtitle = {**numbered(2), "path": str(Path(video["path"]).with_suffix(".en.srt")),
                "filename": "Breaking.Bad.S01E02.en.srt"}

    rows = by_name(run_match(files=[video, subtitle], datasource="tmdb"))

    assert rows["Breaking.Bad.S01E02.en.srt"]["new_name"] == (
        "Breaking Bad - S02E01 - Seven Thirty-Seven.en.srt")


def test_two_files_corrected_onto_one_episode_are_reported_as_a_conflict(seasons):
    files = [numbered(1), numbered(2, correction=choice((1, 1)))]

    data = run_match(files=files, datasource="tmdb")

    assert len(data["conflicts"]) == 1
    assert data["conflicts"][0]["type"] == "duplicate_destination"


def test_a_correction_can_name_a_show_on_the_other_provider(seasons, monkeypatch):
    class Show:
        id, name, year, image_url, imdb_id = 169, "Breaking Bad", 2008, None, "tt0903747"

    class TVmaze:
        async def get_show(self, show_id):
            return Show()

        async def get_episodes(self, show_id):
            return [StubTMDbEpisode(2, 1, "Seven Thirty-Seven")]

    monkeypatch.setattr(main, "tvmaze", TVmaze())

    row = run_match(files=[numbered(2, correction=choice((2, 1), show_id="169",
                                                         datasource="tvmaze"))],
                    datasource="tmdb")["results"][0]

    assert row["matched"] is True and row["metadata"]["datasource"] == "tvmaze"
    assert row["metadata"]["tmdbid"] in ("", None)            # a TVmaze id is not a TMDb id


def test_reverting_is_sending_the_file_without_its_correction(seasons):
    file = numbered(2, correction=choice((2, 1)))
    run_match(files=[file], datasource="tmdb")

    reverted = {key: value for key, value in file.items() if key != "correction"}
    row = run_match(files=[reverted], datasource="tmdb")["results"][0]

    assert row["new_name"] == "Breaking Bad - S01E02 - Cat's in the Bag.mkv"
    assert "corrected" not in row and "corrected_from" not in row["metadata"]


def test_the_picker_lists_every_episode_of_the_show_in_order(seasons):
    listed = asyncio.run(main.list_episodes(datasource="tmdb", show_id="1396"))

    assert listed["show"] == "Breaking Bad"
    assert [(e["season"], e["episode"]) for e in listed["episodes"]] == [
        (1, 1), (1, 2), (1, 3), (1, 4), (2, 1), (2, 2)]
    assert listed["episodes"][4]["title"] == "Seven Thirty-Seven"
    assert listed["episodes"][0]["air_date"] == "2008-01-20"


def test_the_picker_refuses_a_show_it_cannot_address_and_reports_a_provider_failure(seasons,
                                                                                    monkeypatch):
    with pytest.raises(main.HTTPException) as refused:
        asyncio.run(main.list_episodes(datasource="tmdb", show_id="../etc"))
    assert refused.value.status_code == 400

    async def down(tv_id):
        raise RuntimeError("no route to provider")

    monkeypatch.setattr(seasons, "get_tv_details", down)
    with pytest.raises(main.HTTPException) as failed:
        asyncio.run(main.list_episodes(datasource="tmdb", show_id="1396"))
    assert failed.value.status_code == 502


def test_history_keeps_what_the_file_was_corrected_from(seasons):
    row = run_match(files=[numbered(1, episode_end=2, correction=choice((1, 3), (1, 4)))],
                    datasource="tmdb")["results"][0]

    kept = main._history_metadata(row["metadata"])

    assert (kept["episode"], kept["episode_end"], kept["corrected_from"]) == (3, 4, "S01E01")


# ── The decision travels with its reason, for every caller ───────────────

def test_a_weak_suggestion_is_returned_with_a_decision_and_a_sentence(monkeypatch):
    from app.api.tmdb import TMDbResult

    class Loose(StubTMDb):
        async def search_movie(self, query, year=None):
            return [TMDbResult(id=1, title="Glass Harbor Lights Of Winter", year=2014,
                               media_type="movie")]

    monkeypatch.setattr(main, "tmdb", Loose())
    monkeypatch.setattr(main.omdb, "enabled", False, raising=False)
    row = run_match(files=[movie_file(clean_name="Glass", year=2014, path="/m/Glass.2014.mkv")],
                    datasource="tmdb")["results"][0]

    assert row["matched"] is True and row["decision"] == decision.REVIEW
    assert row["reason_codes"] == [decision.BELOW_FLOOR]
    assert row["decision_reason"].startswith("Confidence 0.")
    assert "below the review threshold" in row["decision_reason"]


def test_a_confirmed_match_carries_no_reason(seasons):
    row = run_match(files=[numbered(1)], datasource="tmdb")["results"][0]

    assert row["decision"] == decision.CONFIRMED and row["decision_reason"] is None


def test_picking_the_show_does_not_confirm_an_episode_it_does_not_have(seasons):
    """The pick answers "which show". Whether the show has S01E09 is a
    different question, and the answer is no."""
    row = run_match(files=[numbered(9)], datasource="tmdb", selected_show_id=1396)["results"][0]

    assert row["matched"] is False and row["decision"] == decision.UNMATCHED
    assert row["reason_codes"] == [decision.EPISODE_MISSING]
    assert "S01E09" in row["decision_reason"]


def test_a_held_video_explains_its_subtitle_too(seasons):
    video = numbered(9)
    subtitle = {**numbered(9), "path": str(Path(video["path"]).with_suffix(".en.srt")),
                "filename": "Breaking.Bad.S01E09.en.srt"}

    rows = by_name(run_match(files=[video, subtitle], datasource="tmdb", selected_show_id=1396))

    assert rows["Breaking.Bad.S01E09.en.srt"]["decision"] != decision.CONFIRMED
    assert rows["Breaking.Bad.S01E09.en.srt"]["decision_reason"]


@pytest.mark.parametrize("series", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("local", ["folder", "nfo"])
@pytest.mark.parametrize("stored", [False, True])
def test_local_id_disagreements_follow_only_their_video(monkeypatch, tmp_path, series, reverse, local, stored):
    stub = ShowById() if series else matrix_catalogue()
    monkeypatch.setattr(main, "tmdb", stub)
    monkeypatch.setenv(main.match_store.ENABLE_KEY, "1" if stored else "0")
    monkeypatch.delenv("TMDB_LANGUAGE", raising=False)
    videos, subtitles = [], []
    for name in ("clean", "held"):
        folder = tmp_path / name
        folder.mkdir()
        path = folder / ("Breaking.Bad.S01E01.mkv" if series else "The.Matrix.1999.mkv")
        path.write_bytes(name.encode())
        video = (dict(episode_file(str(path)), provider_ids={"tmdb": 1396})
                 if series else id_file(str(path), tmdb=603))
        videos.append(video)
        sub = path.with_suffix(".en.srt")
        sub.touch()
        subtitles.append({"path": str(sub), "filename": sub.name})
    template = "{n} - {s00e00} - {t}" if series else "{n} ({y})"
    if stored:
        clean = run_match(files=videos, datasource="tmdb", template=template)["results"]
        records = [{"path": r["original"], "metadata": r["metadata"],
                    "fingerprint": main.describe_path(Path(r["original"]))} for r in clean]
        assert main.match_store.remember(records, "") == 2
        provider_cache.clear()
    videos[1].update(provider_id_conflict={"tmdb": 111}, provider_id_conflict_source=local)
    files = videos + subtitles
    rows = run_match(files=files[::-1] if reverse else files, datasource="tmdb",
                     template=template)["results"]
    assert len(rows) == 4
    for row in rows:
        held = Path(row["original"]).parent.name == "held"
        assert row["decision"] == ("review" if held else "confirmed")
        assert ("id_conflict" in row["reason_codes"]) == held
        assert main.decision.eligible(row, 0) != held
        if row.get("is_subtitle"):
            assert ("companion_held" in row["reason_codes"]) == held
        elif stored:
            assert row.get("reused")
    assert stub.searches == 0
    if not series:
        assert stub.detail_requests == [603]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("local", ["Movie", "OtherRelease", "missing"])
def test_local_video_owns_captions_even_without_a_destination(reverse, local):
    stem = "Movie" if local == "missing" else local
    a, held = video(f"/A/{stem}.mkv", "Show", None, 1, 2)
    held.update(matched=False, reason="No candidate", score=0)
    b, found = video("/B/Movie.mkv", "Show", "/B/B.mkv", 1, 2)
    subs = [subtitle(f"/A/Movie.{lang}.srt", "Show", 1, 2) for lang in ("eng", "fr")]
    results = [found] if local == "missing" else [held, found]
    if reverse:
        results.reverse()
    rows, unpaired = paired(subs, [b, a] if reverse else [a, b], results)
    main._apply_decisions(results)
    assert not unpaired and len(rows) == 2
    for row in rows.values():
        assert row["companion"] == a["path"] and row["new_path"] is None
    assert [r["original"] for r in results if main.decision.eligible(r, 0.60)] == [b["path"]]


def test_held_and_matched_local_videos_tie():
    a, held = video("/A/Movie.mkv", "Movie", None)
    held.update(matched=False)
    b, found = video("/A/Movie.avi", "Movie", "/B/B.avi")
    rows, _ = paired([subtitle("/A/Movie.en.srt", "Movie")], [a, b], [held, found])
    assert rows["/A/Movie.en.srt"]["reason_codes"] == [main.decision.COMPETING_CANDIDATES]


def test_default_film_template_cli_api_and_browser(tmp_path):
    import re
    from app import cli
    folder = tmp_path / "films"
    folder.mkdir()
    for suffix in ("", ".CD1", ".CD2"):
        (folder / f"Inception.2010{suffix}.mkv").touch()
    html = (Path(main.__file__).parent / "static/index.html").read_text()
    fresh = re.search(r'id="template"[^>]*value="([^"]+)"', html)[1]
    film = re.search(r'data-template="([^"]+)"[^>]*>Film</button>', html)[1]
    api = asyncio.run(main.get_templates())["movie"]
    for template in (None, api, fresh, film):
        args = ["match", str(folder), "--movie-id", "tt1375666", "--movie-source", "omdb", "--json"]
        if template:
            args.extend(["--template", template])
        data, code = cli._match(cli.build_parser().parse_args(args))
        assert code == cli.EXIT_OK
        assert sorted(r["new_name"] for r in data["results"]) == [
            "Inception (2010) - Part 1.mkv", "Inception (2010) - Part 2.mkv",
            "Inception (2010).mkv"]


@pytest.mark.parametrize("change", ["same-size", "no-size", "missing-row-size", "legacy", "unchanged"])
def test_open_correction_checks_disk_at_rematch(tmp_path, seasons, change):
    path = tmp_path / "Breaking.Bad.S01E02.mkv"
    path.write_bytes(b"first")
    entry = main._file_entry(path)
    entry["correction"] = choice((2, 1), size=5)
    if change != "legacy":
        entry["correction"]["version"] = entry.get("file_version")
    if change == "same-size":
        other = tmp_path / "other"
        other.write_bytes(b"other")
        other.replace(path)
    if change == "no-size":
        entry["correction"].pop("size")
    if change == "missing-row-size":
        entry.pop("size")
    row = run_match(files=[entry], datasource="tmdb")["results"][0]
    if change == "unchanged":
        assert row["corrected"]["positions"] == [[2, 1]]
    else:
        assert row["correction_outdated"] and "corrected" not in row
        assert row["metadata"]["season"] == 1


def test_replaced_corrected_video_holds_paired_subtitle_on_rematch(tmp_path, seasons):
    video = tmp_path / "Breaking.Bad.S01E02.mkv"
    sub = video.with_suffix(".en.srt")
    video.write_bytes(b"first")
    sub.write_text("subtitles")
    entry = main._file_entry(video)
    entry["correction"] = {**choice((2, 1), size=5), "version": entry["file_version"]}
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"other")
    replacement.replace(video)
    results = run_match(files=[entry, main._file_entry(sub)], datasource="tmdb")["results"]
    subtitle = next(row for row in results if row["original"] == str(sub))
    assert subtitle["companion"] == str(video)
    assert subtitle.get("stale") and subtitle.get("plan_error")
