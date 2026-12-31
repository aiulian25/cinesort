"""
Media Renamer — FastAPI backend.
Serves the web UI and provides API endpoints for scanning, matching, and renaming.
"""

import sys

# Enforce minimum Python version before any other import.
if sys.version_info < (3, 11):
    sys.exit(
        f"CineSort requires Python 3.11 or later.\n"
        f"Running under Python {sys.version}.\n"
        f"Please install Python 3.11+ or rebuild the application venv."
    )

import logging
import math
import os
import re
import time
import asyncio
from contextlib import contextmanager

import httpx
from pathlib import Path
from typing import Annotated, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.staticfiles import StaticFiles
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field as PydanticField, field_validator, model_validator

from app import __version__
from app.core.detector import (
    detect, MediaType, is_video_file, is_subtitle_file, is_sample_or_extra,
    VIDEO_EXTENSIONS, SUBTITLE_EXTENSIONS, AUDIO_EXTENSIONS,
    extract_subtitle_lang_tag, ids_disagree, normalize_subtitle_tag,
)
from app.core.matcher import (
    cascade_breakdown, name_similarity, normalize, years_conflict, METRIC_LABELS,
)
from app.core.formatter import (
    apply_template, build_new_path, EmptyName, MAX_NAME_BYTES,
    TEMPLATES, TOKENS, sanitize_filename,
    truncate_component, unknown_tokens,
)
from app.core.renamer import (commit_to, describe_path, execute_rename, validate_destination,
                              RenameAction, RenameResult)
from app.core.history import (history, HistoryEntry, HistoryCommitError, RenameHistory, _identity_matches,
                              _prune_empty_dirs, _common_ancestor)
from app.core.jobs import (Busy, FileLock, LIBRARY_LOCK_TIMEOUT,
                            SHUTDOWN_DRAIN_SECONDS, jobs)
from app.core.scope import browse_roots, OutsideRoots, require_pair
from app.core import scope, audio_tags
from app.core import planner
from app.core.journal import Journal
from app.core.auth import (
    SIGN_IN_PATH, SIGN_IN_REQUIRED, TOKEN_HEADER, TOKEN_QUERY, check_request,
    instance_id, redact_token, sign_in_enabled,
)
from app.core import login
from app.core import decision
from app.core import config as user_config
from app.core.config import (load_config, save_config, read_config_status,
                             read_file_keys, config_file, snapshot_environment,
                             validate_updates)
from app.core.watches import enabled_rules, load_watches, rule_key, save_watches
from app.core.prefs import load_prefs, save_prefs, PrefsConflict, MAX_CUSTOM_PRESETS
from app.core import sessions as review_sessions
from app.core import plan_io
from app.core import profiles as org_profiles
from app.core import media_probe
from app.core import capacity
from app.core import checksums
from app.core import corrections
from app.core import match_store
from app.core import episode_orders
from app.core import inventory as library_inventory
from app.core.aliases import (
    context_key, forget_alias, load_aliases, lookup_alias, save_alias,
)
from app.core import sidecar
from app.core.sidecar import write_sidecars_for
from app.api.tmdb import SearchResults, TMDbClient
from app.api.tvmaze import TVMazeClient
from app.api.omdb import OMDbClient
from app.api.musicbrainz import MusicBrainzClient, MBRelease, MBTrack
from app.api.fingerprint import AcoustIDClient
from app.core import fingerprint as audio_fingerprint
from app.api import retry
from app.api.retry import with_retry
from app.core.cache import cached as _cached, job_local, provider_cache, configure_provider_cache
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
configure_provider_cache()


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
        session=_session_token,
    )
    if refusal is not None:
        status_code, detail = refusal
        # sign_in is what tells the page to show its sign-in screen rather
        # than an error it cannot act on.
        return JSONResponse({"detail": detail, "sign_in": refusal == SIGN_IN_REQUIRED},
                            status_code=status_code)
    return await call_next(request)


def _session_token() -> Optional[str]:
    """The token a signed-in page holds. The password behind it is created
    here, the first time a client needs to sign in, and shown this once."""
    generated = login.ensure_password()
    if generated:
        print(f"[cinesort] Sign-in password, generated and shown only this once: {generated}\n"
              f"[cinesort]   Change it in Settings > Access password. Lost it? Delete "
              f"{login.password_file()} and reload the page for a new one.",
              file=sys.stderr, flush=True)
    return login.session_token()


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


# On every response, not only the page: a stylesheet, a poster or a JSON
# answer is as open to type-sniffing, framing and cross-site embedding as the
# document that links to it.
RESPONSE_HEADERS = {
    # The filenames in these answers are not content to sniff a type from.
    "X-Content-Type-Options": "nosniff",
    # Belt to frame-ancestors' braces, for anything that predates CSP.
    "X-Frame-Options": "DENY",
    # A poster URL or a release link must not carry the local path of this
    # instance to another host.
    "Referrer-Policy": "no-referrer",
    # Another site's page cannot pull these answers in as a script or image.
    "Cross-Origin-Resource-Policy": "same-origin",
}


class SecureResponseHeaders:
    """Stamp RESPONSE_HEADERS on every answer, refusals included. Added last
    so it is outermost: what the trust boundary or the size limit sends back
    passes through it too."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def stamped(message):
            if message["type"] == "http.response.start":
                present = {name.lower() for name, _value in message.get("headers", [])}
                message.setdefault("headers", []).extend(
                    (name.lower().encode(), value.encode())
                    for name, value in RESPONSE_HEADERS.items()
                    if name.lower().encode() not in present)
            await send(message)

        await self.app(scope, receive, stamped)


app.add_middleware(SecureResponseHeaders)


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
# Title groups matched side by side. What actually bounds the load on a
# provider is retry.PROVIDER_CONCURRENCY, which every group shares.
MATCH_GROUP_WORKERS = 4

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
# Script runs only from this origin's own files: no inline <script>, no
# on<event> attributes (the page declares handlers in data-on-<event> and
# app.js dispatches them), so an injected fragment cannot bring script with
# it. Escaping in static/escape.js is still the first line; this is the second.
#
# Styles still allow 'unsafe-inline': the renderer writes style="" attributes
# throughout. That lets an injected fragment restyle the page, not run code.
#
# img-src allows https and data: because posters come from whatever host the
# metadata provider named; connect-src is self because every fetch the UI makes
# is to this backend.
CONTENT_SECURITY_POLICY = "; ".join((
    "default-src 'self'",
    "script-src 'self'",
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

class ScanInput(BaseModel):
    path: str
    recursive: bool = True
    # Release samples and Extras/Featurettes folders are skipped by default:
    # a sample matches the SAME record as its feature and collides with it.
    include_extras: bool = False


class ScanRequest(ScanInput):
    """Direct callers validate immediately. HTTP validates after job admission."""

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


class MatchInput(BaseModel):
    files: list[dict] = PydanticField(max_length=MAX_BATCH_FILES)
    datasource: str = "tmdb"  # "tmdb" | "tvmaze" | "omdb"
    template: Optional[str] = None
    # The group a selected_* pick answers for — the `group_key` a selection
    # prompt carried. When set, the pick applies to that group ONLY, and any
    # other files in the request are matched as if there were no pick. Unset,
    # it applies to every file in the request, which is what the CLI's
    # --show-id/--movie-id mean ("these files are this title").
    selected_group: Optional[str] = None
    # Look every file up again, whatever was remembered for it.
    fresh: bool = False
    # Leave out the move-only conflict list. A caller that asks /api/plan for
    # the action it will really use — as the page always does — would only
    # throw it away, after the disk had been asked about every destination.
    skip_conflicts: bool = False
    # Re-evaluate numbering on a known show without teaching a title alias.
    order_rematch: bool = False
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


class MatchRequest(MatchInput):
    """Direct callers validate immediately. HTTP validates after job admission."""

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
    # Quality upgrade: park the reviewed occupant instead of refusing.
    replace_existing: bool = False
    replacement_review: Optional[str] = None
    # The match's own reasoning, kept for the history row and for sidecars.
    # Shapes vary by provider and by media type, so this stays a dict — it is
    # bounded on the way into history by _history_metadata.
    metadata: Optional[dict] = None
    template: Optional[str] = None
    confidence: Optional[float] = None
    datasource: Optional[str] = None
    # The destination is what the match produced for this file — not a name
    # typed by hand, and not a row from an imported plan. Only then is the
    # identity worth remembering for the file (core/match_store.py).
    confirmed_match: bool = False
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
    explicit via clear_tmdb/clear_omdb/clear_acoustid — never via a blank
    field, so a key can never be wiped by accident. (For the language field,
    empty = clear back to TMDb's default English.)"""
    tmdb_key: str = ""
    omdb_key: str = ""
    # The page has always sent these two. They were missing here, so the
    # request model dropped them without a word: the AcoustID key typed into
    # Settings was never written, and the save still answered "success".
    acoustid_key: str = ""
    tmdb_language: str = ""
    clear_tmdb: bool = False   # explicit "Remove key" from the Settings UI
    clear_omdb: bool = False
    clear_acoustid: bool = False

    # Runtime tuning. None = leave unchanged, so a Settings save that only
    # touches an API key cannot silently rewrite a threshold.
    low_confidence: Optional[float] = None
    review_confidence: Optional[float] = None
    watch_interval: Optional[float] = None
    cache_ttl: Optional[int] = None
    # Desktop only: keep the backend (and its watch loop) alive when the window
    # is closed. Stored server-side so the Electron shell and the page agree on
    # one value, the same way every other preference works.
    keep_in_tray: Optional[bool] = None
    remember_matches: Optional[bool] = None

    @field_validator("low_confidence", "review_confidence")
    @classmethod
    def validate_threshold(cls, v: Optional[float]) -> Optional[float]:
        if v is not None and not 0.0 <= v <= 1.0:
            raise ValueError("Confidence thresholds must be between 0 and 1.")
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

    @field_validator("tmdb_key", "omdb_key", "acoustid_key")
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
    version = None
    try:
        info = p.stat()
        size = info.st_size
        version = corrections.file_version(info)
    except OSError:
        # A file deleted between the walk and here, or a match request about
        # a path that is not on this host (an imported plan). The detection
        # is all name-derived, so the entry is still complete without it.
        size = None
    return {
        "path": str(p),
        "filename": p.name,
        "size": size,
        "file_version": version,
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
        # Evidence kept beside the search name (video and subtitles): the
        # episode's own title, where the year was read, and what a folder
        # said when it disagreed with the filename.
        "episode_title": det.episode_title,
        "year_source": det.year_source,
        "title_candidates": det.title_candidates or None,
        # Provider ids read from the name or its title folder, and what the
        # folder says when it names a different record.
        "provider_ids": det.provider_ids or None,
        "provider_id_source": det.provider_id_source,
        "provider_id_conflict": det.provider_id_conflict or None,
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


# Video entries only: a subtitle is renamed after its video, and audio has
# tags of its own.
def _wants_local_ids(entry: dict) -> bool:
    return (entry.get("media_type") in ("movie", "series")
            and Path(entry["path"]).suffix.lower() in VIDEO_EXTENSIONS)


def _sidecar_of(entry: dict) -> tuple:
    """(path, root element) of the .nfo that would identify this entry —
    whether or not it exists yet — or (None, None)."""
    if not _wants_local_ids(entry):
        return None, None
    show_title = entry.get("clean_name") if entry["media_type"] == "series" else None
    return sidecar.nfo_for(Path(entry["path"]), show_title)


def _add_local_ids(entries: list[dict]) -> list[dict]:
    """Add the ids a sidecar .nfo gives each video entry, in place. Blocking —
    call in a worker.

    One pass over a scan, so a show's tvshow.nfo is read once however many
    episodes sit under it. An id in the name or on its folder still comes
    first; a sidecar that names a DIFFERENT record is recorded as a conflict
    beside it rather than chosen between. `nfo_identity` is what the sidecar
    was when it was read (None when there is none), so the watch loop can
    tell that one has been added or corrected since.
    """
    read: dict = {}
    for entry in entries:
        nfo_path, root_tag = _sidecar_of(entry)
        if nfo_path is None:
            continue
        if nfo_path not in read:
            read[nfo_path] = (describe_path(nfo_path),
                              sidecar.read_nfo_ids(nfo_path, root_tag))
        entry["nfo_identity"], local_ids = read[nfo_path]
        if not local_ids:
            continue
        named = entry.get("provider_ids")
        if not named:
            entry["provider_ids"] = local_ids
            entry["provider_id_source"] = sidecar.SOURCE_NFO
        elif ids_disagree(named, local_ids) and not entry.get("provider_id_conflict"):
            entry["provider_id_conflict"] = local_ids
            entry["provider_id_conflict_source"] = sidecar.SOURCE_NFO
    return entries


def _refresh_mp3_ids(entry: dict) -> dict:
    """Older scans called both UFID and release-track TXXX a recording ID."""
    tags = entry.get("tags")
    if (not isinstance(tags, dict) or not tags.get(audio_tags.RECORDING_ID)
            or tags.get(audio_tags.RECORDING_SOURCE) == "UFID"
            or not str(entry.get("path")).lower().endswith(".mp3")):
        return entry
    path = Path(entry["path"])
    fresh = audio_tags.read_tags(path) if scope.permits(path) and path.is_file() else {}
    updated = dict(tags)
    for key in (audio_tags.RECORDING_ID, audio_tags.RELEASE_TRACK_ID, audio_tags.RECORDING_SOURCE):
        updated.pop(key, None)
        if key in fresh:
            updated[key] = fresh[key]
    return {**entry, "tags": updated}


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
        entry = _refresh_mp3_ids(entry)
        correction = corrections.clean(entry.get("correction"))
        if correction:
            # Validate full scan payloads too, before filling partial rows.
            valid = (entry.get("size") == correction["size"]
                     and corrections.made_for(correction, Path(str(entry["path"]))))
            entry = {**entry, "correction": correction, "correction_outdated": not valid}
        if entry.get("filename") and entry.get("clean_name") is not None:
            completed.append(entry)       # a full scan entry
            continue
        detected = _file_entry(Path(str(entry["path"]).strip()))
        # Whatever the caller DID send wins: a corrected season or a shifted
        # episode number is a decision, not a gap to fill.
        detected.update({key: value for key, value in entry.items()
                         if value is not None})
        # Only what detection filled in: an entry the caller sent whole says
        # what it says, sidecar or not.
        _add_local_ids([detected])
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


RequestId = Annotated[Optional[str], Header(alias="X-CineSort-Request", max_length=96)]


@contextmanager
def _claim(kind: str, progress: dict, request_id=None):
    """Hold the instance for one job, or answer 409.

    Disabling a button in one client cannot serialize four entry points, so
    admission is decided here. A refusal is immediate and says what is
    running: the caller still has its plan and can ask again, which beats a
    request that hangs for the length of someone else's batch.
    """
    try:
        with jobs.claimed(kind, progress) as job:
            progress["request_id"] = request_id
            try:
                yield job
            finally:
                progress.pop("request_id", None)
    except Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc))


class ScanCancelled(Exception):
    """Raised out of a filesystem walk the user asked to stop.

    A partial listing is discarded rather than returned: half a folder
    presented as the whole folder is worse than no answer, because the next
    thing the user does is press Match on it.
    """


class ScanTooLarge(ValueError):
    def __init__(self):
        super().__init__(f"A batch holds at most {MAX_BATCH_FILES:,} files. "
                         "Select a smaller subfolder. HTTP requests also have a separate "
                         f"{MAX_REQUEST_BYTES // BYTES_PER_MEGABYTE} MB limit.")


def _scan_dir_sync(path: str, recursive: bool, progress: dict = None,
                   include_extras: bool = False) -> dict:
    return _scan_paths([path], recursive, include_extras,
                       scan_progress if progress is None else progress)


def _scan_batch_sync(path_list: list[str], recursive: bool,
                     include_extras: bool = False) -> dict:
    return _scan_paths(path_list, recursive, include_extras, scan_progress)


def _scan_paths(paths, recursive, include_extras, prog):
    """Collect the whole selection before reading tags or consulting sidecars."""
    prog.setdefault("skipped", 0)
    media_exts = VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS | AUDIO_EXTENSIONS
    seen = set()
    media = []
    for path in paths:
        base = Path(path)
        directory = base.is_dir()
        candidates = (base,)
        if directory:
            candidates = base.rglob("*") if recursive else base.iterdir()
        # Earlier inputs win. Within a directory keep the first natural-sort
        # spelling of each real path without retaining an unbounded alias list.
        current = {}
        for candidate in candidates:
            if prog.get("cancel_requested"):
                raise ScanCancelled()
            prog["seen"] += 1
            if candidate.suffix.lower() not in media_exts or not candidate.is_file():
                continue
            if directory and not include_extras and is_sample_or_extra(candidate, base):
                prog["skipped"] += 1
                continue
            try:
                real = scope.require(candidate, "Scanning")
            except OutsideRoots:
                prog["skipped"] += 1
                continue
            if real in seen:
                continue
            if real in current:
                if _natural_key(candidate) < _natural_key(current[real]):
                    current[real] = candidate
                continue
            if len(seen) + len(current) >= MAX_BATCH_FILES:
                raise ScanTooLarge()
            current[real] = candidate
            prog["media"] += 1
        seen.update(current)
        media.extend(sorted(current.values(), key=_natural_key))

    files = []
    for item in media:
        if prog.get("cancel_requested"):
            raise ScanCancelled()
        files.append(_file_entry(item))
    _add_local_ids(files)
    return {"count": len(files), "files": files, "skipped": prog["skipped"]}


async def _validated_path_field(validate, field, value):
    try:
        return await asyncio.to_thread(validate, value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=[{
            "type": "value_error", "loc": ["body", field],
            "msg": f"Value error, {exc}", "input": value, "ctx": {"error": {}},
        }]) from exc


@app.post("/api/scan")
async def scan_directory(req: ScanInput, request_id: RequestId = None):
    """Scan a directory for media files and auto-detect metadata.

    The filesystem walk runs in a worker thread: on slow storage (NAS/SMB) a
    large recursive walk takes minutes, and doing it on the event loop froze
    the entire app — every request, for every user — until it finished.
    """
    # Same wrapper shape as match_files: reset-then-finally so the UI ticker
    # can never keep showing a dead run, even when the walk raises. The claim
    # is what makes that snapshot belong to one run: two scans used to share
    # it, and each client's ticker showed the other's numbers.
    with _claim("scan", scan_progress, request_id):
        scan_progress.update(active=True, seen=0, media=0, skipped=0,
                             cancel_requested=False)
        try:
            path = await _validated_path_field(ScanRequest.validate_path, "path", req.path)
            if scan_progress["cancel_requested"]:
                raise ScanCancelled()
            found = await asyncio.to_thread(_scan_dir_sync, path, req.recursive,
                                            None, req.include_extras)
            return await _batch_response(found)
        except ScanTooLarge as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except ScanCancelled:
            return {"count": 0, "files": [], "skipped": 0, "cancelled": True}
        finally:
            scan_progress["active"] = False


@app.post("/api/scan-batch")
async def scan_batch(req: BatchScanRequest, request_id: RequestId = None):
    """Scan a list of file/folder paths for media files.

    Runs off the event loop (see scan_directory) and honors `recursive` for
    directory entries — previously it always crawled the full tree, ignoring
    the UI's "Include subfolders" toggle.
    """
    with _claim("scan", scan_progress, request_id):
        scan_progress.update(active=False, cancel_requested=False)
        try:
            paths = await asyncio.to_thread(_validated_scan_paths, req.paths)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        scan_progress.update(active=True, seen=0, media=0, skipped=0)
        try:
            found = await asyncio.to_thread(_scan_batch_sync, paths, req.recursive,
                                            req.include_extras)
            return await _batch_response(found)
        except ScanTooLarge as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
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
    return await asyncio.to_thread(_browse_roots_sync)


def _browse_roots_sync():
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
    return await asyncio.to_thread(_browse_directory_sync, path)


def _browse_directory_sync(path: str):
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
            children, total = _browse_entries(p, BROWSE_ENTRY_LIMIT)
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
            found = await retry.within_limit("tmdb", lambda: tmdb.find_by_imdb_id(imdb_id))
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
    returns at most one exact result via OMDb or the TMDb and TVmaze fallback
    (the client validates the tt-ID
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
            r = await retry.within_limit("omdb", lambda: omdb.get_by_imdb_id(wanted))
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
                        found = (await retry.within_limit(
                            "tmdb", lambda: tmdb.find_by_imdb_id(wanted))).get("tv_results") or []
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
            raw = await retry.within_limit("tmdb", lambda: tmdb.search_tv(q, year))
        else:
            raw = await retry.within_limit("tmdb", lambda: tmdb.search_movie(q, year))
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
            raw = await retry.within_limit("tvmaze", lambda: tvmaze.search_shows(q))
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
            raw = await retry.within_limit("omdb", lambda: omdb.search_movie(q, year))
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


# How many queries one title may cost, the full title included. Chosen on the
# development examples in tests/fixtures/matching/ranking_examples.json: four
# reaches every title there that a shorter query can find (a stray trailing
# word or two), and a title that needs more than two words removed is a
# different title.
MAX_QUERY_VARIANTS = 4
# Words a query must never be reduced to: every catalogue is full of titles
# that start with them, so the results say nothing about the file.
GENERIC_QUERY_WORDS = frozenset({
    "the", "a", "an", "of", "and", "in", "on", "to",
    "le", "la", "les", "un", "une", "de", "du", "des",
    "el", "los", "las", "il", "lo", "der", "die", "das",
})
# A trailing word that says WHICH title: a sequel number, a region, a year.
# Dropping one turns the query into a search for a different work.
_SEQUEL_OR_REGION_RE = re.compile(
    r"\d+|[ivx]{1,4}|us|uk|au|nz|part|vol|volume|season", re.IGNORECASE)


def _is_identity_marker(word: str) -> bool:
    return _SEQUEL_OR_REGION_RE.fullmatch(word) is not None


def _query_variants(name: str, year: Optional[int]) -> list[tuple[str, Optional[int]]]:
    """The queries to try for one title, most specific first.

    The full name with its year, then without, then with trailing words
    removed one at a time — detection sometimes leaves a release token on the
    end. Three things stop the trimming: the budget, a word that identifies
    the work (trimming "Iron Tide 3" finds the first film, which is not a
    near miss), and reaching nothing but generic words ("The").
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
        if len(variants) >= MAX_QUERY_VARIANTS or _is_identity_marker(tokens[cut]):
            break
        kept = tokens[:cut]
        if all(word.lower() in GENERIC_QUERY_WORDS for word in kept):
            break
        add(" ".join(kept), None)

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
    retry.UNAVAILABLE: "{provider} is having a problem on their side — nothing "
                       "to change here; try again shortly ({detail}).",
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
    wait = retry.remaining(provider)
    if wait and kind in (retry.RATE_LIMIT, retry.UNAVAILABLE):
        seconds = math.ceil(wait)
        return {"provider": provider, "kind": kind, "fatal": False, "retry_after": seconds,
                "message": f"{provider.upper()} deferred requests. Retry in {seconds} seconds.",
                "detail": detail}
    return {
        "provider": provider,
        "kind": kind,
        "fatal": kind in retry.FATAL_CLASSES,
        "message": _FAILURE_WORDING[kind].format(provider=provider.upper(),
                                                 detail=detail),
        "detail": detail,
    }


async def _cascade_search(search_coro, query: str, year: Optional[int],
                          provider: str = "provider", *, cached_search=False):
    """Return `(results, failures)` — the first result set that contains
    something resembling the title, across the query variants, plus every
    failure encountered on the way. When no query finds anything that
    resembles it, the first non-empty set is returned as before: the caller
    scores it against the original name and it will not score well.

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
    implausible: list = []
    for q, y in _query_variants(query, year):
        try:
            # One transparent retry for rate limits / timeouts (retry.py) —
            # a single blip no longer burns this variant.
            # A cache hit remains usable while live requests are deferred.
            results = await with_retry(lambda: search_coro(q, y),
                                       provider=None if cached_search else provider)
        except Exception as exc:   # pragma: no cover - defensive
            failure = _provider_failure(provider, exc)
            # stderr, not stdout: `cinesort … --json` writes its document to
            # stdout, and a warning printed there made the output unparseable
            # for the automation this flag exists for.
            print(f"[WARN] {provider} search failed for {q!r}: {failure['detail']}",
                  file=sys.stderr)
            failures.append(failure)
            if failure["fatal"] or failure["kind"] == retry.RATE_LIMIT or retry.remaining(provider):
                break
            results = []
        if not results:
            continue
        if any(_resembles(query, result) for result in results):
            return results, failures
        # Something came back and none of it looks like the title: a broader
        # query may still find it. Kept in case nothing better does.
        implausible = implausible or results
    return implausible, failures


def _titles_of(result) -> list:
    """The titles a search result goes by — display and original — whatever
    the provider calls them. Empty for a result that has none to compare."""
    names = (getattr(result, "title", None), getattr(result, "name", None),
             getattr(result, "original_title", None))
    return [name for name in names if isinstance(name, str) and name]


def _title_support(name: str, result) -> float:
    """How well a result's title identifies `name`: the matcher's own title
    identity, against whichever of its titles fits best."""
    titles = _titles_of(result)
    if not titles:
        return 0.0
    return cascade_breakdown(
        file_name=name, file_season=None, file_episode=None, file_absolute=None,
        file_year=None, meta_name=titles[0],
        meta_original_name=titles[1] if len(titles) > 1 else None)["identity"]


def _resembles(name: str, result) -> bool:
    """Is this result plausibly the title asked for? Always judged against the
    ORIGINAL name, never the shortened query that happened to find it. A
    result with no title to compare is given the benefit of the doubt."""
    if not _titles_of(result):
        return True
    return _title_support(name, result) >= _thresholds()[1]


# How far ahead of the runner-up the best candidate has to be before it is
# chosen without asking. Chosen on the development examples: 0.25 lets a
# title win over ones that merely contain it (gap 0.35 and up) and over the
# other year of a remake when the file states its year (0.27), and still asks
# about titles a letter or a plural apart (0.14 to 0.20). Lower, and those are
# decided by list order; higher, and a stated year stops settling a remake.
MIN_CHOICE_GAP = 0.25


# ── Episode titles as evidence ────────────────────────────────────────────
#
# A filename often carries the episode's own title after its number. Within
# one show it says whether the NUMBER is right; across lookalike shows it
# says which show the files are from. Both uses need the title to mean
# something: every show has a "Pilot".

# How alike two episode titles must be to count as the same title.
TITLE_AGREEMENT = 0.85
# Distinct positions whose title agrees with ONE candidate only, before that
# candidate is taken without asking. One could be a coincidence.
MIN_DISTINCT_AGREEMENTS = 2
# Lookalike shows whose seasons may be fetched to compare titles.
MAX_VERIFIED_CANDIDATES = 3
GENERIC_EPISODE_TITLES = frozenset({
    "pilot", "episode", "finale", "premiere", "season finale", "series finale",
    "season premiere", "series premiere", "special", "christmas special", "tba", "tbd",
    "untitled", "part", "chapter",
})
_NUMBERED_TITLE_RE = re.compile(r"(?:episode|part|chapter|ep|#)?\s*#?\d+")
MIN_DISTINCTIVE_TITLE_LENGTH = 3

AGREES = "agrees"
POINTS_ELSEWHERE = "elsewhere"
DIFFERS = "differs"
NOT_COMPARABLE = "not_comparable"


def _is_distinctive_title(title: Optional[str]) -> bool:
    """Could this episode title tell two episodes, or two shows, apart?"""
    bare = normalize(title or "")
    if len(bare) < MIN_DISTINCTIVE_TITLE_LENGTH or bare in GENERIC_EPISODE_TITLES:
        return False
    return _NUMBERED_TITLE_RE.fullmatch(bare) is None


def _titles_agree(file_title: str, provider_title: Optional[str]) -> bool:
    return bool(provider_title) and name_similarity(file_title, provider_title) >= TITLE_AGREEMENT


def _title_evidence(f: dict, episode: dict, se_index: dict) -> dict:
    """What a file's own episode title says about the episode it was
    numbered as: agrees, clearly belongs to ONE other fetched episode, merely
    differs, or cannot be compared (no title, a generic one, a range, or a
    provider with no title for the episode — a translation gap is not a
    disagreement)."""
    title = f.get("episode_title")
    if (not _is_distinctive_title(title) or _is_episode_range(f)
            or not episode.get("title")):
        return {"agreement": NOT_COMPARABLE}
    evidence = {"file_title": title, "episode_title": episode["title"]}
    if _titles_agree(title, episode["title"]):
        return {**evidence, "agreement": AGREES}
    named = [position for position, other in se_index.items()
             if other is not episode and _titles_agree(title, other.get("title"))]
    if len(named) != 1:
        return {**evidence, "agreement": DIFFERS}
    return {**evidence, "agreement": POINTS_ELSEWHERE, "points_to": list(named[0]),
            "points_to_title": se_index[named[0]]["title"]}


def _title_position_note(f: dict, episode: dict, evidence: dict) -> dict:
    """The hold for a file whose title names another episode. The numbering
    in the name is NOT replaced — which of the two is wrong is not knowable
    from here — so the row is held with both named."""
    if evidence["agreement"] != POINTS_ELSEWHERE:
        return {}
    numbered = episode_orders.format_position(episode["season"], episode["episode"])
    named = episode_orders.format_position(*evidence["points_to"])
    return {"reason": (f"The file is numbered {numbered} ('{episode['title']}') but its "
                       f"title '{evidence['file_title']}' is {named}'s."),
            "reason_codes": [decision.TITLE_POSITION_CONFLICT]}


def _titled_positions(group_files: list) -> dict:
    """position → the distinctive episode title the group's files give it.

    Two encodes of one episode are one piece of evidence, not two; a position
    whose files disagree about its title is no evidence at all.
    """
    claimed: dict = {}
    disputed: set = set()
    for f in group_files:
        title = f.get("episode_title")
        if (not _is_distinctive_title(title) or _is_episode_range(f)
                or f.get("season") is None or f.get("episode") is None):
            continue
        position = (f["season"], f["episode"])
        if position in claimed and not _titles_agree(title, claimed[position]):
            disputed.add(position)
        claimed.setdefault(position, title)
    return {position: title for position, title in claimed.items()
            if position not in disputed}


async def _episode_titles(source: str, show_id, seasons: set, outcome: dict,
                          progress: dict) -> tuple[dict, set]:
    """Return checked titles and seasons that could not be compared."""
    if source == "tvmaze":
        try:
            listed = await cached(("tvmaze", "episodes", show_id),
                                  lambda: with_retry(lambda: tvmaze.get_episodes(show_id)))
        except Exception as exc:
            _record_failures(outcome, [_provider_failure(source, exc)], source)
            return {}, set(seasons)
        titles = {(e.season, e.episode): e.title for e in listed if e.season in seasons}
    else:
        episodes, _ = await _fetch_seasons(
            show_id, [{"season_number": number} for number in sorted(seasons)],
            outcome=outcome, progress=progress)
        titles = {(e["season"], e["episode"]): e["title"] for e in episodes}
    return titles, seasons - {season for season, _ in titles}


async def _verified_by_titles(prompt: dict, group_files: list, template: str,
                              outcome: dict, progress: dict) -> Optional[dict]:
    """The candidate of `prompt` that the group's episode titles identify, or
    None — after noting on every shortlisted candidate how many titles agree
    and disagree with it, so the question can show its evidence.

    Only the seasons the files name are fetched, for at most
    MAX_VERIFIED_CANDIDATES shows. A candidate is chosen when at least
    MIN_DISTINCT_AGREEMENTS positions agree with it and with no other, and no
    other candidate has any position of its own: files from two shows in one
    group, or two shows that share their episode titles, stay a question.
    """
    claimed = _titled_positions(group_files)
    needed = _required_seasons(group_files, None, template)
    if not claimed or not needed:
        return None

    # Ordinal rendering may require earlier seasons, but they contribute
    # no evidence to this comparison.
    needed = {season for season, _ in claimed}
    shortlist = prompt["candidates"][:MAX_VERIFIED_CANDIDATES]
    complete = prompt["total_candidates"] == len(shortlist)
    agreeing: dict = {}
    for candidate in shortlist:
        if progress.get("cancel_requested"):
            return None
        titles, incomplete = await _episode_titles(
            prompt["source"], candidate["id"], needed, outcome, progress)
        # A missing episode in a returned season differs from a listed
        # episode whose title is unavailable.
        incomplete.update(pos[0] for pos in claimed if pos in titles and not (titles[pos] or "").strip())
        if incomplete:
            candidate["incomplete_seasons"] = sorted(incomplete)
            complete = False
        agreeing[candidate["id"]] = {position for position, title in claimed.items()
                                     if _titles_agree(title, titles.get(position))}
        known = {position for position in claimed if (titles.get(position) or "").strip()}
        candidate["title_agreements"] = len(agreeing[candidate["id"]])
        candidate["title_disagreements"] = len(known - agreeing[candidate["id"]])

    if not complete or progress.get("cancel_requested"):
        return None

    own: dict = {}
    for candidate in shortlist:
        others = set().union(*(positions for other, positions in agreeing.items()
                               if other != candidate["id"]))
        own[candidate["id"]] = agreeing[candidate["id"]] - others
    with_evidence = [candidate for candidate in shortlist if own[candidate["id"]]]
    if len(with_evidence) != 1 or len(own[with_evidence[0]["id"]]) < MIN_DISTINCT_AGREEMENTS:
        return None

    chosen = with_evidence[0]
    return {**chosen, "source": prompt["source"],
            "agreed": [{"position": episode_orders.format_position(*position),
                        "title": claimed[position]}
                       for position in sorted(own[chosen["id"]])],
            "over": [candidate["name"] for candidate in shortlist if candidate is not chosen]}


def _ranked_shows(shows: list, name: str) -> list:
    """(support, show) for every show, best first, in an order that does not
    depend on how the provider listed them."""
    scored = [(_title_support(name, show), show) for show in shows]
    return sorted(scored, key=lambda pair: (-pair[0], getattr(pair[1], "year", None) or 0,
                                            str(getattr(pair[1], "id", ""))))


def _has_clear_winner(ranked: list) -> bool:
    """One show, or one that is both supported and well ahead of the next.
    Two that are level — the same name twice — is never clear."""
    if len(ranked) < 2:
        return bool(ranked)
    best, second = ranked[0][0], ranked[1][0]
    return best >= _thresholds()[1] and best - second >= MIN_CHOICE_GAP


def _runner_up(ranked: list, source: str) -> Optional[dict]:
    """The second-best candidate, kept beside an automatic choice so the
    explanation can say what it was chosen over."""
    if len(ranked) < 2:
        return None
    support, show = ranked[1]
    return {"id": show.id, "name": _titles_of(show)[0] if _titles_of(show) else "",
            "year": getattr(show, "year", None), "datasource": source,
            "closeness": round(support, 3)}


def _disambiguate_by_year(shows: list, year: Optional[int], name: str) -> list:
    """If several shows come back but the filename carries a year, prefer the
    single candidate whose year matches AND whose title is the one asked for —
    avoids a needless prompt. Falls back to the full list otherwise.

    The title is checked because a broadened query returns shows that merely
    share a word: taking the only one from the right year made an unrelated
    show the answer, with no question asked.
    """
    if not year or len(shows) <= 1:
        return shows
    review_floor = _thresholds()[1]
    matches = [
        s for s in shows
        if getattr(s, "year", None) == year
        and name_similarity(name, getattr(s, "title", None) or getattr(s, "name", "")) >= review_floor
    ]
    return matches if len(matches) == 1 else shows


# Where an episode's position is written in a filename. A year before it
# belongs to the show's name; one after it is anybody's guess.
_EPISODE_MARKER = re.compile(r"s\d{1,2}[ ._-]?e\d{1,3}|\b\d{1,2}x\d{2,3}\b", re.IGNORECASE)


def _premiere_year(f: dict) -> Optional[int]:
    """The year a series file gives for its SHOW, or None.

    `year` on a series file is whatever four digits the detector took for a
    year. Only some of those are the premiere year a provider can be compared
    with: "Show.2019.S05E01" and a "Show (2005)" folder name the show; in
    "Show.2024.05.01" and "Show.S05E01.2019" the year is when that EPISODE
    was broadcast or released, and a show that began in 2015 is no
    contradiction of it.
    """
    year = f.get("year")
    if not year or f.get("date"):
        return None
    filename = f.get("filename") or ""
    position = filename.find(str(year))
    if position < 0:
        return year          # borrowed from the folder, which names the show
    marker = _EPISODE_MARKER.search(filename)
    if marker is None:
        return None
    return year if position < marker.start() else None


def _year_conflict(file_year, record_year, title: str, verb: str) -> Optional[str]:
    """Both years in one sentence when they name different releases, else None."""
    if not years_conflict(file_year, record_year):
        return None
    return f"The file says {file_year}; '{title}' {verb} {record_year}."


def _merged_notes(*notes: dict) -> dict:
    """Several {"reason", "reason_codes"} notes about one row, as one."""
    sentences = [note["reason"] for note in notes if note.get("reason")]
    codes = [code for note in notes for code in note.get("reason_codes", [])]
    merged: dict = {}
    if sentences:
        merged["reason"] = " ".join(sentences)
    if codes:
        merged["reason_codes"] = codes
    return merged


async def _tmdb_find(imdb_id: str) -> dict:
    """TMDb's records for an IMDb id, or {} when it cannot say."""
    if not tmdb.enabled:
        return {}
    try:
        return await cached(("tmdb", "find", imdb_id),
                            lambda: with_retry(lambda: tmdb.find_by_imdb_id(imdb_id))) or {}
    except Exception as exc:
        print(f"[WARN] TMDb /find failed for {imdb_id!r}: {_sanitize_error(exc)}",
              file=sys.stderr)
        return {}


async def _omdb_film(imdb_id: str):
    """OMDb's FILM for an IMDb id, or None. A series is no use from OMDb: it
    has no episode list."""
    if not omdb.enabled:
        return None
    try:
        record = await cached(("omdb", "imdb", imdb_id),
                              lambda: omdb.get_by_imdb_id(imdb_id))
    except Exception as exc:
        print(f"[WARN] OMDb lookup failed for {imdb_id!r}: {_sanitize_error(exc)}",
              file=sys.stderr)
        return None
    return record if record is not None and record.media_type == "movie" else None


# Which TMDb /find list holds what, and the field that carries the id to
# fetch: an episode's own IMDb id resolves to the SHOW it belongs to.
_FIND_RESULTS = (
    ("movie_results", "movie", "id"),
    ("tv_results", "series", "id"),
    ("tv_episode_results", "series", "show_id"),
)


async def _resolve_detected_id(ids: dict, detected_media: str) -> tuple:
    """(record, "") for an id read from a name, or (None, why not).

    `record` is {"media", "source", "id"} — the provider that can fetch it and
    that provider's own id. No title is searched for.
    """
    if ids.get("tmdb") is not None:
        if not tmdb.enabled:
            return None, (f"The TMDb id {ids['tmdb']} in the name cannot be looked up "
                          f"without a TMDb key.")
        # A TMDb number is a film's or a show's; only the file says which.
        return {"media": detected_media, "source": "tmdb", "id": ids["tmdb"]}, ""

    imdb_id = ids["imdb"]
    found = await _tmdb_find(imdb_id)
    for results, media, id_field in _FIND_RESULTS:
        hits = found.get(results) or []
        if hits and hits[0].get(id_field) is not None:
            return {"media": media, "source": "tmdb", "id": hits[0][id_field]}, ""
    film = await _omdb_film(imdb_id)
    if film is not None:
        return {"media": "movie", "source": "omdb", "id": film.imdb_id}, ""
    try:
        show = await _tvmaze_by_imdb(imdb_id)
    except ValueError:
        show = None
    if show is not None:
        return {"media": "series", "source": "tvmaze", "id": show.id}, ""
    return None, f"The id {imdb_id} in the name was not found by any provider available here."


def _local_id_notes(f: dict) -> dict:
    """Folder and sidecar evidence belongs to one file, even on a store hit."""
    if not f.get("provider_id_conflict"):
        return {}
    where = (".nfo file" if f.get("provider_id_conflict_source") == sidecar.SOURCE_NFO
             else "folder")
    return {"reason": f"The id in the name is contradicted: its {where} carries a different id.",
            "reason_codes": [decision.ID_CONFLICT]}


def _id_evidence(hint: Optional[dict], why_not: str, remembered: Optional[dict],
                 remembered_exact: bool, detected_media: str) -> tuple:
    """How a detected id enters the match: (choice, exact, notes).

    `choice` has the shape of a remembered choice and is used the same way,
    never as exact consent. An id that could not be looked up changes nothing
    but marks the title search's answer as a suggestion. Anything that
    contradicts the shared id — the kind of file or a remembered
    choice for another record — holds the row with both named.
    """
    if hint is None:
        return remembered, remembered_exact, {
            "reason": f"{why_not} This is the title search's answer.",
            "reason_codes": [decision.ID_UNRESOLVED]}

    contradictions = []
    if hint["media"] != detected_media:
        named = "a show" if hint["media"] == "series" else "a film"
        contradictions.append(f"the id is {named}'s and the file does not look like one")
    same_as_remembered = bool(remembered) and (
        (str(remembered["id"]), remembered["datasource"]) == (str(hint["id"]), hint["source"]))
    if remembered and not same_as_remembered:
        contradictions.append(f"a remembered choice names '{remembered['name']}' instead")

    notes: dict = {}
    if contradictions:
        notes = {"reason": "The id in the name is contradicted: "
                           + "; ".join(contradictions) + ".",
                 "reason_codes": [decision.ID_CONFLICT]}
    if same_as_remembered:
        return remembered, remembered_exact, notes
    choice = {"media": hint["media"], "datasource": hint["source"], "id": hint["id"],
              "name": "", "year": None}
    return choice, False, notes


def _conflict_fields(conflict: Optional[str], users_own_pick: bool) -> dict:
    """What a year conflict adds to a matched row. The sentence is always
    shown; the hold is not applied to a record the user picked by id, because
    choosing it IS the answer to the contradiction."""
    if conflict is None:
        return {}
    if users_own_pick:
        return {"reason": conflict}
    return {"reason": conflict, "reason_codes": [decision.YEAR_CONFLICT]}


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


async def _tmdb_imdb_id(tv_id: int, *, warnings=None) -> Optional[str]:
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
        if warnings is not None:
            warnings["imdb_warning"] = "IMDb lookup failed"
        return None


async def _show_imdb_id(tv_id: int, details: dict, generation: int, *, warnings=None) -> Optional[str]:
    """A show's IMDb id, from the details that were just fetched when they
    carry it, and from the separate endpoint only when they do not.

    The ids are also left in the cache under the key that endpoint uses, so
    anything that asks for them the old way is answered without a request.
    """
    appended = details.get("external_ids")
    if not isinstance(appended, dict):
        return await _tmdb_imdb_id(tv_id, warnings=warnings)
    provider_cache.set(("tmdb", "external_ids", tv_id), appended, generation)
    return appended.get("imdb_id") or None


def _template_needs_ordinal(template: str) -> bool:
    """Does this template print the show-wide episode number? Only then is
    the history before an episode worth fetching for a file that never
    mentioned it."""
    return "{absolute" in (template or "")


def _claimed_positions(f: dict, active_order: Optional[dict]) -> Optional[list]:
    """The aired (season, episode) positions a file names outright, or None
    when only the whole catalogue can place it — a date, an absolute number,
    or no coordinates at all."""
    # A range's members, plus always its first position on its own: a range
    # that runs backwards has no members, and still has to find its first
    # episode to be told so.
    members = _range_members(f, active_order) if _is_episode_range(f) else []
    if active_order is not None:
        first = episode_orders.remap(active_order, f.get("season"), f.get("episode"),
                                     f.get("absolute"))
        # Unmapped positions are held, and need nothing fetched.
        return [position for position in (first, *members) if position]
    if f.get("season") is None or f.get("episode") is None:
        return None
    return [(f["season"], f["episode"]), *members]


def _required_seasons(group_files: list, active_order: Optional[dict],
                      template: str) -> Optional[set]:
    """The aired seasons this group needs, or None for all of them.

    Every season of a show used to be fetched to find one episode: 33
    requests for S27E03 of a 30-season show. A file that names its season
    needs that season. A template that prints {absolute} also needs every
    season before it, because the ordinal counts up from season 1.
    """
    needed: set = set()
    for f in group_files:
        positions = _claimed_positions(f, active_order)
        if positions is None:
            return None
        needed.update(season for season, _episode in positions)
    if needed and _template_needs_ordinal(template):
        needed.update(range(1, max(needed) + 1))
    return needed


def _seasons_to_fetch(listed: list, needed: Optional[set]) -> list:
    """`listed` (the show's own season entries, in its order) cut down to the
    ones needed. A needed season the show does not list is simply not there
    to fetch — which is a fact about the show, not a failed request."""
    if needed is None:
        return listed
    return [entry for entry in listed if entry.get("season_number", 0) in needed]


def _index_episodes(episodes_data: list[dict], failed_seasons=()) -> tuple[dict, dict, dict, dict]:
    """Assign absolute episode numbers (cumulative across seasons, skipping
    season-0 specials) and build fast lookup indexes:
      (season, episode) -> episode dict
      absolute          -> episode dict
      air_date (YYYY-MM-DD) -> every episode that aired that day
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
    the first gap or failed regular season, including a failed final fetch.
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
    if missing is None:
        missing = min((s for s in failed_seasons if s > through), default=None)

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
    # A LIST per date: two episodes do air on one day (double bills, a whole
    # season released at once), and one slot per date made whichever the
    # provider listed last the answer for a file that only carries the date.
    date_index: dict[str, list] = {}
    for e in episodes_data:
        if e.get("air_date"):
            date_index.setdefault(e["air_date"], []).append(e)
    return se_index, abs_index, date_index, {"through": through, "missing": missing}


DATE_TOLERANCE_DAYS = 1
# The longest run of episodes one file is believed to hold. Past this a
# "range" is a misread number, not a pack.
MAX_EPISODE_RANGE = 50


def _episodes_on(file_date, date_index: dict) -> list:
    """Every episode a file dated `file_date` could be.

    The episodes that aired that day; only when there are none, the ones that
    aired a day either side. Daily-show files are stamped with the LOCAL
    broadcast date, routinely one day off the provider's across timezones —
    but which side is not knowable from the file, so both neighbours are
    returned and the caller decides what a single answer needs. The detector
    guarantees YYYY-MM-DD via DATE_PATTERN, but parse defensively anyway.
    """
    if not file_date:
        return []
    exact = date_index.get(file_date) or []
    if exact:
        return list(exact)
    try:
        day = datetime.strptime(file_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        return []
    neighbours = [(day + timedelta(days=offset)).strftime("%Y-%m-%d")
                  for offset in (-DATE_TOLERANCE_DAYS, DATE_TOLERANCE_DAYS)]
    return [episode for neighbour in neighbours for episode in date_index.get(neighbour, [])]


def _positions(episodes: list) -> str:
    """"S01E01 and S01E02", in season order whatever order they arrived in."""
    ordered = sorted((e["season"], e["episode"]) for e in episodes)
    return " and ".join(episode_orders.format_position(*position) for position in ordered)


def _date_problem(show_name: str, file_date: str, dated: list,
                  failed_seasons: dict) -> tuple[str, str]:
    """Why a dated file names no single episode, as (reason code, sentence)."""
    if len(dated) > 1:
        return decision.DATE_AMBIGUOUS, (
            f"{_positions(dated)} of '{show_name}' both fit {file_date} — the "
            f"date alone cannot choose between them.")
    if failed_seasons:
        unloaded = ", ".join(str(number) for number in sorted(failed_seasons))
        return decision.SEASON_UNAVAILABLE, (
            f"No episode of '{show_name}' is listed for {file_date}, and season "
            f"{unloaded} could not be loaded, so its dates are unknown.")
    return decision.DATE_UNKNOWN, (
        f"Nothing in '{show_name}' aired on {file_date} or the day either side.")


def _is_episode_range(f: dict) -> bool:
    end = f.get("episode_end")
    return (end is not None
            and f.get("episode") is not None and end != f["episode"])


def _range_members(f: dict, active_order: Optional[dict]) -> list:
    """The aired (season, episode) of every episode the file claims to hold,
    in the file's order. None where an active order does not list one."""
    if f["episode_end"] - f["episode"] >= MAX_EPISODE_RANGE:
        return []  # _range_problem reports the size before checking members
    numbers = range(f["episode"], f["episode_end"] + 1)
    if active_order is None:
        return [(f.get("season"), number) for number in numbers]
    return [episode_orders.remap(active_order, f.get("season"), number, None)
            for number in numbers]


def _infer_position(f, se_index, failed_seasons):
    """Show confidence cannot break ties between episodes of the same show."""
    season, number = f.get("season"), f.get("episode")
    title = f.get("episode_title")
    titled = _is_distinctive_title(title) and not _is_episode_range(f)
    if number is None and not titled:
        return None, (decision.NEEDS_REVIEW, "Choose an episode for this file.")
    if season is None and failed_seasons:
        return None, (decision.SEASON_UNAVAILABLE, "Cannot check every season for this episode.")
    candidates = [ep for (s, e), ep in se_index.items()
                  if (season is None or s == season) and (number is None or e == number)]
    if _is_episode_range(f):
        end = f["episode_end"]
        if not 0 < end - number < MAX_EPISODE_RANGE:
            return None, (decision.RANGE_INVALID, "Invalid episode range.")
        candidates = [ep for ep in candidates
                      if all((ep["season"], n) in se_index for n in range(number, end + 1))]
        if not candidates:
            return None, (decision.RANGE_INCOMPLETE, "No season contains this complete range.")
    if titled and (number is None or len(candidates) > 1):
        if any(not ep.get("title") for ep in candidates):
            return None, (decision.NEEDS_REVIEW, "Cannot compare every episode title.")
        candidates = [ep for ep in candidates if _titles_agree(title, ep["title"])]
    if len(candidates) == 1:
        return candidates[0], None
    if candidates:
        return None, (decision.COMPETING_CANDIDATES, "Several episodes fit. Choose one.")
    return None, (decision.EPISODE_MISSING, "No episode fits this file.")


def _range_problem(f: dict, active_order: Optional[dict], se_index: dict,
                   show_name: str) -> Optional[tuple[str, str]]:
    """Why a multi-episode file cannot be named as its range, as (reason code,
    sentence) — or None once every member is verified.

    Only the first episode used to be looked up, so S02E04-E06 of a season
    that ends at E04 was named as all three at full confidence.
    """
    first, last = f["episode"], f["episode_end"]
    label = f"{episode_orders.format_position(f.get('season'), first)}-E{last:02d}"
    if last < first:
        return decision.RANGE_INVALID, f"{label} runs backwards."
    if last - first >= MAX_EPISODE_RANGE:
        return decision.RANGE_INVALID, (
            f"{label} would be more than {MAX_EPISODE_RANGE} episodes in one file.")

    members = _range_members(f, active_order)
    if None in members:
        return decision.ORDER_UNMAPPED, (
            f"{label}: the \"{active_order['name']}\" episode order does not "
            f"list every episode of this range.")
    missing = [member for member in members if member not in se_index]
    if missing:
        absent = ", ".join(episode_orders.format_position(*member) for member in missing)
        return decision.RANGE_INCOMPLETE, f"{label}: {absent} not in '{show_name}'."
    unbroken = all(later == (earlier[0], earlier[1] + 1)
                   for earlier, later in zip(members, members[1:]))
    if not unbroken:
        return decision.RANGE_INVALID, (
            f"{label} maps to {', '.join(episode_orders.format_position(*m) for m in members)}"
            f", which is not one unbroken run in one season — a file name cannot say that.")
    return None


def _ordinal_limit(episodes, failed, listed):
    """Bound a partial fetch only if every unavailable regular season has a count."""
    missing = {season for season in failed if season > 0}
    if not missing:
        return None
    counts = {item.get("season_number"): item.get("episode_count") for item in listed}
    if any(type(counts.get(s)) is not int or counts[s] < 0 for s in missing):
        return None
    return sum(1 for ep in episodes if ep.get("season")) + sum(counts[s] for s in missing)


def _picker_show(show, source):
    """A known series can be corrected even when no episode matched."""
    if not show or source not in corrections.PROVIDERS:
        return None
    identifier = str(show.get("id"))
    name = show.get("name")
    if (not identifier.isascii() or not identifier.isdecimal()
            or len(identifier) > corrections.MAX_SHOW_ID_LENGTH or not int(identifier)
            or not isinstance(name, str) or not name.strip()):
        return None
    return {"show": name, "show_id": identifier, "datasource": source}


def _missing_episode_reason(show_name: str, season, episode, absolute,
                            se_index: dict, abs_index: dict, limit=None) -> str:
    """Why a position the file names is not in a show that DID answer."""
    if season is None or episode is None:
        if type(absolute) is int and absolute < 1:
            return f"Absolute episode {absolute} is invalid: numbering starts at 1."
        return (f"Absolute episode {absolute} is not in '{show_name}': its "
                f"numbering ends at {len(abs_index) if limit is None else limit}.")
    position = episode_orders.format_position(season, episode)
    in_season = [number for (listed, number) in se_index if listed == season]
    if not in_season:
        return f"{position} is not in '{show_name}': it has no season {season}."
    return (f"{position} is not in '{show_name}': season {season} ends at "
            f"episode {max(in_season)}.")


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


async def _fetch_seasons(show_id: int, seasons: list, *, outcome: Optional[dict] = None,
                         progress: Optional[dict] = None) -> tuple[list, dict]:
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
            if progress is not None and progress.get("cancel_requested"):
                return number, [], None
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
            if outcome is not None:
                _record_failures(outcome, [_provider_failure("tmdb", exc)], "tmdb")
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
        # Only a year that names the SHOW: an episode's broadcast year set
        # against a premiere year is a comparison of two different things.
        file_year=_premiere_year(f),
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
# Two scores this close are the same score: they come from the same title and
# year through the same arithmetic.
SCORE_TIE_TOLERANCE = 1e-9


def _distinct_records(candidates: list) -> list:
    """`candidates` with a record that is listed twice kept once — the same
    id from the same provider, and nothing looser than that."""
    seen: set = set()
    distinct = []
    for candidate in candidates:
        record = (candidate["source"], str(candidate["id"]))
        if record in seen:
            continue
        seen.add(record)
        distinct.append(candidate)
    return distinct


async def _same_film(tmdb_film: dict, omdb_film: dict) -> bool:
    """Is this TMDb record PROVEN to be this OMDb one?

    An OMDb id is an IMDb id, and TMDb records the IMDb id of each film on its
    /movie record. That is the only evidence accepted: the same title and year
    is what made the question worth asking, not an answer to it. A record that
    cannot be fetched proves nothing, so the two stay apart and are shown.
    """
    same_name = (normalize(tmdb_film.get("title") or "") == normalize(omdb_film.get("title") or "")
                 and tmdb_film.get("year") == omdb_film.get("year"))
    if not same_name:
        return False
    details = await _tmdb_movie_details(tmdb_film["id"])
    return bool(details.get("imdb_id")) and details["imdb_id"] == omdb_film["id"]


async def _is_listed_already(film: dict, kept: list) -> bool:
    for other in kept:
        pair = {film["source"]: film, other["source"]: other}
        if set(pair) == {"tmdb", "omdb"} and await _same_film(pair["tmdb"], pair["omdb"]):
            return True
    return False


def _film_from_tmdb(result) -> dict:
    return {
        "title": result.title,
        "original_title": result.original_title,
        "year": result.year,
        "poster": result.poster_url_small,
        "overview": _short_overview(result.overview),
        "id": result.id,
        "source": "tmdb",
    }


def _film_from_omdb(result) -> dict:
    return {
        "title": result.title,
        "original_title": result.title,   # OMDb doesn't split original_title
        "year": result.year,
        "poster": result.poster_url,
        # OMDb SEARCH results carry no plot (only the tt-ID lookup does) —
        # empty, no extra API calls.
        "overview": _short_overview(result.overview),
        "id": result.imdb_id,
        "source": "omdb",
    }


async def _film_search(provider: str, search, as_film, name: str, year) -> tuple:
    """One provider's candidates for a film, and its failures. Its query
    variants stay sequential and bounded (see _cascade_search): a broader
    query is only worth asking once the narrower one has answered."""
    results, failures = await _cascade_search(
        lambda q, y: cached((provider, "search_movie", q, y), lambda: search(q, y)),
        name, year, provider=provider, cached_search=True)
    return SearchResults((as_film(result) for result in results),
                         page=getattr(results, "page", None)), failures


async def _film_searches(name: str, year) -> list:
    """[(provider, (films, failures))] for every enabled provider, searched
    concurrently and listed in a fixed order. One provider failing, timing
    out or being rate-limited is that provider's entry and nobody else's."""
    wanted = []
    if tmdb.enabled:
        wanted.append(("tmdb", lambda q, y: tmdb.search_movie(q, y), _film_from_tmdb))
    if omdb.enabled:
        wanted.append(("omdb", lambda q, y: omdb.search_movie(q, y), _film_from_omdb))
    answers = await asyncio.gather(*(
        _film_search(provider, search, as_film, name, year)
        for provider, search, as_film in wanted))
    return [(provider, answer) for (provider, _search, _as_film), answer in zip(wanted, answers)]


def _ranked_films(f: dict, candidates: list) -> list:
    """(score, film) for every candidate, best first, in an order that does
    not depend on which provider answered first or how it listed them."""
    scored = [(_movie_confidence(f, candidate)["score"], candidate)
              for candidate in candidates]
    return sorted(scored, key=lambda pair: (-pair[0], pair[1].get("year") or 0,
                                            pair[1]["source"], str(pair[1]["id"])))


async def _distinct_films(ranked: list) -> list:
    """`ranked` with a TMDb/OMDb pair proven to be one film kept once."""
    films: list = []
    for score, candidate in ranked:
        if not await _is_listed_already(candidate, [film for _score, film in films]):
            films.append((score, candidate))
    return films


async def _contending_films(f: dict, candidates: list) -> list:
    """(score, film) for the different films too close to the best to choose
    between, when the best is good enough to act on. One entry, or none,
    means there is nothing to ask.

    Level at the top is the plain case; within MIN_CHOICE_GAP of it is the
    same question, because a difference that small is the listing order's or
    a spelling's, not evidence. The lookup that tells a cross-provider pair
    apart is spent on these contenders only, never on the whole list.
    """
    ranked = _ranked_films(f, candidates)
    if not ranked or ranked[0][0] < _thresholds()[1]:
        return []          # a weak guess is already a review row, not a question
    best = ranked[0][0]
    close = [(score, film) for score, film in ranked
             if best - score < MIN_CHOICE_GAP - SCORE_TIE_TOLERANCE]
    return await _distinct_films(close)


def _film_runner_up(f: dict, candidates: list, chosen: dict) -> Optional[dict]:
    """The best film that was NOT chosen, for the explanation."""
    others = [(score, film) for score, film in _ranked_films(f, candidates)
              if (film["source"], str(film["id"])) != (chosen["source"], str(chosen["id"]))
              and (normalize(film.get("title") or ""), film.get("year"))
              != (normalize(chosen.get("title") or ""), chosen.get("year"))]
    if not others:
        return None
    score, film = others[0]
    return {"id": film["id"], "name": film["title"], "year": film.get("year"),
            "datasource": film["source"], "closeness": round(score, 3)}


def _film_prompt(group_name: str, films: list, closeness: Optional[dict] = None,
                 *, tmdb_more_available: bool = False) -> dict:
    """The question for one group of films. Every choice carries its own
    provider, because the id means nothing without it. `closeness` maps a
    film's (source, id) to how well it fits, where that is known."""
    closeness = closeness or {}
    return {
        "needs_selection": True,
        "media": "movie",
        "group_name": group_name,
        "total_candidates": len(films),
        "tmdb_more_available": tmdb_more_available,
        "candidates": [
            {"id": film["id"], "name": film["title"], "year": film.get("year"),
             "poster": film.get("poster"),
             "overview": film.get("overview") or "",
             "status": "", "genres": [],
             "datasource": film["source"],
             "closeness": closeness.get((film["source"], str(film["id"])))}
            for film in films[:MAX_SELECTION_CANDIDATES]
        ],
    }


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


def _selection_payload(group_name: str, source: str, candidates: list,
                       *, tmdb_more_available: bool = False) -> dict:
    """The disambiguation prompt for one group.

    `source` is new and load-bearing: a candidate id belongs to the provider
    that produced it, and the follow-up request used to assume that was always
    the request's own datasource — so a fallback source's candidates could not
    be offered at all (they were discarded) without wiring the wrong id to the
    wrong provider.
    """
    # Keep the highest-ranked occurrence of each record for this provider.
    unique = {}
    for candidate in candidates:
        unique.setdefault(str(candidate["id"]), candidate)
    candidates = list(unique.values())
    return {
        "needs_selection": True,
        "group_name": group_name,
        "source": source,
        "tmdb_more_available": tmdb_more_available,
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

    For TMDb the episode list is NOT downloaded here: `show_data` carries the
    show's `season_list` and the caller fetches the seasons its files need.
    TVmaze has one call for the whole list, which is made here as before.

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
            provider="tvmaze", cached_search=True,
        )
        _record_failures(outcome, failures, "tvmaze")
        ranked = _ranked_shows(_disambiguate_by_year(shows, year, group_name), group_name)
        if not _has_clear_winner(ranked) and ranked:
            return None, [], {}, None, _selection_payload(group_name, "tvmaze", [
                # status + genres: the fields that actually distinguish
                # same-named reboots ("Ended · Drama" vs "Running · …").
                {"id": s.id, "name": s.name, "year": s.year, "poster": s.image_url,
                 "overview": s.summary[:200] if s.summary else "",
                 "status": s.status, "genres": (s.genres or [])[:3],
                 "closeness": round(support, 3)}
                for support, s in ranked
            ])
        elif ranked:
            show = ranked[0][1]
            show_data = {"id": show.id, "name": show.name, "year": show.year,
                         "poster": show.image_url, "imdb_id": show.imdb_id,
                         "runner_up": _runner_up(ranked, "tvmaze")}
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
            provider="tmdb", cached_search=True,
        )
        _record_failures(outcome, failures, "tmdb")
        ranked = _ranked_shows(_disambiguate_by_year(shows, year, group_name), group_name)
        if not _has_clear_winner(ranked) and ranked:
            return None, [], {}, None, _selection_payload(group_name, "tmdb", [
                # TMDb search results carry no status/genre names — empty
                # fields keep one candidate shape without extra API calls.
                {"id": s.id, "name": s.title, "year": s.year, "poster": s.poster_url_small,
                 "overview": s.overview[:200] if s.overview else "",
                 "rating": s.vote_average, "status": "", "genres": [],
                 "closeness": round(support, 3)}
                for support, s in ranked
            ], tmdb_more_available=isinstance(shows, SearchResults) and shows.page.truncated)
        elif ranked:
            show = ranked[0][1]
            # The show's record: its season list and, in the same answer, its
            # ids elsewhere. A failure here used to escape the whole match:
            # one 500 on /tv/{id} lost every other group's rows too,
            # including films that had nothing to do with this provider call.
            try:
                details_generation = provider_cache.generation
                details = await cached(
                    ("tmdb", "details", show.id),
                    lambda: with_retry(lambda: tmdb.get_tv_details(show.id)))
            except Exception as exc:
                failure = _provider_failure("tmdb", exc)
                _record_failures(outcome, [failure], "tmdb")
                episodes_fetch_error = failure["message"]
                details = {}
            show_data = {"source": "tmdb", "id": show.id, "name": show.title, "year": show.year,
                         "original_name": show.original_title,
                         "poster": show.poster_url_small,
                         "imdb_id": await _show_imdb_id(show.id, details, details_generation),
                         "runner_up": _runner_up(ranked, "tmdb"),
                         # Which seasons exist. The caller fetches the ones
                         # this group's files need, once it knows the order
                         # they are numbered in.
                         "season_list": details.get("seasons", [])}

    return show_data, episodes_data, failed_seasons, episodes_fetch_error, None


# ─── Match Endpoint ────────────────────────────────────────────────────

@app.post("/api/match")
async def match_files(req: MatchInput, request_id: RequestId = None):
    """Match scanned files against metadata from TMDb/TVmaze.

    Thin wrapper so the progress snapshot is ALWAYS reset — the impl has an
    early return (needs_selection) and can raise; the finally covers both.
    """
    # Cleared on the way IN as well as out: a cancel POST that lands just
    # after a run finishes must not sit in the flag and abort the next one.
    # The job id is the real defence — see JobCoordinator.cancel — and this
    # stays because an older client can still cancel without one.
    with _claim("match", match_progress, request_id):
        match_progress["cancel_requested"] = False
        try:
            if req.output_dir is not None:
                req.output_dir = await _validated_path_field(
                    MatchRequest.validate_output_dir, "output_dir", req.output_dir)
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


def _match_conflicts(results: list, files: list) -> list:
    """The conflicts a MOVE of these results would meet. Blocking — call in a
    worker: it asks the disk about every destination."""
    planned = [{"original": r["original"], "new_path": r["new_path"]}
               for r in results if r["matched"] and r["new_path"]]
    return _decorate_conflicts(
        planner.find_conflicts(planned, RenameAction.MOVE, planner.fresh_occupancy()),
        {f["path"]: f for f in files})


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
            if conflict.get("replacement_review"):
                # The scan may predate the version now awaiting approval.
                try:
                    conflict["incoming"]["size"] = Path(conflict["file"]).stat().st_size
                except OSError:
                    conflict["incoming"]["size"] = None
                    conflict["replacement_review"] = None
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

    season, episode = subtitle.get("season"), subtitle.get("episode")
    candidates = by_episode.get(
        (normalize(subtitle.get("clean_name") or ""), season, episode,
         subtitle.get("episode_end")), [])
    pool = [r for r in candidates if str(Path(r["original"]).parent) == parent]
    if not pool:
        # A local episode, even from another release, outranks a remote stem.
        elsewhere = by_stem.get(stem, [])
        if len(elsewhere) == 1:
            return elsewhere[0], None
        if len(elsewhere) > 1:
            return None, (f"Subtitle skipped — {len(elsewhere)} videos in different folders "
                          f"are named '{clean_stem}'; put it beside its video or rename it "
                          f"manually")
        pool = candidates
    if len(pool) == 1:
        return pool[0], None
    if len(pool) > 1:
        return None, (f"Subtitle skipped — multiple videos match "
                      f"S{season:02d}E{episode:02d}; rename manually")
    return None, None


def _pair_subtitles(subtitle_files: list, video_files: list, results: list) -> list:
    """Pair each subtitle to its video in the same batch and append its
    result. Returns the subtitles that found no companion, for the caller to
    match on their own.

    Appends to `results` in place — the paired path is unchanged from when this
    lived inline, so mixed batches produce byte-identical names.
    """
    unpaired: list = []
    # Three lookups over the videos in this batch. A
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
    # Ownership is independent of match success. Even a video still waiting
    # for a result must prevent another folder from claiming its subtitles.
    by_path = {r["original"]: r for r in results}
    for f in video_files:
        path = f["path"]
        original = Path(path)
        if original.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        r = by_path.get(path, {"original": path, "matched": False})
        stem = original.stem.lower()
        by_folder.setdefault((str(original.parent), stem), []).append(r)
        by_stem.setdefault(stem, []).append(r)
        if f.get("season") is not None and f.get("episode") is not None:
            key = (normalize(f.get("clean_name") or ""), f["season"], f["episode"],
                   f.get("episode_end"))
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
        if companion and not (companion.get("matched") and companion.get("new_path")):
            results.append({
                "original": sf["path"],
                "filename": sf["filename"],
                "new_path": None,
                "new_name": None,
                "preview": None,
                "score": 0,
                "matched": False,
                "is_subtitle": True,
                "companion": companion["original"],
                "reason_codes": [decision.COMPANION_HELD],
                "reason": f"Held with its video — {companion.get('reason') or 'not matched'}",
            })
        elif companion:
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
                "naming": companion.get("naming"),
                "is_subtitle": True,
                # Whose decision this row takes (see _apply_decisions).
                "companion": companion["original"],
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
                    "reason_codes": [decision.COMPETING_CANDIDATES],
                })
            else:
                # No companion in this batch. The scanner ran full detection on
                # this file too, so it can be matched on its own rather than
                # abandoned — the caller runs it through the same pipeline.
                unpaired.append(sf)


    return unpaired


def _hold_expired_companions(rows: list, expired: set[str]) -> int:
    """A subtitle inherits its corrected video's destination, even when listed first."""
    if not expired:
        return 0
    held = 0
    for row in rows:
        if not row or row.get("manual") or row.get("stale"):
            continue
        video = row.get("companion")
        if isinstance(video, str) and video in expired:
            row.update(stale=True, needs_review=True,
                       plan_error="The video's episode choice expired. Match both files again.")
            held += 1
    return held


def _apply_decisions(results: list) -> None:
    """Give every result its decision (app/core/decision.py), in place.

    Videos first, from their own evidence; then each paired subtitle takes its
    video's decision whole, so the two can never be held apart.
    """
    review_floor = _thresholds()[1]
    by_path = {r["original"]: r for r in results}
    for r in results:
        r.update(decision.decide(r, review_floor))
    for r in results:
        companion = by_path.get(r.get("companion"))
        if companion is not None:
            r.update(decision.inherited(companion))
    # A decision is returned with its reason in words, for every caller: the
    # page had its own wording for the codes, the CLI and API clients had
    # the codes and — for a match that was merely weak — nothing else.
    for r in results:
        companion = by_path.get(r.get("companion"))
        held_with_video = companion is not None and companion.get("decision") != decision.CONFIRMED
        r["decision_reason"] = (
            f"{decision.SENTENCES[decision.COMPANION_HELD]} "
            f"{decision.reason_for(companion, review_floor) or ''}".strip()
            if held_with_video else decision.reason_for(r, review_floor))


def _remember_pick(clean_name: str, media_type: str, year: Optional[int],
                   entry: dict, remembered: dict, record: Optional[str] = None) -> None:
    """Remember an explicit pick, and never let failing to fail the match.

    `remembered` is this match's snapshot of the store. It takes the entry
    only once the store has: the save is still the locked read-modify-write
    in aliases.save_alias, made against the file and never against the
    snapshot, so a choice saved elsewhere meanwhile is not written over.

    save_alias documents that contract — not remembering a pick is a missed
    convenience — but nothing at the call sites honoured it: a write that
    raised (a busy store, a full disk, and before the store lock, a temporary
    file renamed away by a concurrent writer) failed the WHOLE /api/match
    with a 500, discarding every other file's answer to protect a cache.
    """
    try:
        stored = save_alias(clean_name, media_type, year, entry, record)
    except (OSError, Busy) as exc:
        print(f"[WARN] could not remember the pick for {clean_name!r}: "
              f"{_sanitize_error(exc)}", flush=True)
        return
    if stored:
        remembered[context_key(clean_name, media_type, year, record)] = stored


# ── What a file was confirmed as, reused — CS-021 ────────────────────────

# Template tokens whose value comes from the provider. A stored match that
# has none for a token the template uses cannot name the file: it is looked
# up instead, rather than rendered with a hole in it.
PROVIDER_TOKENS = ("n", "y", "t", "d", "absolute", "id", "tmdbid", "imdbid")
TEMPLATE_TOKEN = re.compile(r"\{(\w+)")


def _lacks_for_template(template: str, metadata: dict) -> bool:
    used = set(TEMPLATE_TOKEN.findall(template))
    bindings = bindings_from_metadata(metadata)
    if metadata.get("datasource") in ("tvmaze", "omdb"):
        used.discard("tmdbid")  # Intentionally empty even in a fresh match.
    return any(token in used and bindings.get(token) in (None, "")
               for token in PROVIDER_TOKENS)


def _unverified_position(f: dict, metadata: dict) -> bool:
    """Older rows may record the first listed episode or a truncated range."""
    if not metadata.get("show") or "corrected_from" in metadata:
        return False
    if metadata.get("episode") is None or metadata.get("season") is None:
        return True
    if _is_episode_range(f):
        if metadata.get("episode_end") is None or (
                metadata["episode_end"] - metadata["episode"] != f["episode_end"] - f["episode"]):
            return True
    if f.get("season") is not None and f.get("episode") is not None:
        return False
    return not (metadata.get("position_verified") == "yes" or metadata.get("episode_order")
                or f.get("date") or f.get("absolute") is not None)


def _contradicts_stored(f: dict, metadata: dict) -> bool:
    """Does what the file says about itself now disagree with what it was
    confirmed as? An id in its name, its media type, or its own episode
    numbers — any of them means the file is asked about again."""
    is_series = bool(metadata.get("show"))
    detected = f.get("media_type")
    if detected in ("movie", "series") and (detected == "series") != is_series:
        return True
    named = {kind: str(value) for kind, value in (f.get("provider_ids") or {}).items()}
    stored = {"tmdb": metadata.get("tmdbid"), "imdb": metadata.get("imdbid")}
    if is_series and metadata.get("datasource") == "tmdb" and not stored["tmdb"]:
        stored["tmdb"] = metadata.get("show_id")
    if ids_disagree(named, {kind: str(value) for kind, value in stored.items() if value}):
        return True
    if _unverified_position(f, metadata):
        return True
    if not is_series:
        return False
    for field in ("season", "episode", "absolute"):
        if f.get(field) is not None and f[field] != metadata.get(field):
            return True
    if f.get("date") and f["date"] != metadata.get("air_date"):
        return True
    return f.get("episode") is not None and f.get("episode_end") != metadata.get("episode_end")


def _row_from_store(f: dict, entry: dict, template: Optional[str],
                    out_base: Optional[Path], orders=episode_orders) -> Optional[dict]:
    """The result row for a file named from its stored match, or None when
    the stored match may not be used for it."""
    metadata = dict(entry["metadata"])
    if _contradicts_stored(f, metadata):
        return None
    is_series = bool(metadata.get("show"))
    if is_series:
        # Renamed under one episode order, asked about under another (or
        # none): the positions stored are that order's answer, not this one's.
        active = orders.active_order(metadata["datasource"], metadata["show_id"])
        if _order_stamp(active) != metadata.get("episode_order"):
            return None
    template = template or TEMPLATES["series" if is_series else "movie"]
    if _lacks_for_template(template, metadata):
        return None
    try:
        naming = {}
        new_path, _ = _render_row(f["path"], f, metadata, template, out_base, snapshot=naming)
    except (NotRenderable, ValueError):
        return None
    return {
        "naming": naming,
        "original": f["path"], "filename": f["filename"],
        "new_path": str(new_path), "new_name": new_path.name,
        "preview": _plan_preview(new_path, is_series),
        "score": 1.0, "matched": True, "metadata": metadata,
        # A rename of this very match succeeded: that was the confirmation.
        "pinned": True,
        "reused": {"evidence": entry["evidence"], "saved": entry["saved"]},
        **_local_id_notes(f),
    }


def _remembered_rows_sync(files: list, template: Optional[str],
                          out_base: Optional[Path], orders) -> dict:
    """path → result row for every file whose stored match still holds.
    Blocking — call in a worker."""
    entries = match_store.load()
    if not entries:
        return {}
    language = os.environ.get("TMDB_LANGUAGE", "")
    # By path, and by name and version for a file reached another way than
    # it was stored under: another mount point, another container.
    identities = match_store.by_identity(entries)
    rows = {}
    for f in files:
        real = str(Path(f["path"]).resolve())
        entry = match_store.find(entries, identities, real, describe_path(Path(real)), language)
        if entry is None:
            continue
        row = _row_from_store(f, entry, template, out_base, orders)
        if row:
            rows[f["path"]] = row
    return rows


async def _remembered_rows(req: MatchRequest, files: list, out_base: Optional[Path], orders) -> dict:
    overriding = req.fresh or req.selected_show_id or req.selected_movie_id
    if overriding or not files or not match_store.enabled():
        return {}
    return await asyncio.to_thread(_remembered_rows_sync, files, req.template, out_base, orders)


def _remember_renamed(operations: list, results: list, action: RenameAction) -> None:
    """Record what each successfully renamed file was confirmed as. Blocking
    — call in a worker.

    Never raises: the files have already been renamed, and nothing about
    remembering that may change what the caller reports.
    """
    if not match_store.enabled() or action == RenameAction.TEST:
        return
    try:
        records = []
        for op, result in zip(operations, results):
            learnable = (result.get("success") and not result.get("partial")
                         and op.get("confirmed_match") and not op.get("is_subtitle"))
            if not learnable:
                continue
            # Where the file is now — and, after a copy or a link, where it
            # still is. A destination that is a link describes its source.
            for location in {result["destination"], result["original"]}:
                real = Path(location).resolve()
                fingerprint = describe_path(real)
                if fingerprint is None or fingerprint["kind"] != "file" or not scope.permits(real):
                    continue
                records.append({"path": str(real), "fingerprint": fingerprint,
                                "metadata": op.get("metadata")})
        match_store.remember(records, os.environ.get("TMDB_LANGUAGE", ""))
    except Exception as exc:
        print(f"[WARN] could not remember this batch's matches: {_sanitize_error(exc)}",
              flush=True)


def _forget_renamed(paths) -> None:
    """Drop the stored matches of files an undo has just put back."""
    if match_store.enabled():
        match_store.forget_paths(str(Path(path).resolve()) for path in paths if path)


async def cached(key, coro_factory, cache=provider_cache):
    """A provider's answer for `key`: from the cache, or fetched once inside
    that provider's shared concurrency limit. `key` starts with the provider.

    A provider that has refused the key in this job is not asked again; what
    the cache already holds is still served.
    """
    provider = key[0]
    refused = retry.refusal(provider)
    if refused is not None and cache.get(key) is None:
        raise refused
    try:
        return await _cached(key, lambda: retry.within_limit(provider, coro_factory), cache)
    except Exception as exc:
        retry.note_failure(provider, exc)
        raise


async def _stop_all(tasks: list) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _matched_in_order(pending: list, match_group, prog: dict) -> list:
    """What `match_group` found for each (key, files) of `pending`, in the
    order of `pending` — never the order they finished in. None marks a group
    that was not started because the match was cancelled.

    A bounded number run at once. Progress is written here and nowhere else.
    """
    found = [None] * len(pending)
    upcoming = iter(enumerate(pending))

    async def worker():
        for index, (key, files) in upcoming:
            if prog.get("cancel_requested"):
                return
            prog["current"] += 1
            prog["group"] = key[0]
            prog["files"] = len(files) if isinstance(files, list) else 1
            found[index] = await match_group(key, files)

    workers = [asyncio.ensure_future(worker())
               for _ in range(min(MATCH_GROUP_WORKERS, len(pending)))]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        # One group failing outright, or the whole match being cancelled:
        # nothing is left running behind the caller's back.
        await _stop_all(workers)
        raise
    return found


@job_local
@retry.one_job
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
    # Albums with several editions that fit and nothing to choose by: one
    # question per album, for the Choose-release dialog.
    release_choices: list[dict] = []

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
    # A file whose episode a person chose is matched on its own, as what was
    # chosen: its siblings' group, their answer and the title's remembered
    # choice are none of its business, nor it of theirs.
    corrected: list[tuple] = []
    outdated: set[str] = set()
    # A file renamed before as a known film or episode, and unchanged since,
    # is that film or episode: it is named from what was stored and no
    # provider is asked. A pick or a correction in this request outranks it.
    orders = episode_orders.OrderSnapshot()
    remembered_rows = await _remembered_rows(req, video_files, out_base, orders)
    for f in video_files:
        correction = corrections.clean(f.get("correction"))
        if correction and f.get("correction_outdated"):
            outdated.add(f["path"])
            correction = None
        if correction:
            corrected.append((_group_key(f), f, correction))
            continue
        if f["path"] in remembered_rows:
            results.append(remembered_rows[f["path"]])
            continue
        groups.setdefault(_group_key(f), []).append(f)

    # Real progress (replaces the old debug prints): the UI polls
    # /api/match-progress and renders "Matching group X/Y: NAME (N files)…".
    # Each music file counts as its own group (MusicBrainz is 1 req/s, so
    # per-file progress is exactly what makes long audio batches bearable).
    prog.update(
        active=True, total=len(groups) + len(corrected) + len(music_files), current=0,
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
        # Albums first: one edition for all of an album's files, for one or
        # two requests. What comes out of that unverified — or was never an
        # album — is looked up file by file below, as before. A recording
        # picked in this request is the answer for its file already.
        matched_as_albums: set[str] = set()
        albums = [] if req.selected_recording_id is not None else _album_groups(music_files)
        for album in albums:
            if prog.get("cancel_requested"):
                break
            members = album["files"]
            try:
                release, competing = await _album_release(album)
            except Exception as exc:
                # The provider is not answering: say so on every row of the
                # album, rather than asking it once more per track.
                failure = _provider_failure("musicbrainz", exc)
                _record_failures(outcome, [failure], "musicbrainz")
                results.extend({
                    "original": member["path"], "filename": member["filename"],
                    "new_path": None, "new_name": None, "preview": None,
                    "score": 0, "matched": False, "metadata": None,
                    "reason": f"musicbrainz error: {failure['message']}",
                    "retry_after": failure.get("retry_after"),
                    "reason_codes": [decision.PROVIDER_FAILED]} for member in members)
                matched_as_albums.update(member["path"] for member in members)
                prog["current"] += len(members)
                continue
            if competing:
                release_choices.append(_edition_choice(album, competing))
            mapping = _map_files_to_tracks(members, release) if release else []
            if not release or not _album_is_verified(mapping):
                continue                    # each file is asked about on its own
            prog["current"] += len(members)
            prog["group"] = release.title
            prog["files"] = len(members)
            score = 1.0 if album["release_id"] else round(
                name_similarity(album["album"], release.title), 3)
            results.extend(_release_rows(mapping, release, template_music, out_base, score))
            matched_as_albums.update(member["path"] for member in members)

        for f in music_files:
            if f["path"] in matched_as_albums:
                continue
            # MusicBrainz is throttled to 1 req/s BY DESIGN, so a 500-track
            # batch is >8 minutes — the single most important place to be able
            # to stop.
            if prog.get("cancel_requested"):
                break
            prog["current"] += 1
            prog["group"] = f.get("clean_name") or f["filename"]
            prog["files"] = 1

            failure = None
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
                recording_id = (picked.strip() if picked is not None else
                                (f.get("tags") or {}).get("musicbrainz_recording_id"))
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
                if picked is not None:
                    returned = getattr(exact, "recording_id", None)
                    recs = ([exact] if returned and returned.lower() == recording_id.lower()
                            else [])
                else:
                    recs = [exact] if exact else await cached(
                        ("musicbrainz", "recording", mb_artist, mb_title),
                        lambda: mb.search_recording(mb_artist, mb_title),
                    )
            except Exception as exc:
                # Classified and worded like every other provider failure: a
                # bare "HTTPStatusError: Server error '503 …'" on the row read
                # as something the user had configured wrongly, and
                # MusicBrainz has nothing to configure.
                failure = _provider_failure("musicbrainz", exc)
                _record_failures(outcome, [failure], "musicbrainz")
                recs = []

            best, best_score, best_ns = None, 0.0, 0.0
            for c in recs:
                ns = name_similarity(f.get("clean_name") or "", f"{c.artist} - {c.title}")
                if picked is not None or getattr(c, "exact", False):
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
                    "artist": (best.artist if trust_provider or (picked and best.artist) else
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
                        "reason_codes": [decision.NO_DESTINATION],
                    })
                    continue
                title_note = {}
                tagged = (f.get("tags") or {}).get("title")
                if (picked is None and recording_id and getattr(best, "exact", False)
                        and tagged and best.title and name_similarity(tagged, best.title) < TRACK_TITLE_MINIMUM):
                    title_note = {"reason": "The recording ID contradicts the tagged title.",
                                  "reason_codes": [decision.TRACK_CONFLICT]}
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
                    **title_note,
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
                        "recording_id": getattr(best, "recording_id", None),
                        "year": best.year,
                        # Audio auto-routes here regardless of the selected
                        # Source — say so in the View-metadata dialog.
                        "datasource": "musicbrainz",
                    },
                })
            else:
                if failure:
                    reason = f"musicbrainz error: {failure['message']}"
                    cause = decision.PROVIDER_FAILED
                elif picked is not None:
                    reason = "MusicBrainz did not confirm the selected recording."
                    cause = decision.NO_CANDIDATE
                else:
                    reason = f"No results for '{f.get('clean_name') or f['filename']}'"
                    cause = decision.NO_CANDIDATE
                results.append({
                    "original": f["path"], "filename": f["filename"],
                    "new_path": None, "new_name": None, "preview": None,
                    "score": 0, "matched": False, "metadata": None,
                    "reason": reason,
                    "reason_codes": [cause],
                    "retry_after": failure.get("retry_after") if failure else None,
                })

    # Questions for the user, one per ambiguous group. A prompt used to RETURN
    # from here, discarding every other group's answer — so the dialog had to
    # re-send the whole batch, and its pick then landed on all of it.
    selections: list[dict] = []

    # The remembered choices, read ONCE for this match and off the event
    # loop. Every group used to read and parse the whole store for itself:
    # measured, 500 titles against 500 saved choices cost 500 reads. A
    # music-only match never asks, so it never reads. The next match reads
    # again, which is how a choice made or forgotten elsewhere takes effect.
    remembered: dict = {}
    if video_files or subtitle_files:
        remembered = await asyncio.to_thread(load_aliases)

    async def match_corrected(key: tuple, f: dict, correction: dict) -> dict:
        """The row for a file whose episode was chosen by hand: matched as
        the chosen position of the chosen show, and stamped with the choice."""
        run, problem = corrections.as_run(correction)
        if problem:
            held = {"original": f["path"], "filename": f["filename"],
                    "new_path": None, "new_name": None, "preview": None,
                    "score": 0, "matched": False, "metadata": None,
                    "reason": problem, "reason_codes": [decision.RANGE_INVALID]}
            gathered = {"results": [held], "selections": [], "picks": [],
                        "outcome": {"source_errors": {}, "provider_failures": []}}
        else:
            season, first, last = run
            # What the file is, as the person stated it. Its own numbers,
            # date and episode title describe the position being replaced, so
            # they are not offered as evidence about the new one.
            stated = {**f, "season": season, "episode": first,
                      "episode_end": last if last != first else None,
                      "absolute": None, "date": None, "episode_title": None}
            gathered = await match_group(key, [stated], correction)
        for row in gathered["results"]:
            row["corrected"] = {
                **correction,
                # The numbering the file itself carries, kept beside the
                # choice: reverting is going back to exactly this.
                "detected": _source_label(f.get("season"), f.get("episode"), f.get("absolute")),
            }
            if row.get("metadata"):
                row["metadata"]["corrected_from"] = row["corrected"]["detected"]
        return gathered

    async def match_group(key: tuple, group_files: list,
                          correction: Optional[dict] = None) -> dict:
        """One title group's rows, questions, provider failures and picks.

        Nothing shared is written here — the request, the remembered choices
        and the cache are only read — so groups can be matched side by side
        and merged afterwards in the order they were given. A failure stays
        with the group it happened to: another group's missing record or
        outage is not this one's reason.
        """
        group_name, detected_media, year, id_tag = key
        results: list[dict] = []
        selections: list[dict] = []
        source_errors: dict[str, str] = {}
        outcome = {"source_errors": source_errors, "provider_failures": []}
        # Picks this request made, for the coordinator to remember: one
        # owner writes the store.
        picks: list[tuple] = []
        gathered = {"results": results, "selections": selections,
                    "outcome": outcome, "picks": picks}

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
                    "reason_codes": [decision.COMPETING_CANDIDATES],
                })

        # Cross-talk guard: the MusicBrainz source only matches audio.
        if req.datasource == "musicbrainz":
            for f in group_files:
                results.append({
                    "original": f["path"], "filename": f["filename"],
                    "new_path": None, "new_name": None, "preview": None,
                    "score": 0, "matched": False, "metadata": None,
                    "reason": "MusicBrainz matches audio files only",
                })
            return gathered

        media_type = detected_media
        # The identity of this group, as a selection prompt names it and a
        # pick must name it back. It is also the key a pick is remembered under.
        group_token = context_key(group_name, detected_media, year, id_tag)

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
        if correction:
            # The correction names the show itself. It is a statement about
            # this file, so it is not remembered for the title (see `picks`).
            sel_movie_id = sel_movie_source = sel_show_name = None
            sel_show_id, sel_show_source = correction["show_id"], correction["datasource"]

        # A remembered pick for this title, type and year. `alias_exact` is
        # consent for exactly this context; a legacy title-only alias that does
        # not conflict is still used, but not pinned — see lookup_alias.
        alias, alias_exact = lookup_alias(group_name, detected_media, year, remembered)

        # An id written in the name or on its folder. It is looked up before
        # any title search — and then used exactly as a remembered,
        # NON-exact choice is: it names the record, and the episode, year and
        # score checks still decide whether the file may be renamed. A pick
        # made in this request outranks it.
        #
        # A pick remembered for THIS id group outranks it too: that pick was
        # the user's answer to these very files, id and all.
        id_notes: dict = {}
        chosen_for_this_record = remembered.get(group_token) if id_tag else None
        if chosen_for_this_record:
            alias, alias_exact = chosen_for_this_record, True
        elif id_tag and not (sel_movie_id or sel_show_id):
            hint, why_not = await _resolve_detected_id(
                group_files[0]["provider_ids"], detected_media)
            alias, alias_exact, id_notes = _id_evidence(
                hint, why_not, alias, alias_exact, detected_media)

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
            show_pinned = bool(sel_show_id) and (not req.order_rematch or bool(correction))
            if not pick_show_id and alias and alias["media"] == "series":
                pick_show_id = alias["id"]
                pick_show_name = alias["name"]
                pick_source = alias["datasource"]
                show_pinned = alias_exact

            # With no pick and no remembered choice, search now. If the search
            # ends in a question, the files' own episode titles may answer
            # it; a show they identify is then fetched like any show named
            # by id, and is never treated as the user's pick.
            searched = None
            show_evidence = None
            if not pick_show_id:
                searched = await _find_series(
                    # The show's own year only: an episode's broadcast year as a
                    # search filter and tie-breaker finds a different show.
                    "tvmaze" if req.datasource == "tvmaze" else "tmdb",
                    group_name, _premiere_year(group_files[0]), outcome)
                question = searched[4]
                verified = (await _verified_by_titles(
                    question, group_files, req.template or TEMPLATES["series"], outcome, prog)
                    if question else None)
                if prog.get("cancel_requested"):
                    return gathered
                if verified:
                    pick_show_id, pick_show_name = verified["id"], verified["name"]
                    pick_source = verified["source"]
                    show_evidence = {"method": "episode_titles", "agreed": verified["agreed"],
                                     "over": verified["over"]}

            if pick_show_id:
                # Use the pre-selected show. The fetch is contained like the
                # automatic path's: a provider failure here used to raise out
                # of the whole match, so one outage on a picked show lost every
                # other group's rows — and in the CLI, the --json document
                # itself.
                try:
                    details_generation = provider_cache.generation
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
                    show_data = {"id": pick_show_id, "name": show_details.get("name"), "original_name": show_details.get("original_name"), "year": _show_year, "poster": f"https://image.tmdb.org/t/p/w154{show_details.get('poster_path')}" if show_details.get("poster_path") else None, "source": "tmdb", "imdb_id": await _show_imdb_id(pick_show_id, show_details, details_generation), "season_list": show_details.get("seasons") or []}

                # Remember the pick — but only a pick this request actually
                # carried. Re-saving an alias hit would rewrite its timestamp
                # on every match and, worse, make a wrong alias self-renewing.
                if (sel_show_id and show_data and show_data.get("name")
                        and not correction and not req.order_rematch):
                    picks.append((group_name, detected_media, year, {
                        "media": "series",
                        "datasource": pick_source,
                        "id": show_data["id"],
                        "name": show_data["name"],
                        "year": show_data.get("year"),
                    }, id_tag))
                    # Files a watch rule already held as "ambiguous" are in its
                    # done-set for the life of the process; clear it so the very
                    # next cycle acts on them, which is what "pick it once and
                    # it stays automatic" has to mean.
            else:
                # Search the selected source (progressively-trimmed queries,
                # multi-match check). When it yields NOTHING — zero results or
                # a source error — silently try the other TV source before
                # reporting "No results". The primary source always wins when
                # it returns anything, including the disambiguation prompt;
                # the fallback never second-guesses a found show.
                (show_data, episodes_data, failed_seasons,
                 episodes_fetch_error, needs_sel) = searched
                if needs_sel:
                    defer_selection(needs_sel, group_files, group_token)
                    return gathered

                if show_data is None:
                    other = "tmdb" if req.datasource == "tvmaze" else "tvmaze"
                    # tmdb needs a key; tvmaze is keyless and always available.
                    if other == "tvmaze" or tmdb.enabled:
                        fallback_tried = other
                        (fb_show, fb_eps, fb_failed,
                         fb_eps_err, fb_sel) = await _find_series(
                            other, group_name, _premiere_year(group_files[0]), outcome)
                        # The fallback's own ambiguity IS offered now: the
                        # prompt carries the source its candidate ids belong
                        # to, and the pick comes back with it
                        # (selected_show_source), so the follow-up queries the
                        # provider that produced the id. It used to be
                        # discarded, because a re-request assumed
                        # req.datasource and would have fetched the wrong show.
                        if fb_show is None and fb_sel:
                            defer_selection(fb_sel, group_files, group_token)
                            return gathered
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
            template = req.template or TEMPLATES["series"]
            # An alternate order (FEAT-012) applies only where one has been
            # activated for THIS show, so aired order stays the default. It
            # rewrites the position before any lookup: the whole point is
            # that the file's numbering is in a different order, so matching
            # it against the aired index first is the bug. It is resolved
            # before any season is fetched for the same reason: the seasons
            # a file needs are the ones its numbers MAP to.
            # A corrected file states its AIRED position, so the show's
            # alternate order does not renumber it a second time.
            active_order = (await asyncio.to_thread(orders.active_order, eff_source, show_data["id"])
                            if show_data and not correction else None)

            # A TMDb show, however it was arrived at — found, fallen back to,
            # remembered or picked: fetch the seasons this group names, not
            # the series.
            incomplete_seasons = set()
            if show_data and "season_list" in show_data:
                wanted = _seasons_to_fetch(
                    show_data["season_list"],
                    _required_seasons(group_files, active_order, template))
                episodes_data, failed_seasons = await _fetch_seasons(show_data["id"], wanted)
                incomplete_seasons = ({item.get("season_number", 0) for item in wanted}
                                      - {ep["season"] for ep in episodes_data})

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
            se_index, abs_index, date_index, numbering = _index_episodes(episodes_data, failed_seasons)
            limit = _ordinal_limit(episodes_data, failed_seasons, (show_data or {}).get("season_list") or [])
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

                position_problem = None
                dated = _episodes_on(f.get("date"), date_index)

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
                elif fs is not None and fe is not None:
                    # An explicit pair is a claim about ONE episode, so that
                    # episode is the only one looked up. Carrying on to the
                    # routes below is how S02E07 of a show whose second season
                    # has four episodes became S01E07: "same number, another
                    # season" is a different episode, not a near miss.
                    best_ep = se_index.get((fs, fe))
                elif fabs is not None and fabs in abs_index:
                    best_ep = abs_index[fabs]
                elif len(dated) == 1:
                    # Air-date hit (daily shows: Show.YYYY.MM.DD.mkv), exact or
                    # a day either side — the matcher's date metric scores the
                    # tolerant one 0.9. Only when ONE episode fits: two on the
                    # same day, or one on each neighbouring day, is a question,
                    # and whichever the provider listed last is not an answer.
                    best_ep = dated[0]
                elif fabs is not None:
                    # The file is numbered by absolute ordinal and that ordinal
                    # is not in the reliable index: either a season before it
                    # never arrived, so every number after it is shifted, or
                    # the show simply has fewer episodes. Air dates above are
                    # unaffected and were already tried; guessing from the
                    # title alone is exactly how 01 became S02E01, so hold the
                    # file and say why.
                    pass
                elif f.get("date"):
                    # A date that names no single episode. It is a coordinate
                    # like any other: scoring every episode for the nearest
                    # title is how an unknown date became the pilot.
                    pass
                else:
                    if show_data and not episodes_fetch_error:
                        best_ep, position_problem = _infer_position(
                            f, se_index, incomplete_seasons.union(failed_seasons))

                # A multi-episode file is named only once EVERY episode it
                # claims is verified. The end of the range is then the aired
                # one: under an active order it is not the file's own number.
                range_problem = None
                aired_end = None
                if best_ep and _is_episode_range(f):
                    claim = f if active_order else {**f, "season": best_ep["season"]}
                    range_problem = _range_problem(claim, active_order, se_index,
                                                   show_data["name"])
                    aired_end = best_ep["episode"] + f["episode_end"] - f["episode"]
                if range_problem:
                    best_ep = None

                # The file's own episode title against the episode it was
                # numbered as. Not under an active order: there the user has
                # already said what the numbers mean.
                title_evidence = {"agreement": NOT_COMPARABLE}
                if best_ep and not order_applied:
                    title_evidence = _title_evidence(f, best_ep, se_index)

                if best_ep and show_data:
                    confidence = _episode_confidence(f, show_data, best_ep)
                    bindings = {
                        "n": show_data["name"],
                        "y": show_data.get("year", ""),
                        "s": best_ep["season"],
                        "e": best_ep["episode"],
                        "e_end": aired_end,
                        "t": _range_title(best_ep, aired_end, se_index),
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
                    order_notes = {}
                    if req.order_rematch and ids_disagree(
                            {k: str(v) for k, v in (f.get("provider_ids") or {}).items()},
                            {k: str(bindings[k + "id"]) for k in ("tmdb", "imdb") if bindings[k + "id"]}):
                        order_notes = {"reason": "The file ID disagrees with the selected show.",
                                       "reason_codes": [decision.ID_CONFLICT]}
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
                            "reason_codes": [decision.NO_DESTINATION],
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
                        # What this show was chosen over, when it was chosen
                        # from several.
                        "runner_up": show_data.get("runner_up"),
                        # What the file's episode title said about its number,
                        # and — when the show was chosen from lookalikes by
                        # those titles — which ones settled it.
                        "title_evidence": title_evidence,
                        "show_evidence": show_evidence,
                        **_merged_notes(_conflict_fields(
                            _year_conflict(_premiere_year(f), show_data.get("year"),
                                           show_data["name"], "first aired in"),
                            show_pinned), id_notes, order_notes,
                            _local_id_notes(f) if req.order_rematch or not sel_show_id else {},
                            _title_position_note(f, best_ep, title_evidence)),
                        "metadata": {
                            "show": show_data.get("name"),
                            "show_year": show_data.get("year"),
                            "season": best_ep["season"],
                            "episode": best_ep["episode"],
                            # The verified, AIRED last episode of a range. A
                            # re-plan and history read it from here: the
                            # file's own number is the source order's.
                            "episode_end": aired_end,
                            "position_verified": "yes",
                            # The show-wide ordinal, when enough history was
                            # fetched to know it. A re-plan under an {absolute}
                            # template reads it from here.
                            "absolute": best_ep.get("absolute"),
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
                            # The provider that SERVED this show. A show named
                            # by id on the other provider — a remembered pick,
                            # a correction — was reported as the request's own
                            # source, and the next lookup by that id went to
                            # the wrong provider.
                            "datasource": eff_source,
                            "fallback": bool(show_data.get("fallback_source")),
                            # Addresses the show for an episode-order map, and
                            # is the only id a TVmaze match has (its tmdbid is
                            # deliberately empty — see F13).
                            "show_id": str(show_data["id"]),
                            # Which order produced this name. History stores
                            # `metadata` with the rename, so "why is this file
                            # called that?" stays answerable after the map has
                            # been edited or deleted.
                            "episode_order": _order_stamp(active_order),
                        },
                    })
                else:
                    # Why did this series file fail? Distinguish "season failed
                    # to download" / "episode list failed" / "show found but no
                    # episode fit" / "source errored" / "key missing" /
                    # "genuinely no results".
                    cause = decision.NO_CANDIDATE
                    if position_problem:
                        cause, reason = position_problem
                    elif range_problem:
                        cause, reason = range_problem
                    elif unmapped:
                        cause = decision.ORDER_UNMAPPED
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
                        cause = decision.SEASON_UNAVAILABLE
                        reason = (
                            f"Season {fs} could not be loaded from "
                            f"{eff_source} ({failed_seasons[fs]})"
                        )
                    elif (type(fabs) is int and fabs >= 1 and (fs is None or fe is None)
                          and numbering["missing"] in failed_seasons
                          and (limit is None or fabs <= limit)):
                        cause = decision.SEASON_UNAVAILABLE
                        gap = numbering["missing"]
                        detail = failed_seasons.get(gap)
                        reason = (
                            f"Absolute episode {fabs} cannot be placed: season {gap} "
                            f"is missing from {eff_source}"
                            + (f" ({detail})" if detail else "")
                            + f", and absolute numbering counts up from season 1. "
                              f"Match again once that season loads."
                        )
                    elif (fabs is not None and (fs is None or fe is None)
                          and numbering["missing"] is not None
                          and numbering["missing"] not in failed_seasons):
                        cause = decision.EPISODE_MISSING
                        reason = (f"Absolute episode {fabs} cannot be placed: the catalogue "
                                  f"has a gap at season {numbering['missing']}.")
                    elif show_data and episodes_fetch_error:
                        cause = decision.PROVIDER_FAILED
                        reason = (
                            f"Episode list could not be loaded from "
                            f"{eff_source} ({episodes_fetch_error})"
                        )
                    elif show_data and (fabs is not None or (fs is not None and fe is not None)):
                        # The show answered and the requested position is not
                        # in it. Said in those terms, so it cannot be read as
                        # an outage or as "nothing looked similar".
                        cause = decision.EPISODE_MISSING
                        reason = _missing_episode_reason(
                            show_data.get("name", group_name), fs, fe, fabs,
                            se_index, abs_index, limit)
                    elif show_data and f.get("date"):
                        cause, reason = _date_problem(
                            show_data.get("name", group_name), f["date"], dated,
                            failed_seasons)
                    elif show_data:
                        reason = f"No episode match in '{show_data.get('name', group_name)}'"
                    elif episodes_fetch_error:
                        # The chosen show could not be fetched at all. Without
                        # this the chain fell through to "no results" or "add a
                        # key", neither of which is what happened.
                        cause = decision.PROVIDER_FAILED
                        reason = (f"'{pick_show_name or group_name}' could not be "
                                  f"loaded from {eff_source}: {episodes_fetch_error}")
                    elif req.datasource in source_errors:
                        cause = decision.PROVIDER_FAILED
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
                        "show_context": _picker_show(show_data, eff_source),
                        # Preserve the older inference-only response for existing clients.
                        "metadata": _picker_show(show_data, eff_source) if position_problem else None,
                        "reason": reason,
                        # An outage is not a miss, and neither is a position
                        # the show does not have: each says what to do next.
                        "reason_codes": [cause],
                    })

        elif media_type == "movie":
            # ── Gather candidates from every configured source, then rank ──────
            # Rather than source-priority (TMDB unless empty), we merge TMDB and
            # OMDb results and let the confidence score pick the best across both. This
            # helps obscure / foreign / adult titles one source may miss. Each
            # source uses the trimmed-query fallback so a noisy name still hits.
            tmdb_more = False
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
                        r = await retry.within_limit("omdb", lambda: omdb.get_by_imdb_id(pick_movie_id))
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
                    picks.append((group_name, detected_media, year, {
                        "media": "movie",
                        "datasource": pick_movie_source,
                        "id": movie_candidates[0]["id"],
                        "name": movie_candidates[0]["title"],
                        "year": movie_candidates[0].get("year"),
                    }, id_tag))

            if not exact_pick:
                # Every enabled provider is asked at the same time: neither
                # search needs the other's answer, and waiting for TMDb
                # before starting OMDb was the whole of the difference. What
                # comes back is merged in a fixed order — TMDb, then OMDb —
                # whichever finished first.
                for provider, (found, failures) in await _film_searches(group_name, year):
                    _record_failures(outcome, failures, provider)
                    if provider == "tmdb" and isinstance(found, SearchResults):
                        tmdb_more = found.page.truncated
                    movie_candidates.extend(found)

            # Only a record listed twice is a duplicate here. Title and year
            # are a DISPLAY name: two different films share them often enough
            # (and two records on one provider can), and collapsing on them
            # made the first one listed the answer. Whether a TMDb and an OMDb
            # entry are one film is settled below, for the finalists only.
            movie_candidates = _distinct_records(movie_candidates)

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
                        remake_prompt = _film_prompt(group_name, same, tmdb_more_available=tmdb_more)
                        break
                if remake_prompt:
                    defer_selection(remake_prompt, group_files, group_token)
                    return gathered

            # ── A tie between different films ──────────────────────────────
            # Asked once for the group, like the prompt above, and for the
            # same reason: list order is not evidence.
            if not exact_pick and group_files:
                contenders = await _contending_films(group_files[0], movie_candidates)
                if len(contenders) > 1:
                    fits = {(film["source"], str(film["id"])): round(score, 3)
                            for score, film in contenders}
                    defer_selection(
                        _film_prompt(group_name, [film for _score, film in contenders], fits,
                                     tmdb_more_available=tmdb_more),
                        group_files, group_token)
                    return gathered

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
                            "reason_codes": [decision.NO_DESTINATION],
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
                        # What this film was chosen over, when it was chosen
                        # from several.
                        "runner_up": (None if exact_pick else
                                      _film_runner_up(f, movie_candidates, best_movie)),
                        **_merged_notes(_conflict_fields(
                            _year_conflict(f.get("year"), best_movie.get("year"),
                                           best_movie["title"], "is from"),
                            movie_pinned), id_notes,
                            {} if sel_movie_id or sel_show_id else _local_id_notes(f)),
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
                    provider_failed = bool(src_errs) and not movie_candidates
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
                        "reason_codes": [decision.PROVIDER_FAILED if provider_failed
                                         else decision.NO_CANDIDATE],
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
        return gathered

    async def absorb(found_groups: list) -> None:
        """Merge what the groups found, in input order, and remember their
        picks. The only place results, questions, failures and the store of
        remembered choices are written for video groups."""
        made_a_pick = False
        for found in found_groups:
            if found is None:
                continue
            delay = max((f.get("retry_after") or 0
                         for f in found["outcome"]["provider_failures"]), default=0)
            if delay:
                for row in found["results"]:
                    if _is_temporary_miss(row):
                        row["retry_after"] = delay
            results.extend(found["results"])
            selections.extend(found["selections"])
            outcome["provider_failures"].extend(found["outcome"]["provider_failures"])
            for provider, message in found["outcome"]["source_errors"].items():
                source_errors.setdefault(provider, message)
            for name, media, group_year, entry, record in found["picks"]:
                await asyncio.to_thread(_remember_pick, name, media, group_year, entry, remembered, record)
                made_a_pick = True
        if made_a_pick:
            # Files a watch rule already held as "ambiguous" are in its
            # done-set for the life of the process; clear it so the very next
            # cycle acts on them, which is what "pick it once and it stays
            # automatic" has to mean.
            _watch_state.clear()

    # Two rounds. Round one matches the video groups; the subtitle pairing
    # pass then runs, and whatever it could not pair becomes round two —
    # matched by the SAME function, because a subtitle carries the same
    # detection payload a video does (the scanner ran detect() on it too).
    async def match_one(key: tuple, work) -> dict:
        if isinstance(work, tuple):
            return await match_corrected(key, *work)
        return await match_group(key, work)

    first_round = await _matched_in_order(
        list(groups.items())
        + [(key, (f, correction)) for key, f, correction in corrected],
        match_one, prog)
    await absorb(first_round)
    every_group_ran = all(found is not None for found in first_round)
    if every_group_ran:
        # Pairing is local and cheap, so it still runs after a cancel — it is
        # what gives already-matched videos their subtitles. Matching the
        # leftovers is more provider work, which a cancel has asked us not
        # to do.
        unpaired = _pair_subtitles(subtitle_files, video_files, results)
    if every_group_ran and not prog.get("cancel_requested"):
        orphan_groups: dict[tuple, list[dict]] = {}
        for f in unpaired:
            orphan_groups.setdefault(_group_key(f), []).append(f)
        prog["total"] += len(orphan_groups)
        await absorb(await _matched_in_order(list(orphan_groups.items()), match_one, prog))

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
                "reason_codes": [decision.CANCELLED],
            })

    # A correction made for a file that has since been replaced was not
    # used: the row says so, and the client drops it.
    for r in results:
        if r["original"] in outdated:
            r.update(correction_outdated=True, needs_review=True, stale=True,
                     plan_error="Episode choice expired. Rescan and choose the episode again.")

    _hold_expired_companions(results, outdated)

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

    _apply_decisions(results)

    # Detect conflicts. The match does not know the action, so these are
    # judged as a move or copy would see them; the UI re-plans with the chosen
    # action through /api/plan before it renames, and that is the list it acts
    # on.
    conflicts = [] if req.skip_conflicts else await asyncio.to_thread(
        _match_conflicts, results, req.files)

    response = {"results": results, "conflicts": conflicts,
                "conflicts_skipped": req.skip_conflicts,
                "source_errors": source_errors,
                # Classified failures for a caller that has to act on them:
                # a revoked key is not an outage is not an empty result.
                "provider_failures": outcome["provider_failures"]}
    if release_choices:
        response["release_choices"] = release_choices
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


class _SecondaryMoves:
    """Journal each related move and retain its outcome even if the log fills."""

    def __init__(self, recorder, batch_id, entries):
        self.recorder = recorder
        self.batch_id = batch_id
        self.entries = entries
        self.failure = None
        self.parked = None

    @contextmanager
    def record(self, source, destination, kind):
        restoring = kind == "restore"
        entry = HistoryEntry(
            id=f"undo-{self.parked.id}" if restoring else str(uuid.uuid4()),
            timestamp=datetime.now().isoformat(), action="undo" if restoring else "move",
            original=str(source), destination=str(destination), success=False,
            batch_id=self.batch_id)
        try:
            self.recorder.started(self.batch_id, entry.id, entry.original, entry.destination)
        except OSError as exc:
            self.failure = str(exc)
            raise
        try:
            yield
        except Exception as exc:
            entry.error = str(exc)
            self._finish(entry)
            raise
        else:
            entry.success = True
            entry.identity = describe_path(destination)
            if kind == "park":
                self.parked = entry
            elif restoring:
                self.parked.undone_at = entry.timestamp
                self.parked = None
            self._finish(entry)

    def _finish(self, entry):
        self.entries.append(entry)
        try:
            self.recorder.finished(self.batch_id, entry)
        except OSError as exc:
            self.failure = str(exc)
            # A completed restore needs no further mutation. Its result must
            # remain successful even when only the history save can record it.
            if entry.action != "undo" or not entry.success:
                raise OSError(f"Could not record move to {entry.destination}: {exc}") from exc


def _move_album_art(operations: list, results: list, action: RenameAction,
                    batch_id: str, moves=None) -> list:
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

    moves = moves or _SecondaryMoves(Journal(None), batch_id, [])
    start = len(moves.entries)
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
            try:
                with moves.record(art, destination, "art"):
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    commit_to(destination, lambda: shutil.move(str(art), str(destination)))
            except OSError:
                if moves.failure:
                    return moves.entries[start:]
                # A placement failure has its own history row. Other art can proceed.
    return moves.entries[start:]


# What a history entry may keep from a match result. Bounded on purpose: the
# metadata dict comes back from the browser, and the log holds 1000 of them.
# The naming snapshot's schema. Bumped when the SHAPE changes, so a reapply
# can refuse a record it does not understand instead of guessing at it.
NAMING_SNAPSHOT_VERSION = 2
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
    "air_date", "overview", "tmdbid", "imdbid", "collection", "datasource", "show_id",
    "artist", "album", "track",
    # A range's verified end, and the numbering a person corrected the file
    # FROM: "why is this called E05 when the file said E03?" is asked later.
    "episode_end", "corrected_from",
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


def _stamped_naming(naming, action: RenameAction, original: Optional[Path] = None,
                    destination: Optional[Path] = None) -> Optional[dict]:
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
    if destination is not None and (action == RenameAction.RENAME or
            not isinstance(base, str) or not base or not destination.is_relative_to(base)):
        base = str(destination.parent)
    suffix = naming.get("suffix")
    tag = naming.get("subtitle_tag")
    if original and is_subtitle_file(original) and not tag:
        tag = normalize_subtitle_tag(extract_subtitle_lang_tag(original))
    return {
        "version": NAMING_SNAPSHOT_VERSION,
        "fixed": naming.get("fixed") is True,
        "suffix": suffix if type(suffix) is int and 2 <= suffix <= planner.MAX_UNIQUE_SUFFIX else None,
        "subtitle_tag": tag if isinstance(tag, str) and re.fullmatch(r"[.a-zA-Z0-9-]{1,64}", tag) else "",
        "rendered_name": destination.name if destination else None,
        "bindings": {
            key: (value[:MAX_HISTORY_TEXT] if isinstance(value, str) else value)
            for key, value in list(bindings.items())[:MAX_SNAPSHOT_VALUES]
            if isinstance(value, (str, int, float, bool))
        },
        "base": base if isinstance(base, str) and len(base) <= 4096 else None,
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
    order = _history_order(meta.get("episode_order"))
    if order:
        kept["episode_order"] = order
    return kept or None


def _history_order(stamp) -> Optional[dict]:
    """Which episode order named the file, bounded like every other field.

    The match has always recorded it "so history can answer which order
    produced this name" — and the filter above, which keeps plain values
    only, dropped it on the way in.
    """
    if not isinstance(stamp, dict) or not isinstance(stamp.get("name"), str):
        return None
    kept = {"name": stamp["name"][:episode_orders.MAX_NAME_LENGTH]}
    if isinstance(stamp.get("version"), int):
        kept["version"] = stamp["version"]
    if isinstance(stamp.get("group_id"), str):
        kept["group_id"] = stamp["group_id"][:episode_orders.MAX_GROUP_ID_LENGTH]
    return kept


def _provider_id_tag(f: dict) -> Optional[str]:
    """The id a file names, as one comparable word ("tmdb:603"), or None.
    app/static/app.js providerIdTag builds the same word."""
    ids = f.get("provider_ids") or {}
    if ids.get("tmdb") is not None:
        return f"tmdb:{ids['tmdb']}"
    return f"imdb:{ids['imdb']}" if ids.get("imdb") else None


def _group_key(f: dict) -> tuple:
    """(title, detected media type, year, id) — the unit a search, a prompt
    and a pick apply to. The id is the one a file's name or folder carries:
    two folders of one title with different ids are two records, and must
    never share an answer."""
    year = f.get("year")
    return (f.get("clean_name", "unknown"), f.get("media_type", "unknown"),
            year if isinstance(year, int) else None, _provider_id_tag(f))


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
        validate_destination(planner.effective_destination(
            Path(op["original"]), Path(op["new_path"]), action or RenameAction.MOVE),
            op.get("replace_existing"))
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
                 library: Optional[FileLock] = None, *,
                 store: Optional[RenameHistory] = None) -> tuple:
    """Blocking rename loop — runs in a worker thread via asyncio.to_thread so
    a multi-GB copy or cross-device move never freezes the event loop (the
    same bug class as the v1.3.0 scan freeze; it also starved the Docker
    HEALTHCHECK into marking the container unhealthy). Updates the
    rename_progress snapshot before each operation so the UI can render
    'Renaming 3/12: file…' while the copy runs.

    Production callers pass a store. Its transaction stays in this worker
    even if the awaiting request is cancelled. The lower-level journal and
    library arguments let tests stop before persistence to simulate a crash.
    """
    prog = rename_progress if progress is None else progress
    _validate_plan(operations, action)
    if store is not None:
        with store.transaction("rename"):
            results, entries = _rename_locked(operations, action, batch_id, prog,
                                               protect_dir, store.journal)
            if entries:
                try:
                    store.commit_locked(entries)
                except OSError as exc:
                    raise HistoryCommitError(
                        "History save failed. Files may have changed. Check both paths "
                        "and restart for journal recovery before retrying.") from exc
            return results, entries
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
    moves = _SecondaryMoves(recorder, batch_id, history_entries)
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
                                    replace_existing=(op.get("replacement_review")
                                                      if op.get("replace_existing") else None),
                                    record_move=moves.record)

        results.append({
            "original": str(result.original),
            "destination": str(result.destination),
            "success": result.success,
            "error": result.error,
            "retained_path": str(result.retained_path) if result.retained_path else None,
            "failure_phase": result.failure_phase,
            "parked": str(result.parked) if result.parked else None,
            # The content moved, a promised step did not. Reported separately
            # from success and failure so no count claims it was clean.
            "partial": result.partial,
        })

        if (action == RenameAction.MOVE and result.success
                and source.parent != dest.parent):   # same-folder moves: nothing to clean
            prune_candidates.setdefault(str(source.parent), dest)

        # Secondary moves are already recorded, so reverse Undo frees the
        # incoming destination before restoring its previous occupant.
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
            source_identity=result.source_identity,
            watch_rule=op.get("watch_rule"),
            retained_path=str(result.retained_path) if result.retained_path else None,
            failure_phase=result.failure_phase,
            # Which step is still missing, kept with the entry that did the
            # rest: the log is where "why is there no link beside this file?"
            # gets asked, long after the results dialog is gone.
            partial=result.partial,
            # The render inputs, plus the action — which the match could not
            # know, because the user picks it afterwards.
            naming=_stamped_naming(op.get("naming"), action,
                                   Path(result.original), Path(result.destination)),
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

        if moves.failure:
            unrecordable = moves.failure
            break

    if cancelled_after is not None:
        results.append({
            "original": "", "destination": "", "success": False, "parked": None,
            "error": (f"Stopped at your request after {cancelled_after} of "
                      f"{len(operations)} operations. The rest were not "
                      f"attempted; everything done so far is in History."),
        })

    if not unrecordable:
        _move_album_art(operations, results, action, batch_id, moves)
        unrecordable = moves.failure
    if unrecordable:
        results.append({
            "original": "", "destination": "", "success": False, "parked": None,
            "error": (f"Stopped after {len(results)} of {len(operations)} "
                      f"operations: CineSort could not record what it was doing "
                      f"({unrecordable}). The rest were not attempted."),
        })
        return results, history_entries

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
async def rename_files(req: RenameRequest, request_id: RequestId = None):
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
    with _claim("rename", rename_progress, request_id) as job:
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
            store=history
        )
    except HistoryCommitError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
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


def operation_counts(results: list) -> dict:
    """A completed move with a missing link stays undoable but incomplete."""
    return {
        "total": len(results),
        "success": sum(1 for r in results if r["success"] and not r.get("partial")),
        "partial": sum(1 for r in results if r.get("partial")),
        "failed": sum(1 for r in results if not r["success"] and not r.get("partial")),
    }


async def _rename_response(action: RenameAction, batch_id: str, results: list,
                           history_entries: list, operations: list,
                           write_sidecars: bool, job) -> dict:
    await asyncio.to_thread(_remember_renamed, operations, results, action)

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
        **operation_counts(results),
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
_watch_status: dict = {}       # rule key -> {"last_run": iso, "last_result": str}
# Per-rule session state, all three keyed by resolved path:
#   "seen":  {path: {"fingerprint": …, "stable": n}} — the settle check.
#   "done":  {path: fingerprint}  — decided already, for THAT version of the
#            file. A different file at the same path is a new question.
#   "retry": {path: {"fingerprint": …, "attempts": n, "skip": polls}} — a
#            failed operation, or a lookup the provider could not answer,
#            backs off instead of being forgotten.
#   "nfo":   {path: sidecar path} — where the .nfo that identifies a file
#            would be, learned when the file was last detected, so a poll can
#            notice one being added or corrected without detecting again.
#   "device": the filesystem the folder was on when it last had files in it.
# Every entry is for a file that was there at the last poll: state is as
# large as the folder and no larger.
# Edited rules start fresh. Unchanged rules retain their own observations.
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


def _watch_log_add(w: dict, message: str) -> None:
    key = rule_key(w)
    folder = w["folder"]
    _watch_log.append({
        "ts": datetime.now().isoformat(timespec="seconds"),
        "folder": folder, "rule_id": key,
        "message": message,
    })
    del _watch_log[:-50]
    _watch_status[key] = {
        "folder": folder,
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
    return v if 2 <= v <= 86400 else 60.0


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
                 w: dict, error: str, outcomes: list, delay=0) -> bool:
    """Schedule another attempt at `path`, or stop trying and say so.

    True when this file will be tried again, so the cycle's own summary line
    can promise a retry only when there is one.
    """
    if fingerprint is None:
        return False                # the file is gone; nothing to retry
    waiting = state["retry"].get(path)
    previous = waiting["attempts"] if waiting and waiting["fingerprint"] == fingerprint else 0
    attempts = previous + 1
    exhausted = attempts >= WATCH_RETRY_LIMIT
    skip = min(2 ** (attempts - 1), WATCH_RETRY_BACKOFF_CAP)
    next_poll = state["poll"] + max(skip + 1, math.ceil(delay / _watch_interval()))
    outcomes.append({"path": path, "status": "exhausted" if exhausted else "retry",
                     "reason": error, "attempts": attempts, "poll": state["poll"],
                     "next_poll": None if exhausted else next_poll})
    if exhausted:
        state["retry"].pop(path, None)
        state["done"][path] = fingerprint
        _watch_log_add(w, f"gave up on {Path(path).name} after "
                               f"{WATCH_RETRY_LIMIT} attempts: {error}")
        return False
    state["retry"][path] = {
        "fingerprint": fingerprint,
        "attempts": attempts,
        "skip": skip,
        "not_before": retry.monotonic() + delay,
        "next_poll": next_poll,
        "reason": error,
    }
    return True


class WatchFolderUnreadable(Exception):
    """The watched folder could not be listed this cycle. Says why."""


def _nested_destination(root: Path, output_dir: str) -> Optional[Path]:
    """The rule's destination, when it lives inside the folder it watches.

    A rule like that would otherwise re-examine everything it has already
    organized on every poll.
    """
    if not output_dir:
        return None
    organized = Path(output_dir).expanduser().resolve()
    if organized == root or not organized.is_relative_to(root):
        return None
    return organized


def _watch_version(path: Path, sidecars: dict) -> Optional[tuple]:
    """(path as walked, the file's real path, its fingerprint), or None when
    it is gone. The fingerprint is the file's own — and, where its last
    detection said which .nfo identifies it, that sidecar's as well: a
    corrected or newly written .nfo makes a held file a new question, exactly
    as replacing the file would."""
    real, fingerprint = path, describe_path(path)
    if fingerprint is not None and fingerprint["kind"] == "symlink":
        real = path.resolve()
        fingerprint = describe_path(real)
    if fingerprint is None:
        return None
    sidecar_path = sidecars.get(str(real))
    identity = describe_path(Path(sidecar_path)) if sidecar_path else None
    if identity is not None:
        fingerprint = {**fingerprint, "nfo": identity}
    return path, str(real), fingerprint


def _watch_survey_sync(folder: str, recursive: bool, include_extras: bool,
                       output_dir: str, state: dict) -> list:
    """Every media file under a watched folder as (path, real path,
    fingerprint), in natural order. Blocking — call in a worker.

    Names and file versions only. Nothing is opened, detected or read for
    tags here: on a quiet folder this is the whole cost of a poll, and it is
    paid again every poll. The rule's own destination, when nested, is not
    descended into at all.
    """
    base = Path(folder)
    if not base.is_dir():
        # Unmounted NAS etc. — the rule survives (load is shape-only), the
        # cycle just says why nothing happened.
        raise WatchFolderUnreadable("watch folder is missing")
    root = base.resolve()
    organized = _nested_destination(root, output_dir)
    media_extensions = VIDEO_EXTENSIONS | SUBTITLE_EXTENSIONS | AUDIO_EXTENSIONS

    def unreadable(error: OSError) -> None:
        if isinstance(error, PermissionError):
            return          # one closed subfolder does not cost the rest
        # Anything else is the storage going away under the walk. A partial
        # list would read as "those files were deleted" and forget them.
        raise WatchFolderUnreadable(
            f"watch folder could not be read ({_sanitize_error(error)})") from error

    surveyed = []
    for directory, subdirectories, names in os.walk(root, onerror=unreadable):
        here = Path(directory)
        if not recursive:
            subdirectories.clear()
        subdirectories[:] = [name for name in subdirectories if here / name != organized]
        for name in names:
            path = here / name
            if path.suffix.lower() not in media_extensions:
                continue
            # A path seen at the last poll passed this filter then, and the
            # filter only reads the name.
            known = str(path) in state["seen"]
            if not (known or include_extras) and is_sample_or_extra(path, root):
                continue
            version = _watch_version(path, state["nfo"])
            if version is None:
                continue
            # A link inside the folder can point anywhere — see
            # _scan_dir_sync. A file that is not a link is where the walk
            # found it: under the root, which was checked before the walk,
            # through directories the walk does not follow links into.
            is_link = version[1] != str(path)
            if is_link and not (Path(version[1]).is_file() and scope.permits(path)):
                continue
            if version[2]["kind"] != "file":
                continue
            surveyed.append(version)
    surveyed.sort(key=lambda version: _natural_key(version[0]))

    # A mountpoint whose volume has gone is an ordinary, empty folder on a
    # different filesystem. Reading that as "every file was deleted" would
    # forget what has been organized, and organize it again on remount.
    device = root.stat().st_dev
    if not surveyed and state.get("device") not in (None, device):
        raise WatchFolderUnreadable(
            "watch folder is empty and on a different volume than before — "
            "if it is a mount, check it is mounted")
    if surveyed:
        state["device"] = device
    return surveyed


def _watch_ready(state: dict, surveyed: list, settle: int) -> list:
    """The (path, real path) pairs this poll may act on, and the bookkeeping
    behind that answer.

    Readiness is per VERSION of a file: a replacement at a path already
    decided — a re-downloaded release, a file that was below the floor and has
    been fixed — is a new question, and a failed operation waits out its
    backoff instead of being retried every poll. Decided here, from the
    survey alone, so that only a file which IS ready costs a detection.
    """
    previous, current, ready = state["seen"], {}, []
    for walked, path, fingerprint in surveyed:
        if path in current:
            continue  # A symlink and its target are one observation.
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
        elif waiting and retry.monotonic() < waiting.get("not_before", 0):
            continue
        if stable >= settle:
            ready.append((walked, path))

    state["seen"] = current
    # Forget what is no longer there, so the state cannot grow without bound
    # across a long-running process.
    for kept in ("done", "retry", "nfo"):
        state[kept] = {p: value for p, value in state[kept].items() if p in current}
    return ready


def _watch_detect_sync(ready: list) -> tuple:
    """Detection — names, folders, tags and sidecars — for the files a poll
    is about to act on: (entries, {real path: where its .nfo would be}).
    Blocking — call in a worker."""
    entries = _add_local_ids([_file_entry(walked) for walked, _path in ready])
    sidecars = {}
    for (_walked, path), entry in zip(ready, entries):
        nfo_path, _root_tag = _sidecar_of(entry)
        if nfo_path is not None:
            sidecars[path] = str(nfo_path)
    return entries, sidecars


def _watch_changed_sync(state: dict, originals: list) -> set:
    """The files among `originals` that are no longer the version this poll
    looked up. Blocking — call in a worker."""
    changed = set()
    for original in originals:
        version = _watch_version(Path(original), state["nfo"])
        seen = state["seen"].get(version[1]) if version else None
        if seen is None or seen["fingerprint"] != version[2]:
            changed.add(original)
    return changed


# A provider that did not answer has not said "no". These are waited out and
# asked again, with the same backoff as a failed move, instead of being
# settled as "nothing matches this file".
TEMPORARY_MISSES = frozenset({decision.PROVIDER_FAILED, decision.SEASON_UNAVAILABLE})


def _is_temporary_miss(result: dict) -> bool:
    return bool(TEMPORARY_MISSES.intersection(result.get("reason_codes") or ()))


def _watch_completed_versions(key: str, ready: list, seen: dict) -> set:
    """Reuse only live, successful placements for this exact rule after restart."""
    candidates = {path for _, path in ready}
    completed = set()
    for entry in history.get_recent(1000):
        if (entry.watch_rule != "v1:" + key or not entry.success or entry.undone_at
                or not entry.identity):
            continue
        if (entry.destination in candidates and
                entry.identity == seen[entry.destination]["fingerprint"]):
            completed.add(entry.destination)
        if (entry.original in candidates and entry.source_identity
                and entry.source_identity == seen[entry.original]["fingerprint"]
                and describe_path(Path(entry.destination)) == entry.identity):
            completed.add(entry.original)
    return completed


def _watch_in_place(op: dict, action: RenameAction, relative: bool) -> bool:
    original = Path(op["original"]).resolve()
    destination = planner.effective_destination(original, Path(op["new_path"]), action)
    if destination == original:
        return True
    if not relative:
        return False
    # Blank destinations render from the current parent (one level higher
    # for episodes). Never append a complete layout already present there.
    base = Path(op["render_base"])
    if not destination.is_relative_to(base):
        return False
    parts = destination.relative_to(base).parts
    return bool(parts) and original.parts[-len(parts):] == parts


async def _watch_one(w: dict) -> list:
    """Return this poll's file outcomes independently of the activity ring."""
    outcomes = []
    await _watch_cycle(w, outcomes)
    return outcomes


async def _watch_cycle(w: dict, outcomes: list) -> None:
    folder = w["folder"]

    def report(reason, status="error"):
        outcomes.append({"path": folder, "status": status, "reason": reason})
        _watch_log_add(w, reason)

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
            report(f"skipped — {exc}")
            return
    key = rule_key(w)
    st = _watch_state.setdefault(
        key, {"seen": {}, "done": {}, "retry": {}, "nfo": {}})

    # Cheap first: which files are there, and which version of each. Only
    # the ones that are ready — settled, and not already decided — are then
    # detected, which is where names are parsed and audio tags are read.
    try:
        surveyed = await asyncio.to_thread(
            _watch_survey_sync, folder, w["recursive"], w["include_extras"],
            (w.get("output_dir") or "").strip(), st)
    except WatchFolderUnreadable as exc:
        report(f"{exc} — skipped")
        return
    st["poll"] = st.get("poll", 0) + 1

    def finish(path, status, reason):
        waiting = st["retry"].pop(path, None)
        st["done"][path] = st["seen"].get(path, {}).get("fingerprint")
        outcomes.append({"path": path, "status": status, "reason": reason,
                         "attempts": (waiting or {}).get("attempts", 0) + 1,
                         "poll": st["poll"], "next_poll": None})

    ready = _watch_ready(st, surveyed, _watch_settle_polls())
    if not ready:
        return
    completed = await asyncio.to_thread(_watch_completed_versions, key, ready, st["seen"])
    for path in completed:
        st["done"][path] = st["seen"][path]["fingerprint"]
    ready = [pair for pair in ready if pair[1] not in completed]
    if not ready:
        return
    if len(ready) > MAX_BATCH_FILES:
        report(str(ScanTooLarge()))
        return
    detected, sidecars = await asyncio.to_thread(_watch_detect_sync, ready)
    st["nfo"].update(sidecars)
    files = []
    for (_walked, path), entry in zip(ready, detected):
        if entry.get("nfo_identity") is not None:
            # Decided against the file AND the sidecar that was just read.
            st["seen"][path]["fingerprint"] = {
                **st["seen"][path]["fingerprint"], "nfo": entry["nfo_identity"]}
        if w["media_types"] and entry.get("media_type") not in w["media_types"]:
            # A type this rule ignores: settled for this version of the file,
            # so it is not detected again until it changes.
            st["done"][path] = st["seen"][path]["fingerprint"]
            continue
        files.append(entry)
    if not files:
        return
    ready = files

    try:
        req = await asyncio.to_thread(
            MatchRequest,
            files=ready, datasource=w["datasource"], template=w["template"],
            output_dir=w.get("output_dir") or None,
            # The rule judges its own operations, for the action it uses.
            skip_conflicts=True,
        )
    except Exception as exc:   # e.g. destination vanished since save
        report(f"rule invalid right now: {_sanitize_error(exc)}")
        return
    data = await _match_files_impl(req, progress={})
    if _watch_state.get(key) is not st:
        return  # Rule edited while the provider was answering.

    # An ambiguous title used to abort the whole match, so this skipped the
    # entire cycle for one show. Now only that title's files are held — they
    # arrive unmatched in `results` and the loop below leaves them in place —
    # and every other group's answer is used.
    for selection in (data.get("selections") or []):
        outcomes.append({"status": "ambiguous", "selection": selection})
        gname = selection.get("group_name") or "?"
        _watch_log_add(w, (
            f"skipped '{gname}' ({len(selection.get('group_files') or [])} file(s)) "
            f"— ambiguous ({len(selection.get('candidates') or [])} candidates); "
            f"pick it once in the app and it will be remembered"))

    threshold, _review = _watch_floor(w)
    floor_note = _watch_floor_note(w)

    ops, holds = [], []
    unanswered = 0
    for r in data.get("results", []):
        rp = str(Path(r["original"]).resolve())
        seen_fingerprint = (st["seen"].get(rp) or {}).get("fingerprint")
        if _is_temporary_miss(r):
            unanswered += _watch_retry(st, rp, seen_fingerprint, w,
                                       r.get("reason") or "lookup failed", outcomes,
                                       r.get("retry_after") or 0)
        elif decision.eligible(r, threshold):
            ops.append({"original": r["original"], "new_path": r["new_path"],
                        "metadata": r.get("metadata"),
                        "watch_rule": "v1:" + key,
                        "naming": r.get("naming"),
                        "render_base": (r.get("naming") or {}).get("base") or _plan_base(
                            Path(r["original"]), None, bool((r.get("metadata") or {}).get("show"))),
                        "confirmed_match": True,
                        "is_subtitle": bool(r.get("is_subtitle")),
                        # Same audit trail an interactive rename writes — a
                        # watch-folder run is exactly where "why did this move?"
                        # gets asked, because nobody was watching.
                        "confidence": r.get("score"),
                        "datasource": (r.get("metadata") or {}).get("datasource"),
                        "template": (r.get("naming") or {}).get("template") or w["template"]})
        else:
            # Decided for THIS version of the file: don't re-spam providers for
            # it every cycle, but reconsider it if it is replaced.
            if decision.eligible(r, 0):
                reason = f"confidence {r.get('score', 0):.2f} < minimum {threshold:.2f}{floor_note}"
            else:
                reason = decision.reason_for(r, threshold) or "manual review required"
            holds.append(reason)
            finish(rp, "held", reason)
    held = len(holds)
    hold_summary = "; ".join(dict.fromkeys(holds))[:500]
    if unanswered:
        _watch_log_add(w, f"{unanswered} file(s) could not be looked up — will retry")

    # The lookup took time. A file replaced or still being written meanwhile
    # is not the file that was looked up: it is left alone, not marked as
    # decided, and settles again as the new version it is.
    changed = await asyncio.to_thread(
        _watch_changed_sync, st, [op["original"] for op in ops])
    if changed:
        ops = [op for op in ops if op["original"] not in changed]
        _watch_log_add(w, f"{len(changed)} file(s) changed while being looked up "
                               f"— left for the next poll")

    # A file already sitting where this rule would put it is not work — this is
    # what stops a rule from re-organizing its own output when the destination
    # is inside the watched tree and has no folder of its own to exclude.
    action = RenameAction(w["action"])
    organized = [op for op in ops
                 if _watch_in_place(op, action, not w.get("output_dir"))]
    for op in organized:
        rp = str(Path(op["original"]).resolve())
        finish(rp, "unchanged", "already organized")
    if organized:
        contested = {op["original"] for op in organized}
        ops = [op for op in ops if op["original"] not in contested]
        _watch_log_add(w, f"{len(organized)} file(s) already organized")

    if not ops:
        if held:
            _watch_log_add(w, f"nothing safe to organize ({held} file(s) left in place; "
                               f"{hold_summary})")
        return

    # Files that would land on one destination are left where they are for a
    # person to decide — the worker refuses a self-colliding plan outright,
    # and one stray duplicate must not cost the rest of the folder its run.
    duplicates = planner.duplicate_destinations(ops, action)
    if duplicates:
        contested = {path for c in duplicates for path in c["files"]}
        for path in sorted(contested):
            finish(str(Path(path).resolve()), "held", "duplicate destination")
        ops = [op for op in ops if op["original"] not in contested]
        _watch_log_add(w, f"left {len(contested)} file(s) in place: "
                               f"they would rename to the same destination")
        if not ops:
            return

    # A copy or link can outlive its history entry. Never submit a second
    # operation against an occupied name. Keep ordinary collision backoff
    # because we cannot prove ownership once the entry has expired.
    if action in (RenameAction.COPY, RenameAction.REFLINK, RenameAction.HARDLINK,
                  RenameAction.SYMLINK):
        occupied = await asyncio.to_thread(
            lambda: [op for op in ops if describe_path(Path(op["new_path"])) is not None])
        if occupied:
            for op in occupied:
                path = str(Path(op["original"]).resolve())
                _watch_retry(st, path, st["seen"].get(path, {}).get("fingerprint"),
                             w, "destination occupied", outcomes)
            _watch_log_add(w, f"left {len(occupied)} file(s) in place: destination occupied")
            blocked = {op["original"] for op in occupied}
            ops = [op for op in ops if op["original"] not in blocked]
            if not ops:
                return

    batch_id = str(uuid.uuid4())
    # A watch run is a rename like any other: it takes the same claim, so it
    # can neither start underneath an interactive batch nor have one start
    # underneath it. Losing the claim means skipping this cycle — the files
    # are still there a minute later.
    watch_progress = {"current": 0, "total": len(ops), "file": "",
                      "cancel_requested": False}
    if _watch_state.get(key) is not st:
        return
    try:
        with jobs.claimed("rename", watch_progress):
            results, _ = await asyncio.to_thread(
                _rename_sync, ops, action, batch_id,
                watch_progress,
                Path(folder),   # protect the watched root from the empty-dir prune
                store=history)
    except HistoryCommitError as exc:
        report(str(exc))
        return
    except Busy as exc:
        report(f"skipped this cycle: {exc}")
        return
    await asyncio.to_thread(_remember_renamed, ops, results, action)
    if w.get("write_sidecars"):
        for err in await _write_batch_sidecars(ops, results):
            report(f"sidecar: {err}", "sidecar")
    retrying = False
    for r in results:
        rp = str(Path(r["original"]).resolve())
        fingerprint = (st["seen"].get(rp) or {}).get("fingerprint")
        if r.get("retained_path"):
            # Repeating a completed copy would accumulate more hidden files.
            _watch_log_add(w, f"{r['original']}: {r['error']}")
            finish(rp, "retained", r["error"])
        elif r["success"]:
            finish(rp, "partial" if r.get("partial") else "organized",
                   r.get("partial") or "organized")
        else:
            # NOT done: a destination that was missing, full or busy is a
            # reason to try again later, not to ignore the file until restart.
            retrying |= _watch_retry(st, rp, fingerprint, w,
                                     r.get("error") or "failed", outcomes)
    counts = operation_counts(results)
    succ = counts["success"]
    msg = f"organized {succ} of {len(ops)} file(s) ({w['action']})"
    for r in results:
        if r.get("partial"):
            _watch_log_add(w, r["partial"])
    if held:
        msg += f", {held} left in place ({hold_summary})"
    if counts["partial"]:
        msg += f", {counts['partial']} incomplete"
    if counts["failed"]:
        first_err = next((r["error"] for r in results if not r["success"]), "")
        msg += f" — first failure: {first_err}"
        if retrying:
            msg += " (will retry)"
    _watch_log_add(w, msg)


# Runtime pause, deliberately NOT persisted: the tray's "Pause watching" is a
# temporary "not right now", and flipping every saved rule's `enabled` would
# rewrite the user's configuration to express it — a state they would find
# still applied after a restart, with no memory of having chosen it.
_watch_paused = False


def _active_watches(rules: list) -> list:
    enabled = enabled_rules(rules)
    active = {rule_key(w) for w in enabled}
    for records in (_watch_state, _watch_status):
        for obsolete in records.keys() - active:
            del records[obsolete]
    return enabled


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
            for w in _active_watches(load_watches()):
                try:
                    await _watch_one(w)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:   # one broken watch never kills the loop
                    _watch_log_add(w,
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
        "watches": [{**w, "rule_id": rule_key(w)} for w in load_watches()],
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
                if w.get(key) is not None and not isinstance(w[key], str):
                    raise HTTPException(status_code=400, detail=f"Invalid {label.lower()}")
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
    _active_watches(saved)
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


async def _store_write(write, *args):
    try:
        return await asyncio.to_thread(write, *args)
    except Busy as exc:
        raise HTTPException(status_code=503, detail=f"{exc} Retry shortly.",
                            headers={"Retry-After": "1"}) from exc


@app.get("/api/prefs")
async def get_prefs():
    """Shared UI preferences. Holds no secrets; the destination is a path the
    same class as the ones /api/watches and /api/history already return."""
    return await asyncio.to_thread(load_prefs)


@app.put("/api/prefs")
async def put_prefs(req: PrefsRequest):
    try:
        return await _store_write(save_prefs, req.model_dump(exclude_none=True))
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
                "release_track_id": track.release_track_id,
                "length_ms": track.length_ms,
                "artist": track.artist or release.artist,
            })
    return rows


def _track_key(disc, position) -> tuple:
    return (int(disc or 1), int(position or 0))


# How far a file's length may be from the track's before it is another
# recording: encoder padding and lead-out differ by a second or two, a live
# take or a radio edit by far more.
TRACK_DURATION_TOLERANCE_MS = 7000
# Below this, two artist names are different people. Loose on purpose: a
# file tagged "Radiohead feat. X" is still Radiohead's track.
TRACK_ARTIST_AGREEMENT = 0.6

BASIS_RECORDING = "recording id"
BASIS_POSITION = "tagged position"
BASIS_ORDER = "file order"


def _tagged_number(entry: dict, tags: dict) -> Optional[int]:
    number = tags.get("track") or entry.get("track")
    return number if isinstance(number, int) and number > 0 else None


def _by_position(entry: dict, tags: dict, tracks: list) -> tuple:
    """(track, why not) from the file's disc and track numbers.

    A disc that is not stated is not assumed to be disc 1: on a release with
    several discs, "track 2" names one track per disc. The title may still
    say which — and if it does not, nothing here does.
    """
    number = _tagged_number(entry, tags)
    if number is None:
        return None, ""
    disc = tags.get("disc")
    candidates = [row for row in tracks
                  if row["position"] == number and (not disc or row["disc"] == disc)]
    if len(candidates) <= 1:
        return (candidates[0] if candidates else None), ""
    title = _file_title(entry, tags)
    named = [row for row in candidates
             if title and name_similarity(title, row["title"]) >= TRACK_TITLE_CONFIDENT]
    if len(named) == 1:
        return named[0], ""
    return None, f"no disc number, and track {number} is on {len(candidates)} discs"


def _by_recording(tags: dict, entry: dict, tracks: list) -> tuple:
    """(track, why not) from the recording id in the file's tags.

    The id is an identity; a position is where someone put the file. One
    recording can sit on a release more than once — on both discs, or as an
    album and a bonus version — and then only the position can say which.
    """
    recording = tags.get("musicbrainz_recording_id")
    same = [row for row in tracks if recording and
            (row["recording_id"] or "").lower() == str(recording).lower()]
    release_track = tags.get(audio_tags.RELEASE_TRACK_ID)
    if release_track:
        exact = [row for row in (same or tracks)
                 if (row.get("release_track_id") or "").lower() == str(release_track).lower()]
        if len(exact) == 1:
            return exact[0], ""
    if len(same) <= 1:
        return (same[0] if same else None), ""
    placed, _why = _by_position(entry, tags, same)
    if placed is not None:
        return placed, ""
    # One of these, and nothing says which. The first is offered — never a
    # track that is some other recording — and the doubt is stated.
    return same[0], f"this recording is on the release {len(same)} times"


def _file_title(entry: dict, tags: dict) -> str:
    return (tags.get("title") or entry.get("title") or "").strip()


def _artists_differ(first: str, second: str) -> bool:
    one, other = normalize(first), normalize(second)
    if not one or not other or one in other or other in one:
        return False
    return name_similarity(first, second) < TRACK_ARTIST_AGREEMENT


def _track_conflicts(tags: dict, track: dict) -> list:
    """What the file says about itself that this track contradicts. Each is
    a strong signal: an id, a tagged title, the track's own artist, the
    length. Anything the file does not state is neutral — a missing length
    is not evidence either way."""
    conflicts = []
    recording = tags.get("musicbrainz_recording_id")
    if recording and str(recording).lower() != (track["recording_id"] or "").lower():
        conflicts.append("its recording id is another recording")
    release_track = tags.get(audio_tags.RELEASE_TRACK_ID)
    if (release_track and track.get("release_track_id")
            and str(release_track).lower() != track["release_track_id"].lower()):
        conflicts.append("its release track id names another track")
    title = tags.get("title")
    if (title and track["title"]
            and name_similarity(title, track["title"]) < TRACK_TITLE_MINIMUM):
        conflicts.append(f"it is tagged \u201c{title}\u201d")
    # The TRACK's artist, which on a compilation is not the release's.
    artist = tags.get("artist")
    if artist and track.get("artist") and _artists_differ(artist, track["artist"]):
        conflicts.append(f"it is by {artist}, the track by {track['artist']}")
    length, expected = tags.get("duration_ms"), track.get("length_ms")
    if length and expected and abs(length - expected) > TRACK_DURATION_TOLERANCE_MS:
        conflicts.append(f"it runs {round(length / 1000)}s, the track {round(expected / 1000)}s")
    return conflicts


def _placed(entry: dict, tags: dict, tracks: list, order: int) -> dict:
    """Where one file goes on the release, on what basis, and what is
    uncertain about it."""
    track, unresolved = _by_recording(tags, entry, tracks)
    basis, confident = BASIS_RECORDING, not unresolved
    if track and not tags.get(audio_tags.RECORDING_ID):
        basis = "release track id"
    if track is None:
        track, unresolved = _by_position(entry, tags, tracks)
        basis, confident = BASIS_POSITION, True
    if track is None:
        track, score = _best_title_match(entry, tracks)
        basis = f"title match ({round(score * 100)}%)"
        confident = score >= TRACK_TITLE_CONFIDENT
    if track is None and order < len(tracks):
        track, basis, confident = tracks[order], BASIS_ORDER, False
    if track is None:
        return {"track": None, "basis": "", "uncertain": "", "conflicts": []}
    # What could not be settled on the way here, and the guess that was made
    # instead. A confident placement has neither.
    guessed = basis if basis != BASIS_RECORDING else ""
    doubts = [] if confident else [text for text in (unresolved, guessed) if text]
    return {"track": track, "basis": basis, "uncertain": " · ".join(doubts),
            "conflicts": _track_conflicts(tags, track)}


def _map_files_to_tracks(files: list[dict], release: MBRelease) -> list[dict]:
    """Which file is which track, how that was decided, and what about it a
    person should look at first.

    Evidence, strongest first:

      1. the recording id in the file's tags — an identity;
      2. its disc and track tags — a position, taken only when it names one
         track (an unstated disc is not disc 1);
      3. its title against the track titles — one clear winner only;
      4. its order within the batch — a guess, and marked as one.

    A position used to be accepted without looking further, so tags copied
    from the wrong file renamed it as the wrong track. The chosen track is
    now checked against everything else the file states — id, tagged title,
    track artist, length — and a disagreement is reported. Then every track
    more than one file was placed on is reported on ALL of those files: the
    first to claim it is no more likely to be right than the last.

    Each row carries `reason_codes` for the common decision field. The UI
    does not auto-apply any of them: renaming the wrong track of a 27-track
    box set is not recoverable by looking at the result.
    """
    tracks = _release_tracks(release)
    ordered = sorted(files, key=lambda f: _natural_key(Path(f.get("path") or "")))
    placed = [_placed(entry, entry.get("tags") or {}, tracks, order)
              for order, entry in enumerate(ordered)]

    claims: dict[tuple, int] = {}
    for row in placed:
        if row["track"]:
            key = _track_key(row["track"]["disc"], row["track"]["position"])
            claims[key] = claims.get(key, 0) + 1

    mapped = []
    for entry, row in zip(ordered, placed):
        track = row["track"]
        claimants = claims[_track_key(track["disc"], track["position"])] if track else 0
        codes, reasons = [], []
        if row["conflicts"]:
            codes.append(decision.TRACK_CONFLICT)
            reasons.append("conflict: " + "; ".join(row["conflicts"]))
        if claimants > 1:
            codes.append(decision.TRACK_CLAIMED_TWICE)
            reasons.append(f"{claimants} files claim this track")
        if row["uncertain"]:
            reasons.append(row["uncertain"])
        mapped.append({
            "path": entry.get("path"),
            "filename": entry.get("filename") or Path(entry.get("path") or "").name,
            "track": track,
            "reason": " · ".join(reasons) or row["basis"],
            "reason_codes": codes,
            "needs_review": track is None or bool(reasons),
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


# ── Whole albums, matched together — CS-023 ──────────────────────────────
# A recording search per file cost a 12-track album 12 throttled requests,
# and each track took whichever release its own search listed first: one
# album, several editions. An album is one question, so it is asked once.

MIN_ALBUM_FILES = 2             # fewer is a track, not an album
ALBUM_TITLE_AGREEMENT = 0.85
MBID_PATTERN = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)
DISC_FOLDER = re.compile(r"^(cd|disc|disk)[ ._-]*\d+$", re.IGNORECASE)
MAX_OFFERED_EDITIONS = 10


def _album_folder(path: str) -> str:
    """The folder an album lives in: a "CD 2" folder is part of its album."""
    folder = Path(path).parent
    return str(folder.parent if DISC_FOLDER.match(folder.name) else folder)


def _album_key(f: dict) -> Optional[tuple]:
    """What makes two files the same album, or None for a file that names
    none. A release id in the tags is the edition itself. Otherwise folder,
    album and album artist together: two "Greatest Hits" in two folders, or
    by two album artists, are two albums."""
    tags = f.get("tags") or {}
    release_id = tags.get("musicbrainz_album_id")
    if isinstance(release_id, str) and MBID_PATTERN.match(release_id):
        return ("release", release_id.lower())
    album = tags.get("album") or f.get("album")
    if not album:
        return None
    return ("album", _album_folder(f["path"]), normalize(album),
            normalize(tags.get("album_artist") or ""))


def _album_groups(files: list, minimum: int = MIN_ALBUM_FILES) -> list:
    """The albums among these files, as {"release_id", "album", "artist",
    "files"}. Files that belong to no group of at least MIN_ALBUM_FILES are
    left for the per-file lookup."""
    grouped: dict = {}
    for f in files:
        key = _album_key(f)
        if key is not None:
            grouped.setdefault(key, []).append(f)
    albums = []
    for key, members in grouped.items():
        if len(members) < minimum:
            continue
        tags = [member.get("tags") or {} for member in members]
        credited = {tag.get("album_artist") for tag in tags if tag.get("album_artist")}
        performers = {tag.get("artist") or member.get("artist")
                      for tag, member in zip(tags, members)}
        # One name everyone agrees on, or none: a compilation has no single
        # artist to search by.
        artist = (credited.pop() if len(credited) == 1
                  else performers.pop() if len(performers) == 1 and not credited else None)
        albums.append({
            "release_id": key[1] if key[0] == "release" else None,
            "album": tags[0].get("album") or members[0].get("album") or "",
            "artist": artist, "files": members})
    return albums


class ReleaseMembersRequest(BaseModel):
    path: str = PydanticField(min_length=1)
    files: list[dict] = PydanticField(min_length=1, max_length=MAX_BATCH_FILES)


@app.post("/api/music/release/members")
def release_members(req: ReleaseMembersRequest):
    """Resolve manual chooser membership using the automatic matcher's key."""
    files = [f for f in req.files if f.get("media_type") == "music"]
    for f in files:
        tags = f.get("tags") or {}
        if (not isinstance(f.get("path"), str) or not isinstance(tags, dict)
                or any(value is not None and not isinstance(value, str) for value in
                       (f.get("album"), f.get("artist"), tags.get("album"),
                        tags.get("artist"), tags.get("album_artist")))):
            raise HTTPException(status_code=422, detail="Invalid album details")
    target = next((f for f in files if f["path"] == req.path), None)
    if target is None:
        raise HTTPException(status_code=422, detail="Choose a music file in the review")
    for album in _album_groups(files, minimum=1):
        paths = [member["path"] for member in album["files"]]
        if req.path in paths:
            return {"files": paths, "album": album["album"], "artist": album["artist"]}
    return {"files": [req.path], "album": "", "artist": target.get("artist")}


def _expected_tracks(album: dict) -> int:
    """How many tracks the edition should have: what the files' own "n of
    total" tags add up to across discs, else how many files there are."""
    totals = {}
    for member in album["files"]:
        tags = member.get("tags") or {}
        if tags.get("track_total"):
            totals[tags.get("disc") or 1] = tags["track_total"]
    return sum(totals.values()) or len(album["files"])


def _is_plausible_edition(release: MBRelease, album: dict) -> bool:
    if name_similarity(album["album"], release.title) < ALBUM_TITLE_AGREEMENT:
        return False
    if album["artist"] and release.artist and _artists_differ(album["artist"], release.artist):
        return False
    return release.track_count >= len(album["files"])


async def _album_release(album: dict) -> tuple:
    """(the edition these files are, the editions that compete for it).

    One lookup when the files name the release; otherwise one search and one
    detail fetch — for the edition whose track count is what the files say,
    or for the only plausible one. Several plausible editions of different
    sizes, and nothing to choose by, is a question for a person: none is
    fetched.
    """
    if album["release_id"]:
        release_id = album["release_id"]
        return await cached(("musicbrainz", "release", release_id),
                            lambda: mb.get_release(release_id)), []
    found = await cached(
        ("musicbrainz", "releases", album["artist"], album["album"], MAX_RELEASE_RESULTS),
        lambda: mb.search_releases(album["artist"], album["album"], MAX_RELEASE_RESULTS))
    plausible = [release for release in found if _is_plausible_edition(release, album)]
    expected = _expected_tracks(album)
    sized = [release for release in plausible if release.track_count == expected]
    chosen = sized[0] if sized else (plausible[0] if len(plausible) == 1 else None)
    if chosen is None:
        return None, plausible
    return await cached(("musicbrainz", "release", chosen.id),
                        lambda: mb.get_release(chosen.id)), []


def _album_is_verified(mapping: list) -> bool:
    """Does every file have a track on this edition that nothing it says
    about itself contradicts? One that does not means these files are not
    (all) this edition, and each is better asked about on its own."""
    return all(row["track"] is not None and decision.TRACK_CONFLICT not in row["reason_codes"]
               for row in mapping)


def _edition_choice(album: dict, competing: list) -> dict:
    return {"album": album["album"], "artist": album["artist"],
            "files": [member["path"] for member in album["files"]],
            "editions": [_release_summary(release)
                         for release in competing[:MAX_OFFERED_EDITIONS]]}


def _release_rows(mapping: list, release: MBRelease, template: str,
                  out_base: Optional[Path], score: float) -> list:
    """Match rows, in /api/match's shape, for files mapped onto one edition
    (see _map_files_to_tracks). Used when a person chooses a release and
    when a whole album is matched together."""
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
                "reason_codes": [decision.NO_DESTINATION],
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
            # How sure the EDITION is: 1.0 when a person chose it or the
            # files name it by id. Whether each FILE could be placed on it is
            # a separate matter, which is what needs_review says.
            "score": score,
            "matched": True,
            "needs_review": row["needs_review"],
            "reason": row["reason"] if row["needs_review"] else None,
            "reason_codes": row["reason_codes"],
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
                "release_track_id": track["release_track_id"],
                "release_id": release.id,
                "release_group_id": release.release_group_id,
                "datasource": "musicbrainz",
            },
        })
    return results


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
    files = await asyncio.to_thread(lambda: [_refresh_mp3_ids(f) for f in req.files])
    mapping = _map_files_to_tracks(files, release)
    results = _release_rows(mapping, release, template, out_base, 1.0)

    _apply_decisions(results)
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
            candidates = await retry.within_limit("acoustid", lambda: acoustid.lookup(value, duration))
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
            result = await asyncio.to_thread(library_inventory.observe, root, files,
                                             cancelled)
            if not files and result["complete"]:
                result["note"] = (f"{root} is empty. If it is a mountpoint, the "
                                  "volume may not be mounted.")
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
async def find_duplicates(req: DuplicateRequest, request_id: RequestId = None):
    """Groups of byte-identical files among these. Changes nothing."""
    with _claim("duplicates", duplicate_progress, request_id) as job:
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
                    "bytes_read": None,
                    "reclaimable": 0}
        finally:
            duplicate_progress.update(active=False, cancel_requested=False)
        return {"cancelled": False, **result, "job_id": job.id}


@app.get("/api/duplicates-progress")
async def get_duplicate_progress():
    # Hashing reports final byte counts only.
    view = jobs.snapshot(duplicate_progress)
    return {**view, "done": None, "bytes_read": None}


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
            "Install FFmpeg separately to enable media inspection."))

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
    return {"profiles": [_profile_payload(p) for p in await asyncio.to_thread(org_profiles.load_profiles)],
            "review_confidence": review}


@app.post("/api/profiles")
async def post_profile(req: ProfileRequest):
    """Add or replace a profile by name."""
    try:
        profile = await _store_write(org_profiles.save_profile,
                                          req.model_dump(exclude_none=True))
    except org_profiles.ProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OSError as exc:
        raise HTTPException(status_code=500,
                            detail=f"Could not save the profile: {exc.strerror or exc}")
    return _profile_payload(profile)


@app.delete("/api/profiles/{name}")
async def remove_profile(name: str):
    try:
        deleted = await _store_write(org_profiles.delete_profile, name)
    except org_profiles.ProfileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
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
    generation = provider_cache.generation
    details = await _fetch_picked_show("tmdb", show_id)
    warnings = {}
    imdb_id = await _show_imdb_id(show_id, details, generation, warnings=warnings)
    air = details.get("first_air_date") or ""
    record = _compare_record(
        source="tmdb", kind="tv", identifier=details.get("id", show_id),
        title=details.get("name"), original_title=details.get("original_name"),
        year=int(air[:4]) if len(air) >= 4 and air[:4].isdigit() else None,
        overview=_short_overview(details.get("overview")), status=details.get("status"),
        genres=[g.get("name") for g in details.get("genres") or [] if g.get("name")],
        seasons=details.get("number_of_seasons"),
        episodes=details.get("number_of_episodes"),
        imdb_id=imdb_id,
        poster=(f"https://image.tmdb.org/t/p/w154{details.get('poster_path')}"
                if details.get("poster_path") else None),
        endpoint=f"/tv/{show_id}")
    return {**record, **warnings}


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
    if not _identity_matches(recorded, now):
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
    expired = set()
    for index, entry in enumerate(files):
        state, _ = _session_row_state(entry)
        entry["state"] = state
        row = matches[index] or {}
        choice = corrections.clean(entry.get("correction"))
        if ("correction" in entry or row.get("corrected")) and (
                state != "ok" or not choice or entry.get("size") != choice["size"]
                or not corrections.made_for(choice, Path(entry["path"]))):
            expired.add(entry["path"])
            entry.pop("correction", None)
            row.pop("corrected", None)
            if state == "ok":
                held += 1
                row.update(stale=True, plan_error="Episode choice expired. Rescan and choose the episode again.")
                matches[index] = row
                continue
        # V1 did not always carry subtitle markers. Never infer a user
        # choice (a pin or suffix request) from the displayed filename.
        if row and is_subtitle_file(Path(entry["path"])):
            row["is_subtitle"] = True
        if state == "ok":
            files[index] = _refresh_mp3_ids(entry)
            if (files[index] is not entry and row.get("matched") and not row.get("manual")
                    and files[index]["tags"].get(audio_tags.RECORDING_ID)
                    != entry["tags"].get(audio_tags.RECORDING_ID)):
                held += 1
                row.update(stale=True, plan_error="Match again to verify the MP3 recording ID.")
                continue
        if state == "ok" and row.get("matched") and _unverified_position(
                entry, row.get("metadata") or {}):
            held += 1
            row.update(stale=True, plan_error="Match again to verify the episode position.")
            continue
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

    held += _hold_expired_companions(matches, expired)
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
    withdrawn = (await asyncio.to_thread(load_aliases)).get(key)
    try:
        removed = await _store_write(forget_alias, key)
    except OSError as exc:
        raise HTTPException(status_code=409, detail="Cannot update aliases. Check the saved store.") from exc
    # A watch rule may have held this title's files as "ambiguous"; let the
    # next cycle re-evaluate them under the new (absent) answer.
    if removed:
        _watch_state.clear()
    # The files renamed on the strength of that answer are asked again too.
    if removed and withdrawn and match_store.enabled():
        await asyncio.to_thread(match_store.forget_record, withdrawn["datasource"], withdrawn["id"])
    return {"removed": removed}


# ── Remembered file matches: what is kept, and how to drop it — CS-021 ───

class ForgetMatchesRequest(BaseModel):
    paths: list[str] = PydanticField(min_length=1, max_length=MAX_BATCH_FILES)


def _forget_files(paths: list) -> int:
    """Forget these files wherever their entries are stored. Blocking."""
    real = [Path(path).expanduser().resolve() for path in paths]
    identities = [match_store.identity_of(path, describe_path(path)) for path in real]
    return match_store.forget_paths((str(path) for path in real), identities)


@app.get("/api/match-store")
async def match_store_status():
    """Whether confirmed matches are remembered, and how many are."""
    return {"enabled": match_store.enabled(),
            "entries": await asyncio.to_thread(match_store.count),
            "max_entries": match_store.MAX_ENTRIES,
            "max_age_days": match_store.MAX_AGE_DAYS}


@app.post("/api/match-store/forget")
async def forget_matches(req: ForgetMatchesRequest):
    """Forget what these files were confirmed as. The files are not touched."""
    return {"removed": await asyncio.to_thread(_forget_files, req.paths)}


@app.post("/api/match-store/clear")
async def clear_matches():
    """Forget every remembered file match. Settings, titles and the files
    themselves are untouched."""
    return {"removed": await asyncio.to_thread(match_store.clear)}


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
        order = await _store_write(episode_orders.save_order, req.datasource, req.show_id, req.name,
                                          rows, provenance, req.activate)
    except OSError as exc:
        raise HTTPException(status_code=409, detail="Cannot update episode orders. Check the saved store.") from exc
    except episode_orders.OrderError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # A watch rule may have renamed this show under the previous answer.
    _watch_state.clear()
    return {"name": req.name, **order}


@app.post("/api/episode-orders/activate")
async def activate_episode_order(req: EpisodeOrderSelection):
    """Choose the order this show renames by, or aired order with no name."""
    try:
        activated = await _store_write(episode_orders.activate, req.datasource, req.show_id, req.name)
    except OSError as exc:
        raise HTTPException(status_code=409, detail="Cannot update episode orders. Check the saved store.") from exc
    except episode_orders.OrderError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not activated:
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
    try:
        removed = await _store_write(episode_orders.forget, req.datasource, req.show_id, req.name)
    except OSError as exc:
        raise HTTPException(status_code=409, detail="Cannot update episode orders. Check the saved store.") from exc
    except episode_orders.OrderError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if removed:
        _watch_state.clear()
    return {"removed": removed, **episode_orders.for_show(req.datasource, req.show_id)}


# ── The episodes of one show, for choosing among — CS-020 ────────────────

MAX_LISTED_EPISODES = 5000


async def _listed_episodes(datasource: str, show_id: str) -> tuple:
    """(show name, episodes, seasons that could not be loaded) for a show
    named by id, through the same cache entries a match reads."""
    details = await _fetch_picked_show(datasource, show_id)
    if datasource == "tvmaze":
        listed = await cached(("tvmaze", "episodes", show_id),
                              lambda: with_retry(lambda: tvmaze.get_episodes(show_id)))
        episodes = [{"season": e.season, "episode": e.episode, "title": e.title,
                     "air_date": e.air_date} for e in listed]
        return details.name, episodes, []
    episodes, failed = await _fetch_seasons(show_id, details.get("seasons") or [])
    return details.get("name") or "", episodes, sorted(failed)


@app.get("/api/episodes")
async def list_episodes(datasource: str = Query(..., max_length=32),
                        show_id: str = Query(..., min_length=1,
                                             max_length=corrections.MAX_SHOW_ID_LENGTH)):
    """Every episode of one show, for the per-file episode picker. Reads
    only."""
    if datasource not in corrections.PROVIDERS or (datasource == "tmdb" and not show_id.isdigit()):
        raise HTTPException(status_code=400, detail="Name a TMDb or TVmaze show by its id.")
    try:
        name, episodes, failed = await _listed_episodes(datasource, show_id)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"{datasource.upper()} could not list this show's episodes "
                   f"({_sanitize_error(exc)}).")
    listed = sorted(
        ({"season": e["season"], "episode": e["episode"], "title": e.get("title") or "",
          "air_date": e.get("air_date") or ""} for e in episodes
         if isinstance(e.get("season"), int) and isinstance(e.get("episode"), int)),
        key=lambda e: (e["season"], e["episode"]))
    return {"show": name, "episodes": listed[:MAX_LISTED_EPISODES],
            "failed_seasons": failed,
            "not_shown": max(0, len(listed) - MAX_LISTED_EPISODES)}


# ── Orders the provider publishes — CS-019 ───────────────────────────────
# TMDb keeps DVD, absolute, digital and other orders as "episode groups".
# They are asked for when someone opens the order dialog, never by a match:
# aired order, or the order already active, stays in effect until a person
# chooses otherwise. An imported group is stored as an ordinary order, so
# everything that reads one — the matcher, the CLI, watch rules, history —
# is unchanged.

MAX_PROVIDER_ORDERS = 12        # groups previewed for one show
MAX_PREVIEW_FILES = 5000
ORDER_PREVIEW_SAMPLES = 8
ORDER_PREVIEW_GAPS = 20
ORDER_PREVIEW_NAME_LENGTH = 255
GROUP_ID_PATTERN = r"^[A-Za-z0-9]{1,64}$"
NO_PROVIDER_ORDERS = {
    "tvmaze": "TVmaze does not publish alternate orders. A CSV can still be imported below.",
}


def _order_stamp(active_order: Optional[dict]) -> Optional[dict]:
    """Which order produced a name: what a result and its history record."""
    if not active_order:
        return None
    stamp = {"name": active_order["name"], "version": active_order["version"]}
    if active_order.get("group_id"):
        stamp["group_id"] = active_order["group_id"]
    return stamp


class ProviderOrdersRequest(BaseModel):
    datasource: str = PydanticField(min_length=1, max_length=32)
    show_id: str = PydanticField(min_length=1, max_length=64)
    # The show's files in the review, as the scan described them: what each
    # order would do is shown against these.
    files: list[dict] = PydanticField(default_factory=list, max_length=MAX_PREVIEW_FILES)


class ProviderOrderSave(BaseModel):
    datasource: str = PydanticField(min_length=1, max_length=32)
    show_id: str = PydanticField(min_length=1, max_length=64)
    group_id: str = PydanticField(pattern=GROUP_ID_PATTERN)
    activate: bool = True


def _provider_orders_unavailable(datasource: str, show_id: str) -> Optional[str]:
    """Why this show's provider has no orders to offer, or None when it may."""
    if datasource in NO_PROVIDER_ORDERS:
        return NO_PROVIDER_ORDERS[datasource]
    if datasource != "tmdb" or not show_id.isdigit():
        return "This provider does not publish alternate orders. A CSV can still be imported below."
    if not tmdb.enabled:
        return "TMDb needs an API key to list a show's orders. A CSV can still be imported below."
    return None


def _whole_number(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _source_label(season: Optional[int], episode: Optional[int], absolute: Optional[int]) -> str:
    if season is not None and episode is not None:
        return episode_orders.format_position(season, episode)
    number = absolute if absolute is not None else episode
    return f"absolute {number}" if number is not None else "no number"


def _order_preview(entries: list, titles: dict, files: list) -> dict:
    """What an order would do to these files, without changing anything.

    `titles` is aired position → episode title, from the order's own
    listing. A file's episode title agreeing with the episode the order
    sends it to is evidence FOR the order; agreeing with the episode it is
    numbered as today is evidence for leaving it alone.
    """
    order = {"entries": entries, "name": "provider order"}
    covered = changed = 0
    agreements, aired_agreements = set(), set()
    gaps, samples = [], []
    for f in files:
        season, episode = _whole_number(f.get("season")), _whole_number(f.get("episode"))
        absolute = _whole_number(f.get("absolute"))
        own = (season, episode) if season is not None and episode is not None else None
        mapped = episode_orders.remap(order, season, episode, absolute)
        label = _source_label(season, episode, absolute)
        end = _whole_number(f.get("episode_end"))
        span = end is not None and end != episode
        if span:
            label += f"-E{end:02d}"
            claim = {"season": season, "episode": episode, "episode_end": end}
            if episode is None or _range_problem(claim, order, titles, "provider order"):
                gaps.append(label)
                continue
        title = f.get("episode_title")
        if span or not _is_distinctive_title(title):
            title = None
        if title and own and _titles_agree(title, titles.get(own)):
            aired_agreements.add(own)
        if mapped is None:
            gaps.append(label)
            continue
        covered += 1
        agrees = bool(title) and _titles_agree(title, titles.get(mapped))
        if agrees:
            agreements.add(mapped)
        if mapped == own:
            continue
        changed += 1
        samples.append({"filename": str(f.get("filename") or "")[:ORDER_PREVIEW_NAME_LENGTH],
                        "from": label,
                        "to": episode_orders.format_position(*mapped) + (
                            f"-E{mapped[1] + end - episode:02d}" if span else ""),
                        "title": titles.get(mapped) or "",
                        "title_agrees": agrees})
    return {"files": len(files), "covered": covered, "changed": changed,
            "title_agreements": len(agreements), "aired_title_agreements": len(aired_agreements),
            "gaps": gaps[:ORDER_PREVIEW_GAPS], "gap_count": len(gaps),
            "samples": samples[:ORDER_PREVIEW_SAMPLES]}


async def _provider_order(show_id: str, group: dict, files: list, stored: dict) -> dict:
    """One provider order as the dialog lists it: what it is, whether this
    show already has a copy, and its preview — or why it cannot be used."""
    saved_as = episode_orders.name_of_group(stored, group["id"])
    listed = {
        "group_id": group["id"], "name": group["name"], "description": group["description"],
        "type": group["type"], "type_name": episode_orders.group_type_name(group["type"]),
        "episode_count": group["episode_count"], "group_count": group["group_count"],
        "saved_as": saved_as,
        "saved_version": stored["orders"][saved_as]["version"] if saved_as else None,
        # Whether this show is renaming by its copy of this order right now.
        # A refresh must leave that as it is: the order in use is the one the
        # user chose, and updating another one is not choosing it.
        "active": bool(saved_as) and stored.get("active") == saved_as,
    }
    try:
        detail = await cached(
            ("tmdb", "episode_group", group["id"]),
            lambda: with_retry(lambda: tmdb.get_episode_group(group["id"])))
        rows, left_out = episode_orders.rows_from_group(detail, show_id)
        entries = episode_orders.validate_entries(rows)
    except episode_orders.OrderError as exc:
        return {**listed, "problem": str(exc)}
    except Exception as exc:
        return {**listed, "problem": f"TMDb could not load this order ({_sanitize_error(exc)})."}
    titles = {(row["season"], row["episode"]): row["title"] for row in rows}
    return {**listed, "entries": len(entries), "left_out": left_out,
            "preview": _order_preview(entries, titles, files)}


def _suggested_order(groups: list) -> Optional[str]:
    """The one order several of the files' own episode titles speak for, and
    more of them than speak for the numbering the files have now. A
    suggestion only: nothing is applied."""
    usable = [group for group in groups if "preview" in group]
    supported = [group for group in usable
                 if group["preview"]["title_agreements"] >= MIN_DISTINCT_AGREEMENTS
                 and group["preview"]["title_agreements"]
                 > group["preview"]["aired_title_agreements"]]
    if not supported:
        return None
    best = max(group["preview"]["title_agreements"] for group in supported)
    leading = [group for group in supported if group["preview"]["title_agreements"] == best]
    return leading[0]["group_id"] if len(leading) == 1 else None


@app.post("/api/episode-orders/provider")
async def provider_episode_orders(req: ProviderOrdersRequest):
    """The orders the provider publishes for a show, each previewed against
    the files given. Reads only: nothing is stored or activated."""
    unavailable = _provider_orders_unavailable(req.datasource, req.show_id)
    if unavailable:
        return {"available": False, "reason": unavailable, "groups": [], "suggested": None}
    try:
        listed = await cached(
            ("tmdb", "episode_groups", req.show_id),
            lambda: with_retry(lambda: tmdb.get_episode_groups(int(req.show_id))))
    except Exception as exc:
        return {"available": False, "groups": [], "suggested": None,
                "reason": (f"TMDb could not list this show's orders ({_sanitize_error(exc)}). "
                           f"A CSV can still be imported below.")}
    stored = episode_orders.for_show(req.datasource, req.show_id)
    groups = await asyncio.gather(*(
        _provider_order(req.show_id, group, req.files, stored)
        for group in listed[:MAX_PROVIDER_ORDERS]))
    return {"available": True, "groups": groups, "suggested": _suggested_order(groups),
            "not_shown": max(0, len(listed) - MAX_PROVIDER_ORDERS)}


@app.post("/api/episode-orders/provider/save")
async def save_provider_episode_order(req: ProviderOrderSave):
    """Import one provider order for this show, or refresh the copy it
    already has. Asked of the provider again every time: this is the
    explicit refresh, so the cache is not consulted."""
    unavailable = _provider_orders_unavailable(req.datasource, req.show_id)
    if unavailable:
        raise HTTPException(status_code=400, detail=unavailable)
    try:
        listed = await retry.within_limit("tmdb", lambda: with_retry(
            lambda: tmdb.get_episode_groups(int(req.show_id))))
        # Ownership: the group must be one this show lists. A group id from
        # anywhere else is another show's order, whatever it contains.
        group = next((group for group in listed if group["id"] == req.group_id), None)
        if group is None:
            raise HTTPException(status_code=404,
                                detail="TMDb does not list that order for this show.")
        detail = await retry.within_limit("tmdb", lambda: with_retry(
            lambda: tmdb.get_episode_group(req.group_id)))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"TMDb could not provide this order ({_sanitize_error(exc)}).")
    try:
        rows, left_out = episode_orders.rows_from_group(detail, req.show_id)
        saved = await _store_write(episode_orders.save_provider_order,
            req.datasource, req.show_id, group, rows, req.activate)
    except OSError as exc:
        raise HTTPException(status_code=409, detail="Cannot update episode orders. Check the saved store.") from exc
    except episode_orders.OrderError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # A watch rule may have renamed this show under the previous answer.
    _watch_state.clear()
    return {**saved, "left_out": left_out}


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
    real rename uses, before final filename cleanup and extension handling.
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
    tags = s.get("tags") if isinstance(s.get("tags"), dict) else {}
    try:
        disc = int(pick("disc", tags.get("disc")))
        total = int(pick("disc_total", tags.get("disc_total")))
        if not (total > 1 and 1 <= disc <= total):
            disc = ""
    except (ValueError, TypeError, OverflowError):
        disc = ""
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
        "albumartist": pick("albumartist", tags.get("album_artist") or pick("artist", "Artist")),
        "disc": disc,
        "discN": f"Disc {disc}/" if disc else "",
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
_update_task: Optional[asyncio.Task] = None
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
    global _update_task
    if _update_task is not None and not _update_task.done():
        return await asyncio.shield(_update_task)
    window = FORCE_CHECK_MIN_INTERVAL if force else UPDATE_CHECK_INTERVAL
    if time.time() - _update_cache["checked_at"] < window:
        return _update_cache["result"], _update_cache["failed"]
    _update_task = asyncio.create_task(_fetch_release())
    return await asyncio.shield(_update_task)


async def _fetch_release() -> tuple:
    result, failed = None, False
    try:
        async with httpx.AsyncClient(
            timeout=3.0, headers={"Accept": "application/vnd.github+json"}
        ) as client:
            resp = await client.get(GITHUB_LATEST_URL)
            resp.raise_for_status()
            data = resp.json()
        latest = (data.get("tag_name") or "").lstrip("v")
        latest_t = _version_tuple(latest)
        if not latest_t:
            raise ValueError("Invalid release tag")
        if latest_t > _version_tuple(app.version):
            raw_assets = [a for a in (data.get("assets") or []) if isinstance(a, dict)]
            verifiable = [v for v in (_verifiable_asset(a) for a in raw_assets) if v]
            result = {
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
        failed = True
    _update_cache.update(checked_at=time.time(), result=result, failed=failed)
    return result, failed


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


SIGN_IN_NOT_IN_USE = 404
WRONG_PASSWORD = 403
WEAK_PASSWORD = 400
TOO_MANY_ATTEMPTS = 429
# Far above login.MAX_LENGTH, so the policy is what answers a long password,
# and far below anything worth hashing.
MAX_PASSWORD_FIELD = 1024


class SignInRequest(BaseModel):
    password: str = PydanticField(max_length=MAX_PASSWORD_FIELD)


class PasswordChangeRequest(BaseModel):
    current: str = PydanticField(max_length=MAX_PASSWORD_FIELD)
    new: str = PydanticField(max_length=MAX_PASSWORD_FIELD)


def _require_sign_in_enabled() -> None:
    if not sign_in_enabled():
        raise HTTPException(status_code=SIGN_IN_NOT_IN_USE,
                            detail="This CineSort does not use a password: access is "
                                   "managed by its token or by the proxy in front of it.")


# Plain `def`, both of them: scrypt takes ~0.1 s of CPU, which belongs on a
# worker thread and not on the event loop.
@app.post(SIGN_IN_PATH)
def sign_in(req: SignInRequest):
    """Exchange the password for the session token."""
    _require_sign_in_enabled()
    try:
        return {"token": login.sign_in(req.password)}
    except login.TooManyAttempts as refusal:
        raise HTTPException(status_code=TOO_MANY_ATTEMPTS, detail=str(refusal))
    except login.WrongPassword as refusal:
        raise HTTPException(status_code=WRONG_PASSWORD, detail=str(refusal))


@app.post("/api/password")
def change_password(req: PasswordChangeRequest):
    """Replace the password. Answers with the new session token, so the device
    that made the change stays signed in while every other one is signed out."""
    _require_sign_in_enabled()
    try:
        return {"token": login.change_password(req.current, req.new)}
    except login.TooManyAttempts as refusal:
        raise HTTPException(status_code=TOO_MANY_ATTEMPTS, detail=str(refusal))
    except login.WrongPassword:
        raise HTTPException(status_code=WRONG_PASSWORD,
                            detail="The current password is not right.")
    except login.WeakPassword as refusal:
        raise HTTPException(status_code=WEAK_PASSWORD, detail=str(refusal))


@app.get("/api/version")
async def get_version(force: bool = Query(False)):
    """Running version + available update (or null). Never raises; never
    returns anything sensitive — safe on every build target.

    ?force=1 (the Settings "Check for updates" button) bypasses the daily
    cache window (30 s floor only). Both paths report status fields:
    check_disabled when the deployment kill-switch is set — a manual click
    does not override an admin's CINESORT_UPDATE_CHECK=0 — and check_failed
    when GitHub could not be reached."""
    if os.environ.get("CINESORT_UPDATE_CHECK", "1") == "0":
        return {"version": app.version, "update": None, "check_disabled": True,
                "check_state": "disabled"}
    update, failed = await _check_update(force=force)
    resp = {"version": app.version, "update": update}
    resp["check_state"] = "failed" if failed else "newer" if update else "current"
    if failed:
        resp["check_failed"] = True
    return resp


# ─── History Endpoints ─────────────────────────────────────────────────

CSV_COLUMNS = ("id", "timestamp", "action", "original", "destination", "success",
               "error", "batch_id", "template", "datasource", "confidence",
               "title", "year", "season", "episode", "tmdbid", "imdbid",
               # Which naming record this row carries: the schema version when
               # it can be re-rendered exactly, empty when it predates them.
               "naming_version", "outcome", "partial", "noop", "undone_at",
               "failure_phase", "retained_path", "watch_rule")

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


def _history_outcome(entry: HistoryEntry) -> str:
    if entry.undone_at:
        return "undone"
    if not entry.success:
        return "failed"
    if entry.partial:
        return "partial"
    return "noop" if entry.noop else "success"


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
            "outcome": _history_outcome(entry), "partial": entry.partial,
            "noop": entry.noop, "undone_at": entry.undone_at,
            "failure_phase": entry.failure_phase, "retained_path": entry.retained_path,
            "watch_rule": entry.watch_rule,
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


def _provider_record_id(meta: dict):
    """The serving catalogue's own record, separate from external IDs."""
    source = meta.get("datasource")
    if source == "tvmaze":
        return meta.get("show_id") or ""
    if source == "tmdb":
        return meta.get("tmdbid") or (meta.get("show_id") if meta.get("show") else "") or ""
    if source == "omdb" and not meta.get("show"):
        return meta.get("imdbid") or ""
    # Older TV records can carry an external IMDb ID without a provider.
    if meta.get("show"):
        return meta.get("show_id") or meta.get("tmdbid") or ""
    return meta.get("tmdbid") or meta.get("imdbid") or ""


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
        "id": _provider_record_id(meta),
        "tmdbid": ("" if meta.get("datasource") in ("tvmaze", "omdb")
                   else meta.get("tmdbid") or ""),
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
    return _append_subtitle_tag(new_path, normalize_subtitle_tag(extract_subtitle_lang_tag(source)))


def _append_subtitle_tag(new_path: Path, tag: str) -> Path:
    if not tag:
        return new_path
    # Same byte budget build_new_path applies: the tag is appended after
    # truncation, so it has to be reserved for explicitly.
    stem = truncate_component(
        new_path.stem, reserve=len((tag + new_path.suffix).encode("utf-8")))
    return new_path.with_name(stem + tag + new_path.suffix)


def _plan_scope_check():
    """scope.require, for the rows of ONE plan.

    With the path policy off, require() resolves the path and then allows
    it: eight lstat calls a row, to decide nothing. With it on, the files of
    one folder share that folder's real location, so it is resolved once and
    a file that is not itself a link is that location plus its name. A link,
    a relative path, or anything this cannot vouch for goes to require()
    exactly as before — which is also what raises the refusal.
    """
    if not scope.enforced():
        return lambda _path, _action: None
    roots = scope.resolved_roots()
    real_folders: dict = {}

    def check(path, action: str) -> None:
        source = Path(path)
        if source.is_absolute() and not source.is_symlink():
            folder = source.parent
            if folder not in real_folders:
                real_folders[folder] = folder.resolve()
            if scope.within_roots(real_folders[folder] / source.name, roots):
                return
        scope.require(path, action)

    return check


def _render_row(original: str, scanned: Optional[dict], metadata: Optional[dict],
                template: str, out_base: Optional[Path],
                check_scope=scope.require, *, snapshot=None) -> tuple:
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
    check_scope(original, "Planning")
    source = Path(original)

    bindings = bindings_from_metadata(meta)
    if "id" in TEMPLATE_TOKEN.findall(template) and not bindings["id"]:
        raise NotRenderable("The provider ID was not saved. Match this file again to use {id}.")
    scanned = scanned or {}
    for token, field in FILE_DERIVED_BINDINGS.items():
        bindings[token] = scanned.get(field) or ""
    part = scanned.get("part")
    bindings["partN"] = f" - Part {part}" if part else ""
    if is_series:
        # The range end the match verified. A match stored before it was
        # recorded falls back to the file's own number, as it always did.
        bindings["e_end"] = (meta["episode_end"] if "episode_end" in meta
                             else scanned.get("episode_end"))
        bindings["absolute"] = scanned.get("absolute") or meta.get("absolute") or ""
        if _template_needs_ordinal(template) and not bindings["absolute"]:
            # Only the seasons a file named were fetched, so the show-wide
            # number was never worked out. Rendering it as nothing would
            # produce a name that looks deliberate.
            raise NotRenderable("This template uses {absolute}, which this match did "
                                "not look up. Run Match again for this file.")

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
    if snapshot is not None:
        snapshot.update(_naming_snapshot(bindings, _plan_base(source, out_base, is_series), template))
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
    naming: Optional[dict] = None
    # Only selected rows are renamed, so only they can collide.
    selected: bool = True
    # "Rename → (N)": make this row's name unique on disk and within the plan.
    unique: bool = False
    replace_existing: bool = False
    replacement_review: Optional[str] = None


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
    # What this plan learns about the disk, it learns once — and keeps only
    # until it returns. The next plan, and the rename itself, ask again.
    check_scope = _plan_scope_check()
    occupied = planner.fresh_occupancy()
    rendered = []
    for row in req.rows:
        entry = {"original": row.original, "error": None}
        try:
            if row.path:
                new_path, is_series = Path(row.path), False
                prior = row.naming or {}
                if (prior.get("version", 1) not in (1, NAMING_SNAPSHOT_VERSION)
                        or not isinstance(prior.get("bindings", {}), dict)
                        or not isinstance(prior.get("base") or "", str)):
                    raise ValueError("Invalid naming record. Match the file again.")
                base = Path(prior.get("base") or new_path.parent)
                if not new_path.is_relative_to(base):
                    base = new_path.parent
                entry["naming"] = _naming_snapshot(
                    prior.get("bindings") or {}, base, prior.get("template") or req.template)
                entry["naming"].update(fixed=True, suffix=prior.get("suffix"),
                                       subtitle_tag=prior.get("subtitle_tag"))
            else:
                new_path, is_series = _render_row(row.original, row.file, row.metadata,
                                                  req.template, out_base, check_scope,
                                                  snapshot=entry.setdefault("naming", {}))
            effective = planner.effective_destination(Path(row.original), new_path, action)
            validate_destination(effective, row.replace_existing)
        except (NotRenderable, ValueError) as exc:
            # A row the plan cannot speak for is excluded from it, visibly,
            # rather than carried along with a path from an older template.
            entry["error"] = str(exc)
            rendered.append((row, entry, None, False))
            continue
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
                    wanted = effective
                    effective = planner.unique_destination(
                        Path(row.original), effective, action, taken, occupied)
                    if effective != wanted:
                        entry["naming"]["suffix"] = int(effective.stem.rsplit(" (", 1)[1][:-1])
                except ValueError as exc:
                    entry["error"] = str(exc)
                    rendered[index] = (row, entry, None, is_series)
                    continue
                rendered[index] = (row, entry, effective, is_series)
            taken.add(str(effective))

    rows_out, selected_ops = [], []
    for row, entry, effective, is_series in rendered:
        if effective is not None:
            entry["naming"] = _stamped_naming(entry["naming"], action, Path(row.original), effective)
            entry.update(new_path=str(effective), new_name=effective.name,
                         preview=(effective.name if action == RenameAction.RENAME
                                  else _plan_preview(effective, is_series)))
            if row.selected:
                selected_ops.append({"original": row.original,
                                     "new_path": str(effective),
                                     "replace_existing": row.replace_existing,
                                     "replacement_review": row.replacement_review})
        rows_out.append(entry)

    files_by_path = {row.original: row.file for row in req.rows}
    conflicts = _decorate_conflicts(
        planner.find_conflicts(selected_ops, action, occupied), files_by_path)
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
    if snapshot and snapshot.get("version") not in (1, NAMING_SNAPSHOT_VERSION):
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
        if snapshot.get("version") == 1:
            try:
                rendered = build_new_path(Path(entry.original), snapshot.get("template") or "",
                                          snapshot["bindings"], Path(base))
            except (TypeError, ValueError, EmptyName):
                rendered = None
            if rendered != Path(entry.destination):
                return snapshot["bindings"], None, [
                    "The earlier naming record does not reproduce this path. Choose a Destination."]
        return snapshot["bindings"], Path(base), []

    if not entry.metadata:
        raise HTTPException(
            status_code=409,
            detail="No stored metadata for this entry — it predates rich history.")
    if "id" in TEMPLATE_TOKEN.findall(template) and not _provider_record_id(entry.metadata):
        raise HTTPException(status_code=409, detail="Provider ID unavailable. Match again to use {id}.")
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
    if any(part in template for part in ("/", "\\", "{collectionN", "{discN")):
        return bindings_from_metadata(entry.metadata), None, warnings + [
            "This template creates folders and the original base was not "
            "recorded, so choose a Destination — re-using the file's current "
            "folder would nest the same structure twice."]
    return bindings_from_metadata(entry.metadata), Path(entry.destination).parent, warnings


@app.post("/api/history/reapply")
async def reapply_template(req: ReapplyRequest):
    return await asyncio.to_thread(_reapply_template_sync, req)


def _reapply_template_sync(req: ReapplyRequest):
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
    if not entry.success or entry.noop or entry.action in ("test", "undo"):
        raise HTTPException(status_code=409, detail="This entry did not place a file.")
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

    snapshot = entry.naming or {}
    action = RenameAction(entry.action)
    root = current.parent if action == RenameAction.RENAME else out_base or base
    same = (snapshot.get("rendered_name") == current.name and req.template == snapshot.get("template")
            and root == base)
    if same:
        new_path = current
    else:
        try:
            new_path = build_new_path(current, req.template, bindings, root)
        except EmptyName as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        new_path = planner.effective_destination(current, new_path, action)
        new_path = _append_subtitle_tag(new_path, snapshot.get("subtitle_tag") or "")
        if snapshot.get("suffix"):
            new_path = planner.suffixed(new_path, snapshot["suffix"])
    updated = {**snapshot, **_naming_snapshot(bindings, root, req.template)}
    naming = _stamped_naming(updated, action, current, new_path)
    return {"original": entry.destination, "new_path": str(new_path),
            "action": action.value, "naming": naming, "is_subtitle": is_subtitle_file(current),
            "new_name": new_path.name, "unchanged": str(new_path) == entry.destination,
            # What this answer was built from, so the dialog can say whether it
            # is a reproduction or a best effort.
            "source": "naming" if entry.naming else "metadata",
            "snapshot_version": (entry.naming or {}).get("version"),
            "warnings": warnings}


@app.get("/api/history/export.csv")
async def export_history_csv(limit: int = 1000):
    """Outcome and match summary for retained history, newest first.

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
    return await asyncio.to_thread(_get_history_sync, limit)


def _get_history_sync(limit: int = 50):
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
            "retained_path": e.retained_path,
            "failure_phase": e.failure_phase,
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


MAX_UNDO_LOOKUP = 100_000      # every row the history file can hold


@app.post("/api/undo/{operation_id}")
async def undo_operation(operation_id: str):
    return await asyncio.to_thread(_undo_operation_sync, operation_id)


def _undo_operation_sync(operation_id: str):
    """Undo a specific rename operation."""
    undone = [e for e in history.get_recent(MAX_UNDO_LOOKUP) if e.id == operation_id]
    try:
        success, message = history.undo(operation_id)
    except Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    if not success:
        raise HTTPException(status_code=400, detail=message)
    # The rename this file's stored match was learned from no longer stands.
    _forget_renamed(path for e in undone for path in (e.original, e.destination))
    return {"success": True, "message": message}


@app.post("/api/undo-batch/{batch_id}")
async def undo_batch(batch_id: str):
    return await asyncio.to_thread(_undo_batch_sync, batch_id)


def _undo_batch_sync(batch_id: str):
    """Undo every undoable entry of a rename batch (reverse order)."""
    by_id = {e.id: e for e in history.get_recent(MAX_UNDO_LOOKUP)}
    try:
        results = history.undo_batch(batch_id)
    except Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    if not results:
        raise HTTPException(status_code=404, detail="Batch not found or nothing to undo")
    undone = [by_id[r["id"]] for r in results if r["success"] and r["id"] in by_id]
    _forget_renamed(path for e in undone for path in (e.original, e.destination))
    return {
        "total": len(results),
        "success": sum(1 for r in results if r["success"]),
        "results": results,
    }


@app.delete("/api/history")
async def clear_history():
    return await asyncio.to_thread(_clear_history_sync)


def _clear_history_sync():
    """Clear all history."""
    try:
        history.clear_history()
    except Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    return {"success": True, "message": "History cleared"}


# ─── Settings Endpoints ────────────────────────────────────────────────────────

@app.get("/api/settings")
async def get_settings():
    return await asyncio.to_thread(_get_settings_sync)


def _get_settings_sync():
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
        # Off by default: it keeps file paths (core/match_store.py).
        "remember_matches": match_store.enabled(),
        # Whether there is a password to change: the page shows its Access
        # password card only then.
        "sign_in_enabled": sign_in_enabled() and login.has_password(),
        "password_min_length": login.MIN_LENGTH,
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
        if value is not None and "CINESORT_" + field.upper() not in user_config.env_supplied():
            merged[field] = value
    return merged


_settings_writer = asyncio.Lock()


@app.post("/api/settings")
async def post_settings(req: SettingsRequest):
    # Once admitted, finish publishing even if the HTTP caller disconnects.
    async with _settings_writer:
        transaction = asyncio.create_task(_apply_settings(req))
        try:
            return await asyncio.shield(transaction)
        except asyncio.CancelledError:
            await transaction
            raise


async def _apply_settings(req: SettingsRequest):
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
    if ((req.low_confidence is not None or req.review_confidence is not None)
            and merged["low_confidence"] >= merged["review_confidence"]):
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

    if req.clear_acoustid:
        updates["ACOUSTID_API_KEY"] = ""
    elif req.acoustid_key != "":
        updates["ACOUSTID_API_KEY"] = req.acoustid_key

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
        if field == "watch_interval" and value is not None and value.is_integer():
            value = int(value)
        if value is not None:
            updates[key] = str(value)
    if req.keep_in_tray is not None:
        updates["CINESORT_TRAY"] = "1" if req.keep_in_tray else "0"
    if req.remember_matches is not None:
        updates[match_store.ENABLE_KEY] = "1" if req.remember_matches else "0"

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
            not_applied = await _store_write(save_config, updates)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={
                "errors": {"low_confidence": str(exc)}, "effective": _effective_tuning(),
            }) from exc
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

    if req.cache_ttl is not None:
        configure_provider_cache()

    # Re-instantiate API clients so the new keys take effect immediately
    # without needing an app restart.
    old_tmdb = tmdb
    old_omdb = omdb
    tmdb = TMDbClient()
    omdb = OMDbClient()

    # Cached responses may have been fetched with the old key/metadata
    # language — drop them so a settings change takes effect immediately
    # instead of after the TTL.
    provider_cache.clear()
    await old_tmdb.close()
    await old_omdb.close()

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
        "effective": {
            **_effective_tuning(),
            "tmdb_language": os.environ.get("TMDB_LANGUAGE", ""),
            "keep_in_tray": os.environ.get("CINESORT_TRAY") == "1",
            "tmdb_enabled": tmdb.enabled,
            "omdb_enabled": omdb.enabled,
            "acoustid_enabled": acoustid.enabled,
        },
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
        _recovery_notes.extend(await asyncio.to_thread(history.recover))
    except Busy as exc:
        _recovery_notes.append(f"recovery deferred: {exc}")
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
    # Anything still on its way from a provider is for a process that is
    # leaving: nothing it brings back may be stored.
    provider_cache.clear()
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
    for client in (tmdb, tvmaze, omdb, mb, acoustid):
        try:
            await client.close()
        except Exception:     # pragma: no cover - one bad pool must not block the rest
            pass
