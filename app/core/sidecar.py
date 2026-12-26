"""Kodi / Jellyfin / Plex sidecar files — .nfo metadata and poster art.

Written AFTER a successful rename, so the ids CineSort matched travel with the
file instead of leaving the media server to re-scrape from the filename (where
a "Sleep (2023)" can silently become a different title entirely).

Two naming dialects exist for these files. The folder-level one (movie.nfo,
poster.jpg) is only correct when the template gave the title its own folder;
under the Flat preset it would label a whole shared library as one title. The
file-level one (<stem>.nfo, <stem>-poster.jpg) is correct in BOTH layouts, so
that is the default here and folder-level files are written only when a real
per-title folder was detected.

Nothing in this module is allowed to fail a rename: callers treat every error
as a reportable warning.
"""

import asyncio
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from app.core.matcher import normalize
from app.core.renamer import claim_path, commit_to, describe_path
from app.core.scope import permits, require


# Poster hosts we will fetch from. The URL reaches us inside the rename
# request body — i.e. from the browser — so this is an SSRF boundary, not a
# convenience filter. Compared with EQUALITY against the parsed hostname:
# a suffix test would accept "image.tmdb.org.attacker.example".
ALLOWED_POSTER_HOSTS = frozenset({
    "image.tmdb.org",        # TMDb
    "m.media-amazon.com",    # OMDb (see app/api/omdb.py)
    "static.tvmaze.com",     # TVmaze
})

# A poster is a JPEG of a few hundred KB. The cap is enforced while streaming
# so an allow-listed host that turned hostile cannot fill the media volume.
MAX_POSTER_BYTES = 8 * 1024 * 1024

POSTER_TIMEOUT_SECONDS = 15.0

# TMDb serves the same image at any width; stored URLs are the w154 thumbnails
# the dialogs use. Media servers want something bigger.
_TMDB_SIZE_RE = re.compile(r"/t/p/w\d+/")
POSTER_WIDTH = "w342"

TMP_SUFFIX = ".cinesort-tmp"

# Sidecars are read by a media server that is often another user (Jellyfin in
# a container, Plex under its own account), so they are world-readable.
# mkstemp creates at 0600, which would make the file the server cannot read.
SIDECAR_MODE = 0o644


def _unique_temp(path: Path) -> Path:
    """An exclusively created temporary file beside `path`.

    Same directory, so promoting it with os.replace is atomic. The name comes
    from mkstemp rather than a predictable suffix: a predictable one can be
    pre-created as a symlink by anything that can write to the media folder,
    and the "atomic write" then lands wherever that link points.
    """
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".",
                                        suffix=TMP_SUFFIX)
    os.close(descriptor)
    temp = Path(name)
    temp.chmod(SIDECAR_MODE)
    return temp


# ── XML writing ───────────────────────────────────────────────────────────

def _sub(parent: ET.Element, tag: str, value) -> None:
    """Append <tag>value</tag>, skipping empty values so a sparse match never
    writes <year></year> — Kodi treats an empty element as an assertion that
    the field is blank, which overrides its own scraper."""
    if value is None or value == "":
        return
    ET.SubElement(parent, tag).text = str(value)


def _unique_ids(parent: ET.Element, meta: dict) -> None:
    """<uniqueid> elements. The first one written is marked default — that is
    the id the media server treats as authoritative."""
    first = True
    for kind, key in (("tmdb", "tmdbid"), ("imdb", "imdbid")):
        value = str(meta.get(key) or "").strip()
        if not value:
            continue
        attrs = {"type": kind}
        if first:
            attrs["default"] = "true"
            first = False
        ET.SubElement(parent, "uniqueid", attrs).text = value


def _write_xml(path: Path, root: ET.Element, force: bool) -> Optional[Path]:
    """No-clobber write; returns the path written, or None when one is there.

    Existing sidecars are left alone: they may have been hand-corrected, and
    silently overwriting a user's curation is the one failure mode this
    feature must not have. describe_path, not exists(), so a symlink the user
    put there counts as something to leave alone even when it dangles.
    """
    if describe_path(path) is not None and not force:
        return None
    # tvshow.nfo and poster.jpg are derived by walking UP from the video
    # (title_folder_for), so a sidecar can name a folder the video itself does
    # not sit in. The path policy has to be asked about the file that is
    # actually written. A no-op unless the scope flag is set.
    require(path, "This sidecar")
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode")
    payload = f"<?xml version='1.0' encoding='utf-8'?>\n{body}\n".encode("utf-8")

    if not force:
        # The reservation IS the collision check: it either takes the name or
        # fails, with no window in between for another writer, and it refuses
        # a symlink regardless of where the link points.
        commit_to(path, lambda: path.write_bytes(payload))
        return path

    # The caller explicitly asked to replace an existing sidecar, so the
    # content is staged and promoted — a reader must never see a half-written
    # file where a complete one was.
    temp = _unique_temp(path)
    try:
        temp.write_bytes(payload)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return path


def write_movie_nfo(video_path: Path, meta: dict, force: bool = False) -> Optional[Path]:
    """<stem>.nfo beside the renamed film."""
    root = ET.Element("movie")
    _sub(root, "title", meta.get("title"))
    _sub(root, "originaltitle", meta.get("original_title") or meta.get("title"))
    _sub(root, "year", meta.get("year"))
    _sub(root, "plot", meta.get("overview"))
    _unique_ids(root, meta)
    # F9 has not landed yet; when it does, "collection" appears here and the
    # <set> block starts emitting with no further change.
    collection = meta.get("collection")
    if collection:
        _sub(ET.SubElement(root, "set"), "name", collection)
    return _write_xml(video_path.with_suffix(".nfo"), root, force)


def write_episode_nfo(video_path: Path, meta: dict, force: bool = False) -> Optional[Path]:
    """<stem>.nfo beside the renamed episode.

    Deliberately carries NO <uniqueid>: we hold the SHOW's TMDb id, not the
    episode's, and writing the show id here would assert a wrong episode
    identity. Kodi and Jellyfin resolve episodes by season/episode number
    under the show identified in tvshow.nfo.
    """
    root = ET.Element("episodedetails")
    _sub(root, "title", meta.get("title"))
    _sub(root, "showtitle", meta.get("show"))
    _sub(root, "season", meta.get("season"))
    _sub(root, "episode", meta.get("episode"))
    _sub(root, "aired", meta.get("air_date"))
    _sub(root, "plot", meta.get("overview"))
    return _write_xml(video_path.with_suffix(".nfo"), root, force)


def write_tvshow_nfo(show_dir: Path, meta: dict, force: bool = False) -> Optional[Path]:
    """tvshow.nfo at the root of the show's own folder. Folder-level by
    definition — the caller only supplies a directory it actually resolved."""
    root = ET.Element("tvshow")
    _sub(root, "title", meta.get("show"))
    _sub(root, "year", meta.get("show_year"))
    _unique_ids(root, meta)
    return _write_xml(show_dir / "tvshow.nfo", root, force)


# ── Poster art ────────────────────────────────────────────────────────────

def poster_url(meta: dict) -> Optional[str]:
    """The stored URL, upsized for TMDb (we keep w154 thumbnails for dialogs)."""
    url = (meta.get("poster") or "").strip()
    if not url:
        return None
    return _TMDB_SIZE_RE.sub(f"/t/p/{POSTER_WIDTH}/", url)


def _check_poster_url(url: str) -> str:
    """Raise ValueError unless this is an https URL on an allow-listed host."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Poster URL must be https: {url}")
    if parsed.hostname not in ALLOWED_POSTER_HOSTS:
        raise ValueError(f"Poster host not allowed: {parsed.hostname}")
    return url


async def download_poster(url: str, dest: Path, client: httpx.AsyncClient,
                          force: bool = False) -> Optional[Path]:
    """Fetch one poster to `dest`. Returns the path written, or None when it
    already exists.

    Redirects are NOT followed (httpx's default): a 30x from an allow-listed
    host is the one way the host check could be walked past, so it fails loudly
    instead. The size cap is applied while streaming, not after.
    """
    _check_poster_url(url)
    if describe_path(dest) is not None and not force:
        return None
    require(dest, "This poster")

    # Reserved before the first byte arrives: two fetches racing for one
    # poster cannot interleave into a single file, and neither can land on art
    # that is already there or write through a link standing in its place.
    # With force the download is staged beside the target and promoted at the
    # end, so the existing art is replaced only by a complete image.
    target = dest
    if force:
        target = _unique_temp(dest)
    else:
        claim_path(dest)
    written = 0
    try:
        async with client.stream("GET", url, timeout=POSTER_TIMEOUT_SECONDS) as resp:
            resp.raise_for_status()
            with target.open("wb") as fh:
                async for chunk in resp.aiter_bytes():
                    written += len(chunk)
                    if written > MAX_POSTER_BYTES:
                        raise ValueError(
                            f"Poster exceeds {MAX_POSTER_BYTES // (1024 * 1024)} MB: {url}")
                    fh.write(chunk)
        if force:
            os.replace(target, dest)
        return dest
    except BaseException:
        # Partial art is worse than none, and the reservation means the file
        # at `target` is this download's own.
        target.unlink(missing_ok=True)
        raise


# ── Where folder-level sidecars belong ────────────────────────────────────

# Trailing decorations the templates add to a title folder:
#   "Breaking Bad (2008)", "Breaking Bad (2008) [imdbid-tt0903747]"
# (the README advertises the second form as a Jellyfin/Plex agent hint).
# Applied repeatedly, so both decorations come off.
_FOLDER_DECORATION_RE = re.compile(r"\s*[\(\[][^\(\)\[\]]*[\)\]]\s*$")

# How far above the file a title folder may sit. 1 covers "{name}/file",
# 2 covers "{name}/Season 1/file". Walking further would let a match against
# the library root itself ("/media/TV") qualify.
MAX_TITLE_FOLDER_DEPTH = 2


def _undecorate(name: str) -> str:
    """Strip every trailing "(…)"/"[…]" group from a folder name."""
    previous = None
    while previous != name:
        previous = name
        name = _FOLDER_DECORATION_RE.sub("", name)
    return name


def title_folder_for(video_path: Path, title: str,
                     max_depth: int = MAX_TITLE_FOLDER_DEPTH) -> Optional[Path]:
    """The folder that belongs to THIS title, or None when the template made none.

    tvshow.nfo and poster.jpg are folder-level claims: whatever directory they
    land in is declared to BE that title. With the TV preset
    ({name}/Season {s}/…) that directory exists; with the Flat preset
    ({name} - {s00e00} - {title}) the file lands straight in a shared
    destination root that may hold twenty other shows, and there is nothing
    safe to claim.

    Recognition is a normalized EQUALITY test after stripping one trailing
    "(…)" / "[…]" decoration — not a prefix test, which would accept
    "Breaking Bad Collection" as Breaking Bad's own folder. When nothing
    convincing is found the answer is None: a missing poster costs the user
    one download, a wrong folder mislabels their library.
    """
    wanted = normalize(title or "")
    if not wanted:
        return None

    # normalize() is the matcher's own comparison fold — it turns ":" and the
    # other characters sanitize_filename drops into separators, so the title
    # "Law & Order: SVU" recognises the folder "Law & Order SVU" it produced.
    for folder in list(video_path.parents)[:max_depth]:
        if normalize(folder.name) == wanted:
            return folder
        if normalize(_undecorate(folder.name)) == wanted:
            return folder
    return None


# ── Reading the ids back ──────────────────────────────────────────────────
#
# The writers above leave a film's ids in <stem>.nfo and a show's in
# tvshow.nfo. Reading them is how a library CineSort already organised is
# recognised without a title search — and it is a read of files somebody else
# may have written, so every part of it is bounded.

# An .nfo is a few hundred bytes of XML. Anything past this is not one.
MAX_NFO_BYTES = 256 * 1024
TVSHOW_NFO = "tvshow.nfo"
MOVIE_ROOT = "movie"
TVSHOW_ROOT = "tvshow"
SOURCE_NFO = "nfo"
# A declaration that lets a document pull in or expand other content. None of
# the files this module writes has one, so a file that does is not read.
_DECLARATION_MARKERS = (b"<!DOCTYPE", b"<!ENTITY")
_IMDB_ID_RE = re.compile(r"tt\d{7,10}")
_TMDB_ID_RE = re.compile(r"\d{1,9}")


def _typed_ids(root: ET.Element) -> dict:
    """The tmdb and imdb <uniqueid> values directly under `root`, shape-checked."""
    ids: dict = {}
    for element in root.findall("uniqueid"):
        kind = (element.get("type") or "").strip().lower()
        value = (element.text or "").strip()
        if kind == "imdb" and _IMDB_ID_RE.fullmatch(value.lower()):
            ids.setdefault("imdb", value.lower())
        if kind == "tmdb" and _TMDB_ID_RE.fullmatch(value):
            ids.setdefault("tmdb", int(value))
    return ids


def read_nfo_ids(nfo_path: Path, root_tag: str) -> dict:
    """Ids from one .nfo — {"imdb": "tt…"} and/or {"tmdb": N} — or {}.

    Anything short of a small, regular, in-scope, well-formed file whose root
    element is the expected kind is missing evidence, never an error: a link,
    a file outside the allowed roots, one too large, one that declares a
    document type or entities, or one that does not parse.
    """
    identity = describe_path(nfo_path)
    if identity is None or identity["kind"] != "file" or identity["size"] > MAX_NFO_BYTES:
        return {}
    if not permits(nfo_path):
        return {}
    try:
        payload = nfo_path.read_bytes()
    except OSError:
        return {}
    if len(payload) > MAX_NFO_BYTES or any(marker in payload.upper()
                                           for marker in _DECLARATION_MARKERS):
        return {}
    try:
        root = ET.fromstring(payload)
    except (ET.ParseError, ValueError):
        return {}
    return _typed_ids(root) if root.tag == root_tag else {}


def nfo_for(video_path: Path, show_title: Optional[str]) -> tuple:
    """(path, root element) of the sidecar that speaks for this video, or
    (None, None).

    The same places the writers use, and no others. A film is identified only
    by the .nfo that shares its stem — a folder-level movie.nfo would claim
    every film in a collection folder. An episode is identified by its SHOW:
    tvshow.nfo in the folder that is that show's own, found by the rule
    write_tvshow_nfo's caller uses. The episode's own .nfo carries no id.
    """
    if show_title is None:
        return video_path.with_suffix(".nfo"), MOVIE_ROOT
    folder = title_folder_for(video_path, show_title, MAX_TITLE_FOLDER_DEPTH)
    if folder is None:
        return None, None
    return folder / TVSHOW_NFO, TVSHOW_ROOT


# ── One file's worth of sidecars ──────────────────────────────────────────

def _poster_target(video_path: Path, folder: Optional[Path]) -> Path:
    """poster.jpg inside the title's own folder, else the file-level form.

    Both are read by Kodi, Jellyfin and Plex; only the second one is safe in a
    layout where the file shares its directory with other titles.
    """
    if folder is not None:
        return folder / "poster.jpg"
    return video_path.with_name(f"{video_path.stem}-poster.jpg")


def _folder_for(video_path: Path, meta: dict) -> Optional[Path]:
    if meta.get("show"):
        return title_folder_for(video_path, meta["show"], MAX_TITLE_FOLDER_DEPTH)
    return title_folder_for(video_path, meta.get("title") or "", 1)


def write_nfos_for(video_path: Path, meta: dict,
                   force: bool = False) -> tuple[list[Path], list[str]]:
    """Blocking half: the .nfo files for one renamed video.

    Separate from the poster fetch so callers can push it to a worker thread —
    a 500-file batch would otherwise do 500 small writes on the event loop.
    Returns (paths written, error strings) and never raises.
    """
    written: list[Path] = []
    errors: list[str] = []

    def _record(fn, *args):
        try:
            path = fn(*args, force)
            if path is not None:
                written.append(path)
        except Exception as exc:
            errors.append(f"{video_path.name}: {type(exc).__name__}: {exc}")

    if meta.get("show"):
        _record(write_episode_nfo, video_path, meta)
        folder = _folder_for(video_path, meta)
        if folder is not None:
            _record(write_tvshow_nfo, folder, meta)
    else:
        _record(write_movie_nfo, video_path, meta)

    return written, errors


async def write_sidecars_for(video_path: Path, meta: dict,
                             client: Optional[httpx.AsyncClient],
                             force: bool = False) -> tuple[list[Path], list[str]]:
    """Every sidecar that applies to one renamed file.

    Returns (paths written, error strings). Never raises: the caller has
    already moved the user's file, and a metadata failure must not be able to
    report that rename as failed.
    """
    written, errors = await asyncio.to_thread(write_nfos_for, video_path, meta, force)

    folder = _folder_for(video_path, meta)
    # An episode without a show folder gets no art: the only image we hold is
    # the SHOW poster, and copying it next to every episode would both label
    # each episode with the show's art and re-download it once per file.
    if meta.get("show") and folder is None:
        return written, errors

    url = poster_url(meta)
    if not url or client is None:
        return written, errors

    try:
        path = await download_poster(url, _poster_target(video_path, folder), client, force)
        if path is not None:
            written.append(path)
    except Exception as exc:
        errors.append(f"{video_path.name}: poster: {type(exc).__name__}: {exc}")

    return written, errors
