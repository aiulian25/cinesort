"""The plan that is shown is the plan that runs — FIX-010.

Reproduced before the change:
  * a dry run onto an occupied destination reported success; the same COPY
    was refused (R08);
  * a RENAME was cleared against the template path, reported 0 conflicts,
    and was then refused in place, where its real destination was occupied;
  * three files bound for one destination produced two pairwise records, so
    no single Skip or Bump could resolve the plan.
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                          # noqa: E402
from app.core import planner                     # noqa: E402
from app.core.renamer import RenameAction, execute_rename, replacement_review   # noqa: E402

MOVIE = {"title": "Inception", "year": 2010, "datasource": "tmdb"}


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def plan(client, rows, template="{n} ({y})", action="move", output_dir=None):
    response = client.post("/api/plan", json={
        "rows": rows, "template": template, "action": action, "output_dir": output_dir})
    assert response.status_code == 200, response.text
    return response.json()


def movie_row(path, **extra):
    return {"original": str(path), "file": {"path": str(path)},
            "metadata": dict(MOVIE), **extra}


# ── effective paths ──────────────────────────────────────────────────────

def test_a_rename_lands_beside_its_source():
    source = Path("/media/tv/Season 1/a.mkv")
    planned = Path("/media/tv/Show - S01E01.mkv")

    assert planner.effective_destination(source, planned, RenameAction.RENAME) == \
        Path("/media/tv/Season 1/Show - S01E01.mkv")
    assert planner.effective_destination(source, planned, RenameAction.MOVE) == planned


def test_a_rename_conflict_is_judged_where_the_rename_really_lands(tmp_path):
    """The template path is free; the in-place path is not. Before this, the
    conflict list said 0 and the RENAME was refused at the commit."""
    season = tmp_path / "tv" / "Season 1"
    season.mkdir(parents=True)
    source = season / "Breaking.Bad.S01E01.mkv"
    source.write_bytes(b"ep")
    (season / "Breaking Bad - S01E01.mkv").write_bytes(b"already here")
    operation = {"original": str(source),
                 "new_path": str(tmp_path / "tv" / "Breaking Bad - S01E01.mkv")}

    assert planner.find_conflicts([operation], RenameAction.MOVE) == []
    conflicts = planner.find_conflicts([operation], RenameAction.RENAME)

    assert len(conflicts) == 1 and conflicts[0]["type"] == "file_exists"
    assert conflicts[0]["destination"] == str(season / "Breaking Bad - S01E01.mkv")


def test_two_renames_to_one_name_collide_only_in_the_same_folder(tmp_path):
    first = {"original": str(tmp_path / "a" / "x.mkv"), "new_path": "/lib/Film.mkv"}
    second = {"original": str(tmp_path / "b" / "y.mkv"), "new_path": "/lib/Film.mkv"}

    assert planner.duplicate_destinations([first, second], RenameAction.MOVE)
    assert planner.duplicate_destinations([first, second], RenameAction.RENAME) == []


# ── conflicts are per destination, not per pair ──────────────────────────

def test_a_three_way_collision_is_one_record_naming_all_three():
    operations = [{"original": f"/in/{name}.mkv", "new_path": "/lib/Film.mkv"}
                  for name in ("a", "b", "c")]

    conflicts = planner.find_conflicts(operations, RenameAction.MOVE,
                                       occupied=lambda _path: False)

    assert len(conflicts) == 1
    assert conflicts[0]["files"] == ["/in/a.mkv", "/in/b.mkv", "/in/c.mkv"]


def test_replace_consent_covers_a_file_but_not_a_folder(tmp_path):
    source = tmp_path / "in.mkv"
    source.write_bytes(b"x")
    taken = tmp_path / "taken.mkv"
    taken.write_bytes(b"y")
    folder = tmp_path / "folder.mkv"
    folder.mkdir()

    def ops(destination):
        return [{"original": str(source), "new_path": str(destination),
                 "replace_existing": True}]

    reviewed = ops(taken)
    conflict = planner.find_conflicts(reviewed, RenameAction.MOVE)[0]
    reviewed[0]["replacement_review"] = conflict["replacement_review"]
    assert planner.find_conflicts(reviewed, RenameAction.MOVE) == []
    assert planner.find_conflicts(ops(folder), RenameAction.MOVE)[0]["type"] == "file_exists"


def test_a_file_already_in_place_is_not_a_conflict(tmp_path):
    source = tmp_path / "Film (2010).mkv"
    source.write_bytes(b"x")
    assert planner.find_conflicts(
        [{"original": str(source), "new_path": str(source)}], RenameAction.MOVE) == []


# ── "Rename → (N)" ───────────────────────────────────────────────────────

def test_a_unique_name_steps_over_an_existing_suffix(tmp_path):
    (tmp_path / "Film.mkv").write_bytes(b"1")
    (tmp_path / "Film (2).mkv").write_bytes(b"2")

    chosen = planner.unique_destination(tmp_path / "in.mkv", tmp_path / "Film.mkv",
                                        RenameAction.MOVE, set(),
                                        planner.occupied_on_disk)

    assert chosen == tmp_path / "Film (3).mkv"


def test_a_unique_name_avoids_names_the_batch_already_claimed(tmp_path):
    taken = {str(tmp_path / "Film.mkv"), str(tmp_path / "Film (2).mkv")}
    chosen = planner.unique_destination(tmp_path / "in.mkv", tmp_path / "Film.mkv",
                                        RenameAction.MOVE, taken, lambda _p: False)
    assert chosen.name == "Film (3).mkv"


def test_bumping_every_row_of_a_three_way_collision_resolves_it(client, tmp_path):
    """Each bump used to append " (2)" in the browser, so all three became the
    same "(2)" — and an existing "(2)" on disk was landed on."""
    (tmp_path / "Inception (2010) (2).mkv").write_bytes(b"already here")
    rows = [movie_row(tmp_path / f"in{i}" / f"x{i}.mkv", unique=True) for i in range(3)]

    result = plan(client, rows, output_dir=str(tmp_path))

    names = [row["new_name"] for row in result["rows"]]
    assert names == ["Inception (2010).mkv", "Inception (2010) (3).mkv",
                     "Inception (2010) (4).mkv"]
    assert result["conflicts"] == []


def test_the_row_you_did_not_bump_keeps_its_name(client, tmp_path):
    """Order-independent: the bumped row moves out of the way."""
    rows = [movie_row(tmp_path / "a" / "a.mkv", unique=True),
            movie_row(tmp_path / "b" / "b.mkv")]

    result = plan(client, rows, output_dir=str(tmp_path))

    assert [row["new_name"] for row in result["rows"]] == \
        ["Inception (2010) (2).mkv", "Inception (2010).mkv"]
    assert result["conflicts"] == []


def test_an_unresolved_duplicate_is_reported_once_with_every_source(client, tmp_path):
    rows = [movie_row(tmp_path / f"in{i}" / f"x{i}.mkv") for i in range(3)]

    result = plan(client, rows, output_dir=str(tmp_path))

    assert len(result["conflicts"]) == 1
    assert len(result["conflicts"][0]["files"]) == 3


def test_skipping_one_of_three_leaves_the_other_two_in_conflict(client, tmp_path):
    """Skip used to strike out the whole record."""
    rows = [movie_row(tmp_path / f"in{i}" / f"x{i}.mkv") for i in range(3)]
    rows[0]["selected"] = False

    result = plan(client, rows, output_dir=str(tmp_path))

    assert len(result["conflicts"]) == 1
    assert len(result["conflicts"][0]["files"]) == 2


# ── the plan follows the current settings ───────────────────────────────

def test_a_template_change_re_renders_every_row(client, tmp_path):
    rows = [movie_row(tmp_path / "a.mkv")]

    first = plan(client, rows, template="{n} ({y})")
    second = plan(client, rows, template="{n}")

    assert first["rows"][0]["new_name"] == "Inception (2010).mkv"
    assert second["rows"][0]["new_name"] == "Inception.mkv"
    # Echoed, so History records the template that produced these paths.
    assert second["template"] == "{n}"


def test_a_destination_change_re_roots_every_row(client, tmp_path):
    rows = [movie_row(tmp_path / "in" / "a.mkv")]
    library = tmp_path / "library"

    result = plan(client, rows, output_dir=str(library))

    assert result["rows"][0]["new_path"] == str(library / "Inception (2010).mkv")


def test_the_rename_action_plans_the_in_place_path(client, tmp_path):
    source = tmp_path / "in" / "a.mkv"
    result = plan(client, [movie_row(source)], action="rename",
                  output_dir=str(tmp_path / "library"))

    row = result["rows"][0]
    assert row["new_path"] == str(source.parent / "Inception (2010).mkv")
    assert row["preview"] == "Inception (2010).mkv"


def test_a_hand_named_row_keeps_its_name_whatever_the_template(client, tmp_path):
    """Manual edits take precedence: a name you typed is not re-rendered."""
    typed = tmp_path / "My Own Name.mkv"
    rows = [{"original": str(tmp_path / "a.mkv"), "path": str(typed)}]

    result = plan(client, rows, template="{n} ({y}) totally different")

    assert result["rows"][0]["new_path"] == str(typed)


def test_an_unselected_row_is_rendered_but_never_conflicts(client, tmp_path):
    rows = [movie_row(tmp_path / "a" / "a.mkv"),
            movie_row(tmp_path / "b" / "b.mkv", selected=False)]

    result = plan(client, rows, output_dir=str(tmp_path))

    assert result["conflicts"] == []
    assert all("new_path" in row for row in result["rows"])


def test_a_row_the_plan_cannot_render_is_excluded_visibly(client, tmp_path):
    rows = [{"original": str(tmp_path / "01 Track.flac"), "file": {},
             "metadata": {"artist": "Nirvana", "album": "Nevermind"}},
            movie_row(tmp_path / "b.mkv")]

    result = plan(client, rows)

    assert "Music" in result["rows"][0]["error"]
    assert "new_path" in result["rows"][1]


# ── a dry run makes the same checks as the real thing ───────────────────

def test_a_dry_run_onto_an_occupied_destination_fails_like_the_real_one(tmp_path):
    """R08: TEST said success and COPY refused."""
    source = tmp_path / "a.mkv"
    source.write_bytes(b"incoming")
    occupied = tmp_path / "lib" / "Taken.mkv"
    occupied.parent.mkdir()
    occupied.write_bytes(b"curated")

    dry = execute_rename(source, occupied, RenameAction.TEST)
    real = execute_rename(source, occupied, RenameAction.COPY)

    assert dry.success is False and real.success is False
    assert dry.error == real.error
    assert occupied.read_bytes() == b"curated"


def test_a_dry_run_honours_replace_consent_but_not_for_a_folder(tmp_path):
    source = tmp_path / "a.mkv"
    source.write_bytes(b"x")
    taken = tmp_path / "taken.mkv"
    taken.write_bytes(b"y")
    folder = tmp_path / "folder.mkv"
    folder.mkdir()

    review = replacement_review(source, taken, RenameAction.TEST)
    assert execute_rename(source, taken, RenameAction.TEST, replace_existing=review).success
    assert not execute_rename(source, folder, RenameAction.TEST,
                              replace_existing=True).success


def test_a_dry_run_changes_nothing_on_disk(tmp_path):
    source = tmp_path / "a.mkv"
    source.write_bytes(b"x")
    destination = tmp_path / "new" / "deep" / "b.mkv"

    assert execute_rename(source, destination, RenameAction.TEST).success
    assert not (tmp_path / "new").exists()       # not even the folders
    assert source.exists()


def test_a_dry_run_of_a_file_already_in_place_is_a_no_op(tmp_path):
    source = tmp_path / "Film (2010).mkv"
    source.write_bytes(b"x")
    result = execute_rename(source, source, RenameAction.TEST)
    assert result.success and result.noop


# ── the worker refuses a plan that collides with itself ─────────────────

def run_batch(operations, action):
    return main._rename_sync(operations, action, "batch-1",
                             {"current": 0, "total": len(operations), "file": ""})


def test_a_self_colliding_plan_is_refused_before_anything_moves(tmp_path):
    sources = []
    for name in ("a", "b"):
        path = tmp_path / name / "x.mkv"
        path.parent.mkdir()
        path.write_bytes(name.encode())
        sources.append(path)
    destination = tmp_path / "lib" / "Film.mkv"

    with pytest.raises(ValueError) as refused:
        run_batch([{"original": str(s), "new_path": str(destination)} for s in sources],
                  RenameAction.MOVE)

    assert "would rename to Film.mkv" in str(refused.value)
    assert all(s.exists() for s in sources) and not destination.exists()


def test_renames_in_different_folders_to_one_name_are_not_a_collision(tmp_path):
    sources = []
    for name in ("a", "b"):
        path = tmp_path / name / "x.mkv"
        path.parent.mkdir()
        path.write_bytes(name.encode())
        sources.append(path)

    results, _ = run_batch([{"original": str(s), "new_path": "/anywhere/Film.mkv"}
                            for s in sources], RenameAction.RENAME)

    assert [r["success"] for r in results] == [True, True]
    assert (tmp_path / "a" / "Film.mkv").exists() and (tmp_path / "b" / "Film.mkv").exists()


# ── the client: structural guards on the shape that was wrong ────────────

APP_JS = (Path(__file__).resolve().parent.parent / "app" / "static" / "app.js").read_text()


def function_body(name: str) -> str:
    start = APP_JS.index(name)
    return APP_JS[start:APP_JS.index("\n}\n", start)]


def test_rename_asks_for_a_fresh_plan_and_records_its_template():
    """Static, not runtime — the browser run is that — but it fails if Rename
    goes back to trusting paths drawn under earlier settings."""
    body = function_body("async function doRename()")
    assert body.index("await refreshPlan()") < body.index('jobRequest(job, "/api/rename"')
    assert "template: m.naming?.template || plan.template," in body
    assert "template: elTemplate.value" not in body


def test_conflict_actions_re_plan_instead_of_striking_out_a_record():
    for handler in ("async conflictSkip(", "async conflictReplace(",
                    "async conflictKeepLargest(", "async conflictBump("):
        start = APP_JS.index(handler)
        body = APP_JS[start:APP_JS.index("\n    },\n", start)]
        assert "replanConflicts(" in body, handler
        assert "_activeConflicts.splice" not in body, handler


def test_every_settings_edit_re_plans():
    assert APP_JS.count("onPlanSettingsChanged(") >= 7     # 6 hooks + definition


def test_an_over_long_destination_does_not_take_down_the_conflict_scan():
    """Open finding 5. `Path.exists()` raises ENAMETOOLONG on a path longer
    than the filesystem allows, and the scan used to run it per row inside the
    match request — so one over-long destination failed EVERY file in the
    batch with a 500, not just the offender. The probe goes through
    describe_path now, which treats an unanswerable path as "nothing there"."""
    long_name = "x" * 400 + ".mkv"
    operations = [{"original": "/tmp/a.mkv", "new_path": f"/tmp/{long_name}"},
                  {"original": "/tmp/b.mkv", "new_path": "/tmp/b-renamed.mkv"}]

    conflicts = planner.find_conflicts(operations, RenameAction.MOVE)

    assert conflicts == []          # neither row is reported, and nothing raised


# ── CS-024: one plan asks the disk about a folder once ───────────────────
#
# A plan of 2,000 rows made about 22,000 filesystem calls: every row
# resolved its source path though nothing was being checked against it, and
# every destination was looked up in a folder that did not exist yet.

def lookups(monkeypatch):
    """Every path the planner asks the disk about, in order."""
    asked, real = [], planner.describe_path

    def recorded(path):
        asked.append(str(path))
        return real(path)

    monkeypatch.setattr(planner, "describe_path", recorded)
    return asked


def test_files_bound_for_a_folder_that_is_not_there_cost_one_lookup(tmp_path, monkeypatch):
    asked = lookups(monkeypatch)
    occupied = planner.fresh_occupancy()
    season = tmp_path / "Show" / "Season 1"

    assert not any(occupied(season / f"Show - S01E{n:02d}.mkv") for n in range(1, 101))

    assert asked == [str(season)]


def test_every_file_in_a_folder_that_exists_is_still_looked_up(tmp_path, monkeypatch):
    season = tmp_path / "Season 1"
    season.mkdir()
    (season / "taken.mkv").write_bytes(b"x")
    asked = lookups(monkeypatch)
    occupied = planner.fresh_occupancy()

    assert occupied(season / "taken.mkv") is True
    assert occupied(season / "free.mkv") is False
    assert asked == [str(season), str(season / "taken.mkv"), str(season / "free.mkv")]


def test_it_answers_as_the_plain_check_does(tmp_path):
    (tmp_path / "there").mkdir()
    (tmp_path / "there" / "file.mkv").write_bytes(b"x")
    (tmp_path / "linked").symlink_to(tmp_path / "there", target_is_directory=True)
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere", target_is_directory=True)
    (tmp_path / "a-file").write_bytes(b"x")
    paths = [tmp_path / "there" / "file.mkv", tmp_path / "there" / "other.mkv",
             tmp_path / "linked" / "file.mkv", tmp_path / "linked" / "other.mkv",
             tmp_path / "dangling" / "file.mkv", tmp_path / "missing" / "file.mkv",
             tmp_path / "a-file" / "child.mkv", tmp_path / "there", tmp_path / "dangling"]
    occupied = planner.fresh_occupancy()

    assert [occupied(path) for path in paths] == [planner.occupied_on_disk(path) for path in paths]


def test_what_one_plan_saw_is_not_what_the_next_plan_sees(tmp_path):
    """A folder that was missing a moment ago, and a file in it, appear
    between two plans. The second plan has to find them."""
    target = tmp_path / "Season 1" / "Episode.mkv"
    first = planner.fresh_occupancy()
    assert first(target) is False

    target.parent.mkdir()
    target.write_bytes(b"x")

    assert planner.fresh_occupancy()(target) is True


@pytest.mark.parametrize("action", ["move", "copy", "rename", "hardlink", "symlink", "test"])
def test_the_conflicts_found_are_the_same_with_and_without_it(tmp_path, action):
    """Duplicates, an occupied destination, a file already where it belongs,
    a consented replacement and a folder in the way — judged identically."""
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    incoming.mkdir()
    library.mkdir()
    for name in ("a.mkv", "b.mkv", "c.mkv", "d.mkv", "e.mkv", "same.mkv"):
        (incoming / name).write_bytes(b"x")
    (library / "taken.mkv").write_bytes(b"old")
    (library / "replace.mkv").write_bytes(b"old")
    (library / "a-folder.mkv").mkdir()
    operations = [
        {"original": str(incoming / "a.mkv"), "new_path": str(library / "twice.mkv")},
        {"original": str(incoming / "b.mkv"), "new_path": str(library / "twice.mkv")},
        {"original": str(incoming / "c.mkv"), "new_path": str(library / "taken.mkv")},
        {"original": str(incoming / "d.mkv"), "new_path": str(library / "replace.mkv"),
         "replace_existing": True},
        {"original": str(incoming / "e.mkv"), "new_path": str(library / "a-folder.mkv"),
         "replace_existing": True},
        {"original": str(incoming / "same.mkv"), "new_path": str(incoming / "same.mkv")},
        {"original": str(incoming / "a.mkv"), "new_path": str(library / "New" / "free.mkv")},
    ]

    plain = planner.find_conflicts(operations, action)
    shared = planner.find_conflicts(operations, action, planner.fresh_occupancy())

    assert shared == plain
    assert {conflict["type"] for conflict in plain} >= {"duplicate_destination"}


def test_a_plan_of_many_rows_asks_the_disk_a_handful_of_questions(client, tmp_path, monkeypatch):
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    incoming.mkdir()
    library.mkdir()
    rows = []
    for number in range(1, 61):
        path = incoming / f"Show.S01E{number:02d}.mkv"
        path.write_bytes(b"x")
        rows.append({"original": str(path), "file": {"path": str(path), "size": 1},
                     "metadata": {"show": "Show", "season": 1, "episode": number,
                                  "title": f"Episode {number}", "datasource": "tmdb"}})
    asked = lookups(monkeypatch)
    resolved = []
    real_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve",
                        lambda self, *args, **kwargs: resolved.append(str(self))
                        or real_resolve(self, *args, **kwargs))

    body = plan(client, rows, template="{n}/Season {s}/{n} - {s00e00} - {t}",
                output_dir=str(library))

    assert len(body["rows"]) == 60 and body["conflicts"] == []
    assert len(asked) == 1                                   # the season folder, once
    assert not any("Show.S01E" in path for path in resolved)  # no source was resolved


def test_a_destination_that_became_occupied_is_found_by_the_next_plan(client, tmp_path):
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    incoming.mkdir()
    library.mkdir()
    source = incoming / "Inception.2010.mkv"
    source.write_bytes(b"x")
    rows = [{"original": str(source), "file": {"path": str(source)}, "metadata": MOVIE}]

    assert plan(client, rows, output_dir=str(library))["conflicts"] == []
    (library / "Inception (2010).mkv").write_bytes(b"someone else's file")

    after = plan(client, rows, output_dir=str(library))
    assert [conflict["type"] for conflict in after["conflicts"]] == ["file_exists"]
    # And the rename itself still refuses, whatever any plan said.
    refused = execute_rename(source, library / "Inception (2010).mkv", RenameAction.MOVE)
    assert refused.success is False and source.exists()


def test_replace_review_is_specific_to_paths_versions_and_action(client, tmp_path):
    source = tmp_path / "incoming.mkv"
    source.write_bytes(b"incoming")
    target = tmp_path / "Inception (2010).mkv"
    target.write_bytes(b"old")
    row = movie_row(source, replace_existing=True)

    def conflicts(root=tmp_path, **settings):
        return plan(client, [row], output_dir=str(root), **settings)["conflicts"]

    proof = conflicts()[0]["replacement_review"]
    row["replacement_review"] = proof
    assert not conflicts()
    other = tmp_path / "other"
    other.mkdir()
    (other / target.name).hardlink_to(target)
    (tmp_path / "Inception.mkv").hardlink_to(target)
    assert conflicts(other) and conflicts(template="{n}") and conflicts(action="copy")
    assert not execute_rename(source, target, RenameAction.COPY, replace_existing=proof).success
    source.write_bytes(b"changed incoming")
    assert conflicts()[0]["incoming"]["size"] == len(b"changed incoming")
    row["replacement_review"] = conflicts()[0]["replacement_review"]
    target.write_bytes(b"changed occupant")
    assert conflicts()
    op = dict(row, new_path=str(target))
    response = client.post("/api/rename", json={"operations": [op], "action": "move"})
    assert response.status_code == 200, response.text
    assert not response.json()["results"][0]["success"]
    assert target.read_bytes() == b"changed occupant" and source.exists()
    assert not list(tmp_path.glob("*.replaced-*"))
    op["replacement_review"] = conflicts()[0]["replacement_review"]
    response = client.post("/api/rename", json={"operations": [op], "action": "move"})
    assert response.json()["results"][0]["success"]
    assert target.read_bytes() == b"changed incoming"
    assert next(tmp_path.glob("*.replaced-*")).read_bytes() == b"changed occupant"


@pytest.mark.parametrize("action", list(RenameAction))
@pytest.mark.parametrize("kind", ["regular", "folder", "link", "dangling", "alias", "same"])
@pytest.mark.parametrize("approve", [False, True])
def test_occupied_destination_agrees_with_writer(tmp_path, monkeypatch, action, kind, approve):
    if action == RenameAction.REFLINK:
        # Exercise the real occupancy and staging path independently of CoW support.
        import shutil
        monkeypatch.setattr("app.core.renamer._reflink_copy", shutil.copyfile)
    source = tmp_path / "source"
    source.write_bytes(b"incoming")
    target = source if kind == "same" else tmp_path / "target"
    if kind == "regular":
        target.write_bytes(b"old")
    elif kind == "folder":
        target.mkdir()
    elif kind == "link":
        target.symlink_to(source)
    elif kind == "dangling":
        target.symlink_to(tmp_path / "absent")
    elif kind == "alias":
        target.hardlink_to(source)

    noop = kind == "same" or (kind == "alias" and action == RenameAction.HARDLINK)
    replaceable = kind == "regular" and action != RenameAction.RENAME
    op = {"original": str(source), "new_path": str(target)}
    conflicts = planner.find_conflicts([op], action)
    assert bool(conflicts) == (not noop)
    if conflicts:
        assert bool(conflicts[0]["replacement_review"]) == replaceable
    review = replacement_review(source, target, action) if approve else None
    op.update(replace_existing=approve, replacement_review=review)
    allowed = noop or (approve and replaceable)
    assert bool(planner.find_conflicts([op], action)) == (not allowed)
    result = execute_rename(source, target, action, replace_existing=review)
    assert result.success == allowed and result.noop == noop
    if not allowed or noop or action == RenameAction.TEST:
        assert not list(tmp_path.glob("*.replaced-*"))
        assert source.read_bytes() == b"incoming"
    else:
        assert result.parked.read_bytes() == b"old"


def test_suffix_avoids_destination_link_but_preserves_source_link_noop(tmp_path):
    source = tmp_path / "file.mkv"
    source.touch()
    link = tmp_path / "alias.mkv"
    link.symlink_to(source)
    assert planner.unique_destination(source, link, RenameAction.MOVE, set(),
                                      planner.occupied_on_disk) == tmp_path / "alias (2).mkv"
    result = execute_rename(link, source, RenameAction.MOVE)
    assert result.noop and source.exists() and link.is_symlink()


@pytest.mark.parametrize("stem", ["x" * 251, "猫" * 83 + "ab"])
def test_unique_limit_preserves_extension_and_replay_suffix(client, tmp_path, stem):
    wanted = tmp_path / (stem + ".mkv")
    wanted.write_bytes(b"old")
    source = tmp_path / "incoming.mkv"
    source.write_bytes(b"new")
    for n in range(2, 10):
        planner.suffixed(wanted, n).write_bytes(b"taken")
    result = plan(client, [{"original": str(source), "path": str(wanted),
                            "selected": True, "unique": True}])
    [row] = result["rows"]
    assert row["new_name"].endswith(" (10).mkv")
    assert len(row["new_name"].encode()) <= 255
    assert row["naming"]["suffix"] == 10
    assert planner.suffixed(wanted, row["naming"]["suffix"]).name == row["new_name"]


def test_manual_overlong_component_is_a_plan_error(client, tmp_path):
    row = {"original": str(tmp_path / "in.mkv"), "path": str(tmp_path / ("a" * 256) / "out.mkv")}
    [result] = plan(client, [row])["rows"]
    assert "255" in result["error"]
    with pytest.raises(ValueError, match="255"):
        main._validate_plan([{"original": row["original"], "new_path": row["path"]}], RenameAction.MOVE)


def test_long_subtitle_suffix_keeps_the_language(tmp_path):
    path = planner.suffixed(tmp_path / ("x" * 248 + ".en.srt"), 2)
    assert path.name.endswith(".en (2).srt")
    assert len(path.name.encode()) == 255
