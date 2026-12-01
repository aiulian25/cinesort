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

What the checks actually run on, as opposed to what the app supports:

| | Covered here | Not covered |
|---|---|---|
| Python | The developer's `.venv` (currently 3.14) and, in CI, 3.11 — the image default | 3.9, 3.10, 3.12, 3.13, which `Dockerfile` accepts |
| Architecture | x86_64 | aarch64 is built and published but no suite runs on it |
| Packaging | The Docker image: built in CI, then the CLI and the backend are started with throwaway state, and `test_entrypoint.sh` exercises its identity and state handling | deb/rpm/AppImage are built but not started by any gate |
| Browser | A Node harness that executes the real `app/static/app.js` | No real browser, and no screen reader |

## State isolation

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
