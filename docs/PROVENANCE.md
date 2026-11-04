# Provenance

What in this repository is original, what is adapted from somewhere else, and
what is redistributed inside the packages CineSort ships. Written so a
maintainer or a package maintainer can answer the redistribution question
without guessing, and so a reader can tell a recorded fact from an open one.

**This file makes no infringement claim and establishes no obligation.** It
records what is verifiable in this tree and names an owner for what is not.

Last reviewed: 2026-11-04, against `v1.6.1`.

## 1. Code described as adapted from FileBot

Four modules carry a header saying their logic was ported from
[FileBot](https://www.filebot.net/). This is the only statement of origin
anywhere in the repository, and nothing else records where it came from or
under what terms.

| File | Header claim | Lines |
|---|---|---|
| `app/core/detector.py` | "ported from FileBot's SeasonEpisodeMatcher & AutoDetection"; internal comments also cite "FileBot's 16 patterns", `ReleaseInfo.properties`, `ReleaseInfo.cleanRelease()` and `AutoDetection` | 1014 |
| `app/core/matcher.py` | "ported from FileBot's Matcher.deepMatch() and EpisodeMetrics cascade"; also cites `Normalization.java`, `SubstringMetric` and a cap described as "capped like FileBot" | 342 |
| `app/core/formatter.py` | "ported from FileBot's ExpressionFormat / MediaBindingBean"; the default templates are commented "matching FileBot's defaults" | 262 |
| `app/core/renamer.py` | "ported from FileBot's StandardRenameAction enum" | 591 |

### What can be verified here

- **No FileBot source, resource or binary is present.** `git ls-files` matches
  no `.java`, `.groovy`, `.jar` or `.class` file, and no vendored third-party
  tree exists under `app/`. The repository contains Python only; FileBot is a
  Java/Groovy application.
- **The claims are therefore about behaviour and naming, not about copied
  files**: the shape of the season/episode patterns, the single-letter token
  vocabulary (`{n}`, `{y}`, `{t}`, `{s00e00}`), the default template strings,
  the names of the rename actions, and the idea of a cascading similarity
  score. Several of these conventions are shared across the media-renaming
  ecosystem rather than unique to one implementation.
- **The header wording overstates what a reader can check.** "Ported from"
  reads as "this is a translation of that source file". Nobody reviewing this
  repository can confirm or refute that, because the other side is not here.

### What is not established

**Open — owner: the maintainer (@aiulian25). Nothing downstream depends on it
today; resolve it before the first external redistribution that relies on
this file.**

1. **FileBot's licence at the time this logic was written.** FileBot's terms
   have changed over its life, and the applicable terms are the ones covering
   whatever material was actually consulted. This has not been established
   from FileBot's own source history, and it is deliberately not asserted
   here from memory.
2. **What was actually consulted** — the published source of a specific
   version, the documentation, the observable behaviour of the program, or a
   third-party description of it. The answer changes the question entirely
   and only the author of these modules knows it.
3. **Whether any notice is required.** That follows from 1 and 2 and cannot
   be settled before them.

Suggested steps, in order: (a) identify the FileBot version and material
consulted; (b) record its licence terms from that version's own distribution,
not from recollection; (c) either add the notice those terms require, or
replace the "ported from" wording with an accurate description (for example
"behaviour modelled on …") where nothing was copied. **Do not change
`LICENSE` on the strength of these headers alone** — the repository's MIT
licence covers the original work in it, and a change needs evidence, not
inference.

## 2. Third-party code the packages redistribute

Unlike section 1, this is settled: these are dependencies installed from
their publishers, and their licences travel with them inside the artifacts.

### Desktop packages (`.deb`, `.rpm`, AppImage)

| Component | Version | Licence | How it ships |
|---|---|---|---|
| Electron (and its bundled Chromium and Node.js) | 43.4.0 | MIT (plus the licences of its own bundled components, in the package's `LICENSES.chromium.html`) | The shell the packages are built around |
| The Python environment in `.venv` | see the table below | see the table below | `package.json` → `extraResources` copies the whole venv into every package |

`electron-builder` (25.1.8, MIT) and the rest of `devDependencies` are build
tools: `package.json` packs only `electron/**` and `app/**`, so nothing from
`node_modules` reaches a user.

### Docker image

The image installs `requirements.lock` and copies `app/` — the same Python
tree as above, without Electron.

### The Python tree, as resolved and shipped

Read from the installed distributions' own metadata on 2026-11-04; regenerate
after changing `requirements.lock`.

| Package | Licence |
|---|---|
| annotated-doc, annotated-types, anyio, fastapi, h11, httptools, pydantic, pydantic-core, PyYAML, typing-inspection, uvloop, watchfiles | MIT |
| click, httpcore, httpx, idna, python-dotenv, starlette, uvicorn, websockets | BSD-3-Clause |
| certifi | MPL-2.0 |
| typing-extensions | PSF-2.0 |

All are permissive and compatible with redistribution under this project's
MIT licence; none is copyleft beyond MPL-2.0's file-level terms, which
`certifi` satisfies as an unmodified dependency.

### Deliberately not taken as a dependency

`app/core/audio_tags.py` reads FLAC, MP3 and MP4 tags with ~350 lines of
bounded parsing instead of a library, for two recorded reasons:

- **mutagen**, the obvious choice, is **GPL-2.0-or-later** (read from its
  PyPI metadata on 2026-11-04). `package.json`'s `extraResources` copies
  `.venv` wholesale into every deb/rpm/AppImage, so it would travel inside
  MIT-licensed artifacts. That is a question for a maintainer, not a default
  to take by accident.
- **tinytag** is MIT and would have been usable, but any new runtime
  dependency ships to every user in both Docker and the desktop packages and
  forces a `requirements.lock` regeneration and a bundled-venv rebuild on
  both architectures.

If that trade is ever revisited, this is the note to revisit it against;
nothing outside `app/core/audio_tags.py` depends on how the bytes are read.

### Optional native tools

Two features run an external binary that CineSort does **not** bundle and
does not redistribute. Both are detected at runtime; absent, the feature
says what is missing and nothing else happens.

| Tool | For | Licence | Why it is not bundled |
|---|---|---|---|
| `ffprobe` (FFmpeg) | FEAT-005, reading what a media file actually is | FFmpeg is LGPL-2.1-or-later, with GPL parts depending on build options — the user installs their distribution's build, so no licence travels with CineSort | Measured: the image goes 276 MB → **895 MB** |
| `fpcalc` (Chromaprint) | FEAT-011, acoustic fingerprinting | MIT/Expat | Measured: the image goes 276 MB → **481 MB** |

### Optional native tool: fpcalc

Acoustic identification (FEAT-011) runs `fpcalc` from **Chromaprint**, which
is **MIT/Expat** — read from the Debian package's own
`/usr/share/doc/libchromaprint-tools/copyright`, not from recollection.

It is **not bundled and not installed by the image**: the user installs it,
and CineSort detects it at runtime. Nothing is redistributed, so no notice
travels with CineSort. The measured reason for not installing it is in
README.md ("Identify from audio"): 276 MB → 481 MB.

## 3. Metadata providers

CineSort queries these services at runtime; it does not redistribute their
data beyond writing the names a user asked for into their own filenames and
sidecars.

| Provider | Used for | Attribution |
|---|---|---|
| TMDb | Films and series | TMDb's terms require stating that the product uses TMDb and is not endorsed or certified by it. `README.md` and the UI name TMDb as the source of the metadata shown. |
| TVmaze | Series, keyless | Licensed for non-commercial use under their API terms. |
| OMDb | Films and IMDb ids, user-supplied key | The user brings their own key and accepts OMDb's terms with it. |
| MusicBrainz | Music | Rate limit of one request per second is honoured in `app/api/`; its data is CC0/CC-BY-NC-SA depending on the field. |
| AcoustID | Acoustic identification, **opt-in** | Requires each application to register its own key; CineSort ships none and is inert without one. Their documented limit is 3 requests/second (this client stays at 2) and the service is **for non-commercial use only** — stated in README.md beside the setting, so the person enabling it is the person agreeing to it. Only a fingerprint and a duration are sent. |

**Open — owner: the maintainer.** The exact attribution wording each provider
currently requires has not been re-checked against their present terms; the
statements above describe what the app does, not a compliance review.

## 4. Original work

Everything else — the FastAPI backend, the single-page frontend, the Electron
shell and its runtime/update handling, the planner, journal, history, watch
rules, scope policy, CLI, packaging and the test suites — is original to this
repository and covered by `LICENSE` (MIT, © 2026 Iulian).

## Keeping this file honest

`tests/test_docs_consistency.py` fails when a module claims a source that
this file does not record, so a new "ported from …" header cannot be added
without an entry here. It does not and cannot check the licence questions
above; those are for a person.
