"""Sign-in by password, for a CineSort that is reached from another machine.

The password is CineSort's own: generated the first time a sign-in is needed,
shown once in the log, and replaceable from Settings. Only its scrypt hash is
kept, in password.json beside keys.env (/data/config in Docker).

Signing in answers with the session token, which the page then sends on every
request exactly as it sends a CINESORT_TOKEN (app/core/auth.py decides when
either is required). Changing the password replaces that token too, which is
what signs every other device out.

Losing the password is recoverable by whoever owns the files: delete
password.json and a new password is generated on the next sign-in.
"""

import hashlib
import hmac
import json
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

from app.core.config import DIR_MODE, config_file, write_private
from app.core.jobs import STORE_LOCK_TIMEOUT, store_lock

PASSWORD_FILE_NAME = "password.json"

MIN_LENGTH = 12
MAX_LENGTH = 128

# Interactive-login cost: ~0.1 s and 16 MB per attempt on a NAS-class CPU.
SCRYPT_COST = 2 ** 14
SCRYPT_BLOCK_SIZE = 8
SCRYPT_PARALLELISM = 1
HASH_BYTES = 32
SALT_BYTES = 16
SESSION_BYTES = 32

# What a generated password is drawn from: letters and digits that cannot be
# mistaken for each other when read off a log (no 0/O, 1/l/I), in groups a
# person can type. 20 characters of 57 is ~116 bits.
GENERATED_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
GENERATED_GROUPS = 4
GENERATED_GROUP_LENGTH = 5
GENERATED_SEPARATOR = "-"

MAX_FAILURES = 5
LOCKOUT_SECONDS = 60


class WrongPassword(Exception):
    def __init__(self):
        super().__init__("That is not the password.")


class WeakPassword(Exception):
    def __init__(self, missing: list[str]):
        super().__init__("The new password needs " + ", ".join(missing) + ".")


class TooManyAttempts(Exception):
    def __init__(self, seconds_left: float):
        super().__init__(f"Too many wrong passwords. Try again in "
                         f"{int(seconds_left) + 1} seconds.")


# ── policy ───────────────────────────────────────────────────────────────

def weaknesses(password: str) -> list[str]:
    """What `password` still needs, in words. Empty when it is acceptable."""
    requirements = (
        (len(password) >= MIN_LENGTH, f"at least {MIN_LENGTH} characters"),
        (len(password) <= MAX_LENGTH, f"no more than {MAX_LENGTH} characters"),
        (any(c.islower() for c in password), "a lowercase letter"),
        (any(c.isupper() for c in password), "an uppercase letter"),
        (any(c.isdigit() for c in password), "a digit"),
        (any(not c.isalnum() and not c.isspace() for c in password), "a symbol"),
    )
    return [missing for met, missing in requirements if not met]


def generate_password() -> str:
    """A random password that meets the policy it will be held to."""
    while True:
        groups = ("".join(secrets.choice(GENERATED_ALPHABET)
                          for _ in range(GENERATED_GROUP_LENGTH))
                  for _ in range(GENERATED_GROUPS))
        candidate = GENERATED_SEPARATOR.join(groups)
        if not weaknesses(candidate):
            return candidate


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_COST,
                          r=SCRYPT_BLOCK_SIZE, p=SCRYPT_PARALLELISM,
                          dklen=HASH_BYTES)


def _matches(password: str, record: dict) -> bool:
    if len(password) > MAX_LENGTH:
        return False
    computed = _hash(password, bytes.fromhex(record["salt"]))
    return hmac.compare_digest(computed, bytes.fromhex(record["hash"]))


# ── the stored record ────────────────────────────────────────────────────

def password_file() -> Path:
    return config_file().parent / PASSWORD_FILE_NAME


def _load() -> Optional[dict]:
    """The stored record, or None when there is none that can be used."""
    try:
        record = json.loads(password_file().read_text(encoding="utf-8"))
        bytes.fromhex(record["salt"])
        bytes.fromhex(record["hash"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return record if isinstance(record.get("session"), str) and record["session"] else None


def _store(password: str) -> dict:
    """Make `password` the password, with a session token nobody holds yet."""
    salt = secrets.token_bytes(SALT_BYTES)
    record = {"salt": salt.hex(), "hash": _hash(password, salt).hex(),
              "session": secrets.token_urlsafe(SESSION_BYTES)}
    target = password_file()
    target.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    write_private(target, json.dumps(record))
    return record


def has_password() -> bool:
    return _load() is not None


def ensure_password() -> Optional[str]:
    """Create the password if there is none. Returns it only when this call
    created it — the one moment it exists in the clear."""
    if has_password():
        return None
    with store_lock(password_file()).hold(STORE_LOCK_TIMEOUT, "password write"):
        if has_password():
            return None
        generated = generate_password()
        _store(generated)
        return generated


def session_token() -> Optional[str]:
    """The token a signed-in page holds, or None while no password exists."""
    record = _load()
    return record["session"] if record else None


# ── signing in ───────────────────────────────────────────────────────────

class _Attempts:
    """Wrong passwords in a row, and the pause they earn.

    ponytail: one counter for every client, in this process only. Behind
    Docker's bridge every browser arrives from the same address anyway;
    count per client if a shared lockout ever locks the owner out.
    """

    def __init__(self):
        # Also what keeps scrypt to one 16 MB computation at a time.
        self.lock = threading.Lock()
        self.failures = 0
        self.locked_until = 0.0

    def refuse_while_locked(self) -> None:
        seconds_left = self.locked_until - time.monotonic()
        if seconds_left > 0:
            raise TooManyAttempts(seconds_left)

    def failed(self) -> None:
        self.failures += 1
        if self.failures < MAX_FAILURES:
            return
        self.failures = 0
        self.locked_until = time.monotonic() + LOCKOUT_SECONDS

    def succeeded(self) -> None:
        self.failures = 0


_attempts = _Attempts()


def _verified(password: str) -> dict:
    """The stored record, once `password` has proved to be the right one."""
    with _attempts.lock:
        _attempts.refuse_while_locked()
        record = _load()
        if record is None or not _matches(password, record):
            _attempts.failed()
            raise WrongPassword()
        _attempts.succeeded()
        return record


def sign_in(password: str) -> str:
    """The session token, for the right password."""
    return _verified(password)["session"]


def change_password(current: str, new: str) -> str:
    """Replace the password. Returns the new session token; the old one, and
    so every other signed-in device, stops working."""
    _verified(current)
    missing = weaknesses(new)
    if new == current:
        missing.append("to differ from the current one")
    if missing:
        raise WeakPassword(missing)
    with store_lock(password_file()).hold(STORE_LOCK_TIMEOUT, "password write"):
        return _store(new)["session"]
