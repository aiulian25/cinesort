"""Headless CLI — the same pipeline the web UI drives, without a browser.

    python -m app.cli scan   <folder>
    python -m app.cli match  <folder> [--template …] [--show-id N] [--json]
    python -m app.cli rename <folder> [--action move] [--yes] [--json]
    python -m app.cli watch --once

Importing app.main builds the FastAPI object but starts no server: load_config()
runs at import so API keys are available, and the startup hook that launches the
watch loop only fires under uvicorn. Every command therefore drives the exact
functions the HTTP endpoints drive — one implementation, two front doors.

Exit codes: 0 success · 1 error · 2 partial (something unmatched or failed) ·
3 ambiguous (a group needs --show-id / --movie-id).
"""

import sys

if sys.version_info < (3, 11):
    sys.exit("CineSort requires Python 3.11 or later.")

import argparse
import asyncio
import contextlib
import functools
import json
import uuid
from pathlib import Path
from typing import Optional

# Packaged launchers execute this absolute file under isolated Python.
# Import from the installation while relative arguments stay in the caller's cwd.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import __version__
from app import main as backend
from app.core import decision, plan_io, planner, scope
from app.core.jobs import Busy
from app.core.history import HistoryCommitError
from app.core.renamer import RenameAction

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_PARTIAL = 2
EXIT_AMBIGUOUS = 3

# A watch rule only touches files whose fingerprint — size, modification time
# and inode — held steady across several consecutive scans, which is what stops
# it from renaming a half-finished download. The always-on loop gets those
# polls for free from its interval; a one-shot run has to wait deliberately,
# once per poll the backend's settling window demands.
DEFAULT_SETTLE_SECONDS = 10.0


@contextlib.contextmanager
def _json_safe_stdout(as_json: bool):
    """Keep stdout clear of everything but this command's own document.

    Under --json the document IS the protocol, and one stray print from the
    library this command drives — a provider warning, a recovery note — makes
    it unparseable for the tool reading it. Those are diagnostics, so for the
    duration of the backend work stdout is pointed at stderr; the command
    writes its document afterwards, to the real one.
    """
    if not as_json:
        yield
        return
    with contextlib.redirect_stdout(sys.stderr):
        yield


def _err(message: str) -> None:
    sys.stderr.write(message + "\n")


def _out(message: str) -> None:
    sys.stdout.write(message + "\n")


def _note(message: str, as_json: bool) -> None:
    """Human commentary. Under --json it goes to stderr so stdout stays a
    single valid document for `jq`."""
    (sys.stderr if as_json else sys.stdout).write(message + "\n")


def _resolve_input_path(raw: str, action: str) -> Path:
    """Expand, resolve and scope-check one path.

    CINESORT_SCOPE_TO_BROWSE_ROOTS confines the file-touching HTTP endpoints;
    the CLI is another file-touching entry point into the same deployment, so
    it honours the same switch rather than quietly being the way around it.
    """
    path = Path(raw).expanduser().resolve()
    if not path.exists():
        raise ValueError(f"Path does not exist: {raw}")
    scope.require(path, action)
    return path


# ── scan ──────────────────────────────────────────────────────────────────

def _command(handler):
    """Keep diagnostics (including interactive prompts) off JSON stdout."""
    @functools.wraps(handler)
    def run(args):
        args.document = None
        with _json_safe_stdout(args.json):
            try:
                code = handler(args)
            except (Exception, KeyboardInterrupt) as exc:
                reason = ("Interrupted." if isinstance(exc, KeyboardInterrupt)
                          else backend._sanitize_error(exc))
                _err(reason)
                args.document = {"error": reason}
                code = EXIT_ERROR
        if args.json:
            document = args.document if args.document is not None else {
                "error": "Command failed. See stderr.", "exit_code": code}
            _out(json.dumps(document, indent=2, default=str))
        return code
    return run


@_command
def cmd_scan(args) -> int:
    target = _resolve_input_path(args.path, "Scanning")
    data = backend._scan_dir_sync(str(target), not args.no_recursive,
                                  {"seen": 0, "media": 0}, args.include_extras)
    files = data["files"]

    if args.json:
        args.document = data
        return EXIT_OK

    if not files:
        _out("No media files found.")
        return EXIT_OK

    width = max(len(f["filename"]) for f in files)
    for f in files:
        season, episode = f.get("season"), f.get("episode")
        sxe = f"S{season:02d}E{episode:02d}" if season is not None and episode is not None else ""
        _out(f"{f['filename']:<{width}}  {f['media_type']:<7}  "
             f"{(f.get('clean_name') or ''):<32}  {sxe:<8}  {f.get('year') or ''}")
    skipped = data.get("skipped") or 0
    _out(f"\n{len(files)} media file(s)."
         + (f" {skipped} sample(s)/extra(s) skipped." if skipped else ""))
    return EXIT_OK


# ── match ─────────────────────────────────────────────────────────────────

def _match(args, *, scanned=None) -> tuple[dict, int]:
    """Scan + match. Returns (response, exit_code) using the same response
    shape as POST /api/match."""
    target = _resolve_input_path(args.path, "Scanning")
    destination = None
    if args.destination:
        destination = str(_resolve_input_path(args.destination, "The destination folder"))

    scan = backend._scan_dir_sync(str(target), not args.no_recursive,
                                  {"seen": 0, "media": 0}, args.include_extras)
    if scan.get("skipped"):
        _note(f"{scan['skipped']} sample(s)/extra(s) skipped "
              f"(--include-extras to keep them).", args.json)
    if not scan["files"]:
        _note("No media files found.", args.json)
        return {"results": [], "conflicts": [], "source_errors": {}}, EXIT_OK

    if scanned is not None:
        scanned.update((f["path"], f) for f in scan["files"])
    request = backend.MatchRequest(
        files=scan["files"],
        datasource=args.datasource,
        template=args.template,
        selected_show_id=args.show_id,
        selected_show_name=args.show_name,
        selected_movie_id=args.movie_id,
        selected_show_source=args.show_source,
        selected_movie_source=args.movie_source,
        output_dir=destination,
    )
    data = asyncio.run(backend._match_files_impl(request, progress={}))

    if data.get("needs_selection"):
        return data, EXIT_AMBIGUOUS

    unmatched = sum(1 for r in data["results"] if not r["matched"])
    return data, (EXIT_PARTIAL if unmatched else EXIT_OK)


def _print_candidates(data: dict, as_json: bool) -> None:
    source = data.get("source")
    total = data.get("total_candidates")
    shown = len(data.get("candidates") or [])
    _note(f"Ambiguous — '{data.get('group_name')}' matches several records. "
          f"Re-run with --show-id (series) or --movie-id (film):", as_json)
    # Which provider these ids belong to. A TV search that fell back to the
    # other source offers ITS candidates, and passing one of those ids without
    # --show-source would look it up on the wrong provider.
    if source:
        _note(f"  (ids are {source} ids"
              + (f"; add --show-source {source}" if source != "tmdb" else "")
              + ")", as_json)
    for candidate in data.get("candidates") or []:
        # A film prompt can mix providers, and an id only means something to
        # the provider it came from — so each line says whose it is, in the
        # words the flag takes.
        provider = candidate.get("datasource")
        _note(f"  {candidate.get('id')}  {candidate.get('name') or candidate.get('title')}"
              f"  ({candidate.get('year') or '?'})"
              + (f"  --movie-source {provider}" if provider else ""), as_json)
    if total and total > shown:
        _note(f"  … {total - shown} more local choices not shown; narrow the name or pick one above.",
              as_json)
    if data.get("tmdb_more_available"):
        _note("  TMDb reports more search results. Only the first page was fetched.", as_json)


@_command
def cmd_match(args) -> int:
    with _json_safe_stdout(args.json):
        data, code = _match(args)

    if args.json:
        args.document = data
        if code == EXIT_AMBIGUOUS:
            _print_candidates(data, True)
        return code

    if code == EXIT_AMBIGUOUS:
        _print_candidates(data, False)
        return code

    for result in data["results"]:
        _out(_match_line(result))
    for source, error in (data.get("source_errors") or {}).items():
        _note(f"{source}: {error}", False)
    return code


def _why_held(result: dict) -> str:
    return result.get("decision_reason") or result.get("reason") or "held for review"


def _match_line(result: dict) -> str:
    """One file of `cinesort match`. A suggestion that `rename` would leave
    in place is not printed like a match that it would act on: both used to
    get the same tick."""
    if not result["matched"]:
        return f"  ✗ {result['filename']}\n      {_why_held(result)}"
    proposed = f"{result['filename']}\n      → {result['new_name']}  ({result['score']})"
    if result.get("decision", decision.CONFIRMED) == decision.CONFIRMED:
        return f"  ✓ {proposed}"
    return f"  ? {proposed}\n      held: {_why_held(result)}"


# ── rename ────────────────────────────────────────────────────────────────

def _confirm(prompt: str) -> bool:
    """Ask before touching files. A non-interactive caller that did not pass
    --yes is refused rather than prompted into a hang (cron, CI, docker exec
    without -t all land here)."""
    if not sys.stdin.isatty():
        _err("Refusing to rename without confirmation: stdin is not a terminal. "
             "Pass --yes to run unattended.")
        return False
    try:
        return input(prompt).strip().lower() in {"y", "yes"}
    except EOFError:
        return False


@_command
def cmd_rename(args) -> int:
    with _json_safe_stdout(args.json):
        data, code = _match(args)
    if code == EXIT_AMBIGUOUS:
        args.document = data
        _print_candidates(data, args.json)
        return code

    threshold = (args.min_confidence if args.min_confidence is not None
                 else backend._thresholds()[1])
    # The same decision context the UI and the watcher record. Without it a
    # CLI-created history row could not say why the file was renamed, and
    # could not be re-applied under another template later: the confidence,
    # the provider, the template that produced THIS name, and the render
    # inputs behind it were all dropped on the floor.
    operations = [
        {"original": r["original"], "new_path": r["new_path"],
         "metadata": r.get("metadata"), "is_subtitle": bool(r.get("is_subtitle")),
         "confirmed_match": True,
         "confidence": r.get("score"),
         "datasource": (r.get("metadata") or {}).get("datasource") or args.datasource,
         # The template that produced THIS name: --template may be unset, in
         # which case the backend chose the default for the media type, and
         # the snapshot is what knows which one.
         "template": (r.get("naming") or {}).get("template") or args.template,
         "naming": r.get("naming")}
        for r in data["results"]
        # The one gate every unattended path shares. --min-confidence moves
        # the score floor and nothing else: a match held for any other reason
        # stays held however low the floor is set.
        if decision.eligible(r, threshold)
    ]
    held = len(data["results"]) - len(operations)
    acting_on = {op["original"] for op in operations}
    # Which files are being left where they are, and why — a count alone
    # sent people to the web page to find out.
    held_files = [{"original": r["original"], "reason": _why_held(r)}
                  for r in data["results"] if r["original"] not in acting_on]

    # Judged for the action this command will actually run: a RENAME lands
    # beside its source, so the match's own list (computed for a move) can
    # both miss a real collision and report one that is not there.
    action = RenameAction(args.action)
    conflicts = planner.find_conflicts(operations, action)
    if conflicts and not args.skip_conflicts:
        _err(f"{len(conflicts)} conflict(s) — resolve them in the UI, or re-run "
             f"with --skip-conflicts to rename everything else:")
        for conflict in conflicts:
            _err(f"  {conflict['message']}")
        return EXIT_ERROR
    if conflicts:
        contested = {path for c in conflicts
                     for path in (c.get("files") or [c.get("file")])}
        held += sum(1 for op in operations if op["original"] in contested)
        held_files += [{"original": path, "reason": conflict["message"]}
                       for conflict in conflicts
                       for path in (conflict.get("files") or [conflict.get("file")])
                       if path in acting_on]
        operations = [op for op in operations if op["original"] not in contested]

    if not args.json:
        for left in held_files:
            _out(f"  left in place: {Path(left['original']).name}\n      {left['reason']}")

    if not operations:
        args.document = {"action": action.value, "batch_id": None,
                         **backend.operation_counts([]), "held": held,
                         "held_files": held_files, "results": [], "sidecar_errors": []}
        _note(f"Nothing to rename ({held} file(s) left in place).", args.json)
        return EXIT_PARTIAL if held else EXIT_OK

    _note(f"{len(operations)} file(s) to {action.value}"
          + (f", {held} left in place (held for review, below {threshold} or conflicted)."
             if held else "."),
          args.json)
    if not args.json:
        for op in operations:
            _out(f"  {Path(op['original']).name}\n      → {op['new_path']}")

    if not args.yes and not _confirm(f"Proceed with {action.value}? [y/N] "):
        args.document = {"error": "Aborted.", "aborted": True}
        _note("Aborted.", args.json)
        return EXIT_ERROR

    batch_id = str(uuid.uuid4())
    # The same library claim the UI and the watcher take. The CLI is a second
    # process, so the in-process coordinator cannot see it: without this, a
    # `cinesort rename` and a desktop rename interleave over one library.
    try:
        for note in backend.history.recover():
            _note(f"recovered from an interrupted run — {note}", args.json)
        results, _ = backend._rename_sync(
            operations, action, batch_id,
            {"current": 0, "total": len(operations), "file": ""},
            store=backend.history)
    except HistoryCommitError as exc:
        _err(str(exc))
        return EXIT_ERROR
    except Busy as exc:
        _err(f"Nothing was renamed: {exc}")
        return EXIT_ERROR
    except (OSError, ValueError) as exc:
        _err(f"Nothing was renamed: {exc}")
        return EXIT_ERROR
    backend._remember_renamed(operations, results, action)

    sidecar_errors: list = []
    if args.write_sidecars and action != RenameAction.TEST:
        sidecar_errors = asyncio.run(backend._write_batch_sidecars(operations, results))

    counts = backend.operation_counts(results)
    succeeded = counts["success"]
    for result in results:
        if result.get("partial"):
            _err(f"  {result['original']}: {result['partial']}")
    payload = {"action": action.value, "batch_id": batch_id, **counts,
               "held": held, "held_files": held_files, "results": results,
               "sidecar_errors": sidecar_errors}

    if args.json:
        args.document = payload
    else:
        for r in results:
            if not r["success"]:
                _out(f"  ✗ {r['original']}\n      {r['error']}")
        _out(f"\n{action.value}: {succeeded}/{len(results)} succeeded. batch {batch_id}")
        for error in sidecar_errors:
            _err(f"  sidecar: {error}")

    return EXIT_OK if succeeded == len(operations) and not held else EXIT_PARTIAL


# ── watch ─────────────────────────────────────────────────────────────────

async def _watch_once(settle_seconds: float, rules=None) -> list:
    """One pass over every enabled rule.

    The backend acts on a file whose fingerprint has been unchanged for
    `_watch_settle_polls()` consecutive polls, and a fresh process starts with
    nothing recorded, so this makes that many observations plus the first one,
    `settle_seconds` apart. Skipping the wait would either do nothing at all or
    defeat the half-finished-download guard.
    """
    if rules is None:
        rules = backend.enabled_rules(backend.load_watches())
    outcomes = []
    if not rules:
        return outcomes
    polls = backend._watch_settle_polls() + 1
    for poll in range(polls):
        if poll and settle_seconds > 0:
            await asyncio.sleep(settle_seconds)
        for rule in rules:
            outcomes.extend(await backend._watch_one(rule))
        if settle_seconds <= 0:
            break
    return outcomes


@_command
def cmd_watch(args) -> int:
    if not args.once:
        _err("Only --once is supported: the always-on loop belongs to the server "
             "(run the app, or schedule this command from cron/systemd).")
        return EXIT_ERROR

    rules = backend.enabled_rules(backend.load_watches())
    if not rules:
        args.document = {"rules": 0, "log": [], "outcomes": []}
        _note("No enabled watch rules.", args.json)
        return EXIT_OK

    previous = list(backend._watch_log)
    outcomes = asyncio.run(_watch_once(args.settle_seconds, rules))
    entries = [entry for entry in backend._watch_log if all(entry is not old for old in previous)]

    if args.json:
        args.document = {"rules": len(rules), "log": entries, "outcomes": outcomes}
    else:
        for entry in entries:
            _out(f"  {entry['ts']}  {entry['folder']}: {entry['message']}")
        if not entries:
            _out(f"  {len(rules)} rule(s) checked, nothing to do.")
    statuses = {item["status"] for item in outcomes}
    if "error" in statuses:
        return EXIT_ERROR
    if "ambiguous" in statuses:
        return EXIT_AMBIGUOUS
    if statuses.intersection({"retry", "exhausted", "retained", "held", "partial"}):
        return EXIT_PARTIAL
    return EXIT_OK


# ── argument parsing ──────────────────────────────────────────────────────

def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", help="folder or file to process")
    parser.add_argument("--no-recursive", action="store_true",
                        help="do not descend into subfolders")
    parser.add_argument("--include-extras", action="store_true",
                        help="also list release samples and Extras/Featurettes folders "
                             "(skipped by default — a sample collides with its own feature)")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output on stdout (notes go to stderr)")


def _add_match_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--datasource", default="tmdb",
                        choices=["tmdb", "tvmaze", "omdb", "musicbrainz"])
    parser.add_argument("--template", default=None,
                        help="naming template, e.g. '{name} - {s00e00} - {title}'")
    parser.add_argument("--destination", default=None,
                        help="organize into this folder instead of in place")
    parser.add_argument("--show-id", type=int, default=None,
                        help="match every series file against this show id")
    parser.add_argument("--show-name", default=None, help="title for --show-id")
    parser.add_argument("--show-source", default=None, choices=["tmdb", "tvmaze"],
                        help="provider --show-id belongs to, when it is not "
                             "--datasource (an ambiguous fallback says which)")
    parser.add_argument("--movie-id", default=None,
                        help="match every film against this record id")
    parser.add_argument("--movie-source", default=None, choices=["tmdb", "omdb"],
                        help="provider --movie-id belongs to")


# ── portable plans ────────────────────────────────────────────────────────

@_command
def cmd_export_plan(args) -> int:
    """Match, then write the result as a document instead of renaming."""
    target = _resolve_input_path(args.path, "Scanning")
    source_root = Path(args.source_root).expanduser() if args.source_root else target
    if not source_root.is_dir():
        _err(f"Source root is not a folder: {source_root}")
        return EXIT_ERROR

    scanned = {}
    with _json_safe_stdout(True):
        data, code = _match(args, scanned=scanned)
    if code == EXIT_AMBIGUOUS:
        args.document = data
        _print_candidates(data, args.json)
        return code

    destination = Path(args.destination).expanduser() if args.destination else None
    # The matcher can reorder rows. Carry the scan evidence by source path.
    files = [scanned.get(result["original"], {"path": result["original"]})
             for result in data["results"]]
    try:
        document = plan_io.build_plan(
            files, data["results"],
            {"template": args.template, "action": "move", "datasource": args.datasource},
            source_root, destination)
    except plan_io.PlanError as exc:
        _err(str(exc))
        return EXIT_ERROR

    text = json.dumps(document, indent=2, default=str)
    if args.out:
        Path(args.out).expanduser().write_text(text, encoding="utf-8")
        args.document = {"out": args.out, "counts": document["counts"],
                         "skipped": document["skipped"]}
        _note(f"Wrote {document['counts']['rows']} row(s) to {args.out}", args.json)
    elif args.json:
        args.document = document
    else:
        _out(text)
    return EXIT_PARTIAL if document["skipped"] else code


@_command
def cmd_import_plan(args) -> int:
    """Read a plan and report what it would do here. Renames nothing."""
    source_root = Path(args.source_root).expanduser()
    if not source_root.is_dir():
        _err(f"Source root is not a folder: {source_root}")
        return EXIT_ERROR
    destination = Path(args.destination).expanduser() if args.destination else None

    if destination is not None and not destination.is_dir():
        _err(f"Destination is not a folder: {destination}")
        return EXIT_ERROR
    try:
        document = plan_io.parse_plan(Path(args.plan).expanduser().read_text(encoding="utf-8"))
        resolved = plan_io.resolve_plan(document, source_root, destination)
    except (plan_io.PlanError, OSError) as exc:
        _err(str(exc))
        return EXIT_ERROR

    if args.json:
        args.document = resolved
    else:
        for entry, match in zip(resolved["files"], resolved["matches"]):
            if entry["state"] != "ok":
                _out(f"  ! {entry['filename']}\n      held: {match['plan_error'] if match else entry['state']}")
            elif match and match.get("new_name"):
                _out(f"  ✓ {entry['filename']}\n      → {match['new_name']}")
            else:
                _out(f"  · {entry['filename']}\n      no proposed name in this plan")
        _note(f"{len(resolved['files'])} row(s), {resolved['held']} held, "
              f"{resolved['refused']} refused", False)
    # Held rows are the reason this command exists: say so in the exit code.
    return EXIT_PARTIAL if (resolved["held"] or resolved["refused"]) else EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="CineSort without a browser — scan, match and rename from a shell.")
    parser.add_argument("--version", action="version", version=f"CineSort {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="list detected media without contacting a provider")
    _add_common(scan)
    scan.set_defaults(func=cmd_scan)

    match = sub.add_parser("match", help="scan, then look up metadata and preview new names")
    _add_common(match)
    _add_match_options(match)
    match.set_defaults(func=cmd_match)

    rename = sub.add_parser("rename", help="match, then actually rename")
    _add_common(rename)
    _add_match_options(rename)
    rename.add_argument("--action", default="move",
                        choices=sorted(a.value for a in RenameAction),
                        help="'test' is a dry run (default: move)")
    rename.add_argument("--yes", "-y", action="store_true", help="skip the confirmation")
    rename.add_argument("--min-confidence", type=float, default=None,
                        help="score floor (default: the app's review threshold)")
    rename.add_argument("--skip-conflicts", action="store_true",
                        help="rename everything that is not contested instead of refusing")
    rename.add_argument("--write-sidecars", action="store_true",
                        help="also write Kodi/Jellyfin .nfo and poster art")
    rename.set_defaults(func=cmd_rename)

    export_plan = sub.add_parser(
        "export-plan", help="match, then write a portable plan instead of renaming")
    _add_common(export_plan)
    _add_match_options(export_plan)
    export_plan.add_argument("--out", default=None,
                             help="file to write (default: stdout)")
    export_plan.add_argument("--source-root", default=None,
                             help="root the plan's paths are relative to "
                                  "(default: the path being scanned)")
    export_plan.set_defaults(func=cmd_export_plan)

    import_plan = sub.add_parser(
        "import-plan", help="read a plan and report what it would do here (renames nothing)")
    import_plan.add_argument("plan", help="the plan file to read")
    import_plan.add_argument("--source-root", required=True,
                             help="folder on THIS machine holding the plan's files")
    import_plan.add_argument("--destination", default=None,
                             help="folder on THIS machine to place the new names under")
    import_plan.add_argument("--json", action="store_true")
    import_plan.set_defaults(func=cmd_import_plan)

    watch = sub.add_parser("watch", help="run the saved watch rules once and exit")
    watch.add_argument("--once", action="store_true", required=True,
                       help="required: this command never loops")
    watch.add_argument("--settle-seconds", type=float, default=DEFAULT_SETTLE_SECONDS,
                       help="gap between the polls that protect in-progress downloads "
                            f"(default {DEFAULT_SETTLE_SECONDS:g}; 0 makes a single pass, "
                            "which can never reach the settling window)")
    watch.add_argument("--json", action="store_true")
    watch.set_defaults(func=cmd_watch)

    return parser


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
