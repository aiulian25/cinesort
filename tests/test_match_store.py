"""What a file was confirmed as, reused after a restart — CS-021.

Nothing durable recorded which film or episode a particular file had been
renamed as. Title aliases answer for a title, the provider cache lasts
minutes, so scanning an organized library again after a restart looked
every file up from scratch — and could not name anything while offline.

These rename real files in a disposable folder, then "restart": the provider
cache is emptied and the providers are replaced with ones that refuse to
answer, so a row that is matched was matched from the store.
"""

import asyncio
import json
import stat
import sys
from datetime import datetime, timedelta
from itertools import permutations
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.main as main                                   # noqa: E402
from app.core import aliases, episode_orders, match_store  # noqa: E402
from app.core.cache import provider_cache                  # noqa: E402
from app.core.jobs import Busy                             # noqa: E402
from app.core.renamer import RenameAction                  # noqa: E402
from tests.test_match_overrides import SeasonsTMDb, StubOMDb   # noqa: E402

TEMPLATE = "{n}/Season {s}/{n} - {s00e00} - {t}"


class Offline:
    """Every provider call fails, and is counted."""

    enabled = True

    def __init__(self):
        self.calls = 0

    def __getattr__(self, name):
        async def refuse(*args, **kwargs):
            self.calls += 1
            raise ConnectionError("offline")
        return refuse


@pytest.fixture(autouse=True)
def remembering(monkeypatch, tmp_path):
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(match_store.ENABLE_KEY, "1")
    monkeypatch.delenv("TMDB_LANGUAGE", raising=False)
    monkeypatch.setattr(main, "tmdb", SeasonsTMDb())
    monkeypatch.setattr(main, "omdb", StubOMDb())
    provider_cache.clear()
    yield
    provider_cache.clear()


@pytest.fixture
def library(tmp_path):
    folder = tmp_path / "incoming"
    folder.mkdir()
    for number in (1, 2, 3):
        (folder / f"Breaking.Bad.S01E0{number}.mkv").write_bytes(b"x" * (10 + number))
    return folder


def scan(folder):
    return main._scan_dir_sync(str(folder), True, {"seen": 0, "media": 0})["files"]


def match(files, **request):
    request.setdefault("template", TEMPLATE)
    return asyncio.run(main._match_files_impl(
        main.MatchRequest(files=files, datasource="tmdb", **request), progress={}))["results"]


def rename(rows, action=RenameAction.MOVE, confirmed=True):
    operations = [{"original": row["original"], "new_path": row["new_path"],
                   "metadata": row["metadata"], "confirmed_match": confirmed,
                   "is_subtitle": bool(row.get("is_subtitle"))}
                  for row in rows if row["matched"]]
    results, _history = main._rename_sync(operations, action, "batch-1")
    main._remember_renamed(operations, results, action)
    return operations, results


def organize(folder, action=RenameAction.MOVE):
    """Scan, match and rename a folder; returns where the files went."""
    _operations, results = rename(match(scan(folder)), action)
    assert all(result["success"] for result in results)
    return Path(results[0]["destination"]).parents[1]


def reused_by_name(rows):
    """filename → was it named from the store, in filename order."""
    return {row["filename"]: bool(row.get("reused"))
            for row in sorted(rows, key=lambda row: row["filename"])}


def restart(monkeypatch):
    """A new process as far as matching can tell: nothing cached, and no
    provider that answers."""
    provider_cache.clear()
    offline = Offline()
    monkeypatch.setattr(main, "tmdb", offline)
    monkeypatch.setattr(main, "omdb", offline)
    monkeypatch.setattr(main, "tvmaze", offline)
    return offline


# ── the point of it ──────────────────────────────────────────────────────

def test_an_organized_library_is_matched_again_after_a_restart_without_a_provider(
        library, monkeypatch):
    show = organize(library)
    offline = restart(monkeypatch)

    rows = match(scan(show))

    assert offline.calls == 0
    assert [row["matched"] for row in rows] == [True, True, True]
    assert all(row["reused"]["evidence"] == match_store.EVIDENCE_RENAMED for row in rows)
    assert all(row["decision"] == "confirmed" and row["pinned"] for row in rows)
    assert all(row["new_name"] == row["filename"] for row in rows)      # the name it already has


def test_a_new_template_is_rendered_offline_from_what_was_stored(library, monkeypatch):
    show = organize(library)
    offline = restart(monkeypatch)

    rows = match(scan(show), template="{n} {s}x{e} {t} [{tmdbid}]")

    assert offline.calls == 0
    assert sorted(row["new_name"] for row in rows)[0] == "Breaking Bad 1x1 Pilot [1396].mkv"


def test_a_template_needing_something_that_was_not_stored_is_looked_up_instead(
        library, monkeypatch):
    """{d} is the air date, and this match was stored without one. Rendering
    it as nothing would produce a name that looks deliberate."""
    files = scan(library)
    rows = match(files)
    for row in rows:
        row["metadata"].pop("air_date", None)
    rename(rows)
    show = Path(rows[0]["new_path"]).parents[1]
    offline = restart(monkeypatch)

    again = match(scan(show), template="{n} - {s00e00} - {d}")

    assert offline.calls > 0
    assert not any(row.get("reused") for row in again)


# ── what stops reuse ─────────────────────────────────────────────────────

def test_a_replaced_file_is_a_new_question(library, monkeypatch):
    show = organize(library)
    files = scan(show)
    Path(files[0]["path"]).write_bytes(b"a different release entirely")
    offline = restart(monkeypatch)

    rows = reused_by_name(match(scan(show)))

    assert list(rows.values()) == [False, True, True]
    assert offline.calls > 0


def test_activating_an_episode_order_afterwards_invalidates_what_was_stored(library, monkeypatch):
    show = organize(library)
    episode_orders.save_order("tmdb", "1396", "DVD order",
                              [{"from": "S01E01", "season": 1, "episode": 2}], activate=True)
    restart(monkeypatch)

    assert not any(row.get("reused") for row in match(scan(show)))


@pytest.mark.parametrize("hint", [
    {"provider_ids": {"tmdb": 999}},                 # the name now carries another id
    {"season": 4, "episode": 9},                     # its own numbers say otherwise
    {"season": None, "episode": 99},
    {"season": 99, "episode": None},
    {"season": 1, "episode": 1, "episode_end": 2},
    {"media_type": "movie"},                         # it no longer reads as an episode
])
def test_a_file_that_now_says_something_else_about_itself_is_looked_up(library, monkeypatch, hint):
    show = organize(library)
    restart(monkeypatch)
    files = scan(show)
    files[0] = {**files[0], **hint}

    rows = match(files[:1])

    assert not rows[0].get("reused")


def test_an_id_that_agrees_with_what_was_stored_does_not_stop_reuse(library, monkeypatch):
    show = organize(library)
    restart(monkeypatch)
    files = scan(show)

    rows = match([{**files[0], "provider_ids": {"tmdb": 1396}}])

    assert rows[0]["reused"]


def test_a_change_of_language_is_a_reason_to_ask_again(library, monkeypatch):
    show = organize(library)
    restart(monkeypatch)
    monkeypatch.setenv("TMDB_LANGUAGE", "de")

    assert not any(row.get("reused") for row in match(scan(show)))


@pytest.mark.parametrize("request_fields", [
    {"fresh": True},
    {"selected_show_id": 1396},
])
def test_a_refresh_or_a_pick_in_the_request_outranks_the_store(library, monkeypatch,
                                                              request_fields):
    show = organize(library)
    monkeypatch.setattr(main, "tmdb", SeasonsTMDb())
    provider_cache.clear()

    rows = match(scan(show), **request_fields)

    assert all(row["matched"] for row in rows) and not any(row.get("reused") for row in rows)


def test_a_correction_outranks_the_store(library, monkeypatch):
    show = organize(library)
    monkeypatch.setattr(main, "tmdb", SeasonsTMDb())
    provider_cache.clear()
    files = scan(show)
    files[0]["correction"] = {"datasource": "tmdb", "show_id": "1396",
                              "positions": [[2, 1]], "size": files[0]["size"],
                              "version": files[0]["file_version"]}

    rows = {row["filename"]: row for row in match(files)}

    corrected = rows[files[0]["filename"]]
    assert corrected["metadata"]["season"] == 2 and not corrected.get("reused")


def test_forgetting_the_titles_remembered_choice_forgets_the_files_that_relied_on_it(
        library, monkeypatch):
    show = organize(library)
    aliases.save_alias("Breaking Bad", "series", None, {
        "media": "series", "datasource": "tmdb", "id": 1396, "name": "Breaking Bad"})
    key = next(iter(aliases.load_aliases()))

    asyncio.run(main.delete_alias(key))
    restart(monkeypatch)

    assert match_store.count() == 0
    assert not any(row.get("reused") for row in match(scan(show)))


# ── what is, and is not, learned ─────────────────────────────────────────

def test_only_a_rename_that_succeeded_is_remembered(library):
    rows = match(scan(library))
    blocker = library.parent / "blocker"
    blocker.write_bytes(b"not a folder")
    rows[1]["new_path"] = str(blocker / "x" / "Episode.mkv")           # cannot be created

    _operations, results = rename(rows)

    assert [result["success"] for result in results] == [True, False, True]
    assert match_store.count() == 2
    assert results[1]["original"] not in match_store.load()


@pytest.mark.parametrize("change", ["dry run", "typed or imported", "disabled"])
def test_nothing_is_learned_from_a_dry_run_a_plan_without_a_match_or_when_switched_off(
        library, monkeypatch, change):
    rows = match(scan(library))
    if change == "disabled":
        monkeypatch.setenv(match_store.ENABLE_KEY, "0")

    rename(rows, action=RenameAction.TEST if change == "dry run" else RenameAction.MOVE,
           confirmed=change != "typed or imported")

    monkeypatch.setenv(match_store.ENABLE_KEY, "1")
    assert match_store.count() == 0
    assert not match_store.store_file().exists()


def test_a_subtitle_and_a_row_with_no_record_are_not_remembered(library):
    rows = match(scan(library))
    rows[0]["is_subtitle"] = True
    rows[1]["metadata"] = {"title": "A name with no id behind it"}

    rename(rows)

    assert match_store.count() == 1


def test_a_move_remembers_the_destination_and_a_copy_remembers_both(library, tmp_path):
    moved = organize(library)
    assert sorted(Path(path).parent.parent for path in match_store.load()) == [moved] * 3

    match_store.clear()
    other = tmp_path / "second"
    other.mkdir()
    (other / "Breaking.Bad.S02E01.mkv").write_bytes(b"y" * 30)
    organize(other, RenameAction.COPY)

    remembered = sorted(Path(path).name for path in match_store.load())
    assert remembered == ["Breaking Bad - S02E01 - Seven Thirty-Seven.mkv",
                          "Breaking.Bad.S02E01.mkv"]


def test_only_what_names_the_file_is_kept(library):
    rows = match(scan(library))
    for row in rows:
        row["metadata"].update(overview="A long synopsis " * 50, poster="https://img/p.jpg",
                               api_key="SECRET-VALUE", raw={"anything": "at all"})
    rename(rows)

    written = match_store.store_file().read_text(encoding="utf-8")
    entry = next(iter(json.loads(written)["entries"].values()))

    assert json.loads(written)["schema"] == match_store.SCHEMA_VERSION
    assert set(entry) == {"fingerprint", "metadata", "language", "evidence", "saved"}
    assert set(entry["metadata"]) <= set(match_store.TEXT_FIELDS + match_store.NUMBER_FIELDS
                                         + ("episode_order",))
    for forbidden in ("synopsis", "poster", "SECRET-VALUE", "anything"):
        assert forbidden not in written
    assert stat.S_IMODE(match_store.store_file().stat().st_mode) == 0o600


# ── controls ─────────────────────────────────────────────────────────────

def test_clear_forgets_everything_and_touches_no_file(library, monkeypatch):
    show = organize(library)
    before = sorted(path.name for path in show.rglob("*.mkv"))

    cleared = asyncio.run(main.clear_matches())
    restart(monkeypatch)

    assert cleared == {"removed": 3} and match_store.count() == 0
    assert sorted(path.name for path in show.rglob("*.mkv")) == before
    assert not any(row.get("reused") for row in match(scan(show)))


def test_one_file_can_be_forgotten_without_the_others(library, monkeypatch):
    show = organize(library)
    files = scan(show)

    removed = asyncio.run(main.forget_matches(
        main.ForgetMatchesRequest(paths=[files[0]["path"]])))
    restart(monkeypatch)

    assert removed == {"removed": 1}
    assert list(reused_by_name(match(scan(show))).values()) == [False, True, True]


def test_the_status_says_whether_it_is_on_and_how_much_is_kept(library, monkeypatch):
    organize(library)

    status = asyncio.run(main.match_store_status())
    assert (status["enabled"], status["entries"]) == (True, 3)

    monkeypatch.setenv(match_store.ENABLE_KEY, "0")
    assert asyncio.run(main.match_store_status())["enabled"] is False


def test_switched_off_the_store_is_neither_read_nor_written(library, monkeypatch):
    show = organize(library)
    monkeypatch.setenv(match_store.ENABLE_KEY, "0")
    offline = restart(monkeypatch)

    rows = match(scan(show))

    assert offline.calls > 0 and not any(row.get("reused") for row in rows)
    assert match_store.count() == 3                       # kept, for when it is switched on again


# ── a store that cannot be used ──────────────────────────────────────────

def record(path="/library/A.mkv", size=10, **metadata):
    metadata = {"title": "A", "tmdbid": 5, "datasource": "tmdb", **metadata}
    return {"path": path, "metadata": metadata,
            "fingerprint": {"kind": "file", "size": size, "mtime_ns": 1, "inode": 2, "device": 3}}


def test_a_store_written_by_a_newer_version_is_not_read_and_not_overwritten():
    newer = json.dumps({"schema": match_store.SCHEMA_VERSION + 1,
                        "entries": {"/x.mkv": {"shape": "from the future"}}})
    match_store.store_file().parent.mkdir(parents=True, exist_ok=True)
    match_store.store_file().write_text(newer, encoding="utf-8")

    assert match_store.load() == {}
    assert match_store.remember([record()], "") == 0
    assert match_store.clear() == 0
    assert match_store.store_file().read_text(encoding="utf-8") == newer


@pytest.mark.parametrize("content", ["{not json", "[]", '{"schema": 1}', '{"entries": []}', ""])
def test_an_unreadable_store_is_an_empty_one_and_the_next_write_repairs_it(content):
    match_store.store_file().parent.mkdir(parents=True, exist_ok=True)
    match_store.store_file().write_text(content, encoding="utf-8")

    assert match_store.load() == {}
    assert match_store.remember([record()], "") == 1
    assert list(match_store.load()) == ["/library/A.mkv"]


def test_one_bad_entry_does_not_discard_the_rest():
    match_store.remember([record("/a.mkv"), record("/b.mkv")], "")
    raw = json.loads(match_store.store_file().read_text(encoding="utf-8"))
    raw["entries"]["/a.mkv"]["metadata"] = "not a match"
    raw["entries"]["/c.mkv"] = None
    match_store.store_file().write_text(json.dumps(raw), encoding="utf-8")

    assert list(match_store.load()) == ["/b.mkv"]


@pytest.mark.parametrize("failure", [OSError(28, "No space left on device"),
                                     Busy("another process is writing")])
def test_a_storage_failure_never_changes_what_a_rename_reports(library, monkeypatch, failure,
                                                               capsys):
    rows = match(scan(library))

    def broken(*args, **kwargs):
        raise failure

    monkeypatch.setattr(match_store, "write_private", broken)
    operations, results = rename(rows)

    assert [result["success"] for result in results] == [True, True, True]
    assert all(Path(result["destination"]).is_file() for result in results)
    assert match_store.count() == 0
    assert "remembered matches were not updated" in capsys.readouterr().out


def test_a_crash_inside_remembering_is_contained_too(library, monkeypatch, capsys):
    rows = match(scan(library))
    monkeypatch.setattr(match_store, "remember",
                        lambda *args: (_ for _ in ()).throw(RuntimeError("a bug")))

    _operations, results = rename(rows)

    assert all(result["success"] for result in results)
    assert "could not remember" in capsys.readouterr().out


def test_a_store_that_cannot_be_read_means_a_normal_lookup(library, monkeypatch):
    show = organize(library)
    monkeypatch.setattr(match_store, "load", lambda: {})
    offline = restart(monkeypatch)

    rows = match(scan(show))

    assert offline.calls > 0 and not any(row.get("reused") for row in rows)


# ── bounds ───────────────────────────────────────────────────────────────

def test_the_store_keeps_the_newest_entries_up_to_its_limit(monkeypatch):
    monkeypatch.setattr(match_store, "MAX_ENTRIES", 3)
    for number in range(5):
        match_store.remember([record(f"/library/{number}.mkv")], "")
    match_store.remember([record("/library/2.mkv", size=99)], "")        # refreshed: newest again

    assert list(match_store.load()) == ["/library/3.mkv", "/library/4.mkv", "/library/2.mkv"]


def test_an_entry_older_than_the_limit_is_not_used():
    match_store.remember([record()], "")
    raw = json.loads(match_store.store_file().read_text(encoding="utf-8"))
    old = datetime.now() - timedelta(days=match_store.MAX_AGE_DAYS + 1)
    raw["entries"]["/library/A.mkv"]["saved"] = old.isoformat(timespec="seconds")
    match_store.store_file().write_text(json.dumps(raw), encoding="utf-8")

    assert match_store.load() == {}


def test_long_values_are_cut_and_other_shapes_are_dropped():
    kept = match_store.stored_metadata({
        "title": "x" * 5000, "tmdbid": 5, "datasource": "tmdb", "year": "1999",
        "season": True, "episode_order": "DVD", "collection": ["a", "list"]})

    assert len(kept["title"]) == match_store.MAX_TEXT
    assert set(kept) == {"title", "tmdbid", "datasource"}


@pytest.mark.parametrize("metadata", [
    None, "a string", {}, {"title": "No id"}, {"tmdbid": 5, "datasource": "tmdb"},
    {"title": "Song", "artist": "Band", "tmdbid": 5, "datasource": "musicbrainz"},
    {"show": "Show with no show id", "tmdbid": 5, "datasource": "tmdb"},
])
def test_a_match_that_names_no_record_is_not_stored(metadata):
    assert match_store.stored_metadata(metadata) is None
    assert match_store.remember([{**record(), "metadata": metadata}], "") == 0


# ── The record travels with the library ──────────────────────────────────
#
# An entry was found only at the absolute path it was stored under, and
# accepted only with the same inode and device. The same library seen from a
# container and from the desktop — or a network share after a remount —
# never matched, so the record was of no use exactly where it mattered.

import os       # noqa: E402
import shutil   # noqa: E402


def moved_to(show: Path, destination: Path) -> Path:
    """The same files at another path, as another mount point shows them."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.rename(show, destination)
    return destination


def test_the_same_library_under_another_mount_point_is_recognised(library, monkeypatch, tmp_path):
    show = organize(library)
    elsewhere = moved_to(show, tmp_path / "mnt" / "nas" / "tv" / show.name)
    offline = restart(monkeypatch)

    rows = match(scan(elsewhere))

    assert offline.calls == 0
    assert [bool(row.get("reused")) for row in rows] == [True, True, True]


def test_a_share_that_renumbered_its_inodes_is_still_the_same_files(library, monkeypatch, tmp_path):
    """A copy that keeps size and modification time is what a remounted or
    re-exported share looks like: new inodes, the same files."""
    show = organize(library)
    remounted = tmp_path / "remounted" / show.name
    shutil.copytree(show, remounted, copy_function=shutil.copy2)
    originals = {path.name: path.stat().st_ino for path in show.rglob("*.mkv")}
    shutil.rmtree(show)
    offline = restart(monkeypatch)

    rows = match(scan(remounted))

    assert all(path.stat().st_ino != originals[path.name] for path in remounted.rglob("*.mkv"))
    assert offline.calls == 0 and all(row.get("reused") for row in rows)


def test_a_filesystem_that_keeps_coarser_times_does_not_look_like_a_replacement(library,
                                                                               monkeypatch):
    show = organize(library)
    for path in show.rglob("*.mkv"):
        seconds = path.stat().st_mtime_ns // 1_000_000_000
        os.utime(path, ns=(seconds * 1_000_000_000, seconds * 1_000_000_000))   # sub-second part gone
    offline = restart(monkeypatch)

    assert all(row.get("reused") for row in match(scan(show)))
    assert offline.calls == 0


def test_a_different_modification_time_is_a_different_file(library, monkeypatch):
    show = organize(library)
    first = sorted(show.rglob("*.mkv"))[0]
    later = first.stat().st_mtime_ns + 5 * 1_000_000_000
    os.utime(first, ns=(later, later))
    restart(monkeypatch)

    assert list(reused_by_name(match(scan(show))).values()) == [False, True, True]


def test_the_record_can_be_carried_to_another_install(library, monkeypatch, tmp_path):
    """Docker keeps it under /data/config, the desktop under ~/.config:
    copying matches.json from one to the other is all it takes."""
    show = organize(library)
    other_install = tmp_path / "other-install"
    carried = other_install / match_store.store_file().relative_to(tmp_path / "data")
    carried.parent.mkdir(parents=True)
    shutil.copy2(match_store.store_file(), carried)
    elsewhere = moved_to(show, tmp_path / "media" / "tv" / show.name)
    monkeypatch.setenv("CINESORT_DATA_DIR", str(other_install))
    offline = restart(monkeypatch)

    rows = match(scan(elsewhere))

    assert offline.calls == 0 and all(row.get("reused") for row in rows)


def test_a_same_named_file_that_is_another_version_is_not_mistaken_for_it(library, monkeypatch,
                                                                         tmp_path):
    show = organize(library)
    name = sorted(path.name for path in show.rglob("*.mkv"))[0]
    impostor = tmp_path / "other library" / "Season 1" / name
    impostor.parent.mkdir(parents=True)
    impostor.write_bytes(b"a different cut of the same episode, longer")
    restart(monkeypatch)

    rows = match(scan(impostor.parent))

    assert not rows[0].get("reused")


def test_two_stored_files_of_one_name_and_version_that_disagree_are_not_guessed_between():
    fingerprint = {"kind": "file", "size": 10, "mtime_ns": 5_000_000_000, "inode": 1, "device": 1}
    match_store.remember([
        {"path": "/a/Episode.mkv", "fingerprint": fingerprint,
         "metadata": {"title": "One", "tmdbid": 1, "datasource": "tmdb"}},
        {"path": "/b/Episode.mkv", "fingerprint": {**fingerprint, "inode": 2},
         "metadata": {"title": "Two", "tmdbid": 2, "datasource": "tmdb"}}], "")
    entries = match_store.load()

    found = match_store.find(entries, match_store.by_identity(entries),
                             "/c/Episode.mkv", fingerprint, "")
    at_its_own_path = match_store.find(entries, match_store.by_identity(entries),
                                       "/a/Episode.mkv", fingerprint, "")

    assert found is None
    assert at_its_own_path["metadata"]["title"] == "One"


def test_look_up_again_forgets_a_file_reached_by_another_path(library, monkeypatch, tmp_path):
    show = organize(library)
    elsewhere = moved_to(show, tmp_path / "mnt" / show.name)
    files = scan(elsewhere)

    removed = asyncio.run(main.forget_matches(
        main.ForgetMatchesRequest(paths=[files[0]["path"]])))
    restart(monkeypatch)

    assert removed == {"removed": 1}
    assert list(reused_by_name(match(scan(elsewhere))).values()) == [False, True, True]


@pytest.mark.parametrize("change", [
    {"episode": 2}, {"season": 1}, {"episode_end": 2}, {"show_id": 9},
    {"episode_order": {"name": "DVD", "version": 1}}, {"show": None},
])
def test_moved_identity_conflicts_are_permanent_in_any_order(change):
    first = dict(show="Orbit", show_id=5, season=0, episode=1)
    second = {**first, **change}
    for claims in ((first, second), (first, second, first), (first, second, dict(first, episode=3))):
        rows = [record(f"/{i}/A.mkv", **claim) for i, claim in enumerate(claims)]
        for ordering in permutations(rows):
            entries = {r["path"]: dict(r, language="") for r in ordering}
            index = match_store.by_identity(entries)
            fp = rows[0]["fingerprint"]
            assert match_store.find(entries, index, "/new/A.mkv", fp, "") is None
            for path, entry in entries.items():
                assert match_store.find(entries, index, path, fp, "") is entry


def test_only_complete_compatible_positions_can_move():
    for episode in (None, 1):
        entries = {str(i) + "/A.mkv": dict(record(show="Orbit", show_id=5, season=0,
                                                episode=episode), language="") for i in range(2)}
        assert bool(match_store.by_identity(entries)) == (episode == 1)


def test_replaced_file_cannot_borrow_another_paths_pin():
    old = dict(record(size=12), language="")
    other = dict(record(size=13), language="")
    entries = {"/a/A.mkv": old, "/b/A.mkv": other}
    index = match_store.by_identity(entries)
    assert match_store.find(entries, index, "/a/A.mkv", other["fingerprint"], "") is None
    assert match_store.find(entries, index, "/new/A.mkv", other["fingerprint"], "") is other


@pytest.mark.parametrize("invalid", [{"size": None}, {"kind": None}, {"mtime_ns": "1"}])
def test_partial_versions_do_not_pin_a_moved_file(invalid):
    entry = dict(record(), language="")
    entry["fingerprint"].update(invalid)
    assert not match_store.by_identity({"/a/A.mkv": entry})


def test_aware_timestamp_survives_beside_invalid_fingerprint():
    match_store.remember([record("/a"), record("/b")], "")
    path = match_store.store_file()
    raw = json.loads(path.read_text())
    raw["entries"]["/a"]["saved"] = datetime.now().astimezone().isoformat()
    raw["entries"]["/b"]["fingerprint"]["mtime_ns"] = "123"
    path.write_text(json.dumps(raw))
    before = path.read_bytes()
    assert list(match_store.load()) == ["/a"]
    assert match_store.remember([record("/c")], "") == 1
    assert any(p.read_bytes() == before for p in path.parent.glob("matches.json.recovery-*"))


@pytest.mark.parametrize("schema", [2, "2", True, 1.5])
def test_unknown_schema_without_entries_stays_intact(schema):
    path = match_store.store_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": schema, "rows": []}))
    before = path.read_bytes()
    assert match_store.remember([record()], "") == 0
    assert path.read_bytes() == before


def test_failed_recovery_copy_blocks_rewrite(monkeypatch):
    from app.core import config
    path = match_store.store_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"truncated")

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(config.tempfile, "mkstemp", full)
    assert match_store.remember([record()], "") == 0
    assert path.read_bytes() == b"truncated"


def test_legacy_missing_timestamp_remains_manageable_but_never_reusable():
    old = record()
    old["fingerprint"].pop("mtime_ns")
    assert match_store.remember([old], "") == 1
    entries = match_store.load()
    assert list(entries) == [old["path"]]
    assert not match_store.by_identity(entries)
    assert not match_store.usable(entries[old["path"]], old["fingerprint"], "")
    assert match_store.clear() == 1


def test_order_snapshot_is_read_once_per_job_in_worker(library, monkeypatch):
    import threading

    show = organize(library)
    files = scan(show)
    reads = []
    load = episode_orders.load

    def count(**kwargs):
        reads.append(threading.current_thread())
        return load(**kwargs)

    monkeypatch.setattr(episode_orders, "load", count)
    assert all(row.get("reused") for row in match(files))
    assert len(reads) == 1 and reads[0] is not threading.current_thread()
    episode_orders.save_order("tmdb", "1396", "DVD",
                              [{"from": "S01E01", "season": 1, "episode": 2}], activate=True)
    reads.clear()
    assert not any(row.get("reused") for row in match(files))
    assert len(reads) == 1 and reads[0] is not threading.current_thread()
