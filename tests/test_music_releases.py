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
    """Both, the first included. Only the second used to be: the first claim
    was taken as the right one, and renamed without a word."""
    files = [audio(tmp_path, "a.flac", disc=1, track=1),
             audio(tmp_path, "b.flac", disc=1, track=1)]

    payload = apply(client, files)

    assert payload["needs_review"] == 2
    assert [row["reason"] for row in payload["mapping"]] == ["2 files claim this track"] * 2
    assert all(row["decision"] == "review" and row["reason_codes"] == ["track_claimed_twice",
                                                                       "needs_review"]
               for row in payload["results"])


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


# ── CS-022: the file's own identity is checked before a track is accepted ─
#
# A disc and track number used to be accepted without another look. Tags
# copied from the wrong file, a rip numbered against another edition, a
# compilation track by someone else: each renamed the file as a track it was
# not, at full confidence.

def recording_of(position: int) -> str:
    return f"{position:08d}-0000-4000-8000-{position:012d}"


def review_of(payload: dict, name: str) -> dict:
    row = by_name(payload)[name]
    listed = next(item for item in payload["mapping"] if item["filename"] == name)
    return {"title": (row["metadata"] or {}).get("title"), "disc": (row["metadata"] or {}).get("disc"),
            "codes": row["reason_codes"], "decision": row["decision"], "reason": listed["reason"]}


def test_a_clean_release_still_maps_to_the_expected_paths_and_discs(client, tmp_path):
    files = [audio(tmp_path, f"d{disc}t{number}.flac", disc=disc, track=number, title=title,
                   artist="Radiohead", duration_ms=201000,
                   musicbrainz_recording_id=recording_of(number))
             for disc, titles in ((1, DISC_ONE), (2, DISC_TWO))
             for number, title in enumerate(titles, start=1)]

    payload = apply(client, files, template="{albumartist}/{album}/{disc}-{track} {title}")
    rows = by_name(payload)

    assert payload["needs_review"] == 0
    assert all(row["decision"] == "confirmed" and row["reason_codes"] == []
               for row in payload["results"])
    assert rows["d1t2.flac"]["new_name"] == "1-02 Paranoid Android.flac"
    assert rows["d2t3.flac"]["new_name"] == "2-03 A Reminder.flac"
    assert [rows[f"d2t{n}.flac"]["metadata"]["disc"] for n in (1, 2, 3)] == [2, 2, 2]


def test_a_recording_id_outranks_the_position_the_file_was_given(client, tmp_path):
    """Numbered as track 1, but it IS the recording at track 3."""
    file = audio(tmp_path, "01.flac", disc=1, track=1,
                 musicbrainz_recording_id=recording_of(3))

    placed = review_of(apply(client, [file], release_id=OTHER_RELEASE_ID), "01.flac")

    assert placed["title"] == "Subterranean Homesick Alien"
    assert placed["decision"] == "confirmed"


def test_swapped_tags_are_shown_as_a_conflict_on_both_files(client, tmp_path):
    """Two files whose titles were written onto each other's track numbers."""
    files = [audio(tmp_path, "a.flac", disc=1, track=1, title="Paranoid Android"),
             audio(tmp_path, "b.flac", disc=1, track=2, title="Airbag")]

    payload = apply(client, files, release_id=OTHER_RELEASE_ID)

    for name, tagged in (("a.flac", "Paranoid Android"), ("b.flac", "Airbag")):
        placed = review_of(payload, name)
        assert placed["decision"] == "review"
        assert "track_conflict" in placed["codes"]
        assert f"it is tagged \u201c{tagged}\u201d" in placed["reason"]
    assert payload["needs_review"] == 2


def test_a_recording_id_that_is_not_on_the_release_is_a_conflict(client, tmp_path):
    file = audio(tmp_path, "01.flac", disc=1, track=1, title="Airbag",
                 musicbrainz_recording_id="99999999-0000-4000-8000-000000000000")

    placed = review_of(apply(client, [file], release_id=OTHER_RELEASE_ID), "01.flac")

    assert placed["title"] == "Airbag"                      # still offered, where it fits best
    assert placed["codes"] == ["track_conflict", "needs_review"]
    assert "its recording id is another recording" in placed["reason"]


def test_a_length_far_from_the_tracks_is_a_conflict_and_a_missing_one_is_not(client, tmp_path):
    live = audio(tmp_path, "live.flac", disc=1, track=1, duration_ms=391000)
    padded = audio(tmp_path, "padded.flac", disc=1, track=2, duration_ms=202500)
    unknown = audio(tmp_path, "unknown.flac", disc=1, track=3)

    payload = apply(client, [live, padded, unknown], release_id=OTHER_RELEASE_ID)

    assert "it runs 391s, the track 200s" in review_of(payload, "live.flac")["reason"]
    assert review_of(payload, "padded.flac")["decision"] == "confirmed"
    assert review_of(payload, "unknown.flac")["decision"] == "confirmed"


def compilation() -> MBRelease:
    return MBRelease(
        id=RELEASE_ID, title="Now That Is Music", artist="Various Artists",
        year=1999, date="1999-01-01", country="GB", status="Official",
        release_group_id=GROUP_ID, track_count=2, formats="CD",
        media=[MBMedium(position=1, format="CD", track_count=3,
                        tracks=[track(1, "Song One", artist="Blur"),
                                track(2, "Song Two", artist="Pulp"),
                                track(3, "Song Three", artist="Suede")])])


def test_on_a_compilation_a_file_is_checked_against_the_tracks_own_artist(client, tmp_path,
                                                                          monkeypatch):
    async def get_release(release_id):
        return compilation()

    monkeypatch.setattr(main.mb, "get_release", get_release)
    files = [audio(tmp_path, "1.flac", disc=1, track=1, artist="Blur"),
             audio(tmp_path, "2.flac", disc=1, track=2, artist="Oasis"),
             audio(tmp_path, "3.flac", title="Song Three", artist="Suede feat. Someone")]

    payload = apply(client, files)

    assert review_of(payload, "1.flac")["decision"] == "confirmed"      # not "Various Artists"
    wrong = review_of(payload, "2.flac")
    assert "it is by Oasis, the track by Pulp" in wrong["reason"]
    assert "track_conflict" in wrong["codes"]
    assert "track_conflict" not in review_of(payload, "3.flac")["codes"]   # a guest is not a conflict


def test_one_recording_twice_on_a_release_needs_the_position_to_say_which(client, tmp_path,
                                                                         monkeypatch):
    """The same recording closes disc 1 and opens disc 2."""
    twice = "aaaaaaaa-0000-4000-8000-aaaaaaaaaaaa"
    release = two_disc_release()
    for disc, index in ((0, 2), (1, 0)):
        release.media[disc].tracks[index] = MBTrack(
            position=index + 1, number=str(index + 1), title="Subterranean Homesick Alien",
            recording_id=twice, length_ms=200000)

    async def get_release(release_id):
        return release

    monkeypatch.setattr(main.mb, "get_release", get_release)
    placed_by_disc = audio(tmp_path, "known.flac", disc=2, track=1,
                           musicbrainz_recording_id=twice)
    no_position = audio(tmp_path, "unknown.flac", musicbrainz_recording_id=twice)

    payload = apply(client, [placed_by_disc, no_position])

    known = review_of(payload, "known.flac")
    assert (known["disc"], known["decision"]) == (2, "confirmed")
    unknown = review_of(payload, "unknown.flac")
    assert unknown["decision"] == "review"
    assert unknown["reason"] == "this recording is on the release 2 times"
    assert unknown["title"] == "Subterranean Homesick Alien"      # one of the two, never another recording


def test_a_missing_disc_number_is_not_assumed_to_be_disc_one(client, tmp_path):
    """Track 2 exists on both discs. It used to be disc 1's, silently."""
    file = audio(tmp_path, "02.flac", track=2)

    placed = review_of(apply(client, [file]), "02.flac")

    assert placed["decision"] == "review"
    assert "no disc number, and track 2 is on 2 discs" in placed["reason"]


def test_a_missing_disc_number_is_settled_by_a_title_that_names_one_disc(client, tmp_path):
    file = audio(tmp_path, "02.flac", track=2, title="Pearly")

    placed = review_of(apply(client, [file]), "02.flac")

    assert (placed["disc"], placed["title"], placed["decision"]) == (2, "Pearly*", "confirmed")


def test_a_missing_disc_number_is_fine_on_a_single_disc_release(client, tmp_path):
    placed = review_of(apply(client, [audio(tmp_path, "02.flac", track=2)],
                             release_id=OTHER_RELEASE_ID), "02.flac")

    assert (placed["title"], placed["decision"]) == ("Paranoid Android", "confirmed")


def repeated_titles() -> MBRelease:
    """A live album whose second disc repeats a title from the first."""
    release = two_disc_release()
    release.media[1].tracks[1] = MBTrack(position=2, number="2", title="Airbag",
                                         recording_id=recording_of(9), length_ms=200000)
    return release


def test_a_title_on_two_discs_is_placed_by_the_disc_the_file_states(client, tmp_path, monkeypatch):
    async def get_release(release_id):
        return repeated_titles()

    monkeypatch.setattr(main.mb, "get_release", get_release)
    stated = audio(tmp_path, "stated.flac", disc=2, track=2, title="Airbag")
    title_only = audio(tmp_path, "title-only.flac", title="Airbag")

    payload = apply(client, [stated, title_only])

    assert (review_of(payload, "stated.flac")["disc"],
            review_of(payload, "stated.flac")["decision"]) == (2, "confirmed")
    # The title alone names two tracks, so it names neither: this one is a
    # guess, and says so.
    assert review_of(payload, "title-only.flac")["decision"] == "review"


def test_three_files_on_one_track_are_all_flagged_and_none_is_selected_for_the_user(client,
                                                                                    tmp_path):
    files = [audio(tmp_path, f"{name}.flac", disc=1, track=1) for name in "abc"]
    files.append(audio(tmp_path, "d.flac", disc=1, track=2))

    payload = apply(client, files, release_id=OTHER_RELEASE_ID)

    flagged = [row for row in payload["results"] if "track_claimed_twice" in row["reason_codes"]]
    assert len(flagged) == 3
    assert all(row["decision"] == "review" and row["needs_review"] for row in flagged)
    assert review_of(payload, "d.flac")["decision"] == "confirmed"
    assert "3 files claim this track" in review_of(payload, "a.flac")["reason"]


def test_a_conflict_and_a_duplicate_claim_are_both_reported(client, tmp_path):
    files = [audio(tmp_path, "a.flac", disc=1, track=1, title="Airbag"),
             audio(tmp_path, "b.flac", disc=1, track=1, title="Paranoid Android")]

    payload = apply(client, files, release_id=OTHER_RELEASE_ID)

    assert review_of(payload, "a.flac")["codes"] == ["track_claimed_twice", "needs_review"]
    assert review_of(payload, "b.flac")["codes"] == ["track_conflict", "track_claimed_twice",
                                                    "needs_review"]


def test_a_file_placed_only_by_order_keeps_its_own_review_flag(client, tmp_path):
    placed = review_of(apply(client, [audio(tmp_path, "unnamed.flac")]), "unnamed.flac")

    assert placed["codes"] == ["needs_review"] and placed["reason"] == "file order"


# ── CS-023: a whole album is one question ────────────────────────────────
#
# Every audio file used to get its own recording search — twelve throttled
# requests for a twelve-track album — and took whichever release that search
# happened to list first, so one album could be spread across editions.

import asyncio   # noqa: E402

import httpx     # noqa: E402

ALBUM_ID = "0e1f2a3b-0000-4000-8000-00000000000c"
BONUS_ID = "0e1f2a3b-0000-4000-8000-00000000000f"
TWELVE = [f"Song {chr(65 + index)}" for index in range(12)]


def album_release(release_id=ALBUM_ID, titles=TWELVE, title="In Rainbows", artist="Radiohead",
                  discs=1) -> MBRelease:
    per_disc = len(titles) // discs
    media = [MBMedium(position=disc + 1, format="CD", track_count=per_disc, tracks=[
                 MBTrack(position=index + 1, number=str(index + 1), title=name,
                         recording_id=f"{release_id[:8]}-{disc:04d}-4000-8000-{index:012d}",
                         length_ms=200000)
                 for index, name in enumerate(titles[disc * per_disc:(disc + 1) * per_disc])])
             for disc in range(discs)]
    return MBRelease(id=release_id, title=title, artist=artist, year=2007, date="2007-10-10",
                     country="GB", status="Official", release_group_id=GROUP_ID,
                     track_count=len(titles), formats="CD" if discs == 1 else f"{discs}×CD",
                     media=media)


class Catalogue:
    """Stands in for MusicBrainz, and counts every request made of it."""

    def __init__(self, monkeypatch, *editions):
        self.editions = {edition.id: edition for edition in editions}
        self.requests = []
        self.fail = None
        monkeypatch.setattr(main.mb, "search_releases", self.search_releases)
        monkeypatch.setattr(main.mb, "get_release", self.get_release)
        monkeypatch.setattr(main.mb, "search_recording", self.search_recording)
        monkeypatch.setattr(main.mb, "lookup_recording", self.lookup_recording)

    def made(self, kind):
        return [request for request in self.requests if request[0] == kind]

    async def search_releases(self, artist, album, limit=10):
        self.requests.append(("search_releases", artist, album))
        if self.fail:
            raise self.fail
        return [edition for edition in self.editions.values() if edition.title == album]

    async def get_release(self, release_id):
        self.requests.append(("get_release", release_id))
        return self.editions.get(release_id)

    async def search_recording(self, artist, title, limit=10):
        self.requests.append(("search_recording", title))
        return []

    async def lookup_recording(self, recording_id):
        self.requests.append(("lookup_recording", recording_id))
        return None


def tracks_on_disk(folder: Path, titles=TWELVE, album="In Rainbows", artist="Radiohead",
                   disc=None, **common) -> list:
    folder.mkdir(parents=True, exist_ok=True)
    files = []
    for number, title in enumerate(titles, start=1):
        tags = {"album": album, "artist": artist, "title": title, "track": number, **common}
        if disc:
            tags["disc"] = disc
        path = folder / f"{number:02d} - {title}.flac"
        path.write_bytes(b"fLaC")
        files.append({"path": str(path), "filename": path.name, "media_type": "music",
                      "clean_name": path.stem, "tags": tags, "artist": artist,
                      "album": album, "title": title, "track": number})
    return files


def match_music(files, **request):
    return asyncio.run(main._match_files_impl(
        main.MatchRequest(files=files, datasource="musicbrainz", **request), progress={}))


def test_a_twelve_track_album_costs_two_requests_and_lands_on_one_edition(tmp_path, monkeypatch):
    catalogue = Catalogue(monkeypatch, album_release())
    files = tracks_on_disk(tmp_path / "In Rainbows")

    data = match_music(files)

    assert [request[0] for request in catalogue.requests] == ["search_releases", "get_release"]
    assert len(data["results"]) == 12
    assert all(row["matched"] and row["decision"] == "confirmed" for row in data["results"])
    assert {row["metadata"]["release_id"] for row in data["results"]} == {ALBUM_ID}
    assert [row["metadata"]["track"] for row in data["results"]] == list(range(1, 13))
    assert "release_choices" not in data


def test_an_album_whose_files_name_their_release_costs_one_request(tmp_path, monkeypatch):
    catalogue = Catalogue(monkeypatch, album_release())
    files = tracks_on_disk(tmp_path / "anything", musicbrainz_album_id=ALBUM_ID)

    data = match_music(files)

    assert catalogue.requests == [("get_release", ALBUM_ID)]
    assert all(row["decision"] == "confirmed" and row["score"] == 1.0 for row in data["results"])


def test_each_track_carries_the_recording_it_is_on_that_edition(tmp_path, monkeypatch):
    release = album_release()
    Catalogue(monkeypatch, release)
    files = tracks_on_disk(tmp_path / "In Rainbows")
    for file, track_on_release in zip(files, release.media[0].tracks):
        file["tags"]["musicbrainz_recording_id"] = track_on_release.recording_id

    rows = match_music(files)["results"]

    assert [row["metadata"]["recording_id"] for row in rows] == [
        track_on_release.recording_id for track_on_release in release.media[0].tracks]


def test_files_from_another_edition_send_the_album_back_to_one_lookup_per_file(tmp_path,
                                                                              monkeypatch):
    """Half the folder carries recording ids this edition does not have:
    these files are not (all) this edition, so none is named from it."""
    catalogue = Catalogue(monkeypatch, album_release())
    files = tracks_on_disk(tmp_path / "In Rainbows")
    for file in files[6:]:
        file["tags"]["musicbrainz_recording_id"] = "99999999-0000-4000-8000-000000000000"

    data = match_music(files)

    assert len(catalogue.made("get_release")) == 1
    assert len(catalogue.made("lookup_recording")) == 6       # the ids, asked for directly
    assert len(catalogue.made("search_recording")) == 12      # and every title, as before
    assert not any((row["metadata"] or {}).get("release_id") for row in data["results"])


def test_part_of_an_album_is_placed_when_its_tags_say_how_long_the_album_is(tmp_path,
                                                                           monkeypatch):
    catalogue = Catalogue(monkeypatch, album_release(),
                          album_release(BONUS_ID, TWELVE + ["Bonus X", "Bonus Y", "Bonus Z"]))
    files = tracks_on_disk(tmp_path / "In Rainbows", track_total=12)[2:7]

    data = match_music(files)

    assert catalogue.made("get_release") == [("get_release", ALBUM_ID)]
    assert [row["metadata"]["track"] for row in data["results"]] == [3, 4, 5, 6, 7]


def test_competing_editions_are_offered_once_and_no_edition_is_guessed(tmp_path, monkeypatch):
    """Five files, a 12-track and a 15-track edition, and nothing that says
    which. One question for the album; each file is looked up on its own."""
    catalogue = Catalogue(monkeypatch, album_release(),
                          album_release(BONUS_ID, TWELVE + ["Bonus X", "Bonus Y", "Bonus Z"]))
    files = tracks_on_disk(tmp_path / "In Rainbows")[:5]

    data = match_music(files)

    assert catalogue.made("get_release") == []
    assert len(catalogue.made("search_recording")) == 5
    [choice] = data["release_choices"]
    assert (choice["album"], choice["artist"]) == ("In Rainbows", "Radiohead")
    assert choice["files"] == [file["path"] for file in files]
    assert sorted(edition["track_count"] for edition in choice["editions"]) == [12, 15]


def test_an_album_with_bonus_tracks_takes_the_edition_that_has_them(tmp_path, monkeypatch):
    with_bonus = TWELVE + ["Bonus X", "Bonus Y"]
    catalogue = Catalogue(monkeypatch, album_release(),
                          album_release(BONUS_ID, with_bonus))
    files = tracks_on_disk(tmp_path / "In Rainbows", titles=with_bonus)

    data = match_music(files)

    assert catalogue.made("get_release") == [("get_release", BONUS_ID)]
    assert data["results"][-1]["metadata"]["title"] == "Bonus Y"
    assert len(catalogue.requests) == 2


def test_a_two_disc_set_in_disc_folders_is_one_album(tmp_path, monkeypatch):
    catalogue = Catalogue(monkeypatch, album_release(discs=2))
    files = (tracks_on_disk(tmp_path / "In Rainbows" / "CD1", titles=TWELVE[:6], disc=1)
             + tracks_on_disk(tmp_path / "In Rainbows" / "CD 2", titles=TWELVE[6:], disc=2))

    data = match_music(files, template="{albumartist}/{album}/{discN}{track} {title}")
    rows = {row["filename"]: row for row in data["results"]}

    assert len(catalogue.requests) == 2
    assert all(row["decision"] == "confirmed" for row in data["results"])
    assert rows["01 - Song G.flac"]["metadata"]["disc"] == 2
    assert rows["01 - Song G.flac"]["new_path"].endswith("In Rainbows/Disc 2/01 Song G.flac")
    assert rows["01 - Song A.flac"]["new_path"].endswith("In Rainbows/Disc 1/01 Song A.flac")


def test_a_single_track_is_looked_up_as_a_track(tmp_path, monkeypatch):
    catalogue = Catalogue(monkeypatch, album_release())

    match_music(tracks_on_disk(tmp_path / "loose")[:1])

    assert [request[0] for request in catalogue.requests] == ["search_recording"]


def test_two_albums_of_one_title_in_two_folders_are_two_albums(tmp_path, monkeypatch):
    hits = [f"Hit {index}" for index in range(1, 4)]
    catalogue = Catalogue(
        monkeypatch,
        album_release("aaaaaaaa-0000-4000-8000-000000000001", hits, "Greatest Hits", "Queen"),
        album_release("bbbbbbbb-0000-4000-8000-000000000002", hits, "Greatest Hits", "ABBA"))
    files = (tracks_on_disk(tmp_path / "Queen", hits, "Greatest Hits", "Queen")
             + tracks_on_disk(tmp_path / "ABBA", hits, "Greatest Hits", "ABBA"))

    data = match_music(files)
    credited = {Path(row["original"]).parent.name: row["metadata"]["albumartist"]
                for row in data["results"]}

    assert credited == {"Queen": "Queen", "ABBA": "ABBA"}
    assert len(catalogue.made("search_releases")) == 2


def test_a_compilation_is_one_album_searched_without_a_single_artist(tmp_path, monkeypatch):
    names = ["One", "Two", "Three"]
    release = album_release(titles=names, title="Now 44", artist="Various Artists")
    for track_on_release, performer in zip(release.media[0].tracks, ("Blur", "Pulp", "Suede")):
        track_on_release.artist = performer
    catalogue = Catalogue(monkeypatch, release)
    files = tracks_on_disk(tmp_path / "Now 44", names, "Now 44")
    for file, performer in zip(files, ("Blur", "Pulp", "Suede")):
        file["tags"]["artist"] = file["artist"] = performer

    data = match_music(files)

    assert catalogue.requests[0] == ("search_releases", None, "Now 44")
    assert [row["metadata"]["artist"] for row in data["results"]] == ["Blur", "Pulp", "Suede"]
    assert {row["metadata"]["albumartist"] for row in data["results"]} == {"Various Artists"}


def test_a_recording_picked_in_the_request_is_not_second_guessed_by_an_album(tmp_path,
                                                                            monkeypatch):
    catalogue = Catalogue(monkeypatch, album_release())
    files = tracks_on_disk(tmp_path / "In Rainbows")[:3]

    match_music(files, selected_recording_id="12345678-0000-4000-8000-000000000000",
                selected_group=files[0]["path"])

    assert catalogue.made("search_releases") == [] and catalogue.made("get_release") == []
    assert catalogue.made("lookup_recording") == [
        ("lookup_recording", "12345678-0000-4000-8000-000000000000")]


def test_a_provider_that_is_down_is_reported_on_every_row_and_not_asked_per_track(tmp_path,
                                                                                 monkeypatch):
    catalogue = Catalogue(monkeypatch, album_release())
    catalogue.fail = httpx.ConnectError("no route to host")
    files = tracks_on_disk(tmp_path / "In Rainbows")

    data = match_music(files)

    assert len(catalogue.requests) == 1
    assert len(data["results"]) == 12
    assert all(row["reason_codes"] == ["provider_failed"] and "musicbrainz error" in row["reason"]
               for row in data["results"])
    assert [failure["provider"] for failure in data["provider_failures"]] == ["musicbrainz"]


def test_an_album_no_edition_fits_falls_back_to_its_tracks(tmp_path, monkeypatch):
    catalogue = Catalogue(monkeypatch, album_release(title="Something Else"))

    data = match_music(tracks_on_disk(tmp_path / "In Rainbows")[:4])

    assert catalogue.made("get_release") == []
    assert len(catalogue.made("search_recording")) == 4
    assert "release_choices" not in data


def test_a_file_the_edition_cannot_place_for_certain_is_held_and_the_rest_are_not(tmp_path,
                                                                                 monkeypatch):
    Catalogue(monkeypatch, album_release())
    files = tracks_on_disk(tmp_path / "In Rainbows")
    files[4]["tags"]["track"] = files[4]["track"] = 4          # two files say "track 4"

    rows = match_music(files)["results"]
    held = [row for row in rows if row["decision"] == "review"]

    assert sorted(row["metadata"]["title"] for row in held) == ["Song D", "Song D"]
    assert all("track_claimed_twice" in row["reason_codes"] for row in held)
    assert sum(row["decision"] == "confirmed" for row in rows) == 10


def test_manual_release_members_use_the_automatic_album_identity(client):
    def track(path, artist, **tags):
        return {"path": path, "media_type": "music", "artist": artist,
                "tags": {"album": "Hits", **tags}}

    files = [track("/A/CD1/a.flac", "One"), track("/A/Disc 2/b.flac", "Two"),
             track("/B/c.flac", "One"), track("/A/d.flac", "One", album_artist="Other"),
             track("/A/e.flac", "One", musicbrainz_album_id=RELEASE_ID),
             track("/B/f.flac", "Two", musicbrainz_album_id=RELEASE_ID.upper()),
             track("/A/g.flac", "One", musicbrainz_album_id="0" * 8 + RELEASE_ID[8:])]
    for i, members in [(0, [0, 1]), (2, [2]), (3, [3]), (4, [4, 5]), (6, [6])]:
        response = client.post("/api/music/release/members",
                               json={"path": files[i]["path"], "files": files})
        assert response.status_code == 200
        assert response.json()["files"] == [files[j]["path"] for j in members]
        if len(members) > 1:
            assert response.json()["artist"] is None


@pytest.mark.parametrize("reply", ["missing", "wrong", "empty", "timeout", "valid", "tag"])
def test_explicit_recording_requires_its_own_response(tmp_path, monkeypatch, reply):
    from app.api.musicbrainz import MBRecording
    selected = RECORDING_PAYLOAD["id"]
    file = tracks_on_disk(tmp_path / "Album", musicbrainz_recording_id=selected)[0]
    searched = []

    async def lookup(identifier):
        if reply == "timeout":
            raise httpx.ReadTimeout("timeout")
        if reply in ("missing", "tag"):
            return None
        returned = {"valid": selected.upper(), "wrong": RELEASE_ID, "empty": None}[reply]
        return MBRecording(artist="Artist", title="Picked", exact=True, recording_id=returned)

    async def search(*args):
        searched.append(args)
        return [MBRecording(artist="Artist", title="Old", score=100, recording_id=RELEASE_ID)]

    monkeypatch.setattr(main, "cached", lambda key, factory: factory())
    monkeypatch.setattr(main.mb, "lookup_recording", lookup)
    monkeypatch.setattr(main.mb, "search_recording", search)
    row = match_music([file], selected_recording_id=None if reply == "tag" else selected)["results"][0]
    assert bool(searched) == (reply == "tag")
    assert row["matched"] == (reply in ("valid", "tag"))
    if row["matched"]:
        assert row["metadata"]["recording_id"].lower() == (RELEASE_ID if reply == "tag" else selected)
        if reply == "valid":
            assert row["metadata"]["artist"] == "Artist"
    else:
        assert not row["new_path"]
        assert row["reason_codes"] == ["provider_failed" if reply == "timeout" else "no_candidate"]


def test_provider_cannot_confirm_a_recording_without_returning_its_id(transport):
    transport({**RECORDING_PAYLOAD, "id": None})
    result = asyncio.run(main.mb.lookup_recording(RECORDING_PAYLOAD["id"]))
    assert not result or not result.recording_id


def test_release_track_identity_is_specific_to_the_edition(client, tmp_path, monkeypatch):
    release = two_disc_release()
    release.media[0].tracks[1].release_track_id = OTHER_RELEASE_ID

    async def get_release(identifier):
        return release

    monkeypatch.setattr(main.mb, "get_release", get_release)
    file = audio(tmp_path, "unknown.flac", musicbrainz_release_track_id=OTHER_RELEASE_ID)
    row = apply(client, [file])["results"][0]
    assert row["metadata"]["track"] == 2
    assert row["metadata"]["release_track_id"] == OTHER_RELEASE_ID
    assert row["metadata"]["recording_id"] == recording_of(2)
    file["tags"].update(musicbrainz_recording_id=recording_of(2), disc=1, track=2,
                        musicbrainz_release_track_id=GROUP_ID)
    assert "track_conflict" in apply(client, [file])["results"][0]["reason_codes"]


def test_known_recording_does_not_erase_a_contradictory_tagged_title(client, tmp_path):
    file = audio(tmp_path, "01.flac", musicbrainz_recording_id=recording_of(1),
                 title="Entirely Different Song")
    row = apply(client, [file], release_id=OTHER_RELEASE_ID)["results"][0]
    assert row["decision"] == "review" and "track_conflict" in row["reason_codes"]


def test_musicbrainz_medium_keeps_release_track_and_recording_separate():
    from app.api.musicbrainz import _medium_from
    medium = _medium_from({"tracks": [{"id": OTHER_RELEASE_ID,
                                       "recording": {"id": recording_of(1)}}]}, with_tracks=True)
    assert medium.tracks[0].release_track_id == OTHER_RELEASE_ID
    assert medium.tracks[0].recording_id == recording_of(1)


def test_inferred_recording_with_contradictory_title_stays_held(tmp_path, monkeypatch):
    from app.api.musicbrainz import MBRecording

    async def lookup(identifier):
        return MBRecording(artist="Band", title="Wrong Song", recording_id=identifier, exact=True)

    monkeypatch.setattr(main.mb, "lookup_recording", lookup)
    monkeypatch.setattr(main, "cached", lambda key, factory: factory())
    file = audio(tmp_path, "01.flac", title="Airbag", musicbrainz_recording_id=recording_of(1))
    row = match_music([file])["results"][0]
    assert row["decision"] == "review" and "track_conflict" in row["reason_codes"]


@pytest.mark.parametrize("reverse", [False, True])
def test_track_outage_is_local_even_after_album_failure(tmp_path, monkeypatch, reverse):
    catalogue = Catalogue(monkeypatch)
    catalogue.fail = httpx.ReadTimeout("album")

    async def recording(artist, title):
        if title == "First":
            raise httpx.ReadTimeout("track")
        return []

    monkeypatch.setattr(main.mb, "search_recording", recording)
    album = tracks_on_disk(tmp_path / "album")
    singles = [tracks_on_disk(tmp_path / name, [name], album=name)[0]
               for name in ("First", "Second")]
    files = album + singles
    data = match_music(files[::-1] if reverse else files)
    reasons = {row["original"]: row["reason_codes"] for row in data["results"]}
    for item in album + singles[:1]:
        assert reasons[item["path"]] == ["provider_failed"]
    assert reasons[singles[1]["path"]] == ["no_candidate"]
    assert len(data["provider_failures"]) == 2
    assert "musicbrainz" in data["source_errors"]
