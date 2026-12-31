"""What a file actually is — FEAT-005.

Everything else CineSort knows about a video came from its NAME. A release
tag is a claim somebody typed; quality replacement, which deletes one of two
copies, has been comparing those claims. This reads the container.

Two properties decide whether that is an improvement or a new way to be
wrong, and both are tested here:

  * **measured and claimed never merge.** A number from a file and a number
    from a filename are different kinds of evidence, and the useful case is
    when they disagree — which is only reportable if they stayed apart.
  * **nothing is rewritten, and nothing stalls.** The probe is a read with a
    timeout; one unreadable file is that file's failure.

A real ffprobe is used when the machine has one, and a stand-in script
otherwise — the stand-in is also how the failures a real binary will not
produce on demand (a hang, a truncated answer) get tested at all.
"""

import json
import os
import shutil
import stat
import sys
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT                      # noqa: E402

import app.main as main                                     # noqa: E402
from app.core import media_probe                            # noqa: E402

FFMPEG = shutil.which("ffmpeg")
REAL_FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None or REAL_FFPROBE is None,
                                  reason="ffmpeg/ffprobe are not installed")

ANSWER = {
    "format": {"format_name": "matroska,webm", "duration": "1234.5",
               "size": "900000000", "bit_rate": "5800000"},
    "streams": [
        {"codec_type": "video", "codec_name": "hevc", "profile": "Main 10",
         "width": 1920, "height": 1080, "avg_frame_rate": "24000/1001",
         "pix_fmt": "yuv420p10le", "bit_rate": "5000000"},
        {"codec_type": "audio", "codec_name": "eac3", "channels": 6,
         "channel_layout": "5.1", "tags": {"language": "eng"}},
        {"codec_type": "subtitle", "codec_name": "subrip",
         "tags": {"language": "nld"}},
    ],
}


def fake_ffprobe(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "ffprobe"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def answering(tmp_path: Path, payload: dict = None) -> Path:
    text = json.dumps(payload if payload is not None else ANSWER).replace("'", "")
    return fake_ffprobe(tmp_path, f"cat <<'EOF'\n{text}\nEOF\n")


@pytest.fixture
def video(tmp_path) -> Path:
    path = tmp_path / "Movie.2010.1080p.x265.mkv"
    path.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
    return path


@pytest.fixture
def client():
    return TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.delenv(media_probe.FFPROBE_ENV, raising=False)
    media_probe.clear_cache()


# ── capability ───────────────────────────────────────────────────────────

def test_without_ffprobe_there_is_no_probing(monkeypatch, video):
    monkeypatch.setattr(media_probe.shutil, "which", lambda name: None)

    assert media_probe.available() is False
    with pytest.raises(media_probe.ProbeUnavailable) as refused:
        media_probe.probe(video)
    assert "apt install ffmpeg" in str(refused.value)


def test_the_endpoint_refuses_rather_than_pretending(client, monkeypatch, video):
    monkeypatch.setattr(media_probe, "available", lambda: False)

    response = client.post("/api/media/probe", json={"files": [{"path": str(video)}]})

    assert response.status_code == 409
    assert "CINESORT_FFPROBE" in response.json()["detail"]
    assert "FFmpeg" in response.json()["detail"]


def test_a_configured_binary_is_used_before_the_path(monkeypatch, tmp_path, video):
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path)))
    monkeypatch.setattr(media_probe.shutil, "which", lambda name: "/usr/bin/ffprobe")

    assert media_probe.probe(video)["container"] == "matroska,webm"


# ── what a probe says ────────────────────────────────────────────────────

def test_a_probe_reports_the_streams_the_file_holds(monkeypatch, tmp_path, video):
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path)))

    result = media_probe.probe(video)

    assert result["measured"] is True
    assert result["duration"] == 1234.5
    assert result["video"]["codec"] == "hevc"
    assert (result["video"]["width"], result["video"]["height"]) == (1920, 1080)
    assert result["video"]["frame_rate"] == 23.976
    assert result["resolution"] == "1080p"
    assert result["audio"][0]["language"] == "eng"
    assert result["audio"][0]["layout"] == "5.1"
    assert result["subtitles"][0]["language"] == "nld"


@pytest.mark.parametrize("height, label", [
    (2160, "2160p"), (1440, "1440p"), (1080, "1080p"),
    (720, "720p"), (576, "576p"), (480, "480p"),
])
def test_a_measured_height_gets_the_label_a_release_name_would_use(height, label):
    assert media_probe._resolution_label({"height": height}) == label


def test_only_the_first_video_stream_is_the_film(monkeypatch, tmp_path, video):
    """The second one is cover art, and nobody is comparing cover art."""
    payload = {"format": {}, "streams": [
        {"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080},
        {"codec_type": "video", "codec_name": "mjpeg", "width": 600, "height": 900},
    ]}
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path, payload)))

    assert media_probe.probe(video)["video"]["codec"] == "hevc"


def test_a_file_with_no_streams_is_a_failure_not_an_empty_answer(monkeypatch, tmp_path, video):
    monkeypatch.setenv(media_probe.FFPROBE_ENV,
                       str(answering(tmp_path, {"format": {}, "streams": []})))

    with pytest.raises(media_probe.ProbeFailed):
        media_probe.probe(video)


# ── failures stay local ──────────────────────────────────────────────────

@pytest.mark.parametrize("body, expected", [
    ("echo 'not json'\n", "unreadable"),
    ("echo 'moov atom not found' >&2\nexit 1\n", "moov atom not found"),
])
def test_an_unusable_answer_is_reported_not_raised_as_a_crash(monkeypatch, tmp_path,
                                                              video, body, expected):
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(fake_ffprobe(tmp_path, body)))

    with pytest.raises(media_probe.ProbeFailed) as failed:
        media_probe.probe(video)
    assert expected in str(failed.value)


def test_a_hung_probe_is_abandoned_rather_than_waited_on(monkeypatch, tmp_path, video):
    """The acceptance criterion: a timeout leaves the batch usable."""
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(fake_ffprobe(tmp_path, "sleep 30\n")))

    with pytest.raises(media_probe.ProbeFailed) as failed:
        media_probe.probe(video, timeout=0.5)
    assert "did not finish" in str(failed.value)


def test_one_bad_file_does_not_cost_the_batch(client, monkeypatch, tmp_path):
    good = tmp_path / "good.mkv"
    good.write_bytes(b"x")
    missing = tmp_path / "gone.mkv"
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path)))

    payload = client.post("/api/media/probe", json={
        "files": [{"path": str(missing)}, {"path": str(good)}]}).json()

    assert payload["results"][0]["error"]
    assert payload["results"][1]["measured"]["container"] == "matroska,webm"


def test_a_probe_leaves_the_file_byte_identical(monkeypatch, tmp_path, video):
    import hashlib
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path)))
    before = hashlib.sha256(video.read_bytes()).hexdigest()
    stat_before = video.stat().st_mtime_ns

    media_probe.probe(video)
    media_probe.probe(video, use_cache=False)

    assert hashlib.sha256(video.read_bytes()).hexdigest() == before
    assert video.stat().st_mtime_ns == stat_before


def test_the_path_is_an_argument_never_a_shell_string(monkeypatch, tmp_path):
    hostile = tmp_path / "$(touch pwned).mkv"
    hostile.write_bytes(b"x")
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path)))

    media_probe.probe(hostile)

    assert not (tmp_path / "pwned").exists()


# ── cached by identity ───────────────────────────────────────────────────

def test_an_unchanged_file_is_probed_once(monkeypatch, tmp_path, video):
    """The acceptance criterion. A 200-file batch probed twice should cost
    one pass, and a subprocess per row is the thing to avoid."""
    counter = tmp_path / "runs"
    counter.write_text("")
    script = fake_ffprobe(tmp_path, f"echo x >> {counter}\n"
                                    f"cat <<'EOF'\n{json.dumps(ANSWER)}\nEOF\n")
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(script))

    media_probe.probe(video)
    media_probe.probe(video)

    assert counter.read_text().count("x") == 1


def test_a_file_that_changed_is_probed_again(monkeypatch, tmp_path, video):
    counter = tmp_path / "runs"
    counter.write_text("")
    script = fake_ffprobe(tmp_path, f"echo x >> {counter}\n"
                                    f"cat <<'EOF'\n{json.dumps(ANSWER)}\nEOF\n")
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(script))

    media_probe.probe(video)
    video.write_bytes(b"a completely different file")
    media_probe.probe(video)

    assert counter.read_text().count("x") == 2


# ── measured versus claimed ──────────────────────────────────────────────

def probe_rows(client, entry):
    return client.post("/api/media/probe", json={"files": [entry]}).json()["results"][0]


def test_a_filename_that_lies_is_reported_as_a_disagreement(client, monkeypatch, tmp_path, video):
    """The whole point. The name says 1080p/x265; the file is 720p/h264."""
    payload = {"format": {}, "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720}]}
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path, payload)))

    row = probe_rows(client, {"path": str(video), "filename": video.name,
                              "video_format": "1080p", "codec": "x265"})

    fields = {d["field"]: d for d in row["disagreements"]}
    assert fields["resolution"]["claimed"] == "1080p"
    assert fields["resolution"]["measured"] == "720p"
    assert fields["codec"]["claimed"] == "x265"
    assert fields["codec"]["measured"] == "h264"
    # And the two are kept apart rather than merged into one number.
    assert row["claimed"] == {"resolution": "1080p", "codec": "x265", "audio": None}
    assert row["measured"]["measured"] is True


@pytest.mark.parametrize("claimed, measured", [
    ("x265", "hevc"), ("h.265", "hevc"), ("x264", "h264"), ("AVC", "h264"),
    ("XviD", "mpeg4"), ("DTS-HD", "dts"), ("DD+", "eac3"),
])
def test_a_release_tag_and_its_codec_name_are_not_a_disagreement(claimed, measured):
    """"x265" and "hevc" are the same thing. Reporting that as a conflict on
    every correctly named file would teach people to ignore the column."""
    assert main._normalize_codec(claimed) == main._normalize_codec(measured)


def test_a_filename_that_claims_nothing_is_silent_not_wrong(client, monkeypatch, tmp_path, video):
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path)))

    row = probe_rows(client, {"path": str(video), "filename": video.name})

    assert row["disagreements"] == []
    assert row["measured"]["resolution"] == "1080p"


def test_an_accurate_filename_produces_no_disagreement(client, monkeypatch, tmp_path, video):
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path)))

    row = probe_rows(client, {"path": str(video), "filename": video.name,
                              "video_format": "1080p", "codec": "x265", "audio": "DD+"})

    assert row["disagreements"] == []


# ── bounds ───────────────────────────────────────────────────────────────

def test_a_batch_larger_than_the_cap_is_refused(client):
    files = [{"path": f"/media/{i}.mkv"} for i in range(main.MAX_PROBE_FILES + 1)]
    assert client.post("/api/media/probe", json={"files": files}).status_code == 422


def test_an_empty_batch_is_refused(client):
    assert client.post("/api/media/probe", json={"files": []}).status_code == 422


# ── against a real encoder ───────────────────────────────────────────────

@needs_ffmpeg
def test_the_real_binary_measures_a_real_file(tmp_path):
    """Built by ffmpeg, read by ffprobe — and named to claim something it is
    not, which is the case this feature exists for."""
    path = tmp_path / "Movie.2010.1080p.x265.mkv"
    subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc=size=640x480:rate=24:duration=1",
                    "-c:v", "libx264", str(path)], check=True, timeout=60)

    result = media_probe.probe(path)

    assert result["video"]["codec"] == "h264"
    assert (result["video"]["width"], result["video"]["height"]) == (640, 480)
    assert result["resolution"] == "480p"
    assert result["duration"] == pytest.approx(1.0, abs=0.3)


@needs_ffmpeg
def test_a_file_that_is_not_media_fails_rather_than_guessing(tmp_path):
    path = tmp_path / "text.mkv"
    path.write_text("this is not a matroska file")

    with pytest.raises(media_probe.ProbeFailed):
        media_probe.probe(path)


@pytest.mark.parametrize("film", [False, True])
def test_artwork_never_supplies_dimensions(tmp_path, monkeypatch, video, film):
    art = {"codec_type": "video", "width": 500, "height": 500,
           "disposition": {"attached_pic": 1}}
    streams = [art] + [ANSWER["streams"][1]] * (media_probe.MAX_STREAMS + 2)
    if film:
        streams.append(ANSWER["streams"][0])
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(answering(tmp_path, {"streams": streams})))
    report = media_probe.probe(video)
    assert report["resolution"] == ("1080p" if film else None)
    assert bool(report["video"]) == film
    assert len(report["audio"]) == media_probe.MAX_STREAMS
    assert report["streams_truncated"]


@pytest.mark.parametrize("bad", [[], {"streams": [None]}, {"streams": {}},
    {"format": [], "streams": ANSWER["streams"]},
    {"streams": [{"codec_type": "video", "disposition": []}]},
    {"streams": [{"codec_type": "audio", "tags": 2}]},
    {"streams": [{"codec_type": "audio", "codec_name": ["aac"]}]}])
def test_invalid_shape_fails_only_its_row(client, tmp_path, monkeypatch, video, bad):
    other = tmp_path / "bad.mkv"
    other.write_bytes(b"x")
    script = fake_ffprobe(tmp_path, f"""case "$*" in
    *bad.mkv) echo '{json.dumps(bad)}' ;;
    *) echo '{json.dumps(ANSWER)}' ;;
esac
""")
    monkeypatch.setenv(media_probe.FFPROBE_ENV, str(script))
    response = client.post("/api/media/probe", json={"files": [
        {"path": str(other)}, {"path": str(video)}]})
    bad_row, good_row = response.json()["results"]
    assert bad_row["error"] and bad_row["measured"] is None
    assert good_row["measured"]["resolution"] == "1080p"
