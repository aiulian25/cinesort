"""What every benchmark workload runs inside: synthetic providers that count,
a disposable data directory, and one meter for everything that is counted.

The counts are the point. A timing depends on the machine; "33 requests for
one episode" does not, and it is what an optimisation is supposed to change.
So each workload reports, deterministically:

  requests        by provider and operation ("tmdb.get_tv_season")
  peak_in_flight  how many provider calls overlapped at most
  cache.hits      answers served from the provider cache
  tags.reads      audio files opened to read their tags
  aliases.loads   times the remembered-choices store was read
  scored          candidates scored against a file
  fs.stat         stat calls, while a workload asks for them to be counted

Nothing here reads a real library, saved keys, watch rules or history.
"""

import asyncio
import inspect
import os
import sys
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import aliases, audio_tags                      # noqa: E402
from app.core.cache import provider_cache                     # noqa: E402
from app.core.history import RenameHistory                    # noqa: E402
import app.main as main                                       # noqa: E402
from test_matching_corpus import (                            # noqa: E402
    FakeMusicBrainz, FakeOMDb, FakeTMDb, FakeTVmaze,
)

REVIEW_FLOOR = 0.6


class Meter:
    """Counts, grouped under the section that is current when they happen."""

    def __init__(self):
        self.counts: Counter = Counter()
        self.section = ""
        self.in_flight = 0
        self.peak_in_flight = 0
        self.counting_filesystem = False

    def add(self, key: str, amount: int = 1) -> None:
        self.counts[f"{self.section}{key}"] += amount

    def enter(self, section: str) -> None:
        self.section = f"{section}." if section else ""

    def started(self, operation: str) -> None:
        self.add(operation)
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)

    def finished(self) -> None:
        self.in_flight -= 1

    def report(self) -> dict:
        return {"counts": dict(sorted(self.counts.items())),
                "peak_in_flight": self.peak_in_flight}


class Instrumented:
    """A synthetic provider seen through the meter. Every awaited call is
    counted, held for `latency` seconds — zero still yields once, so calls
    that CAN overlap do, on every machine — and may trigger `on_call`."""

    def __init__(self, provider, meter: Meter, latency: float = 0.0, on_call=None):
        self._provider = provider
        self._meter = meter
        self._latency = latency
        self._on_call = on_call
        self.enabled = True

    def __getattr__(self, name):
        target = getattr(self._provider, name)
        if not inspect.iscoroutinefunction(target) or name == "close":
            return target

        async def call(*args, **kwargs):
            operation = f"{self._provider.name}.{name}"
            self._meter.started(operation)
            try:
                await asyncio.sleep(self._latency)
                if self._on_call:
                    self._on_call(operation)
                return await target(*args, **kwargs)
            finally:
                self._meter.finished()

        return call


def _counted(meter: Meter, key: str, function):
    def wrapper(*args, **kwargs):
        meter.add(key)
        return function(*args, **kwargs)
    return wrapper


def _counted_cache_get(meter: Meter, real_get):
    def get(key):
        value = real_get(key)
        if value is not None:
            meter.add("cache.hits")
        return value
    return get


def _counted_stat(meter: Meter, real_stat):
    def stat(*args, **kwargs):
        if meter.counting_filesystem:
            meter.add("fs.stat")
        return real_stat(*args, **kwargs)
    return stat


def _reset_shared_state() -> None:
    provider_cache.clear()
    main._watch_state.clear()
    main._watch_log.clear()
    main._watch_status.clear()


@contextmanager
def environment(catalogue: dict, root: Path, meter: Meter, latency: float = 0.0,
                on_call=None):
    """Synthetic providers, a data directory under `root`, and every counter
    wired to `meter`. Module-level state is cleared on the way in and out."""
    calls: list = []
    (root / "data").mkdir(parents=True, exist_ok=True)
    history_store = root / "history.json"
    history_store.write_text("[]", encoding="utf-8")

    def provider(fake):
        return Instrumented(fake(catalogue, calls), meter, latency, on_call)

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CINESORT_DATA_DIR", str(root / "data"))
        patch.setenv("CINESORT_REVIEW_CONFIDENCE", str(REVIEW_FLOOR))
        patch.delenv("CINESORT_SCOPE_TO_BROWSE_ROOTS", raising=False)
        patch.setattr(main, "history", RenameHistory(history_store))
        patch.setattr(main, "tmdb", provider(FakeTMDb))
        patch.setattr(main, "omdb", provider(FakeOMDb))
        patch.setattr(main, "tvmaze", provider(FakeTVmaze))
        patch.setattr(main, "mb", provider(FakeMusicBrainz))
        patch.setattr(provider_cache, "get", _counted_cache_get(meter, provider_cache.get))
        patch.setattr(audio_tags, "read_tags",
                      _counted(meter, "tags.reads", audio_tags.read_tags))
        # Counted at both names: the store's own readers, and the snapshot
        # the matcher takes through the name it imported.
        count_load = _counted(meter, "aliases.loads", aliases.load_aliases)
        patch.setattr(aliases, "load_aliases", count_load)
        patch.setattr(main, "load_aliases", count_load)
        patch.setattr(main, "_episode_confidence",
                      _counted(meter, "scored", main._episode_confidence))
        patch.setattr(main, "_movie_confidence",
                      _counted(meter, "scored", main._movie_confidence))
        patch.setattr(os, "stat", _counted_stat(meter, os.stat))
        patch.setattr(os, "lstat", _counted_stat(meter, os.lstat))
        _reset_shared_state()
        try:
            yield
        finally:
            _reset_shared_state()


def create_files(library: Path, relative_paths: list) -> None:
    for relative in relative_paths:
        target = library / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"")


def scan(library: Path) -> list:
    return main._scan_dir_sync(str(library), True, {"seen": 0, "media": 0})["files"]


def match(files: list, datasource: str = "tmdb", progress: dict = None) -> dict:
    request = main.MatchRequest(files=files, datasource=datasource)
    return asyncio.run(main._match_files_impl(
        request, progress={} if progress is None else progress))


def decisions(answer: dict, library: Path) -> list:
    """What was decided for each file, in a form two runs can be compared by."""
    rows = []
    for result in answer.get("results") or []:
        relative = str(Path(result["original"]).resolve().relative_to(library.resolve()))
        rows.append([relative, result.get("decision"), result.get("reason_codes") or [],
                     result.get("new_name")])
    return sorted(rows)
