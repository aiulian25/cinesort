"""Choosing a specific release, and the disc layout that comes with it — FEAT-010.

A recording search answers "what song is this". It does not answer "which
pressing", and that is what decides the album artist, the track order, and
whether there is a disc 2 at all. Before this, `MBRecording` carried no
release id and no disc, so both discs of a double album rendered their track
1 to the same name and nothing recorded which of thirty-nine editions had
been chosen.

Everything here runs against a stubbed client: the mapping rules are the
risk, not HTTP, and MusicBrainz is 1 req/s by policy.
"""

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                      # noqa: E402

import app.main as main                                      # noqa: E402
from app.api.musicbrainz import MBMedium, MBRelease, MBTrack  # noqa: E402

RELEASE_ID = "e8c3ff98-75f0-383f-a7d1-35db67661d89"
OTHER_RELEASE_ID = "11112222-3333-4444-5555-666677778888"
GROUP_ID = "b1392450-e666-3926-a536-22c65f834433"

DISC_ONE = ["Airbag", "Paranoid Android", "Subterranean Homesick Alien"]
DISC_TWO = ["Polyethylene", "Pearly*", "A Reminder"]


def track(position: int, title: str, artist: str = None) -> MBTrack:
    return MBTrack(position=position, number=str(position), title=title,
                   recording_id=f"{position:08d}-0000-4000-8000-{position:012d}",
                   length_ms=200000, artist=artist)


def two_disc_release() -> MBRelease:
    return MBRelease(
        id=RELEASE_ID, title="OK Computer", artist="Radiohead",
        year=2009, date="2009-04-01", country="JP", status="Official",
        release_group_id=GROUP_ID, track_count=6, formats="2×CD",
        media=[
            MBMedium(position=1, format="CD", track_count=3,
                     tracks=[track(i + 1, name) for i, name in enumerate(DISC_ONE)]),
            MBMedium(position=2, format="CD", track_count=3,
                     tracks=[track(i + 1, name) for i, name in enumerate(DISC_TWO)]),
        ])


def single_disc_release() -> MBRelease:
    return MBRelease(
        id=OTHER_RELEASE_ID, title="OK Computer", artist="Radiohead",
        year=1997, date="1997-05-21", country="GB", status="Official",
        release_group_id=GROUP_ID, track_count=3, formats="CD",
        media=[MBMedium(position=1, format="CD", track_count=3,
                        tracks=[track(i + 1, name) for i, name in enumerate(DISC_ONE)])])


@pytest.fixture(autouse=True)
def releases(monkeypatch):
    """A stubbed catalogue, and a record of what was asked for."""
    catalogue = {RELEASE_ID: two_disc_release(), OTHER_RELEASE_ID: single_disc_release()}
    asked = []

    async def get_release(release_id):
        asked.append(release_id)
        return catalogue.get(release_id)

    async def search_releases(artist, album, limit=10):
        asked.append((artist, album, limit))
        return [catalogue[RELEASE_ID], catalogue[OTHER_RELEASE_ID]]

    monkeypatch.setattr(main.mb, "get_release", get_release)
    monkeypatch.setattr(main.mb, "search_releases", search_releases)
    # The 15-minute response cache is shared across tests in one process.
    monkeypatch.setattr(main, "cached", lambda key, factory: factory())
    return asked


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


def audio(tmp_path: Path, name: str, **tags) -> dict:
    """A scan entry for a file that exists, with the tags FEAT-009 would
    have read from it."""
    path = tmp_path / name
    path.write_bytes(b"fLaC")
    return {"path": str(path), "filename": name, "media_type": "music",
            "clean_name": Path(name).stem, "tags": tags or None,
            "title": tags.get("title"), "track": tags.get("track")}


def apply(client, files, release_id=RELEASE_ID, **extra):
    response = client.post("/api/music/release/apply",
                           json={"release_id": release_id, "files": files, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def by_name(payload: dict) -> dict:
    return {row["filename"]: row for row in payload["results"]}


# ── finding an edition ───────────────────────────────────────────────────

def test_the_editions_of_an_album_are_offered_with_what_tells_them_apart(client):
    results = client.post("/api/music/releases",
                          json={"artist": "Radiohead", "album": "OK Computer"}).json()["results"]

    assert [r["id"] for r in results] == [RELEASE_ID, OTHER_RELEASE_ID]
    first = results[0]
    assert (first["year"], first["country"], first["formats"]) == (2009, "JP", "2×CD")
    assert first["disc_total"] == 2
    assert first["release_group_id"] == GROUP_ID


def test_an_album_name_is_required(client):
    assert client.post("/api/music/releases", json={"artist": "Radiohead"}).status_code == 422


def test_one_edition_comes_back_with_its_discs_and_tracks(client):
    payload = client.get(f"/api/music/release/{RELEASE_ID}").json()

    assert payload["release"]["disc_total"] == 2
    assert [t["disc"] for t in payload["tracks"]] == [1, 1, 1, 2, 2, 2]
    assert [t["title"] for t in payload["tracks"]] == DISC_ONE + DISC_TWO
    assert all(t["recording_id"] for t in payload["tracks"])


def test_an_unknown_release_is_a_404_not_a_crash(client):
    assert client.get(f"/api/music/release/{'0' * 8}-0000-4000-8000-{'0' * 12}").status_code == 404


# ── two discs stay two discs ─────────────────────────────────────────────

def test_a_two_disc_album_keeps_its_disc_positions(client, tmp_path):
    """The acceptance criterion. Both discs have a track 1, and before this
    they rendered to the same name."""
    files = [audio(tmp_path, "d1t1.flac", disc=1, track=1),
             audio(tmp_path, "d2t1.flac", disc=2, track=1)]

    rows = by_name(apply(client, files,
                         template="{albumartist}/{album}/{discN}{track} - {title}"))

    assert rows["d1t1.flac"]["new_path"].endswith("Radiohead/OK Computer/Disc 1/01 - Airbag.flac")
    assert rows["d2t1.flac"]["new_path"].endswith("Radiohead/OK Computer/Disc 2/01 - Polyethylene.flac")
    assert rows["d1t1.flac"]["metadata"]["disc"] == 1
    assert rows["d2t1.flac"]["metadata"]["disc"] == 2


def test_a_single_disc_release_is_not_buried_in_a_disc_folder(client, tmp_path):
    files = [audio(tmp_path, "01.flac", disc=1, track=1)]

    rows = by_name(apply(client, files, release_id=OTHER_RELEASE_ID,
                         template="{albumartist}/{album}/{discN}{track} - {title}"))

    assert rows["01.flac"]["new_path"].endswith("Radiohead/OK Computer/01 - Airbag.flac")
    assert rows["01.flac"]["metadata"]["disc"] == 1
    assert rows["01.flac"]["metadata"]["disc_total"] == 1


def test_the_album_artist_is_the_release_credit_not_the_track_s(client, tmp_path):
    """On a compilation these differ, and the folder has to be the album
    artist or every track lands somewhere else."""
    release = two_disc_release()
    release.artist = "Various Artists"
    release.media[0].tracks[0].artist = "Radiohead"
    main.mb.get_release = lambda release_id: _resolved(release)

    rows = by_name(apply(client, [audio(tmp_path, "01.flac", disc=1, track=1)],
                         template="{albumartist}/{album}/{track} - {artist} - {title}"))

    assert rows["01.flac"]["metadata"]["albumartist"] == "Various Artists"
    assert rows["01.flac"]["metadata"]["artist"] == "Radiohead"
    assert "Various Artists/OK Computer/01 - Radiohead - Airbag.flac" in rows["01.flac"]["new_path"]


async def _resolved(value):
    return value


# ── mapping files to tracks ──────────────────────────────────────────────

def test_a_tagged_disc_and_track_place_a_file_exactly(client, tmp_path):
    payload = apply(client, [audio(tmp_path, "whatever.flac", disc=2, track=3)])

    assert payload["mapping"][0]["reason"] == "tagged position"
    assert payload["mapping"][0]["needs_review"] is False
    assert payload["results"][0]["metadata"]["title"] == "A Reminder"


def test_a_title_is_enough_when_it_names_one_track(client, tmp_path):
    payload = apply(client, [audio(tmp_path, "x.flac", title="Paranoid Android")])

    assert payload["mapping"][0]["needs_review"] is False
    assert payload["results"][0]["metadata"]["track"] == 2


def test_a_file_placed_only_by_its_order_is_held_for_review(client, tmp_path):
    """Order is a guess. The dialog says so rather than renaming on it."""
    payload = apply(client, [audio(tmp_path, "unnamed.flac")])

    assert payload["mapping"][0]["reason"] == "file order"
    assert payload["mapping"][0]["needs_review"] is True
    assert payload["results"][0]["needs_review"] is True
    assert payload["needs_review"] == 1


def test_two_files_claiming_one_track_are_both_flagged(client, tmp_path):
    files = [audio(tmp_path, "a.flac", disc=1, track=1),
             audio(tmp_path, "b.flac", disc=1, track=1)]

    payload = apply(client, files)

    assert payload["needs_review"] == 1
    clash = [row for row in payload["mapping"] if row["needs_review"]][0]
    assert clash["reason"] == "two files claim this track"


def test_more_files_than_tracks_leaves_the_extras_unmatched(client, tmp_path):
    files = [audio(tmp_path, f"{i:02d}.flac") for i in range(1, 9)]

    payload = apply(client, files)

    unmatched = [r for r in payload["results"] if not r["matched"]]
    assert len(unmatched) == 2
    assert all("No track on this release" in r["reason"] for r in unmatched)


def test_choosing_a_release_touches_only_the_files_sent_to_it(client, tmp_path):
    """The other acceptance criterion: an edition is chosen for an album, not
    for the batch."""
    chosen = [audio(tmp_path, "d1t1.flac", disc=1, track=1)]
    untouched = audio(tmp_path, "other-album.flac", disc=1, track=1)

    payload = apply(client, chosen)

    assert [r["original"] for r in payload["results"]] == [chosen[0]["path"]]
    assert untouched["path"] not in json.dumps(payload)


# ── what is recorded ─────────────────────────────────────────────────────

def test_the_ids_travel_with_the_match(client, tmp_path):
    rows = by_name(apply(client, [audio(tmp_path, "01.flac", disc=1, track=2)]))
    metadata = rows["01.flac"]["metadata"]

    assert metadata["release_id"] == RELEASE_ID
    assert metadata["release_group_id"] == GROUP_ID
    assert metadata["recording_id"]
    assert metadata["datasource"] == "musicbrainz"


def test_the_naming_snapshot_can_reproduce_the_name(client, tmp_path):
    """FIX-022's record: what the name was rendered FROM, so a re-apply does
    not re-derive it and get something else."""
    template = "{albumartist}/{album}/{discN}{track} - {title}"
    rows = by_name(apply(client, [audio(tmp_path, "x.flac", disc=2, track=2)],
                         template=template))
    naming = rows["x.flac"]["naming"]

    assert naming["template"] == template
    assert naming["bindings"]["discN"] == "Disc 2/"
    assert naming["bindings"]["title"] == "Pearly*"
    assert naming["bindings"]["albumartist"] == "Radiohead"


def test_a_destination_moves_the_whole_layout(client, tmp_path):
    destination = tmp_path / "library"
    destination.mkdir()

    rows = by_name(apply(client, [audio(tmp_path, "x.flac", disc=2, track=1)],
                         template="{albumartist}/{album}/{discN}{track} - {title}",
                         output_dir=str(destination)))

    assert rows["x.flac"]["new_path"].startswith(str(destination))
    assert rows["x.flac"]["new_path"].endswith("Disc 2/01 - Polyethylene.flac")


# ── bounds ───────────────────────────────────────────────────────────────

def test_an_empty_file_list_is_refused(client):
    assert client.post("/api/music/release/apply",
                       json={"release_id": RELEASE_ID, "files": []}).status_code == 422


def test_more_files_than_one_release_could_hold_are_refused(client):
    files = [{"path": f"/media/{i}.flac"} for i in range(main.MAX_RELEASE_FILES + 1)]
    assert client.post("/api/music/release/apply",
                       json={"release_id": RELEASE_ID, "files": files}).status_code == 422


def test_a_release_id_that_is_not_an_id_is_refused(client, tmp_path):
    response = client.post("/api/music/release/apply",
                           json={"release_id": "../../etc/passwd",
                                 "files": [audio(tmp_path, "a.flac")]})
    assert response.status_code == 422


# ── the parsers themselves ───────────────────────────────────────────────
# Every test above stubs the client, which is right for the mapping rules and
# wrong for one thing: nothing was exercising the code that turns a
# MusicBrainz payload into an MBRecording. A field dropped from that
# dataclass therefore passed 1110 tests and failed on the first live lookup.

class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        pass


RECORDING_PAYLOAD = {
    "id": "9f9cf187-d6f9-437f-9d98-d59cdbd52757",
    "title": "Paranoid Android",
    "first-release-date": "1997-05-21",
    "artist-credit": [{"name": "Radiohead"}],
    "releases": [{
        "id": RELEASE_ID, "title": "OK Computer",
        "artist-credit": [{"name": "Radiohead"}],
        "release-group": {"id": GROUP_ID, "primary-type": "Album"},
        "media": [{"track": [{"number": "2"}]}],
    }],
}


@pytest.fixture
def transport(monkeypatch):
    """Answer the HTTP layer, so the real parsing code runs."""
    def answer(payload):
        async def _get(url, params):
            return FakeResponse(payload)
        monkeypatch.setattr(main.mb, "_throttled_get", _get)
    return answer


def test_an_exact_recording_lookup_builds_a_complete_record(transport):
    import asyncio
    transport(RECORDING_PAYLOAD)

    record = asyncio.run(main.mb.lookup_recording(RECORDING_PAYLOAD["id"]))

    assert record.title == "Paranoid Android"
    assert record.artist == "Radiohead"
    assert record.album == "OK Computer"
    assert record.year == 1997
    assert record.exact is True
    assert record.album_is_studio is True
    assert record.recording_id == RECORDING_PAYLOAD["id"]
    assert record.release_id == RELEASE_ID
    assert record.release_group_id == GROUP_ID
    assert record.album_artist == "Radiohead"


def test_a_recording_search_builds_the_same_record(transport):
    import asyncio
    transport({"recordings": [dict(RECORDING_PAYLOAD, score=100)]})

    [record] = asyncio.run(main.mb.search_recording("Radiohead", "Paranoid Android"))

    assert (record.title, record.artist, record.album) == ("Paranoid Android", "Radiohead", "OK Computer")
    assert record.album_is_studio is True
    assert record.track_no == 2
    assert record.recording_id == RECORDING_PAYLOAD["id"]
    assert record.exact is False
