"""
CineSort user configuration — API keys for desktop (deb/AppImage) installs.

Storage location (XDG-compliant):
  ~/.config/cinesort/keys.env      ← Linux desktop standard

Format: one KEY=value per line, # comments ignored.
The file is written with mode 0o600 (owner read/write only) so keys
are never world-readable.

Docker users: set keys via environment variables in docker-compose.yml —
this file is never created in a container context.

Priority (highest → lowest):
  1. Environment variable already present in os.environ (e.g. from Docker/systemd)
  2. Value from this file

That order is the whole contract, and it holds for WRITES too: a value the
environment supplies is read-only at runtime. A Settings save still records the
new value in this file — so it applies wherever that env var is absent — but it
does not change the running process, because the next restart would hand
precedence straight back to the environment. The API says which keys are in
that position (`tuning_managed_in_env`) and which saves did not take effect
(`not_applied`), rather than appearing to change something it cannot.
"""

import json
import os
import re
import stat
import tempfile
import threading

from app.core.jobs import STORE_LOCK_TIMEOUT, store_lock
from pathlib import Path


# This file holds API keys, so its permissions are part of its contract:
# owner-only, from the first byte written, never through a path someone else
# can influence.
FILE_MODE = stat.S_IRUSR | stat.S_IWUSR                        # 0600
DIR_MODE = stat.S_IRWXU                                        # 0700
# Modes that let another account on the host read the keys or play the symlink
# game in the directory that holds them.
_GROUP_OTHER_WRITE = stat.S_IWGRP | stat.S_IWOTH
_GROUP_OTHER_READ = stat.S_IRGRP | stat.S_IROTH


class UnsafeConfigPath(OSError):
    """The config file cannot be written safely as things stand.

    An OSError subclass on purpose: every caller of save_config already
    handles OSError as "the settings could not be persisted", and this is that
    — refused before any byte is written rather than after.
    """


class StoredDocumentError(ValueError):
    """A shared settings document cannot be safely rewritten."""


def read_document(path: Path, *, version: int, legacy: bool = False) -> dict | None:
    """Only a missing document permits starting from scratch."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not path.is_symlink():
            return None
        raise StoredDocumentError(f"Restore the missing target of {path.name} before saving.")
    except OSError as exc:
        raise StoredDocumentError(f"Cannot read {path.name}. Restore access before saving.") from exc
    except (ValueError, RecursionError) as exc:
        raise StoredDocumentError(f"Repair or restore invalid {path.name} before saving.") from exc
    if not isinstance(document, dict):
        raise StoredDocumentError(f"Restore a valid {path.name} object before saving.")
    schema = document.get("version", version if legacy else None)
    if type(schema) is not int or schema != version:
        raise StoredDocumentError(f"Unsupported {path.name} version. Open it with a compatible CineSort.")
    return document


def preserve_before_rewrite(path: Path, recognized) -> None:
    """Called under the store lock. Keep exact bytes if normalization loses data."""
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return
    try:
        raw = json.loads(original.decode("utf-8"))
    except (ValueError, RecursionError):
        raw = None
    if isinstance(raw, dict) and recognized(raw):
        return
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".recovery-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(original)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def write_private(path: Path, text: str) -> None:
    """Replace `path` with `text`, owner-readable only for the whole write.

    Three things used to be wrong, and all three are about the window rather
    than the destination:

      * `Path.write_text` creates with the process umask, so on a permissive
        host the keys sat in a **0666** file for the length of the write; the
        chmod to 0600 came afterwards.
      * the temporary name was derived from the real one (`keys.env.tmp`), so
        another account that could write the directory could plant a symlink
        there in advance — the keys were then written through it, and the
        rename made that symlink the config file, so every later save wrote
        to the attacker's path too.
      * nothing flushed before the rename, so a crash could leave the new
        name pointing at an empty or partial file.

    mkstemp closes the first two: it creates with O_CREAT|O_EXCL at mode 0600
    under a random name, so there is nothing to predict and nothing to follow.
    The fsync closes the third. A failure removes only the file this call
    created, which is safe precisely because O_EXCL proved it was ours.
    """
    if path.is_symlink():
        raise UnsafeConfigPath(
            f"{path} is a symbolic link. CineSort will not write credentials "
            f"through a link, because it cannot tell whose it is. Replace it "
            f"with a regular file, or point CINESORT_DATA_DIR at the real "
            f"location.")

    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                    dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        # mkstemp already made it 0600; say so explicitly so a future change
        # to the helper cannot quietly widen it.
        temporary.chmod(FILE_MODE)
        os.replace(temporary, path)        # atomic within one directory
    except BaseException:
        # Ours alone: O_EXCL created it under a name nothing else knows.
        temporary.unlink(missing_ok=True)
        raise


def _directory_warnings(directory: Path) -> list[str]:
    """What is unsafe about where the keys live, in words, or nothing.

    Reported rather than corrected: a shared Docker volume may use group
    access deliberately, and silently chmod-ing an operator's directory is
    not this app's call. What it can do is say that the keys are exposed.
    """
    try:
        mode = stat.S_IMODE(directory.stat().st_mode)
    except OSError:
        return []
    problems = []
    if mode & _GROUP_OTHER_WRITE:
        problems.append(
            f"{directory} is writable by other accounts on this host "
            f"({mode:04o}), so they can interfere with how credentials are "
            f"saved there. chmod 700 it, or point CINESORT_DATA_DIR somewhere "
            f"private.")
    elif mode & _GROUP_OTHER_READ:
        problems.append(
            f"{directory} is readable by other accounts on this host "
            f"({mode:04o}). The key file itself is owner-only, but the "
            f"directory need not be — chmod 700 is safer.")
    return problems


# ── Config file location ───────────────────────────────────────────────────────
def _config_dir() -> Path:
    """Return the config directory for CineSort.

    CINESORT_DATA_DIR takes priority (the Docker image sets it to /data, a
    persistent volume) so keys saved from the Settings UI survive container
    recreation. When unset (deb/AppImage/dev), the XDG-compliant per-user
    location is used — identical to the historical behavior.
    """
    dd = os.environ.get("CINESORT_DATA_DIR")
    if dd:
        return Path(dd) / "config"
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "cinesort"


def config_file() -> Path:
    return _config_dir() / "keys.env"


# ── Keys we manage ─────────────────────────────────────────────────────────────
MANAGED_KEYS = (
    # ACOUSTID_API_KEY is the switch for acoustic identification: no key, no
    # fingerprint lookup, no request. CineSort ships none — AcoustID requires
    # each application to register its own.
    "TMDB_API_KEY", "OMDB_API_KEY", "ACOUSTID_API_KEY", "TMDB_LANGUAGE",
    # Runtime tuning. Not secrets, but they live here for the same reason the
    # language does: one persisted place the UI owns, on every build target.
    # Desktop packages have no practical way to set an env var at all — a
    # .desktop launcher passes none — so without this these knobs were
    # Docker-only.
    "CINESORT_LOW_CONFIDENCE", "CINESORT_REVIEW_CONFIDENCE",
    "CINESORT_WATCH_INTERVAL", "CINESORT_CACHE_TTL",
    # Desktop tray mode (see electron/main.js). "1" or "0".
    "CINESORT_TRAY",
    # Keep what each renamed file was confirmed as (core/match_store.py).
    "CINESORT_REMEMBER_MATCHES",
)

# Bounds enforced at the CONFIG layer as well as the API layer: keys.env is
# hand-editable, and a value read back from it must not be able to widen a
# gate (a 0 review threshold would auto-rename anything a watch rule matched).
_NUMERIC_KEYS = {
    "CINESORT_LOW_CONFIDENCE": (0.0, 1.0),
    "CINESORT_REVIEW_CONFIDENCE": (0.0, 1.0),
    "CINESORT_WATCH_INTERVAL": (2.0, 86_400.0),
    "CINESORT_CACHE_TTL": (0.0, 86_400.0),
}

# The thresholds in force when nothing sets them. They live beside the bounds
# that guard them because the coherence rule below needs them: judging a
# hand-edited file means knowing what the other value would fall back to.
DEFAULT_LOW_CONFIDENCE = 0.4
DEFAULT_REVIEW_CONFIDENCE = 0.6
# low < review, always. Inverted, every match is at once "weak — review this"
# and "confident enough to rename unattended", which is not a configuration
# but a contradiction.
THRESHOLD_KEYS = ("CINESORT_LOW_CONFIDENCE", "CINESORT_REVIEW_CONFIDENCE")

# Which managed keys the ENVIRONMENT supplied, captured before load_config()
# injects the file's values — after that os.environ holds both and they are
# indistinguishable. The difference decides who wins a write (see save_config).
_env_supplied: frozenset = frozenset()


def env_supplied() -> frozenset:
    """The managed keys the environment supplied at startup."""
    return _env_supplied


def snapshot_environment() -> frozenset:
    """Record which managed keys came from the environment. Called once, before
    load_config()."""
    global _env_supplied
    _env_supplied = frozenset(key for key in MANAGED_KEYS if os.environ.get(key))
    return _env_supplied


# Simple validation: printable ASCII, no whitespace, reasonable length.
# Prevents storing obviously bogus or injection-risky values.
_KEY_RE = re.compile(r'^[\x21-\x7E]{8,256}$')

# TMDB_LANGUAGE is an ISO code ("de" or "de-DE"), far shorter than an API key.
_LANG_RE = re.compile(r'^[a-z]{2}(-[A-Z]{2})?$')


# One sentence per key for a rejected value, so the API can answer with
# something a person can act on instead of "invalid".
_RULES = {
    "TMDB_LANGUAGE": "an ISO code like 'de' or 'de-DE' (empty clears it)",
    "CINESORT_TRAY": "'0' or '1'",
    "CINESORT_REMEMBER_MATCHES": "'0' or '1'",
    "CINESORT_LOW_CONFIDENCE": "a number from 0 to 1",
    "CINESORT_REVIEW_CONFIDENCE": "a number from 0 to 1",
    "CINESORT_WATCH_INTERVAL": "seconds, from 2 to 86400",
    "CINESORT_CACHE_TTL": "seconds, from 0 to 86400",
}
_KEY_RULE = "8-256 printable ASCII characters with no spaces"

# Problems found while reading keys.env at startup, for the API to report.
# Sentences only: a value that failed validation is never echoed, because the
# file holds API keys.
load_problems: list[str] = []


def describe_rule(key: str) -> str:
    """What a valid value for `key` looks like, in words."""
    return _RULES.get(key, _KEY_RULE)


def _validate_for(key: str, value: str) -> bool:
    """Per-key validation rule (API keys, the language code, numeric knobs)."""
    if key == "TMDB_LANGUAGE":
        return bool(_LANG_RE.fullmatch(value))
    if key in ("CINESORT_TRAY", "CINESORT_REMEMBER_MATCHES"):
        return value in ("0", "1")
    if key in _NUMERIC_KEYS:
        low, high = _NUMERIC_KEYS[key]
        try:
            return low <= float(value) <= high
        except (TypeError, ValueError):
            return False
    return bool(_KEY_RE.match(value))


def _validate_key(value: str) -> bool:
    # Kept for backward compatibility; API-key rule only.
    return bool(_KEY_RE.match(value))


# ── Load ───────────────────────────────────────────────────────────────────────
def _threshold(key: str) -> float:
    """One threshold as it stands, or its default when unset/unreadable."""
    default = (DEFAULT_LOW_CONFIDENCE if key == "CINESORT_LOW_CONFIDENCE"
               else DEFAULT_REVIEW_CONFIDENCE)
    try:
        return float(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


def _enforce_threshold_order(injected: set, filename: str) -> None:
    """Drop file-supplied thresholds that contradict each other.

    Each value can be perfectly valid on its own and nonsense together:
    `CINESORT_REVIEW_CONFIDENCE=0` with a low threshold of 0.9 passes every
    per-key bound and makes the auto-rename gate open for everything a watch
    rule matches. Only values THIS file supplied are reverted — an environment
    variable wins by documented precedence, so an operator's incoherent pair
    is reported, not overruled.
    """
    low, review = (_threshold(key) for key in THRESHOLD_KEYS)
    if low < review:
        return
    reverted = [key for key in THRESHOLD_KEYS if key in injected]
    for key in reverted:
        os.environ.pop(key, None)
        injected.discard(key)
    if reverted:
        load_problems.append(
            f"The confidence thresholds in {filename} are inconsistent "
            f"(weak-match {low:g} is not below auto-rename {review:g}), so "
            f"{' and '.join(reverted)} were ignored and the defaults "
            f"({DEFAULT_LOW_CONFIDENCE:g} / {DEFAULT_REVIEW_CONFIDENCE:g}) apply.")
    else:
        load_problems.append(
            f"The confidence thresholds in the environment are inconsistent "
            f"(weak-match {low:g} is not below auto-rename {review:g}). The "
            f"environment wins, so this is left as set — but every match will "
            f"read as both weak and auto-renameable.")


def load_config() -> None:
    """
    Parse keys.env and inject any key that is NOT already present in
    os.environ.  Existing env vars (e.g. Docker compose) always win.
    Called once at application startup in main.py.

    Values are VALIDATED on the way in. The file is hand-editable, and an
    invalid value used to be injected as-is: `CINESORT_REVIEW_CONFIDENCE=0`
    typed into it made every match auto-renameable, which is the one thing
    these bounds exist to prevent. Such a value is skipped — leaving the
    documented default in force — and recorded in `load_problems` so the app
    can say so instead of running on a configuration nobody can see.
    """
    load_problems.clear()
    injected: set = set()
    cfg = config_file()
    # Said whether or not the file exists yet: the exposure is the
    # directory's, and the keys are about to be written into it.
    load_problems.extend(_directory_warnings(cfg.parent))
    if cfg.is_symlink():
        load_problems.append(
            f"{cfg} is a symbolic link; CineSort will not save credentials "
            f"through it. Replace it with a regular file.")
    if not cfg.is_file():
        return

    try:
        text = cfg.read_text(encoding="utf-8")
    except OSError as exc:
        load_problems.append(f"{cfg} could not be read ({exc.strerror}); "
                             f"defaults are in force.")
        return

    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            load_problems.append(f"{cfg.name} line {number} is not KEY=value; ignored.")
            continue
        key, _, raw_value = line.partition("=")
        key = key.strip()
        value = raw_value.strip()
        if key not in MANAGED_KEYS or not value:
            continue
        if not _validate_for(key, value):
            # No value in the message: this file holds API keys.
            load_problems.append(
                f"{key} in {cfg.name} is not {describe_rule(key)}; ignored, "
                f"so the default applies.")
            continue
        # Only inject if it is not already set: the environment wins.
        if key not in os.environ:
            os.environ[key] = value
            injected.add(key)

    _enforce_threshold_order(injected, cfg.name)


# ── Save ───────────────────────────────────────────────────────────────────────
def validate_updates(updates: dict[str, str]) -> dict[str, str]:
    """`{key: reason}` for every update that cannot be stored, or `{}`.

    Checked here rather than skipped at write time: an invalid value used to
    be dropped in silence while the caller reported success, so the UI showed
    the old number and the user believed the new one.
    """
    problems: dict[str, str] = {}
    for key, value in updates.items():
        if key not in MANAGED_KEYS:
            problems[key] = "is not a setting this app manages"
            continue
        value = str(value).strip()
        if value == "":
            continue        # an explicit clear is always valid
        if not _validate_for(key, value):
            problems[key] = f"must be {describe_rule(key)}"
    return problems


_config_writer = threading.Lock()


def save_config(updates: dict[str, str], *, respect_env: bool = True) -> dict[str, str]:
    """Persist `updates` to keys.env, then apply them to this process.

    Returns the keys that were persisted but NOT applied, with the reason —
    today only "the environment supplies this one", which wins by the
    precedence this module documents.

    Two orderings matter here, and both used to be wrong:

      * The file is written FIRST. os.environ was updated before the write, so
        a failed write (read-only /data, full disk) left the running process
        on a value the disk did not have — the next restart silently undid it.
      * An environment-supplied value is not overwritten, which is what the
        precedence above says and what this function's callers documented
        while it did the opposite.

    Values that fail validation raise ValueError rather than being skipped;
    call validate_updates() first for structured per-key reasons.
    """
    problems = validate_updates(updates)
    if problems:
        raise ValueError("; ".join(f"{key} {reason}" for key, reason in problems.items()))

    cfg = config_file()
    # 0700 when WE create it. An existing directory is left exactly as the
    # operator set it (see _directory_warnings): a shared volume's group
    # access can be deliberate, and this function has no business deciding
    # otherwise — it only has to protect the file it writes.
    cfg.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)

    # Keep same-process writers ordered even on storage without flock.
    with _config_writer, store_lock(cfg).hold(STORE_LOCK_TIMEOUT, "settings write"):
        return _save_locked(cfg, updates, respect_env)


def _save_locked(cfg, updates, respect_env):
    # Read existing entries so we don't lose keys we don't manage
    existing: dict[str, str] = {}
    if cfg.is_file():
        for line in cfg.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                k, _, v = line.partition("=")
                existing[k.strip()] = v.strip()

    # Merge into what the file already holds. Nothing touches the running
    # process yet.
    for key, value in updates.items():
        value = str(value).strip()
        if value == "":
            existing.pop(key, None)
        else:
            existing[key] = value

    # A deployment override may disappear on restart. Validate the actual
    # file merge independently of the values currently in os.environ.
    if any(key in updates for key in THRESHOLD_KEYS):
        low, review = (float(existing.get(key, default)) if _validate_for(key, existing.get(key, ""))
                       else default for key, default in zip(
                           THRESHOLD_KEYS, (DEFAULT_LOW_CONFIDENCE, DEFAULT_REVIEW_CONFIDENCE)))
        if low >= review:
            raise ValueError(f"must stay below the saved auto-rename threshold ({review:g}) "
                             "even without environment overrides")

    # Write atomically: write → chmod → rename
    lines = [
        "# CineSort API keys — managed by the app Settings panel.\n",
        "# Do not share this file. Permissions are 0600 (owner-only).\n",
        "#\n",
    ]
    for k, v in existing.items():
        lines.append(f"{k}={v}\n")

    write_private(cfg, "".join(lines))

    # Only now does the running process change, and only for keys the
    # environment is not supplying.
    not_applied: dict[str, str] = {}
    for key, value in updates.items():
        value = str(value).strip()
        if respect_env and key in _env_supplied:
            not_applied[key] = ("the environment supplies this one, so it wins "
                                "until that changes — the value is saved and "
                                "will apply without it")
            continue
        if value == "":
            os.environ.pop(key, None)
        else:
            os.environ[key] = value   # hot-reload for current process
    return not_applied


# ── Read (masked) ──────────────────────────────────────────────────────────────
def read_config_status() -> dict[str, bool]:
    """
    Return which keys are currently active (set in os.environ).
    Never returns the actual key values.
    """
    return {key: bool(os.environ.get(key)) for key in MANAGED_KEYS}


def read_file_keys() -> dict[str, bool]:
    """Which managed keys are stored in keys.env (i.e. UI-owned, so the
    Settings "Remove" can actually delete them). A key that is active in
    os.environ but NOT in the file came from the environment (Docker compose,
    systemd, a shell export) — the UI can't persistently remove those; they
    are managed wherever they were set. Never returns values."""
    cfg = config_file()
    present = {key: False for key in MANAGED_KEYS}
    if not cfg.is_file():
        return present
    try:
        for line in cfg.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            if k in present and v.strip():
                present[k] = True
    except OSError:
        pass
    return present
