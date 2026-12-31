"""The workloads from the roadmap's speed table, on synthetic catalogues.

Each function builds its own library under `root`, runs the real scan,
matcher, watch worker or planner, and returns:

  decisions  what was decided per file (so two runs can be compared)
  counts     the meter's operation counts, prefixed by stage where there are stages
  peak_in_flight
  stages     seconds per stage, for the runner — never asserted by a test

`WORKLOADS` lists them with the size the speed table used and a small size
for the determinism test.
"""

import asyncio
import json
import time
from itertools import product
from pathlib import Path

from app.core import capacity
from app.core.aliases import aliases_file, context_key
from app.core.renamer import RenameAction
from app.core.watches import _clean as clean_rule
import app.main as main

from . import harness
from .harness import Meter, create_files, decisions, environment, match, scan

SHOW_ID = 1001
SHOW = "Orbit"
ARTIST = "The Lanterns"
ALBUM = "Low Tide"
FIRST_WORDS = ("Amber", "Birch", "Cobalt", "Dune", "Ember", "Fjord", "Glacier", "Harbor",
               "Indigo", "Juniper", "Kelp", "Lagoon", "Meadow", "Nimbus", "Opal", "Prairie",
               "Quartz", "Reef", "Summit", "Tundra", "Umber", "Vale", "Willow", "Zephyr", "Yarrow")
SECOND_WORDS = ("Anthem", "Ballad", "Chorus", "Dirge", "Echo", "Fable", "Gospel", "Hymn",
                "Idyll", "Jingle", "Lament", "March", "Nocturne", "Overture", "Psalm",
                "Refrain", "Sonata", "Tango", "Waltz", "Vesper")


def titles(count: int) -> list:
    """`count` two-word titles that share no pair, so a search finds one."""
    return [f"{first} {second}" for first, second in product(FIRST_WORDS, SECOND_WORDS)][:count]


def show_catalogue(seasons: int, per_season: int) -> dict:
    return {"tmdb": {"shows": [{
        "id": SHOW_ID, "title": SHOW, "year": 2000, "imdb_id": "tt9000001",
        "seasons": {str(season): [{"episode": number, "title": f"Part {season}-{number}"}
                                  for number in range(1, per_season + 1)]
                    for season in range(1, seasons + 1)}}]}}


def film_catalogue(names: list, on_both: bool = True) -> dict:
    """Films on TMDb, and — unless `on_both` is off — the same films on OMDb,
    which is what makes each one need an identity check."""
    films = [{"id": 5000 + index, "title": name, "year": 1990 + index % 30,
              "imdb_id": f"tt{9100000 + index}"} for index, name in enumerate(names)]
    return {"tmdb": {"movies": films}, "omdb": {"movies": films if on_both else []}}


ALBUM_RELEASE_ID = "11111111-0000-4000-8000-000000000001"


def music_catalogue(names: list) -> dict:
    """Recordings, and the one album release that holds them all."""
    recordings = [
        {"artist": ARTIST, "title": name, "album": ALBUM, "track_no": index + 1,
         "year": 2012, "score": 100, "album_is_studio": True,
         "recording_id": f"00000000-0000-4000-8000-{index:012d}"}
        for index, name in enumerate(names)]
    release = {"id": ALBUM_RELEASE_ID, "title": ALBUM, "artist": ARTIST, "year": 2012,
               "tracks": [{"title": entry["title"], "recording_id": entry["recording_id"]}
                          for entry in recordings]}
    return {"musicbrainz": {"recordings": recordings, "releases": [release]}}


def _timed(stages: dict, name: str, action):
    started = time.perf_counter()
    value = action()
    stages[name] = time.perf_counter() - started
    return value


def _outcome(meter: Meter, stages: dict, decided: list) -> dict:
    return {"decisions": decided, **meter.report(), "stages": stages}


# ── 1. one explicit position, repeated across folders, on a cached big show ──

def explicit_position(root: Path, latency: float, files: int, seasons: int,
                      per_season: int, present: bool) -> dict:
    """30 files naming the same position of a 600-episode show, cache warm.
    Absent used to score every episode for every file."""
    episode = 3 if present else per_season + 79
    library, meter, stages = root / "library", Meter(), {}
    create_files(library, [f"{index:02d}/{SHOW}.S{seasons - 3:02d}E{episode:02d}.mkv"
                           for index in range(files)])
    with environment(show_catalogue(seasons, per_season), root, meter, latency):
        scanned = scan(library)
        meter.enter("warmup")
        match(scanned)
        meter.enter("measured")
        answer = _timed(stages, "match_warm", lambda: match(scanned))
    return _outcome(meter, stages, decisions(answer, library))


# ── 2. one episode of a 30-season show, cold then warm (the slow provider) ──

def season_fetch(root: Path, latency: float, seasons: int, per_season: int) -> dict:
    """Cold: every season is fetched to find one episode. Warm: nothing is."""
    library, meter, stages = root / "library", Meter(), {}
    create_files(library, [f"{SHOW}.S{seasons - 3:02d}E03.mkv"])
    with environment(show_catalogue(seasons, per_season), root, meter, latency):
        scanned = scan(library)
        meter.enter("cold")
        _timed(stages, "match_cold", lambda: match(scanned))
        meter.enter("warm")
        answer = _timed(stages, "match_warm", lambda: match(scanned))
    return _outcome(meter, stages, decisions(answer, library))


# ── 3. distinct films, both providers answering ─────────────────────────────

def distinct_films(root: Path, latency: float, films: int, on_both: bool = True) -> dict:
    """With `on_both`, every film is found by both providers and has to be
    proved the same film (one identity lookup each). Without, OMDb finds
    nothing: two searches a film and no identity lookup — the plain cost of
    asking two providers."""
    names = titles(films)
    library, meter, stages = root / "library", Meter(), {}
    create_files(library, [f"{name.replace(' ', '.')}.{1990 + index % 30}.mkv"
                           for index, name in enumerate(names)])
    with environment(film_catalogue(names, on_both), root, meter, latency):
        scanned = scan(library)
        answer = _timed(stages, "match_cold", lambda: match(scanned))
    return _outcome(meter, stages, decisions(answer, library))


# ── 4. unrelated titles against a store of saved choices ────────────────────

def saved_choices(root: Path, latency: float, files: int) -> dict:
    """Every title asks the remembered-choices store, and each ask reads it."""
    names = titles(files)
    library, meter, stages = root / "library", Meter(), {}
    create_files(library, [f"{name.replace(' ', '.')}.mkv" for name in names])
    remembered = {
        context_key(f"Remembered {name}", "movie", None): {
            "media": "movie", "datasource": "tmdb", "id": 7000 + index,
            "name": f"Remembered {name}", "year": None, "saved": "2026-01-01T00:00:00"}
        for index, name in enumerate(names)}
    with environment({}, root, meter, latency):
        store = aliases_file()
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps(remembered), encoding="utf-8")
        scanned = scan(library)
        answer = _timed(stages, "match", lambda: match(scanned))
    return _outcome(meter, stages, decisions(answer, library))


# ── 5. a large folder of unchanged videos, as the watch loop sees it ────────

def watch_scan(root: Path, latency: float, files: int) -> dict:
    """One complete poll of a folder where nothing is ready to act on: the
    files are found and their versions noted, and none is detected."""
    library, meter, stages = root / "library", Meter(), {}
    create_files(library, [f"{SHOW}.S{1 + index // 99:02d}E{1 + index % 99:02d}.mkv"
                           for index in range(files)])
    rule = clean_rule({"folder": str(library), "template": "{n}/{n} - {s00e00}",
                       "datasource": "tmdb", "action": "move"}, check_fs=False)
    with environment({}, root, meter, latency):
        main._watch_state.clear()
        _timed(stages, "poll", lambda: asyncio.run(main._watch_one(rule)))
        state = next(iter(main._watch_state.values()))
        meter.add("files.surveyed", len(state["seen"]))
        main._watch_state.clear()
    return _outcome(meter, stages, [])


# ── 6. unchanged audio on the second settling poll ──────────────────────────

def audio_second_poll(root: Path, latency: float, files: int) -> dict:
    """Nothing changed between the polls. Every file's tags used to be read
    on each of them; they are read once, when the file is ready (CS-018)."""
    names = titles(files)
    library, meter, stages = root / "library", Meter(), {}
    create_files(library, [f"{ARTIST} - {name}.mp3" for name in names])
    rule = clean_rule({"folder": str(library), "template": "{artist}/{title}",
                       "datasource": "musicbrainz", "action": "move"}, check_fs=False)
    with environment(music_catalogue(names), root, meter, latency):
        main._watch_state.clear()
        meter.enter("first_poll")
        asyncio.run(main._watch_one(rule))
        meter.enter("second_poll")
        _timed(stages, "second_poll", lambda: asyncio.run(main._watch_one(rule)))
        meter.enter("ready_poll")
        asyncio.run(main._watch_one(rule))
        meter.enter("later_poll")
        asyncio.run(main._watch_one(rule))
        main._watch_state.clear()
    return _outcome(meter, stages, [])


# ── 7. one album, track by track ────────────────────────────────────────────

def album_tracks(root: Path, latency: float, tracks: int) -> dict:
    names = titles(tracks)
    library, meter, stages = root / "library", Meter(), {}
    create_files(library, [f"{ARTIST}/{ALBUM} (2012)/{index + 1:02d} - {name}.mp3"
                           for index, name in enumerate(names)])
    with environment(music_catalogue(names), root, meter, latency):
        scanned = scan(library)
        answer = _timed(stages, "match_cold", lambda: match(scanned, "musicbrainz"))
    return _outcome(meter, stages, decisions(answer, library))


# ── 8. more recordings than the cache holds, asked for twice ────────────────

def recordings_repeat(root: Path, latency: float, recordings: int) -> dict:
    names = titles(recordings)
    library, meter, stages = root / "library", Meter(), {}
    create_files(library, [f"{ARTIST} - {name}.mp3" for name in names])
    with environment(music_catalogue(names), root, meter, latency):
        scanned = scan(library)
        meter.enter("first")
        _timed(stages, "match_first", lambda: match(scanned, "musicbrainz"))
        meter.enter("repeat")
        answer = _timed(stages, "match_repeat", lambda: match(scanned, "musicbrainz"))
    return _outcome(meter, stages, decisions(answer, library))


# ── 9. a large review: match, plan with conflicts, capacity ─────────────────

CONFLICTING_ROWS = 10


def large_review(root: Path, latency: float, rows: int, per_season: int) -> dict:
    seasons = rows // per_season
    library, destination = root / "library", root / "organized"
    meter, stages = Meter(), {}
    create_files(library, [f"{SHOW}.S{season:02d}E{number:02d}.mkv"
                           for season in range(1, seasons + 1)
                           for number in range(1, per_season + 1)])
    destination.mkdir(parents=True)
    with environment(show_catalogue(seasons, per_season), root, meter, latency):
        scanned = scan(library)
        by_path = {f["path"]: f for f in scanned}
        meter.enter("warmup")
        match(scanned)
        meter.enter("match")
        answer = _timed(stages, "match_warm", lambda: match(scanned))
        # The same match as the page asks for it: without the move-only
        # conflict pass it would discard. And that pass on its own.
        meter.enter("")
        _timed(stages, "match_without_preview", lambda: asyncio.run(main._match_files_impl(
            main.MatchRequest(files=scanned, datasource="tmdb", skip_conflicts=True),
            progress={})))
        meter.enter("preview")
        meter.counting_filesystem = True
        _timed(stages, "match_preview", lambda: main._match_conflicts(answer["results"], scanned))
        meter.counting_filesystem = False

        template = "{n}/Season {s}/{n} - {s00e00} - {t}"
        plan_rows = [main.PlanRow(original=result["original"], file=by_path[result["original"]],
                                  metadata=result["metadata"])
                     for result in answer["results"] if result["matched"]]
        request = main.PlanRequest(rows=plan_rows, template=template,
                                   output_dir=str(destination), action="move")
        first_plan = main._plan_operations(request, RenameAction.MOVE, destination)
        # Something already sitting at ten of the destinations: the conflicts.
        # Validate every planned path against the synthetic library before writing.
        organized = destination.resolve()
        conflicts = [Path(op["new_path"]).resolve().relative_to(organized)
                     for op in first_plan[1][:CONFLICTING_ROWS]]
        create_files(organized, conflicts)

        meter.enter("plan")
        meter.counting_filesystem = True
        _rows, operations, conflicts, files_by_path = _timed(
            stages, "plan_with_conflicts",
            lambda: main._plan_operations(request, RenameAction.MOVE, destination))
        meter.enter("capacity")
        sized = [{**operation, "size": (files_by_path.get(operation["original"]) or {}).get("size")}
                 for operation in operations]
        forecast = _timed(stages, "capacity_forecast", lambda: capacity.forecast(sized, "move"))
        meter.counting_filesystem = False
        _timed(stages, "serialize_plan", lambda: json.dumps(
            {"rows": _rows, "conflicts": conflicts, "capacity": forecast}))
        meter.enter("")
        meter.add("plan.rows", len(operations))
        meter.add("plan.conflicts", len(conflicts))
    return _outcome(meter, stages, decisions(answer, library))


# ── 10. a match cancelled part-way ──────────────────────────────────────────

def cancellation(root: Path, latency: float, tracks: int, cancel_after: int) -> dict:
    """The user cancels after `cancel_after` lookups: the rest are reported as
    cancelled, and no further request is made for them."""
    names = titles(tracks)
    library, meter, stages = root / "library", Meter(), {}
    create_files(library, [f"{ARTIST} - {name}.mp3" for name in names])
    progress: dict = {}

    def cancel_when_due(operation: str) -> None:
        if meter.counts["musicbrainz.search_recording"] >= cancel_after:
            progress["cancel_requested"] = True

    with environment(music_catalogue(names), root, meter, latency, on_call=cancel_when_due):
        scanned = scan(library)
        answer = _timed(stages, "match_cancelled",
                        lambda: match(scanned, "musicbrainz", progress))
    return _outcome(meter, stages, decisions(answer, library))


def _both(**sizes) -> dict:
    return sizes


# name -> (function, sizes of the speed table, small sizes for the test, cache state)
WORKLOADS = {
    "explicit_position_present": (explicit_position,
        _both(files=30, seasons=30, per_season=20, present=True),
        _both(files=4, seasons=4, per_season=5, present=True), "warm"),
    "explicit_position_absent": (explicit_position,
        _both(files=30, seasons=30, per_season=20, present=False),
        _both(files=4, seasons=4, per_season=5, present=False), "warm"),
    "season_fetch": (season_fetch,
        _both(seasons=30, per_season=20), _both(seasons=8, per_season=4), "cold, then warm"),
    "distinct_films": (distinct_films, _both(films=20), _both(films=4), "cold"),
    "distinct_films_one_provider_answers": (distinct_films,
        _both(films=20, on_both=False), _both(films=4, on_both=False), "cold"),
    "saved_choices": (saved_choices, _both(files=500), _both(files=12), "cold"),
    "watch_scan": (watch_scan, _both(files=2000), _both(files=40), "warm disk"),
    "audio_second_poll": (audio_second_poll, _both(files=100), _both(files=8), "second poll"),
    "album_tracks": (album_tracks, _both(tracks=12), _both(tracks=4), "cold"),
    "recordings_repeat": (recordings_repeat,
        _both(recordings=300), _both(recordings=12), "first, then repeat"),
    "large_review": (large_review,
        _both(rows=2000, per_season=20), _both(rows=60, per_season=20), "warm"),
    "cancellation": (cancellation,
        _both(tracks=40, cancel_after=10), _both(tracks=8, cancel_after=3), "cold"),
}


def run(name: str, root: Path, latency: float = 0.0, small: bool = False) -> dict:
    function, full, reduced, _cache_state = WORKLOADS[name]
    return function(root, latency, **(reduced if small else full))


__all__ = ["WORKLOADS", "run", "harness"]
