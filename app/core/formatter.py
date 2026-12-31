"""
Template formatter. Renders a destination from a template and the values a
match produced — {n}, {s}, {e}, {t}, {y} and the rest — and keeps every
component inside the filesystem's byte limit.
"""

import re
from pathlib import Path
from typing import Optional, Any


# Default templates, in the layout Plex, Jellyfin and Kodi expect
TEMPLATES = {
    "series": "{n}/Season {s}/{n} - {s00e00} - {t}",
    "movie": "{n} ({y})/{n} ({y}){partN}",
    "music": "{artist}/{album}/{track} - {title}",
    "anime": "{n}/{n} - {absolute} - {t}",
}


def _pad(value: Any, width: int = 2) -> str:
    """Zero-pad a number."""
    if value is None:
        return ""
    return str(int(value)).zfill(width)


def format_sxe(season: Optional[int], episode: Optional[int], episode_end: Optional[int] = None) -> str:
    """Format S00E00 style string."""
    if season is None and episode is None:
        return ""
    s = _pad(season) if season is not None else "00"
    e = _pad(episode) if episode is not None else "00"
    result = f"S{s}E{e}"
    # Only a range that runs forwards. "S01E05-E03" names nothing, and a
    # caller that got here with one is better served by the single episode.
    if episode_end is not None and episode is not None and episode_end > episode:
        result += f"-E{_pad(episode_end)}"
    return result


# ── The token reference ───────────────────────────────────────────────────
# ONE table, three consumers: GET /api/tokens (which the Settings palette
# renders), tools/gen_token_table.py (which writes the README table), and
# unknown_tokens() below. Three hand-maintained lists is how {e00} came to
# work but be undocumented, and how {quality} came to be documented in the UI
# and nowhere else.
#
# `kind` says where a token has a value: "all" everywhere, "series"/"movie"
# for their own matches, "video" for both but not music, "music" for audio.
TOKENS: list[dict] = [
    {"name": "{n}", "description": "Series or movie name", "example": "Breaking Bad", "kind": "all"},
    {"name": "{name}", "description": "Series or movie name (same as {n})", "example": "Breaking Bad", "kind": "all"},
    {"name": "{y}", "description": "Year", "example": "2008", "kind": "all"},
    {"name": "{year}", "description": "Year (same as {y})", "example": "2008", "kind": "all"},
    {"name": "{t}", "description": "Episode title, movie title, or track title", "example": "Pilot", "kind": "all"},
    {"name": "{title}", "description": "Same as {t}", "example": "Pilot", "kind": "all"},

    {"name": "{s}", "description": "Season number", "example": "1", "kind": "series"},
    {"name": "{e}", "description": "Episode number", "example": "5", "kind": "series"},
    {"name": "{s00}", "description": "Season number, zero-padded", "example": "01", "kind": "series"},
    {"name": "{e00}", "description": "Episode number, zero-padded", "example": "05", "kind": "series"},
    {"name": "{s00e00}", "description": "S01E05 — range-aware for multi-episode files", "example": "S01E05", "kind": "series"},
    {"name": "{e_end}", "description": "Last episode of a multi-episode file", "example": "6", "kind": "series"},
    {"name": "{absolute}", "description": "Absolute episode number (anime)", "example": "42", "kind": "series"},
    {"name": "{d}", "description": "Air date", "example": "2008-01-20", "kind": "series"},

    {"name": "{source}", "description": "Release source", "example": "WEB-DL", "kind": "video"},
    {"name": "{vf}", "description": "Video format / resolution", "example": "1080p", "kind": "video"},
    {"name": "{quality}", "description": "Same as {vf}", "example": "1080p", "kind": "video"},
    {"name": "{group}", "description": "Release group", "example": "GROUP", "kind": "video"},
    {"name": "{codec}", "description": "Video codec", "example": "x265", "kind": "video"},
    {"name": "{audio}", "description": "Audio codec", "example": "DTS-HD", "kind": "video"},
    {"name": "{edition}", "description": "Edition tag — empty when none", "example": "Extended", "kind": "movie"},
    {"name": "{part}", "description": "Part number of a split release — empty when single", "example": "2", "kind": "movie"},
    {"name": "{partN}", "description": '" - Part 2" for a split release — empty otherwise', "example": " - Part 2", "kind": "movie"},
    {"name": "{collection}", "description": "TMDb franchise name — empty when the film is standalone", "example": "Iron Man Collection", "kind": "movie"},
    {"name": "{collectionN}", "description": "Franchise name plus \"/\" — nests franchise films one folder deeper, standalone films unchanged", "example": "Iron Man Collection/", "kind": "movie"},

    {"name": "{id}", "description": "Database id of the matched record (source-dependent)", "example": "1396", "kind": "all"},
    {"name": "{tmdbid}", "description": "TMDb id — empty unless the match came from TMDb", "example": "1396", "kind": "all"},
    {"name": "{imdbid}", "description": "IMDb id — films via OMDb/TMDb, series via TMDb/TVmaze", "example": "tt0903747", "kind": "all"},

    {"name": "{artist}", "description": "Track artist", "example": "Radiohead", "kind": "music"},
    {"name": "{albumartist}", "description": "Album artist — the credit on the release, which on a compilation is not the track's artist", "example": "Various Artists", "kind": "music"},
    {"name": "{album}", "description": "Album title", "example": "OK Computer", "kind": "music"},
    {"name": "{track}", "description": "Track number, zero-padded", "example": "03", "kind": "music"},
    {"name": "{disc}", "description": "Disc number — empty on a single-disc release", "example": "2", "kind": "music"},
    {"name": "{discN}", "description": "\"Disc 2/\" — nests multi-disc releases one folder deeper, single-disc releases unchanged", "example": "Disc 2/", "kind": "music"},
]

KNOWN_TOKENS = frozenset(t["name"] for t in TOKENS)

_TOKEN_RE = re.compile(r'\{(\w+)\}')

# Only these two bindings can add a folder (franchise or disc).
PATH_TOKENS = frozenset({"collectionN", "discN"})

# A slash inside a VALUE is part of a name, not structure. Metadata was
# substituted into the template before the result was split on "/", so an
# artist named "AC/DC" became two directories and a film called "Face/Off"
# became two levels of wrongness. Replaced with a dash rather than removed:
# the separator is information ("Face-Off" reads, "FaceOff" does not), and a
# backslash means the same thing on the systems it comes from.
_VALUE_SEPARATORS = re.compile(r'[\\/]+')
SEPARATOR_REPLACEMENT = "-"


class EmptyName(ValueError):
    """A template produced no filename for this file.

    Raised rather than returned: the caller used to receive the destination
    DIRECTORY as the new path (`/library` for a template of only unknown
    tokens), which then failed the rename with "a folder already exists
    there" — true, and no help at all.
    """


def unknown_tokens(template: str) -> list[str]:
    """Token names in `template` that resolve to nothing.

    apply_template leaves an unrecognised {episode} in the output as literal
    text, which reads as a formatter bug rather than a typo. Naming them lets
    the live preview say so.
    """
    return [name for name in _TOKEN_RE.findall(template or "")
            if "{" + name + "}" not in KNOWN_TOKENS]


def apply_template(template: str, bindings: dict[str, Any]) -> str:
    """Apply a naming template with {variable} placeholders.

    See TOKENS above for the complete list — it is the single source the API,
    the Settings palette and the README table all read.
    """

    # Pre-compute derived bindings
    season = bindings.get("s")
    episode = bindings.get("e")
    episode_end = bindings.get("e_end")

    derived = {
        "s00": _pad(season),
        "e00": _pad(episode),
        "s00e00": format_sxe(season, episode, episode_end),
    }

    all_bindings = {**bindings, **derived}

    # Friendly token aliases (flat-UI redesign): {name} {year} {title} {quality}
    # resolve to the short canonical bindings, so both spellings work in any
    # template. Resolved here — the single formatting path shared by matching,
    # live preview, and every build target — never per-endpoint.
    for alias, key in (("name", "n"), ("year", "y"), ("title", "t"), ("quality", "vf")):
        if alias not in all_bindings:
            all_bindings[alias] = all_bindings.get(key)

    def replacer(m: re.Match) -> str:
        key = m.group(1)
        val = all_bindings.get(key)
        if val is None or val == "":
            return ""
        text = str(val)
        if key in PATH_TOKENS:
            # ONE level: the trailing "/" the token's producer appends is the
            # structure it exists to add. Slashes INSIDE the name are still
            # part of the name — a franchise called "AC/DC Films" is one
            # folder, like every other value.
            trailing = "/" if text.endswith("/") else ""
            return _VALUE_SEPARATORS.sub(SEPARATOR_REPLACEMENT, text.rstrip("/")) + trailing
        return _VALUE_SEPARATORS.sub(SEPARATOR_REPLACEMENT, text)

    # Component by component, so the template's OWN separators are the only
    # structure: the "/" the user typed splits, the "/" a provider happened to
    # put in a title does not.
    result = "/".join(_TOKEN_RE.sub(replacer, part) for part in template.split("/"))

    # Clean up double separators from empty bindings. Jellyfin/Plex id hints
    # first: "[imdbid-{imdbid}]" with an empty id leaves "[imdbid-]" — a
    # dangling prefix, removed by NAME so a filled "[BluRay-…]"-style bracket
    # a user typed can never be swallowed. Then generic empty pairs:
    # "{n} ({y}) [{edition}]" with no edition must not leave "[]".
    result = re.sub(r'\[(?:imdbid|tmdbid)-\]', '', result, flags=re.IGNORECASE)
    result = re.sub(r'\[\s*\]', '', result)
    result = re.sub(r'\(\s*\)', '', result)
    result = re.sub(r'  +', ' ', result)
    result = re.sub(r'- -', '-', result)
    result = re.sub(r'/+', '/', result)
    result = result.strip(' -/')

    return result


def sanitize_filename(name: str) -> str:
    """Remove characters not allowed in filenames."""
    # Replace problematic characters
    name = re.sub(r'[<>:"/\\|?*]', '', name)
    # Replace control characters
    name = re.sub(r'[\x00-\x1f]', '', name)
    # Collapse whitespace
    name = re.sub(r'\s+', ' ', name)
    # Trim dots and spaces from ends (Windows compat)
    name = name.strip('. ')
    return name


# Per-component filename limit on every Linux filesystem CineSort targets
# (ext4, xfs, btrfs, and the FUSE/SMB mounts NAS users point it at). The limit
# is BYTES, not characters — a 200-character CJK title is ~600 bytes and fails
# a rename the UI happily previewed.
MAX_NAME_BYTES = 255


def truncate_component(name: str, reserve: int = 0) -> str:
    """Trim one path component to MAX_NAME_BYTES - reserve UTF-8 bytes.

    Never splits a character (the tail of a partially-sliced multi-byte
    sequence is dropped), and re-trims trailing dots/spaces that the cut can
    expose — sanitize_filename already removed them once, but slicing can
    leave a new one behind. `reserve` covers a suffix the caller appends,
    i.e. the file extension.
    """
    budget = max(0, MAX_NAME_BYTES - reserve)
    raw = name.encode("utf-8")
    if len(raw) <= budget:
        return name
    return raw[:budget].decode("utf-8", errors="ignore").rstrip(". ")


def validate_components(path: Path) -> None:
    if any(len(part.encode("utf-8")) > MAX_NAME_BYTES for part in path.parts):
        raise ValueError(f"Each folder and filename must fit in {MAX_NAME_BYTES} UTF-8 bytes.")


def with_marker(path: Path, marker: str, tag: str = "") -> Path:
    """Reserve the marker, optional subtitle tag and extension before cutting."""
    tail = tag + marker + path.suffix
    stem = truncate_component(path.stem.removesuffix(tag), reserve=len(tail.encode("utf-8")))
    if not stem:
        raise ValueError(f"Filename suffix and extension leave no room in {MAX_NAME_BYTES} bytes.")
    return path.with_name(stem + tail)


def build_new_path(
    original: Path,
    template: str,
    bindings: dict[str, Any],
    output_dir: Optional[Path] = None,
) -> Path:
    """Build the full new file path from a template and bindings.

    Raises EmptyName when the template names nothing for this file.
    """
    formatted = apply_template(template, bindings)

    # Sanitize each path component
    parts = [sanitize_filename(part) for part in formatted.split("/")]
    if not parts[-1]:
        raise EmptyName(
            f"The template {template!r} produced no filename for "
            f"{original.name} — the part after the last \"/\" is empty. "
            f"Check the template for tokens this file has no value for.")
    parts = [part for part in parts if part]

    # Keep original extension
    ext = original.suffix

    # Enforce the filesystem's per-component byte limit HERE — the single
    # point every producer flows through (interactive match, live preview,
    # dry run, watch-folder runs). Doing it at build time means the name the
    # UI shows is the name that will actually be written; the previous
    # behavior previewed a name, reported dry-run success, then failed the
    # real rename with a raw [Errno 36].
    # Directory components are truncated too: a long {n} folder would fail
    # mkdir with the same error.
    parts[:-1] = [truncate_component(p) for p in parts[:-1]]
    # Keep a terminal part marker distinct even when a long title is cut.
    film_default = template in (TEMPLATES["movie"], "{name} ({year})/{name} ({year}){partN}")
    marker = bindings.get("partN") if film_default else ""
    if not (isinstance(marker, str) and re.fullmatch(r" - Part [0-9]{1,9}", marker)
            and parts[-1].endswith(marker)):
        marker = ""
    tail = marker + ext
    parts[-1] = truncate_component(parts[-1].removesuffix(marker),
                                   reserve=len(tail.encode("utf-8"))) + tail

    base = output_dir if output_dir else original.parent
    return base.joinpath(*parts)
