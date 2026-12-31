"""Headless CLI — the F18 seam.

Runs the real entry point in a subprocess so what is tested is what a cron job
or `docker exec` actually gets: argv parsing, exit codes, and the stdout/stderr
split that lets `--json` be piped into jq.

Offline by design — every test either avoids providers entirely (scan) or runs
with the API keys cleared, so the suite never depends on TMDb being reachable.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

EXIT_OK, EXIT_ERROR, EXIT_PARTIAL, EXIT_AMBIGUOUS = 0, 1, 2, 3


@pytest.fixture
def library(tmp_path):
    """A folder the detector classifies both ways, plus an isolated data dir so
    no test can touch the developer's real history or watch rules."""
    media = tmp_path / "media"
    media.mkdir()
    (media / "Show.S01E02.mkv").write_bytes(b"\0" * 16)
    (media / "Movie.2010.mkv").write_bytes(b"\0" * 16)
    (tmp_path / "data").mkdir()
    return media


# Port 1 is reserved and nothing listens on it: every provider request
# fails with a refused connection instead of reaching the internet.
OFFLINE_PROXY = "http://127.0.0.1:1"


def run_cli(*args, cwd=None, env=None, stdin=subprocess.DEVNULL):
    environment = {
        **os.environ,
        # No shared state with the developer's install.
        "TMDB_API_KEY": "", "OMDB_API_KEY": "",
        "CINESORT_DATA_DIR": str(Path(cwd or ".") / "data") if cwd else "",
        "CINESORT_UPDATE_CHECK": "0",
        # And no provider calls — which emptying the keys does NOT achieve on
        # its own, because TVmaze needs none. These tests were reaching the
        # live TVmaze API, so their outcome depended on its catalogue; a
        # refused proxy makes every provider request fail here, immediately
        # and identically, which is what "no provider calls" has to mean in a
        # test. httpx reads these from the environment by default.
        "HTTP_PROXY": OFFLINE_PROXY, "HTTPS_PROXY": OFFLINE_PROXY,
        "ALL_PROXY": OFFLINE_PROXY, "NO_PROXY": "",
        **(env or {}),
    }
    return subprocess.run(
        [sys.executable, "-m", "app.cli", *args],
        cwd=str(ROOT), env=environment, stdin=stdin,
        capture_output=True, text=True, timeout=120)


# ── scan ──────────────────────────────────────────────────────────────────

def test_scan_lists_both_media_types(library, tmp_path):
    proc = run_cli("scan", str(library), cwd=tmp_path)
    assert proc.returncode == EXIT_OK, proc.stderr
    assert "series" in proc.stdout
    assert "movie" in proc.stdout
    assert "S01E02" in proc.stdout


def test_scan_json_is_parseable(library, tmp_path):
    proc = run_cli("scan", str(library), "--json", cwd=tmp_path)
    assert proc.returncode == EXIT_OK, proc.stderr
    data = json.loads(proc.stdout)
    assert data["count"] == 2
    assert {f["media_type"] for f in data["files"]} == {"series", "movie"}


def test_scan_of_a_missing_path_is_an_error_not_a_traceback(tmp_path):
    proc = run_cli("scan", str(tmp_path / "nope"), cwd=tmp_path)
    assert proc.returncode == EXIT_ERROR
    assert "Path does not exist" in proc.stderr
    assert "Traceback" not in proc.stderr


# ── match ─────────────────────────────────────────────────────────────────

def test_match_without_providers_reports_partial_and_valid_json(library, tmp_path):
    """No API key configured: every file is unmatched, which is exit 2 — and
    stdout must still be a single valid JSON document for jq."""
    proc = run_cli("match", str(library), "--json", cwd=tmp_path)
    assert proc.returncode == EXIT_PARTIAL, proc.stderr
    data = json.loads(proc.stdout)
    assert len(data["results"]) == 2
    assert all(r["matched"] is False for r in data["results"])


def test_empty_folder_matches_nothing_and_succeeds(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    (tmp_path / "data").mkdir()
    proc = run_cli("match", str(empty), "--json", cwd=tmp_path)
    assert proc.returncode == EXIT_OK, proc.stderr
    assert json.loads(proc.stdout)["results"] == []
    # The human note went to stderr, leaving stdout a clean document.
    assert "No media files" in proc.stderr


# ── rename ────────────────────────────────────────────────────────────────

def test_rename_without_matches_touches_nothing(library, tmp_path):
    """No provider configured means nothing is renameable — the command must
    say so and leave the folder exactly as it found it, not fall through to a
    confirmation prompt over an empty plan."""
    proc = run_cli("rename", str(library), cwd=tmp_path)
    assert proc.returncode == EXIT_PARTIAL
    assert "Nothing to rename" in proc.stdout
    assert (library / "Show.S01E02.mkv").exists()
    assert (library / "Movie.2010.mkv").exists()


def test_confirmation_refuses_when_stdin_is_not_a_terminal(monkeypatch, capsys):
    """The cron-safety guard: a non-interactive caller that forgot --yes is
    refused outright. Prompting would hang the job forever; assuming yes would
    reorganize a library nobody approved."""
    from app import cli

    class NotATerminal:
        def isatty(self):
            return False

    monkeypatch.setattr(cli.sys, "stdin", NotATerminal())
    assert cli._confirm("Proceed? [y/N] ") is False
    assert "not a terminal" in capsys.readouterr().err


@pytest.mark.parametrize("answer, expected", [
    ("y\n", True), ("yes\n", True), ("Y\n", True),
    ("n\n", False), ("\n", False), ("maybe\n", False),
])
def test_confirmation_only_accepts_an_explicit_yes(monkeypatch, answer, expected):
    import io
    from app import cli

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(cli.sys, "stdin", Terminal(answer))
    monkeypatch.setattr("builtins.input", lambda _prompt="": cli.sys.stdin.readline().rstrip("\n"))
    assert cli._confirm("Proceed? [y/N] ") is expected


def test_rename_action_choices_track_the_enum(tmp_path):
    from app.core.renamer import RenameAction
    proc = run_cli("rename", "--help", cwd=tmp_path)
    assert proc.returncode == EXIT_OK
    for action in RenameAction:
        assert action.value in proc.stdout


# ── scoping parity ────────────────────────────────────────────────────────

def test_scoping_confines_the_cli_exactly_like_the_http_api(library, tmp_path):
    """CINESORT_SCOPE_TO_BROWSE_ROOTS hardens the file-touching endpoints; the
    CLI is another door into the same deployment, not a way around it."""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    env = {"CINESORT_SCOPE_TO_BROWSE_ROOTS": "1", "CINESORT_BROWSE_ROOTS": str(allowed)}

    refused = run_cli("scan", str(library), cwd=tmp_path, env=env)
    assert refused.returncode == EXIT_ERROR
    assert "restricted to the configured roots" in refused.stderr

    permitted = run_cli("scan", str(allowed), cwd=tmp_path, env=env)
    assert permitted.returncode == EXIT_OK, permitted.stderr


# ── watch ─────────────────────────────────────────────────────────────────

def test_watch_requires_once(tmp_path):
    proc = run_cli("watch", cwd=tmp_path)
    assert proc.returncode != EXIT_OK
    assert "--once" in proc.stderr


def test_watch_once_with_no_rules_is_a_clean_no_op(tmp_path):
    (tmp_path / "data").mkdir()
    proc = run_cli("watch", "--once", "--settle-seconds", "0", cwd=tmp_path)
    assert proc.returncode == EXIT_OK, proc.stderr


# ── entry point ───────────────────────────────────────────────────────────

def test_help_lists_every_subcommand(tmp_path):
    proc = run_cli("--help", cwd=tmp_path)
    assert proc.returncode == EXIT_OK
    for command in ("scan", "match", "rename", "watch"):
        assert command in proc.stdout


# ── F4: sample/extras exclusion through the real scan path ───────────────

@pytest.fixture
def library_with_samples(tmp_path):
    media = tmp_path / "media"
    (media / "Movie (2010)" / "Featurettes").mkdir(parents=True)
    (media / "Movie.2010.1080p.mkv").write_bytes(b"\0" * 16)
    (media / "Movie.2010.1080p.sample.mkv").write_bytes(b"\0" * 16)
    (media / "Sample.This.2015.1080p.mkv").write_bytes(b"\0" * 16)
    (media / "Movie (2010)" / "Featurettes" / "making-of.mkv").write_bytes(b"\0" * 16)
    (tmp_path / "data").mkdir()
    return media


def test_scan_skips_samples_and_extras_by_default(library_with_samples, tmp_path):
    proc = run_cli("scan", str(library_with_samples), "--json", cwd=tmp_path)
    assert proc.returncode == EXIT_OK, proc.stderr
    data = json.loads(proc.stdout)
    names = {f["filename"] for f in data["files"]}

    assert data["skipped"] == 2
    assert names == {"Movie.2010.1080p.mkv", "Sample.This.2015.1080p.mkv"}


def test_include_extras_keeps_everything(library_with_samples, tmp_path):
    proc = run_cli("scan", str(library_with_samples), "--include-extras", "--json", cwd=tmp_path)
    assert proc.returncode == EXIT_OK, proc.stderr
    data = json.loads(proc.stdout)
    assert data["count"] == 4
    assert data["skipped"] == 0


def test_scanning_the_extras_folder_directly_returns_its_files(library_with_samples, tmp_path):
    """The exclusion must never swallow the folder the user actually named."""
    featurettes = library_with_samples / "Movie (2010)" / "Featurettes"
    proc = run_cli("scan", str(featurettes), "--json", cwd=tmp_path)
    assert proc.returncode == EXIT_OK, proc.stderr
    data = json.loads(proc.stdout)
    assert [f["filename"] for f in data["files"]] == ["making-of.mkv"]


# ── FIX-023: stdout is the protocol, diagnostics are not ────────────────
#
# The backend printed provider warnings with a bare print(), i.e. to stdout —
# the same stream `--json` writes its document to, so a single flaky provider
# made the output unparseable for the tool reading it.

def test_json_stdout_stays_one_document_while_providers_fail(library, tmp_path):
    """Every provider request fails here (refused proxy), so the warning paths
    all run — and stdout must still be exactly one JSON value."""
    proc = run_cli("match", str(library), "--json", cwd=tmp_path)

    data = json.loads(proc.stdout)            # raises if anything else leaked
    assert isinstance(data, dict)
    assert len(data["results"]) == 2
    assert proc.stdout.lstrip().startswith("{") and proc.stdout.rstrip().endswith("}")


def test_the_provider_diagnostics_are_on_stderr(library, tmp_path):
    proc = run_cli("match", str(library), "--json", cwd=tmp_path)

    assert "[WARN]" not in proc.stdout
    assert "[WARN]" in proc.stderr or "could not be reached" in proc.stderr


def test_a_failing_provider_is_reported_as_a_classified_failure(library, tmp_path):
    proc = run_cli("match", str(library), "--json", cwd=tmp_path)
    data = json.loads(proc.stdout)

    assert data["provider_failures"], "a refused connection must be reported"
    kinds = {f["kind"] for f in data["provider_failures"]}
    assert kinds <= {"network", "timeout", "unknown"}, kinds
    assert all(f["fatal"] is False for f in data["provider_failures"])
    # And the human sentence is the one the UI shows, not a bare exception.
    assert any("could not be reached" in f["message"] or "did not answer" in f["message"]
               for f in data["provider_failures"])


def test_a_key_in_a_provider_url_is_never_printed(library, tmp_path):
    proc = run_cli("match", str(library), "--json",
                   cwd=tmp_path, env={"TMDB_API_KEY": "SECRETKEY123"})

    assert "SECRETKEY123" not in proc.stdout
    assert "SECRETKEY123" not in proc.stderr


def test_the_show_source_flag_is_accepted_and_validated(library, tmp_path):
    """A pick's id belongs to the provider that produced it; an ambiguous
    fallback prints which, and this is how the answer carries it back."""
    refused = run_cli("match", str(library), "--show-id", "1", "--show-source", "netflix",
                      cwd=tmp_path)
    assert refused.returncode != EXIT_OK
    assert "--show-source" in refused.stderr

    accepted = run_cli("match", str(library), "--json",
                       "--show-id", "1", "--show-name", "Show",
                       "--show-source", "tvmaze", cwd=tmp_path)
    json.loads(accepted.stdout)               # still one document


# ── CS-002: the rename command and the shared gate ───────────────────────

def cli_rename(monkeypatch, tmp_path, results, min_confidence=None):
    """cmd_rename over a stubbed match, with a recorder for the worker.
    Returns the source paths that reached it."""
    import argparse
    from app import cli
    from app.core.history import RenameHistory

    store = tmp_path / "history.json"
    store.write_text("[]", encoding="utf-8")
    monkeypatch.setenv("CINESORT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(cli.backend, "history", RenameHistory(store))
    reached = []

    def record(operations, *args, **kwargs):
        reached.extend(Path(op["original"]).name for op in operations)
        return [{"original": op["original"], "success": True} for op in operations], []

    monkeypatch.setattr(cli.backend, "_rename_sync", record)
    monkeypatch.setattr(cli, "_match", lambda args: (
        {"results": results, "conflicts": [], "source_errors": {}}, EXIT_OK))
    code = cli.cmd_rename(argparse.Namespace(
        json=True, yes=True, action="test", min_confidence=min_confidence,
        skip_conflicts=False, write_sidecars=False, datasource="tmdb", template=None))
    return reached, code


def cli_result(tmp_path, name, score, decision_name, codes):
    return {"original": str(tmp_path / name), "filename": name, "matched": True,
            "new_path": str(tmp_path / "out" / name), "score": score,
            "decision": decision_name, "reason_codes": codes, "metadata": {}}


def three_results(tmp_path):
    return [cli_result(tmp_path, "sure.mkv", 0.9, "confirmed", []),
            cli_result(tmp_path, "weak.mkv", 0.5, "review", ["below_floor"]),
            cli_result(tmp_path, "conflict.mkv", 1.0, "review", ["needs_review"])]


def test_rename_takes_only_confirmed_matches_by_default(monkeypatch, tmp_path, capsys):
    reached, code = cli_rename(monkeypatch, tmp_path, three_results(tmp_path))

    assert reached == ["sure.mkv"]
    assert code == EXIT_PARTIAL
    assert json.loads(capsys.readouterr().out)["held"] == 2


def test_a_lower_floor_admits_the_weak_match_but_never_the_conflict(monkeypatch, tmp_path, capsys):
    reached, _ = cli_rename(monkeypatch, tmp_path, three_results(tmp_path), min_confidence=0.0)

    assert reached == ["sure.mkv", "weak.mkv"]
    assert json.loads(capsys.readouterr().out)["held"] == 1


# ── CS-006: an ambiguous film says which provider each id belongs to ──────

def test_a_film_prompt_prints_the_provider_beside_every_id(capsys):
    from app import cli

    cli._print_candidates({"group_name": "North", "media": "movie", "candidates": [
        {"id": 3001, "name": "North", "year": 2021, "datasource": "tmdb"},
        {"id": "tt0000999", "name": "North", "year": 2021, "datasource": "omdb"},
    ]}, as_json=False)
    printed = capsys.readouterr().out + capsys.readouterr().err

    assert "3001  North  (2021)  --movie-source tmdb" in printed
    assert "tt0000999  North  (2021)  --movie-source omdb" in printed


# ── A held suggestion is shown as held, with its reason ──────────────────

def test_match_marks_a_held_suggestion_differently_from_a_match_it_would_act_on(tmp_path):
    from app import cli

    sure, weak, conflict = three_results(tmp_path)
    weak["new_name"], sure["new_name"] = "weak-new.mkv", "sure-new.mkv"
    weak["decision_reason"] = "Confidence 0.50 is below the review threshold 0.60."
    missing = {"original": "/x/gone.mkv", "filename": "gone.mkv", "matched": False,
               "decision": "unmatched", "reason_codes": ["episode_missing"],
               "decision_reason": "S01E09 is not in 'Show': season 1 ends at episode 4."}

    assert cli._match_line(sure).startswith("  ✓ sure.mkv")
    held = cli._match_line(weak)
    assert held.startswith("  ? weak.mkv") and "→ weak-new.mkv" in held
    assert "held: Confidence 0.50 is below the review threshold 0.60." in held
    assert cli._match_line(missing).splitlines() == [
        "  ✗ gone.mkv", "      S01E09 is not in 'Show': season 1 ends at episode 4."]


def test_a_result_from_before_decisions_existed_still_prints(tmp_path):
    from app import cli

    old = {"filename": "a.mkv", "matched": True, "new_name": "A.mkv", "score": 0.9}

    assert cli._match_line(old).startswith("  ✓ a.mkv")


def test_rename_says_which_files_it_left_and_why(monkeypatch, tmp_path, capsys):
    results = three_results(tmp_path)
    results[1]["decision_reason"] = "Confidence 0.50 is below the review threshold 0.60."
    results[2]["decision_reason"] = "The file could not be placed for certain."

    reached, _ = cli_rename(monkeypatch, tmp_path, results)
    payload = json.loads(capsys.readouterr().out)

    assert reached == ["sure.mkv"]
    assert [(Path(left["original"]).name, left["reason"]) for left in payload["held_files"]] == [
        ("weak.mkv", "Confidence 0.50 is below the review threshold 0.60."),
        ("conflict.mkv", "The file could not be placed for certain.")]
    assert payload["held"] == 2


@pytest.mark.parametrize("as_json", [False, True])
def test_failed_commit_reports_recovery_path(tmp_path, monkeypatch, capsys, as_json):
    import argparse
    import errno
    from app import cli
    from app.core.history import RenameHistory

    row = three_results(tmp_path)[0]
    Path(row["original"]).write_bytes(b"complete")
    history = tmp_path / "history.json"
    history.write_text("[]")
    monkeypatch.setattr(cli.backend, "history", RenameHistory(history))
    monkeypatch.setattr(cli, "_match", lambda args: ({"results": [row]}, EXIT_OK))
    replace = os.replace

    def deny(staged, destination):
        if str(destination) == row["new_path"]:
            raise OSError(errno.ENOSPC, "full")
        replace(staged, destination)

    monkeypatch.setattr(os, "replace", deny)
    code = cli.cmd_rename(argparse.Namespace(
        json=as_json, yes=True, action="move", min_confidence=0.5,
        skip_conflicts=False, write_sidecars=False, datasource="tmdb", template=None))
    assert code == EXIT_PARTIAL
    text = capsys.readouterr().out
    retained = next((tmp_path / "out").glob(".cinesort-partial-*"))
    assert retained.read_bytes() == b"complete" and str(retained) in text
    if as_json:
        result = json.loads(text)["results"][0]
        assert result["retained_path"] == str(retained) and result["failure_phase"] == "commit"


def test_import_plan_blank_destination_and_held_name(library, tmp_path):
    from app.core import plan_io
    source = library / "Movie.2010.mkv"
    target = library / "Manual.mkv"
    doc = plan_io.build_plan([{"path": str(source)}], [
        {"matched": True, "manual": True, "new_path": str(target)}], {}, library, None)
    plan = tmp_path / "plan.json"
    for name, code in [("Manual.mkv", EXIT_OK), (None, EXIT_PARTIAL)]:
        doc["rows"][0]["destination"] = name
        plan.write_text(json.dumps(doc))
        result = run_cli("import-plan", str(plan), "--source-root", str(library), "--json", cwd=tmp_path)
        assert result.returncode == code
        data = json.loads(result.stdout)
        if name:
            assert data["matches"][0]["new_path"] == str(target)
        else:
            assert data["held"] == 1
        assert source.exists() and not target.exists()


@pytest.mark.parametrize("command,code", [
    (["rename", "."], EXIT_OK), (["watch", "--once"], EXIT_OK),
    (["scan", "missing"], EXIT_ERROR),
    (["import-plan", "missing", "--source-root", "."], EXIT_ERROR),
])
def test_json_early_returns(tmp_path, command, code):
    args = [str(tmp_path / arg) if arg in (".", "missing") else arg for arg in command]
    proc = run_cli(*args, "--json", cwd=tmp_path)
    assert proc.returncode == code
    assert isinstance(json.loads(proc.stdout), dict)
    if code:
        assert proc.stderr


@pytest.mark.parametrize("mode", ["held", "aborted", "busy", "ambiguous", "keeplink"])
def test_json_rename_outcomes(tmp_path, monkeypatch, capsys, mode):
    from app import cli
    from app.core.history import RenameHistory

    row = three_results(tmp_path)[1 if mode == "held" else 0]
    Path(row["original"]).write_bytes(b"video")
    monkeypatch.setattr(cli.backend, "history", RenameHistory(tmp_path / "history.json"))
    code = EXIT_AMBIGUOUS if mode == "ambiguous" else EXIT_OK
    monkeypatch.setattr(cli, "_match", lambda args: ({"results": [row]}, code))

    def busy(*args, **kwargs):
        raise cli.Busy("in use")

    def refuse(*args, **kwargs):
        raise OSError("link unavailable")

    if mode == "busy":
        monkeypatch.setattr(cli.backend, "_rename_sync", busy)
    monkeypatch.setattr(os, "symlink", refuse)
    monkeypatch.setattr(cli, "_confirm", lambda prompt: False)
    args = ["rename", str(tmp_path), "--json", "--action", "keeplink"]
    status = cli.main(args if mode == "aborted" else args + ["--yes"])
    output = capsys.readouterr()
    assert status == {"held": 2, "aborted": 1, "busy": 1, "ambiguous": 3, "keeplink": 2}[mode]
    data = json.loads(output.out)
    if mode == "keeplink":
        assert data["success"] == data["failed"] == 0 and data["partial"] == 1
        assert Path(row["new_path"]).read_bytes() == b"video"
        assert "could not be created" in output.err
    elif mode == "held":
        assert data["held"] == 1 and data["total"] == 0


def test_failed_watch_json(tmp_path, monkeypatch, capsys):
    from app import cli
    from tests.test_watches import rule
    monkeypatch.setattr(cli.backend, "load_watches", lambda: [rule(tmp_path / "gone")])
    status = cli.main(["watch", "--once", "--settle-seconds", "0", "--json"])
    assert status == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["outcomes"][0]["status"] == "error"


def test_partial_export_json(library, tmp_path):
    dest = tmp_path / "plan.json"
    proc = run_cli("export-plan", str(library), "--out", str(dest), "--json", cwd=tmp_path)
    assert proc.returncode == EXIT_PARTIAL, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["counts"] == json.loads(dest.read_text())["counts"]
    assert "rows" not in summary


@pytest.mark.parametrize("command", ["scan", "match", "rename"])
def test_cli_rejects_expanded_batch(tmp_path, monkeypatch, capsys, command):
    from app import cli
    monkeypatch.setattr(cli.backend, "MAX_BATCH_FILES", 1)
    for name in ("A.mkv", "B.mkv"):
        (tmp_path / name).touch()
    monkeypatch.setattr(cli.backend, "_file_entry", lambda p: pytest.fail("partial scan"))
    args = [command, str(tmp_path), "--json"]
    assert cli.main(args + (["--yes"] if command == "rename" else [])) == cli.EXIT_ERROR
    assert "subfolder" in json.loads(capsys.readouterr().out)["error"]
