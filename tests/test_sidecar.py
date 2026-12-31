"""Kodi/Jellyfin sidecar writing — the F7 seam.

Three properties matter more than the XML details:
  * a poster URL arrives from the BROWSER (it round-trips through the match
    result), so the host allow-list is an SSRF boundary, not a filter;
  * folder-level files (tvshow.nfo, poster.jpg) claim a whole directory, so
    they must only be written where the template actually made one;
  * an existing .nfo may be hand-corrected and is never overwritten.

No network: the only async test drives a stub transport.
"""

import asyncio
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.sidecar import (   # noqa: E402
    MAX_POSTER_BYTES, download_poster, poster_url, title_folder_for,
    write_episode_nfo, write_movie_nfo, write_nfos_for, write_tvshow_nfo,
)

MOVIE_META = {
    "title": "Inception",
    "original_title": "Inception",
    "year": 2010,
    "overview": "A thief who steals corporate secrets…",
    "poster": "https://image.tmdb.org/t/p/w154/poster.jpg",
    "tmdbid": 27205,
    "imdbid": "tt1375666",
}

EPISODE_META = {
    "show": "Breaking Bad",
    "show_year": 2008,
    "season": 1,
    "episode": 1,
    "title": "Pilot",
    "overview": "Walter White, a struggling chemistry teacher…",
    "air_date": "2008-01-20",
    "poster": "https://image.tmdb.org/t/p/w154/bb.jpg",
    "tmdbid": 1396,
    "imdbid": "",
}


# ── .nfo content ──────────────────────────────────────────────────────────

def test_movie_nfo_is_valid_xml_carrying_both_ids(tmp_path):
    video = tmp_path / "Inception (2010).mkv"
    written = write_movie_nfo(video, MOVIE_META)

    assert written == tmp_path / "Inception (2010).nfo"
    root = ET.parse(written).getroot()
    assert root.tag == "movie"
    assert root.findtext("title") == "Inception"
    assert root.findtext("year") == "2010"

    tmdb = root.find("uniqueid[@type='tmdb']")
    assert tmdb is not None and tmdb.text == "27205"
    assert tmdb.get("default") == "true"       # first id written is authoritative
    assert root.find("uniqueid[@type='imdb']").text == "tt1375666"


def test_movie_nfo_omits_empty_fields(tmp_path):
    """An empty <year/> asserts "this film has no year" and overrides the
    media server's own scraper — sparse matches must stay silent instead."""
    video = tmp_path / "Unknown.mkv"
    root = ET.parse(write_movie_nfo(video, {"title": "Unknown"})).getroot()
    assert root.findtext("year") is None
    assert root.find("uniqueid[@type='tmdb']") is None


def test_episode_nfo_carries_season_and_episode(tmp_path):
    video = tmp_path / "Breaking Bad - S01E01 - Pilot.mkv"
    root = ET.parse(write_episode_nfo(video, EPISODE_META)).getroot()

    assert root.tag == "episodedetails"
    assert root.findtext("season") == "1"
    assert root.findtext("episode") == "1"
    assert root.findtext("showtitle") == "Breaking Bad"
    assert root.findtext("aired") == "2008-01-20"
    # We hold the SHOW's id, not the episode's — asserting it here would be a
    # wrong identity, so no uniqueid is written at all.
    assert root.find("uniqueid") is None


def test_tvshow_nfo_lands_in_the_show_folder(tmp_path):
    root = ET.parse(write_tvshow_nfo(tmp_path, EPISODE_META)).getroot()
    assert root.tag == "tvshow"
    assert root.findtext("title") == "Breaking Bad"
    assert root.find("uniqueid[@type='tmdb']").text == "1396"


def test_existing_nfo_is_never_overwritten_without_force(tmp_path):
    video = tmp_path / "Inception (2010).mkv"
    nfo = tmp_path / "Inception (2010).nfo"
    nfo.write_text("<movie><title>Hand corrected</title></movie>", encoding="utf-8")

    assert write_movie_nfo(video, MOVIE_META) is None
    assert "Hand corrected" in nfo.read_text(encoding="utf-8")

    assert write_movie_nfo(video, MOVIE_META, force=True) == nfo
    assert "Hand corrected" not in nfo.read_text(encoding="utf-8")


def test_no_temp_files_survive(tmp_path):
    write_movie_nfo(tmp_path / "Inception (2010).mkv", MOVIE_META)
    assert not list(tmp_path.glob("*cinesort-tmp*"))


# ── Folder-level placement ────────────────────────────────────────────────

@pytest.mark.parametrize("path, title, depth, expected", [
    ("Breaking Bad/Season 1/ep.mkv", "Breaking Bad", 2, "Breaking Bad"),
    ("Breaking Bad (2008)/Season 1/ep.mkv", "Breaking Bad", 2, "Breaking Bad (2008)"),
    ("Breaking Bad (2008) [imdbid-tt0903747]/S1/ep.mkv", "Breaking Bad", 2,
     "Breaking Bad (2008) [imdbid-tt0903747]"),
    ("Law & Order SVU/Season 1/ep.mkv", "Law & Order: SVU", 2, "Law & Order SVU"),
    ("Inception (2010)/Inception (2010).mkv", "Inception", 1, "Inception (2010)"),
])
def test_title_folder_is_recognised(tmp_path, path, title, depth, expected):
    video = tmp_path / path
    assert title_folder_for(video, title, depth) == tmp_path / expected


@pytest.mark.parametrize("path, title, depth", [
    ("Breaking Bad - S01E01 - Pilot.mkv", "Breaking Bad", 2),       # Flat preset
    ("Breaking Bad Collection/Season 1/ep.mkv", "Breaking Bad", 2),  # near miss
    ("TV/Breaking Bad/Season 1/Specials/ep.mkv", "Breaking Bad", 2),  # too deep
    ("Movies/Inception (2010).mkv", "Inception", 1),
])
def test_no_title_folder_means_no_claim(tmp_path, path, title, depth):
    assert title_folder_for(tmp_path / path, title, depth) is None


def test_flat_layout_writes_the_episode_nfo_but_no_tvshow_nfo(tmp_path):
    """The Flat preset drops episodes into a shared root; tvshow.nfo there
    would tell the media server the whole library is one show."""
    video = tmp_path / "Breaking Bad - S01E01 - Pilot.mkv"
    written, errors = write_nfos_for(video, EPISODE_META)

    assert errors == []
    assert written == [tmp_path / "Breaking Bad - S01E01 - Pilot.nfo"]
    assert not (tmp_path / "tvshow.nfo").exists()


def test_folder_layout_writes_both(tmp_path):
    video = tmp_path / "Breaking Bad" / "Season 1" / "Breaking Bad - S01E01 - Pilot.mkv"
    video.parent.mkdir(parents=True)
    written, errors = write_nfos_for(video, EPISODE_META)

    assert errors == []
    assert set(written) == {video.with_suffix(".nfo"), tmp_path / "Breaking Bad" / "tvshow.nfo"}


# ── Poster URL handling ───────────────────────────────────────────────────

def test_poster_url_is_upsized_from_the_dialog_thumbnail():
    assert poster_url({"poster": "https://image.tmdb.org/t/p/w154/x.jpg"}) == \
        "https://image.tmdb.org/t/p/w342/x.jpg"
    assert poster_url({"poster": ""}) is None
    # Non-TMDb hosts are passed through unchanged.
    assert poster_url({"poster": "https://m.media-amazon.com/images/x.jpg"}) == \
        "https://m.media-amazon.com/images/x.jpg"


@pytest.mark.parametrize("url", [
    "https://evil.example/x.jpg",
    "https://image.tmdb.org.evil.example/x.jpg",   # suffix matching would pass this
    "http://image.tmdb.org/t/p/w342/x.jpg",        # plaintext
    "file:///etc/passwd",
    "https://127.0.0.1/x.jpg",
    "https://localhost:8888/api/settings",
])
def test_poster_download_refuses_disallowed_urls(tmp_path, url):
    async def go():
        async with httpx.AsyncClient() as client:
            await download_poster(url, tmp_path / "poster.jpg", client)

    with pytest.raises(ValueError):
        asyncio.run(go())
    assert not (tmp_path / "poster.jpg").exists()


def test_poster_download_writes_allowed_host(tmp_path):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=b"\xff\xd8\xff\xe0 jpeg bytes")

    async def go():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await download_poster(
                "https://image.tmdb.org/t/p/w342/x.jpg", tmp_path / "poster.jpg", client)

    written = asyncio.run(go())
    assert written == tmp_path / "poster.jpg"
    assert written.read_bytes().startswith(b"\xff\xd8")
    assert calls == ["https://image.tmdb.org/t/p/w342/x.jpg"]


def test_poster_download_is_capped_and_leaves_no_partial_file(tmp_path):
    def handler(request):
        return httpx.Response(200, content=b"x" * (MAX_POSTER_BYTES + 1))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await download_poster(
                "https://image.tmdb.org/t/p/w342/x.jpg", tmp_path / "poster.jpg", client)

    with pytest.raises(ValueError):
        asyncio.run(go())
    assert list(tmp_path.iterdir()) == []


def test_existing_poster_is_left_alone(tmp_path):
    poster = tmp_path / "poster.jpg"
    poster.write_bytes(b"mine")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, content=b"theirs"))) as client:
            return await download_poster(
                "https://image.tmdb.org/t/p/w342/x.jpg", poster, client)

    assert asyncio.run(go()) is None
    assert poster.read_bytes() == b"mine"


def test_poster_download_does_not_follow_redirects(tmp_path):
    """A 30x from an allow-listed host is the one way _check_poster_url could
    be walked past — httpx must not chase it to an internal address."""
    def handler(request):
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await download_poster(
                "https://image.tmdb.org/t/p/w342/x.jpg", tmp_path / "poster.jpg", client)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(go())
    assert list(tmp_path.iterdir()) == []


# ── FIX-002: a sidecar write must not be redirected or raced ─────────────

def test_a_dangling_link_where_the_nfo_goes_is_left_alone(tmp_path):
    """exists() follows links, so a broken one read as free and the write
    replaced the link the user had put there."""
    video = tmp_path / "Inception (2010).mkv"
    link = tmp_path / "Inception (2010).nfo"
    link.symlink_to(tmp_path / "somewhere" / "gone.nfo")

    assert write_movie_nfo(video, MOVIE_META) is None
    assert link.is_symlink()
    assert not (tmp_path / "somewhere").exists()


def test_a_live_link_where_the_nfo_goes_is_left_alone(tmp_path):
    video = tmp_path / "Inception (2010).mkv"
    curated = tmp_path / "kept.nfo"
    curated.write_text("<movie><title>Hand corrected</title></movie>", encoding="utf-8")
    link = tmp_path / "Inception (2010).nfo"
    link.symlink_to(curated)

    assert write_movie_nfo(video, MOVIE_META) is None
    assert "Hand corrected" in curated.read_text(encoding="utf-8")


def test_the_staging_name_cannot_be_guessed_and_redirected(tmp_path):
    """The old staging name was the sidecar's own plus a fixed suffix. Anything
    that could write to the media folder could pre-create it as a symlink and
    turn an "atomic write" into a write to any path the server can reach."""
    from app.core.sidecar import TMP_SUFFIX

    video = tmp_path / "Inception (2010).mkv"
    nfo = tmp_path / "Inception (2010).nfo"
    elsewhere = tmp_path / "elsewhere.txt"
    (tmp_path / (nfo.name + TMP_SUFFIX)).symlink_to(elsewhere)

    assert write_movie_nfo(video, MOVIE_META) == nfo

    assert not elsewhere.exists()
    assert "<title>Inception</title>" in nfo.read_text(encoding="utf-8")


def test_a_forced_rewrite_stages_under_an_unguessable_name(tmp_path):
    """force=True still replaces an existing sidecar — through a staging file
    whose name the attacker above cannot have pre-created."""
    from app.core.sidecar import TMP_SUFFIX

    video = tmp_path / "Inception (2010).mkv"
    nfo = tmp_path / "Inception (2010).nfo"
    nfo.write_text("<movie><title>Old</title></movie>", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere.txt"
    (tmp_path / (nfo.name + TMP_SUFFIX)).symlink_to(elsewhere)

    assert write_movie_nfo(video, MOVIE_META, force=True) == nfo

    assert not elsewhere.exists()
    assert "<title>Inception</title>" in nfo.read_text(encoding="utf-8")
    assert nfo.stat().st_mode & 0o044          # the media server can read it


def test_a_competing_writer_turns_into_a_reported_error(tmp_path, monkeypatch):
    """A sidecar that appears between the check and the write is somebody
    else's file: it is left alone and the batch reports it."""
    # commit_to resolves claim_path inside app.core.renamer, which is where the
    # one shared reservation lives — patching the copy sidecar imported would
    # only reach its poster path.
    import app.core.renamer as primitives
    video = tmp_path / "Inception (2010).mkv"
    nfo = tmp_path / "Inception (2010).nfo"
    real_claim = primitives.claim_path

    def claim_after_a_competitor(path: Path) -> None:
        path.write_bytes(b"<movie><title>Theirs</title></movie>")
        real_claim(path)

    monkeypatch.setattr(primitives, "claim_path", claim_after_a_competitor)
    written, errors = write_nfos_for(video, MOVIE_META)

    assert written == []
    assert len(errors) == 1 and "FileExistsError" in errors[0]
    assert b"Theirs" in nfo.read_bytes()


def test_a_poster_cannot_be_written_through_a_link(tmp_path):
    poster = tmp_path / "poster.jpg"
    poster.symlink_to(tmp_path / "elsewhere" / "victim.jpg")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, content=b"theirs"))) as client:
            return await download_poster(
                "https://image.tmdb.org/t/p/w342/x.jpg", poster, client)

    assert asyncio.run(go()) is None
    assert not (tmp_path / "elsewhere").exists()


def test_a_poster_name_is_reserved_before_the_first_byte(tmp_path):
    """Two fetches racing for one poster must not interleave into one file:
    the second one finds the name taken."""
    poster = tmp_path / "poster.jpg"
    reached = []

    def handler(request):
        reached.append(1)
        assert poster.exists()          # reserved while the body is streaming
        return httpx.Response(200, content=b"\xff\xd8 jpeg")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await download_poster(
                "https://image.tmdb.org/t/p/w342/x.jpg", poster, client)

    assert asyncio.run(go()) == poster
    assert reached == [1]
    assert poster.read_bytes() == b"\xff\xd8 jpeg"


def test_a_failed_poster_download_leaves_nothing_behind(tmp_path):
    """The reservation is given back: a 0-byte poster.jpg would otherwise sit
    there looking like art to every media server."""
    def handler(request):
        return httpx.Response(500, content=b"")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await download_poster(
                "https://image.tmdb.org/t/p/w342/x.jpg", tmp_path / "poster.jpg", client)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(go())
    assert list(tmp_path.iterdir()) == []


# ── CS-012: reading the ids back ──────────────────────────────────────────
#
# The writers leave a film's ids in <stem>.nfo and a show's in tvshow.nfo, and
# nothing read them: a library CineSort had already organised was searched by
# title all over again.

import os                                               # noqa: E402

import app.main as main                                 # noqa: E402
from app.core import sidecar                            # noqa: E402
from app.core.sidecar import (                          # noqa: E402
    MAX_NFO_BYTES, nfo_for, read_nfo_ids, write_episode_nfo, write_movie_nfo,
    write_tvshow_nfo,
)

FILM_META = {"title": "Heat", "year": 1995, "tmdbid": 949, "imdbid": "tt0113277"}
SHOW_META = {"show": "Severance", "show_year": 2022, "tmdbid": 95396, "imdbid": "tt11280740",
             "season": 1, "episode": 1, "title": "Good News About Hell"}


def touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def nfo(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def scan(root: Path) -> dict:
    files = main._scan_dir_sync(str(root), True, {"seen": 0, "media": 0})["files"]
    return {Path(f["path"]).name: f for f in files}


def test_what_the_film_writer_wrote_is_read_back(tmp_path):
    video = touch(tmp_path / "Heat (1995)" / "Heat (1995).mkv")
    write_movie_nfo(video, FILM_META)

    assert read_nfo_ids(video.with_suffix(".nfo"), "movie") == {"tmdb": 949, "imdb": "tt0113277"}
    assert scan(tmp_path)["Heat (1995).mkv"]["provider_ids"] == {"tmdb": 949, "imdb": "tt0113277"}
    assert scan(tmp_path)["Heat (1995).mkv"]["provider_id_source"] == "nfo"


def test_what_the_show_writer_wrote_identifies_every_episode_under_it(tmp_path):
    show = tmp_path / "Severance (2022)"
    episodes = [touch(show / "Season 01" / f"Severance - S01E0{n}.mkv") for n in (1, 2, 3)]
    write_tvshow_nfo(show, SHOW_META)
    write_episode_nfo(episodes[0], SHOW_META)        # carries no id, by design

    entries = scan(tmp_path)

    assert {entry["provider_ids"]["tmdb"] for entry in entries.values()} == {95396}
    assert read_nfo_ids(episodes[0].with_suffix(".nfo"), "movie") == {}


def test_one_show_nfo_is_read_once_for_all_its_episodes(tmp_path, monkeypatch):
    show = tmp_path / "Severance (2022)"
    for n in range(1, 10):
        touch(show / "Season 01" / f"Severance - S01E0{n}.mkv")
    write_tvshow_nfo(show, SHOW_META)
    reads = []
    real = sidecar.read_nfo_ids
    monkeypatch.setattr(sidecar, "read_nfo_ids",
                        lambda path, tag: reads.append(path.name) or real(path, tag))

    entries = scan(tmp_path)

    assert reads == ["tvshow.nfo"]
    assert len(entries) == 9 and all(e["provider_ids"] for e in entries.values())


def test_a_scan_writes_nothing(tmp_path):
    video = touch(tmp_path / "Heat (1995)" / "Heat (1995).mkv")
    write_movie_nfo(video, FILM_META)
    touch(tmp_path / "Other" / "Other.2001.mkv")

    def listing():
        return sorted((str(p), p.stat().st_mtime_ns, p.stat().st_size)
                      for p in tmp_path.rglob("*"))

    before = listing()
    scan(tmp_path)

    assert listing() == before


def test_films_sharing_a_folder_are_each_identified_by_their_own_sidecar(tmp_path):
    first = touch(tmp_path / "Collection" / "Heat (1995).mkv")
    touch(tmp_path / "Collection" / "Ronin (1998).mkv")
    write_movie_nfo(first, FILM_META)

    entries = scan(tmp_path)

    assert entries["Heat (1995).mkv"]["provider_ids"]["tmdb"] == 949
    assert entries["Ronin (1998).mkv"]["provider_ids"] is None


def test_a_folder_level_movie_nfo_does_not_speak_for_the_films_in_it(tmp_path):
    touch(tmp_path / "Collection" / "Heat (1995).mkv")
    touch(tmp_path / "Collection" / "Ronin (1998).mkv")
    nfo(tmp_path / "Collection" / "movie.nfo",
        "<movie><uniqueid type='tmdb'>949</uniqueid></movie>")

    assert all(entry["provider_ids"] is None for entry in scan(tmp_path).values())


def test_a_show_nfo_in_a_folder_that_is_not_the_shows_own_is_not_used(tmp_path):
    """The writer's rule: the folder has to BE the title."""
    touch(tmp_path / "TV Dump" / "Severance - S01E01.mkv")
    nfo(tmp_path / "TV Dump" / "tvshow.nfo",
        "<tvshow><uniqueid type='tmdb'>95396</uniqueid></tvshow>")

    assert scan(tmp_path)["Severance - S01E01.mkv"]["provider_ids"] is None


def test_the_sidecar_named_for_a_film_is_the_only_one_consulted(tmp_path):
    video = tmp_path / "Heat (1995)" / "Heat (1995).mkv"

    assert nfo_for(video, None) == (video.with_suffix(".nfo"), "movie")
    assert nfo_for(tmp_path / "Severance (2022)" / "Season 01" / "S01E01.mkv", "Severance") == (
        tmp_path / "Severance (2022)" / "tvshow.nfo", "tvshow")
    assert nfo_for(tmp_path / "TV Dump" / "S01E01.mkv", "Severance") == (None, None)


@pytest.mark.parametrize("body", [
    "",                                                                  # empty
    "<movie><uniqueid type='tmdb'>949</uniqueid>",                       # not closed
    "not xml at all",
    "<movie><title>Heat</title></movie>",                                # no ids
    "<movie><uniqueid>949</uniqueid></movie>",                           # untyped
    "<movie><uniqueid type='tvdb'>949</uniqueid></movie>",               # a kind not handled
    "<movie><uniqueid type='tmdb'>nine</uniqueid></movie>",              # not an id
    "<movie><uniqueid type='imdb'>0113277</uniqueid></movie>",
    "<tvshow><uniqueid type='tmdb'>949</uniqueid></tvshow>",             # the wrong kind of file
    "<movie><actor><uniqueid type='tmdb'>949</uniqueid></actor></movie>",  # not the film's own
    "<!DOCTYPE movie [<!ENTITY x 'y'>]><movie><uniqueid type='tmdb'>949</uniqueid></movie>",
    "<!DOCTYPE movie SYSTEM 'http://example.invalid/x.dtd'>"
    "<movie><uniqueid type='tmdb'>949</uniqueid></movie>",
])
def test_anything_but_a_well_formed_sidecar_with_typed_ids_is_missing_evidence(tmp_path, body):
    path = nfo(tmp_path / "Heat (1995).nfo", body)

    assert read_nfo_ids(path, "movie") == {}


def test_an_oversized_sidecar_is_not_read(tmp_path):
    padding = "<plot>" + "x" * MAX_NFO_BYTES + "</plot>"
    path = nfo(tmp_path / "Heat (1995).nfo",
               f"<movie>{padding}<uniqueid type='tmdb'>949</uniqueid></movie>")

    assert read_nfo_ids(path, "movie") == {}


def test_a_link_or_a_directory_is_not_read(tmp_path):
    real = nfo(tmp_path / "elsewhere.nfo", "<movie><uniqueid type='tmdb'>949</uniqueid></movie>")
    link = tmp_path / "Heat (1995).nfo"
    os.symlink(real, link)
    (tmp_path / "Ronin (1998).nfo").mkdir()

    assert read_nfo_ids(link, "movie") == {}
    assert read_nfo_ids(tmp_path / "Ronin (1998).nfo", "movie") == {}
    assert read_nfo_ids(tmp_path / "absent.nfo", "movie") == {}


def test_an_id_in_the_name_comes_first_and_a_disagreeing_sidecar_is_a_conflict(tmp_path):
    video = touch(tmp_path / "Heat (1995) [imdbid-tt0113277].mkv")
    nfo(video.with_suffix(".nfo"), "<movie><uniqueid type='imdb'>tt0091183</uniqueid></movie>")

    entry = scan(tmp_path)[video.name]

    assert (entry["provider_ids"], entry["provider_id_source"]) == ({"imdb": "tt0113277"}, "filename")
    assert entry["provider_id_conflict"] == {"imdb": "tt0091183"}
    assert entry["provider_id_conflict_source"] == "nfo"


def test_a_sidecar_that_agrees_with_the_name_is_no_conflict(tmp_path):
    video = touch(tmp_path / "Heat (1995) [imdbid-tt0113277].mkv")
    write_movie_nfo(video, FILM_META)

    assert scan(tmp_path)[video.name]["provider_id_conflict"] is None


def test_a_path_only_request_is_completed_from_its_sidecar_too(tmp_path):
    video = touch(tmp_path / "Heat (1995)" / "Heat (1995).mkv")
    write_movie_nfo(video, FILM_META)

    completed = main._complete_file_entries([{"path": str(video)}])[0]

    assert completed["provider_ids"]["tmdb"] == 949


def test_subtitles_and_audio_are_never_given_a_sidecars_ids(tmp_path):
    video = touch(tmp_path / "Heat (1995)" / "Heat (1995).mkv")
    touch(video.with_suffix(".srt"))
    write_movie_nfo(video, FILM_META)

    assert scan(tmp_path)["Heat (1995).srt"]["provider_ids"] is None


class OnlyById:
    """A provider that knows film 949 and counts any attempt to search."""

    enabled = True
    searches = 0

    async def search_movie(self, query, year=None):
        type(self).searches += 1
        return []

    async def get_movie_details(self, movie_id):
        return {"id": movie_id, "title": "Heat", "release_date": "1995-12-15",
                "imdb_id": "tt0113277", "belongs_to_collection": None}


def match_scanned(tmp_path, monkeypatch, entry):
    from app.core.cache import provider_cache
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    OnlyById.searches = 0
    monkeypatch.setattr(main, "tmdb", OnlyById())
    monkeypatch.setattr(main.omdb, "enabled", False, raising=False)
    provider_cache.clear()
    request = main.MatchRequest(files=[entry], datasource="tmdb")
    return asyncio.run(main._match_files_impl(request, progress={}))["results"][0]


def test_a_sidecars_id_identifies_the_film_without_a_title_search(tmp_path, monkeypatch):
    video = touch(tmp_path / "Heat (1995)" / "Heat (1995).mkv")
    write_movie_nfo(video, FILM_META)

    result = match_scanned(tmp_path, monkeypatch, scan(tmp_path)[video.name])

    assert OnlyById.searches == 0
    assert result["metadata"]["tmdbid"] == 949
    assert result["pinned"] is False and result["decision"] == "confirmed"


def test_a_sidecar_that_contradicts_the_name_holds_the_match_and_says_which(tmp_path, monkeypatch):
    video = touch(tmp_path / "Heat (1995) [tmdbid-949].mkv")
    nfo(video.with_suffix(".nfo"), "<movie><uniqueid type='tmdb'>1000</uniqueid></movie>")

    result = match_scanned(tmp_path, monkeypatch, scan(tmp_path)[video.name])

    assert result["reason_codes"] == ["id_conflict"]
    assert "its .nfo file carries a different id" in result["reason"]


@pytest.mark.parametrize("reverse", [False, True])
def test_one_conflicting_nfo_does_not_change_another_film(tmp_path, monkeypatch, reverse):
    from app.core.cache import provider_cache

    clean = touch(tmp_path / "clean" / "Heat (1995) [tmdbid-949].mkv")
    held = touch(tmp_path / "held" / clean.name)
    nfo(held.with_suffix(".nfo"), "<movie><uniqueid type='tmdb'>1000</uniqueid></movie>")
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main, "tmdb", OnlyById())
    monkeypatch.setattr(main.omdb, "enabled", False, raising=False)
    provider_cache.clear()
    files = main._scan_dir_sync(str(tmp_path), True, {"seen": 0, "media": 0})["files"]
    request = main.MatchRequest(files=sorted(files, key=lambda f: f["path"], reverse=reverse),
                                datasource="tmdb")
    rows = asyncio.run(main._match_files_impl(request, progress={}))["results"]
    by_path = {r["original"]: r for r in rows}
    assert by_path[str(clean)]["decision"] == "confirmed"
    assert by_path[str(held)]["reason_codes"] == ["id_conflict"]
    assert ".nfo file" in by_path[str(held)]["reason"]
    provider_cache.clear()


def test_same_stem_audio_cannot_claim_a_standalone_caption(tmp_path):
    audio = touch(tmp_path / "Movie.mp3")
    caption = touch(tmp_path / "Movie.en.srt")
    sub = {"path": str(caption), "filename": caption.name}
    results = [{"original": str(audio), "matched": True, "score": 1,
                "new_path": str(tmp_path / "Song.mp3")}]
    assert main._pair_subtitles([sub], [], results) == [sub]
    assert len(results) == 1
