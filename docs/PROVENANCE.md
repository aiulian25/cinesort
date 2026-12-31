# Provenance

What in this repository is original, what is adapted from somewhere else, and
what is redistributed inside the packages CineSort ships. Written so a
maintainer or a package maintainer can answer the redistribution question
without guessing, and so a reader can tell a recorded fact from an open one.

**This file makes no infringement claim and establishes no obligation.** It
records what is verifiable in this tree, and attributes to the author
what only the author can state.

Last reviewed: 2026-11-04, against `v1.7.0`.

## 1. The matching and naming logic is original work

The detector, matcher, formatter and rename actions
(`app/core/detector.py`, `app/core/matcher.py`, `app/core/formatter.py`,
`app/core/renamer.py`) are original to this project. **The author states that
no third-party source was copied, translated or adapted into them**, and the
module headers that once read "ported from" were inaccurate wording rather
than a record of copying; they have been replaced with descriptions of what
each module does.

What the modules have in common with other media organizers is the problem,
not the code: season/episode filename patterns, a `{n}` / `{y}` / `{s00e00}`
template vocabulary, the Plex/Jellyfin/Kodi directory layouts those templates
produce, the names of the rename actions a filesystem offers, and the idea of
scoring a match on several independent metrics. These are conventions of the
ecosystem — a renamer that invented its own would not interoperate with the
media servers people run.

What a reader can check in this tree:

- Tracked files include Python, JavaScript, shell, CSS, PNG assets and documentation.
  No vendored third-party source tree exists under `app/`, and no
  third-party source, resource or binary is redistributed in the packages
  except the dependencies inventoried in section 2.
- Every algorithm here is implemented against Python's own standard library
  (`re`, `difflib.SequenceMatcher`, `unicodedata`) — see
  `tests/test_detector.py` and `tests/test_match_confidence.py` for the
  behaviour each one is held to.

## 2. Third-party code the packages redistribute

These are dependencies installed from their publishers, and their licences travel with them inside the artifacts.

### Desktop packages (`.deb`, `.rpm`, AppImage)

| Component | Version | Licence | How it ships |
|---|---|---|---|
| Electron (and its bundled Chromium and Node.js) | 43.8.7 | MIT (plus the licences of its own bundled components, in the package's `LICENSES.chromium.html`) | The shell the packages are built around |
| The Python environment in `.venv` | see the table below | see the table below | `package.json` → `extraResources` copies the whole venv into every package |

`electron-builder` (26.18.1, MIT) and the rest of `devDependencies` are build
tools: `package.json` packs only `electron/**` and `app/**`, so nothing from
`node_modules` reaches a user.

### Docker image

The image installs `requirements.lock` and copies `app/` — the same Python
tree as above, without Electron. It adds no media libraries of its own: see
"Deliberately not taken" below for `fpcalc` and `ffmpeg`, both of which were
measured and refused.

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

Image figures below use the historical 284 MB baseline. An earlier record gave 276 MB and 481 MB with fpcalc. Exact revisions and platforms are unknown. These figures do not predict current build sizes.

### Deliberately not taken as a dependency

`libchromaprint-tools` (`fpcalc`) is **not** installed in the Docker image,
although it would make acoustic identification (FEAT-011) work out of the box
there. Bundling it was built and measured before being refused, on three
counts — each paid by every user for a feature that is off by default and
needs an AcoustID key the user registers themselves:

- **204 MB of image** (measured: 284 MB → 488 MB). Debian's `fpcalc` links
  the FFmpeg decoding libraries dynamically, which pulls 109 packages.
- **GPL-2+ binaries inside an MIT image.** Verified rather than assumed: the
  `libavcodec.so.61` that package installs records `--enable-gpl` in its
  build configuration, so the GPL components are enabled. It would not make
  CineSort GPL — `fpcalc` runs as a separate process, with no linking to
  anything in `app/` — but anyone redistributing the image would be
  redistributing those binaries with it, and that is an obligation this
  project should not hand its users silently.
- **85 more HIGH/CRITICAL CVEs, none of them fixed upstream** (49 → 134,
  measured with trivy). They sit in `libavcodec`, `libavformat`, `libavutil`
  and `libswresample` — media-codec parsers, which read the files a user
  points them at.

Upstream's self-contained 5 MB `fpcalc` avoids the size and the CVE surface,
and is the better route for anyone who wants the feature, but it links FFmpeg
**statically**, which adds a relinking obligation a distro package does not
carry. Either way the choice belongs to the person who wants acoustic
identification, so CineSort detects `fpcalc` at runtime and names exactly what
is missing. `ffmpeg` itself (for `ffprobe`, FEAT-005) is out for the same
reason at a larger scale: 284 MB → 895 MB.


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
| `ffprobe` (FFmpeg) | FEAT-005, reading what a media file actually is | FFmpeg is LGPL-2.1-or-later, with GPL parts depending on build options — the user installs their distribution's build, so no licence travels with CineSort | Measured: the image goes 284 MB → **895 MB** |
| `fpcalc` (Chromaprint) | FEAT-011, acoustic fingerprinting | MIT/Expat | Measured: the image goes 284 MB → **488 MB** |

### Optional native tool: fpcalc

Acoustic identification (FEAT-011) runs `fpcalc` from **Chromaprint**, which
is **MIT/Expat** — read from the Debian package's own
`/usr/share/doc/libchromaprint-tools/copyright`, not from recollection.

It is **not bundled and not installed by the image**: the user installs it,
and CineSort detects it at runtime. Nothing is redistributed, so no notice
travels with CineSort. The measured reason for not installing it is in
README.md ("Identify from audio"): 284 MB → 488 MB.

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

`tests/test_docs_consistency.py` checks selected Python header phrases for module names here and checks locked distribution names in the Python table. It cannot verify origin, licences or measured sizes. Artifact checks separately compare installed versions against the lock.
