"""Path-building guards — the F7 seam.

The bug these exist for: a generated name longer than the filesystem allows
passed matching, passed the dry run *reporting success*, then failed the real
rename with a raw "[Errno 36] File name too long". The limit is in BYTES, so
character-based caps miss every non-Latin title.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.formatter import (   # noqa: E402
    KNOWN_TOKENS, MAX_NAME_BYTES, TEMPLATES, TOKENS, apply_template,
    build_new_path, truncate_component, unknown_tokens,
)

SOURCE = Path("/media/movies/source.mkv")


def components(path: Path, base: Path = Path("/media/movies")):
    """The parts build_new_path appended below the base directory."""
    return path.parts[len(base.parts):]


# ── The limit is bytes, and it is enforced on every component ─────────────

def test_long_title_truncates_every_component_and_keeps_the_extension():
    title = "A Very Long Movie Title That Nobody Would Ever Sensibly Use " * 6
    assert len(title.encode("utf-8")) > MAX_NAME_BYTES, "test input must exceed the limit"
    built = build_new_path(SOURCE, "{n} ({y})/{n} ({y})", {"n": title, "y": 2024})

    parts = components(built)
    assert len(parts) == 2, "template asked for a folder and a file"
    for part in parts:
        assert len(part.encode("utf-8")) <= MAX_NAME_BYTES, f"{part!r} exceeds the limit"
    assert built.suffix == ".mkv"


def test_cjk_title_never_splits_a_character():
    """200 CJK characters is ~600 bytes — the case a character cap misses."""
    title = "字幕付き映画のとても長いタイトル" * 15
    built = build_new_path(SOURCE, "{n}", {"n": title})

    name = built.name
    assert len(name.encode("utf-8")) <= MAX_NAME_BYTES
    assert built.suffix == ".mkv"
    # A mid-character cut would leave an undecodable tail; round-tripping proves
    # the slice landed on a character boundary.
    assert name.encode("utf-8").decode("utf-8") == name
    assert "�" not in name


def test_name_already_within_the_limit_is_untouched():
    exact = "a" * (MAX_NAME_BYTES - len(".mkv"))
    built = build_new_path(SOURCE, "{n}", {"n": exact})
    assert built.name == exact + ".mkv"
    assert len(built.name.encode("utf-8")) == MAX_NAME_BYTES


def test_pathological_extension_does_not_corrupt_the_name():
    """An extension longer than the budget makes `reserve` exceed it. Without
    the max(0, …) clamp, `raw[:budget]` becomes a NEGATIVE slice and silently
    chops bytes off the end of the title instead of truncating to nothing —
    e.g. "Normal Title Padded…" would come back as "Normal Title Padded To Be".
    """
    title = "Normal Title Padded Out To Be Long Enough"          # 41 bytes
    weird_source = Path("/media/movies/source." + "e" * 260)     # reserve > budget
    built = build_new_path(weird_source, "{n}", {"n": title})

    stem = built.name[: -len(weird_source.suffix)]
    assert stem == "", f"negative slice leaked a chopped title: {stem!r}"
    assert stem not in (title[:25], title[:30]), "must not be a truncated fragment"


# ── truncate_component itself ─────────────────────────────────────────────

def test_truncate_component_reserves_room_for_a_suffix():
    name = "x" * 300
    reserved = truncate_component(name, reserve=len(".en.srt".encode("utf-8")))
    assert len(reserved.encode("utf-8")) + len(".en.srt") <= MAX_NAME_BYTES


def test_truncate_component_trims_a_trailing_dot_exposed_by_the_cut():
    name = "y" * (MAX_NAME_BYTES - 1) + "." + "z" * 10
    assert not truncate_component(name).endswith(".")


def test_truncate_component_is_a_noop_below_the_limit():
    assert truncate_component("short name") == "short name"


# ── Template behavior the rename path depends on ──────────────────────────

def test_empty_bindings_collapse_instead_of_leaving_brackets():
    out = apply_template("{n} ({y}) [{edition}]", {"n": "Movie", "y": 2024, "edition": ""})
    assert out == "Movie (2024)"


def test_empty_id_hint_does_not_leave_a_dangling_prefix():
    out = apply_template("{n} [imdbid-{imdbid}]", {"n": "Movie", "imdbid": ""})
    assert out == "Movie"


@pytest.mark.parametrize("alias, canonical", [
    ("{name}", "{n}"), ("{year}", "{y}"), ("{title}", "{t}"), ("{quality}", "{vf}"),
])
def test_friendly_aliases_resolve_to_the_same_output(alias, canonical):
    bindings = {"n": "Movie", "y": 2024, "t": "Episode", "vf": "1080p"}
    assert apply_template(alias, bindings) == apply_template(canonical, bindings)


# ── F3: the {partN} token collapses for single-file releases ──────────────

def test_part_token_renders_and_collapses():
    assert apply_template("{n} ({y}){partN}",
                          {"n": "Movie", "y": 2010, "partN": " - Part 2"}) == "Movie (2010) - Part 2"
    assert apply_template("{n} ({y}){partN}",
                          {"n": "Movie", "y": 2010, "partN": ""}) == "Movie (2010)"


def test_two_parts_of_one_film_get_distinct_paths():
    """The whole point: identical bindings apart from the part number must no
    longer produce identical destinations."""
    template = TEMPLATES["movie"]
    first = apply_template(template, {"n": "Movie", "y": 2010, "partN": " - Part 1"})
    second = apply_template(template, {"n": "Movie", "y": 2010, "partN": " - Part 2"})
    assert first != second
    assert first == "Movie (2010)/Movie (2010) - Part 1"


# ── F21: the token table is the single source ────────────────────────────
#
# Three hand-maintained lists (formatter docstring, app.js, README) is how
# {e00} came to work but be undocumented, and {quality} to be documented in
# the UI and nowhere else.

FULL_BINDINGS = {
    "n": "Breaking Bad", "y": 2008, "s": 1, "e": 5, "e_end": 6, "t": "Pilot",
    "absolute": 42, "d": "2008-01-20", "source": "WEB-DL", "vf": "1080p",
    "group": "GROUP", "codec": "x265", "audio": "DTS-HD", "edition": "Extended",
    "part": 2, "partN": " - Part 2", "id": 1396, "tmdbid": 1396,
    "collection": "Iron Man Collection", "collectionN": "Iron Man Collection/",
    "imdbid": "tt0903747", "artist": "Radiohead", "album": "OK Computer",
    "track": "03", "albumartist": "Various Artists", "disc": 2,
    "discN": "Disc 2/",
}


@pytest.mark.parametrize("token", [t["name"] for t in TOKENS])
def test_every_documented_token_actually_renders(token):
    """A token in the table that binds to nothing is worse than an undocumented
    one: the palette invites the user to paste it and it silently vanishes."""
    assert apply_template(token, FULL_BINDINGS) != ""


@pytest.mark.parametrize("name, template", sorted(TEMPLATES.items()))
def test_shipped_templates_use_only_known_tokens(name, template):
    assert unknown_tokens(template) == []


def test_unknown_tokens_names_the_typo():
    assert unknown_tokens("{n} {episode}") == ["episode"]
    assert unknown_tokens("{n} ({y}){partN}") == []
    assert unknown_tokens("") == []


def test_the_table_has_no_duplicates_and_is_well_formed():
    names = [t["name"] for t in TOKENS]
    assert len(names) == len(set(names))
    assert len(KNOWN_TOKENS) == len(names)
    for token in TOKENS:
        assert token["name"].startswith("{") and token["name"].endswith("}")
        assert token["description"] and token["example"]
        assert token["kind"] in {"all", "series", "video", "movie", "music"}


def test_the_readme_table_is_in_sync_with_the_code():
    """tools/gen_token_table.py writes it; this fails the build if someone adds
    a token and forgets to re-run it — the drift this feature exists to end."""
    import subprocess
    root = Path(__file__).resolve().parent.parent
    generated = subprocess.run(
        [sys.executable, str(root / "tools" / "gen_token_table.py")],
        capture_output=True, text=True, cwd=str(root), check=True).stdout.strip()
    readme = (root / "README.md").read_text(encoding="utf-8")
    start = readme.index("<!-- tokens:start -->") + len("<!-- tokens:start -->")
    assert readme[start:readme.index("<!-- tokens:end -->")].strip() == generated


# ── F9: the {collection} folder level appears only for franchise films ────

def test_collection_nests_a_franchise_film_one_level_deeper():
    template = "{collectionN}{n} ({y})/{n} ({y})"
    assert apply_template(template, {"n": "Iron Man", "y": 2008,
                                     "collectionN": "Iron Man Collection/"}) == \
        "Iron Man Collection/Iron Man (2008)/Iron Man (2008)"


def test_a_standalone_film_gains_no_folder_level():
    """The same template must serve both — otherwise a library needs two."""
    template = "{collectionN}{n} ({y})/{n} ({y})"
    assert apply_template(template, {"n": "Inception", "y": 2010, "collectionN": ""}) == \
        "Inception (2010)/Inception (2010)"


def test_the_bare_collection_token_renders_the_name_only():
    assert apply_template("{collection}", {"collection": "James Bond Collection"}) == \
        "James Bond Collection"
    assert apply_template("{n} ({y}) [{collection}]",
                          {"n": "Inception", "y": 2010, "collection": ""}) == "Inception (2010)"


# ── FIX-021: the template owns the separators, metadata owns the text ────
#
# apply_template substituted values into the template and build_new_path then
# split the WHOLE string on "/", so a provider's slash became structure: the
# artist AC/DC rendered as two directories, and a film called Face/Off as two
# levels of wrongness. Values are now substituted per component, and a slash
# inside a value is part of a name.

from app.core.formatter import (   # noqa: E402
    EmptyName, PATH_TOKENS, SEPARATOR_REPLACEMENT, sanitize_filename,
)

MUSIC_SOURCE = Path("/media/music/track.flac")
LIBRARY = Path("/library")


def built(template, bindings, source=SOURCE, base=LIBRARY):
    return components(build_new_path(source, template, bindings, base), base)


def test_an_artist_with_a_slash_is_one_directory():
    """R10, which the music template reaches on the way to every album."""
    parts = built(TEMPLATES["music"],
                  {"artist": "AC/DC", "album": "Back in Black",
                   "track": "01", "title": "Hells Bells"},
                  source=MUSIC_SOURCE)

    assert parts == ("AC-DC", "Back in Black", "01 - Hells Bells.flac")


@pytest.mark.parametrize("value, expected", [
    ("AC/DC", "AC-DC"),
    ("Face/Off", "Face-Off"),
    ("AC\\DC", "AC-DC"),            # a backslash means the same thing
    ("A//B", "A-B"),                # a run of them is one separator
    ("/leading", "leading"),         # the strip at the end of apply_template
])
def test_a_separator_inside_a_value_is_part_of_the_name(value, expected):
    assert built("{n} ({y})/{n} ({y})", {"n": value, "y": 2001})[0] == f"{expected} (2001)"


def test_an_episode_title_with_a_slash_does_not_create_a_folder():
    parts = built("{n}/{s00e00} - {t}",
                  {"n": "Show", "t": "Him/Her", "s": 1, "e": 1})
    assert parts == ("Show", "S01E01 - Him-Her.mkv")


@pytest.mark.parametrize("name", ["/etc/passwd", "../../etc/passwd", "..", "."])
def test_metadata_cannot_add_levels_or_escape_the_base(name):
    parts = built("{n} ({y})/{n} ({y})", {"n": name, "y": 2001})

    assert len(parts) == 2, f"{name!r} produced {parts}"
    assert not any(part in ("", ".", "..") for part in parts)
    assert build_new_path(SOURCE, "{n} ({y})/{n} ({y})",
                          {"n": name, "y": 2001}, LIBRARY).is_relative_to(LIBRARY)


def test_the_separator_a_user_types_still_splits():
    """The other half of the rule: template structure is untouched."""
    assert built("{artist}/{album}/{track}",
                 {"artist": "Radiohead", "album": "OK Computer", "track": "03"},
                 source=MUSIC_SOURCE) == ("Radiohead", "OK Computer", "03.flac")


def test_only_the_n_tokens_may_add_a_level():
    """Two tokens exist to add exactly one folder — {collectionN} for a
    franchise, {discN} for a multi-disc release. Every other token is text,
    and a slash inside it is part of a name."""
    assert PATH_TOKENS == {"collectionN", "discN"}


def test_the_collection_token_nests_a_franchise_film():
    parts = built("{collectionN}{n} ({y})/{n} ({y})",
                  {"n": "Iron Man", "y": 2008, "collectionN": "Iron Man Collection/"})

    assert parts == ("Iron Man Collection", "Iron Man (2008)", "Iron Man (2008).mkv")


def test_the_disc_token_nests_only_a_multi_disc_release():
    """The whole point of the N form: disc 2 of a double album gets its own
    folder, and a single-disc album is not buried in a "Disc 1" nobody asked
    for — the binding is simply empty there."""
    multi = built("{albumartist}/{album}/{discN}{track} - {title}",
                  {"albumartist": "Radiohead", "album": "OK Computer",
                   "discN": "Disc 2/", "track": "01", "title": "Polyethylene"})
    single = built("{albumartist}/{album}/{discN}{track} - {title}",
                   {"albumartist": "Radiohead", "album": "OK Computer",
                    "discN": "", "track": "01", "title": "Airbag"})

    assert multi == ("Radiohead", "OK Computer", "Disc 2", "01 - Polyethylene.mkv")
    assert single == ("Radiohead", "OK Computer", "01 - Airbag.mkv")


def test_a_standalone_film_is_not_nested_by_the_collection_token():
    assert built("{collectionN}{n} ({y})/{n} ({y})",
                 {"n": "Memento", "y": 2000, "collectionN": ""}) == \
        ("Memento (2000)", "Memento (2000).mkv")


def test_a_slash_in_a_collection_name_is_still_text():
    """The token's own value may add ONE level — the trailing slash main.py
    appends — not however many the franchise name happens to contain."""
    parts = built("{collectionN}{n} ({y})/{n} ({y})",
                  {"n": "Film", "y": 2001, "collectionN": "AC/DC Films/"})

    assert parts == ("AC-DC Films", "Film (2001)", "Film (2001).mkv")


# ── a template that names nothing is refused, not pointed at a folder ────

@pytest.mark.parametrize("template, bindings", [
    ("{episode}", {"n": "Show"}),           # a typo: unknown token
    ("{edition}", {"n": "Show"}),           # a real token with no value here
    ("{n}", {"n": ""}),                      # nothing to say
    ("   ", {"n": "Show"}),
    ("/", {"n": "Show"}),
])
def test_a_template_that_produces_no_name_is_refused(template, bindings):
    """It used to return the destination DIRECTORY as the new path, which then
    failed the rename with "a folder already exists there"."""
    with pytest.raises(EmptyName) as raised:
        build_new_path(SOURCE, template, bindings, LIBRARY)

    assert "produced no filename" in str(raised.value)
    assert SOURCE.name in str(raised.value)


def test_a_template_whose_last_component_is_empty_still_names_the_file():
    """"{n}/{t}" with an unusable title degrades to the part that HAS a value,
    rather than targeting the folder it would have created."""
    assert built("{n}/{t}", {"n": "Show", "t": ""}) == ("Show.mkv",)


def test_a_name_that_sanitizes_to_nothing_is_refused():
    assert sanitize_filename("???") == ""
    with pytest.raises(EmptyName):
        build_new_path(SOURCE, "{n}", {"n": "???"}, LIBRARY)


# ── the byte budget, now that values cannot split components ─────────────

def test_a_cjk_name_with_a_separator_fits_one_component():
    """A long CJK value used to be able to slip past the per-component limit
    by splitting itself into two components."""
    half = "字" * 120
    parts = built("{n} ({y})/{n} ({y})", {"n": f"{half}/{half}", "y": 2024})

    assert len(parts) == 2
    for part in parts:
        assert len(part.encode("utf-8")) <= MAX_NAME_BYTES, part
    assert SEPARATOR_REPLACEMENT in parts[0] or len(parts[0].encode("utf-8")) == MAX_NAME_BYTES


# ── FIX-021: a hand-typed name goes through the same rules ───────────────
#
# The browser had its own sanitizer, its own 200-CHARACTER cap and its own
# idea of where the file goes (always the source folder), so a hand-named file
# ignored the chosen Destination and a 200-character CJK name — about 600
# bytes — was previewed happily and then failed the rename. POST /api/name is
# the one answer, from the code that builds every other name.

from fastapi.testclient import TestClient      # noqa: E402

from conftest import LOOPBACK_BASE_URL, LOOPBACK_CLIENT          # noqa: E402

import app.main as main                         # noqa: E402


@pytest.fixture
def named(tmp_path):
    """Ask the endpoint for a name, with a real file to name."""
    source = tmp_path / "in" / "ugly.release.name.mkv"
    source.parent.mkdir()
    source.write_bytes(b"\0")
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    def ask(stem, **extra):
        return client.post("/api/name", json={"original": str(source),
                                              "stem": stem, **extra})
    ask.source = source
    ask.library = tmp_path / "library"
    ask.library.mkdir()
    return ask


def test_a_hand_typed_name_keeps_the_extension(named):
    body = named("Breaking Bad - S01E01").json()

    assert body["new_name"] == "Breaking Bad - S01E01.mkv"
    assert body["new_path"] == str(named.source.parent / body["new_name"])
    assert body["truncated"] is False and body["sanitized"] is False


def test_a_long_cjk_name_is_cut_to_the_byte_budget(named):
    body = named("字" * 200).json()

    assert body["truncated"] is True
    assert len(Path(body["new_name"]).stem.encode("utf-8")) <= body["limit_bytes"]
    assert len(body["new_name"].encode("utf-8")) <= MAX_NAME_BYTES
    assert body["new_name"].endswith(".mkv")
    # The old 200-CHARACTER cap let this through at ~600 bytes.
    assert len(("字" * 200).encode("utf-8")) > MAX_NAME_BYTES


def test_characters_a_filename_cannot_hold_are_reported_not_hidden(named):
    body = named('Show: "Pilot" <1/2>').json()

    assert body["sanitized"] is True
    assert not set(body["new_name"]) & set('<>:"/\\|?*')


def test_a_name_that_is_only_forbidden_characters_is_refused(named):
    response = named("???")

    assert response.status_code == 422
    assert "empty once the characters" in response.json()["detail"]


def test_the_chosen_destination_is_honoured(named):
    """The browser forced the source folder, so a hand-named file quietly
    stayed put while every matched file moved."""
    body = named("Movie (2001)", output_dir=str(named.library), action="move").json()

    assert body["new_path"] == str(named.library / "Movie (2001).mkv")


def test_rename_in_place_ignores_a_destination(named):
    """That action never leaves the file's folder — that is what it means."""
    body = named("Movie (2001)", output_dir=str(named.library), action="rename").json()

    assert body["new_path"] == str(named.source.parent / "Movie (2001).mkv")


def test_an_unknown_action_is_refused(named):
    assert named("Movie", action="teleport").status_code == 422


def test_a_file_outside_the_allowed_roots_is_refused(named, monkeypatch):
    """The deployment path policy applies here like everywhere else — a
    no-op unless the flag is set (FIX-008)."""
    monkeypatch.setenv("CINESORT_BROWSE_ROOTS", str(named.library))
    monkeypatch.setenv("CINESORT_SCOPE_TO_BROWSE_ROOTS", "1")

    assert named("Movie").status_code == 403
    # And the destination is checked too, not just the source.
    inside = named("Movie", output_dir="/etc")
    assert inside.status_code == 403


def test_the_live_preview_says_when_a_template_names_nothing():
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)

    empty = client.post("/api/preview-template",
                        json={"template": "{episode}", "sample": {}}).json()
    assert empty["empty"] is True
    assert empty["unknown"] == ["episode"]

    fine = client.post("/api/preview-template",
                       json={"template": "{n} ({y})", "sample": {}}).json()
    assert fine["empty"] is False


# ── CS-004: a range is only written when it runs forwards ────────────────

@pytest.mark.parametrize("episode, episode_end, expected", [
    (2, 4, "S01E02-E04"),
    (2, 2, "S01E02"),
    (2, None, "S01E02"),
    (5, 3, "S01E05"),          # was "S01E05-E03", which names nothing
])
def test_a_range_is_rendered_only_when_it_runs_forwards(episode, episode_end, expected):
    from app.core.formatter import format_sxe

    assert format_sxe(1, episode, episode_end) == expected


def test_default_split_suffix_survives_long_movie_title():
    bindings = {"n": "界" * 100, "y": 2010, "partN": " - Part 2"}
    path = build_new_path(SOURCE, TEMPLATES["movie"], bindings)
    assert path.name.endswith(" - Part 2.mkv")
    assert len(path.name.encode()) <= MAX_NAME_BYTES
    assert not build_new_path(SOURCE, "{n}", bindings).name.endswith(" - Part 2.mkv")


def test_disc_preview():
    client = TestClient(main.app, base_url=LOOPBACK_BASE_URL, client=LOOPBACK_CLIENT)
    for total, folder in [(1, ""), (2, "Disc 1/"), ("bad", "")]:
        sample = {"media_type": "music", "track": 4, "title": "Orbit",
                  "tags": {"album_artist": "Nova", "disc": 1, "disc_total": total}}
        response = client.post("/api/preview-template", json={
            "template": "{albumartist}/{discN}{track} - {title}", "sample": sample})
        assert response.json()["preview"] == f"Nova/{folder}04 - Orbit"
