"""The release as a whole, against files whose right answer is known — CS-027.

Each roadmap item has its own tests. This asks the question none of them
does: across every case, in both sets, would anything be renamed wrongly
without a person, and is anything that should rename itself being held?

The held-out set was written before it was run (see its "about"), so it is
the nearest thing here to files the work was not developed against.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests import release_report                           # noqa: E402

CONFLICT, CONTROL = "conflict", "control"
HOLDOUT = json.loads(release_report.SETS["holdout"].read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def records():
    return {name: release_report.evaluate(path) for name, path in release_report.SETS.items()}


@pytest.mark.parametrize("name", sorted(release_report.SETS))
def test_nothing_is_renamed_wrongly_without_a_person(records, name):
    wrong = [record for record in records[name]
             if record["outcome"] in (release_report.AUTOMATIC_ERROR,
                                      release_report.WRONG_DESTINATION)]

    assert wrong == []


@pytest.mark.parametrize("name", sorted(release_report.SETS))
def test_no_known_failure_remains(records, name):
    assert release_report.failures(records[name]) == []


def test_every_hard_conflict_in_the_held_out_set_is_held(records):
    conflicts = {case["id"] for case in HOLDOUT["cases"] if case["kind"] == CONFLICT}
    held = {record["case"] for record in records["holdout"]
            if record["outcome"] == release_report.HELD_CORRECTLY}

    assert conflicts and conflicts <= held


def test_every_control_keeps_its_record_and_its_name(records):
    controls = {case["id"] for case in HOLDOUT["cases"] if case["kind"] == CONTROL}
    of_controls = [record for record in records["holdout"] if record["case"] in controls]

    assert of_controls
    assert all(record["outcome"] == release_report.AUTOMATIC_CORRECT for record in of_controls)
    named = [record for record in of_controls if "name" in record["expected"]]
    assert len(named) >= 8
    assert all(record["observed"]["name"] == record["expected"]["name"] for record in named)


def test_the_held_out_set_covers_every_media_type_both_ways():
    kinds = {(case["media"], case["kind"]) for case in HOLDOUT["cases"]}

    assert kinds == {(media, kind) for media in ("movie", "series", "music")
                     for kind in (CONFLICT, CONTROL)}
    assert all(case["rows"] and all("automatic" in row["expected"] and row["reason"]
                                    for row in case["rows"].values())
               for case in HOLDOUT["cases"])


def test_the_two_sets_share_no_case_and_no_catalogue():
    corpus = json.loads(release_report.SETS["corpus"].read_text(encoding="utf-8"))

    assert not {case["id"] for case in corpus["cases"]} & {case["id"] for case in HOLDOUT["cases"]}
    assert not set(corpus["catalogues"]) & set(HOLDOUT["catalogues"])


def test_the_summary_counts_every_file_once_and_reports_a_rate_only_when_there_is_one(records):
    summary = release_report.summarise(records["holdout"])
    everything = summary["all"]

    assert everything["files"] == len(records["holdout"]) == sum(
        everything[outcome] for outcome in release_report.OUTCOMES)
    by_media = sum(counts["files"] for media, counts in summary.items() if media != "all")
    assert by_media == everything["files"]
    assert everything["automatic_error_rate"] == 0
    assert release_report.summarise([])["all"]["automatic_error_rate"] is None


@pytest.mark.parametrize("expected, observed, outcome", [
    ({"automatic": True, "id": 1}, {"automatic": True, "matched": True, "id": 1},
     release_report.AUTOMATIC_CORRECT),
    ({"automatic": True, "id": 1}, {"automatic": True, "matched": True, "id": 2},
     release_report.AUTOMATIC_ERROR),
    ({"automatic": False}, {"automatic": True, "matched": True, "id": 2},
     release_report.AUTOMATIC_ERROR),
    ({"automatic": True, "id": 1, "name": "A.mkv"},
     {"automatic": True, "matched": True, "id": 1, "name": "B.mkv"},
     release_report.WRONG_DESTINATION),
    ({"automatic": False}, {"automatic": False, "matched": True, "id": 2},
     release_report.HELD_CORRECTLY),
    ({"automatic": True, "id": 1}, {"automatic": False, "matched": True, "id": 1},
     release_report.NEEDLESS_HOLD),
    ({"automatic": True, "id": 1}, {"automatic": False, "matched": False, "id": None},
     release_report.MISSED),
    ({"automatic": True, "id": 1}, {"automatic": False, "matched": True, "id": 2},
     release_report.MISSED),
])
def test_each_answer_goes_in_one_box(expected, observed, outcome):
    assert release_report.judge(expected, observed) == outcome
