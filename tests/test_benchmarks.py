"""The benchmark workloads are repeatable — CS-007.

tests/benchmarks/ rebuilds the roadmap's speed table on synthetic catalogues
and temporary files. What an optimisation is supposed to change is a COUNT —
requests, tag reads, store loads, scored candidates — so that is what is
pinned here, at a small size, on every run of the suite:

  * two runs of a workload give the same decisions and the same counts;
  * the counts the roadmap items are aimed at are the ones recorded today,
    so an item that improves one has to say so by changing this file, and a
    change that worsens one fails.

No timing is asserted anywhere: timings belong to the machine. No browser is
started and no provider is contacted.
"""

import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.benchmarks import run as runner          # noqa: E402
from tests.benchmarks import workloads              # noqa: E402

BROWSER_SCRIPT = Path(__file__).parent / "benchmarks" / "browser.js"
NO_BROWSER_EXIT = 2


def repeatable_part(outcome: dict) -> tuple:
    return outcome["decisions"], outcome["counts"], outcome["peak_in_flight"]


@pytest.mark.parametrize("name", sorted(workloads.WORKLOADS))
def test_two_runs_give_the_same_decisions_and_operation_counts(name, tmp_path):
    first = workloads.run(name, tmp_path / "a", small=True)
    second = workloads.run(name, tmp_path / "b", small=True)

    assert repeatable_part(first) == repeatable_part(second)
    assert first["stages"], "every workload times at least one stage"


def small(name: str, tmp_path: Path) -> dict:
    return workloads.run(name, tmp_path / name, small=True)


def requests(counts: dict, section: str = "") -> int:
    """Provider calls in `section`, whatever the provider."""
    providers = ("tmdb.", "omdb.", "tvmaze.", "musicbrainz.")
    return sum(value for key, value in counts.items()
               if key.startswith(section) and key[len(section):].startswith(providers))


def test_an_explicit_miss_on_a_cached_show_scores_nothing_and_asks_nothing(tmp_path):
    counts = small("explicit_position_absent", tmp_path)["counts"]

    assert "measured.scored" not in counts
    assert requests(counts, "measured.") == 0


def test_a_cold_episode_costs_three_requests_and_a_warm_one_none(tmp_path):
    """Search, the show's record (its ids elsewhere ride along) and the one
    season the file names (CS-009). It was every season: 8 + 3 here."""
    counts = small("season_fetch", tmp_path)["counts"]

    assert counts["cold.tmdb.get_tv_season"] == 1
    assert requests(counts, "cold.") == 3
    assert requests(counts, "warm.") == 0


def test_a_review_that_spans_every_season_still_fetches_them_overlapped(tmp_path):
    """Where the whole show IS needed, the bounded overlap is what it was."""
    outcome = small("large_review", tmp_path)

    assert outcome["counts"]["warmup.tmdb.get_tv_season"] == 3
    assert outcome["peak_in_flight"] > 1


def test_a_films_two_providers_are_asked_at_the_same_time(tmp_path):
    """Four films, twelve calls — a search on each provider and the identity
    check. A film's two searches are in flight together (CS-016), and so are
    the four films (CS-017): eight requests at the peak, where there was
    one."""
    outcome = small("distinct_films", tmp_path)

    assert requests(outcome["counts"]) == 4 * 3
    assert outcome["peak_in_flight"] == 4 * 2


def test_overlapping_the_searches_costs_no_extra_request(tmp_path):
    """Where only one provider has the film there is no identity check: the
    request count is the searches alone, and it is what it was."""
    counts = small("distinct_films_one_provider_answers", tmp_path)["counts"]

    assert counts["tmdb.search_movie"] == 4
    assert "tmdb.get_movie_details" not in counts


def test_the_remembered_choices_are_read_once_per_batch(tmp_path):
    """Twelve titles, one read (CS-008). It was one read per title."""
    assert small("saved_choices", tmp_path)["counts"]["aliases.loads"] == 1


def test_unchanged_audio_is_read_once_and_not_on_every_poll(tmp_path):
    """Eight files: no tag is read while they settle, each is read on the
    poll it becomes ready, and never again while it stays the same (CS-018).
    It was eight reads on every poll."""
    counts = small("audio_second_poll", tmp_path)["counts"]

    assert "first_poll.tags.reads" not in counts
    assert "second_poll.tags.reads" not in counts
    assert counts["ready_poll.tags.reads"] == 8
    assert "later_poll.tags.reads" not in counts


def test_a_quiet_poll_detects_nothing(tmp_path):
    counts = small("watch_scan", tmp_path)["counts"]

    assert counts == {"files.surveyed": 40}


def test_an_album_costs_two_requests_however_many_tracks_it_has(tmp_path):
    """A search for the edition and one fetch of it (CS-023). It was one
    recording search per track."""
    counts = small("album_tracks", tmp_path)["counts"]

    assert counts["musicbrainz.search_releases"] == 1
    assert counts["musicbrainz.get_release"] == 1
    assert "musicbrainz.search_recording" not in counts


def test_a_repeat_within_the_cache_costs_no_request(tmp_path):
    """Nor does the full-size run (300 recordings) since CS-015: the lookup
    tier holds the batch, where 256 first-in-first-out slots did not."""
    counts = small("recordings_repeat", tmp_path)["counts"]

    assert counts["first.musicbrainz.search_recording"] == 12
    assert requests(counts, "repeat.") == 0


def test_a_cancelled_match_stops_asking_and_reports_the_rest(tmp_path):
    outcome = small("cancellation", tmp_path)
    decided = [row[1] for row in outcome["decisions"]]

    assert outcome["counts"]["musicbrainz.search_recording"] == 3
    assert decided.count("confirmed") == 3
    assert decided.count("unmatched") == 5


def test_a_large_review_plans_every_row_and_finds_the_conflicts(tmp_path):
    counts = small("large_review", tmp_path)["counts"]

    assert counts["plan.rows"] == 60
    assert counts["plan.conflicts"] == workloads.CONFLICTING_ROWS
    assert counts["plan.fs.stat"] > 0 and counts["capacity.fs.stat"] > 0
    assert requests(counts, "match.") == 0             # warm: the show is cached


# ── the runner ───────────────────────────────────────────────────────────

def test_the_runner_writes_a_report_with_medians_counts_and_the_baseline(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    old = work / "cancellation" / "run-0"
    old.mkdir(parents=True)
    note = old / "note"
    note.write_text("keep")
    report_file = work / "report.json"

    code = runner.main(["--workload", "cancellation", "--repeat", "5",
                        "--workdir", "work", "--out", "work/report.json"])

    assert note.read_text() == "keep"
    assert set(work.iterdir()) == {old.parent, report_file}
    assert list(old.parent.iterdir()) == [old]
    report = json.loads(report_file.read_text())
    result = report["workloads"]["cancellation"]
    stage = result["stages"]["match_cancelled"]
    assert code == 0 and result["deterministic"] is True
    assert stage["observations"] == 5 and "p95_ms" not in stage
    assert result["counts"]["musicbrainz.search_recording"] == 10
    assert result["historical"] and result["cache_state"]
    for field in ("python", "os", "storage", "revision", "repetitions", "provider_latency_ms"):
        assert field in report["environment"]
    assert "historical:" in capsys.readouterr().out


def test_fewer_than_five_repetitions_are_refused(tmp_path):
    with pytest.raises(SystemExit):
        runner.main(["--repeat", "4", "--workdir", str(tmp_path)])


def test_a_p95_is_reported_only_from_twenty_observations_up():
    assert "p95_ms" not in runner._stage_summary([0.01] * 19)
    assert runner._stage_summary([0.001 * n for n in range(1, 21)])["p95_ms"] == 19.0


def test_every_workload_has_its_historical_line():
    assert set(workloads.WORKLOADS) | {"browser"} == set(runner.BASELINE["workloads"])


def test_the_browser_benchmark_refuses_politely_when_there_is_no_browser(tmp_path):
    """It must never download one, and it is not part of the normal suite."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")

    proc = subprocess.run([node, str(BROWSER_SCRIPT)], capture_output=True, text=True,
                          env={"CHROME": str(tmp_path / "no-such-browser"), "PATH": ""},
                          timeout=30)

    assert proc.returncode == NO_BROWSER_EXIT
    assert "Nothing was measured" in proc.stderr


@pytest.mark.parametrize("failure", [RuntimeError, KeyboardInterrupt])
def test_interrupted_benchmark_cleans_only_private_files(tmp_path, monkeypatch, failure):
    monkeypatch.chdir(tmp_path)
    old = tmp_path / "cancellation" / "run-0"
    old.mkdir(parents=True)
    note = old / "note"
    note.write_text("keep")

    def interrupt(name, root, latency):
        root.mkdir(parents=True, exist_ok=True)
        (root / "partial").touch()
        raise failure()

    monkeypatch.setattr(workloads, "run", interrupt)
    with pytest.raises(failure):
        runner.main(["--workdir", ".", "--workload", "cancellation"])
    assert list(tmp_path.rglob("partial")) == []
    assert list(tmp_path.iterdir()) == [old.parent]
    assert note.read_text() == "keep"


def test_concurrent_measurements_have_private_roots(tmp_path, monkeypatch):
    barrier = Barrier(2)
    roots = set()

    def overlap(name, root, latency):
        root.mkdir(parents=True, exist_ok=True)
        roots.add(root)
        barrier.wait(timeout=10)
        assert root.is_relative_to(tmp_path)
        assert len(roots) == 2
        raise RuntimeError("stop after warmup")

    monkeypatch.setattr(workloads, "run", overlap)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(runner.measure, "cancellation", tmp_path, 5, 0) for _ in range(2)]
        for job in jobs:
            with pytest.raises(RuntimeError, match="stop after warmup"):
                job.result()
    assert not list(tmp_path.iterdir())


def test_offline_entry_points_isolate_before_import(tmp_path):
    import os

    home = tmp_path / "outer"
    data = home / "data"
    (data / "config").mkdir(parents=True)
    (data / "config/keys.env").write_text("TMDB_LANGUAGE=de\n")
    (home / ".renamer_history.json").write_text("[]")

    def snapshot():
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in home.rglob("*")}

    before = snapshot()
    env = dict(os.environ, HOME=str(home), CINESORT_DATA_DIR=str(data),
               CINESORT_CACHE_TTL="0", CINESORT_WATCH_SETTLE_POLLS="99",
               TMDB_API_KEY="synthetic", TMDB_LANGUAGE="de")
    report = tmp_path / "bench.json"
    for args in (["pytest", "--collect-only", "-q", "tests/test_aliases.py"],
                 ["tests.release_report", "--json"],
                 ["tests.benchmarks.run", "--workload", "season_fetch", "--out", str(report)]):
        subprocess.run([sys.executable, "-m", *args], env=env, check=True,
                       cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=90)
        assert snapshot() == before
    outcome = json.loads(report.read_text())["workloads"]["season_fetch"]
    assert outcome["deterministic"]
    assert requests(outcome["counts"], "cold.") == 3
    assert requests(outcome["counts"], "warm.") == 0


@pytest.mark.parametrize("mode,reason", [
    ("vanish", "ENOENT"), ("exit", "exited"), ("stall", "did not report"), ("small", "--rows"),
])
def test_browser_failure_removes_profile(tmp_path, mode, reason):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    browser = tmp_path / "browser"
    browser.write_text(f"""#!/bin/sh
if [ "$1" = --version ]; then
    [ '{mode}' != vanish ] || /bin/rm "$0"
    echo TestBrowser
    exit 0
fi
if [ '{mode}' = stall ]; then exec /bin/sleep 10; fi
exit 3
""")
    browser.chmod(0o700)
    proc = subprocess.run([node, BROWSER_SCRIPT, "--rows", "7" if mode == "small" else "8",
                           "--timeout-ms", "500"], capture_output=True, text=True, timeout=5,
                          env={"CHROME": str(browser), "TMPDIR": str(tmp_path), "PATH": str(Path(node).parent)})
    assert proc.returncode == 1 and reason in proc.stderr
    assert not list(tmp_path.glob("cinesort-bench-profile-*"))


def test_divergent_benchmark_omits_aggregate(tmp_path, monkeypatch, capsys):
    runs = iter(range(6))

    def divergent(*args):
        i = next(runs)
        return {"counts": {"requests": i}, "decisions": [("row", str(i))],
                "peak_in_flight": 1, "stages": {"lookup": 0.1}}

    monkeypatch.setattr(workloads, "run", divergent)
    output = tmp_path / "report.json"
    assert runner.main(["--workload", "cancellation", "--out", str(output)]) == 1
    result = json.loads(output.read_text())["workloads"]["cancellation"]
    assert not result["stages"]
    assert [run["counts"]["requests"] for run in result["runs"]] == list(range(6))
    text = capsys.readouterr().out
    assert "NOT DETERMINISTIC" in text and "median" not in text
