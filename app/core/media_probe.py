"""What a media file actually is, read from the file.

Everything CineSort knows about a video before this came from its name.
`Movie.2010.1080p.x265.mkv` says 1080p and x265 because somebody typed that
into the filename, and a file renamed by hand, re-encoded, or named by
somebody careless says whatever it says. For naming that is usually fine.
For deciding which of two copies to keep — which CineSort does, and which
deletes the other one — a release tag is a claim, not a measurement.

So this reads the container: duration, dimensions, codecs, audio tracks and
their languages, bitrates. Read-only, bounded, and **off unless ffprobe is
installed**. Install FFmpeg separately for this optional feature.

The answer is always labelled as measured. A value from here and a value
from a filename are different kinds of thing, and the UI says which is
which rather than merging them into one number nobody can account for.
"""

import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

FFPROBE_ENV = "CINESORT_FFPROBE"
FFPROBE_NAME = "ffprobe"

# A probe reads headers, not the file. Generous for a slow NAS, short enough
# that a batch cannot stall on one bad file.
PROBE_TIMEOUT = 20.0
# ffprobe's JSON for a normal file is a few KB; a megabyte means something
# is wrong with the file, not that it is interesting.
MAX_OUTPUT_BYTES = 1 << 20
# How many results to remember. Keyed by file identity, so the entry is valid
# until the file itself changes — a probe of an unchanged file is the same
# answer, and probing a 200-file batch twice should cost one pass.
MAX_CACHED = 2000
MAX_STREAMS = 32


class ProbeUnavailable(RuntimeError):
    """ffprobe is not installed, or not where it was said to be."""


class ProbeFailed(RuntimeError):
    """ffprobe ran and could not read this file."""


# Keyed by file identity and selected tool.
_cache: dict[tuple, dict] = {}


def ffprobe_path() -> Optional[str]:
    configured = (os.environ.get(FFPROBE_ENV) or "").strip()
    if configured:
        return configured if os.path.isfile(configured) and os.access(configured, os.X_OK) else None
    return shutil.which(FFPROBE_NAME)


def available() -> bool:
    return ffprobe_path() is not None


def _identity(path: Path) -> Optional[tuple]:
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def clear_cache() -> None:
    _cache.clear()


def probe(path: Path, *, timeout: float = PROBE_TIMEOUT, use_cache: bool = True) -> dict:
    """What `path` actually contains. Blocking — call it in a worker.

    Raises ProbeUnavailable when there is no ffprobe and ProbeFailed when
    there is one and the file cannot be read. Never rewrites anything: the
    command is a read, and the file's bytes are the user's.
    """
    binary = ffprobe_path()
    if binary is None:
        raise ProbeUnavailable(
            "ffprobe is not installed. It ships with FFmpeg — "
            "'apt install ffmpeg' on Debian/Ubuntu, 'dnf install ffmpeg' on "
            f"Fedora — or set {FFPROBE_ENV} to its path.")

    key = _identity(path)
    if key is None:
        raise ProbeFailed(f"{path.name} is not there any more.")
    key = (binary, key)
    if use_cache and key in _cache:
        return _cache[key]

    # A list argv, never a shell: the path comes from a scan of somebody's
    # disk. `-v error` keeps ffprobe's banner out of the JSON.
    command = [binary, "-v", "error", "-print_format", "json",
               "-show_format", "-show_streams", "-i", str(path)]
    try:
        completed = subprocess.run(command, capture_output=True, timeout=timeout,
                                   check=False)
    except FileNotFoundError as exc:
        raise ProbeUnavailable(f"{binary} could not be run.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProbeFailed(
            f"ffprobe did not finish within {timeout:.0f}s for {path.name}.") from exc

    if completed.returncode != 0:
        detail = (completed.stderr or b"").decode("utf-8", "replace").strip()
        raise ProbeFailed(detail.splitlines()[-1] if detail
                          else f"ffprobe could not read {path.name}.")

    raw = completed.stdout or b""
    if len(raw) > MAX_OUTPUT_BYTES:
        raise ProbeFailed(f"ffprobe returned an implausible amount of data for {path.name}.")
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
        result = _summarize(payload)
    except (ValueError, RecursionError) as exc:
        raise ProbeFailed(f"ffprobe returned something unreadable for {path.name}.") from exc

    if not result.get("video") and not result.get("audio"):
        raise ProbeFailed(f"{path.name} has no readable media streams.")

    if use_cache:
        if len(_cache) >= MAX_CACHED:
            _cache.clear()      # ponytail: whole-cache reset, an LRU if it ever matters
        _cache[key] = result
    return result


def _as_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _as_float(value) -> Optional[float]:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _check_text(record, *fields):
    for field in fields:
        value = record.get(field)
        if value is not None:
            if not isinstance(value, str):
                raise ValueError(f"Invalid {field}")
            value.encode("utf-8")  # Reject unpaired surrogates before JSON response encoding.


def _summarize(payload: dict) -> dict:
    """ffprobe's answer, reduced to what a person comparing two files needs."""
    if not isinstance(payload, dict):
        raise ValueError("Expected a probe object")
    container = payload.get("format", {})
    streams = payload.get("streams", [])
    if not isinstance(container, dict) or not isinstance(streams, list):
        raise ValueError("Invalid probe structure")
    _check_text(container, "format_name")
    video, audio, subtitles = None, [], []
    truncated = False
    for stream in streams:
        if not isinstance(stream, dict):
            raise ValueError("Invalid stream")
        kind = stream.get("codec_type")
        tags = stream.get("tags", {})
        flags = stream.get("disposition", {})
        if not isinstance(tags, dict) or not isinstance(flags, dict):
            raise ValueError("Invalid stream metadata")
        _check_text(tags, "language", "title")
        _check_text(stream, "codec_type", "codec_name", "profile", "pix_fmt", "channel_layout")
        if kind == "video" and video is None:
            if any(flags.get(flag, 0) not in (0, "0", False)
                   for flag in ("attached_pic", "timed_thumbnails", "still_image")):
                continue
            if any((_as_int(stream.get(field)) or 0) <= 0 for field in ("width", "height")):
                continue
            video = {
                "codec": stream.get("codec_name"),
                "profile": stream.get("profile"),
                "width": _as_int(stream.get("width")),
                "height": _as_int(stream.get("height")),
                "bitrate": _as_int(stream.get("bit_rate")),
                "frame_rate": _frame_rate(stream.get("avg_frame_rate")),
                "pixel_format": stream.get("pix_fmt"),
            }
        elif kind == "audio":
            if len(audio) >= MAX_STREAMS:
                truncated = True
                continue
            audio.append({
                "codec": stream.get("codec_name"),
                "channels": _as_int(stream.get("channels")),
                "layout": stream.get("channel_layout"),
                "language": tags.get("language"),
                "title": tags.get("title"),
                "bitrate": _as_int(stream.get("bit_rate")),
            })
        elif kind == "subtitle":
            if len(subtitles) >= MAX_STREAMS:
                truncated = True
                continue
            subtitles.append({"codec": stream.get("codec_name"),
                              "language": tags.get("language"),
                              "title": tags.get("title")})

    return {
        "measured": True,          # never merged with a filename-derived value
        "container": container.get("format_name"),
        "duration": _as_float(container.get("duration")),
        "size": _as_int(container.get("size")),
        "bitrate": _as_int(container.get("bit_rate")),
        "video": video,
        "audio": audio,
        "subtitles": subtitles,
        "streams_truncated": truncated,
        "resolution": _resolution_label(video),
    }


def _frame_rate(value) -> Optional[float]:
    """ffprobe writes "24000/1001". A float is what a person reads."""
    if not isinstance(value, str) or "/" not in value:
        return _as_float(value)
    numerator, _, denominator = value.partition("/")
    top, bottom = _as_float(numerator), _as_float(denominator)
    if not top or not bottom:
        return None
    return _as_float(round(top / bottom, 3))


# The labels release names use, so a measured height can be compared with
# what a filename claimed. Each entry is the floor for that label.
RESOLUTION_LABELS = ((2000, "2160p"), (1400, "1440p"), (1000, "1080p"),
                     (700, "720p"), (500, "576p"), (0, "480p"))


def _resolution_label(video: Optional[dict]) -> Optional[str]:
    """"1080p" for a measured height, so it can be set beside the claim."""
    if not video or not video.get("height"):
        return None
    height = video["height"]
    for floor, label in RESOLUTION_LABELS:
        if height > floor:
            return label
    return None
