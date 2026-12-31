"""An offline set of known answers for matching — CS-001.

Each case in tests/fixtures/matching/corpus.json is a few empty files, a
synthetic provider catalogue and two answers: the one CineSort SHOULD give
(`expected`) and, where it differs, the one it gives today (`baseline`), with
the roadmap item that owns the difference. The real scanner, detector, matcher
and watch worker run; only the providers and the rename worker are replaced.

Three guarantees:
  * today's answers are reproduced exactly, so a behaviour change is noticed;
  * every desired answer that is not met yet is a strict expected failure on
    that one field — fixing it turns the marker into a failure until the
    `baseline` entry is deleted, and nothing else may fail quietly;
  * the answers do not depend on the order the cases or their files arrive in.

Nothing here reads a real library, saved keys, watch rules or history: every
case gets its own data directory and the module-level state is reset around it.
"""

import asyncio
import json
import re
import sys
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.api.musicbrainz import (                       # noqa: E402
    MBMedium, MBRecording, MBRelease, MBTrack,
)
from app.api.omdb import OMDbResult                      # noqa: E402
from app.api.tmdb import TMDbEpisode, TMDbResult         # noqa: E402
from app.api.tvmaze import TVMazeEpisode, TVMazeShow     # noqa: E402
from app.core.cache import provider_cache                # noqa: E402
from app.core import decision                            # noqa: E402
from app.core.history import RenameHistory               # noqa: E402
from app.core.watches import _clean                      # noqa: E402
import app.main as main                                  # noqa: E402

CORPUS = json.loads((Path(__file__).parent / "fixtures" / "matching" / "corpus.json")
                    .read_text(encoding="utf-8"))
CATALOGUES = CORPUS["catalogues"]
CASES = CORPUS["cases"]

REVIEW_FLOOR = 0.6
WATCH = "watch"
SCORE_DIGITS = 3
DEFAULT_TEMPLATE = "{n}"
# Lookups that name a record by its identifier rather than searching for it.
ID_LOOKUPS = frozenset({"tmdb.find_by_imdb_id", "omdb.get_by_imdb_id",
                        "tvmaze.lookup_by_imdb", "musicbrainz.lookup_recording"})
# Calls that fetch the detail of a record the matcher has already chosen; they
# say nothing about how it was found.
FOLLOW_UPS = frozenset({"tmdb.get_tv_details", "tmdb.get_tv_season",
                        "tmdb.get_tv_external_ids", "tmdb.get_movie_details",
                        "tvmaze.get_episodes", "tvmaze.get_show"})


# ── synthetic providers ──────────────────────────────────────────────────

def _words(text: str) -> set:
    return set(re.findall(r"\w+", (text or "").lower()))


def _found(query: str, year, entry: dict) -> bool:
    """A deliberately plain search: every query word is in a title, and a year
    filter excludes other years — which is how a year search comes back empty
    for a title that exists under a different year."""
    titles = (entry.get("title"), entry.get("original_title"))
    if not any(_words(query) <= _words(title) for title in titles if title):
        return False
    return year is None or entry.get("year") == year


class Provider:
    """What every fake shares: its slice of the catalogue, a call log, and the
    ability to be down."""

    name = ""

    def __init__(self, catalogue: dict, calls: list):
        self.data = catalogue.get(self.name) or {}
        self.calls = calls
        self.enabled = True

    def called(self, method: str) -> None:
        self.calls.append(f"{self.name}.{method}")
        if self.data.get("unavailable"):
            raise httpx.ConnectError("the synthetic provider is switched off")

    def shows(self) -> list:
        return self.data.get("shows") or []

    def movies(self) -> list:
        return self.data.get("movies") or []

    def show(self, show_id) -> dict:
        return next(s for s in self.shows() if s["id"] == show_id)

    def movie(self, movie_id) -> dict:
        return next(m for m in self.movies() if m["id"] == movie_id)

    async def close(self):
        return None


class FakeTMDb(Provider):
    name = "tmdb"

    @staticmethod
    def _result(entry: dict, media_type: str) -> TMDbResult:
        return TMDbResult(id=entry["id"], title=entry["title"], year=entry.get("year"),
                          media_type=media_type,
                          original_title=entry.get("original_title", ""))

    async def search_movie(self, query, year=None):
        self.called("search_movie")
        return [self._result(m, "movie") for m in self.movies() if _found(query, year, m)]

    async def search_tv(self, query, year=None):
        self.called("search_tv")
        return [self._result(s, "tv") for s in self.shows() if _found(query, year, s)]

    async def get_tv_details(self, tv_id):
        self.called("get_tv_details")
        show = self.show(tv_id)
        # As the real call answers: the ids elsewhere ride along (CS-009).
        return {"name": show["title"], "first_air_date": f"{show['year']}-01-01",
                "seasons": [{"season_number": int(number)} for number in show["seasons"]],
                "external_ids": {"imdb_id": show.get("imdb_id")}}

    async def get_tv_season(self, tv_id, season):
        self.called("get_tv_season")
        return [TMDbEpisode(season=season, episode=e["episode"], title=e["title"],
                            air_date=e.get("air_date"))
                for e in self.show(tv_id)["seasons"][str(season)]]

    async def get_tv_external_ids(self, tv_id):
        self.called("get_tv_external_ids")
        return {"imdb_id": self.show(tv_id).get("imdb_id")}

    async def get_movie_details(self, movie_id):
        self.called("get_movie_details")
        movie = self.movie(movie_id)
        return {"id": movie["id"], "title": movie["title"], "imdb_id": movie.get("imdb_id"),
                "release_date": f"{movie['year']}-01-01"}

    async def find_by_imdb_id(self, imdb_id):
        self.called("find_by_imdb_id")
        return {
            "movie_results": [{"id": m["id"], "title": m["title"],
                               "release_date": f"{m['year']}-01-01"}
                              for m in self.movies() if m.get("imdb_id") == imdb_id],
            "tv_results": [{"id": s["id"], "name": s["title"],
                            "first_air_date": f"{s['year']}-01-01"}
                           for s in self.shows() if s.get("imdb_id") == imdb_id],
        }


class FakeOMDb(Provider):
    name = "omdb"

    @staticmethod
    def _result(entry: dict) -> OMDbResult:
        return OMDbResult(imdb_id=entry["imdb_id"], title=entry["title"],
                          year=entry.get("year"))

    async def search_movie(self, query, year=None):
        self.called("search_movie")
        return [self._result(m) for m in self.movies() if _found(query, year, m)]

    async def get_by_imdb_id(self, imdb_id):
        self.called("get_by_imdb_id")
        hits = [m for m in self.movies() if m.get("imdb_id") == imdb_id]
        return self._result(hits[0]) if hits else None


class FakeTVmaze(Provider):
    name = "tvmaze"

    @staticmethod
    def _show(entry: dict) -> TVMazeShow:
        return TVMazeShow(id=entry["id"], name=entry["title"], year=entry.get("year"),
                          genres=[], imdb_id=entry.get("imdb_id"))

    async def search_shows(self, query):
        self.called("search_shows")
        return [self._show(s) for s in self.shows() if _found(query, None, s)]

    async def get_show(self, show_id):
        self.called("get_show")
        return self._show(self.show(show_id))

    async def get_episodes(self, show_id):
        self.called("get_episodes")
        return [TVMazeEpisode(season=int(number), episode=e["episode"], title=e["title"],
                              air_date=e.get("air_date"))
                for number, episodes in self.show(show_id)["seasons"].items()
                for e in episodes]

    async def lookup_by_imdb(self, imdb_id):
        self.called("lookup_by_imdb")
        hits = [s for s in self.shows() if s.get("imdb_id") == imdb_id]
        return self._show(hits[0]) if hits else None


class FakeMusicBrainz(Provider):
    name = "musicbrainz"

    def _recordings(self) -> list:
        return [MBRecording(**entry) for entry in self.data.get("recordings") or []]

    async def search_recording(self, artist, title, limit=10):
        self.called("search_recording")
        return [r for r in self._recordings()
                if _words(title) <= _words(r.title)
                and (not artist or artist.lower() == r.artist.lower())]

    async def lookup_recording(self, recording_id):
        self.called("lookup_recording")
        hits = [r for r in self._recordings() if r.recording_id == recording_id]
        return hits[0] if hits else None

    def _releases(self) -> list:
        """Editions, each one disc: {"id", "title", "artist", "year",
        "tracks": [{"title", "recording_id"}]}."""
        return [MBRelease(
            id=entry["id"], title=entry["title"], artist=entry["artist"],
            year=entry.get("year"), track_count=len(entry["tracks"]), formats="CD",
            media=[MBMedium(position=1, format="CD", track_count=len(entry["tracks"]),
                            tracks=[MBTrack(position=index, number=str(index),
                                            title=track["title"],
                                            recording_id=track.get("recording_id"))
                                    for index, track in enumerate(entry["tracks"], start=1)])])
            for entry in self.data.get("releases") or []]

    async def search_releases(self, artist, album, limit=10):
        self.called("search_releases")
        return [release for release in self._releases()
                if release.title.lower() == (album or "").lower()]

    async def get_release(self, release_id):
        self.called("get_release")
        return next((release for release in self._releases() if release.id == release_id), None)


# ── one case, run in isolation ───────────────────────────────────────────

def _reset_shared_state() -> None:
    provider_cache.clear()
    main._watch_state.clear()
    main._watch_log.clear()
    main._watch_status.clear()


@contextmanager
def isolated(case: dict, root: Path):
    """The case's own providers, data directory, history and rename recorder.
    Yields (provider call log, submitted source/destination pairs)."""
    calls: list = []
    renamed: list = []
    catalogue = CATALOGUES[case["catalogue"]]

    def record_rename(ops, action, batch_id, progress, *args, **kwargs):
        renamed.extend((op["original"], op["new_path"]) for op in ops)
        return [{"original": op["original"], "new_path": op["new_path"],
                 "success": True} for op in ops], []

    history_store = root / "history.json"
    history_store.write_text("[]", encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CINESORT_DATA_DIR", str(root / "data"))
        patch.setenv("CINESORT_REVIEW_CONFIDENCE", str(REVIEW_FLOOR))
        patch.delenv("CINESORT_SCOPE_TO_BROWSE_ROOTS", raising=False)
        patch.setattr(main, "history", RenameHistory(history_store))
        patch.setattr(main, "tmdb", FakeTMDb(catalogue, calls))
        patch.setattr(main, "omdb", FakeOMDb(catalogue, calls))
        patch.setattr(main, "tvmaze", FakeTVmaze(catalogue, calls))
        patch.setattr(main, "mb", FakeMusicBrainz(catalogue, calls))
        patch.setattr(main, "_rename_sync", record_rename)
        _reset_shared_state()
        try:
            yield calls, renamed
        finally:
            _reset_shared_state()


def _create_files(library: Path, relative_paths: list) -> None:
    for relative in relative_paths:
        target = library / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"")


def _watched(case: dict, library: Path, renamed: list) -> dict:
    """Run the watch worker until the files have settled; capture what the
    matcher answered on the way."""
    answered: dict = {}
    real_match = main._match_files_impl

    async def capturing_match(request, progress=None, **kwargs):
        answered.update(await real_match(request, progress=progress, **kwargs))
        return answered

    destination = library.parent / "organized" if case.get("separate_destination") else None
    if destination:
        destination.mkdir()
    rule = _clean({"folder": str(library), "template": case.get("template", DEFAULT_TEMPLATE),
                   "output_dir": str(destination) if destination else "",
                   "datasource": case["datasource"], "action": "move"}, check_fs=False)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(main, "_match_files_impl", capturing_match)
        for _ in range(main._watch_settle_polls() + 1):
            asyncio.run(main._watch_one(rule))
    submitted = {str(Path(src).resolve()): dest for src, dest in renamed}
    if len(submitted) != len(renamed):
        raise ValueError("duplicate submitted source")
    return {**answered, "automatic": set(submitted), "submitted": submitted}


def _matched(case: dict, library: Path, relative_paths: list) -> dict:
    """Scan, then match in the order the fixture lists the files."""
    scanned = {Path(f["path"]).resolve(): f
               for f in main._scan_dir_sync(str(library), True, {"seen": 0, "media": 0})["files"]}
    files = [scanned[(library / relative).resolve()] for relative in relative_paths]
    request = main.MatchRequest(files=files, datasource=case["datasource"],
                                template=case.get("template", DEFAULT_TEMPLATE))
    answered = asyncio.run(main._match_files_impl(request, progress={}))
    prompted = {path for selection in answered.get("selections") or []
                for path in _paths_of(selection)}
    # The gate every unattended path uses (app/core/decision.py), not a
    # reading of the score: a match can be held at 1.00.
    automatic = {str(Path(r["original"]).resolve()) for r in answered["results"]
                 if decision.eligible(r, REVIEW_FLOOR)
                 and str(Path(r["original"]).resolve()) not in prompted}
    return {**answered, "automatic": automatic}


def _paths_of(selection: dict) -> list:
    return [str(Path(f["path"] if isinstance(f, dict) else f).resolve())
            for f in selection.get("group_files") or []]


def _episodes(result: dict) -> list:
    """Every [season, episode] the proposed name claims. Read from the naming
    record, because that — not the match metadata — is where a range lives."""
    named = (result.get("naming") or {}).get("bindings") or {}
    if "s" not in named or "e" not in named:
        return []
    last = named.get("e_end") or named["e"]
    return [[named["s"], number] for number in range(named["e"], last + 1)]


def _provider_id(metadata: dict):
    return metadata.get("tmdbid") or metadata.get("imdbid") or metadata.get("show_id") or None


def _looked_up_by(calls: list) -> str:
    finding = [call for call in calls if call not in FOLLOW_UPS]
    if not finding:
        return "nothing"
    return "id" if finding[0] in ID_LOOKUPS else "title"


def _row(result: dict, answered: dict, calls: list) -> dict:
    """One file's answer, in the fixture's vocabulary."""
    path = str(Path(result["original"]).resolve())
    metadata = result.get("metadata") or {}
    prompted = {p for selection in answered.get("selections") or [] for p in _paths_of(selection)}
    return {
        "automatic": path in answered["automatic"],
        "matched": bool(result.get("matched")),
        "prompt": path in prompted,
        "provider": metadata.get("datasource"),
        "id": _provider_id(metadata),
        **{key: metadata.get(key) for key in
           ("recording_id", "release_id", "disc", "track", "album", "artist")},
        "episodes": _episodes(result),
        # The name the file would get: a right record under a wrong name is
        # still a wrong destination.
        "name": result.get("new_name"),
        "score": round(result.get("score") or 0, SCORE_DIGITS),
        "looked_up_by": _looked_up_by(calls),
        "failed_providers": sorted(answered.get("source_errors") or {}),
        "reason_codes": result.get("reason_codes") or [],
    }


def observe(case: dict, root: Path, reverse_files: bool = False) -> dict:
    """Today's answer for every file of `case`, keyed by its relative path."""
    relative_paths = list(case["rows"])
    if reverse_files:
        relative_paths.reverse()
    library = root / "library"
    library.mkdir(parents=True)
    _create_files(library, relative_paths)
    with isolated(case, root) as (calls, renamed):
        answered = (_watched(case, library, renamed) if case["run"] == WATCH
                    else _matched(case, library, relative_paths))
    return _index_answers(case, library, answered, calls)


def _index_answers(case, library, answered, calls):
    results = answered.get("results") or []
    sources = [str(Path(r["original"]).resolve()) for r in results]
    expected = sorted(str((library / p).resolve()) for p in case["rows"])
    if sorted(sources) != expected:
        raise ValueError("every file must get exactly one answer")
    submitted = answered.get("submitted", {})
    if set(submitted) - set(sources):
        raise ValueError("unexpected submitted source")
    rows = {}
    destinations = set()
    for source, result in zip(sources, results):
        row = _row(result, answered, calls)
        row["submitted"] = source in submitted
        if row["automatic"]:
            target = Path(submitted.get(source, result["new_path"])).resolve()
            if target in destinations:
                raise ValueError("duplicate destination")
            destinations.add(target)
            row["destination"] = target.relative_to(library.parent.resolve()).as_posix()
            if target != Path(result["new_path"]).resolve():
                raise ValueError("submitted destination differs from the match")
        rows[str(Path(source).relative_to(library.resolve()))] = row
    return rows


# ── the tests ────────────────────────────────────────────────────────────

def _todays_answer(row: dict) -> dict:
    return {**row["expected"], **row.get("baseline", {})}


ROWS = [pytest.param(case, path, id=f"{case['id']}:{path}")
        for case in CASES for path in case["rows"]]

PENDING = [pytest.param(case, path, field,
                        id=f"{case['id']}:{path}:{field}",
                        marks=pytest.mark.xfail(
                            strict=True, raises=AssertionError,
                            reason=f"{case['owner']} — {case['rows'][path]['reason']}"))
           for case in CASES for path, row in case["rows"].items()
           for field in row.get("baseline", {}) if field in row["expected"]]


@pytest.mark.parametrize("case, path", ROWS)
def test_todays_answer_is_reproduced(case, path, tmp_path):
    """Controls pass as they are; a documented wrong answer is still the
    wrong answer the roadmap describes, not a different one."""
    observed = observe(case, tmp_path)[path]
    today = _todays_answer(case["rows"][path])

    assert {field: observed[field] for field in today} == today


@pytest.mark.parametrize("case, path, field", PENDING)
def test_the_desired_answer(case, path, field, tmp_path):
    """One field of one file that the owning roadmap item has to change."""
    observed = observe(case, tmp_path)[path]

    assert observed[field] == case["rows"][path]["expected"][field]


def _all_answers(cases: list, root: Path, reverse_files: bool) -> dict:
    return {case["id"]: observe(case, root / case["id"], reverse_files) for case in cases}


def test_the_order_of_cases_and_files_changes_no_answer(tmp_path):
    forward = _all_answers(CASES, tmp_path / "forward", reverse_files=False)
    backward = _all_answers(list(reversed(CASES)), tmp_path / "backward", reverse_files=True)

    assert backward == forward


def test_every_case_names_its_owner_and_every_difference_has_a_reason():
    for case in CASES:
        differs = any(row.get("baseline") for row in case["rows"].values())
        assert differs == bool(case.get("owner")), case["id"]
        for path, row in case["rows"].items():
            assert row["reason"], f"{case['id']}:{path}"
            assert set(row.get("baseline", {})) & set(row["expected"]) or not row.get("baseline"), \
                f"{case['id']}:{path} has a baseline that contradicts nothing"
