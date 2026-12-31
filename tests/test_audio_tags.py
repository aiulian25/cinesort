"""Embedded audio tags as matching evidence — FEAT-009.

A ripped library usually knows what it holds, and CineSort was ignoring it:
`01.flac` in a folder called `New Folder` matched as badly as it reads, even
when the file carried artist, album, title and a MusicBrainz id.

Two kinds of fixture, deliberately:

  * **written here**, byte by byte, for the shapes a real encoder will not
    produce on demand — a truncated block, a size field claiming gigabytes,
    an unknown container;
  * **encoded by ffmpeg**, when it is installed, so the parser is checked
    against files this repository did not write. A parser and its test
    written by the same hand can share the same misunderstanding; that pair
    of tests exists to break that.

Every file is built under `tmp_path` and thrown away with it.
"""

import hashlib
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from app.core import audio_tags
from app.core.audio_tags import read_tags
from app.core.detector import detect, MediaType

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is not installed")

ALBUM = "OK Computer"
ARTIST = "Radiohead"
TITLE = "Paranoid Android"
RECORDING_ID = "b2b1b1f0-1111-4444-8888-aaaaaaaaaaaa"


# ── fixtures written here ────────────────────────────────────────────────

def flac(path: Path, comments: list[str], *, truncate_to: int = None) -> Path:
    """A FLAC header with one Vorbis comment block. Not playable, and does
    not need to be: the parser reads metadata blocks, not audio."""
    body = b"\x00\x00\x00\x00"                      # empty vendor string
    body += struct.pack("<I", len(comments))
    for comment in comments:
        raw = comment.encode("utf-8")
        body += struct.pack("<I", len(raw)) + raw
    block = bytes([0x84]) + len(body).to_bytes(3, "big") + body   # last, type 4
    data = b"fLaC" + block
    path.write_bytes(data[:truncate_to] if truncate_to else data)
    return path


def id3(path: Path, frames: list[tuple[str, bytes]]) -> Path:
    """An ID3v2.4 tag followed by nothing."""
    body = b""
    for frame_id, payload in frames:
        size = len(payload)
        syncsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F,
                          (size >> 7) & 0x7F, size & 0x7F])
        body += frame_id.encode("latin-1") + syncsafe + b"\x00\x00" + payload
    total = len(body)
    header = b"ID3\x04\x00\x00" + bytes([(total >> 21) & 0x7F, (total >> 14) & 0x7F,
                                         (total >> 7) & 0x7F, total & 0x7F])
    path.write_bytes(header + body)
    return path


def text_frame(value: str) -> bytes:
    return b"\x03" + value.encode("utf-8")


# ── what a file says ─────────────────────────────────────────────────────

def test_a_flac_reports_every_field_it_carries(tmp_path):
    tags = read_tags(flac(tmp_path / "a.flac", [
        f"ARTIST={ARTIST}", f"ALBUM={ALBUM}", f"TITLE={TITLE}",
        "TRACKNUMBER=2", "TRACKTOTAL=12", "DISCNUMBER=1", "DATE=1997-05-21",
        f"MUSICBRAINZ_TRACKID={RECORDING_ID}",
    ]))

    assert tags["artist"] == ARTIST
    assert tags["album"] == ALBUM
    assert tags["title"] == TITLE
    assert tags["track"] == 2
    assert tags["track_total"] == 12
    assert tags["disc"] == 1
    assert tags["year"] == 1997
    assert tags["musicbrainz_recording_id"] == RECORDING_ID


def test_a_slashed_track_number_splits_into_number_and_total(tmp_path):
    tags = read_tags(flac(tmp_path / "a.flac", ["TITLE=x", "TRACKNUMBER=3/11"]))
    assert (tags["track"], tags["track_total"]) == (3, 11)


def test_an_id3_tag_reports_its_text_frames(tmp_path):
    tags = read_tags(id3(tmp_path / "a.mp3", [
        ("TPE1", text_frame(ARTIST)), ("TALB", text_frame(ALBUM)),
        ("TIT2", text_frame(TITLE)), ("TRCK", text_frame("2/12")),
        ("TDRC", text_frame("1997")),
    ]))
    assert (tags["artist"], tags["album"], tags["title"]) == (ARTIST, ALBUM, TITLE)
    assert (tags["track"], tags["track_total"], tags["year"]) == (2, 12, 1997)


def test_a_txxx_frame_keeps_its_value_rather_than_its_description(tmp_path):
    """The description and the value are NUL-separated inside one frame;
    treating that NUL as a multi-value separator threw the value away."""
    payload = b"\x03" + b"MusicBrainz Release Track Id\x00" + RECORDING_ID.encode()
    tags = read_tags(id3(tmp_path / "a.mp3", [("TXXX", payload)]))
    assert tags["musicbrainz_release_track_id"] == RECORDING_ID
    assert "musicbrainz_recording_id" not in tags


def test_a_ufid_frame_is_read_only_for_musicbrainz(tmp_path):
    ours = id3(tmp_path / "ours.mp3",
               [("UFID", b"http://musicbrainz.org\x00" + RECORDING_ID.encode())])
    theirs = id3(tmp_path / "theirs.mp3",
                 [("UFID", b"http://example.invalid\x00" + RECORDING_ID.encode())])

    assert read_tags(ours)["musicbrainz_recording_id"] == RECORDING_ID
    assert "musicbrainz_recording_id" not in read_tags(theirs)


@pytest.mark.parametrize("encoding, raw", [
    (0, "Bj\xf6rk".encode("latin-1")),
    (3, "Björk".encode("utf-8")),
    (1, "﻿Björk".encode("utf-16")),
    (2, "Björk".encode("utf-16-be")),
])
def test_every_id3_text_encoding_round_trips(tmp_path, encoding, raw):
    tags = read_tags(id3(tmp_path / "a.mp3", [("TPE1", bytes([encoding]) + raw)]))
    assert tags["artist"] == "Björk"


# ── a file that is lying, truncated, or simply not audio ─────────────────

def test_a_file_with_no_tags_says_nothing(tmp_path):
    assert read_tags(flac(tmp_path / "a.flac", [])) == {}


@pytest.mark.parametrize("name, content", [
    ("a.mkv", b"\x1a\x45\xdf\xa3" + b"\x00" * 64),
    ("a.flac", b"fLaC"),
    ("empty.flac", b""),
    ("a.txt", b"not audio at all, just text"),
])
def test_an_unreadable_file_is_an_empty_answer_not_an_exception(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content)
    assert read_tags(path) == {}


def test_a_missing_file_is_an_empty_answer(tmp_path):
    assert read_tags(tmp_path / "gone.flac") == {}


def test_a_truncated_comment_block_does_not_crash_the_scan(tmp_path):
    path = flac(tmp_path / "a.flac", [f"ARTIST={ARTIST}", f"TITLE={TITLE}"],
                truncate_to=30)
    assert read_tags(path) == {}


def test_a_block_claiming_more_bytes_than_exist_is_refused(tmp_path):
    """A size field is a claim by a file somebody else wrote. Allocating on
    it is how a 40-byte file asks for three gigabytes."""
    path = tmp_path / "a.flac"
    path.write_bytes(b"fLaC" + bytes([0x84]) + (audio_tags.MAX_TAG_BYTES + 1).to_bytes(3, "big"))
    assert read_tags(path) == {}


def test_a_comment_count_larger_than_the_block_is_refused(tmp_path):
    body = b"\x00\x00\x00\x00" + struct.pack("<I", 100000)
    path = tmp_path / "a.flac"
    path.write_bytes(b"fLaC" + bytes([0x84]) + len(body).to_bytes(3, "big") + body)
    assert read_tags(path) == {}


def test_a_value_is_capped_rather_than_stored_whole(tmp_path):
    tags = read_tags(flac(tmp_path / "a.flac", ["TITLE=" + "x" * 5000]))
    assert len(tags["title"]) == audio_tags.MAX_VALUE_CHARS


def test_the_field_count_is_capped(tmp_path):
    comments = [f"TITLE={i}" for i in range(audio_tags.MAX_FIELDS * 3)]
    assert len(read_tags(flac(tmp_path / "a.flac", comments))) <= audio_tags.MAX_FIELDS


# ── reading never writes ─────────────────────────────────────────────────

def test_reading_tags_leaves_the_file_byte_identical(tmp_path):
    """The whole feature is a read. A media file's bytes are the user's."""
    path = flac(tmp_path / "a.flac", [f"ARTIST={ARTIST}", f"TITLE={TITLE}"])
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    stat_before = path.stat().st_mtime_ns

    read_tags(path)
    read_tags(path)

    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert path.stat().st_mtime_ns == stat_before


# ── detection: tags as evidence, filename kept beside them ───────────────

def test_a_tagged_file_matches_despite_an_uninformative_filename(tmp_path):
    """The acceptance criterion. Before this, `01.flac` scored against the
    folder it happened to sit in."""
    folder = tmp_path / "New Folder"
    folder.mkdir()
    path = flac(folder / "01.flac", [f"ARTIST={ARTIST}", f"ALBUM={ALBUM}",
                                     f"TITLE={TITLE}", "TRACKNUMBER=2"])

    result = detect(path)

    assert result.media_type is MediaType.MUSIC
    assert result.clean_name == f"{ARTIST} - {TITLE}"
    assert (result.artist, result.album, result.title, result.track) == (ARTIST, ALBUM, TITLE, 2)


def test_an_untagged_file_still_reads_its_filename_and_folders(tmp_path):
    folder = tmp_path / ARTIST / f"{ALBUM} (1997)"
    folder.mkdir(parents=True)
    path = flac(folder / "02 - Paranoid Android.flac", [])

    result = detect(path)

    assert (result.artist, result.album, result.title) == (ARTIST, ALBUM, TITLE)
    assert result.track == 2
    assert result.tags == {}
    assert result.tag_conflicts == []


def test_a_disagreement_is_reported_rather_than_silently_resolved(tmp_path):
    # A real artist name: "Various Artists" is on MUSIC_JUNK_FOLDERS and is
    # never read as an artist, so it cannot disagree with anything.
    folder = tmp_path / "Thom Yorke" / "Greatest Hits"
    folder.mkdir(parents=True)
    path = flac(folder / "02 - Paranoid Android.flac",
                [f"ARTIST={ARTIST}", f"ALBUM={ALBUM}"])

    result = detect(path)

    assert result.artist == ARTIST and result.album == ALBUM, "the tag wins"
    assert sorted(result.tag_conflicts) == ["album", "artist"]
    assert result.filename_evidence["artist"] == "Thom Yorke"
    assert result.filename_evidence["album"] == "Greatest Hits"


def test_a_tag_matching_the_folder_is_not_a_conflict(tmp_path):
    folder = tmp_path / ARTIST / ALBUM
    folder.mkdir(parents=True)
    path = flac(folder / "02 - Paranoid Android.flac",
                [f"ARTIST={ARTIST}", f"ALBUM={ALBUM}", f"TITLE={TITLE}"])

    assert detect(path).tag_conflicts == []


def test_a_tagged_year_beats_the_folder_year(tmp_path):
    folder = tmp_path / ARTIST / f"{ALBUM} (2009)"
    folder.mkdir(parents=True)
    path = flac(folder / "02.flac", [f"TITLE={TITLE}", "DATE=1997"])

    assert detect(path).year == 1997


def test_a_video_file_is_never_opened_for_tags(tmp_path):
    """Tag reading is the music branch only — the video path must not pay
    for it, and an .mkv's own tags are not what names an episode."""
    path = tmp_path / "Show.S01E02.1080p.mkv"
    path.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)

    result = detect(path)
    assert result.media_type is MediaType.SERIES
    assert result.tags == {}


# ── the same parser against files this repository did not write ──────────

def encode(path: Path, **metadata) -> Path:
    arguments = [FFMPEG, "-loglevel", "error", "-y", "-f", "lavfi",
                 "-i", "sine=frequency=440:duration=0.2"]
    if path.suffix == ".m4a":
        arguments += ["-c:a", "aac"]
    for key, value in metadata.items():
        arguments += ["-metadata", f"{key.replace('_', ' ') if key == 'album_artist' else key}={value}"]
    arguments.append(str(path))
    subprocess.run(arguments, check=True, capture_output=True, timeout=60)
    return path


@needs_ffmpeg
@pytest.mark.parametrize("suffix", [".flac", ".mp3", ".m4a"])
def test_a_real_encoder_s_tags_are_read_the_same_way(tmp_path, suffix):
    path = encode(tmp_path / f"track{suffix}", artist=ARTIST, album=ALBUM,
                  title=TITLE, track="2/12", date="1997")

    tags = read_tags(path)

    assert tags["artist"] == ARTIST
    assert tags["album"] == ALBUM
    assert tags["title"] == TITLE
    assert tags["track"] == 2
    assert tags["year"] == 1997


@needs_ffmpeg
def test_a_real_file_with_no_tags_reports_none(tmp_path):
    assert read_tags(encode(tmp_path / "bare.flac")) == {}


# ── CS-018: a watch folder reads a file's tags when it acts on it ────────
#
# Measured before the change: 100 unchanged audio files, 100 tag reads on
# every poll — while they settled, and for ever after they were decided.

from tests.test_watches import (   # noqa: E402,F401
    LOW_SCORE, poll, rule, settle, stub_match, watched,
)
import app.main as main   # noqa: E402


@pytest.fixture
def tag_reads(monkeypatch):
    read, real = [], audio_tags.read_tags

    def recorded(path, *args, **kwargs):
        read.append(Path(path).name)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(audio_tags, "read_tags", recorded)
    return read


def album(folder, count=3):
    return [flac(folder / f"{number:02d}.flac",
                 ["ARTIST=Phoenix", f"TITLE=Track {number}", f"TRACKNUMBER={number}"])
            for number in range(1, count + 1)]


def test_no_tag_is_read_while_the_files_settle(watched, monkeypatch, tag_reads):
    stub_match(monkeypatch, score=LOW_SCORE)
    album(watched)

    poll(rule(watched), main._watch_settle_polls())

    assert tag_reads == []


def test_each_file_is_read_once_on_the_poll_it_becomes_ready(watched, monkeypatch, tag_reads):
    stub_match(monkeypatch, score=LOW_SCORE)
    album(watched)

    settle(rule(watched))

    assert sorted(tag_reads) == ["01.flac", "02.flac", "03.flac"]


def test_decided_files_that_have_not_changed_are_never_read_again(watched, monkeypatch, tag_reads):
    stub_match(monkeypatch, score=LOW_SCORE)
    album(watched)
    settle(rule(watched))
    tag_reads.clear()

    poll(rule(watched), 20)

    assert tag_reads == []


def test_one_retagged_track_is_read_again_and_only_after_it_settles(watched, monkeypatch, tag_reads):
    stub_match(monkeypatch, score=LOW_SCORE)
    tracks = album(watched)
    settle(rule(watched))
    tag_reads.clear()

    flac(tracks[1], ["ARTIST=Phoenix", "TITLE=A corrected title", "TRACKNUMBER=2"])
    poll(rule(watched), main._watch_settle_polls())
    assert tag_reads == []                                 # changed, not settled yet

    poll(rule(watched), 5)
    assert tag_reads == ["02.flac"]


def test_the_tags_the_watch_loop_acts_on_are_the_ones_in_the_file(watched, monkeypatch, tag_reads):
    """Skipping the read must not mean matching without it."""
    seen = []
    stub_match(monkeypatch, score=LOW_SCORE)
    stubbed = main._match_files_impl

    async def recorded(req, progress=None, **more):
        seen.extend((f["filename"], f.get("artist"), f.get("title")) for f in req.files)
        return await stubbed(req, progress=progress, **more)

    monkeypatch.setattr(main, "_match_files_impl", recorded)
    album(watched, count=1)

    settle(rule(watched))

    assert seen == [("01.flac", "Phoenix", "Track 1")]


# ── CS-022: a FLAC's length, from the header already being read ──────────

def flac_with_streaminfo(path: Path, comments: list[str], sample_rate: int,
                         total_samples: int) -> Path:
    """STREAMINFO followed by a Vorbis comment block, as an encoder writes
    them. Sample rate is 20 bits and the sample count 36, packed with the
    channel and bit-depth fields between them."""
    packed = (sample_rate << 44) | (1 << 41) | (15 << 36) | total_samples   # stereo, 16-bit
    streaminfo = bytes(10) + packed.to_bytes(8, "big") + bytes(16)
    body = b"\x00\x00\x00\x00" + struct.pack("<I", len(comments))
    for comment in comments:
        raw = comment.encode("utf-8")
        body += struct.pack("<I", len(raw)) + raw
    path.write_bytes(b"fLaC"
                     + bytes([0x00]) + len(streaminfo).to_bytes(3, "big") + streaminfo
                     + bytes([0x84]) + len(body).to_bytes(3, "big") + body)
    return path


def test_a_flac_says_how_long_it_is(tmp_path):
    path = flac_with_streaminfo(tmp_path / "a.flac", ["TITLE=Airbag"],
                                sample_rate=44100, total_samples=44100 * 284 + 22050)

    tags = read_tags(path)

    assert tags[audio_tags.DURATION_MS] == 284500
    assert tags[audio_tags.TITLE] == "Airbag"


def test_an_unknown_length_is_left_out_rather_than_reported_as_zero(tmp_path):
    """Zero samples is how an encoder that streamed its output says it does
    not know. Absent, so nothing downstream reads it as "no audio"."""
    path = flac_with_streaminfo(tmp_path / "a.flac", ["TITLE=Airbag"],
                                sample_rate=44100, total_samples=0)

    assert audio_tags.DURATION_MS not in read_tags(path)


def test_a_file_with_a_length_but_no_tags_still_says_nothing(tmp_path):
    path = flac_with_streaminfo(tmp_path / "a.flac", [], sample_rate=48000, total_samples=48000)

    assert read_tags(path) == {}


def test_formats_whose_header_does_not_give_the_length_simply_have_none(tmp_path):
    path = id3(tmp_path / "a.mp3", [("TIT2", text_frame("Airbag"))])

    tags = read_tags(path)

    assert tags[audio_tags.TITLE] == "Airbag" and audio_tags.DURATION_MS not in tags


def test_the_length_reaches_the_scan_entry_with_the_other_tags(tmp_path):
    path = flac_with_streaminfo(tmp_path / "01 - Airbag.flac", ["TITLE=Airbag", "TRACKNUMBER=1"],
                                sample_rate=44100, total_samples=44100 * 200)

    entry = main._file_entry(path)

    assert entry["tags"]["duration_ms"] == 200000


@pytest.mark.parametrize("order", ["TR", "RT", "T", "R"])
def test_picard_frame_identity_reaches_lookup(tmp_path, monkeypatch, order):
    import asyncio
    track = "cafecafe-1111-4444-8888-aaaaaaaaaaaa"
    frames = {"T": ("TXXX", b"\x03MusicBrainz Release Track Id\x00" + track.encode()),
              "R": ("UFID", b"http://musicbrainz.org\x00" + RECORDING_ID.encode())}
    path = id3(tmp_path / "01.mp3", [frames[key] for key in order])
    entry = main._file_entry(path)
    tags = entry["tags"]
    assert tags.get("musicbrainz_release_track_id") == (track if "T" in order else None)
    assert tags.get("musicbrainz_recording_id") == (RECORDING_ID if "R" in order else None)
    calls = []

    async def lookup(identifier):
        calls.append(identifier)

    async def search(*args):
        return []

    monkeypatch.setattr(main.mb, "lookup_recording", lookup)
    monkeypatch.setattr(main.mb, "search_recording", search)
    monkeypatch.setattr(main, "cached", lambda key, factory: factory())
    for source in (entry, dict(entry, tags={"musicbrainz_recording_id": track})):
        calls.clear()
        asyncio.run(main._match_files_impl(main.MatchRequest(files=[source]), progress={}))
        assert calls == ([RECORDING_ID] if "R" in order else [])
