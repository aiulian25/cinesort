"""Remapping a match onto another row — FIX-009.

The drag-to-remap gesture swapped whole match objects between rows, `original`
and `new_path` included. Reproduced in a browser: after remapping, selecting
only the row that showed Alpha.S01E01.mkv submitted Beta.S01E02.mp4 — the
other, unselected file — under its own .mp4. The "remap" had changed no
operation at all; it had only moved one to a different row.

A remap now moves the match's IDENTITY, and the planner rebuilds each row's
destination from that row's own file. (FIX-010 folded the single-row
/api/replan into /api/plan; these call it with one row.) The test that matters most here is the
drift guard: a row replanned with its OWN metadata must land exactly where the
live match put it, because the two are one plan computed by two paths.
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402
from test_match_overrides import (              # noqa: E402
    episode_file, movie_file, run_match, stub_providers,  # noqa: F401
)

import app.main as main                          # noqa: E402

SERIES_TEMPLATE = "{n}/Season {s}/{n} - {s00e00} - {t}"
MOVIE_TEMPLATE = "{n} ({y})/{n} ({y}) [{vf}]"


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def replan(client, original, file, metadata, template, output_dir=None,
           action="move"):
    """One row through the planner. Returns (status_code, row)."""
    response = client.post("/api/plan", json={
        "rows": [{"original": original, "file": file, "metadata": metadata}],
        "template": template, "output_dir": output_dir, "action": action})
    body = response.json()
    return response.status_code, (body["rows"][0] if response.status_code == 200 else body)


# ── the plan belongs to the row's own file ───────────────────────────────

def test_a_remapped_episode_keeps_its_own_extension_and_folder(client):
    """Beta's title, Alpha's file: the extension and the folder the plan is
    rooted in are Alpha's, because Alpha is what will be renamed."""
    alpha = "/media/tv/Alpha Show/Season 1/Alpha.Show.S01E01.mkv"
    beta_identity = {"show": "Beta Show", "show_year": 2002, "season": 1,
                     "episode": 2, "title": "Beta Second", "datasource": "tvmaze"}

    _, plan = replan(client, original=alpha, file={"path": alpha},
                     metadata=beta_identity, template=SERIES_TEMPLATE)

    assert plan["original"] == alpha
    assert plan["new_path"] == ("/media/tv/Alpha Show/Beta Show/Season 1/"
                                "Beta Show - S01E02 - Beta Second.mkv")
    assert plan["new_name"].endswith(".mkv")


def test_the_files_own_technical_tags_are_kept(client):
    """{vf} describes the file, not the title — the remapped film's metadata
    never carried one, and must not erase this file's."""
    path = "/media/movies/Some.Film.2160p.mkv"
    _, plan = replan(client, original=path,
                     file={"path": path, "video_format": "2160p"},
                     metadata={"title": "Inception", "year": 2010, "datasource": "tmdb"},
                     template=MOVIE_TEMPLATE)

    assert plan["new_name"] == "Inception (2010) [2160p].mkv"
    assert plan["new_path"].startswith("/media/movies/")


def test_a_replan_with_a_destination_folder_roots_there(client, tmp_path, monkeypatch):
    path = "/media/movies/Film.mkv"
    _, plan = replan(client, original=path, file={"path": path},
                     metadata={"title": "Inception", "year": 2010},
                     template="{n} ({y})", output_dir=str(tmp_path))

    assert plan["new_path"] == str(tmp_path / "Inception (2010).mkv")


# ── the drift guard ──────────────────────────────────────────────────────

def test_a_replan_of_its_own_match_reproduces_the_live_plan(client):
    """The base folder and preview rules are shared with the live match, so a
    row that is 'remapped' to the identity it already had lands on exactly the
    path Match gave it. If these ever diverge, a remap moves files somewhere a
    fresh match would not."""
    data = run_match(files=[episode_file()], datasource="tmdb",
                     selected_show_id=1396, selected_show_name="Breaking Bad",
                     template=SERIES_TEMPLATE)
    live = data["results"][0]
    assert live["matched"]

    _, plan = replan(client, original=live["original"], file=episode_file(),
                     metadata=live["metadata"], template=SERIES_TEMPLATE)

    assert plan["new_path"] == live["new_path"]
    assert plan["preview"] == live["preview"]


def test_a_replanned_film_reproduces_the_live_plan(client):
    data = run_match(files=[movie_file(clean_name="xzqvw", year=1955)],
                     datasource="tmdb", selected_movie_id="tt1375666",
                     selected_movie_source="omdb", template=MOVIE_TEMPLATE)
    live = data["results"][0]
    assert live["matched"]

    _, plan = replan(client, original=live["original"],
                     file=movie_file(clean_name="xzqvw", year=1955),
                     metadata=live["metadata"], template=MOVIE_TEMPLATE)

    assert plan["new_path"] == live["new_path"]


# ── what is refused rather than approximated ─────────────────────────────

def test_music_is_refused(client):
    """Its live binding chooses between the folder's album and MusicBrainz's
    from information a stored match does not keep."""
    _, row = replan(client, original="/media/music/01 Track.flac",
                    file={}, metadata={"artist": "Nirvana", "album": "Nevermind"},
                    template="{artist}/{album}/{track} {t}")

    assert "Music" in row["error"]
    assert "new_path" not in row


def test_a_match_without_a_title_is_refused(client):
    _, row = replan(client, original="/media/x.mkv", file={},
                    metadata={"datasource": "tmdb"}, template="{n}")
    assert "no title" in row["error"]


def test_a_replan_obeys_the_path_policy(client, tmp_path, monkeypatch):
    inside = tmp_path / "library"
    inside.mkdir()
    monkeypatch.setenv("CINESORT_BROWSE_ROOTS", str(inside))
    monkeypatch.setenv("CINESORT_SCOPE_TO_BROWSE_ROOTS", "1")

    _, row = replan(client, original=str(tmp_path / "elsewhere.mkv"), file={},
                    metadata={"title": "Inception", "year": 2010},
                    template="{n} ({y})")

    # A row outside the roots cannot be planned; the worker refuses it with a
    # 403 if it is submitted anyway (FIX-008).
    assert "restricted to the configured roots" in row["error"]


# ── the client: structural guards on the shape that was exploitable ──────

APP_JS = (Path(__file__).resolve().parent.parent / "app" / "static" / "app.js").read_text()


def test_rename_submits_the_rows_own_file():
    """Not runtime — the browser run is that — but it fails if the submitted
    source goes back to being whatever the match object happens to hold."""
    body = APP_JS[APP_JS.index("async function doRename()"):]
    body = body[:body.index("\n}\n")]
    assert "const source = scannedFiles[i].path;" in body
    assert "original: source," in body
    assert "original: m.original" not in body


def test_the_remap_never_swaps_whole_match_objects():
    drop = APP_JS[APP_JS.index("    drop(e, targetIdx, targetPane) {"):]
    drop = drop[:drop.index("\n    },\n")]
    assert "matchResults[draggedIdx] = matchResults[targetIdx]" not in drop
    assert "remapRows(draggedIdx, targetIdx)" in drop


# ── What the re-plan used to drop ────────────────────────────────────────

RENDER_TEMPLATE = "{name}/Season {s}/{name} - {s00e00} - {title}"
EPISODE_META = {"show": "Breaking Bad", "season": 1, "episode": 1, "title": "Pilot"}


def test_a_subtitle_keeps_its_language_tag_through_a_re_plan():
    """A subtitle is named from its VIDEO's metadata, so the template renders
    a video name and `.en` is lost. The live match has a post-pass for this;
    the re-plan did not, so editing the template renamed
    `Show.S01E01.en.srt` to `Show - S01E01 - Pilot.srt` — dropping the tag a
    media server picks the track by, and the only thing telling two
    subtitles of one episode apart."""
    original = "/media/tv/Breaking.Bad.S01E01.en.srt"
    new_path, _ = main._render_row(original, main._file_entry(Path(original)),
                                   EPISODE_META, RENDER_TEMPLATE, None)

    assert new_path.name == "Breaking Bad - S01E01 - Pilot.en.srt"


def test_two_subtitles_of_one_episode_still_differ():
    """The failure the dropped tag causes: both would land on one name."""
    names = set()
    for language in ("en", "es"):
        original = f"/media/tv/Breaking.Bad.S01E01.{language}.srt"
        new_path, _ = main._render_row(original, main._file_entry(Path(original)),
                                       EPISODE_META, RENDER_TEMPLATE, None)
        names.add(new_path.name)

    assert len(names) == 2


def test_a_subtitle_with_no_language_tag_gains_none():
    original = "/media/tv/Breaking.Bad.S01E01.srt"
    new_path, _ = main._render_row(original, main._file_entry(Path(original)),
                                   EPISODE_META, RENDER_TEMPLATE, None)

    assert new_path.name == "Breaking Bad - S01E01 - Pilot.srt"


def test_a_multi_episode_file_keeps_its_joined_title():
    """The match renders the whole span's titles; only the anchor episode's
    was stored, so a template edit renamed the file to a different name than
    the one the review showed."""
    original = "/media/tv/Breaking.Bad.S01E01E02.mkv"
    metadata = dict(EPISODE_META, range_title="Pilot & Cat's in the Bag")
    new_path, _ = main._render_row(original, main._file_entry(Path(original)),
                                   metadata, RENDER_TEMPLATE, None)

    assert new_path.name == "Breaking Bad - S01E01-E02 - Pilot & Cat's in the Bag.mkv"


def test_a_single_episode_is_rendered_exactly_as_before():
    original = "/media/tv/Breaking.Bad.S01E01.mkv"
    new_path, _ = main._render_row(original, main._file_entry(Path(original)),
                                   EPISODE_META, RENDER_TEMPLATE, None)

    assert new_path.name == "Breaking Bad - S01E01 - Pilot.mkv"
