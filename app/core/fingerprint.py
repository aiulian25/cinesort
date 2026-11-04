"""Chromaprint fingerprints, computed locally.

The last resort for a music file: no tags, no usable filename, no folder that
says anything. What the file still has is its audio, and a fingerprint of that
is something a database can answer about.

Two halves, deliberately separate. This module only *computes* — it runs
`fpcalc` over a file and hands back a duration and a fingerprint string.
Asking anybody about that fingerprint is `app/api/fingerprint.py`, and it is
the only place anything leaves this machine.

`fpcalc` ships with Chromaprint (Debian: `libchromaprint-tools`, MIT). It is
NOT bundled: the Docker image installs it, and a desktop install uses
whatever is on PATH. Absent, this module reports that and nothing else
happens — the feature is a fallback, not a requirement.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

# Where to find it. The env var is for a desktop user who has fpcalc
# somewhere unusual; PATH is the normal answer.
FPCALC_ENV = "CINESORT_FPCALC"
FPCALC_NAME = "fpcalc"

# How much audio to fingerprint. Chromaprint's own default is 120 s; AcoustID
# matches on the first two minutes, and reading less of a long file is faster
# and no less identifying.
FINGERPRINT_SECONDS = 120
# A hung decoder must not hold a request open. Generous enough for a slow
# NAS read of one track, short enough that a batch cannot stall.
FPCALC_TIMEOUT = 30.0
# fpcalc prints a JSON object of two fields; anything larger is a surprise,
# not an answer.
MAX_OUTPUT_BYTES = 1 << 20


class FingerprintUnavailable(RuntimeError):
    """fpcalc is not installed, or not where it was said to be."""


class FingerprintFailed(RuntimeError):
    """fpcalc ran and could not fingerprint this file."""


def fpcalc_path() -> Optional[str]:
    """The fpcalc to use, or None when there is none.

    Capability detection, called before anything offers the feature — the
    answer decides whether the UI shows it at all.
    """
    configured = (os.environ.get(FPCALC_ENV) or "").strip()
    if configured:
        return configured if os.path.isfile(configured) and os.access(configured, os.X_OK) else None
    return shutil.which(FPCALC_NAME)


def available() -> bool:
    return fpcalc_path() is not None


def fingerprint(path: Path, *, seconds: int = FINGERPRINT_SECONDS,
                timeout: float = FPCALC_TIMEOUT) -> tuple[int, str]:
    """(duration in seconds, fingerprint) for `path`.

    Blocking — call it in a worker thread. Raises FingerprintUnavailable when
    there is no fpcalc and FingerprintFailed when there is one and it could
    not read the file; neither is worth failing a whole batch over, so the
    caller reports them per file.
    """
    binary = fpcalc_path()
    if binary is None:
        raise FingerprintUnavailable(
            "fpcalc is not installed. It ships with Chromaprint — "
            "'apt install libchromaprint-tools' on Debian/Ubuntu, "
            "'dnf install chromaprint-tools' on Fedora — or set "
            f"{FPCALC_ENV} to its path.")

    # A list argv, never a shell: the path comes from a scan of somebody's
    # disk and may contain anything a filename may contain.
    command = [binary, "-json", "-length", str(int(seconds)), str(path)]
    try:
        completed = subprocess.run(command, capture_output=True, timeout=timeout,
                                   check=False)
    except FileNotFoundError as exc:
        raise FingerprintUnavailable(f"{binary} could not be run.") from exc
    except subprocess.TimeoutExpired as exc:
        raise FingerprintFailed(
            f"fpcalc did not finish within {timeout:.0f}s for {path.name}.") from exc

    if completed.returncode != 0:
        # fpcalc's own message, which names the real problem (an unsupported
        # codec, an unreadable file) better than anything invented here.
        detail = (completed.stderr or b"").decode("utf-8", "replace").strip()
        raise FingerprintFailed(detail.splitlines()[-1] if detail
                                else f"fpcalc failed for {path.name}.")

    raw = completed.stdout or b""
    if len(raw) > MAX_OUTPUT_BYTES:
        raise FingerprintFailed(f"fpcalc returned an implausible amount of data for {path.name}.")
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
        duration = int(float(payload["duration"]))
        value = str(payload["fingerprint"])
    except (ValueError, KeyError, TypeError) as exc:
        raise FingerprintFailed(f"fpcalc returned something unreadable for {path.name}.") from exc

    if duration <= 0 or not value:
        raise FingerprintFailed(f"{path.name} has no audio to fingerprint.")
    return duration, value
