"""
Media Renamer — FastAPI backend.
Serves the web UI and provides API endpoints for scanning, matching, and renaming.
"""

import sys

# Enforce minimum Python version before any other import.
# list[str] / dict[str, x] built-in generics (PEP 585) require 3.9+.
# pydantic v2 requires 3.8+; fastapi ≥ 0.100 requires 3.8+.
# We gate at 3.9 because that is the tightest real constraint in this codebase.
if sys.version_info < (3, 9):
    sys.exit(
        f"CineSort requires Python 3.9 or later.\n"
        f"Running under Python {sys.version}.\n"
        f"Please install Python 3.9+ or rebuild the application venv."
    )

import logging
import os
import re
import time
import asyncio
from contextlib import contextmanager

import httpx
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field as PydanticField, field_validator, model_validator

from app import __version__
from app.core.detector import (
    detect, MediaType, is_video_file, is_subtitle_file, is_sample_or_extra,
    VIDEO_EXTENSIONS, SUBTITLE_EXTENSIONS, AUDIO_EXTENSIONS,
    extract_subtitle_lang_tag, normalize_subtitle_tag,
)
from app.core.matcher import (
    cascade_breakdown, name_similarity, normalize, METRIC_LABELS,
)
from app.core.formatter import (
    apply_template, build_new_path, EmptyName, MAX_NAME_BYTES,
    TEMPLATES, TOKENS, sanitize_filename,
    truncate_component, unknown_tokens,
)
from app.core.renamer import (commit_to, describe_path, execute_rename,
                              RenameAction, RenameResult)
from app.core.history import (history, HistoryEntry, _identity_matches,
                              _prune_empty_dirs, _common_ancestor)
from app.core.jobs import (Busy, FileLock, LIBRARY_LOCK_TIMEOUT,
                            SHUTDOWN_DRAIN_SECONDS, jobs)
from app.core.scope import browse_roots, OutsideRoots, require_pair
from app.core import scope
from app.core import planner
from app.core.journal import Journal
from app.core.auth import (
    TOKEN_HEADER, TOKEN_QUERY, check_request, instance_id, redact_token,
)
from app.core import config as user_config
from app.core.config import (load_config, save_config, read_config_status,
                             read_file_keys, config_file, snapshot_environment,
                             validate_updates)
from app.core.watches import load_watches, save_watches
from app.core.prefs import load_prefs, save_prefs, PrefsConflict, MAX_CUSTOM_PRESETS
from app.core import sessions as review_sessions
from app.core import plan_io
from app.core import profiles as org_profiles
from app.core import media_probe
from app.core import capacity
from app.core import checksums
from app.core import episode_orders
from app.core import episode_orders
from app.core import inventory as library_inventory
from app.core.aliases import (
    context_key, forget_alias, load_aliases, lookup_alias, save_alias,
)
from app.core.sidecar import write_sidecars_for
from app.api.tmdb import TMDbClient
from app.api.tvmaze import TVMazeClient
from app.api.omdb import OMDbClient
from app.api.musicbrainz import MusicBrainzClient, MBRelease, MBTrack
from app.api.fingerprint import AcoustIDClient
from app.core import fingerprint as audio_fingerprint
from app.api import retry
from app.api.retry import with_retry
from app.core.cache import cached, provider_cache
from datetime import datetime, timedelta
import csv
import io
import json
import shutil
import uuid

# ── Load user config (deb/AppImage: ~/.config/cinesort/keys.env) ─────────────
# Must happen BEFORE API clients are instantiated so os.environ is populated.
# Docker users: their env vars are already set; load_config() won't overwrite them.
#
# Snapshot which tuning knobs the ENVIRONMENT supplied, before load_config()
# fills the rest in from keys.env. After that call the two are indistinguishable
# — os.environ holds both — and the difference matters: an env var wins again on
# every restart, so a Settings edit to one is saved but never takes effect. The
# UI needs to say that rather than present a field that silently does nothing.
# config.snapshot_environment() records this for EVERY managed key, because
# the write path needs it too: an environment-supplied value wins, so a save
# must not pretend to change the running process (see config.save_config).
_ENV_SUPPLIED_ALL = snapshot_environment()
_ENV_SUPPLIED_TUNING = frozenset(
    name for name in ("CINESORT_LOW_CONFIDENCE", "CINESORT_REVIEW_CONFIDENCE",
                      "CINESORT_WATCH_INTERVAL", "CINESORT_CACHE_TTL")
    if name in _ENV_SUPPLIED_ALL
)

load_config()


app = FastAPI(title="CineSort", version=__version__)


@app.middleware("http")
async def enforce_trust_boundary(request: Request, call_next):
    """Refuse cross-site and unauthenticated requests before they reach a route.

    Middleware rather than a dependency on each route: every endpoint here is
    an authority over the user's files, and a boundary that has to be
    remembered per route is one an added endpoint can be left out of. The
    policy itself lives in app/core/auth.py.
    """
    refusal = check_request(
        path=request.url.path,
        host=request.headers.get("host", ""),
        origin=request.headers.get("origin"),
        sec_fetch_site=request.headers.get("sec-fetch-site"),
        authorization=request.headers.get("authorization"),
        token_header=request.headers.get(TOKEN_HEADER),
        token_param=request.query_params.get(TOKEN_QUERY),
        client_host=request.client.host if request.client else None,
    )
    if refusal is not None:
        status_code, detail = refusal
        return JSONResponse({"detail": detail}, status_code=status_code)
    return await call_next(request)


# One ceiling for every list a batch carries, and the same number the library
# inventory walks to, so nothing CineSort produces is refused by another part
# of CineSort. Five times the 10,000 files the README measures as comfortable.
# Before this, four request lists were unbounded: a 3 MB match body bought
# 3.9 s of detection inside a validator, ON the event loop and BEFORE job
# admission, and stalled every other request — /api/health went from 8 ms to
# 3.4 s under one such request.
MAX_BATCH_FILES = library_inventory.MAX_FILES
# The largest legitimate item: a full scan entry measures ~570 bytes and a
# plan row carries one plus its match metadata. Derived, so the body limit and
# the list limit cannot disagree about what a full batch is.
MAX_ITEM_BYTES = 2048
MAX_REQUEST_BYTES = MAX_BATCH_FILES * MAX_ITEM_BYTES
REQUEST_TOO_LARGE = 413
BYTES_PER_MEGABYTE = 1024 * 1024


class LimitRequestBody:
    """Refuse a request body larger than `max_bytes`, before it is buffered.

    Nothing bounded a body before: uvicorn streams whatever arrives and the
    app parsed it whole. A declared Content-Length over the limit is refused
    without reading a byte; a chunked body is counted as it arrives and
    refused the moment it crosses the limit. Raised as an HTTPException from
    inside the read, because FastAPI turns any OTHER exception during body
    parsing into a 400 that would hide what actually happened.
    """
    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if _declared_length(scope) > self.max_bytes:
            await JSONResponse(_too_large(self.max_bytes),
                               status_code=REQUEST_TOO_LARGE)(scope, receive, send)
            return

        received = 0

        async def counted_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise HTTPException(status_code=REQUEST_TOO_LARGE,
                                        detail=_too_large(self.max_bytes)["detail"])
            return message

        await self.app(scope, counted_receive, send)


def _declared_length(scope) -> int:
    """The Content-Length a request declared, or 0 when it declared none."""
    for name, value in scope.get("headers") or []:
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return 0
    return 0


def _too_large(max_bytes: int) -> dict:
    return {"detail": f"The request is larger than CineSort accepts "
                      f"({max_bytes // BYTES_PER_MEGABYTE} MB). Send fewer files at once — "
                      f"a batch holds at most {MAX_BATCH_FILES:,}."}


app.add_middleware(LimitRequestBody, max_bytes=MAX_REQUEST_BYTES)


class RedactTokenFromAccessLog(logging.Filter):
    """Keep the API token out of every access-log line.

    Uvicorn writes each request target verbatim, query string included, and
    `?token=` is a supported carrier. Every string argument is redacted
    rather than one position, so a change in uvicorn's record layout cannot
    quietly turn this off.
    """
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(redact_token(argument) if isinstance(argument, str)
                                else argument for argument in record.args)
        return True


ACCESS_LOGGER = "uvicorn.access"
logging.getLogger(ACCESS_LOGGER).addFilter(RedactTokenFromAccessLog())


class NoCacheStaticFiles(StaticFiles):
    """StaticFiles that forces the browser to revalidate every asset.

    Without this, after a `docker build`/upgrade the browser keeps serving the
    previously-cached app.js / style.css, so users run stale code (e.g. an old
    Browse dialog) and think the new build "didn't change anything". `no-cache`
    still allows efficient 304s via ETag/Last-Modified — it just forbids using a
    cached copy without checking with the server first.
    """
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


# Serve static files
STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", NoCacheStaticFiles(directory=str(STATIC_DIR)), name="static")

# API clients (shared instances)
# TMDbClient will read TMDB_API_KEY from environment if set, otherwise uses default
tmdb = TMDbClient()
tvmaze = TVMazeClient()
omdb = OMDbClient()   # reads OMDB_API_KEY env var; disabled (returns []) if not set
mb = MusicBrainzClient()   # keyless; throttled to 1 req/s per MusicBrainz terms
# Disabled until a user adds their own ACOUSTID_API_KEY. With none, nothing
# in this process ever contacts AcoustID.
acoustid = AcoustIDClient()

# Live progress snapshot for the current /api/match run, polled by the UI via
# GET /api/match-progress. A single module-level dict is deliberate: the UI
# serializes matches (the Match button is disabled while one runs), so at most
# one match is in flight per instance and no locking is needed.
match_progress = {"active": False, "current": 0, "total": 0, "group": "", "files": 0,
                  "started": 0.0, "cancel_requested": False}

# How many season fetches may be in flight at once. TMDb's guidance is roughly
# 50 requests/second and the retry policy already backs off, so 6 is
# comfortably conservative — the point is to stop paying 39 serial round trips
# for a long-running show, not to saturate the API. Measured on a 39-season
# show: 4.38 s serial.
SEASON_FETCH_CONCURRENCY = 6

# Same pattern for the current /api/rename run (GET /api/rename-progress).
# The Rename button is disabled while a run is in flight, so a single
# snapshot is enough here too. Written from the rename worker thread — safe
# without a lock because each field assignment is GIL-atomic and readers
# only render a transient status line.
rename_progress = {"active": False, "current": 0, "total": 0, "file": ""}

# Third copy of the pattern, for the current scan (GET /api/scan-progress).
# A NAS/SMB walk takes minutes (see scan_directory) and used to look frozen.
# Totals are unknowable up front, so this counts upward: filesystem entries
# seen and media files found. Counters only — no paths — so a network-exposed
# Docker instance leaks nothing through the unauthenticated snapshot. The
# Scan button is disabled while a scan runs (same serialization argument as
# above); worker-thread writes are GIL-atomic per field.
scan_progress = {"active": False, "seen": 0, "media": 0, "skipped": 0, "cancel_requested": False}


# Content-Security-Policy for the app document.
#
# What it stops: loading script or styles from anywhere but this origin,
# <object>/<embed>, a rewritten <base>, being framed by another page, and a
# form posting anywhere else. Those close the exfiltration and clickjacking
# routes an injected fragment would otherwise have.
#
# What it does NOT stop: 'unsafe-inline' for scripts is still required, because
# the UI binds behaviour through inline handler attributes (onclick="R.foo(3)")
# and the theme bootstrap in index.html runs inline. So this is not a backstop
# for DOM injection — escaping in static/escape.js is. Removing the inline
# handlers is what would let 'unsafe-inline' go, and that is a rewrite of the
# view layer rather than part of this fix.
#
# img-src allows https and data: because posters come from whatever host the
# metadata provider named; connect-src is self because every fetch the UI makes
# is to this backend.
CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' https: data:",
    "connect-src 'self'",
    "font-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
))

DOCUMENT_HEADERS = {
    # no-cache so the HTML (which references the asset URLs) is always revalidated.
    "Cache-Control": "no-cache",
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    # The filenames in this page are not content to sniff a type from.
    "X-Content-Type-Options": "nosniff",
    # Belt to frame-ancestors' braces, for anything that predates CSP.
    "X-Frame-Options": "DENY",
    # A poster URL or a release link must not carry the local path of this
    # instance to another host.
    "Referrer-Policy": "no-referrer",
}


@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"), headers=DOCUMENT_HEADERS)


@app.get("/CineSort.png")
async def logo():
    """Serve the app logo."""
    logo_path = Path(__file__).parent / "CineSort.png"
    return FileResponse(str(logo_path))


# ─── Models ────────────────────────────────────────────────────────────

class ScanRequest(BaseModel):
    path: str
    recursive: bool = True
    # Release samples and Extras/Featurettes folders are skipped by default:
    # a sample matches the SAME record as its feature and collides with it.
    include_extras: bool = False

    @field_validator("path")
    @classmethod
    def validate_path(cls, v: str) -> str:
        p = Path(v).expanduser().resolve()
        if not p.exists():
            raise ValueError(f"Path does not exist: {v}")
        # No-op unless CINESORT_SCOPE_TO_BROWSE_ROOTS=1 (see app/core/scope.py).
        scope.require(p, "Scanning")
        return str(p)


class BatchScanRequest(BaseModel):
    # Resolved and checked in scan_batch, after admission and in a worker
    # thread — not here. A validator runs on the event loop before the job
    # gate, and resolving tens of thousands of paths on a slow share there
    # stalled every request.
    paths: list[str] = PydanticField(min_length=1, max_length=MAX_BATCH_FILES)
    recursive: bool = True   # applies to directory entries in `paths`
    include_extras: bool = False   # see ScanRequest


def _validated_scan_paths(paths: list[str]) -> list[str]:
    """The batch's paths, resolved, existing and in scope. Blocking."""
    out = []
    for p in paths:
        resolved = Path(p).expanduser().resolve()
        if resolved.exists():
            # Rejected LOUDLY rather than skipped: silently dropping half a
            # multi-folder selection looks like the app lost the files.
            # (No-op unless scoping is enabled.)
            scope.require(resolved, "Scanning")
            out.append(str(resolved))
    if not out:
        raise ValueError("No valid paths provided")
    return out


class MatchRequest(BaseModel):
    files: list[dict] = PydanticField(max_length=MAX_BATCH_FILES)
    datasource: str = "tmdb"  # "tmdb" | "tvmaze" | "omdb"
    template: Optional[str] = None
    # The group a selected_* pick answers for — the `group_key` a selection
    # prompt carried. When set, the pick applies to that group ONLY, and any
    # other files in the request are matched as if there were no pick. Unset,
    # it applies to every file in the request, which is what the CLI's
    # --show-id/--movie-id mean ("these files are this title").
    selected_group: Optional[str] = None
    selected_show_id: Optional[int] = None  # User-selected show ID (bypasses search)
    selected_show_name: Optional[str] = None  # User-selected show name
    # Which provider that id belongs to, when it is not this request's own
    # datasource. A TV search can fall back to the OTHER source, and its
    # candidates' ids are only meaningful there — so the ambiguity used to be
    # thrown away rather than offered, because answering it would have fetched
    # the id from the wrong provider. The selection prompt carries `source`
    # and the answer carries it back.
    selected_show_source: Optional[str] = None  # "tmdb" | "tvmaze"
    # Movie twin of selected_show_id (str: TMDb ids are ints, OMDb's are
    # "tt…"). When set, the movie branch fetches that exact record instead of
    # searching — the movie disambiguation dialog and the manual
    # Search-metadata pick both re-request through this.
    selected_movie_id: Optional[str] = None
    selected_movie_source: Optional[str] = None  # "tmdb" | "omdb"
    # Music twin of the two above: the exact MusicBrainz recording the user
    # picked — from the acoustic-identification review (FEAT-011), where
    # AcoustID answers with recording ids. Applied to `selected_group`'s
    # files, or to every file in the request when no group is named.
    selected_recording_id: Optional[str] = None
    # Optional destination base: template paths materialize under this folder
    # instead of next to the source ("sort Downloads into the library").
    # None/empty = today's in-place behavior.
    output_dir: Optional[str] = None

    @field_validator("files")
    @classmethod
    def every_entry_names_a_path(cls, files: list[dict]) -> list[dict]:
        """Refuse what cannot be completed, while refusing is free.

        Only the shape is checked here. Filling in the fields the scanner
        would have produced (_complete_file_entries) runs detection on every
        path-only entry, which is real CPU — so it happens in
        _match_files_impl, after the job gate and off the event loop. Done
        here, a 3 MB body of bare paths stalled the whole server for seconds
        before admission could refuse it.
        """
        for index, entry in enumerate(files, start=1):
            if not isinstance(entry, dict):
                raise ValueError(f"file {index}: expected an object, got "
                                 f"{type(entry).__name__}")
            if not str(entry.get("path") or "").strip():
                raise ValueError(f"file {index}: needs a path")
        return files

    @field_validator("datasource")
    @classmethod
    def validate_datasource(cls, v: str) -> str:
        allowed = {"tmdb", "tvmaze", "omdb", "musicbrainz"}
        if v not in allowed:
            raise ValueError(f"datasource must be one of: {allowed}")
        return v

    @field_validator("selected_movie_source")
    @classmethod
    def validate_movie_source(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in {"tmdb", "omdb"}:
            raise ValueError("selected_movie_source must be 'tmdb' or 'omdb'")
        return v

    @field_validator("output_dir")
    @classmethod
    def validate_output_dir(cls, v: Optional[str]) -> Optional[str]:
        # Usability check, NOT a security boundary: /api/rename already
        # accepts arbitrary absolute destinations — the real boundary is the
        # process user's filesystem permissions (PUID/PGID + mounted volumes
        # in Docker), unchanged by this field.
        if v is None or not v.strip():
            return None
        p = Path(v).expanduser().resolve()
        if not p.exists():
            raise ValueError(f"Destination does not exist: {v}")
        if not p.is_dir():
            raise ValueError(f"Destination is not a folder: {v}")
        scope.require(p, "The destination folder")
        return str(p)


class RenameOperation(BaseModel):
    """One file to rename, validated before anything is touched.

    This was `dict`, and the worker read the keys it needed inside its
    mutating loop: a batch whose tenth item was malformed moved the first nine
    files and then raised, losing the record of all nine. Typing the item
    means FastAPI rejects the whole request with a 422 before the endpoint
    body runs — the only point at which refusing is free.
    """
    original: str = PydanticField(min_length=1)
    new_path: str = PydanticField(min_length=1)
    # Quality upgrade: park whatever is at the destination instead of refusing.
    replace_existing: bool = False
    # The match's own reasoning, kept for the history row and for sidecars.
    # Shapes vary by provider and by media type, so this stays a dict — it is
    # bounded on the way into history by _history_metadata.
    metadata: Optional[dict] = None
    template: Optional[str] = None
    confidence: Optional[float] = None
    datasource: Optional[str] = None
    # What the name was rendered from (_naming_snapshot). Carried so history
    # can reproduce this exact name later; shaped by this app, bounded again
    # on the way in.
    naming: Optional[dict] = None
    is_subtitle: bool = False


class RenameRequest(BaseModel):
    """One rename batch.

    Every operation is a RenameOperation, so an item missing a path can no
    longer reach the filesystem. When `write_sidecars` is set an operation may
    also carry "metadata" (the match result's metadata dict — title/show, ids,
    overview, poster URL) and "is_subtitle"; both are optional and an
    operation missing them is simply renamed without sidecars.
    """
    operations: list[RenameOperation] = PydanticField(max_length=MAX_BATCH_FILES)
    action: str = "test"
    # Kodi/Jellyfin .nfo + poster beside each renamed file. Off by default:
    # it writes extra files into the user's library and fetches poster art.
    write_sidecars: bool = False

    @field_validator("action")
    @classmethod
    def validate_action(cls, v: str) -> str:
        valid = {a.value for a in RenameAction}
        if v not in valid:
            raise ValueError(f"Invalid action: {v}. Must be one of: {valid}")
        return v


class SettingsRequest(BaseModel):
    """Keys sent by the Settings modal. Empty string = keep current key
    unchanged (blank = keep); a non-empty value replaces it. Removal is
    explicit via clear_tmdb/clear_omdb — never via a blank field, so a key can
    never be wiped by accident. (For the language field, empty = clear back to
    TMDb's default English.)"""
    tmdb_key: str = ""
    omdb_key: str = ""
    tmdb_language: str = ""
    clear_tmdb: bool = False   # explicit "Remove key" from the Settings UI
    clear_omdb: bool = False

    # Runtime tuning. None = leave unchanged, so a Settings save that only
    # touches an API key cannot silently rewrite a threshold.
    low_confidence: Optional[float] = None
    review_confidence: Optional[float] = None
    watch_interval: Optional[int] = None
    cache_ttl: Optional[int] = None
    # Desktop only: keep the backend (and its watch loop) alive when the window
    # is closed. Stored server-side so the Electron shell and the page agree on
    # one value, the same way every other preference works.
    keep_in_tray: Optional[bool] = None

    @field_validator("low_confidence", "review_confidence")
    @classmethod
    def validate_threshold(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and not 0.0 <= v <= 1.0:
            raise ValueError("Confidence thresholds must be between 0 and 1.")
        return v

    @field_validator("watch_interval")
    @classmethod
    def validate_interval(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 10:
            raise ValueError("Watch interval must be at least 10 seconds.")
        return v

    @field_validator("cache_ttl")
    @classmethod
    def validate_ttl(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v < 0:
            raise ValueError("Cache TTL cannot be negative.")
        return v

    @model_validator(mode="after")
    def validate_threshold_order(self):
        """Low must stay below review. Inverted, the UI would mark every match
        both "weak" and "auto-renameable" — the gate would read as broken
        rather than misconfigured."""
        low = self.low_confidence
        review = self.review_confidence
        if low is not None and review is not None and low >= review:
            raise ValueError(
                "The low-confidence threshold must be below the review threshold.")
        return self

    @field_validator("tmdb_key", "omdb_key")
    @classmethod
    def validate_key(cls, v: str) -> str:
        import re
        if v == "":
            return v   # empty = "don't change this key"
        if not re.fullmatch(r'[\x21-\x7E]{8,256}', v):
            raise ValueError("API key must be 8-256 printable ASCII characters with no spaces.")
        return v

    @field_validator("tmdb_language")
    @classmethod
    def validate_language(cls, v: str) -> str:
        v = v.strip()
        if v == "":
            return v   # empty = TMDb default (English)
        import re
        if not re.fullmatch(r"[a-z]{2}(-[A-Z]{2})?", v):
            raise ValueError("Language must be an ISO code like 'de' or 'de-DE' (empty = default English).")
        return v


# ─── Scan Endpoint ─────────────────────────────────────────────────────

def _file_entry(p: Path) -> dict:
    """Detection payload for one media file (shared by both scan endpoints)."""
    det = detect(p)
    try:
        size = p.stat().st_size
    except OSError:
        # A file deleted between the walk and here, or a match request about
        # a path that is not on this host (an imported plan). The detection
        # is all name-derived, so the entry is still complete without it.
        size = None
    return {
        "path": str(p),
        "filename": p.name,
        "size": size,
        "media_type": det.media_type.value,
        "clean_name": det.clean_name,
        "season": det.episode_info.season if det.episode_info else None,
        "episode": det.episode_info.episode if det.episode_info else None,
        "episode_end": det.episode_info.episode_end if det.episode_info else None,
        "absolute": det.episode_info.absolute if det.episode_info else None,
        "date": det.episode_info.date if det.episode_info else None,
        "special": det.episode_info.special if det.episode_info else False,
        "year": det.year,
        "group": det.group,
        "source": det.source,
        "video_format": det.video_format,
        "codec": det.codec,
        "audio": det.audio,
        "edition": det.edition,
        "part": det.part,
        # Music-only fields (None for video/subtitles). `artist`/`album`/
        # `track`/`title` are the CHOSEN values; the two evidence sources
        # behind them travel with them so the UI can show both and the user
        # can see when the file and its folders disagree.
        "artist": det.artist,
        "album": det.album,
        "track": det.track,
        "title": det.title,
        "tags": det.tags or None,
        "filename_evidence": det.filename_evidence or None,
        "tag_conflicts": det.tag_conflicts or None,
    }


def _complete_file_entries(files: list[dict]) -> list[dict]:
    """Fill in whatever a caller did not send. Blocking — call in a worker.

    The pipeline reads the fields /api/scan produces — `filename`,
    `clean_name`, `media_type`, the episode numbers. A hand-made request
    carrying only a path (the CLI, a script, an imported plan) reached
    `f["filename"]` deep inside the matcher and failed the WHOLE request with
    `KeyError: 'filename'` → HTTP 500, so one partial entry lost the answer
    for every other file in it. Completing the entry once, here, beats
    guarding thirty read sites: the detection is the same call the scanner
    makes.
    """
    completed = []
    for entry in files:
        if entry.get("filename") and entry.get("clean_name") is not None:
            completed.append(entry)       # a full scan entry
            continue
        detected = _file_entry(Path(str(entry["path"]).strip()))
        # Whatever the caller DID send wins: a corrected season or a shifted
        # episode number is a decision, not a gap to fill.
        detected.update({key: value for key, value in entry.items()
                         if value is not None})
        completed.append(detected)
    return completed


def _json_body(content) -> JSONResponse:
    """`content` as a response, by the C encoder when it is plain data.
    Blocking — call in a worker."""
    try:
        return JSONResponse(content)
    except TypeError:
        return JSONResponse(jsonable_encoder(content))


async def _batch_response(content) -> JSONResponse:
    """A batch-sized answer, encoded in a worker.

    FastAPI encodes a dict an async endpoint returns ON the event loop, with
    jsonable_encoder, which is pure Python: measured, 650 ms for a 50,000-row
    match answer plus 123 ms to render it — during which nothing else was
    served, and which left /api/health at 0.8 s under a maximum batch after
    the request side was already fixed. Plain data, the normal case, goes
    through the C encoder instead; anything else falls back to FastAPI's
    encoder, so what a client receives does not change.
    """
    return await asyncio.to_thread(_json_body, content)


# Entries completed per worker hand-off (~40 ms of detection each). One
# to_thread call over a whole 50,000-entry batch was correct but not enough:
# detection is pure-Python CPU, so the worker held the GIL and starved the
# event loop anyway — /api/health still took 1.3 s under a maximum batch.
# Returning to the loop between chunks gives every other request a turn.
COMPLETION_CHUNK = 500


async def _complete_in_chunks(files: list[dict]) -> list[dict]:
    completed = []
    for start in range(0, len(files), COMPLETION_CHUNK):
        chunk = files[start:start + COMPLETION_CHUNK]
        completed.extend(await asyncio.to_thread(_complete_file_entries, chunk))
    return completed


# Natural (human numeric) sort for scan listings: "E2" before "E10",
# "Season 2/" before "Season 10/". Keyed on the FULL path — not just the
# filename — so recursive scans keep files grouped by directory exactly like
# the plain sorted() they replace. Splitting on the digit capture group keeps
# int/str positions parity-aligned between any two keys, so mixed-type
# comparisons can never occur.
_NAT_RE = re.compile(r"(\d+)")


def _natural_key(p: Path):
    return [int(t) if t.isdigit() else t.lower() for t in _NAT_RE.split(str(p))]


@contextmanager
def _claim(kind: str, progress: dict):
    """Hold the instance for one job, or answer 409.

    Disabling a button in one client cannot serialize four entry points, so
    admission is decided here. A refusal is immediate and says what is
    running: the caller still has its plan and can ask again, which beats a
    request that hangs for the length of someone else's batch.
    """
    try:
        with jobs.claimed(kind, progress) as job:
            yield job
    except Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc))


class ScanCancelled(Exception):
    """Raised out of a filesystem walk the user asked to stop.

    A partial listing is discarded rather than returned: half a folder
    presented as the whole folder is worse than no answer, because the next
    thing the user does is press Match on it.
    """


def _scan_dir_sync(path: str, recursive: bool, progress: dict = None,
                   include_extras: bool = False) -> dict:
    # `progress` lets the watch-folder loop count into a PRIVATE dict so a
    # background scan never perturbs the interactive snapshot/ticker.
    prog = scan_progress if progress is None else progress
    prog.setdefault("skipped", 0)   # private dicts predate this counter
    base = Path(path)
    media_exts = VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS | AUDIO_EXTENSIONS

    # Explicit walk (not a one-shot sorted(rglob)) so scan_progress can count
    # while the slow part runs. Filtering DURING the walk and sorting only the
    # media files afterwards yields the identical order to the old
    # sort-then-filter (restricting a total order commutes with filtering)
    # while sorting a much smaller list.
    if base.is_file():
        # A file the user named explicitly is never filtered — asking for
        # sample.mkv by name is a clear instruction.
        prog["seen"] += 1
        media = [base] if base.suffix.lower() in media_exts else []
        # Named explicitly, but still subject to the deployment's policy: the
        # name may be an in-root link to a file outside the roots.
        media = [p for p in media if scope.permits(p)]
        prog["media"] += len(media)
    else:
        media: list[Path] = []
        for p in (base.rglob("*") if recursive else base.iterdir()):
            # A recursive walk over a NAS share takes minutes (see
            # scan_directory) — checked per entry so a wrong root is one click
            # to escape, not a wait.
            if prog.get("cancel_requested"):
                raise ScanCancelled()
            prog["seen"] += 1
            if not (p.is_file() and p.suffix.lower() in media_exts):
                continue
            if not include_extras and is_sample_or_extra(p, base):
                prog["skipped"] += 1
                continue
            # The root the user named was checked; its CHILDREN were not, and
            # a symlink inside an allowed folder can point anywhere. Counted
            # as skipped rather than refusing the whole walk: one stray link
            # must not cost the user the rest of the folder.
            if not scope.permits(p):
                prog["skipped"] += 1
                continue
            media.append(p)
            prog["media"] += 1
        media.sort(key=_natural_key)

    files = []
    for p in media:
        if prog.get("cancel_requested"):
            raise ScanCancelled()
        files.append(_file_entry(p))
    return {"count": len(files), "files": files, "skipped": prog["skipped"]}


def _scan_batch_sync(path_list: list[str], recursive: bool,
                     include_extras: bool = False) -> dict:
    media_exts = VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS | AUDIO_EXTENSIONS
    scan_progress.setdefault("skipped", 0)
    files = []
    # Overlapping inputs (a folder AND a file inside it, via multi-drop or the
    # native picker) must not list the same real file twice — a duplicate row
    # renames against itself as a bogus duplicate_destination conflict. Keyed
    # on resolve() so symlinked routes to one file also collapse; first
    # occurrence wins, preserving natural-sort order within each input.
    seen: set[str] = set()
    for path_str in path_list:
        p = Path(path_str)
        if p.is_dir():
            # Counting walk (see _scan_dir_sync): filter during the walk,
            # natural-sort only the media files — identical output order.
            targets = []
            for t in (p.rglob("*") if recursive else p.iterdir()):
                if scan_progress.get("cancel_requested"):
                    raise ScanCancelled()
                scan_progress["seen"] += 1
                if not (t.is_file() and t.suffix.lower() in media_exts):
                    continue
                if not include_extras and is_sample_or_extra(t, p):
                    scan_progress["skipped"] += 1
                    continue
                targets.append(t)
            targets.sort(key=_natural_key)
        else:
            # Explicitly named file — see _scan_dir_sync.
            scan_progress["seen"] += 1
            targets = [p]
        for t in targets:
            if scan_progress.get("cancel_requested"):
                raise ScanCancelled()
            if not (t.is_file() and t.suffix.lower() in media_exts):
                continue
            rp = str(t.resolve())
            if rp in seen:
                continue
            seen.add(rp)
            # Same per-file policy as the recursive walk: rp is already the
            # real location, so this is where a link out of the roots shows up.
            if not scope.permits(rp):
                scan_progress["skipped"] += 1
                continue
            # Post-dedupe count = the rows the user will actually get.
            scan_progress["media"] += 1
            files.append(_file_entry(t))
    return {"count": len(files), "files": files, "skipped": scan_progress["skipped"]}


@app.post("/api/scan")
async def scan_directory(req: ScanRequest):
    """Scan a directory for media files and auto-detect metadata.

    The filesystem walk runs in a worker thread: on slow storage (NAS/SMB) a
    large recursive walk takes minutes, and doing it on the event loop froze
    the entire app — every request, for every user — until it finished.
    """
    # Same wrapper shape as match_files: reset-then-finally so the UI ticker
    # can never keep showing a dead run, even when the walk raises. The claim
    # is what makes that snapshot belong to one run: two scans used to share
    # it, and each client's ticker showed the other's numbers.
    with _claim("scan", scan_progress):
        scan_progress.update(active=True, seen=0, media=0, skipped=0,
                             cancel_requested=False)
        try:
            found = await asyncio.to_thread(_scan_dir_sync, req.path, req.recursive,
                                            None, req.include_extras)
            return await _batch_response(found)
        except ScanCancelled:
            return {"count": 0, "files": [], "skipped": 0, "cancelled": True}
        finally:
            scan_progress["active"] = False


@app.post("/api/scan-batch")
async def scan_batch(req: BatchScanRequest):
    """Scan a list of file/folder paths for media files.

    Runs off the event loop (see scan_directory) and honors `recursive` for
    directory entries — previously it always crawled the full tree, ignoring
    the UI's "Include subfolders" toggle.
    """
    with _claim("scan", scan_progress):
        try:
            paths = await asyncio.to_thread(_validated_scan_paths, req.paths)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        scan_progress.update(active=True, seen=0, media=0, skipped=0,
                             cancel_requested=False)
        try:
            found = await asyncio.to_thread(_scan_batch_sync, paths, req.recursive,
                                            req.include_extras)
            return await _batch_response(found)
        except ScanCancelled:
            return {"count": 0, "files": [], "skipped": 0, "cancelled": True}
        finally:
            scan_progress["active"] = False


# ─── Browse Endpoint ───────────────────────────────────────────────────

# ── Optional path scoping (deployment layer) ──────────────────────────────────
# CINESORT_SCOPE_TO_BROWSE_ROOTS=1 confines everything that touches a file to
# the same allow-list /api/browse honors. The policy itself is in
# app/core/scope.py, because it has to be asked at the filesystem primitives —
# a check that only the HTTP request models performed was one the watcher, the
# CLI and undo never reached.
#
# Off by default. A token decides WHO may call the API (app/core/auth.py);
# this decides HOW MUCH, for the deployment that publishes its port to a
# network. On desktop the boundary is the OS user's own permissions, and the
# native picker reaches $HOME by design.
#
# This is configuration, not app logic: the same code runs on every build
# target and simply reads a different environment.


# One directory listing is one answer, so it is bounded: a share with tens of
# thousands of entries would otherwise hand the browser a multi-megabyte list
# nobody scrolls through. The count and the limit travel with the answer, so
# the dialog can say the listing is partial instead of presenting the first
# slice as the whole folder.
BROWSE_ENTRY_LIMIT = 2000


def _browse_entries(directory: Path, limit: int) -> tuple[list[dict], int]:
    """(entries, total children) for `directory`. Blocking — call in a worker.

    os.scandir rather than iterdir: it carries the directory read's own type
    information, so ordering directories first costs no extra stat, and only
    the entries that survive the limit are stat'ed for size and mtime. The
    previous listing stat'ed every entry twice — once in the sort key, once in
    the loop — on the event loop thread.

    A child that vanishes or cannot be read is skipped, never raised: a folder
    being written while it is browsed is normal, and one stray entry must not
    cost the user the listing.
    """
    rows: list[tuple[bool, str, os.DirEntry]] = []
    with os.scandir(directory) as scan:
        for entry in scan:
            try:
                rows.append((not entry.is_dir(), entry.name.lower(), entry))
            except OSError:
                continue
    rows.sort(key=lambda row: row[:2])

    items = []
    for is_file, _, entry in rows[:limit]:
        try:
            info = entry.stat()
        except OSError:
            continue
        items.append({
            "name": entry.name,
            "path": str(directory / entry.name),
            "type": "file" if is_file else "directory",
            "size": info.st_size if is_file else None,
            "modified": info.st_mtime,
        })
    return items, len(rows)


@app.get("/api/browse-roots")
async def get_browse_roots():
    """Return the browsable roots (quick-access shortcuts) and the default
    starting path for the HTML browser, plus the set of media extensions so the
    front-end can offer a 'media only' filter. Keeps the UI from hardcoding
    paths the backend would reject."""
    roots = browse_roots()
    shortcuts = [
        {"name": r.name or str(r), "path": str(r)}
        for r in roots if r.exists()
    ]
    # An EMPTY root list is a real answer now, not an impossible one: the
    # roots are what is mounted, and nothing has to be. It used to be
    # impossible — the conventional parents were always roots — so both
    # browse endpoints indexed roots[0] unconditionally and a host with no
    # mounted library answered 500 instead of "there is nothing to browse".
    default_path = shortcuts[0]["path"] if shortcuts else ""
    return {
        "default_path": default_path,
        "shortcuts": shortcuts,
        # Said once, here, so the browser can explain itself rather than open
        # on nothing: this is the one state where it has no starting point.
        "note": ("" if shortcuts else
                 "No media library is mounted. Mount one under /mnt or /media "
                 "(e.g. /mnt/disk1/media), or set CINESORT_BROWSE_ROOTS to the "
                 "folders CineSort may browse."),
        # Audio belongs here: the scanner accepts it (see _scan_dir_sync) and
        # matches it through MusicBrainz, so leaving it out of the contract
        # made "Media only" hide files the very next click would have taken.
        "media_extensions": sorted(VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS | AUDIO_EXTENSIONS),
    }


@app.get("/api/browse")
async def browse_directory(path: str = Query("")):
    """Browse directories on the server. Returns list of subdirectories and files."""
    try:
        # Resolved, because `p` below is: see scope.resolved_roots.
        roots = scope.resolved_roots()
        if not roots:
            # Nothing mounted and nothing configured. Answering "not found"
            # with the reason beats a 500, and beats inventing a root.
            raise HTTPException(
                status_code=404,
                detail="No media library is mounted. Mount one under /mnt or "
                       "/media (e.g. /mnt/disk1/media), or set "
                       "CINESORT_BROWSE_ROOTS to the folders CineSort may browse.")
        default_root = next((r for r in roots if r.exists()), roots[0])

        # resolve() also collapses symlinks, so a symlink pointing outside the
        # allowed roots resolves to its real target and is rejected below.
        p = Path(path).resolve() if path else default_root

        # Security: only allow browsing within the configured roots
        if not scope.within_roots(p, roots):
            p = default_root

        if not p.exists():
            raise HTTPException(status_code=404, detail=f"Path does not exist: {path}")

        if not p.is_dir():
            raise HTTPException(status_code=400, detail=f"Path is not a directory: {path}")

        items = []

        # Add parent directory link — unless p is itself a root (don't escape upward)
        is_root = any(p == r for r in roots)
        if not is_root and scope.within_roots(p.parent, roots):
            items.append({
                "name": "..",
                "path": str(p.parent),
                "type": "parent",
                "size": None,
            })

        # In a worker thread: a listing on network storage takes as long as
        # the share does, and progress, health and an in-flight match all
        # share this event loop. Forward scanning already works this way.
        try:
            children, total = await asyncio.to_thread(_browse_entries, p, BROWSE_ENTRY_LIMIT)
        except PermissionError:
            raise HTTPException(status_code=403, detail=f"Permission denied: {path}")
        items.extend(children)

        return {
            "path": str(p),
            "items": items,
            "total": total,
            "limit": BROWSE_ENTRY_LIMIT,
            "truncated": total > BROWSE_ENTRY_LIMIT,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─── Search Endpoint ───────────────────────────────────────────────────

async def _tvmaze_by_imdb(imdb_id: str):
    """TVmaze's show for a tt-ID, or None.

    Network and provider failures are swallowed — this is a fallback. A
    MALFORMED id is not: that is the caller's mistake and deserves a 400
    rather than a silent "not found".
    """
    try:
        return await cached(("tvmaze", "lookup_imdb", imdb_id),
                            lambda: with_retry(lambda: tvmaze.lookup_by_imdb(imdb_id)))
    except ValueError:
        raise
    except Exception as exc:
        print(f"[WARN] TVmaze IMDb lookup failed for {imdb_id!r}: {_sanitize_error(exc)}",
              file=sys.stderr)
        return None


async def _imdb_lookup_without_omdb(imdb_id: str) -> Optional[dict]:
    """Resolve a tt-ID using whatever provider this deployment does have.

    TMDb first (it answers for films as well as shows), then TVmaze (keyless,
    series only). Returns a search-result entry, or None when neither knows it.
    """
    if tmdb.enabled:
        try:
            found = await tmdb.find_by_imdb_id(imdb_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            print(f"[WARN] TMDb /find failed for {imdb_id!r}: {_sanitize_error(exc)}",
                  file=sys.stderr)
            found = {}
        for key, kind in (("tv_results", "tv"), ("movie_results", "movie")):
            hits = found.get(key) or []
            if hits:
                hit = hits[0]
                date = hit.get("first_air_date") or hit.get("release_date") or ""
                return {
                    "id": imdb_id,
                    "title": hit.get("name") or hit.get("title") or "",
                    "year": int(date[:4]) if date[:4].isdigit() else None,
                    "overview": _short_overview(hit.get("overview")),
                    "poster": (f"https://image.tmdb.org/t/p/w154{hit['poster_path']}"
                               if hit.get("poster_path") else None),
                    "type": kind,
                    "datasource": "tmdb",
                    "tmdb_id": hit.get("id"),
                }

    try:
        show = await _tvmaze_by_imdb(imdb_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if show is None:
        return None
    return {
        "id": imdb_id,
        "title": show.name,
        "year": show.year,
        "overview": _short_overview(show.summary),
        "poster": show.image_url,
        "type": "tv",
        "datasource": "tvmaze",
        "tvmaze_id": show.id,
    }


@app.get("/api/search")
async def search_metadata(
    q: str = Query(..., min_length=1),
    type: str = Query("tv", pattern="^(tv|movie)$"),
    datasource: str = Query("tmdb", pattern="^(tmdb|tvmaze|omdb)$"),
    year: Optional[int] = None,
    # Plain None (not Query(None)): the Query sentinel is truthy when this
    # coroutine is called directly (tests, future CLI), which would wrongly
    # take the imdb_id branch. FastAPI treats both identically over HTTP;
    # format validation lives in omdb.get_by_imdb_id().
    imdb_id: Optional[str] = None,
):
    """Search for TV shows or movies by name — or by exact IMDb tt-ID.

    When `imdb_id` is provided it takes precedence over the text query and
    returns at most one exact OMDb result (the client validates the tt-ID
    format and raises ValueError on garbage → 400 here). A SERIES result is
    additionally translated to its TMDb id, because renaming episodes needs an
    episode list and OMDb has none — see the tv_results block below."""
    results = []

    if imdb_id:
        wanted = imdb_id.strip()
        if not omdb.enabled:
            # OMDb is the richest answer but not the only one: TVmaze resolves
            # a series tt-ID with no key at all, and TMDb resolves both with
            # the key the user already has. Refusing outright made the feature
            # unreachable for every deployment that simply has no OMDb key.
            entry = await _imdb_lookup_without_omdb(wanted)
            if entry is None:
                raise HTTPException(
                    status_code=404,
                    detail=("No TV show or film found for that IMDb ID. "
                            "Adding an OMDb key in Settings widens the search."),
                )
            return {"results": [entry]}
        try:
            r = await omdb.get_by_imdb_id(wanted)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if r:
            entry = {
                "id": r.imdb_id,
                "title": r.title,
                "year": r.year,
                "overview": r.overview[:200] if r.overview else "",
                "poster": r.poster_url,
                "type": r.media_type,
                "rating": r.imdb_rating,
                "datasource": "omdb",
            }
            # A series tt-ID is useless on its own: OMDb identifies the show
            # but serves no episode list, so nothing downstream can build
            # "Show - S01E01 - Title". TMDb's /find endpoint translates the
            # IMDb id into the TMDb id that the existing selected_show_id
            # match flow already knows how to use — no new match machinery.
            # `type` is normalized to "tv" so the client routes it down the
            # show flow rather than treating it as a movie.
            #
            # Best-effort: on any failure (no TMDb key, network, or a title
            # TMDb doesn't carry) the OMDb-only entry is still returned and
            # the UI explains why that one can't be renamed — a partial answer
            # beats a 500.
            if r.media_type == "series":
                if tmdb.enabled:
                    try:
                        found = (await tmdb.find_by_imdb_id(
                            wanted)).get("tv_results") or []
                        if found:
                            entry["type"] = "tv"
                            entry["tmdb_id"] = found[0]["id"]
                    except Exception as exc:
                        # Sanitized: TMDb errors embed the request URL, which
                        # carries ?api_key= — it must never reach a log users share.
                        print(f"[WARN] TMDb /find failed for {imdb_id!r}: "
                              f"{_sanitize_error(exc)}", file=sys.stderr)
                if "tmdb_id" not in entry:
                    # TVmaze is keyless, so it answers where TMDb could not.
                    # OMDb already validated the id to get here.
                    show = await _tvmaze_by_imdb(wanted)
                    if show is not None:
                        entry["type"] = "tv"
                        entry["tvmaze_id"] = show.id
            results.append(entry)
        return {"results": results}

    if datasource == "tmdb":
        if type == "tv":
            raw = await tmdb.search_tv(q, year)
        else:
            raw = await tmdb.search_movie(q, year)
        for r in raw[:10]:
            results.append({
                "id": r.id,
                "title": r.title,
                "year": r.year,
                "overview": r.overview[:200] if r.overview else "",
                "poster": r.poster_url_small,
                "type": r.media_type,
                "rating": r.vote_average,
                "datasource": "tmdb",
            })
    elif datasource == "tvmaze":
        if type == "tv":
            raw = await tvmaze.search_shows(q)
            for r in raw[:10]:
                results.append({
                    "id": r.id,
                    "title": r.name,
                    "year": r.year,
                    "overview": r.summary[:200] if r.summary else "",
                    "poster": r.image_url,
                    "type": "tv",
                    "rating": None,
                    "datasource": "tvmaze",
                })
    elif datasource == "omdb":
        if omdb.enabled:
            raw = await omdb.search_movie(q, year)
            for r in raw[:10]:
                results.append({
                    "id": r.imdb_id,   # string tt-ID, not an int
                    "title": r.title,
                    "year": r.year,
                    "overview": r.overview[:200] if r.overview else "",
                    "poster": r.poster_url,
                    "type": "movie",
                    "rating": r.imdb_rating,
                    "datasource": "omdb",
                })
        else:
            raise HTTPException(
                status_code=503,
                detail="OMDb is not configured. Set the OMDB_API_KEY environment variable."
            )

    return {"results": results}


# ─── Matching helpers ──────────────────────────────────────────────────

# Confidence thresholds — SINGLE source of truth for every build target.
# The frontend fetches both from GET /api/settings at startup instead of
# hardcoding its own copies, so Docker/deb/rpm/AppImage can never drift.
#   low:    at/below this a match is never auto-selected for renaming.
#   review: below this a match shows the "needs review" triangle and counts
#           toward the footer's "Review N matches".
# Deployment-layer overrides (same pattern as CINESORT_BROWSE_ROOTS):
# CINESORT_LOW_CONFIDENCE / CINESORT_REVIEW_CONFIDENCE, clamped to [0, 1];
# unparseable values fall back to the defaults.
def _threshold_env(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, v))


# The knobs the Settings "Matching & performance" card owns.
TUNING_KEYS = ("CINESORT_LOW_CONFIDENCE", "CINESORT_REVIEW_CONFIDENCE",
               "CINESORT_WATCH_INTERVAL", "CINESORT_CACHE_TTL")

# Owned by app/core/config.py, beside the bounds and the coherence rule that
# guard them; re-exported here because every reader in this module (and the
# tests) has always read them from main.
DEFAULT_LOW_CONFIDENCE = user_config.DEFAULT_LOW_CONFIDENCE
DEFAULT_REVIEW_CONFIDENCE = user_config.DEFAULT_REVIEW_CONFIDENCE


def _thresholds() -> tuple[float, float]:
    """(low, review), read live so a Settings change applies to the NEXT match
    instead of the next restart — which on a desktop package is the only way
    to change them at all (a .desktop launcher passes no environment)."""
    return (_threshold_env("CINESORT_LOW_CONFIDENCE", DEFAULT_LOW_CONFIDENCE),
            _threshold_env("CINESORT_REVIEW_CONFIDENCE", DEFAULT_REVIEW_CONFIDENCE))


def _query_variants(name: str, year: Optional[int]) -> list[tuple[str, Optional[int]]]:
    """Progressively-trimmed search queries, most specific first.

    Detection sometimes leaves release-group noise or stray tokens in the
    cleaned name, so a single exact query can miss. We try the full name (with
    year), then without the year, then drop trailing tokens one at a time.
    """
    name = (name or "").strip()
    variants: list[tuple[str, Optional[int]]] = []
    seen: set[tuple[str, Optional[int]]] = set()

    def add(q: str, y: Optional[int]) -> None:
        q = q.strip()
        key = (q.lower(), y)
        if q and key not in seen:
            seen.add(key)
            variants.append((q, y))

    if year:
        add(name, year)
    add(name, None)

    tokens = name.split()
    for cut in range(len(tokens) - 1, 0, -1):
        add(" ".join(tokens[:cut]), None)

    return variants


# API keys travel as URL query params (?api_key=… / ?apikey=…), and httpx
# error strings embed the full request URL. Redact before any error text can
# reach the UI/status bar — a 401 message must never leak the key itself.
_KEY_PARAM_RE = re.compile(r'(api_?key=)[^&\s\'\"]+', re.IGNORECASE)


def _sanitize_error(exc: Exception) -> str:
    """One-line, UI-safe error string: type + message with key params redacted,
    first line only (httpx appends an MDN help link on a second line), capped."""
    msg = f"{type(exc).__name__}: {exc}".splitlines()[0]
    msg = _KEY_PARAM_RE.sub(r"\1***", msg)
    return msg[:200]


# What each failure class means for THIS app, in words a user can act on. The
# raw exception text is appended for the ones where it carries detail; for a
# revoked key it carries nothing but the URL, which is also where the key
# would be.
_FAILURE_WORDING = {
    retry.AUTH: "{provider} refused the request: the API key is missing, "
                "wrong or revoked. Check it in Settings.",
    retry.NOT_FOUND: "{provider} has no such record ({detail}).",
    retry.RATE_LIMIT: "{provider} is rate-limiting this app — try again in a "
                      "minute ({detail}).",
    retry.TIMEOUT: "{provider} did not answer in time ({detail}).",
    retry.UNAVAILABLE: "{provider} is having a problem on their side "
                       "({detail}).",
    retry.MALFORMED: "{provider} answered with something this app could not "
                     "read ({detail}).",
    retry.NETWORK: "{provider} could not be reached ({detail}).",
    retry.UNKNOWN: "{provider} failed: {detail}",
}


def _provider_failure(provider: str, exc: Exception) -> dict:
    """One provider failure, classified and worded.

    The old path turned every failure into the same bare string, so "your key
    was revoked" and "the show has no season 3" read identically — and the
    caller could not tell which ones were worth asking again about.
    """
    kind = retry.classify(exc)
    detail = _sanitize_error(exc)
    return {
        "provider": provider,
        "kind": kind,
        "fatal": kind in retry.FATAL_CLASSES,
        "message": _FAILURE_WORDING[kind].format(provider=provider.upper(),
                                                 detail=detail),
        "detail": detail,
    }


async def _cascade_search(search_coro, query: str, year: Optional[int],
                          provider: str = "provider"):
    """Return `(results, failures)` — the first non-empty result set across the
    trimmed query variants, plus every failure encountered on the way.

    `search_coro(q, y)` is an async callable returning a list. A transient
    failure on one variant (network blip, rate limit) is swallowed so the next
    variant can still succeed and one flaky source never aborts the whole match
    run — but each failure is classified (see _provider_failure) so match_files
    can tell the user WHY nothing matched instead of a bare "No match found".

    A FATAL failure stops the cascade where it happens. A revoked key answers
    every variant the same way, so broadening the query was five more requests
    to be refused in exactly the same terms — measured, and hidden behind a
    "no results" row.
    """
    failures: list[dict] = []
    for q, y in _query_variants(query, year):
        try:
            # One transparent retry for rate limits / timeouts (retry.py) —
            # a single blip no longer burns this variant.
            results = await with_retry(lambda: search_coro(q, y))
        except Exception as exc:   # pragma: no cover - defensive
            failure = _provider_failure(provider, exc)
            # stderr, not stdout: `cinesort … --json` writes its document to
            # stdout, and a warning printed there made the output unparseable
            # for the automation this flag exists for.
            print(f"[WARN] {provider} search failed for {q!r}: {failure['detail']}",
                  file=sys.stderr)
            failures.append(failure)
            if failure["fatal"]:
                break
            results = []
        if results:
            return results, failures
    return [], failures


def _disambiguate_by_year(shows: list, year: Optional[int]) -> list:
    """If several same-named shows come back but the filename carries a year,
    prefer the single candidate whose year matches — avoids a needless prompt.
    Falls back to the full list when 0 or >1 candidates match."""
    if not year or len(shows) <= 1:
        return shows
    matches = [s for s in shows if getattr(s, "year", None) == year]
    return matches if len(matches) == 1 else shows


# TMDb keeps a film's collection and its IMDb id on the /movie record, not on
# search results — so reading either costs one extra request per film (measured
# ~91 ms against a ~142 ms search, i.e. +64% on a movie batch). It is fetched
# only when the template actually asks for one of them: a user on the default
# Film preset pays nothing for a token they never typed.
_TMDB_DETAIL_TOKENS = ("{collection", "{imdbid}")


def _template_needs_movie_details(template: str) -> bool:
    return any(token in (template or "") for token in _TMDB_DETAIL_TOKENS)


async def _tmdb_movie_details(movie_id) -> dict:
    """A film's full TMDb record, or {} on any failure.

    Same cache key the exact-pick path uses, so a pinned match pays nothing.
    Non-fatal: these fields are template conveniences and must never be able to
    fail a match that already succeeded.
    """
    try:
        return await cached(
            ("tmdb", "movie", int(movie_id)),
            lambda: with_retry(lambda: tmdb.get_movie_details(int(movie_id)))) or {}
    except Exception:
        return {}


async def _tmdb_imdb_id(tv_id: int) -> Optional[str]:
    """A show's IMDb id from TMDb, or None.

    Cached like every other provider call, and non-fatal by design: the id is a
    template convenience, and failing a whole match because an extra lookup
    timed out would trade a real feature for a cosmetic one.
    """
    try:
        external = await cached(
            ("tmdb", "external_ids", tv_id),
            lambda: with_retry(lambda: tmdb.get_tv_external_ids(tv_id)))
        return (external or {}).get("imdb_id") or None
    except Exception:
        return None


def _index_episodes(episodes_data: list[dict]) -> tuple[dict, dict, dict, dict]:
    """Assign absolute episode numbers (cumulative across seasons, skipping
    season-0 specials) and build fast lookup indexes:
      (season, episode) -> episode dict
      absolute          -> episode dict
      air_date (YYYY-MM-DD) -> episode dict
    This makes exact matches O(1): SxE, absolute (anime), and air-date (daily
    shows — files like Show.2024.03.05.mkv previously never matched because
    nothing compared the detected date against episode air dates).

    An absolute number is an ORDINAL over the whole show, so it is only
    meaningful where every preceding season is known. This numbered whatever
    had arrived, so a failed season 1 made the first season-2 episode
    "absolute 1" and an anime file numbered 01 was renamed to S02E01 at high
    confidence. Numbering now covers only the unbroken run of seasons from 1,
    and the fourth return value says where that run stops:

      {"through": N, "missing": M or None}

    `through` is the last season whose numbers can be trusted; `missing` names
    the first absent season when later seasons were fetched anyway — the
    gap that would have shifted everything after it.
    """
    regular = sorted(
        (e for e in episodes_data if e.get("season")),   # season truthy → not 0/None
        key=lambda e: (e.get("season") or 0, e.get("episode") or 0),
    )
    present = sorted({e["season"] for e in regular})
    through = 0
    for season in present:
        if season != through + 1:
            break
        through = season
    missing = through + 1 if present and through < present[-1] else None

    numbered = [e for e in regular if e["season"] <= through]
    for i, ep in enumerate(numbered, start=1):
        ep["absolute"] = i
    for ep in regular[len(numbered):]:
        # These episode dicts are the cached provider list, reused across
        # matches and mutated in place — a number left from an earlier,
        # complete fetch would outlive the data that justified it.
        ep.pop("absolute", None)

    se_index = {
        (e.get("season"), e.get("episode")): e
        for e in episodes_data
        if e.get("season") is not None and e.get("episode") is not None
    }
    abs_index = {e["absolute"]: e for e in numbered}
    date_index = {e["air_date"]: e for e in episodes_data if e.get("air_date")}
    return se_index, abs_index, date_index, {"through": through, "missing": missing}


def _adjacent_date_episode(file_date, date_index: dict):
    """Episode airing one day before/after `file_date`, or None.

    Daily-show files are stamped with the LOCAL broadcast date, routinely one
    day off the provider's air date across timezones. The day BEFORE is
    probed first: the common case is a file dated one day AFTER the listed
    air date (late-night broadcasts crossing midnight, viewers east of the
    studio), so when a daily show has episodes on both neighboring days the
    previous day is the better prior. The detector guarantees YYYY-MM-DD via
    DATE_PATTERN, but parse defensively anyway."""
    if not file_date or not date_index:
        return None
    try:
        d = datetime.strptime(file_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    for delta in (-1, 1):
        hit = date_index.get((d + timedelta(days=delta)).strftime("%Y-%m-%d"))
        if hit is not None:
            return hit
    return None


def _short_overview(text) -> str:
    """Episode/movie synopsis for the View-metadata dialog: HTML tags stripped
    (TVmaze summaries are HTML; TMDb's are plain — harmless), capped at 300
    chars so cached episode lists grow by noise, not megabytes."""
    return re.sub(r"<[^>]+>", "", text or "").strip()[:300]


def _range_title(best_ep: dict, e_end, se_index: dict) -> str:
    """{t} for a multi-episode file: the joined titles of the whole span.

    Single episodes (e_end falsy or not past the anchor) return exactly the
    old expression, so their output is byte-identical. The span walks from
    the MATCHED anchor episode (not the filename's claim), skips provider
    gaps silently, dedupes consecutive repeats, and caps at three titles —
    "A, B & 3 more" — so an E01-E20 pack can't explode the filename.
    """
    if not e_end or e_end <= best_ep.get("episode", 0):
        return best_ep.get("title", "")
    titles: list = []
    for n in range(best_ep["episode"], e_end + 1):
        t = (se_index.get((best_ep.get("season"), n)) or {}).get("title")
        if t and (not titles or titles[-1] != t):
            titles.append(t)
    if not titles:
        return best_ep.get("title", "")
    if len(titles) == 1:
        return titles[0]
    if len(titles) == 2:
        return f"{titles[0]} & {titles[1]}"
    if len(titles) == 3:
        return f"{titles[0]}, {titles[1]} & {titles[2]}"
    return f"{titles[0]}, {titles[1]} & {len(titles) - 2} more"


async def _fetch_seasons(show_id: int, seasons: list) -> tuple[list, dict]:
    """Every season's episodes, fetched concurrently. Returns (episodes, failures).

    Identical output to the serial loop it replaces: the same cache keys, the
    same episode dicts, in the same order as `seasons`, and per-season failures
    isolated so one bad season cannot lose the rest of the show (or, via
    gather's default, cancel its siblings).
    """
    # Duplicate season numbers would issue two concurrent fetches for one cache
    # key — harmless but wasted. `seasons` entries missing "season_number" all
    # collapse to 0, which is exactly when that happens.
    ordered: list[int] = []
    for entry in seasons:
        number = entry.get("season_number", 0)
        if number not in ordered:
            ordered.append(number)

    limit = asyncio.Semaphore(SEASON_FETCH_CONCURRENCY)

    async def fetch(number: int):
        async with limit:
            try:
                return number, await cached(
                    ("tmdb", "season", show_id, number),
                    lambda: with_retry(lambda: tmdb.get_tv_season(show_id, number))), None
            except Exception as exc:
                return number, [], exc

    fetched = await asyncio.gather(*(fetch(number) for number in ordered))

    episodes: list = []
    failures: dict = {}
    for number, eps, exc in fetched:
        if exc is not None:
            failures[number] = _sanitize_error(exc)
            continue
        episodes.extend([
            {"season": e.season, "episode": e.episode, "title": e.title,
             "air_date": e.air_date,
             "overview": _short_overview(getattr(e, "overview", None)
                                         or getattr(e, "summary", None))}
            for e in eps
        ])
    return episodes, failures


def _episode_confidence(f: dict, show_data: dict, episode: dict) -> dict:
    return cascade_breakdown(
        file_name=f["clean_name"],
        file_season=f.get("season"),
        file_episode=f.get("episode"),
        file_absolute=f.get("absolute"),
        file_year=f.get("year"),
        meta_name=show_data["name"],
        meta_original_name=show_data.get("original_name"),
        meta_season=episode["season"],
        meta_episode=episode["episode"],
        meta_absolute=episode.get("absolute", 0) or 0,
        meta_year=show_data.get("year"),
        file_date=f.get("date"),
        meta_air_date=episode.get("air_date"),
    )


def _movie_confidence(f: dict, candidate: dict) -> dict:
    return cascade_breakdown(
        file_name=f["clean_name"],
        file_season=None,
        file_episode=None,
        file_absolute=None,
        file_year=f.get("year"),
        meta_name=candidate["title"],
        meta_original_name=candidate.get("original_title"),
        meta_year=candidate.get("year"),
    )


def _score_fields(confidence: dict) -> dict:
    """A result's score, its components and the two figures the score is the
    lower of — all from one calculation, so "Why this match" adds up to the
    number on the row."""
    return {
        "score": confidence["score"],
        "score_detail": confidence["components"],
        "score_basis": {
            "identity": confidence["identity"],
            "evidence": confidence["evidence"],
            "compared_name": confidence["compared_name"],
        },
    }


MAX_SELECTION_CANDIDATES = 10


def _record_failures(outcome: dict, failures: list, provider: str) -> None:
    """File `failures` for one match run.

    `outcome["source_errors"]` stays provider → sentence, which every "why did
    this file fail" branch already reads; `outcome["provider_failures"]` is the
    classified list, for a caller that needs to tell a revoked key from an
    outage. Passed per run rather than held module-wide: two matches can be in
    flight (a watch rule and the window), and their failures are not shared.
    """
    outcome["provider_failures"].extend(failures)
    if failures:
        outcome["source_errors"].setdefault(provider, failures[0]["message"])


def _selection_payload(group_name: str, source: str, candidates: list) -> dict:
    """The disambiguation prompt for one group.

    `source` is new and load-bearing: a candidate id belongs to the provider
    that produced it, and the follow-up request used to assume that was always
    the request's own datasource — so a fallback source's candidates could not
    be offered at all (they were discarded) without wiring the wrong id to the
    wrong provider.
    """
    return {
        "needs_selection": True,
        "group_name": group_name,
        "source": source,
        # How many there really were, so the dialog can say "10 of 23" instead
        # of silently showing a slice.
        "total_candidates": len(candidates),
        "candidates": candidates[:MAX_SELECTION_CANDIDATES],
    }


async def _fetch_picked_show(source: Optional[str], show_id):
    """The record for a show the user (or a remembered pick) chose by id.

    One place, because the id belongs to `source` — which after an alias hit or
    a fallback prompt is not necessarily the request's own datasource.
    """
    if source == "tvmaze":
        return await cached(("tvmaze", "show", show_id),
                            lambda: with_retry(lambda: tvmaze.get_show(show_id)))
    return await cached(("tmdb", "details", show_id),
                        lambda: with_retry(lambda: tmdb.get_tv_details(show_id)))


async def _find_series(datasource: str, group_name: str, year, outcome: dict):
    """Search ONE TV source for a series and download its episode list.

    Pure extraction of the former per-source search blocks so the caller can
    retry the OTHER source when this one comes up empty (series fallback).

    Returns (show_data, episodes_data, failed_seasons, episodes_fetch_error,
    needs_selection). `needs_selection` is the multi-candidate payload for
    the disambiguation dialog — the caller only honors it from the PRIMARY
    source: show ids are source-specific, and the follow-up request would
    query req.datasource with them, so a fallback-source prompt would wire
    the wrong id to the wrong provider.
    """
    show_data = None
    episodes_data: list = []
    failed_seasons: dict[int, str] = {}
    episodes_fetch_error: Optional[str] = None

    if datasource == "tvmaze":
        # TVmaze search has no year filter, so we only vary the query.
        shows, failures = await _cascade_search(
            lambda q, _y: cached(("tvmaze", "search", q),
                                 lambda: tvmaze.search_shows(q)), group_name, None,
            provider="tvmaze",
        )
        _record_failures(outcome, failures, "tvmaze")
        shows = _disambiguate_by_year(shows, year)
        if len(shows) > 1:
            return None, [], {}, None, _selection_payload(group_name, "tvmaze", [
                # status + genres: the fields that actually distinguish
                # same-named reboots ("Ended · Drama" vs "Running · …").
                {"id": s.id, "name": s.name, "year": s.year, "poster": s.image_url,
                 "overview": s.summary[:200] if s.summary else "",
                 "status": s.status, "genres": (s.genres or [])[:3]}
                for s in shows
            ])
        elif shows:
            show = shows[0]
            show_data = {"id": show.id, "name": show.name, "year": show.year,
                         "poster": show.image_url, "imdb_id": show.imdb_id}
            try:
                eps = await cached(
                    ("tvmaze", "episodes", show.id),
                    lambda: with_retry(lambda: tvmaze.get_episodes(show.id)))
            except Exception as exc:
                failure = _provider_failure("tvmaze", exc)
                _record_failures(outcome, [failure], "tvmaze")
                episodes_fetch_error = failure["message"]
                eps = []
            episodes_data = [
                {"season": e.season, "episode": e.episode, "title": e.title, "air_date": e.air_date,
                 "overview": _short_overview(getattr(e, "overview", None) or getattr(e, "summary", None))}
                for e in eps
            ]
    else:
        shows, failures = await _cascade_search(
            lambda q, y: cached(("tmdb", "search_tv", q, y),
                                lambda: tmdb.search_tv(q, y)), group_name, year,
            provider="tmdb",
        )
        _record_failures(outcome, failures, "tmdb")
        shows = _disambiguate_by_year(shows, year)
        if len(shows) > 1:
            return None, [], {}, None, _selection_payload(group_name, "tmdb", [
                # TMDb search results carry no status/genre names — empty
                # fields keep one candidate shape without extra API calls.
                {"id": s.id, "name": s.title, "year": s.year, "poster": s.poster_url_small,
                 "overview": s.overview[:200] if s.overview else "",
                 "rating": s.vote_average, "status": "", "genres": []}
                for s in shows
            ])
        elif shows:
            show = shows[0]
            show_data = {"id": show.id, "name": show.title, "year": show.year,
                         "original_name": show.original_title,
                         "poster": show.poster_url_small,
                         "imdb_id": await _tmdb_imdb_id(show.id)}
            # Fetch all seasons. A failure here used to escape the whole
            # match: one 500 on /tv/{id} lost every other group's rows too,
            # including films that had nothing to do with this provider call.
            try:
                details = await cached(
                    ("tmdb", "details", show.id),
                    lambda: with_retry(lambda: tmdb.get_tv_details(show.id)))
            except Exception as exc:
                failure = _provider_failure("tmdb", exc)
                _record_failures(outcome, [failure], "tmdb")
                episodes_fetch_error = failure["message"]
                details = {}
            eps, failed = await _fetch_seasons(show.id, details.get("seasons", []))
            episodes_data.extend(eps)
            failed_seasons.update(failed)

    return show_data, episodes_data, failed_seasons, episodes_fetch_error, None


# ─── Match Endpoint ────────────────────────────────────────────────────

@app.post("/api/match")
async def match_files(req: MatchRequest):
    """Match scanned files against metadata from TMDb/TVmaze.

    Thin wrapper so the progress snapshot is ALWAYS reset — the impl has an
    early return (needs_selection) and can raise; the finally covers both.
    """
    # Cleared on the way IN as well as out: a cancel POST that lands just
    # after a run finishes must not sit in the flag and abort the next one.
    # The job id is the real defence — see JobCoordinator.cancel — and this
    # stays because an older client can still cancel without one.
    with _claim("match", match_progress):
        match_progress["cancel_requested"] = False
        try:
            return await _batch_response(await _match_files_impl(req))
        finally:
            match_progress["active"] = False


@app.post("/api/match-cancel")
async def cancel_match(job_id: Optional[str] = Query(None)):
    """Ask the running match to stop at the next group boundary.

    Cooperative, not a kill: the group in flight finishes so its results are
    kept, and everything already matched stays. Nothing is written to disk by a
    match, so there is no partial state to clean up.

    `job_id` names the run the client meant. Without it this was a request to
    stop whatever happens to be running — which, with two clients, is not
    necessarily the sender's own work, and after a run finished it armed the
    flag for the next one.
    """
    return jobs.cancel("match", job_id)


@app.post("/api/scan-cancel")
async def cancel_scan(job_id: Optional[str] = Query(None)):
    """Ask the running filesystem walk to stop. A partial listing is discarded
    rather than presented as a complete one. `job_id` as above."""
    return jobs.cancel("scan", job_id)


@app.post("/api/rename-cancel")
async def cancel_rename(job_id: Optional[str] = Query(None)):
    """Ask the running rename batch to stop between operations.

    The operation in flight is never interrupted — a half-moved file is worse
    than a long wait — so this takes effect at the next boundary, and every
    completed operation keeps its history row.
    """
    return jobs.cancel("rename", job_id)


@app.get("/api/match-progress")
async def get_match_progress():
    """Live snapshot of the running match (see match_progress above), plus the
    job_id it belongs to. Clients written before job ids see the same fields
    they always did; `job_id` is null when nothing is running."""
    return jobs.snapshot(match_progress)


@app.get("/api/rename-progress")
async def get_rename_progress():
    """Live snapshot of the running rename (see rename_progress above)."""
    return jobs.snapshot(rename_progress)


@app.get("/api/scan-progress")
async def get_scan_progress():
    """Live snapshot of the running scan (see scan_progress above)."""
    return jobs.snapshot(scan_progress)


def _decorate_conflicts(conflicts: list, files_by_path: dict) -> list:
    """Add both sides' quality to each file_exists conflict.

    The common case is a quality upgrade, and the app knew both sides all
    along: the scanner had the incoming file's size and tags, and the
    existing one is a stat() away. Without them the only honest choices were
    "(2)" or give up.
    """
    for conflict in conflicts:
        if conflict["type"] == "file_exists":
            conflict["incoming"] = _quality_of_result(
                {}, files_by_path.get(conflict["file"]))
            conflict["existing"] = _quality_on_disk(Path(conflict["destination"]))
    return conflicts


def _quality_of_result(result: dict, scanned: Optional[dict]) -> dict:
    """What the UI needs to compare the incoming file against what is on disk.

    Read from the SCAN payload, which already carried all of it — the match
    result does not, and re-detecting would be work the app already did.
    """
    scanned = scanned or {}
    return {
        "size": scanned.get("size"),
        "video_format": scanned.get("video_format"),
        "source": scanned.get("source"),
        "codec": scanned.get("codec"),
    }


def _quality_on_disk(path: Path) -> dict:
    """The same fields for a file already in the library. Best-effort: a stat()
    can raise on a broken mount or an over-long path, and losing the WHOLE
    match to decorate one conflict would repeat the ENAMETOOLONG bug."""
    info: dict = {"size": None, "video_format": None, "source": None, "codec": None}
    try:
        info["size"] = path.stat().st_size
    except OSError:
        return info
    try:
        detected = detect(path)
        info.update(video_format=detected.video_format, source=detected.source,
                    codec=detected.codec)
    except Exception:
        pass
    return info


def _subtitle_companion(subtitle: dict, clean_stem: str, by_folder: dict,
                        by_stem: dict, by_episode: dict) -> tuple:
    """The video a subtitle belongs to, or a reason it cannot be decided.

    Returns `(companion, reason)` with at most one of them set; both None
    means "nothing in this batch", which the caller matches on its own.

    Identity is strongest in the subtitle's own directory. A shared basename
    is NOT a unique companion identity across a recursive scan: a library laid
    out as one folder per film has a `Movie.mkv` in `/A` and another in `/B`,
    and the lookup used to hold one result per lowercase stem — so whichever
    arrived last won and `/A/Movie.en.srt` was renamed into `/B`'s film, with
    `/B`'s metadata. Every level here therefore keeps a LIST and refuses what
    it cannot tell apart, rather than picking one.

    A unique stem match in another folder is still honoured: subtitles kept in
    a sibling `Subs/` folder are a real layout, and one candidate is not an
    ambiguity.
    """
    parent = str(Path(subtitle["path"]).parent)
    stem = clean_stem.lower()

    here = by_folder.get((parent, stem), [])
    if len(here) == 1:
        return here[0], None
    if len(here) > 1:
        # Same folder, same stem, different extensions (Movie.mkv + Movie.avi).
        return None, (f"Subtitle skipped — {len(here)} videos in this folder are named "
                      f"'{clean_stem}'; rename it manually")

    elsewhere = by_stem.get(stem, [])
    if len(elsewhere) == 1:
        return elsewhere[0], None
    if len(elsewhere) > 1:
        return None, (f"Subtitle skipped — {len(elsewhere)} videos in different folders "
                      f"are named '{clean_stem}'; put it beside its video or rename it "
                      f"manually")

    season, episode = subtitle.get("season"), subtitle.get("episode")
    if season is None or episode is None:
        return None, None

    # Detection fallback: a subtitle from a different release shares no stem
    # with the video, but the scanner ran full detection on it too. Candidates
    # in the subtitle's own folder win over the rest of the batch.
    candidates = by_episode.get(
        (normalize(subtitle.get("clean_name") or ""), season, episode), [])
    in_folder = [r for r in candidates if str(Path(r["original"]).parent) == parent]
    pool = in_folder or candidates
    if len(pool) == 1:
        return pool[0], None
    if len(pool) > 1:
        return None, (f"Subtitle skipped — multiple videos match "
                      f"S{season:02d}E{episode:02d}; rename manually")
    return None, None


def _pair_subtitles(subtitle_files: list, video_files: list, results: list) -> list:
    """Pair each subtitle to a matched video in the same batch and append its
    result. Returns the subtitles that found no companion, for the caller to
    match on their own.

    Appends to `results` in place — the paired path is unchanged from when this
    lived inline, so mixed batches produce byte-identical names.
    """
    unpaired: list = []
    # Three lookups over the matched videos, in decreasing strength. A
    # subtitle companion shares the video's stem (ignoring any trailing
    # language tag such as ".en" or ".forced.en"), so:
    #   by_folder: (parent, stem) -> results in that very directory
    #   by_stem:   stem           -> results anywhere in the batch
    #   by_episode: (title, season, episode) -> results, for subtitles from a
    #               different release that share no stem at all
    # All three hold LISTS: one slot per key is what let a later video
    # overwrite an earlier one and send a subtitle into another film's folder.
    by_folder: dict[tuple, list] = {}
    by_stem: dict[str, list] = {}
    by_episode: dict[tuple, list] = {}
    vf_by_path = {f["path"]: f for f in video_files}
    for r in results:
        if r.get("matched") and r.get("new_path"):
            original = Path(r["original"])
            stem = original.stem.lower()
            by_folder.setdefault((str(original.parent), stem), []).append(r)
            by_stem.setdefault(stem, []).append(r)
            f = vf_by_path.get(r["original"])
            # Music results also land here matched — their season is None,
            # so the SxE index stays videos-only by construction.
            if f and f.get("season") is not None and f.get("episode") is not None:
                key = (normalize(f.get("clean_name") or ""), f["season"], f["episode"])
                by_episode.setdefault(key, []).append(r)

    for sf in subtitle_files:
        sub_path = Path(sf["path"])
        sub_ext = sub_path.suffix.lower()
        # Two forms, deliberately: the RAW tag is what sits on disk, so it is
        # what the stem slice below must remove; the normalized one is what the
        # renamed file gets (".eng"/".English" both become ".en", which is the
        # code Plex and Jellyfin index on).
        raw_tag = extract_subtitle_lang_tag(sub_path)
        lang_tag = normalize_subtitle_tag(raw_tag)
        # The "clean" stem is the subtitle stem with the lang tag stripped
        sub_stem_full = sub_path.stem  # e.g. "Show.S01E01.en"
        if raw_tag:
            # strip the lang tag suffix from the stem
            clean_stem = sub_stem_full[: len(sub_stem_full) - len(raw_tag)]
        else:
            clean_stem = sub_stem_full

        companion, ambiguity = _subtitle_companion(
            sf, clean_stem, by_folder, by_stem, by_episode)

        if companion:
            # Derive new subtitle path from the companion video's new_path
            companion_new = Path(companion["new_path"])
            # The video's name is already truncated to the filesystem limit by
            # build_new_path, but a subtitle appends MORE to that stem
            # (".en" + ".srt"), which pushes it back over. This name is built
            # by concatenation and never passes through build_new_path, so it
            # needs the same byte budget applied explicitly — otherwise the
            # over-long path makes Path.exists() raise ENAMETOOLONG in the
            # conflict scan below and 500s the WHOLE match, not just this file.
            new_sub_name = truncate_component(
                companion_new.stem,
                reserve=len((lang_tag + sub_ext).encode("utf-8")),
            ) + lang_tag + sub_ext
            new_sub_path = companion_new.parent / new_sub_name
            results.append({
                "original": sf["path"],
                "filename": sf["filename"],
                "new_path": str(new_sub_path),
                "new_name": new_sub_name,
                "preview": new_sub_name,
                "score": companion["score"],
                "matched": True,
                # Inherit the companion's pinned flag along with its score.
                # A subtitle carries no evidence of its own — it is renamed
                # BECAUSE its video was. Without this the frontend's
                # confidence gate keeps a pinned low-score video selected but
                # drops its subtitle, renaming the video and orphaning the
                # .srt beside it under the old name.
                "pinned": companion.get("pinned", False),
                "metadata": companion.get("metadata"),
                "is_subtitle": True,
            })
        else:
            # No companion video matched — skip (do not rename). Ambiguity
            # gets its own truthful reason: renaming against the wrong film or
            # quality double would be a guess.
            if ambiguity:
                results.append({
                    "original": sf["path"],
                    "filename": sf["filename"],
                    "new_path": None,
                    "new_name": None,
                    "preview": None,
                    "score": 0,
                    "matched": False,
                    "is_subtitle": True,
                    "reason": ambiguity,
                })
            else:
                # No companion in this batch. The scanner ran full detection on
                # this file too, so it can be matched on its own rather than
                # abandoned — the caller runs it through the same pipeline.
                unpaired.append(sf)


    return unpaired


def _remember_pick(clean_name: str, media_type: str, year: Optional[int],
                   entry: dict) -> None:
    """Remember an explicit pick, and never let failing to fail the match.

    save_alias documents that contract — not remembering a pick is a missed
    convenience — but nothing at the call sites honoured it: a write that
    raised (a busy store, a full disk, and before the store lock, a temporary
    file renamed away by a concurrent writer) failed the WHOLE /api/match
    with a 500, discarding every other file's answer to protect a cache.
    """
    try:
        save_alias(clean_name, media_type, year, entry)
    except (OSError, Busy) as exc:
        print(f"[WARN] could not remember the pick for {clean_name!r}: "
              f"{_sanitize_error(exc)}", flush=True)


async def _match_files_impl(req: MatchRequest, progress: dict = None):
    """Groups files by detected series/movie, looks up metadata, and proposes renames."""
    req.files = await _complete_in_chunks(req.files)
    # Private-progress support for headless (watch-folder) runs — see
    # _scan_dir_sync. NOTE: when called directly with a private dict, the
    # caller owns resetting active (the endpoint wrapper resets the global).
    prog = match_progress if progress is None else progress

    # Destination base (validated by MatchRequest): template paths root here
    # when set, else next to each source file — exactly the old behavior.
    out_base = Path(req.output_dir) if req.output_dir else None

    results = []
    # First sanitized error per datasource — surfaced to the UI so "no match"
    # caused by a revoked key / network outage is distinguishable from a
    # genuine miss. Keys: "tmdb" | "tvmaze" | "omdb".
    source_errors: dict[str, str] = {}
    # The same failures, classified (auth / rate_limit / timeout / unavailable
    # / malformed / network). One run's list, passed to the helpers that make
    # provider calls — a watch rule and the window can be matching at once.
    outcome = {"source_errors": source_errors, "provider_failures": []}

    # Three-way split: subtitles pair with companion videos at the end,
    # music matches per-file against MusicBrainz, everything else is video.
    subtitle_files: list[dict] = []
    music_files: list[dict] = []
    video_files: list[dict] = []
    for f in req.files:
        suffix = Path(f["path"]).suffix.lower()
        if suffix in SUBTITLE_EXTENSIONS:
            subtitle_files.append(f)
        elif f.get("media_type") == "music" or suffix in AUDIO_EXTENSIONS:
            music_files.append(f)
        else:
            video_files.append(f)

    # Group VIDEO files by detected title, media type AND year. Title alone
    # put a 1955 film and its 2010 remake — or a film and a series with the
    # same name — into one group that searched with the first file's year and
    # type and then applied one answer to all of them. A show whose filenames
    # sometimes carry its year and sometimes not becomes two groups; the
    # second search is a cache hit, and separating too much is the safe error.
    groups: dict[tuple, list[dict]] = {}
    for f in video_files:
        groups.setdefault(_group_key(f), []).append(f)

    # Real progress (replaces the old debug prints): the UI polls
    # /api/match-progress and renders "Matching group X/Y: NAME (N files)…".
    # Each music file counts as its own group (MusicBrainz is 1 req/s, so
    # per-file progress is exactly what makes long audio batches bearable).
    prog.update(
        active=True, total=len(groups) + len(music_files), current=0,
        group="", files=0, started=time.time(),
    )

    # ── Music: per-file MusicBrainz recording search ───────────────────────
    # Audio ALWAYS routes here, whatever Source is selected — the branch is
    # source-independent and MusicBrainz is keyless, so a mixed video+music
    # batch matches completely in one click. (The reverse has no auto-route:
    # Source=MusicBrainz with video files still refuses below, because which
    # TV/movie source to use is a real user choice.)
    if music_files:
        # A mixed batch carries ONE req.template — usually a video template,
        # which would render garbage names for audio. Use it for music only
        # when it actually speaks music ({artist}/{album}/{track}), else the
        # music default. Same rule the UI's Music preset follows.
        template_music = (
            req.template
            if (req.template and any(tok in req.template
                                     for tok in ("{artist}", "{album}", "{track}")))
            else TEMPLATES["music"]
        )
        for f in music_files:
            # MusicBrainz is throttled to 1 req/s BY DESIGN, so a 500-track
            # batch is >8 minutes — the single most important place to be able
            # to stop.
            if prog.get("cancel_requested"):
                break
            prog["current"] += 1
            prog["group"] = f.get("clean_name") or f["filename"]
            prog["files"] = 1

            try:
                # An id the FILE carries is an identity, not a query: a track
                # tagged by Picard already knows which recording it is, and
                # searching its title again can only do worse. Falls through
                # to the search when there is no id, or the id is unknown.
                # A recording the USER picked outranks the one the file
                # claims: the pick is the answer to a question the file could
                # not answer, which is why they were asked.
                picked = req.selected_recording_id if (
                    req.selected_group is None
                    or f.get("clean_name") == req.selected_group
                    or f.get("path") == req.selected_group) else None
                recording_id = picked or (f.get("tags") or {}).get("musicbrainz_recording_id")
                mb_artist = f.get("artist")
                mb_title = f.get("title") or f.get("clean_name") or ""
                exact = None
                if recording_id:
                    exact = await cached(
                        ("musicbrainz", "recording-id", recording_id),
                        lambda: mb.lookup_recording(recording_id),
                    )
                # Cached (15 min) — amortizes MusicBrainz's mandatory 1 req/s
                # throttle across repeated audio matches. Deliberately NOT
                # retried (see retry.py on MusicBrainz policy).
                recs = [exact] if exact else await cached(
                    ("musicbrainz", "recording", mb_artist, mb_title),
                    lambda: mb.search_recording(mb_artist, mb_title),
                )
            except Exception as exc:
                source_errors.setdefault("musicbrainz", _sanitize_error(exc))
                recs = []

            best, best_score, best_ns = None, 0.0, 0.0
            for c in recs:
                ns = name_similarity(f.get("clean_name") or "", f"{c.artist} - {c.title}")
                if getattr(c, "exact", False):
                    # Resolved from the file's own id. Scoring a name against
                    # it would only ask "does the filename look like what we
                    # already know this is?", which is not a question about
                    # the match.
                    best, best_score, best_ns = c, 1.0, ns
                    break
                # Blend our filename similarity with MusicBrainz's own 0-100
                # relevance: near-ties on similarity are broken by the
                # provider's ranking instead of raw list order. The winner's
                # components are kept so score_detail shows the REAL inputs.
                s = 0.7 * ns + 0.3 * ((getattr(c, "score", 0) or 0) / 100.0)
                if s > best_score:
                    best, best_score, best_ns = c, s, ns

            if best:
                # Prefer the track number parsed from the filename — the
                # first-release mapping from MusicBrainz is a weaker guess.
                track = f.get("track") or best.track_no
                # Whose album name wins. MusicBrainz's top recording is often
                # a live set or a compilation that merely CONTAINS the track —
                # album_is_studio says so — and overwriting the folder the user
                # ripped into with a live-set title (or the Unknown fallback) loses
                # information the app already had. A studio release still wins:
                # it is the canonical spelling.
                # What the file and its folders already said. Since FEAT-009
                # this is the file's own tags where it has them, so the name
                # being defended here is more often one a tagger curated
                # than one a ripper guessed.
                local_artist = f.get("artist")
                local_album = f.get("album")
                trust_provider = bool(best.album and best.album_is_studio)
                bindings = {
                    "artist": (best.artist if trust_provider else
                               local_artist or best.artist) or "Unknown Artist",
                    "album": (best.album if trust_provider else
                              local_album or best.album) or "Unknown Album",
                    "track": str(track or 0).zfill(2),
                    "title": best.title,
                    "y": best.year or "",
                }
                original = Path(f["path"])
                try:
                    new_path = build_new_path(original, template_music, bindings,
                                              out_base or original.parent)
                except EmptyName as exc:
                    results.append({
                        "original": f["path"], "filename": f["filename"],
                        "new_path": None, "new_name": None, "preview": None,
                        "score": 0, "matched": False, "metadata": None,
                        "reason": str(exc),
                    })
                    continue
                results.append({
                    "original": f["path"],
                    "filename": f["filename"],
                    "new_path": str(new_path),
                    "new_name": new_path.name,
                    # relative_to raises once a destination roots the path
                    # outside the source tree — show the full path then.
                    "preview": (str(new_path.relative_to(original.parent))
                                if out_base is None else str(new_path)),
                    "naming": _naming_snapshot(bindings, out_base or original.parent,
                                               template_music),
                    "score": round(best_score, 3),
                    # Same shape as cascade_breakdown()'s components, so the
                    # existing Why-this-match table renders it unchanged.
                    "score_detail": [
                        {"metric": "name", "label": METRIC_LABELS["name"],
                         "value": round(best_ns, 3), "weight": 0.7},
                        {"metric": "mb", "label": METRIC_LABELS["mb"],
                         "value": round((getattr(best, "score", 0) or 0) / 100.0, 3), "weight": 0.3},
                    ],
                    "matched": True,
                    "metadata": {
                        # The values that NAMED the file, not the provider's
                        # raw ones: album/artist can be the folder's when the
                        # provider's top recording is a live set (see
                        # trust_provider above), and the track number is
                        # usually the filename's. Storing the provider's
                        # instead made a re-apply rename the file differently
                        # from the way it was named — and dropped the track
                        # entirely, so "{track} - {title}" re-rendered as
                        # "00 - Title".
                        "artist": bindings["artist"],
                        "album": bindings["album"],
                        "track": track,
                        "title": best.title,
                        "year": best.year,
                        # Audio auto-routes here regardless of the selected
                        # Source — say so in the View-metadata dialog.
                        "datasource": "musicbrainz",
                    },
                })
            else:
                if "musicbrainz" in source_errors:
                    reason = f"musicbrainz error: {source_errors['musicbrainz']}"
                else:
                    reason = f"No results for '{f.get('clean_name') or f['filename']}'"
                results.append({
                    "original": f["path"], "filename": f["filename"],
                    "new_path": None, "new_name": None, "preview": None,
                    "score": 0, "matched": False, "metadata": None,
                    "reason": reason,
                })

    # Two rounds. Round one matches the video groups; the subtitle pairing pass
    # then runs, and whatever it could not pair becomes round two — matched by
    # the SAME code below, because a subtitle carries the same detection
    # payload a video does (the scanner ran detect() on it too). Nothing in the
    # loop body needs to know which round it is in.
    # Questions for the user, one per ambiguous group. A prompt used to RETURN
    # from here, discarding every other group's answer — so the dialog had to
    # re-send the whole batch, and its pick then landed on all of it.
    selections: list[dict] = []

    def defer_selection(prompt: dict, files: list, token: str) -> None:
        """Ask about this group, keep going with the others."""
        selections.append({**prompt, "group_key": token,
                           "group_files": [f["path"] for f in files]})
        for f in files:
            results.append({
                "original": f["path"], "filename": f["filename"],
                "new_path": None, "new_name": None, "preview": None,
                "score": 0, "matched": False, "metadata": None,
                "needs_selection": True,
                "reason": "Several titles match — choose the right one",
            })

    pending = list(groups.items())
    subtitle_round_done = False
    while True:
        if not pending:
            if subtitle_round_done:
                break
            subtitle_round_done = True
            # Pairing is local and cheap, so it still runs — it is what gives
            # already-matched videos their subtitles. Matching the leftovers is
            # more provider work, which a cancel has just asked us not to do.
            unpaired = _pair_subtitles(subtitle_files, video_files, results)
            if prog.get("cancel_requested"):
                break
            orphan_groups: dict[tuple, list[dict]] = {}
            for f in unpaired:
                orphan_groups.setdefault(_group_key(f), []).append(f)
            pending = list(orphan_groups.items())
            prog["total"] += len(pending)
            continue

        if prog.get("cancel_requested"):
            break

        (group_name, detected_media, year), group_files = pending.pop(0)
        prog["current"] += 1
        prog["group"] = group_name
        prog["files"] = len(group_files)

        # Cross-talk guard: the MusicBrainz source only matches audio.
        if req.datasource == "musicbrainz":
            for f in group_files:
                results.append({
                    "original": f["path"], "filename": f["filename"],
                    "new_path": None, "new_name": None, "preview": None,
                    "score": 0, "matched": False, "metadata": None,
                    "reason": "MusicBrainz matches audio files only",
                })
            continue

        media_type = detected_media
        # The identity of this group, as a selection prompt names it and a
        # pick must name it back. It is also the key a pick is remembered under.
        group_token = context_key(group_name, detected_media, year)

        # A pick in this request applies to the group it was made for. The
        # disambiguation dialog used to re-send every file of the Match click
        # with the chosen id, and the id was applied inside every group —
        # measured, Alpha and Beta both became Inception, both pinned.
        pick_applies = req.selected_group in (None, group_token)
        sel_movie_id = req.selected_movie_id if pick_applies else None
        sel_movie_source = req.selected_movie_source if pick_applies else None
        sel_show_id = req.selected_show_id if pick_applies else None
        sel_show_name = req.selected_show_name if pick_applies else None
        sel_show_source = req.selected_show_source if pick_applies else None

        # A remembered pick for this title, type and year. `alias_exact` is
        # consent for exactly this context; a legacy title-only alias that does
        # not conflict is still used, but not pinned — see lookup_alias.
        alias, alias_exact = lookup_alias(group_name, detected_media, year)

        # An explicit id pick outranks detection. Routing on media_type alone
        # discarded the override in the ONE case it exists for: detection got
        # the type wrong (a folder named "Deep4K" made every film inside it a
        # series), and picking the right record by id is the user's recovery.
        # A request carries at most one of the two — selectShow() and
        # selectMovie() are separate calls with separate bodies, each scoped to
        # the file or detection group the user picked for.
        #
        # A remembered pick outranks detection for the same reason, one rung
        # lower: it IS a pick, just an older one, so a live choice still wins.
        if sel_movie_id and sel_movie_source:
            media_type = "movie"
        elif sel_show_id:
            # The id alone. The name was required here too, so
            # `cinesort match --show-id 1396` without --show-name fell
            # through to a title search and the pick did nothing — silently,
            # which is the worst way for an override to fail. Nothing in the
            # fetch needs the name: the provider's own details supply it.
            media_type = "series"
        elif alias:
            media_type = alias["media"]

        # Search for metadata
        show_data = None
        episodes_data = []
        # Truthful failure tracking (per group): seasons whose episode fetch
        # raised, and a whole-list fetch failure (TVmaze single call). Without
        # these, a network blip during season 3 made every S03 file claim
        # "No episode match in 'Show'" — implying the episode doesn't exist.
        failed_seasons: dict[int, str] = {}
        episodes_fetch_error: Optional[str] = None
        # Set when the OTHER TV source was queried after the primary found
        # nothing — drives the "(also tried …)" part of failure reasons.
        fallback_tried: Optional[str] = None

        if media_type == "series":
            # The show to fetch by id: whatever this request picked, or the
            # pick the user made last time. `pick_source` is the provider the
            # ID BELONGS TO, which after an alias hit can differ from the
            # request's datasource — emitting a TVmaze id as {tmdbid} is the
            # F13 bug, so it is tracked separately all the way to the bindings.
            pick_show_id = sel_show_id
            pick_show_name = sel_show_name
            pick_source = ((sel_show_source or req.datasource) if sel_show_id
                           else None)
            # Pinned = the user chose this record: now, or earlier for exactly
            # this title, type and year.
            show_pinned = bool(sel_show_id)
            if not pick_show_id and alias and alias["media"] == "series":
                pick_show_id = alias["id"]
                pick_show_name = alias["name"]
                pick_source = alias["datasource"]
                show_pinned = alias_exact

            if pick_show_id:
                # Use the pre-selected show. The fetch is contained like the
                # automatic path's: a provider failure here used to raise out
                # of the whole match, so one outage on a picked show lost every
                # other group's rows — and in the CLI, the --json document
                # itself.
                try:
                    show_details = await _fetch_picked_show(pick_source, pick_show_id)
                except Exception as exc:
                    failure = _provider_failure(pick_source or req.datasource, exc)
                    _record_failures(outcome, [failure], pick_source or req.datasource)
                    show_details = None
                    episodes_fetch_error = failure["message"]
                if show_details is None:
                    pass          # no show: the reason below says why
                elif pick_source == "tvmaze":
                    show_data = {"id": show_details.id, "name": show_details.name, "year": show_details.year, "poster": show_details.image_url, "source": "tvmaze", "imdb_id": show_details.imdb_id}
                    try:
                        eps = await cached(
                            ("tvmaze", "episodes", pick_show_id),
                            lambda: with_retry(lambda: tvmaze.get_episodes(pick_show_id)))
                    except Exception as exc:
                        failure = _provider_failure("tvmaze", exc)
                        _record_failures(outcome, [failure], "tvmaze")
                        episodes_fetch_error = failure["message"]
                        eps = []
                    episodes_data = [
                        {"season": e.season, "episode": e.episode, "title": e.title, "air_date": e.air_date,
                 "overview": _short_overview(getattr(e, "overview", None) or getattr(e, "summary", None))}
                        for e in eps
                    ]
                else:
                    # int, not str: every other producer of show_data["year"]
                    # (TMDbResult.year, TVMazeShow.year) is an int, and the
                    # scoring metrics subtract it from the file's year. A
                    # string here raised TypeError inside year_match and 500'd
                    # the whole match — reachable whenever a show picked BY ID
                    # met files that carry a year, i.e. the manual-override
                    # flow doing its job.
                    _first_air = show_details.get("first_air_date") or ""
                    _show_year = int(_first_air[:4]) if _first_air[:4].isdigit() else None
                    show_data = {"id": pick_show_id, "name": show_details.get("name"), "original_name": show_details.get("original_name"), "year": _show_year, "poster": f"https://image.tmdb.org/t/p/w154{show_details.get('poster_path')}" if show_details.get("poster_path") else None, "source": "tmdb", "imdb_id": await _tmdb_imdb_id(pick_show_id)}
                    eps, failed = await _fetch_seasons(
                        pick_show_id, show_details.get("seasons") or [])
                    episodes_data.extend(eps)
                    failed_seasons.update(failed)

                # Remember the pick — but only a pick this request actually
                # carried. Re-saving an alias hit would rewrite its timestamp
                # on every match and, worse, make a wrong alias self-renewing.
                if sel_show_id and show_data and show_data.get("name"):
                    _remember_pick(group_name, detected_media, year, {
                        "media": "series",
                        "datasource": pick_source,
                        "id": show_data["id"],
                        "name": show_data["name"],
                        "year": show_data.get("year"),
                    })
                    # Files a watch rule already held as "ambiguous" are in its
                    # done-set for the life of the process; clear it so the very
                    # next cycle acts on them, which is what "pick it once and
                    # it stays automatic" has to mean.
                    _watch_state.clear()
            else:
                # Search the selected source (progressively-trimmed queries,
                # multi-match check). When it yields NOTHING — zero results or
                # a source error — silently try the other TV source before
                # reporting "No results". The primary source always wins when
                # it returns anything, including the disambiguation prompt;
                # the fallback never second-guesses a found show.
                (show_data, episodes_data, failed_seasons,
                 episodes_fetch_error, needs_sel) = await _find_series(
                    req.datasource, group_name, year, outcome)
                if needs_sel:
                    defer_selection(needs_sel, group_files, group_token)
                    continue

                if show_data is None:
                    other = "tvmaze" if req.datasource == "tmdb" else "tmdb"
                    # tmdb needs a key; tvmaze is keyless and always available.
                    if other == "tvmaze" or tmdb.enabled:
                        fallback_tried = other
                        (fb_show, fb_eps, fb_failed,
                         fb_eps_err, fb_sel) = await _find_series(
                            other, group_name, year, outcome)
                        # The fallback's own ambiguity IS offered now: the
                        # prompt carries the source its candidate ids belong
                        # to, and the pick comes back with it
                        # (selected_show_source), so the follow-up queries the
                        # provider that produced the id. It used to be
                        # discarded, because a re-request assumed
                        # req.datasource and would have fetched the wrong show.
                        if fb_show is None and fb_sel:
                            defer_selection(fb_sel, group_files, group_token)
                            continue
                        if fb_show is not None:
                            fb_show["fallback_source"] = other
                            show_data, episodes_data = fb_show, fb_eps
                            failed_seasons = fb_failed
                            episodes_fetch_error = fb_eps_err

            # Surface fetch failures in the match status line too (first one
            # wins, matching the _cascade_search convention above). Attribute
            # them to the source that actually served this show — the
            # fallback's failures are not the primary's.
            eff_source = ((show_data or {}).get("fallback_source")
                          or (show_data or {}).get("source")
                          # A pick's id belongs to its own provider, so when
                          # ITS fetch is what failed the request's datasource
                          # is the wrong thing to blame.
                          or pick_source
                          or req.datasource)
            if failed_seasons:
                first_sn = sorted(failed_seasons)[0]
                source_errors.setdefault(
                    eff_source,
                    f"season {first_sn} fetch failed: {failed_seasons[first_sn]}",
                )
            if episodes_fetch_error:
                source_errors.setdefault(
                    eff_source, f"episode list fetch failed: {episodes_fetch_error}"
                )

            # Match each file to an episode.
            # Build O(1) lookup indexes once per show and assign absolute numbers
            # so exact SxxExx / absolute matches don't need a full scan+score.
            template = req.template or TEMPLATES["series"]
            se_index, abs_index, date_index, numbering = _index_episodes(episodes_data)
            # An alternate order (FEAT-012) applies only where one has been
            # activated for THIS show, so aired order stays the default. It
            # rewrites the position before any lookup: the whole point is
            # that the file's numbering is in a different order, so matching
            # it against the aired index first is the bug.
            active_order = (episode_orders.active_order(eff_source, show_data["id"])
                            if show_data else None)
            for f in group_files:
                best_ep = None
                fs, fe = f.get("season"), f.get("episode")
                fabs = f.get("absolute")
                unmapped = False
                order_applied = False

                if active_order is not None:
                    mapped = episode_orders.remap(active_order, fs, fe, fabs)
                    if mapped is None:
                        # Falling back to the aired order here would be the
                        # silent guess the map exists to remove, so the file
                        # is held and the reason says which order missed it.
                        unmapped = True
                    else:
                        fs, fe = mapped
                        fabs = None
                        order_applied = True

                # These only pick the episode. How confident the match is
                # comes from _episode_confidence below, for every route alike:
                # an exact S01E01 exists in every show, so finding it says
                # nothing about whether this is the right show.
                if unmapped:
                    pass
                elif fs is not None and fs in failed_seasons:
                    # This file's season never downloaded. Don't let the
                    # cascade fallback "match" it to an episode from another
                    # season at a junk score — fall through unmatched so the
                    # truthful season-failure reason below is what the user
                    # sees.
                    pass
                elif fs is not None and fe is not None and (fs, fe) in se_index:
                    best_ep = se_index[(fs, fe)]
                elif fabs is not None and fabs in abs_index:
                    best_ep = abs_index[fabs]
                elif f.get("date") and f["date"] in date_index:
                    # Air-date hit (daily shows: Show.YYYY.MM.DD.mkv).
                    best_ep = date_index[f["date"]]
                elif (adj_ep := _adjacent_date_episode(f.get("date"), date_index)) is not None:
                    # Tolerant air-date hit (±1 day, timezone skew); the
                    # matcher's date metric scores it 0.9 so exact dates stay
                    # preferred.
                    best_ep = adj_ep
                elif fabs is not None and numbering["missing"] is not None:
                    # The file is numbered by absolute ordinal and the ordinals
                    # are not knowable: a season before this one never arrived,
                    # so every number after it is shifted. Air dates and
                    # explicit season/episode pairs above are unaffected and
                    # were already tried; guessing from the title alone is
                    # exactly how 01 became S02E01, so hold the file and say
                    # which season is missing.
                    pass
                else:
                    # Within one show the title evidence is the same for every
                    # episode, so the episodes are ranked on all the evidence.
                    best_evidence = 0
                    for ep in episodes_data:
                        evidence = _episode_confidence(f, show_data, ep)["evidence"]
                        if evidence > best_evidence:
                            best_evidence = evidence
                            best_ep = ep

                if best_ep and show_data:
                    confidence = _episode_confidence(f, show_data, best_ep)
                    bindings = {
                        "n": show_data["name"],
                        "y": show_data.get("year", ""),
                        "s": best_ep["season"],
                        "e": best_ep["episode"],
                        "e_end": f.get("episode_end"),
                        "t": _range_title(best_ep, f.get("episode_end"), se_index),
                        "d": best_ep.get("air_date", ""),
                        # The file's own absolute number is how anime releases
                        # are numbered; the provider's is a computed ordinal.
                        # Without this the Anime preset rendered {absolute} as
                        # nothing in a real rename while the live preview —
                        # which HAS bound it all along — promised otherwise.
                        "absolute": f.get("absolute") or best_ep.get("absolute") or "",
                        "source": f.get("source", ""),
                        "vf": f.get("video_format", ""),
                        "group": f.get("group", ""),
                        "codec": f.get("codec") or "",
                        "audio": f.get("audio") or "",
                        "edition": f.get("edition") or "",
                        "part": f.get("part") or "",
                        # " - Part 2" or empty, so one template serves split
                        # and single-file releases alike.
                        "partN": f" - Part {f['part']}" if f.get("part") else "",
                        "id": show_data["id"],
                        # eff_source is F13-aware: after a tmdb→tvmaze
                        # fallback the id is TVmaze-internal and must NOT be
                        # emitted as a tmdbid. TVmaze ids are never imdb/tmdb.
                        "tmdbid": show_data["id"] if eff_source == "tmdb" else "",
                        # Was hardcoded empty: TMDb keeps external ids off the
                        # /tv record and nobody asked for them, so every
                        # "[imdbid-…]" hint the README advertises collapsed to
                        # nothing for TV while working for films.
                        "imdbid": show_data.get("imdb_id") or "",
                    }
                    original = Path(f["path"])
                    try:
                        new_path = build_new_path(original, template, bindings,
                                                  _plan_base(original, out_base, True))
                    except EmptyName as exc:
                        # The match itself worked; the template names nothing
                        # for this file. Said once, on the row, instead of a
                        # rename onto the destination DIRECTORY.
                        results.append({
                            "original": f["path"], "filename": f["filename"],
                            "new_path": None, "new_name": None, "preview": None,
                            "score": 0, "matched": False, "metadata": None,
                            "reason": str(exc),
                        })
                        continue
                    results.append({
                        "original": f["path"],
                        "filename": f["filename"],
                        "new_path": str(new_path),
                        "new_name": new_path.name,
                        "preview": _plan_preview(new_path, True),
                        "naming": _naming_snapshot(
                            bindings, _plan_base(original, out_base, True), template),
                        **_score_fields(confidence),
                        "matched": True,
                        # Series twin of the movie flag above: set when the
                        # show was chosen by id (disambiguation dialog or
                        # Search metadata), not found by title search.
                        #
                        # An episode supplied by an activated order counts the
                        # same way. The score is deliberately honest — the
                        # filename's own numbering disagrees with the episode
                        # the map chose, which is the entire reason the map
                        # exists — but the SELECTION reflects a decision, so
                        # the confidence gate must not silently undo it.
                        "pinned": show_pinned or order_applied,
                        "metadata": {
                            "show": show_data.get("name"),
                            "show_year": show_data.get("year"),
                            "season": best_ep["season"],
                            "episode": best_ep["episode"],
                            "title": best_ep.get("title"),
                            # The joined span title for a multi-episode file,
                            # when it differs from the anchor's. Re-planning
                            # under a new template has no provider to walk the
                            # span with, so without this stored value an
                            # E01E02 file re-rendered with only the FIRST
                            # episode's title — a different name from the one
                            # the match showed.
                            "range_title": (bindings["t"]
                                            if bindings["t"] != best_ep.get("title")
                                            else None),
                            "overview": best_ep.get("overview") or "",
                            "air_date": best_ep.get("air_date") or "",
                            "poster": show_data.get("poster"),
                            # Same values the template bindings use — the .nfo
                            # writer needs them and they were being dropped.
                            "tmdbid": bindings["tmdbid"],
                            "imdbid": bindings["imdbid"],
                            # Which provider actually supplied this show —
                            # differs from req.datasource after a fallback.
                            "datasource": show_data.get("fallback_source") or req.datasource,
                            "fallback": bool(show_data.get("fallback_source")),
                            # Addresses the show for an episode-order map, and
                            # is the only id a TVmaze match has (its tmdbid is
                            # deliberately empty — see F13).
                            "show_id": str(show_data["id"]),
                            # Which order produced this name. History stores
                            # `metadata` with the rename, so "why is this file
                            # called that?" stays answerable after the map has
                            # been edited or deleted.
                            "episode_order": ({"name": active_order["name"],
                                               "version": active_order["version"]}
                                              if active_order else None),
                        },
                    })
                else:
                    # Why did this series file fail? Distinguish "season failed
                    # to download" / "episode list failed" / "show found but no
                    # episode fit" / "source errored" / "key missing" /
                    # "genuinely no results".
                    if unmapped:
                        number = f.get("episode") or f.get("absolute") or 0
                        position = (episode_orders.format_position(f["season"], number)
                                    if f.get("season") is not None
                                    else f"Absolute episode {number}")
                        reason = (
                            f"{position} is not in the \"{active_order['name']}\" episode "
                            f"order (version {active_order['version']}) activated for "
                            f"{show_data['name'] if show_data else 'this show'}. Add it to "
                            f"the order, or switch the show back to aired order."
                        )
                    elif fs is not None and fs in failed_seasons:
                        reason = (
                            f"Season {fs} could not be loaded from "
                            f"{eff_source} ({failed_seasons[fs]})"
                        )
                    elif fabs is not None and numbering["missing"] is not None:
                        gap = numbering["missing"]
                        detail = failed_seasons.get(gap)
                        reason = (
                            f"Absolute episode {fabs} cannot be placed: season {gap} "
                            f"is missing from {eff_source}"
                            + (f" ({detail})" if detail else "")
                            + f", and absolute numbering counts up from season 1. "
                              f"Match again once that season loads."
                        )
                    elif show_data and episodes_fetch_error:
                        reason = (
                            f"Episode list could not be loaded from "
                            f"{eff_source} ({episodes_fetch_error})"
                        )
                    elif show_data:
                        reason = f"No episode match in '{show_data.get('name', group_name)}'"
                    elif episodes_fetch_error:
                        # The chosen show could not be fetched at all. Without
                        # this the chain fell through to "no results" or "add a
                        # key", neither of which is what happened.
                        reason = (f"'{pick_show_name or group_name}' could not be "
                                  f"loaded from {eff_source}: {episodes_fetch_error}")
                    elif req.datasource in source_errors:
                        reason = f"{req.datasource} error: {source_errors[req.datasource]}"
                        if fallback_tried:
                            reason += (
                                f"; fallback {fallback_tried} also failed: {source_errors[fallback_tried]}"
                                if fallback_tried in source_errors
                                else f"; fallback {fallback_tried} found nothing"
                            )
                    elif req.datasource == "tmdb" and not tmdb.enabled:
                        reason = "TMDb key not configured — add it in Settings"
                        if fallback_tried:
                            reason += " (tvmaze fallback found nothing)"
                    else:
                        reason = f"No results for '{group_name}'"
                        if fallback_tried:
                            reason += f" (also tried {fallback_tried})"
                    results.append({
                        "original": f["path"],
                        "filename": f["filename"],
                        "new_path": None,
                        "new_name": None,
                        "preview": None,
                        "score": 0,
                        "matched": False,
                        "metadata": None,
                        "reason": reason,
                    })

        elif media_type == "movie":
            # ── Gather candidates from every configured source, then rank ──────
            # Rather than source-priority (TMDB unless empty), we merge TMDB and
            # OMDb results and let the confidence score pick the best across both. This
            # helps obscure / foreign / adult titles one source may miss. Each
            # source uses the trimmed-query fallback so a noisy name still hits.
            movie_candidates: list = []  # list of dicts with unified shape

            # ── Exact-id mode (movie twin of selected_show_id) ─────────────
            # The disambiguation dialog and the manual Search-metadata pick
            # re-request with the chosen id: fetch that one record and let the
            # normal scoring/binding pipeline run over it, so {tmdbid}/
            # {imdbid}/{y}/score_detail all come out real.
            pick_movie_id = sel_movie_id
            pick_movie_source = sel_movie_source
            movie_pinned = bool(sel_movie_id and sel_movie_source)
            if not pick_movie_id and alias and alias["media"] == "movie":
                pick_movie_id = str(alias["id"])
                pick_movie_source = alias["datasource"]
                movie_pinned = alias_exact

            exact_pick = bool(pick_movie_id and pick_movie_source)
            if exact_pick:
                try:
                    if pick_movie_source == "tmdb":
                        if not tmdb.enabled:
                            raise RuntimeError("TMDb key not configured")
                        mid = int(pick_movie_id)
                        details = await cached(
                            ("tmdb", "movie", mid),
                            lambda: with_retry(lambda: tmdb.get_movie_details(mid)))
                        rd = details.get("release_date") or ""
                        movie_candidates = [{
                            "title": details.get("title", ""),
                            "original_title": details.get("original_title", ""),
                            "year": int(rd[:4]) if len(rd) >= 4 and rd[:4].isdigit() else None,
                            "poster": (f"https://image.tmdb.org/t/p/w154{details.get('poster_path')}"
                                       if details.get("poster_path") else None),
                            "overview": _short_overview(details.get("overview")),
                            "id": details["id"],
                            "source": "tmdb",
                        }]
                    else:
                        r = await omdb.get_by_imdb_id(pick_movie_id)
                        movie_candidates = [] if r is None else [{
                            "title": r.title,
                            "original_title": r.title,
                            "year": r.year,
                            "poster": r.poster_url,
                            "overview": _short_overview(r.overview),
                            "id": r.imdb_id,
                            "source": "omdb",
                        }]
                except Exception as exc:
                    source_errors.setdefault(
                        pick_movie_source, _sanitize_error(exc))
                    movie_candidates = []

                # Remember an explicit pick only — see the series branch.
                if sel_movie_id and movie_candidates:
                    _remember_pick(group_name, detected_media, year, {
                        "media": "movie",
                        "datasource": pick_movie_source,
                        "id": movie_candidates[0]["id"],
                        "name": movie_candidates[0]["title"],
                        "year": movie_candidates[0].get("year"),
                    })
                    _watch_state.clear()

            if not exact_pick and tmdb.enabled:
                tmdb_results, errs = await _cascade_search(
                    lambda q, y: cached(("tmdb", "search_movie", q, y),
                                        lambda: tmdb.search_movie(q, y)),
                    group_name, year,
                )
                if errs:
                    source_errors.setdefault("tmdb", errs[0])
                for r in tmdb_results:
                    movie_candidates.append({
                        "title": r.title,
                        "original_title": r.original_title,
                        "year": r.year,
                        "poster": r.poster_url_small,
                        "overview": _short_overview(r.overview),
                        "id": r.id,
                        "source": "tmdb",
                    })

            if not exact_pick and omdb.enabled:
                omdb_results, errs = await _cascade_search(
                    lambda q, y: cached(("omdb", "search_movie", q, y),
                                        lambda: omdb.search_movie(q, y)), group_name, year,
                )
                if errs:
                    source_errors.setdefault("omdb", errs[0])
                for r in omdb_results:
                    movie_candidates.append({
                        "title": r.title,
                        "original_title": r.title,   # OMDb doesn't split original_title
                        "year": r.year,
                        "poster": r.poster_url,
                        # OMDb SEARCH results carry no plot (only the tt-ID
                        # lookup does) — empty, no extra API calls.
                        "overview": _short_overview(r.overview),
                        "id": r.imdb_id,
                        "source": "omdb",
                    })

            # De-duplicate candidates that appear in both sources (same title+year);
            # keep the first (TMDB, which carries richer metadata + poster).
            deduped: list = []
            seen_keys: set = set()
            for c in movie_candidates:
                key = ((c.get("title") or "").strip().lower(), c.get("year"))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                deduped.append(c)
            movie_candidates = deduped

            # ── Remake disambiguation ──────────────────────────────────────
            # A file with NO year whose candidates contain ≥2 same-titled
            # entries with different years ("The Thing" 1982/2011) would
            # auto-pick a guess. Prompt instead — same needs_selection shape
            # the series path uses, tagged media:"movie" so the dialog's
            # Select re-requests with selected_movie_id. Files that carry a
            # year never prompt: the year metric already disambiguates them.
            # Plausibility floor: the shared title must actually resemble the
            # filename (>= review threshold) — the trimmed-query cascade can
            # surface remake pairs of some barely-related title for junk
            # names, and prompting for those would be noise (they'd score
            # under the gate anyway).
            if not exact_pick and group_files and group_files[0].get("year") is None:
                by_title: dict[str, list] = {}
                for c in movie_candidates:
                    by_title.setdefault(normalize(c.get("title") or ""), []).append(c)
                remake_prompt = None
                for same in by_title.values():
                    if (len(same) >= 2
                            and len({c.get("year") for c in same}) >= 2
                            and name_similarity(group_name, same[0].get("title") or "")
                                >= _thresholds()[1]):
                        remake_prompt = {
                            "needs_selection": True,
                            "media": "movie",
                            "group_name": group_name,
                            "candidates": [
                                {"id": c["id"], "name": c["title"], "year": c.get("year"),
                                 "poster": c.get("poster"),
                                 "overview": c.get("overview") or "",
                                 "status": "", "genres": [],
                                 "datasource": c["source"]}
                                for c in same[:10]
                            ],
                        }
                        break
                if remake_prompt:
                    defer_selection(remake_prompt, group_files, group_token)
                    continue

            template = req.template or TEMPLATES["movie"]
            for f in group_files:
                best_movie: Optional[dict] = None
                best_score = 0.0

                for candidate in movie_candidates:
                    score = _movie_confidence(f, candidate)["score"]
                    if score > best_score:
                        best_score = score
                        best_movie = candidate

                # An explicit pick is a decision, not a guess. The loop above
                # starts at best_score = 0.0 and the score clamps to 0.0
                # (matcher._aggregate), so a picked movie whose real year
                # contradicts a junk year parsed out of the filename scored
                # exactly 0.0, lost to nothing, and fell through to "No close
                # match" — silently discarding the record the user had just
                # chosen by id. Restore it; the honest (low) score is kept so
                # "Why this match" stays truthful about the name/year evidence.
                if exact_pick and best_movie is None and movie_candidates:
                    best_movie = movie_candidates[0]

                if best_movie:
                    collection = ""
                    tmdb_imdb_id = ""
                    if (best_movie["source"] == "tmdb"
                            and _template_needs_movie_details(template)):
                        details = await _tmdb_movie_details(best_movie["id"])
                        collection = ((details.get("belongs_to_collection") or {})
                                      .get("name") or "")
                        tmdb_imdb_id = details.get("imdb_id") or ""

                    confidence = _movie_confidence(f, best_movie)
                    bindings = {
                        "n": best_movie["title"],
                        "y": best_movie.get("year") or "",
                        "t": best_movie["title"],
                        "source": f.get("source", ""),
                        "vf": f.get("video_format", ""),
                        "group": f.get("group", ""),
                        "codec": f.get("codec") or "",
                        "audio": f.get("audio") or "",
                        "edition": f.get("edition") or "",
                        "part": f.get("part") or "",
                        # " - Part 2" or empty, so one template serves split
                        # and single-file releases alike.
                        "partN": f" - Part {f['part']}" if f.get("part") else "",
                        "id": best_movie["id"],
                        "tmdbid": best_movie["id"] if best_movie["source"] == "tmdb" else "",
                        # An OMDb match IS an IMDb id; a TMDb match carries one
                        # on its /movie record, which is fetched above only when
                        # the template asked for it.
                        "imdbid": (best_movie["id"] if best_movie["source"] == "omdb"
                                   else tmdb_imdb_id),
                        # TMDb's franchise name, verbatim — Plex's collection
                        # agent matches on it. {collectionN} adds the trailing
                        # slash so one template serves franchise and standalone
                        # films alike (apply_template collapses the empty case).
                        "collection": collection,
                        "collectionN": f"{collection}/" if collection else "",
                    }
                    original = Path(f["path"])
                    try:
                        new_path = build_new_path(original, template, bindings,
                                                  _plan_base(original, out_base, False))
                    except EmptyName as exc:
                        results.append({
                            "original": f["path"], "filename": f["filename"],
                            "new_path": None, "new_name": None, "preview": None,
                            "score": 0, "matched": False, "metadata": None,
                            "reason": str(exc),
                        })
                        continue
                    results.append({
                        "original": f["path"],
                        "filename": f["filename"],
                        "new_path": str(new_path),
                        "new_name": new_path.name,
                        "preview": _plan_preview(new_path, False),
                        "naming": _naming_snapshot(
                            bindings, _plan_base(original, out_base, False), template),
                        **_score_fields(confidence),
                        "matched": True,
                        # The user picked this exact record by id (movie
                        # disambiguation dialog or Search metadata). The score
                        # stays honest, but the UI must not treat a pinned row
                        # as a weak guess and gate it out of the rename batch.
                        "pinned": movie_pinned,
                        "metadata": {
                            "title": best_movie["title"],
                            "original_title": best_movie.get("original_title") or "",
                            "collection": collection,
                            # The series metadata has always carried this; the
                            # movie one did not, so a film's history row could
                            # not say which provider decided it.
                            "datasource": best_movie["source"],
                            "year": best_movie.get("year"),
                            "overview": best_movie.get("overview") or "",
                            "poster": best_movie.get("poster"),
                            "tmdbid": bindings["tmdbid"],
                            "imdbid": bindings["imdbid"],
                        },
                    })
                else:
                    # Why did this movie fail? Merge errors from both sources.
                    src_errs = "; ".join(
                        f"{s} error: {e}" for s, e in source_errors.items()
                        if s in ("tmdb", "omdb")
                    )
                    if movie_candidates:
                        reason = f"No close match for '{group_name}'"
                    elif src_errs:
                        reason = src_errs
                    elif not tmdb.enabled and not omdb.enabled:
                        reason = "No metadata source configured — add an API key in Settings"
                    else:
                        reason = f"No results for '{group_name}'"
                    results.append({
                        "original": f["path"],
                        "filename": f["filename"],
                        "new_path": None,
                        "new_name": None,
                        "preview": None,
                        "score": 0,
                        "matched": False,
                        "metadata": None,
                        "reason": reason,
                    })
        else:
            for f in group_files:
                results.append({
                    "original": f["path"],
                    "filename": f["filename"],
                    "new_path": None,
                    "new_name": None,
                    "preview": None,
                    "score": 0,
                    "matched": False,
                    "metadata": None,
                    "reason": "Could not detect series/movie from filename",
                })

    # A cancel leaves files with no result at all. They are reported as
    # unmatched with a truthful reason rather than silently missing from a
    # response the UI renders row-per-file.
    if prog.get("cancel_requested"):
        seen_paths = {r["original"] for r in results}
        for f in req.files:
            if f["path"] in seen_paths:
                continue
            results.append({
                "original": f["path"], "filename": f["filename"],
                "new_path": None, "new_name": None, "preview": None,
                "score": 0, "matched": False, "metadata": None,
                "reason": "Cancelled before matching",
            })

    # Round two produced ordinary results for files that happen to be
    # subtitles: give them back their language tag (the template rendered a
    # video name) and the flag the frontend gates on. Paired subtitles already
    # carry both and are skipped by the is_subtitle check.
    for r in results:
        if r.get("is_subtitle") or not r.get("matched") or not r.get("new_path"):
            continue
        original = Path(r["original"])
        if not is_subtitle_file(original):
            continue
        new_path = Path(r["new_path"])
        tag = normalize_subtitle_tag(extract_subtitle_lang_tag(original))
        if tag:
            # Same byte budget build_new_path applies — the tag is appended
            # after truncation, so it has to be reserved for explicitly.
            stem = truncate_component(
                new_path.stem, reserve=len((tag + new_path.suffix).encode("utf-8")))
            new_path = new_path.with_name(stem + tag + new_path.suffix)
        r["new_path"] = str(new_path)
        r["new_name"] = new_path.name
        r["preview"] = new_path.name
        r["is_subtitle"] = True

    # Detect conflicts. The match does not know the action, so these are
    # judged as a move or copy would see them; the UI re-plans with the chosen
    # action through /api/plan before it renames, and that is the list it acts
    # on.
    files_by_path = {f["path"]: f for f in req.files}
    planned = [{"original": r["original"], "new_path": r["new_path"]}
               for r in results if r["matched"] and r["new_path"]]
    conflicts = _decorate_conflicts(
        planner.find_conflicts(planned, RenameAction.MOVE), files_by_path)

    response = {"results": results, "conflicts": conflicts,
                "source_errors": source_errors,
                # Classified failures for a caller that has to act on them:
                # a revoked key is not an outage is not an empty result.
                "provider_failures": outcome["provider_failures"]}
    if selections:
        # Every question, plus the FIRST one at the top level for clients that
        # read a single prompt there (the CLI, older pages). Either way the
        # other groups' results are in `results` — nothing is thrown away.
        response.update(selections[0])
        response["selections"] = selections
    return response


# ─── Rename Endpoint ───────────────────────────────────────────────────

# Album art a ripper leaves beside the tracks. Not media, so the scanner never
# lists it — and when the tracks move to {artist}/{album}/ it is left behind in
# a folder that is then pruned away.
ART_FILENAMES = ("cover.jpg", "cover.png", "folder.jpg", "folder.png",
                 "front.jpg", "front.png", "albumart.jpg")


def _move_album_art(operations: list, results: list, action: RenameAction,
                    batch_id: str) -> list:
    """Move album art after the last track leaves its folder. Returns history
    entries for whatever moved, so undo puts it back.

    Deliberately narrow. The user selected tracks, not this file, so it travels
    only when:
      * the action is MOVE (a copy or a link leaves the source album intact),
      * this batch emptied the folder of audio — art beside tracks that stayed
        put belongs to those tracks,
      * the destination has no art of its own — never overwrite.
    A failure here is logged into the entry and never touches a track's result:
    the music is already where the user asked for it.
    """
    if action != RenameAction.MOVE:
        return []

    moved_from: dict[Path, Path] = {}
    for op, result in zip(operations, results):
        if not result.get("success"):
            continue
        source = Path(op["original"])
        if source.suffix.lower() in AUDIO_EXTENSIONS:
            moved_from.setdefault(source.parent, Path(result["destination"]).parent)

    entries = []
    for source_dir, dest_dir in moved_from.items():
        if source_dir == dest_dir:
            continue
        try:
            if any(child.is_file() and child.suffix.lower() in AUDIO_EXTENSIONS
                   for child in source_dir.iterdir()):
                continue    # tracks stayed behind; the art belongs to them
        except OSError:
            continue

        for name in ART_FILENAMES:
            art = source_dir / name
            destination = dest_dir / name
            # describe_path, not exists(): a link the user left at cover.jpg
            # reads as free and the move would replace it. permits(): the
            # destination folder came from a renamed track, so it is checked
            # like any other write rather than trusted for being derived.
            if (not art.is_file() or describe_path(destination) is not None
                    or not scope.permits(destination) or not scope.permits(art)):
                continue
            error = None
            try:
                dest_dir.mkdir(parents=True, exist_ok=True)
                # Same no-clobber commit the rename actions use — the art a
                # user curated at the destination is never overwritten, not
                # even by a writer that appeared since the check above.
                commit_to(destination, lambda: shutil.move(str(art), str(destination)))
            except OSError as exc:
                error = str(exc)
            entries.append(HistoryEntry(
                id=str(uuid.uuid4()),
                timestamp=datetime.now().isoformat(),
                action=RenameAction.MOVE.value,
                original=str(art),
                destination=str(destination),
                success=error is None,
                error=error,
                batch_id=batch_id,
                identity=describe_path(destination) if error is None else None,
            ))
    return entries


# What a history entry may keep from a match result. Bounded on purpose: the
# metadata dict comes back from the browser, and the log holds 1000 of them.
# The naming snapshot's schema. Bumped when the SHAPE changes, so a reapply
# can refuse a record it does not understand instead of guessing at it.
NAMING_SNAPSHOT_VERSION = 1
# Bindings are provider text and file tags; the same bound on each value the
# metadata record uses, for the same reason — 1000 entries of unbounded dicts
# is a disk-filler on a NAS.
MAX_SNAPSHOT_VALUES = 40


def _naming_snapshot(bindings: dict, base: Path, template: str) -> dict:
    """What this name was rendered from, as a record that can reproduce it.

    `metadata` is the audit record of the MATCH, and it was also being used as
    the input to a re-apply — so everything naming used but matching never
    stored (the quality tags and release group from the file, the episode
    range, the part number, the album actually chosen over the provider's)
    silently vanished from a re-rendered name. This keeps the resolved
    bindings instead of trying to rebuild them.
    """
    kept: dict = {}
    for key, value in list(bindings.items())[:MAX_SNAPSHOT_VALUES]:
        if value is None or value == "":
            continue
        if isinstance(value, str):
            kept[key] = value[:MAX_HISTORY_TEXT]
        elif isinstance(value, (int, float, bool)):
            kept[key] = value
    return {
        "version": NAMING_SNAPSHOT_VERSION,
        "bindings": kept,
        # Where those bindings were rooted. Re-applying used the saved
        # destination's PARENT, so a folder template re-created the folders the
        # file was already in: Show/Season 1/Show/Season 1/file.
        "base": str(base),
        "template": _bounded_text(template),
        # The action is not known here — the match renders a layout, the user
        # picks the action afterwards — so _rename_sync stamps it on the way
        # into history, where it IS known.
    }


HISTORY_METADATA_KEYS = (
    "show", "title", "original_title", "year", "show_year", "season", "episode",
    "air_date", "overview", "tmdbid", "imdbid", "collection", "datasource",
    "artist", "album", "track",
)
MAX_HISTORY_TEXT = 500
MAX_HISTORY_OVERVIEW = 300


def _bounded_text(value, limit: int = MAX_HISTORY_TEXT) -> Optional[str]:
    if not isinstance(value, str) or not value:
        return None
    return value[:limit]


def _bounded_confidence(value) -> Optional[float]:
    try:
        return round(min(1.0, max(0.0, float(value))), 3)
    except (TypeError, ValueError):
        return None


def _stamped_naming(naming, action: RenameAction) -> Optional[dict]:
    """The operation's naming snapshot with this run's action recorded.

    Re-bounded here rather than trusted: the dict round-trips through the
    browser, and every other field on a history row is bounded on the way in.
    """
    if not isinstance(naming, dict):
        return None
    bindings = naming.get("bindings")
    if not isinstance(bindings, dict):
        return None
    base = naming.get("base")
    return {
        "version": naming.get("version") or NAMING_SNAPSHOT_VERSION,
        "bindings": {
            key: (value[:MAX_HISTORY_TEXT] if isinstance(value, str) else value)
            for key, value in list(bindings.items())[:MAX_SNAPSHOT_VALUES]
            if isinstance(value, (str, int, float, bool))
        },
        "base": _bounded_text(base) if isinstance(base, str) else None,
        "template": _bounded_text(naming.get("template")),
        "action": action.value,
    }


def _history_metadata(meta) -> Optional[dict]:
    """The known keys of a match's metadata, truncated. Unknown keys are
    dropped rather than stored: this is an audit record, not a scratchpad."""
    if not isinstance(meta, dict):
        return None
    kept: dict = {}
    for key in HISTORY_METADATA_KEYS:
        value = meta.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, str):
            kept[key] = value[:MAX_HISTORY_OVERVIEW if key == "overview" else MAX_HISTORY_TEXT]
        elif isinstance(value, (int, float, bool)):
            kept[key] = value
    return kept or None


def _group_key(f: dict) -> tuple:
    """(title, detected media type, year) — the unit a search, a prompt and a
    pick apply to."""
    year = f.get("year")
    return (f.get("clean_name", "unknown"), f.get("media_type", "unknown"),
            year if isinstance(year, int) else None)


def _validate_plan(operations: list, action: Optional[RenameAction] = None) -> None:
    """Check every operation before the first one runs, or raise ValueError.

    The worker used to read `op["original"]` inside its mutating loop, so a
    malformed item halfway down the list was discovered with half the batch
    already moved — and the KeyError escaped before the history entries for
    those moves could be returned. The whole plan is checkable up front, and
    the only safe time to refuse is while the library is still untouched.

    The HTTP models reject this shape too, one layer earlier. This is the
    invariant for the worker itself, which the CLI and the watcher also call.
    """
    for index, op in enumerate(operations):
        if not isinstance(op, dict):
            raise ValueError(f"Operation {index + 1} is not an object")
        for key in ("original", "new_path"):
            value = op.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"Operation {index + 1} of {len(operations)} has no usable "
                    f"'{key}', so nothing was renamed. Re-run the match for this "
                    f"batch.")
        # The deployment's path policy, for the whole plan, before anything
        # moves. execute_rename checks again at the commit — this one is here
        # so a batch with one out-of-root operation is refused outright
        # instead of half-applied. A no-op unless the scope flag is set.
        require_pair(op["original"], op["new_path"],
                     f"Operation {index + 1} of {len(operations)}")
    # A plan that sends two files to one place is not a plan the commit can
    # honour: the first would land and the second be refused, leaving a batch
    # half-applied. Judged on EFFECTIVE paths — two RENAMEs of different files
    # to the same name only collide if they sit in the same folder. Every
    # caller that builds a plan (the UI, the CLI, a watch rule) checks this
    # through app/core/planner.py first; this is the invariant underneath.
    if action is not None:
        duplicates = planner.duplicate_destinations(operations, action)
        if duplicates:
            first = duplicates[0]
            raise ValueError(
                f"{len(first['files'])} operations would rename to "
                f"{Path(first['destination']).name}, so nothing was renamed. "
                f"Resolve the conflict and try again.")


def _rename_sync(operations: list, action: RenameAction, batch_id: str,
                 progress: dict = None, protect_dir: Optional[Path] = None,
                 journal: Optional[Journal] = None,
                 library: Optional[FileLock] = None) -> tuple:
    """Blocking rename loop — runs in a worker thread via asyncio.to_thread so
    a multi-GB copy or cross-device move never freezes the event loop (the
    same bug class as the v1.3.0 scan freeze; it also starved the Docker
    HEALTHCHECK into marking the container unhealthy). Updates the
    rename_progress snapshot before each operation so the UI can render
    'Renaming 3/12: file…' while the copy runs.

    `journal` makes the batch recoverable: each operation is recorded before
    and after it touches the filesystem, so an interruption leaves something
    for RenameHistory.recover() to reconcile. Every renaming entry point
    passes `history.journal`; the default records nothing, which is only for
    callers with nothing to recover (tests driving this loop directly).

    `library` is the cross-process claim on the data directory this batch
    renames for. The in-process coordinator cannot see the CLI or a second
    desktop instance, so without it two processes interleave batches; with it
    the second is told the library is busy. Default None: no claim, for
    callers with nothing to contend with (tests driving this loop directly).

    Raises ValueError for a malformed plan, OSError when the journal cannot be
    written, and Busy when another process holds the library — all three
    before any file is touched.
    """
    prog = rename_progress if progress is None else progress
    _validate_plan(operations, action)
    if library is not None:
        with library.hold(LIBRARY_LOCK_TIMEOUT, "rename"):
            return _rename_locked(operations, action, batch_id, prog,
                                  protect_dir, journal)
    return _rename_locked(operations, action, batch_id, prog, protect_dir, journal)


def _rename_locked(operations: list, action: RenameAction, batch_id: str,
                   prog: dict, protect_dir: Optional[Path],
                   journal: Optional[Journal]) -> tuple:
    """The batch itself, with the library already claimed. Split out so the
    claim is one `with` instead of an indent level around 90 lines."""
    # A dry run has nothing to recover, and journalling it would make a
    # read-only data directory refuse a preview that changes nothing.
    recording = journal is not None and action != RenameAction.TEST
    recorder = journal if recording else Journal(None)
    # The gate: if the data directory cannot take this line, it cannot take
    # the record of what follows either, so the batch stops here — with the
    # library exactly as the user left it.
    recorder.plan(batch_id, action.value, len(operations))
    results = []
    history_entries = []
    # Source parents a MOVE emptied, pruned AFTER the whole batch — a folder
    # is only empty once its last selected file has left, so per-op ordering
    # can't strand it. MOVE only: KEEPLINK leaves a symlink at the original
    # path (folder not empty by design); RENAME/COPY/links never empty one.
    # Dedupe keyed by parent path; one dest kept for ancestor computation.
    prune_candidates: dict = {}

    # Set when the journal stops accepting lines mid-batch: the loop ends
    # rather than carrying on with mutations it cannot record.
    unrecordable: Optional[str] = None
    # Set when the client asked to stop; reported like any other outcome.
    cancelled_after: Optional[int] = None

    for op in operations:
        if prog.get("cancel_requested"):
            # Between operations only: the one in flight is never interrupted,
            # because a half-copied file is worse than a long wait. Everything
            # already done keeps its history row and stays undoable.
            cancelled_after = len(results)
            break

        source = Path(op["original"])
        dest = Path(op["new_path"])

        prog["current"] += 1
        prog["file"] = source.name

        # The id is minted before the work so the "started" line can name the
        # operation its outcome will arrive under.
        entry_id = str(uuid.uuid4())
        try:
            recorder.started(batch_id, entry_id, str(source), str(dest))
        except OSError as exc:
            unrecordable = str(exc)
            break

        # A missing source is expressed as a normal failed RenameResult rather
        # than an early `continue`, so it flows through the SAME result +
        # history append as every other outcome below. The old shortcut skipped
        # the history write, which made this the one failure class the audit
        # log never recorded — precisely the class a post-mortem needs.
        if not source.exists():
            result = RenameResult(
                original=source,
                destination=dest,
                action=action,
                success=False,
                error="Source file not found",
            )
        else:
            result = execute_rename(source, dest, action,
                                    replace_existing=bool(op.get("replace_existing")))

        results.append({
            "original": str(result.original),
            "destination": str(result.destination),
            "success": result.success,
            "error": result.error,
            "parked": str(result.parked) if result.parked else None,
            # The content moved, a promised step did not. Reported separately
            # from success and failure so no count claims it was clean.
            "partial": result.partial,
        })

        if (action == RenameAction.MOVE and result.success
                and source.parent != dest.parent):   # same-folder moves: nothing to clean
            prune_candidates.setdefault(str(source.parent), dest)

        # Record in history
        # The displaced file gets its own entry, appended FIRST: undo_batch
        # replays in reverse, so the incoming file moves back out of the way
        # before the parked original is restored on top of it.
        if result.parked is not None:
            parked_entry = HistoryEntry(
                id=str(uuid.uuid4()),
                timestamp=datetime.now().isoformat(),
                action=RenameAction.MOVE.value,
                original=str(result.destination),
                destination=str(result.parked),
                success=True,
                batch_id=batch_id,
                identity=describe_path(result.parked),
            )
            history_entries.append(parked_entry)
            try:
                recorder.finished(batch_id, parked_entry)
            except OSError as exc:
                unrecordable = str(exc)

        entry = HistoryEntry(
            id=entry_id,
            timestamp=datetime.now().isoformat(),
            action=action.value,
            original=str(result.original),
            destination=str(result.destination),
            success=result.success,
            error=result.error,
            batch_id=batch_id,
            # The match's own reasoning, bounded before it is persisted: the
            # dict round-trips through the browser, and 1000 unbounded ones is
            # a disk-filler on a NAS.
            metadata=_history_metadata(op.get("metadata")),
            template=_bounded_text(op.get("template")),
            confidence=_bounded_confidence(op.get("confidence")),
            datasource=_bounded_text(op.get("datasource"), limit=32),
            # Undo authority: what the operation actually did, and to which
            # object. Without these undo can only guess from the filename.
            noop=result.noop,
            identity=result.identity,
            # Which step is still missing, kept with the entry that did the
            # rest: the log is where "why is there no link beside this file?"
            # gets asked, long after the results dialog is gone.
            partial=result.partial,
            # The render inputs, plus the action — which the match could not
            # know, because the user picks it afterwards.
            naming=_stamped_naming(op.get("naming"), action),
        )
        history_entries.append(entry)
        try:
            recorder.finished(batch_id, entry)
        except OSError as exc:
            # The file has already moved; the entry is in history_entries and
            # the caller will save it. Stop before the next one, which would
            # have no record at all.
            unrecordable = str(exc)
            break

    if cancelled_after is not None:
        results.append({
            "original": "", "destination": "", "success": False, "parked": None,
            "error": (f"Stopped at your request after {cancelled_after} of "
                      f"{len(operations)} operations. The rest were not "
                      f"attempted; everything done so far is in History."),
        })

    if unrecordable:
        results.append({
            "original": "", "destination": "", "success": False, "parked": None,
            "error": (f"Stopped after {len(results)} of {len(operations)} "
                      f"operations: CineSort could not record what it was doing "
                      f"({unrecordable}). The rest were not attempted."),
        })

    # Before the prune: art still sitting in the source folder would keep it
    # non-empty, so the walk below would leave an orphaned directory behind.
    art_entries = _move_album_art(operations, results, action, batch_id)
    history_entries.extend(art_entries)
    for art_entry in art_entries:
        try:
            recorder.finished(batch_id, art_entry)
        except OSError:
            pass    # the move is done and the entry is on its way to history

    # Same safety envelope as the undo-side pruning (F10): rmdir()-only walk
    # (can never delete data), at most 3 levels upward, never at/above the
    # common ancestor of source and destination. Best-effort by design.
    # `protect_dir` (watch-folder runs): a directory the walk must never
    # remove — a watch whose move batch empties its own root would otherwise
    # delete the folder it watches and kill the rule.
    for parent_str, dest_path in prune_candidates.items():
        parent = Path(parent_str)
        stop = _common_ancestor(parent, dest_path)
        if protect_dir is not None:
            # Effective stop = whichever of {common ancestor, protected dir}
            # the upward walk reaches FIRST — protecting a dir below the
            # ancestor must not license pruning above the ancestor.
            for p in (parent, *parent.parents):
                if p == stop:
                    break
                if p == protect_dir:
                    stop = protect_dir
                    break
        _prune_empty_dirs(parent, stop)

    return results, history_entries


POSTER_CLIENT_TIMEOUT = 20.0   # whole-request budget for one poster fetch


async def _write_batch_sidecars(operations: list, results: list) -> list[str]:
    """Kodi/Jellyfin .nfo + poster for every operation that actually landed.

    Runs AFTER the rename batch and outside it on purpose: the user's files
    have already moved, so a metadata write or a poster fetch must never be
    able to turn a successful rename into a failed one. Failures are collected
    and reported separately.

    Sequential by design — episodes of one show share a single poster target,
    so the first download populates it and the rest short-circuit on "already
    exists". Concurrency would race that.
    """
    todo = [
        (Path(r["destination"]), op.get("metadata") or {})
        for op, r in zip(operations, results)
        if r.get("success") and op.get("metadata") and not op.get("is_subtitle")
    ]
    if not todo:
        return []

    errors: list[str] = []
    # follow_redirects stays OFF (httpx default): a 30x from an allow-listed
    # poster host is the one way sidecar._check_poster_url could be walked past.
    async with httpx.AsyncClient(
        timeout=POSTER_CLIENT_TIMEOUT,
        headers={"User-Agent": f"CineSort/{__version__}"},
    ) as client:
        for destination, metadata in todo:
            _, errs = await write_sidecars_for(destination, metadata, client)
            errors.extend(errs)
    return errors


@app.post("/api/rename")
async def rename_files(req: RenameRequest):
    """Execute rename operations in a worker thread with live progress."""
    # The models validated every item before this ran; the worker reads plain
    # dicts, which is also what the CLI and the watcher hand it.
    operations = [op.model_dump() for op in req.operations]

    # Scoping check (no-op unless CINESORT_SCOPE_TO_BROWSE_ROOTS=1). BOTH ends
    # of every operation are checked: a destination inside the roots would
    # otherwise still let a caller read a file out of any path on the host,
    # and a source inside them would let it write anywhere. resolve() collapses
    # `..` and symlinks first, so neither can be used to step outside.
    if scope.enforced():
        for op in operations:
            for key, label in (("original", "The source"), ("new_path", "The destination")):
                raw = op.get(key)
                if not raw:
                    continue
                try:
                    scope.require(Path(raw).expanduser().resolve(), label)
                except ValueError as exc:
                    raise HTTPException(status_code=403, detail=str(exc))

    action = RenameAction(req.action)
    # One Rename click = one history batch (drives "Undo all" in the UI).
    batch_id = str(uuid.uuid4())

    # The claim covers the history write and the sidecars too: both still
    # touch the library, and a second batch starting while this one is
    # finishing is exactly the overlap this is here to prevent.
    with _claim("rename", rename_progress) as job:
        results, history_entries = await _run_rename_batch(
            operations, action, batch_id)
        return await _rename_response(action, batch_id, results, history_entries,
                                      operations, req.write_sidecars, job)


async def _run_rename_batch(operations: list, action: RenameAction,
                            batch_id: str) -> tuple:
    """The worker call and its failure translation, with the claim held."""
    rename_progress.update(active=True, current=0, total=len(operations), file="",
                           cancel_requested=False)
    try:
        results, history_entries = await asyncio.to_thread(
            _rename_sync, operations, action, batch_id, None, None,
            history.journal, history.library
        )
    except Busy as exc:
        # Another PROCESS holds the library — the CLI, or a second instance.
        raise HTTPException(status_code=409, detail=str(exc))
    except OutsideRoots as exc:
        # The deployment's path policy, refused at the plan. Same status the
        # request-level check answers with, because it is the same refusal —
        # it just happened to be caught one layer deeper.
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        # Preflight rejection — nothing was touched.
        raise HTTPException(status_code=422, detail=str(exc))
    except OSError as exc:
        # The journal could not be written, so the batch was stopped before it
        # could do anything unrecordable. 507: the data directory is the
        # resource that ran out.
        raise HTTPException(status_code=507, detail=(
            f"CineSort could not record what it was about to do, so nothing was "
            f"renamed: {exc}"))
    finally:
        # Covers success AND an op raising mid-loop — the UI ticker must
        # never keep showing a dead run.
        rename_progress["active"] = False
    return results, history_entries


async def _rename_response(action: RenameAction, batch_id: str, results: list,
                           history_entries: list, operations: list,
                           write_sidecars: bool, job) -> dict:
    # History write stays on the event loop, after the thread finishes —
    # one writer, no thread crossing into the history file.
    if history_entries:
        history.add_batch(history_entries)

    # Dry runs must leave the library byte-identical — no .nfo, no poster.
    sidecar_errors: list[str] = []
    if write_sidecars and action != RenameAction.TEST:
        sidecar_errors = await _write_batch_sidecars(operations, results)

    return {
        "action": action.value,
        "batch_id": batch_id,
        # The run this response belongs to, so a client can cancel its own
        # work and poll progress that is unambiguously its own.
        "job_id": job.id if job is not None else None,
        "sidecar_errors": sidecar_errors,
        "total": len(results),
        # A partial outcome counts as neither: the bytes are where they should
        # be, so it is not a failure, and a step is missing, so reporting it
        # inside `success` would be the false success this split exists to
        # prevent.
        "success": sum(1 for r in results
                       if r["success"] and not r.get("partial")),
        "partial": sum(1 for r in results if r.get("partial")),
        "failed": sum(1 for r in results if not r["success"]),
        "results": results,
    }


# ─── Watch folders (auto-organize) ─────────────────────────────────────
# A background loop polls each enabled watch rule and runs the SAME
# scan → match → rename internals the interactive flow uses — with private
# progress dicts so the interactive snapshots/tickers are never perturbed.
# Only matches at/above the review threshold act; ambiguous groups
# (needs_selection) and everything below the gate are left in place. Every
# run is a normal history batch — undoable from the History modal.

_watch_log: list = []          # ring of {"ts", "folder", "message"}, cap 50
_watch_status: dict = {}       # folder -> {"last_run": iso, "last_result": str}
# Per-folder session state, all three keyed by resolved path:
#   "seen":  {path: {"fingerprint": …, "stable": n}} — the settle check.
#   "done":  {path: fingerprint}  — decided already, for THAT version of the
#            file. A different file at the same path is a new question.
#   "retry": {path: {"fingerprint": …, "attempts": n, "skip": polls}} — a
#            failed operation backs off instead of being forgotten.
# Cleared when the rules are saved (lets users retry after a fix) and on
# restart.
_watch_state: dict = {}
_watch_task = None

# A file is organized only after its fingerprint — size, modification time and
# inode identity — has been unchanged for this many consecutive polls. Size
# alone across two polls accepted a preallocated download and a copy that
# happened to pause for one poll. Passive observation can never PROVE a
# downloader has finished, so the window is a deployment knob.
DEFAULT_WATCH_SETTLE_POLLS = 2
# A failed operation is retried, with the gap doubling each time, and then
# left alone — a permissions problem must not be hammered once a minute, and
# a transient one must not be suppressed until restart.
WATCH_RETRY_LIMIT = 5
WATCH_RETRY_BACKOFF_CAP = 32


def _watch_log_add(folder: str, message: str) -> None:
    _watch_log.append({
        "ts": datetime.now().isoformat(timespec="seconds"),
        "folder": folder,
        "message": message,
    })
    del _watch_log[:-50]
    _watch_status[folder] = {
        "last_run": datetime.now().isoformat(timespec="seconds"),
        "last_result": message,
    }


def _watch_interval() -> float:
    """CINESORT_WATCH_INTERVAL seconds (default 60, min 2, garbage → default)
    — the CINESORT_CACHE_TTL deployment-layer pattern."""
    try:
        v = float(os.environ.get("CINESORT_WATCH_INTERVAL", 60.0))
    except (TypeError, ValueError):
        return 60.0
    return max(2.0, v)


def _watch_settle_polls() -> int:
    """CINESORT_WATCH_SETTLE_POLLS, never below the default — a deployment may
    demand more patience on an unattended path, never less."""
    try:
        value = int(float(os.environ.get("CINESORT_WATCH_SETTLE_POLLS",
                                         DEFAULT_WATCH_SETTLE_POLLS)))
    except (TypeError, ValueError):
        return DEFAULT_WATCH_SETTLE_POLLS
    return max(DEFAULT_WATCH_SETTLE_POLLS, value)


def _watch_floor(rule: dict) -> tuple[float, float]:
    """`(effective floor, deployment review threshold)` for one rule.

    A rule may demand MORE confidence than the deployment's review threshold,
    never less. It used to REPLACE it, so min_confidence=0 renamed a 0.2 match
    on an unattended path while the UI and the README both promised that
    nothing renames below the review threshold, ever.
    """
    review = _thresholds()[1]
    requested = rule.get("min_confidence")
    if requested is None:
        return review, review
    return max(review, requested), review


def _watch_floor_note(rule: dict) -> str:
    """Why the rule's own number is not the one being applied."""
    effective, review = _watch_floor(rule)
    requested = rule.get("min_confidence")
    if requested is None or requested >= review:
        return ""
    return (f" — this rule asks for {requested:.2f}, but the app-wide floor "
            f"{review:.2f} applies to unattended runs")


def _watch_retry(state: dict, path: str, fingerprint: Optional[dict],
                 folder: str, error: str) -> bool:
    """Schedule another attempt at `path`, or stop trying and say so.

    True when this file will be tried again, so the cycle's own summary line
    can promise a retry only when there is one.
    """
    if fingerprint is None:
        return False                # the file is gone; nothing to retry
    waiting = state["retry"].get(path)
    previous = waiting["attempts"] if waiting and waiting["fingerprint"] == fingerprint else 0
    attempts = previous + 1
    if attempts > WATCH_RETRY_LIMIT:
        state["retry"].pop(path, None)
        state["done"][path] = fingerprint
        _watch_log_add(folder, f"gave up on {Path(path).name} after "
                               f"{WATCH_RETRY_LIMIT} attempts: {error}")
        return False
    state["retry"][path] = {
        "fingerprint": fingerprint,
        "attempts": attempts,
        "skip": min(2 ** (attempts - 1), WATCH_RETRY_BACKOFF_CAP),
    }
    return True


def _watch_ready(state: dict, files: list, settle: int) -> list:
    """The files this poll may act on, and the bookkeeping behind that answer.

    Readiness is per VERSION of a file: a replacement at a path already
    decided — a re-downloaded release, a file that was below the floor and has
    been fixed — is a new question, and a failed operation waits out its
    backoff instead of being retried every poll.
    """
    previous, current, ready = state["seen"], {}, []
    for f in files:
        resolved = Path(f["path"]).resolve()
        path = str(resolved)
        fingerprint = describe_path(resolved)
        if fingerprint is None:
            continue            # vanished between the walk and now
        seen_before = previous.get(path)
        stable = (seen_before["stable"] + 1
                  if seen_before and seen_before["fingerprint"] == fingerprint else 0)
        current[path] = {"fingerprint": fingerprint, "stable": stable}

        if state["done"].get(path) == fingerprint:
            continue
        waiting = state["retry"].get(path)
        if waiting and waiting["fingerprint"] != fingerprint:
            state["retry"].pop(path, None)       # a new file starts fresh
        elif waiting and waiting["skip"] > 0:
            waiting["skip"] -= 1
            continue
        if stable >= settle:
            ready.append(f)

    state["seen"] = current
    # Forget what is no longer there, so the state cannot grow without bound
    # across a long-running process.
    state["done"] = {p: fp for p, fp in state["done"].items() if p in current}
    state["retry"] = {p: v for p, v in state["retry"].items() if p in current}
    return ready


def _watch_output_filter(files: list, folder: str, output_dir: str) -> list:
    """Drop the rule's own destination subtree from its input.

    A rule whose destination lives inside the folder it watches would other-
    wise re-examine everything it has already organized on every poll.
    """
    if not output_dir:
        return files
    root = Path(folder).expanduser().resolve()
    organized = Path(output_dir).expanduser().resolve()
    if organized == root or not organized.is_relative_to(root):
        return files
    return [f for f in files
            if not Path(f["path"]).resolve().is_relative_to(organized)]


async def _watch_one(w: dict) -> None:
    folder = w["folder"]
    # Enabling the flag must also neutralize rules saved while it was off —
    # otherwise the hardening only applies to deployments that were already
    # clean. Logged, not silently skipped, so the admin can see why a rule
    # stopped acting.
    if scope.enforced():
        try:
            scope.require(Path(folder).expanduser().resolve(), "This watched folder")
            out = (w.get("output_dir") or "").strip()
            if out:
                scope.require(Path(out).expanduser().resolve(), "This watch destination")
        except ValueError as exc:
            _watch_log_add(folder, f"skipped — {exc}")
            return
    if not Path(folder).is_dir():
        # Unmounted NAS etc. — the rule survives (load is shape-only), the
        # cycle just says why nothing happened.
        _watch_log_add(folder, "watch folder is missing — skipped")
        return
    st = _watch_state.setdefault(folder, {"seen": {}, "done": {}, "retry": {}})

    scan = await asyncio.to_thread(
        _scan_dir_sync, folder, w["recursive"], {"seen": 0, "media": 0},
        w["include_extras"])
    files = scan["files"]
    if w["media_types"]:
        # Filtered before the settle bookkeeping, so a type this rule ignores
        # never enters its state at all.
        files = [f for f in files if f.get("media_type") in w["media_types"]]
    files = _watch_output_filter(files, folder, (w.get("output_dir") or "").strip())

    ready = _watch_ready(st, files, _watch_settle_polls())
    if not ready:
        return

    try:
        req = MatchRequest(
            files=ready, datasource=w["datasource"], template=w["template"],
            output_dir=w.get("output_dir") or None,
        )
    except Exception as exc:   # e.g. destination vanished since save
        _watch_log_add(folder, f"rule invalid right now: {_sanitize_error(exc)}")
        return
    data = await _match_files_impl(req, progress={})

    # An ambiguous title used to abort the whole match, so this skipped the
    # entire cycle for one show. Now only that title's files are held — they
    # arrive unmatched in `results` and the loop below leaves them in place —
    # and every other group's answer is used.
    for selection in (data.get("selections") or []):
        gname = selection.get("group_name") or "?"
        _watch_log_add(folder, (
            f"skipped '{gname}' ({len(selection.get('group_files') or [])} file(s)) "
            f"— ambiguous ({len(selection.get('candidates') or [])} candidates); "
            f"pick it once in the app and it will be remembered"))

    threshold, _review = _watch_floor(w)
    floor_note = _watch_floor_note(w)

    ops, held = [], 0
    best_held = 0.0
    for r in data.get("results", []):
        rp = str(Path(r["original"]).resolve())
        if (r.get("matched") and r.get("new_path")
                and r.get("score", 0) >= threshold):
            ops.append({"original": r["original"], "new_path": r["new_path"],
                        "metadata": r.get("metadata"),
                        "is_subtitle": bool(r.get("is_subtitle")),
                        # Same audit trail an interactive rename writes — a
                        # watch-folder run is exactly where "why did this move?"
                        # gets asked, because nobody was watching.
                        "confidence": r.get("score"),
                        "datasource": (r.get("metadata") or {}).get("datasource"),
                        "template": w["template"]})
        else:
            # Decided for THIS version of the file: don't re-spam providers for
            # it every cycle, but reconsider it if it is replaced.
            st["done"][rp] = (st["seen"].get(rp) or {}).get("fingerprint")
            held += 1
            best_held = max(best_held, r.get("score", 0) or 0)

    # A file already sitting where this rule would put it is not work — this is
    # what stops a rule from re-organizing its own output when the destination
    # is inside the watched tree and has no folder of its own to exclude.
    action = RenameAction(w["action"])
    organized = [op for op in ops
                 if planner.effective_destination(
                     Path(op["original"]), Path(op["new_path"]), action)
                 == Path(op["original"]).resolve()]
    for op in organized:
        rp = str(Path(op["original"]).resolve())
        st["done"][rp] = (st["seen"].get(rp) or {}).get("fingerprint")
    if organized:
        contested = {op["original"] for op in organized}
        ops = [op for op in ops if op["original"] not in contested]
        _watch_log_add(folder, f"{len(organized)} file(s) already organized")

    if not ops:
        if held:
            # Say WHICH gate held them: "nothing safe" reads as a bug when the
            # answer is a threshold the user themselves set two clicks away.
            _watch_log_add(folder, (
                f"nothing safe to organize ({held} file(s) left in place; "
                f"best confidence {best_held:.2f} < minimum {threshold:.2f})"
                f"{floor_note}"))
        return

    # Files that would land on one destination are left where they are for a
    # person to decide — the worker refuses a self-colliding plan outright,
    # and one stray duplicate must not cost the rest of the folder its run.
    duplicates = planner.duplicate_destinations(ops, action)
    if duplicates:
        contested = {path for c in duplicates for path in c["files"]}
        ops = [op for op in ops if op["original"] not in contested]
        _watch_log_add(folder, f"left {len(contested)} file(s) in place: "
                               f"they would rename to the same destination")
        if not ops:
            return

    batch_id = str(uuid.uuid4())
    # A watch run is a rename like any other: it takes the same claim, so it
    # can neither start underneath an interactive batch nor have one start
    # underneath it. Losing the claim means skipping this cycle — the files
    # are still there a minute later.
    watch_progress = {"current": 0, "total": len(ops), "file": "",
                      "cancel_requested": False}
    try:
        with jobs.claimed("rename", watch_progress):
            results, history_entries = await asyncio.to_thread(
                _rename_sync, ops, action, batch_id,
                watch_progress,
                Path(folder),   # protect the watched root from the empty-dir prune
                history.journal, history.library)
            if history_entries:
                history.add_batch(history_entries)
    except Busy as exc:
        _watch_log_add(folder, f"skipped this cycle: {exc}")
        return
    if w.get("write_sidecars"):
        for err in await _write_batch_sidecars(ops, results):
            _watch_log_add(folder, f"sidecar: {err}")
    retrying = False
    for r in results:
        rp = str(Path(r["original"]).resolve())
        fingerprint = (st["seen"].get(rp) or {}).get("fingerprint")
        if r["success"]:
            st["retry"].pop(rp, None)
            # A copy/link leaves the source in place; without this it would be
            # copied again on every poll.
            st["done"][rp] = fingerprint
        else:
            # NOT done: a destination that was missing, full or busy is a
            # reason to try again later, not to ignore the file until restart.
            retrying |= _watch_retry(st, rp, fingerprint, folder,
                                     r.get("error") or "failed")
    succ = sum(1 for r in results if r["success"])
    msg = f"organized {succ} of {len(ops)} file(s) ({w['action']})"
    for r in results:
        if r.get("partial"):
            _watch_log_add(folder, r["partial"])
    if held:
        msg += f", {held} left in place (below {threshold:.2f}){floor_note}"
    if succ < len(ops):
        first_err = next((r["error"] for r in results if not r["success"]), "")
        msg += f" — first failure: {first_err}"
        if retrying:
            msg += " (will retry)"
    _watch_log_add(folder, msg)


# Runtime pause, deliberately NOT persisted: the tray's "Pause watching" is a
# temporary "not right now", and flipping every saved rule's `enabled` would
# rewrite the user's configuration to express it — a state they would find
# still applied after a restart, with no memory of having chosen it.
_watch_paused = False


async def _watch_loop() -> None:
    while True:
        try:
            await asyncio.sleep(_watch_interval())
            if _watch_paused:
                continue
            # Never contend with an interactive run for providers/filesystem.
            # This is a courtesy check, not the control: a user can press Match
            # a millisecond after it passes. The claim inside _watch_one is
            # what actually decides, and it also covers the reverse order.
            if jobs.active is not None:
                continue
            for w in load_watches():     # re-read each cycle: edits apply live
                if not w.get("enabled"):
                    continue
                try:
                    await _watch_one(w)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:   # one broken watch never kills the loop
                    _watch_log_add(w.get("folder", "?"),
                                   f"watch error: {_sanitize_error(exc)}")
        except asyncio.CancelledError:
            return
        except Exception:
            # Defensive: the loop itself must survive anything.
            await asyncio.sleep(5)


class WatchListRequest(BaseModel):
    watches: list = []


@app.get("/api/watches")
async def get_watches():
    """Configured watch rules + per-watch last outcome + the poll interval."""
    return {
        "watches": load_watches(),
        "status": _watch_status,
        "interval": _watch_interval(),
        "paused": _watch_paused,
    }


@app.post("/api/watches")
async def post_watches(req: WatchListRequest):
    """Replace the full rule list (the Settings card edits client-side and
    saves whole — the keys.env save pattern)."""
    # Without this, saving a watch rule would be a trivial bypass: the rule's
    # own move runs through _rename_sync directly, never touching the guarded
    # /api/rename endpoint. A control with an open side door is worse than no
    # control, because it invites trust it hasn't earned.
    if scope.enforced():
        for w in (req.watches or []):
            if not isinstance(w, dict):
                continue
            for key, label in (("folder", "A watched folder"),
                               ("output_dir", "A watch destination")):
                raw = (w.get(key) or "").strip()
                if not raw:
                    continue
                try:
                    scope.require(Path(raw).expanduser().resolve(), label)
                except ValueError as exc:
                    raise HTTPException(status_code=403, detail=str(exc))

    try:
        saved = save_watches(req.watches)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # Fresh session state so edited rules re-evaluate everything, including
    # files previously skipped as unmatched/ambiguous.
    _watch_state.clear()
    return {"watches": saved}


class PrefsRequest(BaseModel):
    """UI preferences shared by every browser pointed at this instance.

    Every field optional and merged server-side: a client that only knows some
    of them must not wipe the rest, and a save from one browser must not drop
    the presets another just added.
    """
    datasource: Optional[str] = None
    action: Optional[str] = None
    template: Optional[str] = None
    destination: Optional[str] = None
    subfolders: Optional[bool] = None
    include_extras: Optional[bool] = None
    write_sidecars: Optional[bool] = None
    custom_presets: Optional[list] = None
    # The revision this client last read. Sent back so a save built on a state
    # another browser has since replaced is refused rather than applied.
    revision: Optional[int] = None

    @field_validator("custom_presets")
    @classmethod
    def validate_presets(cls, v):
        if v is not None and len(v) > MAX_CUSTOM_PRESETS:
            raise ValueError(
                f"At most {MAX_CUSTOM_PRESETS} custom presets are supported")
        return v


@app.get("/api/prefs")
async def get_prefs():
    """Shared UI preferences. Holds no secrets; the destination is a path the
    same class as the ones /api/watches and /api/history already return."""
    return load_prefs()


@app.put("/api/prefs")
async def put_prefs(req: PrefsRequest):
    try:
        return save_prefs(req.model_dump(exclude_none=True))
    except PrefsConflict as exc:
        # 409 with the state that won: the client needs it to merge its own
        # change in and quote the revision that came with it.
        raise HTTPException(status_code=409,
                            detail={"message": str(exc), "current": exc.current})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ─── Choosing a music release ──────────────────────────────────────────
# A recording search answers "what song is this". A collector also needs
# "which pressing" — that is what decides the album artist, the track order
# and whether there is a disc 2 at all. Two editions of OK Computer differ in
# exactly the ways a library cares about, and the recording search picks one
# of thirty-nine for you without saying so.

# Above this, a title match is the same track under a different spelling
# ("Pearly*" vs "Pearly"); below it, the user has to look.
TRACK_TITLE_CONFIDENT = 0.82
# Below this it is not evidence at all. A stem of "unnamed" scores 29%
# against something on any long enough tracklist, and reporting that as a
# "title match" dresses a coincidence up as a reason.
TRACK_TITLE_MINIMUM = 0.45
MAX_RELEASE_RESULTS = 25
MAX_RELEASE_FILES = 200


class ReleaseSearchRequest(BaseModel):
    album: str = PydanticField(min_length=1, max_length=300)
    artist: Optional[str] = PydanticField(default=None, max_length=300)
    limit: int = PydanticField(default=10, ge=1, le=MAX_RELEASE_RESULTS)


class ReleaseApplyRequest(BaseModel):
    """Map these files onto that edition and name them."""
    release_id: str = PydanticField(min_length=36, max_length=36)
    files: list[dict]
    template: Optional[str] = None
    output_dir: Optional[str] = None

    @field_validator("files")
    @classmethod
    def validate_files(cls, v: list[dict]) -> list[dict]:
        if not v:
            raise ValueError("No files provided")
        if len(v) > MAX_RELEASE_FILES:
            raise ValueError(f"At most {MAX_RELEASE_FILES} files per release")
        for entry in v:
            if not isinstance(entry, dict) or not entry.get("path"):
                raise ValueError("every file needs a path")
        return v


def _release_summary(release: MBRelease) -> dict:
    """What the chooser shows about one edition."""
    return {
        "id": release.id,
        "title": release.title,
        "artist": release.artist,
        "year": release.year,
        "date": release.date,
        "country": release.country,
        "status": release.status,
        "disambiguation": release.disambiguation,
        "release_group_id": release.release_group_id,
        "track_count": release.track_count,
        "formats": release.formats,
        "disc_total": release.disc_total,
        "media": [{"position": m.position, "format": m.format,
                   "track_count": m.track_count} for m in release.media],
    }


def _release_tracks(release: MBRelease) -> list[dict]:
    """Every track on the release, flattened, each carrying its disc."""
    rows = []
    for medium in release.media:
        for track in medium.tracks:
            rows.append({
                "disc": medium.position,
                "disc_format": medium.format,
                "position": track.position,
                "number": track.number,
                "title": track.title,
                "recording_id": track.recording_id,
                "length_ms": track.length_ms,
                "artist": track.artist or release.artist,
            })
    return rows


def _track_key(disc, position) -> tuple:
    return (int(disc or 1), int(position or 0))


def _map_files_to_tracks(files: list[dict], release: MBRelease) -> list[dict]:
    """Which file is which track, and how sure we are.

    Three sources of evidence, strongest first:

      1. the file's own disc/track tags (FEAT-009) — an exact position;
      2. its title against the track titles — one clear winner only;
      3. its order within the batch — a guess, and marked as one.

    Anything that is not (1) or a confident (2) comes back `needs_review`, and
    so does any track two files both claim. The UI does not auto-apply those:
    renaming the wrong track of a 27-track box set is not recoverable by
    looking at the result.
    """
    tracks = _release_tracks(release)
    by_position = {_track_key(row["disc"], row["position"]): row for row in tracks}
    taken: dict[tuple, int] = {}
    mapped: list[dict] = []

    ordered = sorted(files, key=lambda f: _natural_key(Path(f.get("path") or "")))
    for order, entry in enumerate(ordered):
        tags = entry.get("tags") or {}
        track_row, reason, confident = None, "", False

        tagged = _track_key(tags.get("disc") or 1, tags.get("track") or entry.get("track") or 0)
        if tagged[1] and tagged in by_position:
            track_row, reason, confident = by_position[tagged], "tagged position", True

        if track_row is None:
            track_row, score = _best_title_match(entry, tracks)
            if track_row is not None:
                confident = score >= TRACK_TITLE_CONFIDENT
                reason = f"title match ({round(score * 100)}%)"

        if track_row is None and order < len(tracks):
            track_row, reason, confident = tracks[order], "file order", False

        key = _track_key(track_row["disc"], track_row["position"]) if track_row else None
        clash = key is not None and key in taken
        if key is not None:
            taken.setdefault(key, order)

        mapped.append({
            "path": entry.get("path"),
            "filename": entry.get("filename") or Path(entry.get("path") or "").name,
            "track": track_row,
            "reason": "two files claim this track" if clash else reason,
            "needs_review": track_row is None or not confident or clash,
        })
    return mapped


def _best_title_match(entry: dict, tracks: list[dict]) -> tuple[Optional[dict], float]:
    """The one track whose title this file's own title resembles most.

    A tie is not a match: two tracks scoring the same means the file does not
    say which, and guessing between them is the error this whole dialog
    exists to prevent.
    """
    wanted = (entry.get("title") or entry.get("clean_name") or "").strip()
    if not wanted:
        return None, 0.0
    scored = sorted(((name_similarity(wanted, row["title"]), row) for row in tracks),
                    key=lambda pair: pair[0], reverse=True)
    if not scored:
        return None, 0.0
    best_score, best_row = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    if best_score < TRACK_TITLE_MINIMUM or best_score == runner_up:
        return None, 0.0
    return best_row, best_score


@app.post("/api/music/releases")
async def search_music_releases(req: ReleaseSearchRequest):
    """Editions of one album, for the Choose-release dialog."""
    try:
        releases = await cached(
            ("musicbrainz", "releases", req.artist, req.album, req.limit),
            lambda: mb.search_releases(req.artist, req.album, req.limit),
        )
    except Exception as exc:
        raise HTTPException(status_code=502,
                            detail=f"musicbrainz error: {_sanitize_error(exc)}")
    return {"results": [_release_summary(r) for r in releases]}


@app.get("/api/music/release/{release_id}")
async def get_music_release(release_id: str):
    """One edition with its discs and tracks."""
    try:
        release = await cached(("musicbrainz", "release", release_id),
                               lambda: mb.get_release(release_id))
    except Exception as exc:
        raise HTTPException(status_code=502,
                            detail=f"musicbrainz error: {_sanitize_error(exc)}")
    if release is None:
        raise HTTPException(status_code=404, detail=f"No release {release_id}")
    return {"release": _release_summary(release), "tracks": _release_tracks(release)}


@app.post("/api/music/release/apply")
async def apply_music_release(req: ReleaseApplyRequest):
    """Name these files from that edition.

    Returns match rows in the same shape /api/match does, so the UI writes
    them into matchResults unchanged — plus the mapping, so the dialog can
    show which file became which track and which ones need a look first.
    """
    try:
        release = await cached(("musicbrainz", "release", req.release_id),
                               lambda: mb.get_release(req.release_id))
    except Exception as exc:
        raise HTTPException(status_code=502,
                            detail=f"musicbrainz error: {_sanitize_error(exc)}")
    if release is None:
        raise HTTPException(status_code=404, detail=f"No release {req.release_id}")

    template = (req.template or "").strip() or TEMPLATES["music"]
    out_base = Path(req.output_dir) if req.output_dir else None
    mapping = _map_files_to_tracks(req.files, release)
    disc_total = release.disc_total

    results = []
    for row in mapping:
        track = row["track"]
        if track is None:
            results.append({
                "original": row["path"], "filename": row["filename"],
                "new_path": None, "new_name": None, "preview": None,
                "score": 0, "matched": False, "metadata": None,
                "reason": "No track on this release to map this file to.",
            })
            continue

        bindings = _release_bindings(track, release, disc_total)
        original = Path(row["path"])
        try:
            new_path = build_new_path(original, template, bindings,
                                      out_base or original.parent)
        except EmptyName as exc:
            results.append({
                "original": row["path"], "filename": row["filename"],
                "new_path": None, "new_name": None, "preview": None,
                "score": 0, "matched": False, "metadata": None,
                "reason": str(exc),
            })
            continue

        results.append({
            "original": row["path"],
            "filename": row["filename"],
            "new_path": str(new_path),
            "new_name": new_path.name,
            "preview": (str(new_path.relative_to(original.parent))
                        if out_base is None else str(new_path)),
            "naming": _naming_snapshot(bindings, out_base or original.parent, template),
            # A chosen edition is an identity the user asserted, not a guess —
            # except where the FILE could not be placed on it, which is what
            # needs_review says.
            "score": 1.0,
            "matched": True,
            "needs_review": row["needs_review"],
            "reason": row["reason"] if row["needs_review"] else None,
            "metadata": {
                "artist": bindings["artist"],
                "albumartist": bindings["albumartist"],
                "album": bindings["album"],
                "track": track["position"],
                "title": track["title"],
                "year": release.year,
                "disc": track["disc"],
                "disc_total": disc_total,
                # The records this came from, so a later look can ask the
                # same question again instead of re-guessing.
                "recording_id": track["recording_id"],
                "release_id": release.id,
                "release_group_id": release.release_group_id,
                "datasource": "musicbrainz",
            },
        })

    return {
        "release": _release_summary(release),
        "mapping": [{k: v for k, v in row.items() if k != "track"} | {
            "disc": row["track"]["disc"] if row["track"] else None,
            "position": row["track"]["position"] if row["track"] else None,
            "title": row["track"]["title"] if row["track"] else None,
        } for row in mapping],
        "results": results,
        "needs_review": sum(1 for row in mapping if row["needs_review"]),
    }


# ─── Identifying a track by its audio ──────────────────────────────────
# The last resort, and the only thing in CineSort that derives data from a
# file's CONTENT and sends it anywhere. Both halves must be present or the
# feature does not exist: fpcalc to compute the fingerprint locally, and an
# AcoustID key the user registered themselves. Nothing here renames anything
# and nothing here writes a tag — it returns candidates for review.

MAX_IDENTIFY_FILES = 25


class IdentifyRequest(BaseModel):
    """Fingerprint and look up exactly these files."""
    files: list[dict]

    @field_validator("files")
    @classmethod
    def validate_files(cls, v: list[dict]) -> list[dict]:
        if not v:
            raise ValueError("No files provided")
        # Each lookup is a request to somebody else's free service and a
        # local decode; a batch is an explicit, reviewed action, not a sweep.
        if len(v) > MAX_IDENTIFY_FILES:
            raise ValueError(f"At most {MAX_IDENTIFY_FILES} files per identification")
        for entry in v:
            if not isinstance(entry, dict) or not entry.get("path"):
                raise ValueError("every file needs a path")
        return v


def _identification_unavailable() -> Optional[str]:
    """Why this cannot run, or None when it can."""
    if not acoustid.enabled:
        return ("Acoustic identification is off. It needs a free AcoustID "
                "application key — register one at "
                "https://acoustid.org/new-application and add it in Settings. "
                "Nothing is sent anywhere until you do.")
    if not audio_fingerprint.available():
        return ("fpcalc is not installed. It ships with Chromaprint "
                "(Debian/Ubuntu: libchromaprint-tools, Fedora: "
                "chromaprint-tools), or set CINESORT_FPCALC to its path.")
    return None


@app.get("/api/music/identify")
async def identify_capability():
    """Whether the feature can run, for the UI to ask before offering it."""
    reason = _identification_unavailable()
    return {"available": reason is None, "reason": reason,
            "key_set": acoustid.enabled,
            "fpcalc": audio_fingerprint.available()}


@app.post("/api/music/identify")
async def identify_music(req: IdentifyRequest):
    """Candidates for each file, from its audio. Renames nothing.

    One file's failure is that file's failure: an unreadable track, a service
    timeout or an unknown fingerprint leaves its row exactly as it was and
    says why, while the rest of the batch continues.
    """
    reason = _identification_unavailable()
    if reason:
        # 409, not 403: nothing is forbidden, the feature is simply not
        # configured — and no request has left this machine.
        raise HTTPException(status_code=409, detail=reason)

    results = []
    for entry in req.files:
        path = Path(entry["path"])
        row = {"path": str(path), "filename": entry.get("filename") or path.name,
               "candidates": [], "error": None}
        try:
            # Blocking: fpcalc decodes audio, and a NAS read is as slow as the
            # share. Off the event loop, like every other local file walk.
            duration, value = await asyncio.to_thread(audio_fingerprint.fingerprint, path)
        except (audio_fingerprint.FingerprintUnavailable,
                audio_fingerprint.FingerprintFailed, OSError) as exc:
            row["error"] = _sanitize_error(exc)
            results.append(row)
            continue

        try:
            candidates = await acoustid.lookup(value, duration)
        except Exception as exc:
            row["error"] = f"AcoustID lookup failed: {_sanitize_error(exc)}"
            results.append(row)
            continue

        row["duration"] = duration
        row["candidates"] = [{
            "recording_id": c.recording_id,
            "title": c.title,
            "artist": c.artist,
            "album": c.album,
            # Provenance, shown in the review: which service said so, how
            # sure it is, and how many people's submissions agree.
            "score": round(c.score, 3),
            "sources": c.sources,
            "acoustid": c.acoustid,
            "datasource": "acoustid",
        } for c in candidates]
        if not row["candidates"]:
            row["error"] = "AcoustID does not know this recording."
        results.append(row)

    return {"results": results}


def _release_bindings(track: dict, release: MBRelease, disc_total: int) -> dict:
    """Naming inputs for one track of one edition."""
    return {
        "artist": track["artist"] or release.artist or "Unknown Artist",
        "albumartist": release.artist or track["artist"] or "Unknown Artist",
        "album": release.title or "Unknown Album",
        "track": str(track["position"] or 0).zfill(2),
        "title": track["title"],
        "disc": track["disc"] if disc_total > 1 else "",
        # One folder deeper, and only when there is more than one disc — the
        # same contract {collectionN} has for franchises.
        "discN": f"Disc {track['disc']}/" if disc_total > 1 else "",
        "y": release.year or "",
    }


# ─── Library health inventory ──────────────────────────────────────────
# Scan-and-review answers "what shall I do with these files". This answers
# "what is in here, and what looks wrong with it" — before deciding to
# change anything. It is read-only in the strongest sense: it opens no media
# file, writes nothing, and its output is a list the user can send into the
# normal review if they want to act on it.

inventory_progress = {"active": False, "seen": 0, "cancel_requested": False}


class InventoryRequest(BaseModel):
    path: str = PydanticField(min_length=1)
    recursive: bool = True


@app.post("/api/inventory")
async def take_inventory(req: InventoryRequest):
    """What is in this folder, and what looks wrong with it. Changes nothing.

    A missing mount and a deleted folder are different answers: the first is
    "the volume is not there", which is a thing to fix, and the second is
    "you asked about something that does not exist".
    """
    try:
        root = scope.require(req.path, "The folder to inventory")
    except OutsideRoots as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    if not root.exists():
        # Said apart from "no such folder": a mountpoint that exists but is
        # empty because nothing is mounted is the case worth naming.
        raise HTTPException(status_code=404,
                            detail=f"{root} is not there. If it is a mount, check it is mounted.")
    if not root.is_dir():
        raise HTTPException(status_code=400, detail=f"{root} is not a folder.")

    with _claim("inventory", inventory_progress) as job:
        inventory_progress.update(active=True, seen=0, cancel_requested=False)
        cancelled = lambda: inventory_progress.get("cancel_requested", False)
        try:
            files = await asyncio.to_thread(library_inventory.walk, root,
                                            recursive=req.recursive,
                                            should_cancel=cancelled)
            if not files:
                # An empty folder that exists is a real answer, and on a
                # mountpoint it is the symptom of an unmounted volume.
                return {"cancelled": False, "root": str(root), "files": [],
                        "observations": [],
                        "summary": {"files": 0, "media": 0, "by_type": {},
                                    "by_kind": {}, "total_size": 0},
                        "note": (f"{root} is empty. If it is a mountpoint, the "
                                 f"volume may not be mounted."),
                        "job_id": job.id}
            result = await asyncio.to_thread(library_inventory.observe, root, files,
                                             cancelled)
        except library_inventory.InventoryCancelled:
            return {"cancelled": True, "root": str(root), "files": [],
                    "observations": [], "summary": {"files": 0, "media": 0,
                                                    "by_type": {}, "by_kind": {},
                                                    "total_size": 0}}
        finally:
            inventory_progress.update(active=False, cancel_requested=False)
        return {"cancelled": False, **result, "job_id": job.id}


@app.post("/api/inventory-cancel")
async def cancel_inventory(job_id: Optional[str] = Query(None)):
    """Ask a running inventory to stop. It changed nothing either way."""
    return jobs.cancel("inventory", job_id)


# ─── Byte-identical duplicates ─────────────────────────────────────────
# "Keep largest" and the conflict dialog compare names and sizes. Two
# different encodes of one episode can be the same size by coincidence, and
# a real duplicate can be named nothing like its twin — so size is evidence,
# not an answer. This reads the bytes.
#
# It answers a question and changes nothing: no file is deleted, moved or
# deselected by finding out that it is a duplicate.

MAX_DUPLICATE_FILES = 5000

# Its own progress dict, like the scan's: a duplicate hunt is a long read
# the user has to be able to stop, and cancelling it must not touch anything
# else's cancellation.
duplicate_progress = {"active": False, "done": 0, "total": 0,
                      "bytes_read": 0, "cancel_requested": False}


class DuplicateRequest(BaseModel):
    files: list[dict]

    @field_validator("files")
    @classmethod
    def validate_files(cls, v: list[dict]) -> list[dict]:
        if not v:
            raise ValueError("No files provided")
        if len(v) > MAX_DUPLICATE_FILES:
            raise ValueError(f"At most {MAX_DUPLICATE_FILES} files per comparison")
        for entry in v:
            if not isinstance(entry, dict) or not entry.get("path"):
                raise ValueError("every file needs a path")
        return v


@app.post("/api/duplicates/estimate")
async def estimate_duplicates(req: DuplicateRequest):
    """What a comparison would read, before reading it.

    Only files that share a size with another file are ever hashed — two
    files of different sizes cannot be identical — so this is usually a
    small fraction of a library, and on a share it is worth knowing first.
    """
    return await asyncio.to_thread(checksums.estimate, req.files)


@app.post("/api/duplicates")
async def find_duplicates(req: DuplicateRequest):
    """Groups of byte-identical files among these. Changes nothing."""
    with _claim("duplicates", duplicate_progress) as job:
        duplicate_progress.update(active=True, done=0, bytes_read=0,
                                  cancel_requested=False,
                                  total=checksums.estimate(req.files)["candidate_files"])
        try:
            result = await asyncio.to_thread(
                checksums.find_identical, req.files,
                lambda: duplicate_progress.get("cancel_requested", False))
        except checksums.HashCancelled:
            # The caller keeps whatever it had: this function changed nothing,
            # so a cancel costs the reading and nothing else.
            return {"cancelled": True, "groups": [], "failures": [],
                    "bytes_read": duplicate_progress.get("bytes_read", 0),
                    "reclaimable": 0}
        finally:
            duplicate_progress.update(active=False, cancel_requested=False)
        return {"cancelled": False, **result, "job_id": job.id}


@app.post("/api/duplicates-cancel")
async def cancel_duplicates(job_id: Optional[str] = Query(None)):
    """Ask a running comparison to stop. It deletes nothing either way."""
    return jobs.cancel("duplicates", job_id)


# ─── What a file actually is ───────────────────────────────────────────
# Everything else CineSort knows about a video came from its NAME.
# "Movie.2010.1080p.x265.mkv" says 1080p and x265 because somebody typed
# that, and quality replacement — which deletes one of two copies — has been
# comparing those claims. This reads the container instead.
#
# Measured and claimed are kept apart and compared, never merged: a number
# from a file and a number from a filename are different kinds of evidence,
# and the interesting case is when they disagree.

MAX_PROBE_FILES = 100

# Release tags and codec names for the same thing. Comparing "x265" with
# "hevc" as strings would report a disagreement on every correctly named
# file, which would teach people to ignore the column.
_CODEC_ALIASES = {
    "x264": "h264", "avc": "h264", "h.264": "h264",
    "x265": "hevc", "h265": "hevc", "h.265": "hevc",
    "xvid": "mpeg4", "divx": "mpeg4",
    "dd": "ac3", "dd+": "eac3", "ddp": "eac3", "dolby digital": "ac3",
    "dts-hd": "dts", "dtshd": "dts", "dts-hd ma": "dts", "truehd": "truehd",
    "aac-lc": "aac",
}


def _normalize_codec(value) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip().lower().replace("_", "-")
    return _CODEC_ALIASES.get(text, text)


class ProbeRequest(BaseModel):
    files: list[dict]

    @field_validator("files")
    @classmethod
    def validate_files(cls, v: list[dict]) -> list[dict]:
        if not v:
            raise ValueError("No files provided")
        if len(v) > MAX_PROBE_FILES:
            raise ValueError(f"At most {MAX_PROBE_FILES} files per probe")
        for entry in v:
            if not isinstance(entry, dict) or not entry.get("path"):
                raise ValueError("every file needs a path")
        return v


def _claimed_from(entry: dict) -> dict:
    """What the FILENAME said — the detector's own tokens, unchanged."""
    return {"resolution": entry.get("video_format"), "codec": entry.get("codec"),
            "audio": entry.get("audio")}


def _disagreements(claimed: dict, measured: dict) -> list[dict]:
    """Where the name and the file do not agree.

    Only where the name actually claimed something: a file with no quality
    tag is not "wrong", it is silent, and reporting silence as a conflict
    would bury the real ones.
    """
    found = []
    video = measured.get("video") or {}
    first_audio = (measured.get("audio") or [{}])[0]
    pairs = [
        ("resolution", claimed.get("resolution"), measured.get("resolution")),
        ("codec", claimed.get("codec"), video.get("codec")),
        ("audio", claimed.get("audio"), first_audio.get("codec")),
    ]
    for field, says, is_actually in pairs:
        if not says or not is_actually:
            continue
        # Compared normalized, REPORTED raw: "x265" and "hevc" are the same
        # thing, and a reader needs to see the tag their file carries beside
        # the codec it actually holds — not two normalized strings neither of
        # which appears anywhere they can check.
        if _normalize_codec(says) != _normalize_codec(is_actually):
            found.append({"field": field, "claimed": says, "measured": is_actually})
    return found


@app.get("/api/media/probe")
async def probe_capability():
    """Whether files can be inspected, for the UI to ask before offering it."""
    return {"available": media_probe.available(),
            "reason": None if media_probe.available() else
                      ("ffprobe is not installed. It ships with FFmpeg "
                       "(Debian/Ubuntu: ffmpeg, Fedora: ffmpeg), or set "
                       "CINESORT_FFPROBE to its path.")}


@app.post("/api/media/probe")
async def probe_media(req: ProbeRequest):
    """Read what these files actually are. Writes nothing.

    One file's failure is that file's failure: an unreadable or unsupported
    file reports why and the rest of the batch still answers.
    """
    if not media_probe.available():
        raise HTTPException(status_code=409, detail=(
            "ffprobe is not installed. It ships with FFmpeg (Debian/Ubuntu: "
            "ffmpeg, Fedora: ffmpeg), or set CINESORT_FFPROBE to its path. "
            "CineSort does not bundle it: it would take the Docker image from "
            "276 MB to 895 MB."))

    results = []
    for entry in req.files:
        path = Path(entry["path"])
        row = {"path": str(path), "filename": entry.get("filename") or path.name,
               "claimed": _claimed_from(entry), "measured": None,
               "disagreements": [], "error": None}
        try:
            # Blocking: ffprobe reads headers off whatever filesystem this is.
            measured = await asyncio.to_thread(media_probe.probe, path)
        except (media_probe.ProbeUnavailable, media_probe.ProbeFailed, OSError) as exc:
            row["error"] = _sanitize_error(exc)
            results.append(row)
            continue
        row["measured"] = measured
        row["disagreements"] = _disagreements(row["claimed"], measured)
        results.append(row)

    return {"results": results,
            "disagreeing": sum(1 for row in results if row["disagreements"])}


# ─── Named organization profiles ───────────────────────────────────────
# Switching from a film library to a music one means changing the action,
# the destination, the template, the source and how sure CineSort has to be.
# A profile is that bundle under a name — one choice instead of five, and no
# half-applied state in between.
#
# Applying one is a client-side act: it fills the same controls a person
# would have filled, and the plan is rebuilt the way any settings change
# rebuilds it. Nothing here runs anything.


class ProfileRequest(BaseModel):
    name: str = PydanticField(min_length=1, max_length=org_profiles.MAX_NAME)
    media_type: Optional[str] = None
    template: Optional[str] = None
    action: Optional[str] = None
    datasource: Optional[str] = None
    destination: Optional[str] = None
    # Optional, and only ever STRICTER than the instance setting — see
    # app/core/profiles.py. A saved bundle may not lower the gate.
    review_confidence: Optional[float] = None
    subfolders: Optional[bool] = None
    include_extras: Optional[bool] = None
    write_sidecars: Optional[bool] = None


def _profile_payload(profile: dict) -> dict:
    """A profile plus what its threshold actually means here."""
    _, review = _thresholds()
    return {**profile,
            "effective_review_confidence": org_profiles.effective_threshold(profile, review)}


@app.get("/api/profiles")
async def get_profiles():
    """Saved profiles, with the instance threshold they are measured against."""
    _, review = _thresholds()
    return {"profiles": [_profile_payload(p) for p in org_profiles.load_profiles()],
            "review_confidence": review}


@app.post("/api/profiles")
async def post_profile(req: ProfileRequest):
    """Add or replace a profile by name."""
    try:
        profile = await asyncio.to_thread(org_profiles.save_profile,
                                          req.model_dump(exclude_none=True))
    except org_profiles.ProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500,
                            detail=f"Could not save the profile: {exc.strerror or exc}")
    return _profile_payload(profile)


@app.delete("/api/profiles/{name}")
async def remove_profile(name: str):
    if not await asyncio.to_thread(org_profiles.delete_profile, name):
        raise HTTPException(status_code=404, detail="No such profile.")
    return {"deleted": name}


# ─── Comparing candidates ──────────────────────────────────────────────
# A list of cards answers "which of these looks right". It does not answer
# "what is actually different between these two", which is the question a
# same-named reboot or a remake poses: one card shows a title, a year and a
# truncated overview, and the next card shows the same three things.
#
# This fetches the detail for exactly the candidates the user asked about —
# two at a time, through the cache the match path already uses — and returns
# ONE shape whatever provider answered, so the comparison is field against
# field rather than provider against provider. A field a provider does not
# carry comes back as None and is LABELLED in the UI; guessing it from
# another provider would be the opposite of evidence.

MAX_COMPARE = 2
COMPARE_KINDS = ("tv", "movie")
COMPARE_SOURCES = ("tmdb", "tvmaze", "omdb")


class CompareRequest(BaseModel):
    kind: str = PydanticField(pattern="^(tv|movie)$")
    candidates: list[dict] = PydanticField(min_length=1, max_length=MAX_COMPARE)

    @field_validator("candidates")
    @classmethod
    def validate_candidates(cls, v: list[dict]) -> list[dict]:
        for candidate in v:
            if not isinstance(candidate, dict) or candidate.get("id") in (None, ""):
                raise ValueError("every candidate needs an id")
            if candidate.get("source") not in COMPARE_SOURCES:
                raise ValueError(f"source must be one of {COMPARE_SOURCES}")
        return v


def _compare_record(*, source: str, kind: str, identifier, title, original_title,
                    year, overview, status, genres, seasons, episodes,
                    imdb_id, poster, endpoint: str) -> dict:
    """One candidate, in the shape every provider is reduced to."""
    return {
        "source": source,
        "kind": kind,
        "id": identifier,
        "title": title or None,
        # The title in its own language, which is what tells two localizations
        # of one record apart — and two different records that share one.
        "original_title": original_title or None,
        "year": year,
        "overview": overview or None,
        "status": status or None,
        "genres": list(genres or []),
        # Episode coverage: how much of the show this record actually has.
        # None means the provider does not say, which is not the same as zero.
        "seasons": seasons,
        "episodes": episodes,
        "imdb_id": imdb_id or None,
        "poster": poster,
        # Provenance, shown beside the record: which provider, which endpoint,
        # and therefore what this evidence is worth.
        "provenance": {"provider": source, "endpoint": endpoint},
    }


async def _compare_tmdb_tv(show_id) -> dict:
    details = await cached(("tmdb", "details", show_id),
                           lambda: with_retry(lambda: tmdb.get_tv_details(show_id)))
    external = await cached(("tmdb", "external", show_id),
                            lambda: with_retry(lambda: tmdb.get_tv_external_ids(show_id)))
    air = details.get("first_air_date") or ""
    return _compare_record(
        source="tmdb", kind="tv", identifier=details.get("id", show_id),
        title=details.get("name"), original_title=details.get("original_name"),
        year=int(air[:4]) if len(air) >= 4 and air[:4].isdigit() else None,
        overview=_short_overview(details.get("overview")), status=details.get("status"),
        genres=[g.get("name") for g in details.get("genres") or [] if g.get("name")],
        seasons=details.get("number_of_seasons"),
        episodes=details.get("number_of_episodes"),
        imdb_id=(external or {}).get("imdb_id"),
        poster=(f"https://image.tmdb.org/t/p/w154{details.get('poster_path')}"
                if details.get("poster_path") else None),
        endpoint=f"/tv/{show_id}")


async def _compare_tmdb_movie(movie_id) -> dict:
    details = await cached(("tmdb", "movie_details", movie_id),
                           lambda: with_retry(lambda: tmdb.get_movie_details(movie_id)))
    released = details.get("release_date") or ""
    return _compare_record(
        source="tmdb", kind="movie", identifier=details.get("id", movie_id),
        title=details.get("title"), original_title=details.get("original_title"),
        year=int(released[:4]) if len(released) >= 4 and released[:4].isdigit() else None,
        overview=_short_overview(details.get("overview")), status=details.get("status"),
        genres=[g.get("name") for g in details.get("genres") or [] if g.get("name")],
        seasons=None, episodes=None, imdb_id=details.get("imdb_id"),
        poster=(f"https://image.tmdb.org/t/p/w154{details.get('poster_path')}"
                if details.get("poster_path") else None),
        endpoint=f"/movie/{movie_id}")


async def _compare_tvmaze(show_id) -> dict:
    show = await cached(("tvmaze", "show", show_id),
                        lambda: with_retry(lambda: tvmaze.get_show(show_id)))
    # The episode list is what TVmaze can say about coverage, and it is the
    # same cached call the match path makes — so comparing costs nothing a
    # subsequent match would not have spent anyway.
    try:
        episodes = await cached(("tvmaze", "episodes", show_id),
                                lambda: with_retry(lambda: tvmaze.get_episodes(show_id)))
    except Exception:
        episodes = None
    return _compare_record(
        source="tvmaze", kind="tv", identifier=show.id, title=show.name,
        # TVmaze serves one name per show; saying so beats echoing the same
        # string into a column headed "original title".
        # TVmaze summaries are HTML; the same stripping every other
        # synopsis in this app goes through, so a comparison cell reads as
        # prose rather than as markup.
        original_title=None, year=show.year, overview=_short_overview(show.summary),
        status=show.status, genres=show.genres,
        seasons=(len({e.season for e in episodes}) if episodes is not None else None),
        episodes=(len(episodes) if episodes is not None else None),
        imdb_id=show.imdb_id, poster=show.image_url, endpoint=f"/shows/{show_id}")


async def _compare_omdb(imdb_id) -> dict:
    record = await cached(("omdb", "imdb", imdb_id),
                          lambda: with_retry(lambda: omdb.get_by_imdb_id(imdb_id)))
    if record is None:
        raise ValueError(f"OMDb does not know {imdb_id}")
    return _compare_record(
        source="omdb", kind="movie", identifier=record.imdb_id, title=record.title,
        original_title=None, year=record.year, overview=_short_overview(record.overview),
        status=None, genres=[], seasons=None, episodes=None,
        imdb_id=record.imdb_id, poster=record.poster_url,
        endpoint=f"/?i={imdb_id}")


@app.post("/api/compare")
async def compare_candidates(req: CompareRequest):
    """Detail for the candidates being compared, one shape per provider.

    One candidate's failure is that candidate's: the comparison still shows
    the other side and says what went wrong, because half an answer is what
    the user is trying to resolve in the first place.
    """
    records = []
    for candidate in req.candidates:
        source, identifier = candidate["source"], candidate["id"]
        try:
            if source == "tvmaze":
                record = await _compare_tvmaze(identifier)
            elif source == "omdb":
                record = await _compare_omdb(identifier)
            elif req.kind == "movie":
                record = await _compare_tmdb_movie(identifier)
            else:
                record = await _compare_tmdb_tv(identifier)
        except Exception as exc:
            records.append({"source": source, "id": identifier, "kind": req.kind,
                            "error": _sanitize_error(exc)})
            continue
        records.append(record)
    return {"records": records}


# ─── Portable review plans ─────────────────────────────────────────────
# A saved session (above) is this instance's own state. A plan is the same
# decisions written down as a document somebody else can read: reviewed here,
# checked on the machine that holds the media, or kept as a record of what
# was about to happen.
#
# Everything about it is built on not trusting it. Paths are relative to
# roots the IMPORTER chooses, fingerprints are the portable ones, and a
# document may not carry an absolute path to act on or consent to replace
# anything.


class PlanExportRequest(BaseModel):
    files: list[dict]
    matches: list = PydanticField(default_factory=list)
    settings: dict = PydanticField(default_factory=dict)
    source_root: str = PydanticField(min_length=1)
    destination_root: Optional[str] = None


class PlanImportRequest(BaseModel):
    # The document itself, as text: it arrived as a file, and parsing it is
    # this endpoint's job rather than the HTTP layer's.
    plan: str = PydanticField(min_length=2, max_length=plan_io.MAX_PLAN_BYTES)
    source_root: str = PydanticField(min_length=1)
    destination_root: Optional[str] = None


def _existing_root(value: str, label: str) -> Path:
    root = Path(value).expanduser()
    if not root.is_dir():
        raise HTTPException(status_code=400,
                            detail=f"The {label} folder does not exist: {root}")
    return root


@app.post("/api/plan/export")
async def export_plan(req: PlanExportRequest):
    """The current review as a portable document.

    The document comes back as TEXT, already serialized, and the client saves
    those bytes without parsing them. A fingerprint's `mtime_ns` is a
    nanosecond count past 2^53, so a JavaScript client that parsed this
    response and re-serialized it would round every one of them — and every
    row of the exported plan would then import as "changed". Measured:
    1793795528750291403 becomes …291500 after one JSON round trip in a
    browser.
    """
    source_root = _existing_root(req.source_root, "source")
    destination_root = (_existing_root(req.destination_root, "destination")
                        if req.destination_root else None)
    try:
        document = await asyncio.to_thread(plan_io.build_plan, req.files, req.matches,
                                           req.settings, source_root, destination_root)
    except plan_io.PlanError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"document": json.dumps(document, indent=2),
            "counts": document["counts"], "skipped": document["skipped"]}


@app.post("/api/plan/import")
async def import_plan(req: PlanImportRequest):
    """Place a plan's rows onto this machine. Executes nothing."""
    source_root = _existing_root(req.source_root, "source")
    destination_root = (_existing_root(req.destination_root, "destination")
                        if req.destination_root else None)
    try:
        document = plan_io.parse_plan(req.plan)
        return await asyncio.to_thread(plan_io.resolve_plan, document,
                                       source_root, destination_root)
    except plan_io.PlanError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ─── Saved review sessions ─────────────────────────────────────────────
# The expensive part of using CineSort is the review: the corrections, the
# remaps, the hand-written names, the selection. It lived in three arrays in
# the page and died with the tab. A session is a named snapshot of it.
#
# Loading one ACTS ON NOTHING. It fills the review, and every path in it is
# checked against the disk first — a file that has gone or changed since the
# save comes back held, so a stale decision cannot be executed by resuming.


class SessionSaveRequest(BaseModel):
    name: str = PydanticField(min_length=1, max_length=review_sessions.MAX_NAME)
    files: list[dict]
    matches: list = PydanticField(default_factory=list)
    selected: list[str] = PydanticField(default_factory=list)
    settings: dict = PydanticField(default_factory=dict)


def _session_row_state(entry: dict) -> tuple[str, Optional[dict]]:
    """("ok" | "missing" | "changed", identity now) for one saved row.

    The same identity undo uses (renamer.describe_path): inode and device
    pin the object locally, size and mtime catch a replacement on a network
    filesystem that recycles inode numbers.
    """
    now = describe_path(Path(entry.get("path") or ""))
    if now is None:
        return "missing", None
    recorded = entry.get("identity")
    if recorded and not _identity_matches(recorded, now):
        return "changed", now
    return "ok", now


HELD_REASONS = {
    "missing": "This file is no longer where it was when the review was saved.",
    "changed": "This file changed since the review was saved — match it again before renaming it.",
}


def _resume(record: dict) -> dict:
    """A saved session, re-checked against the disk it describes."""
    files = record.get("files") or []
    matches = record.get("matches") or []
    matches += [None] * (len(files) - len(matches))

    held = 0
    for index, entry in enumerate(files):
        state, _ = _session_row_state(entry)
        entry["state"] = state
        if state == "ok":
            continue
        held += 1
        match = matches[index] or {}
        # `stale` is the existing contract for "present in the review, not
        # executable" — planRow() skips it and the rename preflight reports
        # it. Reusing it means a resumed row cannot be executed by any path
        # that an in-session stale row could not.
        match["stale"] = True
        match["plan_error"] = HELD_REASONS[state]
        matches[index] = match

    return {"session": review_sessions.summary(record), "files": files,
            "matches": matches, "selected": record.get("selected") or [],
            "settings": record.get("settings") or {}, "held": held}


@app.get("/api/sessions")
async def get_sessions():
    """Saved reviews, newest first. Summaries only — never the rows."""
    return {"sessions": review_sessions.list_sessions()}


@app.post("/api/sessions")
async def post_session(req: SessionSaveRequest):
    """Save the current review under a name, replacing one of the same name."""
    payload = req.model_dump()
    # Stamp each row with what its file is RIGHT NOW, so resuming can tell a
    # file that changed from one that did not.
    for entry in payload["files"]:
        if isinstance(entry, dict) and entry.get("path"):
            entry["identity"] = describe_path(Path(entry["path"]))
    try:
        return await asyncio.to_thread(review_sessions.save_session, payload)
    except review_sessions.SessionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500,
                            detail=f"Could not save the review: {exc.strerror or exc}")


@app.get("/api/sessions/{session_id}")
async def get_session(session_id: str):
    """One saved review, with every path re-checked. Executes nothing."""
    record = await asyncio.to_thread(review_sessions.load_session, session_id)
    if record is None:
        raise HTTPException(status_code=404, detail="No such saved review.")
    return await asyncio.to_thread(_resume, record)


@app.delete("/api/sessions/{session_id}")
async def remove_session(session_id: str):
    if not await asyncio.to_thread(review_sessions.delete_session, session_id):
        raise HTTPException(status_code=404, detail="No such saved review.")
    return {"deleted": session_id}


@app.get("/api/aliases")
async def get_aliases():
    """Remembered picks, newest last (insertion order is the save order).

    Holds no filesystem paths and grants no capability — an alias only
    pre-answers the disambiguation question the user was going to be asked.
    """
    return {"aliases": [{"key": k, **v} for k, v in load_aliases().items()]}


@app.delete("/api/aliases/{key:path}")
async def delete_alias(key: str):
    """Forget one remembered pick. `key` is a normalized title, never a path —
    it is only ever used as a dict key, so it cannot address the filesystem."""
    removed = forget_alias(key)
    # A watch rule may have held this title's files as "ambiguous"; let the
    # next cycle re-evaluate them under the new (absent) answer.
    if removed:
        _watch_state.clear()
    return {"removed": removed}


# ─── Alternate episode orders — FEAT-012 ──────────────────────────────
# An order is stated, never guessed: it is tied to one provider show and
# applies only once activated for it, so aired order stays the default for
# every show nobody has said otherwise about.

class EpisodeOrderRequest(BaseModel):
    datasource: str = PydanticField(min_length=1, max_length=32)
    show_id: str = PydanticField(min_length=1, max_length=64)
    name: str = PydanticField(min_length=1, max_length=episode_orders.MAX_NAME_LENGTH)
    # One of the two: a pasted CSV, or entries the modal's table built.
    csv: Optional[str] = PydanticField(default=None, max_length=200_000)
    entries: Optional[list[dict]] = None
    provenance: str = PydanticField(default="", max_length=episode_orders.MAX_PROVENANCE_LENGTH)
    activate: bool = False


class EpisodeOrderSelection(BaseModel):
    datasource: str = PydanticField(min_length=1, max_length=32)
    show_id: str = PydanticField(min_length=1, max_length=64)
    # None returns the show to the provider's aired order.
    name: Optional[str] = PydanticField(default=None, max_length=episode_orders.MAX_NAME_LENGTH)


@app.get("/api/episode-orders")
async def get_episode_orders(datasource: str = Query(...), show_id: str = Query(...)):
    """The orders stored for one show, and which one is active."""
    return episode_orders.for_show(datasource, show_id)


@app.post("/api/episode-orders")
async def save_episode_order(req: EpisodeOrderRequest):
    """Store a named order. A map that contradicts itself is refused here,
    naming the row, rather than becoming a review item at rename time."""
    try:
        if req.csv is not None:
            rows = episode_orders.parse_csv(req.csv)
            provenance = req.provenance or "imported from CSV"
        else:
            rows = req.entries or []
            provenance = req.provenance or episode_orders.MANUAL_PROVENANCE
        order = episode_orders.save_order(req.datasource, req.show_id, req.name,
                                          rows, provenance, req.activate)
    except episode_orders.OrderError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # A watch rule may have renamed this show under the previous answer.
    _watch_state.clear()
    return {"name": req.name, **order}


@app.post("/api/episode-orders/activate")
async def activate_episode_order(req: EpisodeOrderSelection):
    """Choose the order this show renames by, or aired order with no name."""
    if not episode_orders.activate(req.datasource, req.show_id, req.name):
        raise HTTPException(status_code=404,
                            detail=f"No order named {req.name!r} for this show.")
    _watch_state.clear()
    return episode_orders.for_show(req.datasource, req.show_id)


@app.post("/api/episode-orders/forget")
async def forget_episode_order(req: EpisodeOrderSelection):
    """Delete one order. Deleting the active one returns the show to aired
    order rather than leaving it pointing at nothing."""
    if not req.name:
        raise HTTPException(status_code=400, detail="Name the order to delete.")
    removed = episode_orders.forget(req.datasource, req.show_id, req.name)
    if removed:
        _watch_state.clear()
    return {"removed": removed, **episode_orders.for_show(req.datasource, req.show_id)}


class WatchPauseRequest(BaseModel):
    paused: bool


@app.post("/api/watch-pause")
async def set_watch_pause(req: WatchPauseRequest):
    """Suspend or resume the watch loop for this session.

    Runtime only: the saved rules are untouched, so a restart resumes. The
    desktop tray uses this so "pause" cannot silently become "I disabled all
    your rules".
    """
    global _watch_paused
    _watch_paused = req.paused
    return {"paused": _watch_paused}


@app.get("/api/watch-log")
async def get_watch_log():
    """Last 50 auto-organize outcomes (in-memory ring, newest last)."""
    return {"log": _watch_log[-50:]}


# ─── Utility Endpoints ─────────────────────────────────────────────────

@app.get("/api/templates")
async def get_templates():
    return TEMPLATES


@app.get("/api/tokens")
async def get_tokens():
    """Every template token, from the one table apply_template validates
    against — so the palette can never list a token the formatter does not
    know, or miss one it does."""
    return TOKENS


class PreviewRequest(BaseModel):
    """A naming template plus a sample file's detected fields, for live preview."""
    template: str
    sample: dict = {}

    @field_validator("template")
    @classmethod
    def validate_template(cls, v: str) -> str:
        if len(v) > 500:
            raise ValueError("Template too long.")
        return v


class ManualNameRequest(BaseModel):
    """A name the user typed for one file, to be validated server-side."""
    original: str = PydanticField(min_length=1)
    stem: str
    output_dir: Optional[str] = None
    action: str = RenameAction.MOVE.value

    @field_validator("action")
    @classmethod
    def validate_action(cls, v: str) -> str:
        valid = {a.value for a in RenameAction}
        if v not in valid:
            raise ValueError(f"Invalid action: {v}. Must be one of: {valid}")
        return v


@app.post("/api/name")
async def validate_manual_name(req: ManualNameRequest):
    """Where a hand-typed name actually lands, by the same rules a template's.

    The browser had its own sanitizer, its own 200-CHARACTER cap and its own
    idea of the destination (always the source folder), so a hand-named file
    ignored the chosen Destination and a 200-character CJK name — ~600 bytes —
    was previewed happily and then failed the rename. One answer, from the
    code that builds every other name: `sanitize_filename`, the per-component
    BYTE budget, and the action's own base.
    """
    source = Path(req.original).expanduser()
    try:
        scope.require(source, "This file")
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    extension = source.suffix
    stem = sanitize_filename(req.stem)
    if not stem:
        raise HTTPException(
            status_code=422,
            detail="That name is empty once the characters a filename cannot "
                   "contain are removed. Type a name with at least one of them.")
    reserve = len(extension.encode("utf-8"))
    trimmed = truncate_component(stem, reserve=reserve)
    name = trimmed + extension

    # RENAME never leaves the file's own folder — that is the action's whole
    # meaning — so a Destination does not apply to it. Every other action
    # honours the one the user chose, which is what the browser ignored.
    base = source.parent
    if req.action != RenameAction.RENAME.value and req.output_dir:
        out_base = Path(req.output_dir).expanduser().resolve()
        try:
            scope.require(out_base, "The destination folder")
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        base = out_base

    return {
        "new_path": str(base / name),
        "new_name": name,
        # What the user typed versus what fits, so the UI can say so instead
        # of silently shortening.
        "truncated": trimmed != stem,
        "sanitized": stem != req.stem.strip(),
        "limit_bytes": MAX_NAME_BYTES - reserve,
    }


@app.post("/api/preview-template")
async def preview_template(req: PreviewRequest):
    """Format a template against a sample file using the SAME apply_template the
    real rename uses — so the preview can never drift from the actual output.
    Missing fields fall back to readable placeholders."""
    s = req.sample or {}

    def pick(key, default):
        val = s.get(key)
        return default if val in (None, "") else val

    # Music samples (media_type "music" from _file_entry) get music-flavored
    # placeholders. {title} resolves through "t" via the formatter's alias
    # loop, so ONE binding serves episode and track titles — a separate
    # "title" key would leak "Track Title" into TV previews for video samples
    # (their _file_entry carries title=None).
    is_music = s.get("media_type") == "music"
    bindings = {
        "n": pick("clean_name", "Show Name"),
        "y": pick("year", 2024),
        "s": s.get("season") if s.get("season") is not None else 1,
        "e": s.get("episode") if s.get("episode") is not None else 1,
        "e_end": s.get("episode_end"),
        "t": pick("title", "Track Title" if is_music else "Episode Title"),
        "absolute": s.get("absolute") if s.get("absolute") is not None else 1,
        "d": pick("date", "2024-01-01"),
        "source": pick("source", "WEB-DL"),
        "vf": pick("video_format", "1080p"),
        "group": pick("group", "GROUP"),
        "codec": pick("codec", "x265"),
        "audio": pick("audio", "AAC"),
        # Edition defaults EMPTY on purpose: most files have none, and the
        # formatter's cleanup collapses the surrounding "[]" — a placeholder
        # would make every preview claim an Extended cut.
        "edition": s.get("edition") or "",
        "part": s.get("part") or "",
        "partN": f" - Part {s['part']}" if s.get("part") else "",
        # Collections exist only after a TMDb match; a preview sample never has
        # one, so both render empty and the folder level simply does not appear.
        "collection": "",
        "collectionN": "",
        "id": pick("id", 0),
        # Ids exist only after matching (scan samples never carry them) —
        # empty here, so "[imdbid-{imdbid}]" previews collapse cleanly.
        "tmdbid": "",
        "imdbid": "",
        # Music tokens: real values from the parsed stem (parse_music_info),
        # placeholders otherwise. {track} zero-pads exactly like the real
        # music match path (zfill(2)) so preview and rename can't drift.
        "artist": pick("artist", "Artist"),
        "album": pick("album", "Album"),
        "track": str(s.get("track") or 1).zfill(2),
    }
    try:
        preview = apply_template(req.template, bindings)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid template: {exc}")
    # A typo renders as literal text ("{episode}" stays in the name), which
    # reads as a formatter bug rather than a typo. Name them instead.
    #
    # `empty` says the template names nothing at all — the sample would have
    # been the destination folder itself, which the renderer now refuses. The
    # card says so while the user is typing rather than at rename time.
    return {"preview": preview, "unknown": unknown_tokens(req.template),
            "empty": not preview.strip()}


# Display label for each rename action, served via /api/actions so the UI
# dropdown can never drift from the RenameAction enum again (KEEPLINK was fully
# implemented but unreachable for months because the list was hardcoded in
# index.html). Dict order = display order in the UI. (The per-action
# explanation strings were removed — the labels are self-explanatory.)
ACTION_LABELS = {
    RenameAction.RENAME:   "Rename (in-place)",
    RenameAction.TEST:     "Test (Dry Run)",
    RenameAction.MOVE:     "Move",
    RenameAction.KEEPLINK: "Move + Keep Link",
    RenameAction.COPY:     "Copy",
    RenameAction.REFLINK:  "Reflink copy (btrfs/XFS/ZFS — instant, no extra space)",
    RenameAction.HARDLINK: "Hard Link",
    RenameAction.SYMLINK:  "Symlink",
}


@app.get("/api/actions")
async def get_actions():
    items = [
        {"value": a.value, "label": label}
        for a, label in ACTION_LABELS.items()
    ]
    # Safety net: any enum member missing from ACTION_LABELS still gets listed,
    # so a future action can never silently vanish from the UI again.
    listed = {i["value"] for i in items}
    items.extend(
        {"value": a.value, "label": a.value.title()}
        for a in RenameAction if a.value not in listed
    )
    return items


# ─── Version / update check ────────────────────────────────────────────

# One check per 24 h, cached in memory (per process — a container restart
# re-checks, which is fine). Failures cache as "no update" so a GitHub outage
# or an offline LAN never delays a request beyond the 3 s timeout, and only
# once per day. CINESORT_UPDATE_CHECK=0 disables the outbound request entirely
# (deployment-layer knob, same pattern as CINESORT_BROWSE_ROOTS).
GITHUB_LATEST_URL = "https://api.github.com/repos/aiulian25/cinesort/releases/latest"
UPDATE_CHECK_INTERVAL = 86400.0
# Manual "Check for updates" bypasses the daily window but not this floor —
# a mashed button must not spam GitHub's unauthenticated rate limit (60/h/IP).
FORCE_CHECK_MIN_INTERVAL = 30.0
_update_cache: dict = {"checked_at": 0.0, "result": None, "failed": False}


# A release asset is only usable by the desktop updater when the release
# describes it well enough to verify: a byte size and a sha256 digest, both
# served to us by the GitHub API over TLS. An asset without them is dropped
# rather than passed on — the shell would otherwise have to choose between
# refusing it there or installing something it could not check.
_SHA256_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$", re.IGNORECASE)


def _verifiable_asset(asset: dict) -> Optional[dict]:
    """The fields the updater needs, or None when the asset cannot be verified."""
    name = asset.get("name")
    url = asset.get("browser_download_url")
    size = asset.get("size")
    digest = asset.get("digest")
    if not name or not url:
        return None
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        return None
    if not isinstance(digest, str) or not _SHA256_DIGEST.match(digest.strip()):
        return None
    return {"name": name, "url": url, "size": size, "digest": digest.strip().lower()}


def _version_tuple(v: str) -> tuple:
    """'v1.10.2' → (1, 10, 2); unparseable → () (compares as 'no update')."""
    try:
        return tuple(int(x) for x in v.strip().lstrip("v").split("."))
    except ValueError:
        return ()


async def _check_update(force: bool = False) -> tuple:
    """Returns (update_or_none, check_failed).

    Automatic path: one check per 24 h; a failure also backs off 24 h so an
    offline LAN never pays the 3 s timeout more than once a day. Forced path
    (the Settings "Check for updates" button): only the 30 s floor applies —
    and failure is REPORTED, because a person who explicitly clicked deserves
    the truth instead of a silent "no update"."""
    if os.environ.get("CINESORT_UPDATE_CHECK", "1") == "0":
        return None, False
    now = time.time()
    window = FORCE_CHECK_MIN_INTERVAL if force else UPDATE_CHECK_INTERVAL
    if now - _update_cache["checked_at"] < window:
        return _update_cache["result"], _update_cache["failed"]
    # Stamp BEFORE the request so failures also back off.
    _update_cache["checked_at"] = now
    _update_cache["result"] = None
    _update_cache["failed"] = False
    try:
        async with httpx.AsyncClient(
            timeout=3.0, headers={"Accept": "application/vnd.github+json"}
        ) as client:
            resp = await client.get(GITHUB_LATEST_URL)
            resp.raise_for_status()
            data = resp.json()
        latest = (data.get("tag_name") or "").lstrip("v")
        latest_t = _version_tuple(latest)
        if latest_t and latest_t > _version_tuple(app.version):
            raw_assets = [a for a in (data.get("assets") or []) if isinstance(a, dict)]
            verifiable = [v for v in (_verifiable_asset(a) for a in raw_assets) if v]
            _update_cache["result"] = {
                "latest": latest,
                "url": data.get("html_url")
                       or "https://github.com/aiulian25/cinesort/releases",
                # Asset list so the desktop shell can auto-download the right
                # package (type+arch) instead of sending users to the release
                # page. Only assets the release describes with a size AND a
                # sha256 digest are listed: the downloader verifies both, and
                # an asset that cannot be verified must not be offered as if
                # it could. The count of the rest is reported so the shell can
                # say WHY there is nothing to download.
                "assets": verifiable,
                "unverified_assets": len(raw_assets) - len(verifiable),
            }
    except Exception:
        # Best-effort on the automatic path: no update info beats a slow or
        # failing Settings modal. The flag lets the forced path be honest.
        _update_cache["failed"] = True
    return _update_cache["result"], _update_cache["failed"]


@app.get("/api/health")
async def health():
    """Liveness, for the container's own probe and for the desktop shell.

    Served to loopback and carrying nothing an outsider could use: the probe
    runs every 30 s and must not need the token, so the answer must not be
    worth having. `instance` is a one-way digest of this launch's token — the
    shell compares it before it will treat whatever answered on that port as
    its own backend, because the port it chose can be taken by anything local
    in the gap between choosing it and the backend binding it.
    """
    return {"status": "ok", "instance": instance_id()}


@app.get("/api/version")
async def get_version(force: bool = Query(False)):
    """Running version + available update (or null). Never raises; never
    returns anything sensitive — safe on every build target.

    ?force=1 (the Settings "Check for updates" button) bypasses the daily
    cache window (30 s floor only) and adds honest status fields:
    check_disabled when the deployment kill-switch is set — a manual click
    does not override an admin's CINESORT_UPDATE_CHECK=0 — and check_failed
    when GitHub could not be reached."""
    if force and os.environ.get("CINESORT_UPDATE_CHECK", "1") == "0":
        return {"version": app.version, "update": None, "check_disabled": True}
    update, failed = await _check_update(force=force)
    resp = {"version": app.version, "update": update}
    if force and failed:
        resp["check_failed"] = True
    return resp


# ─── History Endpoints ─────────────────────────────────────────────────

CSV_COLUMNS = ("id", "timestamp", "action", "original", "destination", "success",
               "error", "batch_id", "template", "datasource", "confidence",
               "title", "year", "season", "episode", "tmdbid", "imdbid",
               # Which naming record this row carries: the schema version when
               # it can be re-rendered exactly, empty when it predates them.
               "naming_version")

# Spreadsheets execute a cell that starts with one of these. A media file can
# legitimately be named "=Movie.2010.mkv", and a title comes from a provider —
# neither is trusted input, and "open the export in Excel" is the whole point of
# the feature. Prefixing with an apostrophe is the standard neutralization.
_CSV_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value) -> str:
    """One cell, safe to open in a spreadsheet (CWE-1236)."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_CSV_FORMULA_LEAD):
        return "'" + text
    return text


def _history_rows(entries: list):
    """CSV rows, flattening the metadata dict into its own columns."""
    yield CSV_COLUMNS
    for entry in entries:
        meta = entry.metadata or {}
        row = {
            "id": entry.id, "timestamp": entry.timestamp, "action": entry.action,
            "original": entry.original, "destination": entry.destination,
            "success": entry.success, "error": entry.error, "batch_id": entry.batch_id,
            "template": entry.template, "datasource": entry.datasource or meta.get("datasource"),
            "confidence": entry.confidence,
            "title": meta.get("show") or meta.get("title"),
            "year": meta.get("show_year") or meta.get("year"),
            "season": meta.get("season"), "episode": meta.get("episode"),
            "tmdbid": meta.get("tmdbid"), "imdbid": meta.get("imdbid"),
            "naming_version": (entry.naming or {}).get("version"),
        }
        yield [_csv_safe(row[column]) for column in CSV_COLUMNS]


class ReapplyRequest(BaseModel):
    """Re-render one past match under a different template.

    Addressed by entry ID, not by position: get_recent() is newest-first, so an
    index shifts the moment anything else is renamed — and acting on the wrong
    entry here means renaming the wrong file.
    """
    id: str
    template: str
    output_dir: Optional[str] = None

    @field_validator("template")
    @classmethod
    def validate_template(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Template must not be empty.")
        return v


def _plan_base(original: Path, out_base: Optional[Path], is_series: bool) -> Path:
    """Where a planned destination is rooted when no Destination is set.

    Series templates carry their own `{n}/Season {s}/` levels, so they root at
    the folder ABOVE the season folder; films root beside the file. Shared by
    the live match and /api/plan so a re-planned row lands exactly where a
    fresh match of that file would have put it.
    """
    if out_base is not None:
        return out_base
    return original.parent.parent if is_series else original.parent


def _plan_preview(new_path: Path, is_series: bool) -> str:
    """The short form the right-hand pane shows. Same sharing rule as above."""
    if is_series and len(new_path.parents) > 2:
        return str(new_path.relative_to(new_path.parents[2]))
    return new_path.name


def bindings_from_metadata(meta: dict) -> dict:
    """Template bindings rebuilt from a stored match — the same keys the live
    match path binds, so a re-apply and a fresh match render identically."""
    meta = meta or {}
    is_music = bool(meta.get("artist") or meta.get("album"))
    part = meta.get("part")
    return {
        "n": meta.get("show") or meta.get("title") or "",
        "y": meta.get("show_year") or meta.get("year") or "",
        "s": meta.get("season"),
        "e": meta.get("episode"),
        "e_end": meta.get("episode_end"),
        # The joined span title when one was stored (multi-episode files),
        # else the single episode's.
        "t": meta.get("range_title") or meta.get("title") or "",
        "absolute": meta.get("absolute"),
        "d": meta.get("air_date") or "",
        "source": meta.get("source") or "",
        "vf": meta.get("video_format") or "",
        "group": meta.get("group") or "",
        "codec": meta.get("codec") or "",
        "audio": meta.get("audio") or "",
        "edition": meta.get("edition") or "",
        "part": part or "",
        "partN": f" - Part {part}" if part else "",
        "collection": meta.get("collection") or "",
        "collectionN": (f"{meta['collection']}/" if meta.get("collection") else ""),
        "id": meta.get("tmdbid") or meta.get("imdbid") or "",
        "tmdbid": meta.get("tmdbid") or "",
        "imdbid": meta.get("imdbid") or "",
        "artist": meta.get("artist") or "",
        "album": meta.get("album") or "",
        "track": str(meta.get("track") or "").zfill(2) if is_music else "",
    }


# The template tokens that describe the FILE rather than the title it was
# matched to. A remap moves the title; these stay with the file they were read
# from, exactly as the live match binds them from the scanned entry.
FILE_DERIVED_BINDINGS = {
    "source": "source", "vf": "video_format", "group": "group",
    "codec": "codec", "audio": "audio", "edition": "edition", "part": "part",
}


class NotRenderable(ValueError):
    """A row whose destination cannot be rebuilt from what it carries."""


def _with_subtitle_tag(source: Path, new_path: Path) -> Path:
    """Give a subtitle back the language tag the template dropped.

    A subtitle is named from its video's metadata, so the template renders a
    VIDEO name and `.en` is lost. The live match has carried this post-pass
    all along; the re-plan did not, so editing the template renamed
    `Show.S01E01.en.srt` to `Show - S01E01 - Pilot.srt` — the tag a media
    server picks the track by, and the only thing telling two subtitles of
    one episode apart.
    """
    if not is_subtitle_file(source):
        return new_path
    tag = normalize_subtitle_tag(extract_subtitle_lang_tag(source))
    if not tag:
        return new_path
    # Same byte budget build_new_path applies: the tag is appended after
    # truncation, so it has to be reserved for explicitly.
    stem = truncate_component(
        new_path.stem, reserve=len((tag + new_path.suffix).encode("utf-8")))
    return new_path.with_name(stem + tag + new_path.suffix)


def _render_row(original: str, scanned: Optional[dict], metadata: Optional[dict],
                template: str, out_base: Optional[Path]) -> tuple:
    """This file's destination under `metadata`, from stored values only.

    No provider is contacted, so a remap, a template edit or a Destination
    change re-renders instantly and offline. Returns (new_path, is_series).

    Music is refused rather than approximated: its live binding decides
    between the folder's album name and MusicBrainz's from information the
    stored metadata does not keep, and an approximation would rename the album
    folder the user ripped into.
    """
    meta = metadata or {}
    if meta.get("artist") or meta.get("album"):
        raise NotRenderable("Music matches cannot be re-planned without matching "
                            "again. Run Match for this file.")
    is_series = bool(meta.get("show"))
    if not is_series and not meta.get("title"):
        raise NotRenderable("This match carries no title to plan from. "
                            "Run Match again for this file.")

    # Checked on the resolved path, but planned from the path as given — the
    # live match builds beside a symlinked file, not beside its target.
    scope.require(original, "Planning")
    source = Path(original)

    bindings = bindings_from_metadata(meta)
    scanned = scanned or {}
    for token, field in FILE_DERIVED_BINDINGS.items():
        bindings[token] = scanned.get(field) or ""
    part = scanned.get("part")
    bindings["partN"] = f" - Part {part}" if part else ""
    if is_series:
        # The file's own range end and absolute number, as the live match
        # binds them — the title supplies season and episode.
        bindings["e_end"] = scanned.get("episode_end")
        bindings["absolute"] = scanned.get("absolute") or meta.get("absolute") or ""

    try:
        new_path = build_new_path(source, template, bindings,
                                  _plan_base(source, out_base, is_series))
        new_path = _with_subtitle_tag(source, new_path)
    except EmptyName as exc:
        # A row the current template cannot name: reported per row like any
        # other unrenderable one, not as a broken plan.
        raise NotRenderable(str(exc))
    except Exception as exc:
        raise ValueError(f"Invalid template: {exc}")
    return new_path, is_series


class PlanRow(BaseModel):
    """One row of the plan, as the client holds it.

    `metadata` rows are re-rendered under the current template and
    Destination. `path` rows keep the destination they carry — a name the
    user typed, or a music match (see _render_row) — because a template edit
    has no business overriding either.
    """
    original: str = PydanticField(min_length=1)
    file: dict = {}
    metadata: Optional[dict] = None
    path: Optional[str] = None
    # Only selected rows are renamed, so only they can collide.
    selected: bool = True
    # "Rename → (N)": make this row's name unique on disk and within the plan.
    unique: bool = False
    replace_existing: bool = False


class PlanRequest(BaseModel):
    rows: list[PlanRow] = PydanticField(max_length=MAX_BATCH_FILES)
    template: str = PydanticField(min_length=1)
    output_dir: Optional[str] = None
    action: str = "move"

    @field_validator("action")
    @classmethod
    def validate_action(cls, v: str) -> str:
        valid = {a.value for a in RenameAction}
        if v not in valid:
            raise ValueError(f"Invalid action: {v}. Must be one of: {valid}")
        return v


def _plan_operations(req: "PlanRequest", action: RenameAction,
                     out_base: Optional[Path]) -> tuple:
    """(rows_out, selected_ops, conflicts, files_by_path) for this plan.

    Blocking — call in a worker. Every row is rendered (which checks scope,
    resolving paths) and every selected destination is looked up on disk;
    on the event loop, a 50,000-row plan held every other request for its
    whole duration.
    """
    rendered = []
    for row in req.rows:
        entry = {"original": row.original, "error": None}
        try:
            if row.path:
                new_path, is_series = Path(row.path), False
            else:
                new_path, is_series = _render_row(row.original, row.file, row.metadata,
                                                  req.template, out_base)
        except (NotRenderable, ValueError) as exc:
            # A row the plan cannot speak for is excluded from it, visibly,
            # rather than carried along with a path from an older template.
            entry["error"] = str(exc)
            rendered.append((row, entry, None, False))
            continue
        effective = planner.effective_destination(Path(row.original), new_path, action)
        rendered.append((row, entry, effective, is_series))

    # Names are claimed in two passes so the row the user did NOT bump keeps
    # its name and the bumped one moves out of the way — whichever order the
    # rows happen to be in.
    taken: set = set()
    for unique_pass in (False, True):
        for index, (row, entry, effective, is_series) in enumerate(rendered):
            if effective is None or not row.selected or row.unique != unique_pass:
                continue
            if row.unique:
                try:
                    effective = planner.unique_destination(
                        Path(row.original), effective, action, taken,
                        planner.occupied_on_disk)
                except ValueError as exc:
                    entry["error"] = str(exc)
                    rendered[index] = (row, entry, None, is_series)
                    continue
                rendered[index] = (row, entry, effective, is_series)
            taken.add(str(effective))

    rows_out, selected_ops = [], []
    for row, entry, effective, is_series in rendered:
        if effective is not None:
            entry.update(new_path=str(effective), new_name=effective.name,
                         preview=(effective.name if action == RenameAction.RENAME
                                  else _plan_preview(effective, is_series)))
            if row.selected:
                selected_ops.append({"original": row.original,
                                     "new_path": str(effective),
                                     "replace_existing": row.replace_existing})
        rows_out.append(entry)

    files_by_path = {row.original: row.file for row in req.rows}
    conflicts = _decorate_conflicts(planner.find_conflicts(selected_ops, action),
                                    files_by_path)
    return rows_out, selected_ops, conflicts, files_by_path


@app.post("/api/plan")
async def plan_rows(req: PlanRequest):
    """The exact operations a Rename would submit right now, and what stands
    in their way.

    Paths used to be rendered once, at Match time, and trusted from then on:
    a template or Destination edit changed the preview card but not one row,
    conflicts were checked against the template path rather than the path the
    chosen action uses, "Rename → (2)" picked a suffix without looking at the
    disk or the rest of the batch, and History recorded whatever template was
    in the box at the moment of the click. This is the single place those are
    decided; the client calls it after every relevant edit and submits what
    it returns.

    No provider is contacted. Returns each row's effective `new_path` — for
    RENAME, the in-place path it will really take — and one conflict record
    per destination, listing every selected source that lands there.
    """
    action = RenameAction(req.action)
    try:
        out_base = (scope.require(req.output_dir, "The destination folder")
                    if req.output_dir else None)
    except OutsideRoots as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    rows_out, selected_ops, conflicts, files_by_path = await asyncio.to_thread(
        _plan_operations, req, action, out_base)
    # What this batch would write, per destination filesystem. Computed here
    # because the plan already holds every selected operation — a separate
    # endpoint would walk the same rows again, and a forecast that can
    # disagree with the plan it describes is worse than none.
    sized_ops = [{**operation,
                  "size": (files_by_path.get(operation["original"]) or {}).get("size")}
                 for operation in selected_ops]
    forecast = await asyncio.to_thread(capacity.forecast, sized_ops, action.value)
    return await _batch_response({
        "rows": rows_out, "conflicts": conflicts, "action": action.value,
        "capacity": forecast,
        # Echoed so the client can tell which settings this plan is FOR —
        # and so History records the template that produced these paths.
        "template": req.template, "output_dir": req.output_dir})


def _reapply_inputs(entry, template: str) -> tuple:
    """`(bindings, base, warnings)` for re-rendering this entry.

    The snapshot is the lossless record and is used whenever it is there. An
    entry written before snapshots existed is still readable, but what it
    can offer is a rebuild from the MATCH metadata — which never held the
    file's quality tags, its release group, an episode range, a part number or
    the album actually chosen — so the caller is told, rather than handed a
    name that quietly differs from the one the file got.
    """
    snapshot = entry.naming if isinstance(entry.naming, dict) else None
    if snapshot and snapshot.get("version") != NAMING_SNAPSHOT_VERSION:
        raise HTTPException(
            status_code=409,
            detail=f"This entry's naming record is version "
                   f"{snapshot.get('version')}, which this version of CineSort "
                   f"cannot replay. Match the file again instead.")
    if snapshot and isinstance(snapshot.get("bindings"), dict):
        base = snapshot.get("base")
        if not base:
            return snapshot["bindings"], None, [
                "This entry does not record where its name was rooted — "
                "choose a Destination."]
        return snapshot["bindings"], Path(base), []

    if not entry.metadata:
        raise HTTPException(
            status_code=409,
            detail="No stored metadata for this entry — it predates rich history.")
    warnings = [
        "This entry predates the naming record, so it can only be re-rendered "
        "from the matched title. Quality tags, release group, episode ranges, "
        "part numbers and the chosen album were never stored for it — check "
        "the new name before accepting it."
    ]
    # Without a recorded base, the old default was the saved destination's
    # PARENT, which re-created the folders the file already sits in:
    # Show/Season 1/Show/Season 1/file. A template that builds folders
    # therefore needs the user to say where its root is.
    if "/" in template:
        return bindings_from_metadata(entry.metadata), None, warnings + [
            "This template creates folders and the original base was not "
            "recorded, so choose a Destination — re-using the file's current "
            "folder would nest the same structure twice."]
    return bindings_from_metadata(entry.metadata), Path(entry.destination).parent, warnings


@app.post("/api/history/reapply")
async def reapply_template(req: ReapplyRequest):
    """The path this entry WOULD have got under `template`, computed entirely
    from what was stored — no provider is contacted, so this works offline and
    costs nothing. The caller then feeds it to /api/rename, so history and undo
    stay the single path that touches files."""
    entry = next((e for e in history.get_recent(1000) if e.id == req.id), None)
    if entry is None:
        raise HTTPException(status_code=404, detail="No such history entry.")

    # What this entry says about the file has to still be true of the file.
    # A re-apply used to take entry.destination on trust, so it would happily
    # plan a rename of a path that had been undone, moved or replaced since.
    if entry.undone_at:
        raise HTTPException(
            status_code=409,
            detail="This entry was undone, so the file is no longer where it "
                   "says. Match the file again instead.")
    current = Path(entry.destination)
    present = describe_path(current)
    if present is None:
        raise HTTPException(
            status_code=409,
            detail=f"{current.name} is no longer at the path this entry "
                   f"recorded, so there is nothing to re-apply.")
    if entry.identity and not _identity_matches(entry.identity, present):
        raise HTTPException(
            status_code=409,
            detail=f"The file at {current} is not the one this entry renamed "
                   f"— it has been replaced since. Match it again instead.")

    bindings, base, warnings = _reapply_inputs(entry, req.template)

    out_base = None
    if req.output_dir:
        out_base = Path(req.output_dir).expanduser().resolve()
        try:
            scope.require(out_base, "The destination folder")
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
    if out_base is None and base is None:
        raise HTTPException(status_code=409, detail=" ".join(warnings))

    try:
        new_path = build_new_path(current, req.template, bindings, out_base or base)
    except EmptyName as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"original": entry.destination, "new_path": str(new_path),
            "new_name": new_path.name, "unchanged": str(new_path) == entry.destination,
            # What this answer was built from, so the dialog can say whether it
            # is a reproduction or a best effort.
            "source": "naming" if entry.naming else "metadata",
            "snapshot_version": (entry.naming or {}).get("version"),
            "warnings": warnings}


@app.get("/api/history/export.csv")
async def export_history_csv(limit: int = 1000):
    """The whole log as CSV — the answer to the 1000-entry cap.

    Streamed so a full log never materializes as one string in memory.
    """
    def generate():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        for row in _history_rows(history.get_recent(limit)):
            writer.writerow(row)
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)

    return StreamingResponse(
        generate(), media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="cinesort-history.csv"'})


@app.get("/api/history")
async def get_history(limit: int = 50):
    """Get recent rename operations.

    `warnings` carries what the user would otherwise never learn: a log that
    had to be quarantined, and what the last interrupted batch left behind.
    """
    entries = history.get_recent(limit)
    warnings = list(_recovery_notes)
    if history.problem:
        warnings.insert(0, history.problem)
    return {"warnings": warnings, "history": [
        {
            "id": e.id,
            "timestamp": e.timestamp,
            "action": e.action,
            "original": e.original,
            "destination": e.destination,
            "success": e.success,
            "error": e.error,
            "batch_id": e.batch_id,
            "metadata": e.metadata,
            "template": e.template,
            "confidence": e.confidence,
            "datasource": e.datasource,
            # Why a row offers no Undo button. `identity` stays server-side:
            # the browser has no use for inode numbers.
            "noop": e.noop,
            "undone_at": e.undone_at,
            # A step the operation promised and could not finish, so the row
            # can say so long after the results dialog is gone.
            "partial": e.partial,
            # The render inputs, so a re-apply can be reproduced from the row
            # the user is looking at and the dialog can say whether it is a
            # reproduction or a best effort.
            "naming": e.naming,
        }
        for e in entries
    ]}


@app.post("/api/undo/{operation_id}")
async def undo_operation(operation_id: str):
    """Undo a specific rename operation."""
    success, message = history.undo(operation_id)
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


@app.post("/api/undo-batch/{batch_id}")
async def undo_batch(batch_id: str):
    """Undo every undoable entry of a rename batch (reverse order)."""
    results = history.undo_batch(batch_id)
    if not results:
        raise HTTPException(status_code=404, detail="Batch not found or nothing to undo")
    return {
        "total": len(results),
        "success": sum(1 for r in results if r["success"]),
        "results": results,
    }


@app.delete("/api/history")
async def clear_history():
    """Clear all history."""
    history.clear_history()
    return {"success": True, "message": "History cleared"}


# ─── Settings Endpoints ────────────────────────────────────────────────────────

@app.get("/api/settings")
async def get_settings():
    """
    Return which API keys are currently active.
    NEVER returns key values — only presence booleans and the config file path
    so the UI can show where to edit manually if needed.
    """
    status = read_config_status()
    in_file = read_file_keys()
    low, review = _thresholds()
    return {
        "tmdb_key_set": status.get("TMDB_API_KEY", False),
        "omdb_key_set": status.get("OMDB_API_KEY", False),
        "acoustid_key_set": status.get("ACOUSTID_API_KEY", False),
        # Removable = stored in keys.env (UI-owned). A key that's active but not
        # in the file came from the environment (Docker compose / systemd) — the
        # UI shows a "managed there" hint instead of a Remove button, since a
        # click couldn't persistently delete it.
        "tmdb_key_removable": in_file.get("TMDB_API_KEY", False),
        "omdb_key_removable": in_file.get("OMDB_API_KEY", False),
        "acoustid_key_removable": in_file.get("ACOUSTID_API_KEY", False),
        # Let the UI show where the file lives (helpful for power users)
        "config_file": str(config_file()),
        # Indicate whether each client is actually usable right now
        "tmdb_enabled": tmdb.enabled,
        "omdb_enabled": omdb.enabled,
        # Acoustic identification needs BOTH halves: a key (the external
        # lookup) and fpcalc (the local fingerprint). The UI offers the
        # action only when both are there, and says which is missing.
        "acoustid_enabled": acoustid.enabled,
        "fpcalc_available": audio_fingerprint.available(),
        # Metadata language (not a secret — safe to echo back for the UI field)
        "tmdb_language": os.environ.get("TMDB_LANGUAGE", ""),
        # Confidence thresholds — the frontend adopts these at startup so all
        # build targets share one gate (see _thresholds() above).
        "low_confidence": low,
        "review_confidence": review,
        "watch_interval": _watch_interval(),
        "watch_settle_polls": _watch_settle_polls(),
        "cache_ttl": provider_cache.ttl,
        # Desktop only; the page hides the control when not in Electron.
        "keep_in_tray": os.environ.get("CINESORT_TRAY", "0") == "1",
        # Which of these come from the ENVIRONMENT rather than keys.env. An
        # env var wins on every restart (config.load_config never overwrites
        # one), so a Settings edit to such a knob would not survive — the UI
        # says so instead of silently losing the change.
        # Problems found reading keys.env at startup — an invalid value is
        # ignored (the default applies), and the user is told rather than left
        # running on a configuration they cannot see. Sentences only; a
        # rejected value is never echoed, because that file holds API keys.
        "config_problems": list(user_config.load_problems),
        "tuning_managed_in_env": {
            name.lower().replace("cinesort_", ""): name in _ENV_SUPPLIED_TUNING
            for name in TUNING_KEYS
        },
    }


def _effective_tuning() -> dict:
    """The tuning values in force right now, by their request field names."""
    low, review = _thresholds()
    return {"low_confidence": low, "review_confidence": review,
            "watch_interval": _watch_interval(), "cache_ttl": provider_cache.ttl}


def _merged_tuning(req: "SettingsRequest") -> dict:
    """What the tuning would be if this request were applied.

    The request alone cannot be judged: `low_confidence=0.95` is fine in
    isolation and nonsense against a review threshold of 0.6, which is exactly
    what the old per-request check missed — it compared the two fields only
    when BOTH were sent.
    """
    merged = _effective_tuning()
    for field in merged:
        value = getattr(req, field, None)
        if value is not None:
            merged[field] = value
    return merged


@app.post("/api/settings")
async def post_settings(req: SettingsRequest):
    """
    Save settings to ~/.config/cinesort/keys.env (desktop installs) and apply
    them to the running process — no restart required.

    Validated as one configuration: a change is merged with the values in
    force and the whole result is checked, so a partial save cannot invert the
    confidence thresholds. The file is written BEFORE the process changes, so a
    failed write leaves runtime exactly as it was. A value the environment
    supplies is saved but not applied — the environment wins on every restart
    (see app/core/config.py), and the response says which keys that happened
    to. The response carries the EFFECTIVE settings, so the UI shows what is
    actually in force rather than what it asked for.
    """
    global tmdb, omdb

    # One validation pass, over the merged configuration.
    merged = _merged_tuning(req)
    if merged["low_confidence"] >= merged["review_confidence"]:
        raise HTTPException(status_code=422, detail={
            "errors": {"low_confidence":
                       f"must stay below the auto-rename threshold "
                       f"({merged['review_confidence']:g}); otherwise every "
                       f"match is both weak and auto-renameable"},
            "effective": _effective_tuning(),
        })

    updates: dict[str, str] = {}
    # Removal is explicit (the "Remove" button sends clear_tmdb/clear_omdb);
    # a blank field means "keep", never "clear". A non-empty value replaces.
    if req.clear_tmdb:
        updates["TMDB_API_KEY"] = ""
    elif req.tmdb_key != "":
        updates["TMDB_API_KEY"] = req.tmdb_key

    if req.clear_omdb:
        updates["OMDB_API_KEY"] = ""
    elif req.omdb_key != "":
        updates["OMDB_API_KEY"] = req.omdb_key

    # Language: unlike the keys (empty = keep, they're write-only password
    # fields), the language field is visible and prefilled — empty means
    # "clear back to TMDb's default English". save_config removes the entry
    # on "".
    if req.tmdb_language != "":
        updates["TMDB_LANGUAGE"] = req.tmdb_language
    elif "tmdb_language" in (req.model_fields_set or set()):
        updates["TMDB_LANGUAGE"] = ""

    # Runtime tuning. None = untouched, so saving an API key cannot rewrite a
    # threshold the user never opened.
    for field, key in (("low_confidence", "CINESORT_LOW_CONFIDENCE"),
                       ("review_confidence", "CINESORT_REVIEW_CONFIDENCE"),
                       ("watch_interval", "CINESORT_WATCH_INTERVAL"),
                       ("cache_ttl", "CINESORT_CACHE_TTL")):
        value = getattr(req, field)
        if value is not None:
            updates[key] = str(value)
    if req.keep_in_tray is not None:
        updates["CINESORT_TRAY"] = "1" if req.keep_in_tray else "0"

    not_applied: dict[str, str] = {}
    if updates:
        # Rejected per key rather than silently dropped: the config layer has
        # tighter bounds than the request model (a 999999-second interval was
        # accepted by the API and discarded by the file), so this is where the
        # two agree.
        problems = validate_updates(updates)
        if problems:
            raise HTTPException(status_code=422, detail={
                "errors": {key.lower().replace("cinesort_", "").replace("_api_key", "_key"):
                           f"{reason}" for key, reason in problems.items()},
                "effective": _effective_tuning(),
            })
        try:
            # File first, then the process. A failed write must not leave
            # runtime on a value the disk does not have.
            not_applied = save_config(updates)
        except OSError as exc:
            # A refusal that already explains itself (config.UnsafeConfigPath
            # names the path and the reason) is reported verbatim; a plain
            # filesystem error carries only an errno string, which needs the
            # sentence around it.
            reason = (f"{exc}" if exc.strerror is None
                      else f"{config_file()} could not be written "
                           f"({exc.strerror}).")
            raise HTTPException(status_code=500, detail={
                "errors": {"file": f"{reason} Nothing was changed."},
                "effective": _effective_tuning(),
            })

    # TTLCache reads self.ttl on every set(), so the new value applies to the
    # next cached response. Entries already stored keep their OLD expiry, which
    # would make a shortened TTL a lie — clear them. Only when the save
    # actually took effect: an environment-managed TTL is not ours to change.
    if (req.cache_ttl is not None
            and "CINESORT_CACHE_TTL" not in not_applied
            and req.cache_ttl != provider_cache.ttl):
        provider_cache.ttl = float(req.cache_ttl)
        provider_cache.clear()

    # Re-instantiate API clients so the new keys take effect immediately
    # without needing an app restart.
    old_tmdb = tmdb
    old_omdb = omdb
    tmdb = TMDbClient()
    omdb = OMDbClient()
    await old_tmdb.close()
    await old_omdb.close()

    # Cached responses may have been fetched with the old key/metadata
    # language — drop them so a settings change takes effect immediately
    # instead of after the TTL.
    provider_cache.clear()

    status = read_config_status()
    return {
        "success": True,
        "tmdb_key_set": status.get("TMDB_API_KEY", False),
        "omdb_key_set": status.get("OMDB_API_KEY", False),
        "acoustid_key_set": status.get("ACOUSTID_API_KEY", False),
        "tmdb_enabled": tmdb.enabled,
        "omdb_enabled": omdb.enabled,
        "acoustid_enabled": acoustid.enabled,
        "fpcalc_available": audio_fingerprint.available(),
        # What is in force now — not what was asked for. The UI adopts these.
        "effective": _effective_tuning(),
        # Saved, but the environment still decides this one until it changes.
        "not_applied": {key.lower().replace("cinesort_", ""): reason
                        for key, reason in not_applied.items()},
    }


# What the last run left behind, reported by /api/history so the user is told
# rather than left to notice. Filled once, at startup.
_recovery_notes: list = []


@app.on_event("startup")
async def _start_watcher():
    global _watch_task
    # Before anything else can write to it: a batch interrupted last time has
    # files on disk whose history rows only exist in the journal, and undo
    # needs them. Never fatal — a startup that cannot reconcile must still
    # serve the app.
    try:
        _recovery_notes.extend(history.recover())
    except Exception as exc:   # pragma: no cover - defensive
        _recovery_notes.append(f"recovery failed: {_sanitize_error(exc)}")
    for note in _recovery_notes:
        print(f"[cinesort] history recovery: {note}", file=sys.stderr, flush=True)
    _watch_task = asyncio.create_task(_watch_loop())


@app.on_event("shutdown")
async def shutdown():
    """Stop taking work, let what is running finish, then close everything.

    The old version cancelled the watch task without awaiting it and never
    closed the MusicBrainz client, so a shutdown during a watch run left the
    cancellation unobserved and one HTTP pool open. Nothing here can make a
    half-finished batch whole — the journal records an operation that never
    reported back (app/core/journal.py), and the next start turns it into a
    visible interrupted row — but a batch that only needs another second
    should get it.
    """
    jobs.stop_admission()
    if _watch_task:
        _watch_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(_watch_task),
                                   timeout=SHUTDOWN_DRAIN_SECONDS)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass          # cancelled is the expected outcome; a timeout is logged below
    if not await asyncio.to_thread(jobs.drain, SHUTDOWN_DRAIN_SECONDS):
        active = jobs.active
        print(f"[cinesort] shutting down with a {active.kind} still running "
              f"({active.id}); it will appear as interrupted in History.",
              file=sys.stderr, flush=True)
    for client in (tmdb, tvmaze, omdb, mb):
        try:
            await client.close()
        except Exception:     # pragma: no cover - one bad pool must not block the rest
            pass
