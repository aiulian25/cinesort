"""How the matcher does on files whose right answer is known — CS-027.

    PYTHONPATH=.devtools .venv/bin/python3 -m tests.release_report [--json]

Two sets, both offline and synthetic:

  corpus    tests/fixtures/matching/corpus.json — the cases the matching work
            was developed against (CS-001).
  holdout   tests/fixtures/matching/holdout.json — written before it was
            run, and not adjusted to what the app answers.

Every file is run the way an unattended watch rule or a Match click would
run it, and its answer is put in exactly one of six boxes. The one that
matters most is `automatic_error`: a file that would have been renamed
without anyone looking, as the wrong thing or when it should have been
held. The rate is reported over automatic decisions, not over all files —
a matcher that holds everything makes no automatic errors and is useless.
"""

import argparse
import json
import re
import sys
import tempfile
from pathlib import Path

from tests import test_matching_corpus as corpus

FIXTURES = Path(__file__).parent / "fixtures" / "matching"
SETS = {"corpus": FIXTURES / "corpus.json", "holdout": FIXTURES / "holdout.json"}

AUTOMATIC_CORRECT = "automatic_correct"     # renamed unattended, as the right thing
AUTOMATIC_ERROR = "automatic_error"         # renamed unattended, wrongly or when it had to be held
WRONG_DESTINATION = "wrong_destination"     # the right record, under a name it should not get
HELD_CORRECTLY = "held_correctly"           # had to be held, and was
NEEDLESS_HOLD = "needless_hold"             # the right record, left for a person who was not needed
MISSED = "missed"                           # should have been renamed; not matched, or matched wrongly
OUTCOMES = (AUTOMATIC_CORRECT, AUTOMATIC_ERROR, WRONG_DESTINATION,
            HELD_CORRECTLY, NEEDLESS_HOLD, MISSED)
# What a release must not contain.
FAILURES = frozenset({AUTOMATIC_ERROR, WRONG_DESTINATION, NEEDLESS_HOLD, MISSED})

MUSIC, SERIES, MOVIE = "music", "series", "movie"
AUDIO_SUFFIXES = (".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav")
EPISODE_NAME = re.compile(r"S\d{1,2}E\d{1,3}|\d{4}\.\d{2}\.\d{2}", re.IGNORECASE)
IDENTITY_FIELDS = ("id", "episodes")


def media_of(case: dict, path: str) -> str:
    """The case's own word for it, else what the file's name says."""
    if case.get("media"):
        return case["media"]
    if path.lower().endswith(AUDIO_SUFFIXES):
        return MUSIC
    return SERIES if EPISODE_NAME.search(path) else MOVIE


def judge(expected: dict, observed: dict) -> str:
    """Which box one file's answer goes in."""
    right_record = all(observed.get(field) == expected[field]
                       for field in IDENTITY_FIELDS if field in expected)
    if observed["automatic"]:
        if not expected["automatic"] or not right_record:
            return AUTOMATIC_ERROR
        right_name = "name" not in expected or observed.get("name") == expected["name"]
        return AUTOMATIC_CORRECT if right_name else WRONG_DESTINATION
    if not expected["automatic"]:
        return HELD_CORRECTLY
    return NEEDLESS_HOLD if observed["matched"] and right_record else MISSED


def evaluate(fixture: Path) -> list:
    """One record per file of every case in `fixture`."""
    loaded = json.loads(fixture.read_text(encoding="utf-8"))
    # The runner looks catalogues up by name; a held-out set brings its own.
    corpus.CATALOGUES.update(loaded["catalogues"])
    records = []
    for case in loaded["cases"]:
        with tempfile.TemporaryDirectory(prefix="cinesort-report-") as scratch:
            observed = corpus.observe(case, Path(scratch))
        for path, row in case["rows"].items():
            answer = observed[path]
            records.append({
                "case": case["id"], "path": path, "media": media_of(case, path),
                "outcome": judge(row["expected"], answer),
                "prompt": answer["prompt"], "automatic": answer["automatic"],
                "expected": row["expected"],
                "observed": {field: answer.get(field) for field in
                             ("automatic", "matched", "id", "episodes", "name", "reason_codes")},
            })
    return records


def summarise(records: list) -> dict:
    """Counts by media type, and overall."""
    summary = {}
    for media in sorted({record["media"] for record in records}) + ["all"]:
        chosen = [record for record in records if media in ("all", record["media"])]
        automatic = sum(record["automatic"] for record in chosen)
        errors = sum(record["outcome"] == AUTOMATIC_ERROR for record in chosen)
        summary[media] = {
            "files": len(chosen),
            **{outcome: sum(record["outcome"] == outcome for record in chosen)
               for outcome in OUTCOMES},
            "prompts": sum(record["prompt"] for record in chosen),
            "automatic_decisions": automatic,
            # None, not zero: with no automatic decision there is no rate.
            "automatic_error_rate": round(errors / automatic, 4) if automatic else None,
        }
    return summary


def failures(records: list) -> list:
    return [record for record in records if record["outcome"] in FAILURES]


def report() -> dict:
    return {name: {"summary": summarise(records), "failures": failures(records)}
            for name, records in ((name, evaluate(path)) for name, path in SETS.items())}


def _print(result: dict) -> None:
    columns = ("files", AUTOMATIC_CORRECT, AUTOMATIC_ERROR, WRONG_DESTINATION,
               HELD_CORRECTLY, NEEDLESS_HOLD, MISSED, "prompts")
    for name, part in result.items():
        print(f"\n{name}")
        print("  " + "media".ljust(8) + "".join(column.rjust(19) for column in columns)
              + "automatic error rate".rjust(24))
        for media, counts in part["summary"].items():
            rate = counts["automatic_error_rate"]
            shown = ("no automatic decisions" if rate is None
                     else f"{rate:.1%} of {counts['automatic_decisions']}")
            print("  " + media.ljust(8) + "".join(str(counts[column]).rjust(19) for column in columns)
                  + shown.rjust(24))
        for failure in part["failures"]:
            print(f"  FAILED {failure['outcome']}: {failure['case']} — {failure['path']}")
            print(f"         expected {failure['expected']}")
            print(f"         observed {failure['observed']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    args = parser.parse_args()
    result = report()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        _print(result)
    return 1 if any(part["failures"] for part in result.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
