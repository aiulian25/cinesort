"""Embedded audio tags, read as matching evidence.

Why this exists: a ripped library usually knows exactly what it holds, and
CineSort was ignoring it. `parse_music_info` reads the stem and the two
folders above it, so `01.flac` in a folder named `New Folder` matched as
badly as it reads, even when the file itself carried artist, album, title and
a MusicBrainz id.

Why there is no dependency for it. The desktop packages ship `.venv`
wholesale (`package.json` → extraResources), so a runtime dependency lands on
every user's disk and inside every artifact — and the obvious candidate,
mutagen, is GPL-2.0-or-later against this project's MIT licence (checked on
PyPI, recorded in docs/PROVENANCE.md). Three container formats cover a real
music library, and their tag blocks are self-describing enough to read in a
few hundred lines that this repository can bound itself.

What is read, and nothing else: FLAC (Vorbis comments), MP3 (ID3v2.3/2.4) and
MP4/M4A (`ilst`). Any other extension, and any file whose structure does not
parse, reports no tags — never an exception, because one odd file in a batch
must not cost the scan.

**Nothing here writes.** Every file is opened read-only, and the one job of
this module is to hand back what the file already says.

Parsing is bounded at every step: a capped read window, a cap per value, a
cap on the number of fields, and every length taken from the file is checked
against the bytes actually remaining before anything is allocated. These are
untrusted files — a size field saying 3 GB is a hostile file, not a big one.
"""

import struct
from pathlib import Path
from typing import Optional

# One tag area, not one file. A FLAC comment block with cover art can be a few
# hundred KB; nothing legitimate needs more than this, and it is the ceiling
# on what a malformed header can make us read.
MAX_TAG_BYTES = 1 << 20
MAX_VALUE_CHARS = 500
MAX_FIELDS = 64
# Deep enough for moov/udta/meta/ilst/<tag>/data and no deeper.
MAX_ATOM_DEPTH = 8

# The normalized field names this module returns. The caller decides what to
# do with them; it never has to know which container they came from.
ARTIST = "artist"
ALBUM_ARTIST = "album_artist"
ALBUM = "album"
TITLE = "title"
TRACK = "track"
TRACK_TOTAL = "track_total"
DISC = "disc"
DISC_TOTAL = "disc_total"
YEAR = "year"
DATE = "date"
RECORDING_ID = "musicbrainz_recording_id"
RELEASE_ID = "musicbrainz_album_id"
RELEASE_TRACK_ID = "musicbrainz_release_track_id"
RECORDING_SOURCE = "musicbrainz_recording_source"
# How long the audio is, where the container says so in the header this
# module already reads. Absent for every other file: nothing is decoded and
# no external tool is run to find out.
DURATION_MS = "duration_ms"

FLAC_STREAMINFO = 0
FLAC_STREAMINFO_BYTES = 34

# Vorbis comment keys (FLAC), upper-cased before lookup.
_VORBIS_KEYS = {
    "ARTIST": ARTIST,
    "ALBUMARTIST": ALBUM_ARTIST,
    "ALBUM ARTIST": ALBUM_ARTIST,
    "ALBUM": ALBUM,
    "TITLE": TITLE,
    "TRACKNUMBER": TRACK,
    "TRACKTOTAL": TRACK_TOTAL,
    "TOTALTRACKS": TRACK_TOTAL,
    "DISCNUMBER": DISC,
    "DISCTOTAL": DISC_TOTAL,
    "TOTALDISCS": DISC_TOTAL,
    "DATE": DATE,
    "ORIGINALDATE": DATE,
    "MUSICBRAINZ_TRACKID": RECORDING_ID,
    "MUSICBRAINZ_RECORDINGID": RECORDING_ID,
    "MUSICBRAINZ_ALBUMID": RELEASE_ID,
}

# ID3v2 text frames.
_ID3_FRAMES = {
    "TPE1": ARTIST,
    "TPE2": ALBUM_ARTIST,
    "TALB": ALBUM,
    "TIT2": TITLE,
    "TRCK": TRACK,
    "TPOS": DISC,
    "TDRC": DATE,
    "TYER": DATE,
    "TDRL": DATE,
}

# ID3v2 TXXX descriptions, upper-cased.
_ID3_USER_FRAMES = {
    "MUSICBRAINZ RELEASE TRACK ID": RELEASE_TRACK_ID,
    "MUSICBRAINZ ALBUM ID": RELEASE_ID,
}

_MUSICBRAINZ_OWNER = "http://musicbrainz.org"

# MP4 `ilst` atoms. The "©" ones are 0xA9-prefixed four-character codes.
_MP4_ATOMS = {
    b"\xa9ART": ARTIST,
    b"aART": ALBUM_ARTIST,
    b"\xa9alb": ALBUM,
    b"\xa9nam": TITLE,
    b"\xa9day": DATE,
    b"trkn": TRACK,
    b"disk": DISC,
}

# MP4 freeform (`----`) names, upper-cased.
_MP4_FREEFORM = {
    "MUSICBRAINZ TRACK ID": RECORDING_ID,
    "MUSICBRAINZ ALBUM ID": RELEASE_ID,
}

_ID3_ENCODINGS = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}


def read_tags(path: Path) -> dict:
    """What `path` says about itself. `{}` when it says nothing readable.

    Read-only, and total: an unreadable, truncated, hostile or simply
    unsupported file is an empty answer, never an exception.
    """
    try:
        with open(path, "rb") as handle:
            magic = handle.read(12)
            if len(magic) < 12:
                return {}
            handle.seek(0)
            if magic.startswith(b"fLaC"):
                return _normalize(_read_flac(handle))
            if magic.startswith(b"ID3"):
                return _normalize(_read_id3(handle))
            if magic[4:8] == b"ftyp":
                return _normalize(_read_mp4(handle))
    except (OSError, ValueError, struct.error):
        return {}
    return {}


# ── shared helpers ───────────────────────────────────────────────────────

def _store(tags: dict, field: str, value) -> None:
    """First writer wins, and only within the caps."""
    if field in tags or len(tags) >= MAX_FIELDS:
        return
    if isinstance(value, str):
        value = value.strip().strip("\x00").strip()
        if not value:
            return
        value = value[:MAX_VALUE_CHARS]
    tags[field] = value


def _split_pair(value: str) -> tuple[Optional[int], Optional[int]]:
    """"2/12" → (2, 12). Also accepts a bare "2"."""
    head, _, tail = str(value).partition("/")
    return _as_int(head), _as_int(tail)


def _as_int(value) -> Optional[int]:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if 0 < number < 10000 else None


def _normalize(tags: dict) -> dict:
    """Typed, deduplicated fields — what a caller can use without re-parsing.

    Containers disagree about shape, not meaning: a track number is "2/12" in
    one and a pair of 16-bit ints in another, and a date is anything from
    "1997" to "1997-05-21T00:00:00Z".
    """
    if not tags:
        return {}
    out = dict(tags)

    for number, total in ((TRACK, TRACK_TOTAL), (DISC, DISC_TOTAL)):
        raw = out.get(number)
        if isinstance(raw, str):
            value, pair_total = _split_pair(raw)
            out[number] = value
            if pair_total and not out.get(total):
                out[total] = pair_total
        elif raw is not None:
            out[number] = _as_int(raw)
        # A total can also arrive under its own key (TRACKTOTAL), which never
        # passes through the split above and used to stay a string beside an
        # int.
        if out.get(total) is not None:
            out[total] = _as_int(out[total])
        for key in (number, total):
            if out.get(key) is None:
                out.pop(key, None)

    date = out.get(DATE)
    if isinstance(date, str) and len(date) >= 4 and date[:4].isdigit():
        year = int(date[:4])
        if 1000 <= year <= 2999:
            out[YEAR] = year

    return {key: value for key, value in out.items() if value not in (None, "")}


# ── FLAC: Vorbis comments ────────────────────────────────────────────────

def _read_flac(handle) -> dict:
    handle.seek(4)                      # past "fLaC"
    duration = None
    for _ in range(MAX_FIELDS):         # metadata blocks, bounded
        header = handle.read(4)
        if len(header) < 4:
            return {}
        is_last = bool(header[0] & 0x80)
        block_type = header[0] & 0x7F
        length = int.from_bytes(header[1:4], "big")
        if length > MAX_TAG_BYTES:
            return {}
        if block_type == 4:             # VORBIS_COMMENT
            tags = _read_vorbis_comment(handle.read(length))
            # Only beside tags: a file that says nothing about itself still
            # says nothing.
            if tags and duration:
                tags[DURATION_MS] = duration
            return tags
        if is_last:
            return {}
        if block_type == FLAC_STREAMINFO and length == FLAC_STREAMINFO_BYTES:
            duration = _flac_duration_ms(handle.read(length))
            continue
        handle.seek(length, 1)
    return {}


def _flac_duration_ms(streaminfo: bytes) -> Optional[int]:
    """Length of the audio from STREAMINFO: a 20-bit sample rate and a
    36-bit sample count packed into bytes 10–17. None when either is zero,
    which is how an encoder says "unknown"."""
    if len(streaminfo) < FLAC_STREAMINFO_BYTES:
        return None
    packed = int.from_bytes(streaminfo[10:18], "big")
    sample_rate = packed >> 44
    total_samples = packed & ((1 << 36) - 1)
    if not sample_rate or not total_samples:
        return None
    return round(total_samples * 1000 / sample_rate)


def _read_vorbis_comment(blob: bytes) -> dict:
    tags: dict = {}
    offset = 0

    def take(size: int) -> bytes:
        nonlocal offset
        if size < 0 or offset + size > len(blob):
            raise ValueError("comment block is shorter than it claims")
        chunk = blob[offset:offset + size]
        offset += size
        return chunk

    vendor_length = int.from_bytes(take(4), "little")
    take(vendor_length)
    count = int.from_bytes(take(4), "little")
    for _ in range(min(count, MAX_FIELDS)):
        entry = take(int.from_bytes(take(4), "little"))
        key, separator, value = entry.decode("utf-8", "replace").partition("=")
        if not separator:
            continue
        field = _VORBIS_KEYS.get(key.strip().upper())
        if field:
            _store(tags, field, value)
    return tags


# ── MP3: ID3v2.3 / ID3v2.4 ───────────────────────────────────────────────

def _read_id3(handle) -> dict:
    header = handle.read(10)
    if len(header) < 10:
        return {}
    major = header[3]
    if major not in (3, 4):
        return {}                       # 2.2's 3-character frames are history
    flags = header[5]
    size = _syncsafe(header[6:10])
    if not 0 < size <= MAX_TAG_BYTES:
        return {}

    body = handle.read(size)
    if flags & 0x80:                    # unsynchronisation, applied whole-tag
        body = body.replace(b"\xff\x00", b"\xff")
    offset = 0
    if flags & 0x40:                    # extended header, skipped entirely
        if len(body) < 4:
            return {}
        offset = _syncsafe(body[:4]) if major == 4 else 4 + int.from_bytes(body[:4], "big")

    tags: dict = {}
    for _ in range(MAX_FIELDS * 4):     # frames, bounded
        if offset + 10 > len(body):
            break
        frame_id = body[offset:offset + 4]
        raw_size = body[offset + 4:offset + 8]
        frame_size = _syncsafe(raw_size) if major == 4 else int.from_bytes(raw_size, "big")
        offset += 10
        if frame_id == b"\x00\x00\x00\x00" or frame_size <= 0:
            break                       # padding: the rest of the tag is zeros
        if offset + frame_size > len(body):
            break
        payload = body[offset:offset + frame_size]
        offset += frame_size
        _read_id3_frame(tags, frame_id.decode("latin-1"), payload)
    return tags


def _read_id3_frame(tags: dict, frame_id: str, payload: bytes) -> None:
    if frame_id == "TXXX":
        description, _, value = _decode_id3_text(payload).partition("\x00")
        field = _ID3_USER_FRAMES.get(description.strip().upper())
        if field:
            _store(tags, field, value.lstrip("\ufeff"))
        return
    if frame_id == "UFID":
        owner, separator, identifier = payload.partition(b"\x00")
        if separator and owner.decode("latin-1", "replace") == _MUSICBRAINZ_OWNER:
            _store(tags, RECORDING_ID, identifier.decode("ascii", "replace"))
            if RECORDING_ID in tags:
                _store(tags, RECORDING_SOURCE, "UFID")
        return
    field = _ID3_FRAMES.get(frame_id)
    if field:
        # A multi-value text frame separates its values with NUL; the first
        # one is the one. TXXX above must NOT go through this — its NUL is
        # the separator between the description and the value, and splitting
        # there threw the value away.
        _store(tags, field, _decode_id3_text(payload).split("\x00")[0])


def _decode_id3_text(payload: bytes) -> str:
    """The whole frame body after its encoding byte, NULs intact."""
    if not payload:
        return ""
    encoding = _ID3_ENCODINGS.get(payload[0], "latin-1")
    text = payload[1:].decode(encoding, "replace").rstrip("\x00")
    # A UTF-16 frame starts with a BOM, which the codec consumes — but a
    # doubly-marked frame leaves one behind, and a zero-width no-break space
    # at the front of an artist name is never what anyone meant.
    return text.lstrip("\ufeff")


def _syncsafe(four: bytes) -> int:
    """ID3's 28-bit size: seven bits per byte, the high bit always clear."""
    if len(four) < 4 or any(byte & 0x80 for byte in four):
        return 0
    return (four[0] << 21) | (four[1] << 14) | (four[2] << 7) | four[3]


# ── MP4 / M4A: the `ilst` atom ───────────────────────────────────────────

def _read_mp4(handle) -> dict:
    handle.seek(0, 2)
    end = handle.tell()
    handle.seek(0)
    ilst = _find_atom(handle, 0, end, [b"moov", b"udta", b"meta", b"ilst"])
    if ilst is None:
        return {}
    start, stop = ilst
    return _read_ilst(handle, start, stop)


def _find_atom(handle, start: int, end: int, path: list[bytes], depth: int = 0):
    """(content start, content end) of the atom at `path`, or None."""
    if depth > MAX_ATOM_DEPTH or not path:
        return None
    for name, content_start, content_end in _atoms(handle, start, end):
        if name != path[0]:
            continue
        # `meta` is a full atom: four bytes of version/flags sit between its
        # header and its children, and reading them as a size is how a naive
        # walk loses every tag in the file.
        if name == b"meta":
            content_start += 4
        if len(path) == 1:
            return content_start, content_end
        return _find_atom(handle, content_start, content_end, path[1:], depth + 1)
    return None


def _atoms(handle, start: int, end: int):
    """Yield (name, content start, content end) for one level of atoms."""
    offset = start
    for _ in range(MAX_FIELDS * 4):
        if offset + 8 > end:
            return
        handle.seek(offset)
        header = handle.read(8)
        if len(header) < 8:
            return
        size = int.from_bytes(header[:4], "big")
        name = header[4:8]
        content = offset + 8
        if size == 1:                   # 64-bit size, in the next eight bytes
            extended = handle.read(8)
            if len(extended) < 8:
                return
            size = int.from_bytes(extended, "big")
            content += 8
        elif size == 0:                 # "to the end of the file"
            size = end - offset
        if size < 8 or offset + size > end:
            return                      # a size that overruns its parent
        yield name, content, offset + size
        offset += size


def _read_ilst(handle, start: int, end: int) -> dict:
    tags: dict = {}
    for name, content_start, content_end in _atoms(handle, start, end):
        field = _MP4_ATOMS.get(name)
        if name == b"----":
            _read_mp4_freeform(handle, tags, content_start, content_end)
            continue
        if not field:
            continue
        value = _read_mp4_data(handle, content_start, content_end)
        if value is not None:
            _store(tags, field, value)
    return tags


def _read_mp4_data(handle, start: int, end: int):
    """The payload of the `data` atom inside one tag atom."""
    for name, content_start, content_end in _atoms(handle, start, end):
        if name != b"data":
            continue
        length = content_end - content_start
        if not 8 <= length <= MAX_TAG_BYTES:
            return None
        handle.seek(content_start)
        data_type = int.from_bytes(handle.read(4), "big")
        handle.read(4)                  # locale, unused
        payload = handle.read(length - 8)
        if data_type == 1:
            return payload.decode("utf-8", "replace")
        # trkn/disk: a pair of 16-bit numbers at a fixed offset.
        if len(payload) >= 6:
            return f"{int.from_bytes(payload[2:4], 'big')}/{int.from_bytes(payload[4:6], 'big')}"
        return None
    return None


def _read_mp4_freeform(handle, tags: dict, start: int, end: int) -> None:
    """`----` carries its own name in a `name` atom beside the data."""
    label = None
    for name, content_start, content_end in _atoms(handle, start, end):
        if name != b"name":
            continue
        handle.seek(content_start + 4)  # past version/flags
        label = handle.read(max(0, min(content_end - content_start - 4, MAX_VALUE_CHARS)))
        break
    if label is None:
        return
    field = _MP4_FREEFORM.get(label.decode("utf-8", "replace").strip().upper())
    if not field:
        return
    value = _read_mp4_data(handle, start, end)
    if value is not None:
        _store(tags, field, value)
