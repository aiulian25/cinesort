"""Album art travelling with its tracks — the F23 seam.

Art is a file the user never selected, so it moves under a narrow contract:
MOVE only, only once this batch emptied the folder of audio, and never over an
existing file. Every move is a history entry, so undo puts it back.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.main as main                              # noqa: E402
from app.core.renamer import RenameAction            # noqa: E402


@pytest.fixture
def album(tmp_path):
    source = tmp_path / "incoming" / "Nevermind"
    source.mkdir(parents=True)
    for name in ("01 - Track.flac", "02 - Other.flac"):
        (source / name).write_bytes(b"\0" * 8)
    (source / "cover.jpg").write_bytes(b"\xff\xd8art")
    destination = tmp_path / "library" / "Nirvana" / "Nevermind"
    return source, destination


def run_rename(source, destination, action=RenameAction.MOVE, tracks=("01 - Track.flac", "02 - Other.flac")):
    operations = [{"original": str(source / t), "new_path": str(destination / t)} for t in tracks]
    return main._rename_sync(operations, action, "batch-1", {"current": 0, "total": len(operations), "file": ""})


def test_art_follows_the_last_track_out(album):
    source, destination = album
    results, history = run_rename(source, destination)

    assert all(r["success"] for r in results)
    assert (destination / "cover.jpg").read_bytes() == b"\xff\xd8art"
    assert not (source / "cover.jpg").exists()
    art_entries = [h for h in history if h.destination.endswith("cover.jpg")]
    assert len(art_entries) == 1 and art_entries[0].success is True


def test_art_stays_when_a_track_stays(album):
    """Art beside tracks that did not move belongs to those tracks."""
    source, destination = album
    run_rename(source, destination, tracks=("01 - Track.flac",))

    assert (source / "cover.jpg").exists()
    assert not (destination / "cover.jpg").exists()


@pytest.mark.parametrize("action", [RenameAction.COPY, RenameAction.HARDLINK, RenameAction.TEST])
def test_art_never_moves_for_a_non_move_action(album, action):
    """A copy or a link leaves the source album whole — taking its art would
    quietly break the very folder the user chose to preserve."""
    source, destination = album
    run_rename(source, destination, action=action)
    assert (source / "cover.jpg").exists()


def test_existing_art_at_the_destination_is_never_overwritten(album):
    source, destination = album
    destination.mkdir(parents=True)
    (destination / "cover.jpg").write_bytes(b"mine")

    run_rename(source, destination)

    assert (destination / "cover.jpg").read_bytes() == b"mine"
    assert (source / "cover.jpg").exists()


def test_a_folder_with_no_art_is_a_clean_no_op(tmp_path):
    source = tmp_path / "in" / "Album"
    source.mkdir(parents=True)
    (source / "01 - Track.flac").write_bytes(b"\0")
    destination = tmp_path / "out" / "Artist" / "Album"

    results, history = run_rename(source, destination, tracks=("01 - Track.flac",))
    assert all(r["success"] for r in results)
    assert len(history) == 1     # the track, and nothing else


def test_the_art_move_is_undoable(album):
    source, destination = album
    _, history = run_rename(source, destination)
    art = next(h for h in history if h.destination.endswith("cover.jpg"))

    ok, message = main.history._undo_entry([], art)
    assert ok, message
    assert (source / "cover.jpg").exists()
    assert not (destination / "cover.jpg").exists()


# ── FIX-002: the art move goes through the same no-clobber commit ────────

def test_a_link_where_the_art_goes_is_left_alone(album):
    """exists() follows links, so a link the user put at cover.jpg read as
    free and the move replaced it. Art is a file they never selected — it may
    not quietly take a name that is already spoken for."""
    source, destination = album
    destination.mkdir(parents=True)
    curated = destination.parent / "shared-cover.jpg"
    curated.write_bytes(b"shared art")
    (destination / "cover.jpg").symlink_to(curated)

    run_rename(source, destination)

    assert (destination / "cover.jpg").is_symlink()
    assert curated.read_bytes() == b"shared art"
    assert (source / "cover.jpg").exists()


def test_art_that_loses_the_race_is_reported_not_overwritten(album, monkeypatch):
    """A cover appearing between the check and the move belongs to whoever put
    it there; the batch records the failure instead of erasing it."""
    import app.core.renamer as primitives
    source, destination = album
    destination.mkdir(parents=True)
    real_claim = primitives.claim_path

    def claim_after_a_competitor(path):
        if path.name == "cover.jpg":
            path.write_bytes(b"theirs")
        real_claim(path)

    monkeypatch.setattr(primitives, "claim_path", claim_after_a_competitor)
    _, history = run_rename(source, destination)

    art = [e for e in history if e.destination.endswith("cover.jpg")]
    assert len(art) == 1 and art[0].success is False
    assert (destination / "cover.jpg").read_bytes() == b"theirs"
    assert (source / "cover.jpg").read_bytes() == b"\xff\xd8art"


# ── CS-023: an album matched together still takes its art with it ────────

def test_an_album_matched_as_one_edition_moves_with_its_cover(tmp_path, monkeypatch):
    """The rows come from the album path now, not from one search per file.
    What a rename does with them — the art included — is unchanged."""
    import asyncio
    from tests.test_music_releases import Catalogue, album_release, tracks_on_disk

    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(main, "cached", lambda key, factory: factory())
    titles = ["One", "Two", "Three"]
    Catalogue(monkeypatch, album_release(titles=titles))
    source = tmp_path / "incoming" / "In Rainbows"
    files = tracks_on_disk(source, titles)
    (source / "cover.jpg").write_bytes(b"\xff\xd8art")
    library = tmp_path / "library"
    library.mkdir()

    data = asyncio.run(main._match_files_impl(main.MatchRequest(
        files=files, datasource="musicbrainz", output_dir=str(library),
        template="{albumartist}/{album}/{track} - {title}"), progress={}))
    operations = [{"original": row["original"], "new_path": row["new_path"],
                   "metadata": row["metadata"]} for row in data["results"]]
    results, history = main._rename_sync(operations, RenameAction.MOVE, "batch-1",
                                         {"current": 0, "total": 3, "file": ""})

    album = library / "Radiohead" / "In Rainbows"
    assert all(result["success"] for result in results)
    assert sorted(path.name for path in album.iterdir()) == [
        "01 - One.flac", "02 - Two.flac", "03 - Three.flac", "cover.jpg"]
    assert not (source / "cover.jpg").exists()
    assert any(entry.destination.endswith("cover.jpg") for entry in history)
