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


# ── CS-004: a re-plan names the range the match verified ─────────────────

def test_a_replan_uses_the_aired_range_end_the_match_stored():
    """Under an episode order the file's own numbers are the SOURCE order's.
    The file says E05-E06; the match verified aired S01E01-E02."""
    original = "/media/tv/Breaking.Bad.S01E05-E06.mkv"
    metadata = dict(EPISODE_META, episode_end=2, range_title="Pilot & Cat's in the Bag")
    new_path, _ = main._render_row(original, main._file_entry(Path(original)),
                                   metadata, RENDER_TEMPLATE, None)

    assert new_path.name == "Breaking Bad - S01E01-E02 - Pilot & Cat's in the Bag.mkv"


def test_a_stored_single_episode_is_not_given_the_files_range_back():
    """`episode_end: None` is a verified single episode, not a missing value."""
    original = "/media/tv/Breaking.Bad.S01E01-E02.mkv"
    new_path, _ = main._render_row(original, main._file_entry(Path(original)),
                                   dict(EPISODE_META, episode_end=None), RENDER_TEMPLATE, None)

    assert new_path.name == "Breaking Bad - S01E01 - Pilot.mkv"


# ── CS-009: a re-plan cannot print an ordinal nobody looked up ────────────

ORDINAL_TEMPLATE = "{n} - {absolute} - {t}"


def test_a_template_that_needs_the_ordinal_asks_for_a_rematch_when_it_is_unknown():
    """Only the season the file named was fetched, so the show-wide number was
    never derived. Rendering it empty would give 'Breaking Bad -  - Pilot'."""
    original = "/media/tv/Breaking.Bad.S01E01.mkv"

    with pytest.raises(main.NotRenderable) as refusal:
        main._render_row(original, main._file_entry(Path(original)), EPISODE_META,
                         ORDINAL_TEMPLATE, None)

    assert "{absolute}" in str(refusal.value) and "Run Match again" in str(refusal.value)


def test_a_match_that_carries_the_ordinal_re_plans_with_it():
    original = "/media/tv/Breaking.Bad.S01E01.mkv"
    new_path, _ = main._render_row(original, main._file_entry(Path(original)),
                                   dict(EPISODE_META, absolute=1), ORDINAL_TEMPLATE, None)

    assert new_path.name == "Breaking Bad - 1 - Pilot.mkv"


def test_a_file_numbered_by_ordinal_re_plans_from_its_own_number():
    original = "/media/tv/Breaking Bad - 07.mkv"
    new_path, _ = main._render_row(original, main._file_entry(Path(original)),
                                   EPISODE_META, ORDINAL_TEMPLATE, None)

    assert new_path.name == "Breaking Bad - 7 - Pilot.mkv"


# ── CS-019: a position corrected by an order survives a template change ──

def test_changing_the_template_keeps_the_position_the_order_corrected(client, monkeypatch, tmp_path):
    """The file says S01E01; the imported DVD order says that is aired
    S01E02. Re-planning with another template renders the corrected
    position, and the row still says which order and version it came from."""
    import asyncio
    from tests.test_episode_orders import (
        DVD_GROUP, GroupedTMDb, SHOW_ID, disc_file, imported,
    )
    from app.core.cache import provider_cache

    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(main, "tmdb", GroupedTMDb())
    provider_cache.clear()
    imported()
    file = disc_file(1, 1)
    matched = asyncio.run(main._match_files_impl(main.MatchRequest(
        files=[file], datasource="tmdb", selected_show_id=SHOW_ID,
        template=SERIES_TEMPLATE), progress={}))["results"][0]
    assert matched["new_name"] == "Test Show - S01E02 - Two.mkv"

    status, plan = replan(client, original=file["path"], file=file,
                          metadata=matched["metadata"], template="{n} {s}x{e} {t}")

    assert status == 200
    assert plan["new_name"] == "Test Show 1x2 Two.mkv"
    assert matched["metadata"]["episode_order"] == {
        "name": "DVD Order", "version": 1, "group_id": DVD_GROUP}
    assert main._history_metadata(matched["metadata"])["episode_order"]["version"] == 1
    provider_cache.clear()


# ── CS-020: a corrected file keeps its correction through a template edit ─

def test_editing_the_template_does_not_restore_the_detected_range(client, monkeypatch, tmp_path):
    """The file says E01-E02; a person chose E03-E04. Re-planning renders the
    chosen run — it used to be possible only by re-detecting, which brought
    the wrong range back."""
    from tests.test_match_overrides import SeasonsTMDb, choice, numbered

    monkeypatch.setattr(main, "tmdb", SeasonsTMDb())
    monkeypatch.chdir(tmp_path)
    file = numbered(1, episode_end=2, correction=choice((1, 3), (1, 4)))
    matched = run_match(files=[file], datasource="tmdb", template=SERIES_TEMPLATE)["results"][0]
    assert "S01E03-E04" in matched["new_name"]

    status, plan = replan(client, original=file["path"], file=file,
                          metadata=matched["metadata"], template="{n} {s00e00}")

    assert status == 200
    assert plan["new_name"] == "Breaking Bad S01E03-E04.mkv"


def test_a_corrected_single_episode_replans_without_the_files_old_range_end(client, monkeypatch, tmp_path):
    from tests.test_match_overrides import SeasonsTMDb, choice, numbered

    monkeypatch.setattr(main, "tmdb", SeasonsTMDb())
    monkeypatch.chdir(tmp_path)
    file = numbered(1, episode_end=2, correction=choice((2, 1)))
    matched = run_match(files=[file], datasource="tmdb", template=SERIES_TEMPLATE)["results"][0]

    _, plan = replan(client, original=file["path"], file=file,
                     metadata=matched["metadata"], template="{n} {s00e00}")

    assert plan["new_name"] == "Breaking Bad S02E01.mkv"


# ── CS-022: an album applied to files, then planned ──────────────────────

def applied_release(client, tmp_path, monkeypatch, tagged):
    """Apply the two-disc release to files tagged (disc, track) and return
    the result rows by filename."""
    from tests.test_music_releases import RELEASE_ID, audio, two_disc_release

    async def get_release(release_id):
        return two_disc_release()

    monkeypatch.setattr(main.mb, "get_release", get_release)
    monkeypatch.setattr(main, "cached", lambda key, factory: factory())
    files = [audio(tmp_path, name, disc=disc, track=number) for name, disc, number in tagged]
    response = client.post("/api/music/release/apply", json={
        "release_id": RELEASE_ID, "files": files,
        "template": "{albumartist}/{album}/{disc}-{track} {title}"})
    assert response.status_code == 200, response.text
    return {row["filename"]: row for row in response.json()["results"]}


def plan_of(client, rows):
    response = client.post("/api/plan", json={
        "template": "{albumartist}/{album}/{disc}-{track} {title}", "action": "move",
        "rows": [{"original": row["original"], "path": row["new_path"], "selected": True}
                 for row in rows]})
    assert response.status_code == 200, response.text
    return response.json()


def test_a_clean_release_plans_to_the_paths_and_discs_it_was_applied_with(client, tmp_path,
                                                                         monkeypatch):
    rows = applied_release(client, tmp_path, monkeypatch,
                           [("a.flac", 1, 2), ("b.flac", 2, 2)])

    plan = plan_of(client, rows.values())

    assert plan["conflicts"] == []
    assert sorted(row["new_name"] for row in plan["rows"]) == [
        "1-02 Paranoid Android.flac", "2-02 Pearly.flac"]
    assert all(row["decision"] == "confirmed" for row in rows.values())


def test_two_files_placed_on_one_track_are_held_and_the_plan_refuses_the_pair(client, tmp_path,
                                                                              monkeypatch):
    """Held at the mapping, with the reason — and if both are ticked anyway
    the plan still says they would land on one name."""
    rows = applied_release(client, tmp_path, monkeypatch,
                           [("a.flac", 1, 1), ("b.flac", 1, 1)])

    assert all(row["decision"] == "review" and "track_claimed_twice" in row["reason_codes"]
               for row in rows.values())
    plan = plan_of(client, rows.values())

    assert [conflict["type"] for conflict in plan["conflicts"]] == ["duplicate_destination"]


# ── CS-024: the plan's shortcuts keep every refusal it had ───────────────

def scoped_rows(tmp_path, monkeypatch):
    """A library the path policy allows, a folder it does not, and a link
    inside the library that points out of it."""
    from app.core import scope

    library, outside = tmp_path / "library", tmp_path / "outside"
    library.mkdir()
    outside.mkdir()
    for folder in (library, outside):
        (folder / "Film.2010.mkv").write_bytes(b"x")
    (library / "Second.2010.mkv").write_bytes(b"x")
    (library / "Linked.2010.mkv").symlink_to(outside / "Film.2010.mkv")
    monkeypatch.setenv(scope.BROWSE_ROOTS_VAR, str(library))
    monkeypatch.setenv(scope.SCOPE_FLAG, "1")
    return library, outside


def planned_row(client, path):
    status, row = replan(client, original=str(path), file={"path": str(path)},
                         metadata={"title": "Inception", "year": 2010, "datasource": "tmdb"},
                         template="{n} ({y})")
    assert status == 200
    return row


def test_with_the_path_policy_on_a_row_outside_the_roots_is_still_refused(client, tmp_path,
                                                                         monkeypatch):
    library, outside = scoped_rows(tmp_path, monkeypatch)

    assert planned_row(client, library / "Film.2010.mkv")["error"] is None
    assert planned_row(client, library / "Second.2010.mkv")["error"] is None
    assert "restricted to the configured roots" in planned_row(
        client, outside / "Film.2010.mkv")["error"]


def test_a_link_out_of_the_roots_is_refused_though_its_folder_was_allowed(client, tmp_path,
                                                                         monkeypatch):
    """The folder's location is worked out once for the plan. A file that is
    a link is not where its folder is, so it is checked on its own."""
    library, _outside = scoped_rows(tmp_path, monkeypatch)
    metadata = {"title": "Inception", "year": 2010, "datasource": "tmdb"}
    rows = [{"original": str(library / name), "file": {"path": str(library / name)},
             "metadata": metadata}
            for name in ("Film.2010.mkv", "Linked.2010.mkv", "Second.2010.mkv")]

    body = client.post("/api/plan", json={"rows": rows, "template": "{n} ({y})",
                                          "action": "move"}).json()

    errors = [row["error"] for row in body["rows"]]
    assert errors[0] is None and errors[2] is None
    assert "restricted to the configured roots" in errors[1]


def test_a_relative_path_is_still_checked_the_long_way(client, tmp_path, monkeypatch):
    library, _outside = scoped_rows(tmp_path, monkeypatch)

    row = planned_row(client, Path("../../etc/passwd"))

    assert "restricted to the configured roots" in row["error"]


@pytest.mark.parametrize("source", ["tvmaze", "tmdb", "omdb"])
@pytest.mark.parametrize("external", [None, "tt0903747"])
def test_tvmaze_id_survives_replan_and_replay(client, monkeypatch, source, external):
    from types import SimpleNamespace
    from app.api.tvmaze import TVMazeShow, TVMazeEpisode

    async def search(query):
        return [TVMazeShow(169, "Breaking Bad", 2008, imdb_id=external)]

    async def episodes(show_id):
        return [TVMazeEpisode(1, 1, "Pilot")]

    monkeypatch.setattr(main.tvmaze, "search_shows", search)
    monkeypatch.setattr(main.tvmaze, "get_episodes", episodes)
    template = "{n} [{id}] [tmdbid-{tmdbid}] [imdbid-{imdbid}]"
    live = run_match(files=[episode_file()], datasource=source, template=template)["results"][0]
    meta = live["metadata"]
    assert meta["datasource"] == "tvmaze" and meta["fallback"] == (source != "tvmaze")
    assert "[169]" in live["new_name"]
    _, planned = replan(client, live["original"], episode_file(), meta, template)
    assert planned["new_name"] == live["new_name"]
    for naming in (None, live["naming"]):
        entry = SimpleNamespace(metadata=main._history_metadata(meta), naming=naming,
                                destination=live["new_path"])
        bindings, _, _ = main._reapply_inputs(entry, template)
        assert str(bindings["id"]) == "169" and not bindings.get("tmdbid")
        assert bindings.get("imdbid", "") == (external or "")
    remembered = main._row_from_store(episode_file(), {"metadata": meta, "saved": "now",
                                      "evidence": "renamed"}, "{n} [{id}]", None)
    assert "[169]" in remembered["new_name"]


def test_legacy_tvmaze_missing_id_requires_rematch_only_for_id(client):
    meta = {"show": "Show", "datasource": "tvmaze", "imdbid": "tt1234567"}
    _, held = replan(client, episode_file()["path"], episode_file(), meta, "{n} {id}")
    assert "again" in held["error"]
    _, ok = replan(client, episode_file()["path"], episode_file(), meta, "{n} {imdbid}")
    assert ok["new_name"] == "Show tt1234567.mkv"


@pytest.mark.parametrize("meta,expected", [
    ({"datasource": "tmdb", "show": "Show", "show_id": "42", "imdbid": "tt1"}, "42"),
    ({"datasource": "tmdb", "title": "Film", "tmdbid": "31", "imdbid": "tt2"}, "31"),
    ({"datasource": "omdb", "title": "Film", "imdbid": "tt3"}, "tt3"),
])
def test_provider_record_ids_for_other_sources(meta, expected):
    assert main.bindings_from_metadata(meta)["id"] == expected


@pytest.mark.parametrize("kind", ["regular", "remapped", "imported"])
def test_replay_after_edit(client, tmp_path, monkeypatch, kind):
    (tmp_path / "A").mkdir()
    (tmp_path / "B").mkdir()
    monkeypatch.setattr(main, "history", main.RenameHistory(tmp_path / "history.json"))
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path))
    source = tmp_path / "Breaking.Bad.S01E01.mkv"
    source.write_bytes(b"film")
    file = episode_file(str(source))
    live = run_match(files=[file], datasource="tmdb", selected_show_id=1396,
                     selected_show_name="Breaking Bad", template=SERIES_TEMPLATE,
                     output_dir=str(tmp_path / "A"))["results"][0]
    assert live["matched"]
    template = "{n} [{vf}]"
    base = tmp_path / "B"
    row = {"original": str(source), "file": dict(file, video_format="1080p"),
           "metadata": live["metadata"], "naming": live["naming"]}
    if kind == "remapped":
        row["metadata"] = dict(row["metadata"], show="Another")
    planned = client.post("/api/plan", json={"rows": [row], "template": template,
                           "output_dir": str(base)}).json()["rows"][0]
    if kind == "imported":
        fixed = dict(row, path=planned["new_path"], naming=planned["naming"], metadata=None)
        planned = client.post("/api/plan", json={"rows": [fixed], "template": SERIES_TEMPLATE}
                              ).json()["rows"][0]
    title = "Another" if kind == "remapped" else "Breaking Bad"
    assert planned["new_path"] == str(base / f"{title} [1080p].mkv")
    op = {**row, **planned, "template": template}
    assert client.post("/api/rename", json={"operations": [op], "action": "move"}).json()["success"]
    saved = main.history.get_recent()[0]
    assert saved.naming["base"] == str(base)
    replay = client.post("/api/history/reapply", json={"id": saved.id, "template": template})
    assert replay.json()["unchanged"]
