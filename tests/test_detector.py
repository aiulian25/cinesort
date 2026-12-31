"""Detection guards — the filename→title seam where F8 and F15 live.

Every case here is a real filename shape, not a synthetic one: the review that
prompted these tests measured a heavy-noise release scoring 0.597 against its
own exact title, which slipped under the 0.6 plausibility floor and let TMDb
list order pick the wrong remake year.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.detector import (   # noqa: E402
    MediaType, clean_name, detect, extract_part, extract_subtitle_lang_tag,
    parse_music_info,
    infer_from_folders, is_sample_or_extra, normalize_subtitle_tag,
    parse_episode_info, season_from_folder,
)
from app.core.matcher import name_similarity                 # noqa: E402


# ── The four names from the review ────────────────────────────────────────

@pytest.mark.parametrize("filename, expected_clean, expected_year", [
    # Reported case, with the year present.
    ("Masters.of.the.Universe.2026.Hybrid.2160p.WEB-DL.DV.HDR.DDP5.1.Atmos.H265-AOC.mkv",
     "Masters of the Universe", 2026),
    # Same release with no year: the noise used to survive into the query.
    ("Masters.of.the.Universe.Hybrid.2160p.WEB-DL.DV.HDR.DDP5.1.Atmos.H265-AOC.mkv",
     "Masters of the Universe", None),
    # A bare IMDb-id stem — nothing to detect, must not invent anything.
    ("tt9887687.mkv", "tt9887687", None),
    # Long multi-clause title must survive intact.
    ("The.Lord.of.the.Rings.The.War.of.the.Rohirrim.2024.2160p.WEB-DL.DDP5.1.Atmos.DV.HDR.H.265-FLUX.mkv",
     "The Lord of the Rings The War of the Rohirrim", 2024),
])
def test_review_filenames(filename, expected_clean, expected_year):
    det = detect(Path("/media/movies") / filename)
    assert det.clean_name == expected_clean
    assert det.year == expected_year
    assert det.media_type is MediaType.MOVIE


def test_heavy_noise_title_scores_high_enough_to_prompt():
    """F8: the measured failure was 0.597 — under the 0.6 remake-prompt floor,
    so the prompt was skipped and a 1987/2026 tie broke on provider order."""
    noisy = ("Masters.of.the.Universe.GERMAN.DL.MULTi.Hybrid.2160p."
             "WEB-DL.HDR10Plus.DV.HEVC-AOC.mkv")
    similarity = name_similarity(clean_name(noisy), "Masters of the Universe")
    assert similarity >= 0.6, f"regressed below the remake-prompt floor: {similarity}"


# ── One case per noise token added in Step 7 ──────────────────────────────

@pytest.mark.parametrize("filename", [
    "Some.Title.Hybrid.1080p.WEB-DL.mkv",
    "Some.Title.REMUX.2160p.BluRay.mkv",
    "Some.Title.HDR10Plus.2160p.WEB-DL.mkv",
    "Some.Title.HDR10.2160p.WEB-DL.mkv",
    "Some.Title.GERMAN.DL.1080p.BluRay.mkv",
    "Some.Title.iTALiAN.BDRip.mkv",
    "Some.Title.VOSTFR.1080p.WEB.mkv",
    "Some.Title.TRUEFRENCH.1080p.BluRay.mkv",
    "Some.Title.SUBBED.720p.HDTV.mkv",
])
def test_release_noise_is_stripped(filename):
    assert clean_name(filename) == "Some Title"


# ── Guards: the same regexes must not eat real titles ─────────────────────

@pytest.mark.parametrize("filename, expected", [
    # Language words inside genuine titles — the reason those patterns are
    # case-SENSITIVE. Case-insensitively these become "The Job", "Kiss"…
    ("The.Italian.Job.2003.1080p.BluRay.x264-AMIABLE.mkv", "The Italian Job"),
    ("The.French.Connection.1971.1080p.BluRay-GROUP.mkv", "The French Connection"),
    ("The.Danish.Girl.2015.1080p.WEB-DL.mkv", "The Danish Girl"),
    ("French.Kiss.1995.1080p.mkv", "French Kiss"),
    # Hyphenated titles — the reason the trailing-group strip is guarded.
    # Unguarded it yields "Spider", "Ant", "X", "Mad Max" → "Mad".
    ("Spider-Man.mkv", "Spider Man"),
    ("Ant-Man.2015.1080p.BluRay-GROUP.mkv", "Ant Man"),
    ("X-Men.Days.of.Future.Past.2014.1080p.mkv", "X Men Days of Future Past"),
    ("Mad-Max.Fury.Road.2015.1080p.BluRay-GRP.mkv", "Mad Max Fury Road"),
    ("Wall-E.2008.1080p.BluRay.mkv", "Wall E"),
])
def test_real_titles_survive_cleaning(filename, expected):
    assert clean_name(filename) == expected


def test_trailing_group_stripped_only_for_scene_releases():
    """A no-year scene release loses its ALL-CAPS group; a bare hyphenated
    title keeps every word."""
    assert clean_name("Spider-Man.1080p.BluRay-SPARKS.mkv") == "Spider Man"
    assert clean_name("Spider-Man.mkv") == "Spider Man"


# ── Detection of the other media shapes must not regress ──────────────────

@pytest.mark.parametrize("filename, media_type, season, episode", [
    ("Breaking.Bad.S01E01.1080p.BluRay.x264-GROUP.mkv", MediaType.SERIES, 1, 1),
    ("The.Wire.S03E05.720p.HDTV.mkv", MediaType.SERIES, 3, 5),
    ("Show.Name.1x05.HDTV.XviD-FQM.avi", MediaType.SERIES, 1, 5),
])
def test_series_detection(filename, media_type, season, episode):
    det = detect(Path("/media/tv") / filename)
    assert det.media_type is media_type
    assert (det.episode_info.season, det.episode_info.episode) == (season, episode)


def test_anime_absolute_numbering():
    det = detect(Path("/media/anime/[HorribleSubs] Anime Title - 42 [1080p].mkv"))
    assert det.episode_info.absolute == 42
    assert det.clean_name == "Anime Title"


def test_daily_show_date():
    det = detect(Path("/media/tv/The.Daily.Show.2024.03.05.1080p.WEB.mkv"))
    assert det.episode_info.date == "2024-03-05"
    assert det.clean_name == "The Daily Show"


def test_music_is_not_run_through_the_video_pipeline():
    det = detect(Path("/media/music/Artist - 03 - Song Title.mp3"))
    assert det.media_type is MediaType.MUSIC
    assert (det.artist, det.track, det.title) == ("Artist", 3, "Song Title")


# ── A release year must not end up inside the SEARCH TITLE ────────────────

@pytest.mark.parametrize("filename, expected_clean, expected_year", [
    # Reported live: "Lucky 2026" made TMDb fuzzy-return only "Lucky Luke",
    # a single result — so the wrong show was auto-picked with no prompt.
    ("Lucky.2026.S01E01.No.Shortcuts.2160p.ATVP.WEB-DL.mkv", "Lucky", 2026),
    ("Doctor.Who.2005.S01E01.720p.HDTV.mkv", "Doctor Who", 2005),
    ("The.4400.2021.S01E02.1080p.mkv", "The 4400", 2021),
])
def test_series_release_year_is_not_part_of_the_title(filename, expected_clean, expected_year):
    det = detect(Path("/media/tv") / filename)
    assert det.clean_name == expected_clean
    assert det.year == expected_year        # still available as the search filter


def test_a_show_titled_as_a_year_keeps_its_name():
    """Stripping a trailing year must not erase "1923" or "1883"."""
    assert detect(Path("/media/tv/1923.S01E01.1080p.WEB.mkv")).clean_name == "1923"


# ── A number IN THE TITLE must not be mistaken for the release year ───────

@pytest.mark.parametrize("filename, expected_clean, expected_year", [
    # YEAR_PATTERN matches any (19|20)\d{2}, so these numbers all look like
    # years. Picking the first match blindly cost the film its name: "1917",
    # "2046" and "2012" cleaned to an EMPTY title (which then fell back to the
    # parent folder), and "Blade Runner 2049" lost both its number and its
    # real year.
    ("Blade.Runner.2049.2017.2160p.UHD.BluRay.x265.mkv", "Blade Runner 2049", 2017),
    ("1917.2019.1080p.BluRay.x264-GROUP.mkv", "1917", 2019),
    ("2046.2004.1080p.BluRay.mkv", "2046", 2004),
    ("2012.2009.1080p.BluRay.x264.mkv", "2012", 2009),
    ("1984.1984.1080p.BluRay.mkv", "1984", 1984),
])
def test_title_numbers_are_not_treated_as_the_release_year(filename, expected_clean, expected_year):
    det = detect(Path("/media/movies") / filename)
    assert det.clean_name == expected_clean
    assert det.year == expected_year


def test_clean_name_and_extract_year_agree_on_which_year():
    """If they disagree the title keeps a year the provider search never
    filters by — the exact shape of the Blade Runner 2049 failure."""
    from app.core.detector import clean_name, extract_year
    f = "Blade.Runner.2049.2017.2160p.UHD.BluRay.x265.mkv"
    assert extract_year(f) == 2017
    assert "2049" in clean_name(f) and "2017" not in clean_name(f)


# ── F15: "ep"/"sp" must not match inside a word ───────────────────────────
#
# Both patterns lacked a left boundary, so any title containing "ep" or "sp"
# followed by digits parsed as an episode. classify_file() reads the PARENT
# FOLDER too, which turned one badly-named folder into a series label for
# every film inside it — and a film matched as a series never renames.

@pytest.mark.parametrize("name", [
    "Deep4K", "Deep.4K", "Step4", "sleep12", "Grep99", "Deep4K Rips",
    "Sleep.2023.1080p.WEB-DL",          # a real 2023 film, read as "Episode 2023"
    "Gasp.2019.1080p", "Crisp.2.2019", "Grasp.1.2020",   # pattern 9, "sp" mid-word
])
def test_ep_and_sp_do_not_match_inside_a_word(name):
    assert parse_episode_info(name) is None


@pytest.mark.parametrize("name", [
    "Show.EP01", "Show EP 02", "Show_ep03", "Episode 5 - Title",
    "Show.Episode.12", "Show.SP01", "Show - SP 02",
])
def test_separated_ep_and_sp_still_parse(name):
    assert parse_episode_info(name) is not None


def test_a_folder_named_deep4k_does_not_make_its_films_series():
    assert detect(Path("/media/Deep4K/Inception.2010.mkv")).media_type is MediaType.MOVIE
    assert detect(Path("/media/Movies/Sleep.2023.1080p.mkv")).media_type is MediaType.MOVIE


# ── F4: release samples and media-server extras ───────────────────────────
#
# A scene sample is the same title at 30-60 seconds: it matches the SAME
# record as the feature, so it either collides with it as a
# duplicate_destination or renames OVER it when the feature is not in the
# batch. The exclusion has to be narrow enough not to eat real films whose
# titles contain the word.

@pytest.mark.parametrize("path", [
    "/m/Movie.2010-GRP.sample.mkv",
    "/m/Movie.2010-sample.mkv",
    "/m/sample.mkv",
    "/m/Sample/sample.mkv",
    "/m/Movie (2010)/Featurettes/making-of.mkv",
    "/m/Movie (2010)/Extras/Deleted Scenes/cut.mkv",
    "/m/Show/Season 1/Trailers/teaser.mkv",
])
def test_samples_and_extras_are_recognised(path):
    assert is_sample_or_extra(Path(path)) is True


@pytest.mark.parametrize("path", [
    "/m/Movie (2010)/Movie.2010.mkv",
    "/m/Sample.This.2015.1080p.mkv",        # a real 2015 film
    "/m/Free.Samples.2012.1080p.mkv",       # a real 2012 film
    "/m/Movie (2010)/Sample Size.2020.mkv",
])
def test_real_titles_containing_the_word_are_kept(path):
    assert is_sample_or_extra(Path(path)) is False


def test_the_scanned_folder_itself_is_never_treated_as_extras():
    """Pointing the scanner AT an extras folder is an explicit instruction —
    only directories BELOW the scan root may exclude a file."""
    video = Path("/m/Movie (2010)/Featurettes/making-of.mkv")
    assert is_sample_or_extra(video, root=Path("/m/Movie (2010)/Featurettes")) is False
    assert is_sample_or_extra(video, root=Path("/m/Movie (2010)")) is True


def test_extras_are_caught_at_any_depth_below_the_root():
    assert is_sample_or_extra(Path("/m/TV/Show/Season 1/Extras/a/b/x.mkv"),
                              root=Path("/m/TV")) is True


# ── F1: folder-aware detection ────────────────────────────────────────────
#
# Plex/Jellyfin/Sonarr layouts put the title in the FOLDER and leave the
# filename carrying nothing but an episode number. Before this, every episode
# of such a season became its own one-file group named "Season 01" or "E01" —
# and a bare "E01.mkv" was classified as a MOVIE, which no manual pick could
# rescue.

@pytest.mark.parametrize("name, expected", [
    ("Season 01", 1), ("Season 1", 1), ("season 7", 7),
    ("S02", 2), ("Staffel 3", 3), ("Saison 2", 2), ("Temporada 5", 5),
    ("Specials", 0), ("Special", 0),
    ("Breaking Bad", None), ("Disc 1", None), ("Season", None), ("S", None),
])
def test_season_folder_names(name, expected):
    assert season_from_folder(name) == expected


@pytest.mark.parametrize("path, expected", [
    ("/media/tv/Breaking Bad (2008)/Season 01/S01E01.mkv", ("Breaking Bad", 2008, 1)),
    ("/media/tv/Breaking Bad/Season 1/E01.mkv", ("Breaking Bad", None, 1)),
    ("/media/tv/Doctor Who (2005)/Season 4/Disc 1/E03.mkv", ("Doctor Who", 2005, 4)),
    ("/media/tv/Show/Specials/S00E01.mkv", ("Show", None, 0)),
    ("/media/movies/Inception (2010)/Inception.2010.mkv", ("Inception", 2010, None)),
])
def test_infer_from_folders_reads_the_layout(path, expected):
    assert infer_from_folders(Path(path)) == expected


@pytest.mark.parametrize("path", ["/downloads/E01.mkv", "/media/tv/E01.mkv",
                                  "/media/Movies/01.mkv", "/srv/incoming/E01.mkv"])
def test_a_library_root_is_never_adopted_as_a_show_title(path):
    """"Downloads" is not a series. Naming one after the folder every
    unrelated file also sits in would group the whole staging area together."""
    assert infer_from_folders(Path(path))[0] is None


@pytest.mark.parametrize("path, name, year, season, episode", [
    ("/media/tv/Breaking Bad (2008)/Season 01/S01E01 - Pilot.mkv", "Breaking Bad", 2008, 1, 1),
    ("/media/tv/Breaking Bad/Season 1/E01.mkv", "Breaking Bad", None, 1, 1),
    ("/media/tv/Breaking Bad/Season 1/01.mkv", "Breaking Bad", None, 1, 1),
    ("/media/tv/Show Name/Staffel 3/E07.mkv", "Show Name", None, 3, 7),
    ("/media/tv/Show/S02/E11.mkv", "Show", None, 2, 11),
    ("/media/tv/Doctor Who (2005)/Season 4/Disc 1/E03.mkv", "Doctor Who", 2005, 4, 3),
    ("/media/tv/Show/Specials/S00E01.mkv", "Show", None, 0, 1),
])
def test_folder_layout_supplies_show_and_season(path, name, year, season, episode):
    result = detect(Path(path))
    assert result.media_type is MediaType.SERIES
    assert result.clean_name == name
    assert result.year == year
    assert (result.episode_info.season, result.episode_info.episode) == (season, episode)


@pytest.mark.parametrize("path, name, year", [
    ("/media/movies/Inception (2010)/Inception.2010.1080p.mkv", "Inception", 2010),
    ("/media/movies/Blade Runner 2049 (2017)/Blade.Runner.2049.2017.mkv", "Blade Runner 2049", 2017),
    ("/media/movies/300.mkv", "300", None),
    ("/media/movies/21.mkv", "21", None),
    ("/media/movies/Movies 2023/Some.Film.mkv", "Some Film", None),
])
def test_movies_are_untouched_by_the_folder_walk(path, name, year):
    """A bare number is an episode only inside a season folder — read anywhere
    else, "300" is a film, and "Movies 2023" must not lend it a year."""
    result = detect(Path(path))
    assert result.media_type is MediaType.MOVIE
    assert result.clean_name == name
    assert result.year == year
    assert result.episode_info is None


def test_a_named_episode_keeps_its_own_title():
    """The folder only fills a gap; it never overrides a filename that has a
    title of its own."""
    result = detect(Path("/media/tv/Wrong Folder Name/Season 1/Breaking Bad - S01E01 - Pilot.mkv"))
    assert result.clean_name == "Breaking Bad"


# ── F3: multi-part movies ─────────────────────────────────────────────────
#
# Two halves of one film render the SAME destination, so one of them ends up
# skipped or named "Movie (2010) (2).mkv" — which no media server stacks back
# into a single entry.

@pytest.mark.parametrize("filename, part", [
    ("Movie.2010.CD1.mkv", 1),
    ("Movie.2010.CD2.mkv", 2),
    ("Movie.2010.Part1.mkv", 1),
    ("Movie.2010.pt2.mkv", 2),
    ("Movie.2010.Disc.1.mkv", 1),
    ("Movie.2010.Disk 2.mkv", 2),
    ("Movie.CD1.mkv", 1),          # no year: CD is never a title word
    ("Movie.2010.1080p.mkv", None),
])
def test_part_detection(filename, part):
    result = detect(Path("/media/movies/" + filename))
    assert result.part == part
    assert result.clean_name == "Movie"
    assert result.media_type is MediaType.MOVIE


@pytest.mark.parametrize("filename, expected_name", [
    # "Part N" BEFORE the year belongs to the title — this is the name TMDb
    # knows, and stripping it would hand the search a worse query.
    ("Harry.Potter.and.the.Deathly.Hallows.Part.1.2010.1080p.mkv",
     "Harry Potter and the Deathly Hallows Part 1"),
    ("Harry Potter and the Deathly Hallows Part 2 (2011).mkv",
     "Harry Potter and the Deathly Hallows Part 2"),
    ("Movie.Part1.mkv", "Movie Part1"),   # no year to separate them
])
def test_part_in_a_title_is_left_alone(filename, expected_name):
    result = detect(Path("/media/movies/" + filename))
    assert result.part is None
    assert result.clean_name == expected_name


@pytest.mark.parametrize("filename", [
    "Movie.2010.DVD9.mkv",        # disc CAPACITY, not a part number
    "Movie.2010.DVD5.mkv",
    "Movie.2010.DVDRip.x264.mkv",
    "Dune.Part.Two.2024.mkv",     # spelled-out part is title text
    "Kill.Bill.Vol.1.2003.mkv",
])
def test_lookalike_tags_are_not_parts(filename):
    assert extract_part(filename) is None


# ── F5: subtitle language normalization ───────────────────────────────────
#
# Plex and Jellyfin index on the ISO-639-1 code. A library mixing ".en",
# ".eng" and untagged files shows the same track three times, twice unlabeled
# — and ".English" was dropped entirely, losing the language on rename.

@pytest.mark.parametrize("tag, expected", [
    (".eng", ".en"),
    (".English", ".en"),
    (".ENG", ".en"),
    (".ger", ".de"), (".deu", ".de"), (".German", ".de"),
    (".Portuguese", ".pt"), (".rum", ".ro"),
    (".en", ".en"),                       # already canonical
    (".forced.eng", ".en.forced"),        # flags move after the language
    (".eng.forced", ".en.forced"),
    (".hi.en", ".en.sdh"),                # "hi" is hearing-impaired here
    (".cc.eng", ".en.sdh"),
    (".forced.sdh.eng", ".en.forced.sdh"),
    ("", ""),
])
def test_tag_normalization(tag, expected):
    assert normalize_subtitle_tag(tag) == expected


@pytest.mark.parametrize("tag", [
    ".klingon",      # unknown word
    ".en-US",        # region subtag — valid, and not ours to rewrite
    ".forced",       # a flag with no language says nothing a rename improves
    ".hi",           # Hindi or hearing-impaired? refuse to guess
])
def test_unrecognised_tags_are_returned_untouched(tag):
    assert normalize_subtitle_tag(tag) == tag


@pytest.mark.parametrize("filename, raw", [
    ("Show.S01E01.eng.srt", ".eng"),
    ("Show.S01E01.English.srt", ".English"),
    ("Show.S01E01.forced.eng.srt", ".forced.eng"),
    ("Show.S01E01.srt", ""),
])
def test_tag_extraction(filename, raw):
    assert extract_subtitle_lang_tag(Path(filename)) == raw


@pytest.mark.parametrize("filename", [
    "Show.S01E01.Pilot.srt",       # the EPISODE TITLE, not a language
    "Show.S01E01.Deleted.srt",
    "Show.S01E01.Commentary.srt",
])
def test_a_trailing_word_is_not_assumed_to_be_a_language(filename):
    """The tag pattern admits full words only from the alias table. Accepting
    any 2-12 letter word would read "Pilot" as a language and move it out of
    the stem."""
    assert extract_subtitle_lang_tag(Path(filename)) == ""


def test_flags_survive_a_release_tag_before_them():
    """Regression: the tag group used to be repeated, and a repeated capture
    keeps only its LAST iteration — so a stem ending ".WEB-DL.forced.eng"
    captured just ".eng" and every renamed subtitle silently lost its forced
    flag."""
    assert extract_subtitle_lang_tag(
        Path("Show.S01E01.1080p.WEB-DL.forced.eng.srt")) == ".forced.eng"
    assert normalize_subtitle_tag(".forced.eng") == ".en.forced"


# ── F23: music album/artist from the folder layout ────────────────────────
#
# "Artist/Album (Year)/NN Title" is the layout every ripper writes, and for
# most libraries it is the ONLY place the album name exists. Reading only the
# stem sent MusicBrainz a title-only query and then wrote "Unknown Artist/
# Unknown Album/00 - Title" over information the app already had.

@pytest.mark.parametrize("path, expected", [
    ("/m/Radiohead/OK Computer (1997)/03 Subterranean Homesick Alien.flac",
     ("Radiohead", 3, "OK Computer", "Subterranean Homesick Alien", 1997)),
    ("/m/Nirvana/Nevermind [1991]/01. Smells Like Teen Spirit.mp3",
     ("Nirvana", 1, "Nevermind", "Smells Like Teen Spirit", 1991)),
    ("/m/Radiohead/OK Computer/03 - Airbag.flac",
     ("Radiohead", 3, "OK Computer", "Airbag", None)),
    ("/m/U2/The Joshua Tree/02 - One Tree Hill.flac",
     ("U2", 2, "The Joshua Tree", "One Tree Hill", None)),
    # the stem is more specific than the folders and still wins
    ("/m/Wrong/Folders/Artist - Album - 07 - Title.flac",
     ("Artist", 7, "Album", "Title", None)),
])
def test_music_folders_fill_what_the_stem_omits(path, expected):
    assert parse_music_info(Path(path)) == expected


@pytest.mark.parametrize("path", [
    "/m/Music/01 - Song.mp3",           # library root, not an album
    "/srv/music/Various Artists/01 - Song.mp3",
    "/m/downloads/flac/05 Track.flac",  # staging + format bucket
])
def test_library_roots_are_not_read_as_artists_or_albums(path):
    artist, _track, album, _title, _year = parse_music_info(Path(path))
    assert artist is None and album is None


def test_the_album_folder_year_beats_a_year_in_the_title():
    """"01 - 1979.flac" is a Smashing Pumpkins track, not a 1979 release."""
    result = detect(Path("/m/Smashing Pumpkins/Mellon Collie (1995)/01 - 1979.flac"))
    assert result.media_type is MediaType.MUSIC
    assert result.year == 1995
    assert result.album == "Mellon Collie"
    assert result.artist == "Smashing Pumpkins"


# ── FIX-019: a season-qualified multi-episode file keeps both bounds ─────
#
# SXE_PATTERNS tried the standard "S01E01" before the consecutive form, so a
# two-parter matched only its own prefix: `Show.S01E01E02.mkv` detected
# episode 1 with no end, got a single-episode filename, and lost the second
# number the range naming and the joined title both need. The seasonless
# `Show.E01E02.mkv` had worked all along, which is what made the gap visible.

def bounds(filename, folder="/m/Show"):
    info = detect(Path(f"{folder}/{filename}")).episode_info
    if info is None:
        return None
    return info.season, info.episode, info.episode_end


@pytest.mark.parametrize("filename, expected", [
    # The reported case, and the same shape as it is really written.
    ("Show.S01E01E02.mkv", (1, 1, 2)),
    ("Show.s01e05e06.1080p.WEB-DL.mkv", (1, 5, 6)),
    ("Show S01E01E02 1080p.mkv", (1, 1, 2)),
    ("Show_S01E01E02.mkv", (1, 1, 2)),
    # A dot between the episodes is the same claim.
    ("Show.S01E01.E02.mkv", (1, 1, 2)),
    # Three and four parts.
    ("Show.S01E01E02E03.mkv", (1, 1, 3)),
    ("Show.S01E09E10E11E12.mkv", (1, 9, 12)),
    # Two digits either side of the season, and a dash before the first E.
    ("Show.S01E12E13.720p.mkv", (1, 12, 13)),
    ("Show.S01-E01E02.mkv", (1, 1, 2)),
    # Season 0: specials keep working exactly as the single form does.
    ("Show.S00E01E02.mkv", (0, 1, 2)),
])
def test_a_consecutive_multi_episode_file_keeps_both_bounds(filename, expected):
    assert bounds(filename) == expected


@pytest.mark.parametrize("filename, expected", [
    # A gap means the file does not hold the episode in between, and nothing
    # in the name says which of the two it is — so no span is claimed.
    ("Show.S01E01E03.mkv", (1, 1, None)),
    ("Show.S01E01E04E05.mkv", (1, 1, None)),
    # Descending and repeated numbers are not a run either.
    ("Show.S01E03E02.mkv", (1, 3, None)),
    ("Show.S01E01E01.mkv", (1, 1, None)),
    # The seasonless form is the same rule, from the same helper.
    ("Show.E01E03.mkv", (None, 1, None)),
])
def test_a_non_consecutive_sequence_is_not_turned_into_a_range(filename, expected):
    assert bounds(filename) == expected


@pytest.mark.parametrize("filename, expected", [
    # Dash spans are the range pattern and keep meaning "all of these".
    ("Show.S01E02-E05.mkv", (1, 2, 5)),
    ("Show.S01E02-05.mkv", (1, 2, 5)),
    # Single episodes, untouched.
    ("Show.S01E01.mkv", (1, 1, None)),
    ("Show.S01E01.1080p.mkv", (1, 1, None)),
    # The seasonless consecutive form that already worked.
    ("Show.E01E02.mkv", (None, 1, 2)),
    # Other notations are unaffected by the insertion.
    ("Show.1x02.mkv", (1, 2, None)),
    ("Show.1x02-05.mkv", (1, 2, 5)),
    ("Show.SP01.mkv", (0, 1, None)),
])
def test_every_other_episode_form_is_unchanged(filename, expected):
    assert bounds(filename) == expected


def test_a_special_is_still_flagged_as_one():
    assert detect(Path("/m/Show/Show.SP01.mkv")).episode_info.special is True
    # S00 never set the flag — only the SP form does — and that is unchanged.
    assert detect(Path("/m/Show/Show.S00E01E02.mkv")).episode_info.special is False


def test_the_title_still_cuts_at_the_marker():
    """clean_name() scans the same pattern list, so a new pattern that matched
    earlier in the string would silently shorten every title."""
    assert clean_name("Show.Name.S01E01E02.1080p.mkv") == "Show Name"
    assert clean_name("Show.Name.S01E01E02E03.mkv") == "Show Name"
    assert clean_name("Show.Name.S01E01.mkv") == "Show Name"


def test_a_numeric_film_outside_a_season_folder_is_still_a_film():
    """The compact 3-digit pattern sits after the new one; 300 must not become
    a season/episode on the way past it."""
    result = detect(Path("/m/Movies/300.mkv"))
    assert result.media_type is MediaType.MOVIE
    assert result.episode_info is None


def test_a_season_folder_fills_in_a_missing_season_only():
    """Filename precedence is unchanged: the folder supplies a season the name
    does not carry, and never overrides one it does."""
    from_folder = detect(Path("/m/Show/Season 4/Show.E01E02.mkv"))
    assert (from_folder.episode_info.season,
            from_folder.episode_info.episode,
            from_folder.episode_info.episode_end) == (4, 1, 2)

    explicit = detect(Path("/m/Show/Season 4/Show.S01E01E02.mkv"))
    assert explicit.episode_info.season == 1          # the filename wins
    assert explicit.episode_info.episode_end == 2


# ── A title that IS a noise word (open finding 4) ─────────────────────────

@pytest.mark.parametrize("filename,expected", [
    ("Hybrid.2007.1080p.BluRay.x264.mkv", "Hybrid"),
    ("IMAX.2020.mkv", "IMAX"),
    ("Extended.2019.mkv", "Extended"),
    ("Remastered.2018.mkv", "Remastered"),
    ("Proper.2015.mkv", "Proper"),
    ("Hybrid.mkv", "Hybrid"),
])
def test_noise_stripping_never_empties_a_title(filename, expected):
    """These are real films whose titles are also release tags. Stripping the
    tag erased the whole name, and detect() then fell back to the PARENT
    FOLDER — so "Movies/Hybrid.2007.mkv" was searched as a film called
    "Movies" and matched something unrelated with confidence."""
    assert clean_name(filename) == expected
    assert detect(Path("/m/Movies/" + filename)).clean_name == expected


@pytest.mark.parametrize("filename,expected", [
    ("The.Matrix.1999.1080p.BluRay.x264-SPARKS.mkv", "The Matrix"),
    ("Sleep.2023.1080p.mkv", "Sleep"),
    ("Show.Name.S01E01.1080p.HDR10.mkv", "Show Name"),
    ("Movie.Name.2020.Extended.1080p.mkv", "Movie Name"),
    ("Film.2021.REMUX.2160p.mkv", "Film"),
])
def test_a_name_with_real_title_text_is_stripped_as_before(filename, expected):
    """The guard above must fire only when nothing survives: a title that
    merely CONTAINS a noise word keeps losing it."""
    assert clean_name(filename) == expected


# ── CS-010: evidence the cleaning used to throw away ─────────────────────
#
# The search name is the SHOW's or the FILM's. Everything else a name says —
# the episode's own title, a title that is one letter or all digits, the
# folder that names a file called "movie.mkv", where a year was read — was
# discarded on the way to it.

from app.core.detector import extract_episode_title   # noqa: E402

LIBRARY = Path("/library")


def detect_in_library(relative: str):
    return detect(LIBRARY / relative)


@pytest.mark.parametrize("filename, title", [
    ("The.Office.US.S01E02.Diversity.Day.720p.HDTV.x264-LOL.mkv", "Diversity Day"),
    ("Show.S01E05.24.Hours.mkv", "24 Hours"),                           # a meaningful number
    ("Show.S02E03.La.Niña.Perdida.1080p.WEB-DL.mkv", "La Niña Perdida"),  # not English
    ("Show - S01E02 - Mr. Robot's Day.mkv", "Mr. Robot's Day"),          # real punctuation
    ("Show.S01E01-E02.Part.One.mkv", "Part One"),                       # after the WHOLE marker
    ("Show.S01E01E02.Two.Parter.720p.mkv", "Two Parter"),
    ("Show.2024.05.01.Guest.Name.720p.mkv", "Guest Name"),              # after a date
    ("Show.S01E03.The.Final.Problem.hdtv.xvid-fov.mkv", "The Final Problem"),
    ("Show.S01E03.The.Web.WEB.h264-GRP.mkv", "The Web"),
    ("Show.S01E05.X.mkv", "X"),                                         # short
    ("Show.S01E05.1984.mkv", "1984"),                                   # numeric
    ("Show.S01E01.Pilot.en.srt", "Pilot"),                              # not the language tag
])
def test_the_episode_title_is_the_text_after_the_marker(filename, title):
    assert extract_episode_title(filename) == title
    assert detect_in_library(filename).episode_title == title


@pytest.mark.parametrize("filename", [
    "Show.S01E02.720p.HDTV.x264-LOL.mkv",
    "Show.S01E04.PROPER.REPACK.mkv",
    "Show.S01E05.2019.BluRay.mkv",              # a release year, not a title
    "Show.S01E07.Extended.Cut.1080p.mkv",
    "Show.S01E02.WEB-DL.DD5.1.H.264-GRP.mkv",
    "show.s01e02.hdtv.xvid.mkv",
    "Show.S01E04.mkv",
    "Show.S01E04.-.mkv",
])
def test_no_quality_token_becomes_an_episode_title(filename):
    assert extract_episode_title(filename) is None


def test_the_episode_title_is_kept_out_of_the_search_name():
    result = detect_in_library("The.Office.US.S01E02.Diversity.Day.720p.HDTV.x264-LOL.mkv")

    assert result.clean_name == "The Office US"
    assert result.episode_title == "Diversity Day"


def test_a_film_has_no_episode_title():
    assert detect_in_library("Heat.1995.1080p.BluRay.mkv").episode_title is None


@pytest.mark.parametrize("relative, name, year, year_source", [
    ("X.2022.mkv", "X", 2022, "filename"),                              # one letter is a title
    ("X.2022.1080p.WEB-DL.x264-GRP.mkv", "X", 2022, "filename"),
    ("1984.mkv", "1984", None, None),                                   # the number IS the title
    ("1984.1984.mkv", "1984", 1984, "filename"),
    ("2001.A.Space.Odyssey.1968.mkv", "2001 A Space Odyssey", 1968, "filename"),
    ("Heat (1995)/movie.mkv", "Heat", 1995, "folder"),                  # a generic stem
    ("Heat (1995)/1080p/video.mkv", "Heat", 1995, "folder"),            # past a quality folder
    ("Heat (1995)/Heat.mkv", "Heat", 1995, "folder"),                   # the folder agrees: its year
    ("Severance (2022)/Season 01/Severance.S01E01.mkv", "Severance", 2022, "folder"),
    ("Severance (2022)/Season 01/S01E01.mkv", "Severance", 2022, "folder"),
    ("2012 (2009)/2012.mkv", "2012", 2009, "folder"),
])
def test_titles_and_years_are_recovered_with_where_the_year_came_from(
        relative, name, year, year_source):
    result = detect_in_library(relative)

    assert (result.clean_name, result.year, result.year_source) == (name, year, year_source)


def test_a_film_named_movie_with_a_year_is_a_film_named_movie():
    """Only a stem that is NOTHING but the generic word is generic."""
    result = detect_in_library("Heat (1995)/Movie.2010.mkv")

    assert (result.clean_name, result.year) == ("Movie", 2010)


@pytest.mark.parametrize("relative", [
    "Movies/movie.mkv",                # a library root is not a title
    "Movies 2023/movie.mkv",
    "Downloads/1080p/video.mkv",
])
def test_library_roots_and_quality_folders_are_never_taken_as_a_title(relative):
    result = detect_in_library(relative)

    assert result.clean_name not in {"Movies", "Downloads", "1080p"}
    assert result.year is None


def test_a_year_is_not_borrowed_from_a_folder_about_something_else():
    """The folder's title disagrees with the file's: the filename wins, the
    folder's year is not adopted, and what the folder said is kept to review."""
    result = detect_in_library("Other Film (2001)/Heat.mkv")

    assert (result.clean_name, result.year) == ("Heat", None)
    assert result.title_candidates == [
        {"clean_name": "Other Film", "year": 2001, "source": "folder"}]


def test_a_filename_year_is_never_replaced_by_a_folders():
    result = detect_in_library("Heat (1986)/Heat.1995.mkv")

    assert (result.year, result.year_source) == (1995, "filename")


def test_what_already_worked_is_unchanged():
    """Audio parsing, subtitle tags, editions and the bare-episode rule."""
    assert detect_in_library("Show/Season 2/03.mkv").episode_info.episode == 3
    assert detect_in_library("Show/1.mkv").clean_name == "Show"
    assert detect_in_library("Blade.Runner.1982.Final.Cut.1080p.mkv").edition
    assert extract_subtitle_lang_tag(Path("Show.S01E01.Pilot.en.srt")) == ".en"
    music = detect_in_library("Artist/Album (2001)/01 - Song.mp3")
    assert (music.artist, music.album, music.track, music.title) == ("Artist", "Album", 1, "Song")
    assert music.episode_title is None and music.title_candidates == []


# ── CS-011: the ids a name or its folder carries ──────────────────────────

from app.core.detector import extract_provider_ids      # noqa: E402
from app.core.formatter import apply_template           # noqa: E402


@pytest.mark.parametrize("text, expected", [
    ("The Matrix (1999) [imdbid-tt0133093]", {"imdb": "tt0133093"}),
    ("The Matrix (1999) [tmdbid-603]", {"tmdb": 603}),
    ("The Matrix (1999) {imdb-tt0133093}", {"imdb": "tt0133093"}),
    ("The Matrix (1999) {tmdb-603}", {"tmdb": 603}),
    ("The Matrix [IMDBID-TT0133093]", {"imdb": "tt0133093"}),          # any case
    ("The Matrix {TMDB-603}", {"tmdb": 603}),
    ("The.Matrix.1999.tt0133093.1080p", {"imdb": "tt0133093"}),         # standing alone
    ("tt0133093", {"imdb": "tt0133093"}),
    ("The Matrix [imdbid-tt0133093] [tmdbid-603]", {"imdb": "tt0133093", "tmdb": 603}),
])
def test_bounded_id_markers_are_read(text, expected):
    assert extract_provider_ids(text) == expected


@pytest.mark.parametrize("text", [
    "The Matrix (1999)",                 # a year
    "Blade Runner 2049 1080p x264",      # numbers and release tags
    "The Matrix 603",                    # an unqualified number
    "The Matrix [603]",
    "The Matrix [tmdbid-]",              # an empty marker, as an empty token renders
    "The Matrix [imdbid-0133093]",       # not an IMDb id
    "Mutt12345",                         # tt inside a word
    "tt12345",                           # too short to be one
    "attn0133093x",
])
def test_nothing_else_is_mistaken_for_an_id(text):
    assert extract_provider_ids(text) == {}


def test_an_id_is_read_from_the_filename_first_and_the_folder_otherwise():
    in_name = detect_in_library("Heat/Heat (1995) [imdbid-tt0113277].mkv")
    on_folder = detect_in_library("Severance (2022) [tmdbid-95396]/Season 01/Severance - S01E01.mkv")
    nowhere = detect_in_library("Heat (1995)/Heat.mkv")

    assert (in_name.provider_ids, in_name.provider_id_source) == ({"imdb": "tt0113277"}, "filename")
    assert (on_folder.provider_ids, on_folder.provider_id_source) == ({"tmdb": 95396}, "folder")
    assert (nowhere.provider_ids, nowhere.provider_id_source) == ({}, None)


def test_a_folder_that_names_another_record_is_kept_as_a_conflict():
    result = detect_in_library("Heat {imdb-tt0091183}/Heat (1995) [imdbid-tt0113277].mkv")

    assert result.provider_ids == {"imdb": "tt0113277"}
    assert result.provider_id_conflict == {"imdb": "tt0091183"}


def test_ids_of_different_kinds_cannot_contradict_each_other():
    result = detect_in_library("Heat {tmdb-949}/Heat (1995) [imdbid-tt0113277].mkv")

    assert result.provider_id_conflict == {}


@pytest.mark.parametrize("relative, name, year", [
    ("The Matrix (1999) [imdbid-tt0133093].mkv", "The Matrix", 1999),
    ("The Matrix {tmdb-603}.mkv", "The Matrix", None),
    ("The.Matrix.1999.tt0133093.1080p.BluRay.mkv", "The Matrix", 1999),
    ("tt0133093.mkv", "tt0133093", None),              # nothing else to call it
])
def test_an_id_marker_is_never_part_of_the_title(relative, name, year):
    result = detect_in_library(relative)

    assert (result.clean_name, result.year) == (name, year)


@pytest.mark.parametrize("template, bindings, is_series", [
    ("{n} ({y}) [imdbid-{imdbid}]", {"n": "The Matrix", "y": 1999, "imdbid": "tt0133093"}, False),
    ("{n} ({y}) [tmdbid-{tmdbid}]/Season {s}/{n} - {s00e00}",
     {"n": "Severance", "y": 2022, "tmdbid": 95396, "s": 1, "e": 1}, True),
])
def test_a_name_cinesort_formatted_is_read_back_with_its_id(template, bindings, is_series):
    """Format, then rescan: the hint the template wrote is the id that is found."""
    rendered = apply_template(template, bindings)

    result = detect_in_library(rendered + ".mkv")

    wanted = ({"tmdb": 95396} if is_series else {"imdb": "tt0133093"})
    assert result.provider_ids == wanted
    assert result.clean_name == bindings["n"] and result.year == bindings["y"]


# ── A library root is not a title, and a short title keeps its place ─────
#
# The detector no longer sends "X" or "1984" to the folder. One case was
# left: a ONE-character numeric title. "Movies/9.2009.mkv" was named
# "Movies" — the library root, the title of nothing — and under any other
# folder the file's own title was dropped without a trace.

def detect_absolute(path: str):
    return detect(Path(path))


@pytest.mark.parametrize("path, title, year", [
    ("/lib/Movies/9.2009.mkv", "9", 2009),
    ("/lib/Films/9.mkv", "9", None),
    ("/lib/Downloads/7.1995.1080p.BluRay.mkv", "7", 1995),
    ("/lib/Movies/X.2022.mkv", "X", 2022),
    ("/lib/Movies/1984.mkv", "1984", None),
])
def test_a_library_root_is_never_the_title(path, title, year):
    result = detect_absolute(path)

    assert (result.clean_name, result.year) == (title, year)


def test_a_short_title_with_its_own_year_is_not_renamed_after_its_folder():
    """"9.2009.mkv" is a release name. The folder it sits in says something
    else, and is kept as what it is: an alternative."""
    result = detect_absolute("/lib/Movies/Collection/9.2009.mkv")

    assert (result.clean_name, result.year, result.year_source) == ("9", 2009, "filename")
    assert result.title_candidates == [
        {"clean_name": "Collection", "year": None, "source": "folder"}]


def test_a_bare_number_takes_its_folders_title_and_keeps_its_own_beside_it():
    result = detect_absolute("/lib/Movies/Se7en (1995)/7.mkv")

    assert (result.clean_name, result.year, result.year_source) == ("Se7en", 1995, "folder")
    assert result.title_candidates == [{"clean_name": "7", "year": None, "source": "filename"}]


def test_a_folder_that_agrees_with_the_short_title_adds_no_alternative():
    result = detect_absolute("/lib/Movies/9 (2009)/9.mkv")

    assert (result.clean_name, result.year, result.year_source) == ("9", 2009, "folder")
    assert result.title_candidates == []


def test_in_a_season_folder_a_bare_number_is_the_episode_not_a_title():
    result = detect_absolute("/lib/Show Name/Season 1/3.mkv")

    assert result.clean_name == "Show Name"
    assert (result.episode_info.season, result.episode_info.episode) == (1, 3)
    assert result.title_candidates == []


def test_a_generic_file_name_still_takes_the_title_folder_and_its_year():
    result = detect_absolute("/lib/Movies/Heat (1995)/movie.mkv")

    assert (result.clean_name, result.year, result.year_source) == ("Heat", 1995, "folder")


def test_a_folder_year_is_recovered_when_the_file_already_carries_the_title():
    result = detect_absolute("/lib/TV/Lantern Bay (2015)/Lantern.Bay.S01E02.mkv")

    assert (result.clean_name, result.year, result.year_source) == ("Lantern Bay", 2015, "folder")


def test_a_file_with_no_title_at_all_under_a_root_keeps_what_it_has():
    assert detect_absolute("/lib/Downloads/-.mkv").clean_name == "-"            # its own stem, not the root
    assert detect_absolute("/lib/Stuff/-.mkv").clean_name == "Stuff"           # an ordinary folder still helps


def test_partial_episode_claims_keep_only_the_supplied_coordinates():
    assert bounds("Orbit.E01E02.mkv", "/m/Orbit") == (None, 1, 2)
    assert bounds("Orbit.mkv", "/m/Orbit/Season 01") in (None, (1, None, None))


def test_relative_detector_cases_use_the_library_root(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "detect", lambda path: path)
    assert detect_in_library("Heat (1995)/movie.mkv") == Path("/library/Heat (1995)/movie.mkv")
    assert detect_absolute("/lib/Movies/Heat.mkv") == Path("/lib/Movies/Heat.mkv")
