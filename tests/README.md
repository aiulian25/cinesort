# Tests

Regression guards for the seams where CineSort's bugs have actually lived:
filename detection, template/path building, and the manual-match overrides.

## Running them

pytest is a **dev-only** dependency and is deliberately NOT installed into
`.venv`: `package.json` ships that venv wholesale into every deb/rpm/AppImage
(`extraResources`), so anything installed there lands on users' disks. It is
installed beside it instead:

```bash
.venv/bin/pip install --target .devtools "pytest>=8.0"     # once
PYTHONPATH=.devtools .venv/bin/python3 -m pytest tests/ -q
```

`tests/` is excluded from both build targets already — `package.json` packs
only `electron/**` and `app/**`, and the Dockerfile copies only `app/`. Nothing
here reaches a released artifact.

The Node suites run on their own too, and the Python suite runs each of them
through a wrapper (`test_frontend_*.py`, `test_electron_security.py`,
`test_runtime_packaging.py`) so one command covers everything:

```bash
node --test tests/electron/*.test.js tests/frontend/*.test.js
```

`npm test` runs both halves, and it is what every publishing step is gated on
— `npm run gh:upload` and `npm run docker:release` refuse to start until it
passes (`package.json`: `pregh:upload`, `predocker:release`).

## What each file covers

Every file below is checked against this table by
`test_release_gate.py::test_every_test_file_is_listed_in_the_tests_readme`: a
new suite that is not documented here fails the suite.

### Matching and naming

| File | Guards against |
|---|---|
| `test_detector.py` | F8 noise tokens diluting the title; the regexes eating real titles (`The Italian Job`, `Spider-Man`); SxE/date/anime/multi-episode detection regressions |
| `test_formatter.py` | F7 over-long names — byte (not character) limits, multi-byte safety, extension survival; template separators versus slashes inside a title |
| `test_match_overrides.py` | F4/F5 explicit picks being refused or silently dropped; the `pinned` contract, including subtitle inheritance |
| `test_match_confidence.py` | FIX-012 — an exact `S01E01` making an unrelated show look certain |
| `test_compare.py` | FEAT-003 candidate comparison — every provider reduced to one shape, a field nobody publishes reported as missing rather than blank, and one candidate failing not taking the other with it |
| `test_season_fetch.py` | F19 concurrent season fetching, and renumbering from an incomplete fetch |
| `test_imdb_lookup.py` | F8 `tt…` id resolution across every provider |
| `test_aliases.py` | F2 remembered picks — "match it once manually, then rename the rest" |
| `test_provider_failures.py` | FIX-023 — an outage reading as a poor match, a revoked key retried five more ways |
| `test_music_art.py` | F23 album art travelling with the tracks it belongs to |
| `test_audio_tags.py` | FEAT-009 embedded tags as evidence — bounded parsing of hostile or truncated files, reading never writing, and a tag and a folder disagreeing without one silently winning |
| `test_music_releases.py` | FEAT-010 choosing an edition — disc positions surviving, the album artist on a compilation, and a mapping nobody is sure of being held for review |
| `test_fingerprint.py` | FEAT-011 acoustic identification — that it stays OFF without a key or fpcalc and sends nothing, that only the files asked about are fingerprinted, and that a filename never reaches a shell |

### Planning, renaming and recovery

| File | Guards against |
|---|---|
| `test_planner.py` | FIX-010 — the plan that is shown is the plan that runs |
| `test_capacity.py` | FEAT-006 the capacity forecast — a same-filesystem move costing nothing, a link costing a directory entry, and a filesystem that does not answer reported as unknown rather than fine |
| `test_sessions.py` | FEAT-001 saved reviews — decisions surviving a restart, a file that moved or changed coming back held, resuming acting on nothing, and an id that names a file |
| `test_plan_io.py` | FEAT-002 portable plans — the same document placing correctly under a different root, paths that escape being refused, consent that cannot arrive in a file, and a fingerprint a JavaScript client would have rounded |
| `test_replan.py` | FIX-009 — a remap swapping whole match objects between rows |
| `test_renamer.py` | F22 quality upgrades that displace an existing file; partial copies and move-plus-link failures |
| `test_episode_orders.py` | FEAT-012 alternate episode orders — a map that contradicts itself refused at save time, aired order staying the default until a map is activated, a position the map omits held rather than guessed, an honest score that still keeps its selection, and the order name and version travelling with the match |
| `test_inventory.py` | FEAT-008 the read-only library inventory — broken symlinks, orphan companions, names detection cannot read, an empty folder named as a possible missing mount, no media file opened, and no claim that an episode is missing |
| `test_checksums.py` | FEAT-007 byte-identical duplicates — same size not meaning identical, files differing only at the end, a cancel that changes nothing, and no automatic deletion |
| `test_history.py` | F13 the log recording what was done but not why; reapply inputs and undo identity |
| `test_journal.py` | FIX-003 whole-batch validation and the durable operation journal |
| `test_store_concurrency.py` | H-2 — the settings stores (prefs, profiles, remembered matches, episode orders) keep every write when real PROCESSES race, and failing to remember a pick never fails a match |
| `test_jobs.py` | FIX-007 admission, ownership and cross-process locking |
| `test_cancel.py` | F11 cancelling a running scan or match |
| `test_sidecar.py` | F7 Kodi/Jellyfin sidecars — posters, overwrite rules, scoping |
| `test_watches.py` | F16 per-rule watch intent, the unattended confidence floor and watch-ready state |

### Interfaces and configuration

| File | Guards against |
|---|---|
| `test_cli.py` | F18 the headless entry point, run as a subprocess the way cron does |
| `test_settings.py` | F14 runtime tuning validated as one coherent configuration; secret-bearing files written privately |
| `test_prefs.py` | F15 shared preferences — the merge, the revision, and two browsers editing at once |
| `test_profiles.py` | FEAT-004 named profiles — the bundle round-tripping, unique names, a destination outside the allowed roots refused, and a profile that cannot lower the confidence gate |
| `test_browse.py` | FIX-027 the media contract, a listing off the event loop, and bounded directories |
| `test_media_probe.py` | FEAT-005 reading what a file actually is — measured kept apart from claimed, release tags matched to codec names, a hung probe abandoned, and results cached by file identity |
| `test_version.py` | The version agreeing across all four release targets |

### Trust boundaries

| File | Guards against |
|---|---|
| `test_api_security.py` | FIX-004 the trust boundary in front of every endpoint |
| `test_login.py` | Password sign-in for a browser on another machine — the generated password, the strength policy, lockout, changing it, and where sign-in does not apply |
| `test_matching_corpus.py` | CS-001 offline known answers — empty files and synthetic catalogues through the real scan, matcher and watch worker; today's wrong decisions reproduced, the desired ones as strict expected failures |
| `test_benchmarks.py` | CS-007 the benchmark workloads in `tests/benchmarks/` at a small size — two runs give the same decisions and operation counts, the counts the roadmap targets are pinned, the runner's report shape; never a timing |
| `test_provider_cache.py` | CS-015 the provider cache — two bounded least-recently-used tiers, expiry, one shared request for simultaneous identical reads, cancellation and failure, separate event loops, no stale refill after a clear, and what a running match keeps |
| `test_release_verification.py` | CS-027 the release as a whole — both known-answer sets (the development corpus and the held-out set) with no wrong automatic rename, no known failure, every hard conflict held and every control keeping its record and name; `release_report.py` prints the counts by media type |
| `test_match_store.py` | CS-021 what a renamed file was confirmed as, reused after a restart — offline re-render, what invalidates reuse (replacement, episode order, ids, numbers, language, a pick), what is never learned, forget/clear, an unreadable, newer or failing store, bounds |
| `test_path_scoping.py` | F10 `CINESORT_SCOPE_TO_BROWSE_ROOTS`, at the filesystem primitives |
| `test_frontend_security.py` | FIX-005 the escaping policy, from the Python suite |
| `test_electron_security.py` | FIX-006 what the desktop shell trusts, from the Python suite |
| `frontend/security.test.js` | FIX-005 escaping and URL policy, against the production bundle |
| `electron/security.test.js` | FIX-006 the shell's own boundary |

### Desktop packaging and updates

| File | Guards against |
|---|---|
| `test_runtime_packaging.py` | FIX-016 the Python runtime a package ships, and who resolves it |
| `test_update_metadata.py` | FIX-015 release metadata the updater can actually verify |
| `electron/runtime.test.js` | FIX-016 runtime resolution, architecture mismatch, venv repair |
| `electron/updater.test.js` | FIX-015 the download and staging boundary |

### Frontend behavior

| File | Guards against |
|---|---|
| `test_frontend_lifecycle.py` | Wrapper — runs `frontend/lifecycle.test.js` from the Python suite |
| `test_frontend_preferences.py` | Wrapper — runs `frontend/preferences.test.js` |
| `test_frontend_accessibility.py` | Wrapper — runs `frontend/accessibility.test.js` |
| `frontend/lifecycle.test.js` | Deferred replies arriving out of order against the production IIFE |
| `frontend/preferences.test.js` | FIX-026 a delayed preference sync overwriting what was just typed |
| `frontend/accessibility.test.js` | FIX-028 modal focus, announcements, keyboard remap, and token contrast |
| `frontend/candidates.test.js` | FEAT-003 comparing two candidates — the third tick refused, missing fields labelled, provenance visible, and the choice completable from the keyboard |
| `test_frontend_candidates.py` | Wrapper — runs `frontend/candidates.test.js` |

### Release machinery and container operations

| File | Guards against |
|---|---|
| `test_release_gate.py` | FIX-029 publishing without the suite; untracked or stale resolutions; an undocumented suite |
| `test_docs_consistency.py` | FIX-031 the README drifting from `package-lock.json`/`Dockerfile`, build instructions that assume an environment they never create, and a module claiming a source `docs/PROVENANCE.md` does not record |
| `test_entrypoint.sh` | FIX-030 invalid or root PUID/PGID, a moved `CINESORT_DATA_DIR`, an unwritable volume, an explicit `user:`, and somebody else's files being chowned |

`test_entrypoint.sh` is the one suite that is **not** part of `npm test`: it
builds and runs real containers, which needs docker and takes a couple of
minutes. Run it directly, against the image you care about:

```bash
tests/test_entrypoint.sh                 # builds ./Dockerfile first
tests/test_entrypoint.sh cinesort:latest # or check an image you already have
```

CI runs it in the `image` job. Every case uses `--rm` and its own throwaway
directory under `$TMPDIR`; nothing outside that directory is touched.

## Runtime matrix

The workflow defines the following checks. Consult the run logs for actual platform results.

| Target | Check | Limits |
|---|---|---|
| Python regressions | Local project environment and CI Python 3.11 | Image smoke checks do not run the entire suite |
| Linux containers | x64 and ARM64 jobs for 3.11, 3.12 and 3.13 run `tools/smoke_image.sh IMAGE` and `tests/test_entrypoint.sh IMAGE` | Pre-publish checks use the default 3.11 only |
| Linux desktop | Each native runner builds deb, rpm and AppImage with system Python 3.11+ and runs `npm run verify:desktop -- --arch x64` or the arm64 equivalent | Extracted backend and CLI only. No package-manager installation, window or screen reader |
| Browser | Node harness executing the production renderer | Real browser checks are separate |

The desktop report compares the target manifest, Python tree, ELF architecture and installed distribution metadata with the release lock. Add `--strict` to reject version differences. The image smoke script prints its external log path, uses temporary in-memory data and removes its own container and any image it built on exit. With an existing image it preserves that image. The entrypoint suite also checks the sign-in path and user IDs.

## State isolation

Pytest collection, the release report and the benchmark command call `tests/_isolation.py` before importing the app. Each process gets a private home, empty history and clean settings. Live HTTP transports accept only loopback requests. Unexpected external requests fail verification even if a provider catches the error. Use in-memory transports for synthetic provider replies.

Nothing in the suite may touch the developer's own data, and a test that
reaches `$HOME` has already done damage by the time it is noticed. The
conventions, all of which exist because something once escaped:

- **Filesystem work goes under pytest's `tmp_path`**, which is created per
  test and thrown away. Never a fixed path under `/tmp`, never the repo.
- **`CINESORT_DATA_DIR` is redirected with `monkeypatch.setenv`** in any test
  that reaches configuration, preferences, watch rules or the journal, so
  `~/.config/cinesort` is never read or written.
- **`main.history` is a module-level singleton bound at import.** Pointing
  `CINESORT_DATA_DIR` at a temporary directory is *not* enough for it —
  replace the object itself
  (`monkeypatch.setattr(main, "history", RenameHistory(tmp_path / "h.json"))`),
  and pre-write `[]` into that file, because an empty location triggers the
  one-time migration of `~/.renamer_history.json`. Tests that skipped this
  wrote rows into the developer's real log.
- **Environment variables are set through `monkeypatch`**, never
  `os.environ[...] = …`: a leaked variable changes the behaviour of whatever
  runs after it, and a suite that passes alone then fails in the full run.
- **`TestClient` is built with `base_url=LOOPBACK_BASE_URL`** from
  `conftest.py`. The API's trust boundary treats anything else as remote, so
  a request from the wrong base URL is refused before it reaches the handler.
- **`tests/test_entrypoint.sh` works in `$(mktemp -d)` with `--rm`
  containers**, and clears that directory from inside a container at the end
  because the files belong to other uids by then.

No network: the match tests stub the provider clients, so the suite runs
offline and identically on every platform. `tests/test_cli.py` additionally
points the subprocess at a refused proxy, so a live provider cannot decide a
test's exit code.

## Release report

```bash
PYTHONPATH=.devtools .venv/bin/python3 -m tests.release_report          # add --json for the full record
```

Matches two sets of files whose right answer is known and counts, by media type, what happened to each: renamed unattended and right, renamed unattended and **wrong**, right record under a wrong name, held as it should be, held when it need not have been, or missed. Exit status 1 if anything is in a box a release must not contain. `tests/test_release_verification.py` asserts the same on every run.

- Version 2 adds `fixtures/matching/labels-v2.json` alongside the original sets. It checks submitted paths, recording IDs, edition and position when applicable, and counts incorrect held answers separately. The 19 development files and 27 holdout files include 25 automatic decisions (23 watch submissions and two eligible matches). Historical results use the original criteria.
- The v2 runner gives the already organized `album-folder` control a separate destination. This exercises all three watch submissions while preserving the historical fixture and its expected answers.
- `fixtures/matching/corpus.json` — the cases the matching work was developed against.
- `fixtures/matching/holdout.json` — written before it was run. **Do not tune it**: an answer the app gets wrong stays in the file and shows up as a failure, and a correction to the fixture itself is recorded in its `about.corrections`. Add new cases the same way — write the right answer first, then run.

To compare with an older version, extract its `app/` beside a copy of this `tests/` folder (`git archive <rev> app | tar -x -C <scratch>`) and run the same command there. Versions before the decision model need a stand-in for `app.core.decision.eligible` (matched, a destination, and a score at or above the review floor), which is what their watch rules used.

The benchmark workloads (below) are the other half: run them with `--repeat 20` for a 95th percentile, on both versions, with the same `--latency-ms`.

## Benchmarks

`tests/benchmarks/` rebuilds the workloads of the roadmap's speed table on
synthetic catalogues and temporary files. They are standalone: `npm test` runs
only `test_benchmarks.py`, which checks at a small size that two runs give the
same decisions and the same operation counts. No timing is ever a pass
criterion, and nothing here contacts a provider or downloads a browser.

```bash
# every workload: 1 warmup + 5 measured runs, medians beside the historical numbers
PYTHONPATH=.devtools .venv/bin/python3 -m tests.benchmarks.run

# one workload, the review's 20 ms provider delay, enough runs for a p95, a JSON report
PYTHONPATH=.devtools .venv/bin/python3 -m tests.benchmarks.run \
    --workload season_fetch --latency-ms 20 --repeat 20 --out season-fetch.json

# the real page with 2,000 rows in headless Chrome (needs a Chrome/Chromium already installed)
node tests/benchmarks/browser.js --rows 2000 --repeat 5 --out browser.json
```

Use `--workdir` to choose a parent directory. Each invocation creates a private
temporary folder beneath it and removes that folder even on failure. Existing
runs are left alone. Relative `--out` paths are relative to your current directory.

| Workload | What it is | The count to watch |
|---|---|---|
| `explicit_position_present` / `_absent` | 30 files naming one position of a cached 600-episode show | `measured.scored` |
| `season_fetch` | one episode of a 30-season show, cold then warm — the slow-provider case with `--latency-ms` | `cold.tmdb.get_tv_season`, peak in flight |
| `distinct_films` | 20 films found by both providers | provider calls, peak in flight |
| `saved_choices` | 500 titles against 500 remembered choices | `aliases.loads` |
| `watch_scan` | 2,000 empty videos: scan, then readiness | stage timings |
| `audio_second_poll` | 100 unchanged audio files, second settling poll | `second_poll.tags.reads` |
| `album_tracks` | 12 tracks of one album | `musicbrainz.search_recording` |
| `recordings_repeat` | 300 recordings matched twice (lookup cache capped at 2,048 entries or 8 MiB) | `repeat.musicbrainz.search_recording` |
| `large_review` | 2,000 episode rows: warm match, plan with 10 conflicts, capacity forecast | `plan.fs.stat`, `capacity.fs.stat` |
| `cancellation` | a match cancelled after 10 lookups | requests after the cancel |

The `fresh-review-v2` browser series needs at least eight rows and five repetitions. Each run starts with fresh matches. The unchanged redraw and unchanged plan must replace zero rows. Editing the eighth row replaces one, and the changed plan restores that row with one more replacement. The report lists these separately under `draws_by_stage`. Earlier `plan_refresh` samples mixed workloads. Keep the historical figures separate. The default timeout is 180 seconds. Use `--timeout-ms` for a shorter deadline.

Reading a report: counts and decisions are compared across every run, and a
workload whose runs disagree is marked NOT DETERMINISTIC. Its JSON contains the warmup followed by each measured run in `runs`, with individual stage times in seconds and no aggregate.
A p95 appears only from twenty observations. `fs.stat` depends on how deep the
work directory is, so compare it between runs that use the same `--workdir`.
The report records the Python version, OS, storage type, revision, sample
size and cache state; `baseline.json` holds the numbers the review recorded
for 1.7.2 and a line on why a current number differs. When an item changes a
count on purpose, update the pinned figure in `test_benchmarks.py` and the
`since` line in `baseline.json` in the same change.


### FIX-076 measurements

Local Linux runs on the same working tree before and after the change, Python 3.14 and Chrome 159. Times are milliseconds, p50 / p95. These are observations on a shared host. No pass threshold or general speedup is implied.

For each size, use one active map with one position per episode and the same number of remembered, unchanged single-episode files. Run 20 match jobs with the provider cache cleared before each (cold), then 20 retaining it (warm). The OS file cache stays enabled. Check every episode and order stamp. Count order loads per job and poll GET /api/health through the in-process ASGI transport with 1 ms sleeps. Probe time includes the sleep and scheduling.

| Files and mode | Worker reads before → after | Job before → after | Probe before → after |
|---|---|---|---|
| 6 cold | 6 → 1 | 7.14 / 8.70 → 5.11 / 8.07 | 2.36 / 3.15 → 2.31 / 2.98 |
| 6 warm | 6 → 1 | 7.03 / 10.22 → 4.48 / 5.32 | 2.38 / 2.88 → 2.12 / 2.84 |
| 200 cold | 200 → 1 | 291 / 363 → 95 / 208 | 2.36 / 3.22 → 2.14 / 5.02 |
| 200 warm | 200 → 1 | 335 / 609 → 95 / 150 | 2.56 / 3.99 → 2.10 / 4.74 |

The large jobs consistently made fewer reads. Large-job probe p95 rose in this run. An earlier run without HTTP polling also showed variation for six files (warm median 4.2 → 6.1), so the small-job benefit is uncertain.

Use the browser benchmark's Orbit rows in a 900 × 620 headless window. For 24 samples per setting alternate 0 and 2,400 pixels, dispatch scroll, force layout and record the following animation frame interval. Cold samples start from a reset review at the top, warm samples retain the view. Filter `e0` keeps episodes 01–09. Full pane redraw counts were equal before and after. Ten forward focus steps landed on index 9 unfiltered and 20 filtered in both versions.

| Rows and filter | Mode | Handler + layout before → after | Frame before → after | Full pane draws |
|---|---|---|---|---|
| 120 all | cold | 0.2 / 0.5 → 0.2 / 0.4 | 16.7 / 16.7 → 16.7 / 16.8 | 0 |
| 120 all | warm | 0.6 / 0.9 → 0.5 / 0.6 | 16.7 / 16.7 → 16.7 / 16.7 | 0 |
| 120 filtered | cold | 0.4 / 0.6 → 0.3 / 0.5 | 16.7 / 16.8 → 16.7 / 16.7 | 0 |
| 120 filtered | warm | 0.6 / 0.9 → 0.4 / 0.4 | 16.7 / 16.7 → 16.7 / 16.7 | 0 |
| 10,000 all | cold | 9.0 / 15.1 → 4.4 / 7.3 | 16.7 / 16.7 → 16.6 / 16.7 | 24 |
| 10,000 all | warm | 11.3 / 14.0 → 5.7 / 6.8 | 16.7 / 16.7 → 16.7 / 16.7 | 48 |
| 10,000 filtered | cold | 17.5 / 29.0 → 4.7 / 7.0 | 16.7 / 33.3 → 16.7 / 16.7 | 24 |
| 10,000 filtered | warm | 24.0 / 28.4 → 6.3 / 9.4 | 16.7 / 33.4 → 16.7 / 16.7 | 48 |

Buffered steps (30–90 pixels) caused no full redraws. Warm filtered handler + layout with 10,000 rows measured 2.2 / 2.8 → 0.1 / 0.2. These scroll samples exclude setup and filter application.
