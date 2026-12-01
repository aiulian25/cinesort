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
    """What the UI posts after subtracting 100 from absolute numbering."""
    files = [dict(episode_file(path=f"/media/tv/Show.10{n}.mkv"), season=1, episode=n)
             for n in (1, 2)]
    data = run_match(files=files, datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")

    assert [r["new_name"] for r in data["results"]] == [
        "Breaking Bad - S01E01 - Pilot.mkv", "Breaking Bad - S01E01 - Pilot.mkv"]


def test_a_shift_onto_a_nonexistent_episode_scores_far_below_the_gate():
    """A wrong shift does not fail loudly — the matcher still names the file
    from the nearest episode. What protects the user is the SCORE: the sxe
    metric goes negative, the result lands at ~0.2, and both the weak-match
    warning (0.4) and the auto-rename gate (0.6) catch it, so a watch folder
    will never act on it."""
    shifted = dict(episode_file(), season=5, episode=5)
    data = run_match(files=[shifted], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template="{n} - {s00e00} - {t}")
    result = data["results"][0]

    assert result["score"] < main.DEFAULT_LOW_CONFIDENCE
    sxe = next(c for c in result["score_detail"] if c["metric"] == "sxe")
    assert sxe["value"] < 0        # an explicit season/episode contradiction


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
