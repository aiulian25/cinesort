"""Run the benchmark workloads and report medians beside the historical baseline.

    PYTHONPATH=.devtools .venv/bin/python3 -m tests.benchmarks.run
    ... --workload season_fetch --repeat 20 --latency-ms 20 --out report.json

One warmup run, then `--repeat` measured runs of each workload (five at
least). A median is reported for every stage; a p95 only once there are
twenty observations, because below that it is one sample with a grand name.
Counts and decisions are compared across every run, and a workload whose
runs disagree is reported as NOT deterministic rather than averaged.

Timings describe this machine. They are printed for comparison and written to
the report; nothing here, and no test, passes or fails on one.
"""

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from tests._isolation import bootstrap, check_offline

if __name__ == "__main__":
    bootstrap()

from . import workloads

MIN_REPETITIONS = 5
MIN_OBSERVATIONS_FOR_P95 = 20
P95 = 0.95
MILLISECONDS = 1000
REPOSITORY = Path(__file__).resolve().parents[2]
BASELINE = json.loads((Path(__file__).parent / "baseline.json").read_text(encoding="utf-8"))


def _git(*arguments: str) -> str:
    try:
        return subprocess.run(["git", *arguments], cwd=REPOSITORY, capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _storage_type(path: Path) -> str:
    """The filesystem `path` lives on, from the mount table. Linux only."""
    try:
        mounts = Path("/proc/mounts").read_text(encoding="utf-8").splitlines()
    except OSError:
        return "unknown"
    resolved = str(path.resolve())
    best = ("", "unknown")
    for line in mounts:
        _device, mount_point, filesystem = line.split()[:3]
        if resolved.startswith(mount_point) and len(mount_point) > len(best[0]):
            best = (mount_point, filesystem)
    return best[1]


def environment(workdir: Path, repetitions: int, latency_ms: float) -> dict:
    return {
        "python": platform.python_version(),
        "os": platform.platform(),
        "cpus": os.cpu_count(),
        "storage": _storage_type(workdir),
        "revision": _git("rev-parse", "--short", "HEAD"),
        "uncommitted_changes": bool(_git("status", "--porcelain")),
        "warmups": 1,
        "repetitions": repetitions,
        "provider_latency_ms": latency_ms,
    }


def _stage_summary(samples: list) -> dict:
    ordered = sorted(samples)
    summary = {"median_ms": round(statistics.median(ordered) * MILLISECONDS, 2),
               "min_ms": round(ordered[0] * MILLISECONDS, 2),
               "max_ms": round(ordered[-1] * MILLISECONDS, 2),
               "observations": len(ordered)}
    if len(ordered) >= MIN_OBSERVATIONS_FOR_P95:
        summary["p95_ms"] = round(ordered[int(P95 * (len(ordered) - 1))] * MILLISECONDS, 2)
    return summary


def measure(name: str, workdir: Path, repetitions: int, latency: float) -> dict:
    """One warmup and `repetitions` measured runs of one workload."""
    runs = []
    workdir.mkdir(parents=True, exist_ok=True)
    for _ in range(repetitions + 1):
        with tempfile.TemporaryDirectory(dir=workdir, prefix="sample-") as sample:
            runs.append(workloads.run(name, Path(sample), latency))
    measured = runs[1:]
    first = runs[0]
    deterministic = all(
        run["stages"].keys() == first["stages"].keys() and
        (run["counts"], run["peak_in_flight"], run["decisions"])
        == (first["counts"], first["peak_in_flight"], first["decisions"]) for run in runs)
    _function, sizes, _small, cache_state = workloads.WORKLOADS[name]
    history = BASELINE["workloads"][name]
    if not deterministic:
        return {"sizes": sizes, "cache_state": cache_state, "deterministic": False,
                "runs": runs, "stages": {}, "historical": history["historical"], "since": history["since"]}
    return {
        "sizes": sizes,
        "cache_state": cache_state,
        "deterministic": deterministic,
        "counts": first["counts"],
        "peak_in_flight": first["peak_in_flight"],
        "decisions": dict(Counter(row[1] for row in first["decisions"])),
        "stages": {stage: _stage_summary([run["stages"][stage] for run in measured])
                   for stage in first["stages"]},
        "historical": history["historical"],
        "since": history["since"],
    }


def summary(report: dict) -> str:
    env = report["environment"]
    lines = [
        f"CineSort benchmark — {env['revision'] or 'no revision'}"
        f"{' + uncommitted changes' if env['uncommitted_changes'] else ''}, "
        f"Python {env['python']}, {env['os']}, {env['storage']} storage",
        f"{env['warmups']} warmup + {env['repetitions']} measured runs each, "
        f"provider latency {env['provider_latency_ms']} ms", ""]
    for name, result in report["workloads"].items():
        lines.append(f"{name}  [{result['cache_state']}]"
                     + ("" if result["deterministic"] else "  ** NOT DETERMINISTIC **"))
        if not result["deterministic"]:
            for i, run in enumerate(result["runs"]):
                label = f"run {i}" if i else "warmup"
                lines.append(f"    {label}: counts={run['counts']}, peak={run['peak_in_flight']}, "
                             f"decisions={dict(Counter(row[1] for row in run['decisions']))}")
            continue
        for stage, numbers in result["stages"].items():
            p95 = f", p95 {numbers['p95_ms']} ms" if "p95_ms" in numbers else ""
            lines.append(f"    {stage}: median {numbers['median_ms']} ms "
                         f"({numbers['min_ms']}–{numbers['max_ms']}, n={numbers['observations']}{p95})")
        counts = ", ".join(f"{key}={value}" for key, value in result["counts"].items())
        lines.append(f"    counts: {counts or 'none'}; peak in flight {result['peak_in_flight']}")
        if result["decisions"]:
            lines.append(f"    decisions: {result['decisions']}")
        lines.append(f"    historical: {result['historical']}")
        if result["since"]:
            lines.append(f"    since then: {result['since']}")
        lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workload", action="append", choices=sorted(workloads.WORKLOADS),
                        help="run only this one (repeatable); default: all")
    parser.add_argument("--repeat", type=int, default=MIN_REPETITIONS,
                        help=f"measured runs per workload, at least {MIN_REPETITIONS}")
    parser.add_argument("--latency-ms", type=float, default=0.0,
                        help="delay added to every synthetic provider call")
    parser.add_argument("--workdir", help="where the temporary libraries go "
                                          "(default: a new folder in the system temp directory)")
    parser.add_argument("--out", help="write the JSON report here")
    args = parser.parse_args(argv)
    if args.repeat < MIN_REPETITIONS:
        parser.error(f"--repeat must be at least {MIN_REPETITIONS}")

    parent = Path(args.workdir).resolve() if args.workdir else None
    if parent is not None:
        parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent, prefix="cinesort-bench-") as directory:
        workdir = Path(directory)
        report = {"environment": environment(workdir, args.repeat, args.latency_ms), "workloads": {}}
        for name in args.workload or list(workloads.WORKLOADS):
            report["workloads"][name] = measure(name, workdir, args.repeat,
                                                args.latency_ms / MILLISECONDS)

    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(summary(report))
    return 0 if all(result["deterministic"] for result in report["workloads"].values()) else 1


if __name__ == "__main__":
    result = main()
    check_offline()
    sys.exit(result)
