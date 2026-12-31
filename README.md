# CineSort

**Professional media file organizer with intelligent metadata matching**

CineSort automatically detects, matches, and renames your movies, TV shows, and music using metadata from TMDb, TVMaze, OMDb (IMDb), and MusicBrainz. Run it as a lightweight Docker container **or** install it as a native desktop app (`.deb` / `.rpm` / AppImage) with a modern web interface.

![License](https://img.shields.io/badge/license-MIT-blue.svg)
![Docker Pulls](https://img.shields.io/docker/pulls/aiulian25/cinesort)
![Docker Image Size](https://img.shields.io/docker/image-size/aiulian25/cinesort/latest)
![Version](https://img.shields.io/badge/version-1.8.0-green.svg)

---

## Screenshots

**Scan, match, and review** — original files on the left, clean new names with per-file selection and confidence on the right:

![Match and selection](docs/screenshots/match.png)

**Landing page** — source, action, and naming template with live preview and one-click presets:

![Landing page](docs/screenshots/landing.png)

**Rename results** — five successful copies with batch Undo:

![Rename results](docs/screenshots/rename.png)

**Settings** — API key fields and theme choices:

![Settings](docs/screenshots/settings.png)

*Screenshots use synthetic files, metadata, settings and operation results.*

---

## Features

### Core
- **Smart Detection** — Automatically detects movies and TV shows from filenames (season, episode, year, quality tags, release group). **By default, everything CineSort knows about a video before it asks a provider comes from the name and the folders around it** — it does not open the file, so `{vf}`, `{codec}`, `{audio}`, `{source}` and `{group}` render only what the release name already states, and stay empty for a file named `movie.mkv`. Two explicit actions read the file itself: **Inspect media** for video (see *What a file actually is*), and audio tags, which are read for every music file (never written) and used as the first evidence — see *Music libraries*
- **Folder-aware detection** — In Plex/Jellyfin/Sonarr layouts (`Show Name (Year)/Season NN/…`) the show name, year and season are read from the folders, so files named only `S01E01.mkv`, `E01.mkv` or `01.mkv` still match as episodes of the right series. A bare number is only an episode inside a season folder — `300.mkv` stays the film. A season in the filename always wins over the folder's.
- **Multi-episode files** — both bounds are read, so a two-parter is named as a span (`… - S01E01-E02 - …`) rather than losing its second number. Supported: `S01E01E02`, `S01E01E02E03`, `S01E01.E02`, the seasonless `E01E02`, and the dash forms `S01E01-E02` / `S01E02-05` / `1x02-05`. A dash span means *everything between*; a listed form means *exactly these*, so a gap (`S01E01E03`) is **not** treated as a range — the file is read as episode 1 alone rather than claiming it holds episode 2.
- **Multi-Source Metadata** — TMDb, TVMaze, and OMDb (IMDb), merged and ranked by confidence
- **Honest provider failures** — a refused key, a rate limit, a timeout, an outage and a malformed reply are told apart and reported per file. A revoked key is asked **once** (it used to be re-asked with five broader queries), a short rate limit or timeout gets one retry, and a failure on one show never costs the rest of the batch its results. API keys are redacted from every message and log line
- **Flexible Renaming** — Template-based naming with a **live preview** and a click-to-copy token reference in Settings, including flat in-place mode
- **Rename In-Place** — Rename files without moving them — works on NAS/SMB shares
- **Multiple Actions** — Rename, Move, Copy, Hard Link, Symlink, Dry-run (Test)

### Matching
- **Cascade scoring + breakdown** — Multi-metric confidence score (name, year, S×E, absolute, air date) with `original_title` awareness; the **View metadata** dialog shows *why* a match was chosen, and its numbers are the ones the score was computed from
- **Title first, episode second** — the score is the lower of *title identity* (name, word sequence, substring, year — against the display or original title, whichever the file resembles) and *all the evidence*. An exact `S01E01` confirms an episode within a show, not which show it is, so it can never lift an unrelated show a broad search returned into a confident match. A filename that adds words to the title (`Marvels Daredevil` for *Daredevil*) lands in **Review** — the same bar films have always met
- **Suggestions are not decisions** — every match is **confirmed**, a suggestion to **review**, or **unmatched**, with the reason. A suggestion (below the 60% review threshold, or held for another reason) starts unchecked and is renamed only after you tick that row; one held for a contradiction has to be corrected by a pick or a typed name first, and bulk selection never includes either. Watch folders and `cinesort rename` use the same answer
- **Smart fallback search** — Retries with the year dropped, then progressively trimmed titles, so noisy filenames still match
- **Anime / absolute numbering** — Cumulative absolute episode numbers are computed and matched. An absolute number counts up from season 1, so it is only used while every earlier season is known: if a season fails to download, files numbered that way are **held** with the missing season named (watch rules retry even when the final season fails, and earlier known positions remain usable) instead of being renumbered onto a later season. A gap in a successfully loaded catalogue or an absolute number below 1 stays held without an outage retry. Explicit `SxxExx` files and air-date matches in the seasons that did arrive are unaffected
- **Year disambiguation** — Auto-resolves same-named shows when the filename carries a year (skips an unnecessary prompt)
- **Compare two candidates** — When the prompt offers several same-named records, tick two and **Compare selected**: their original titles, years, status, genres, **episode coverage**, IMDb and provider IDs go side by side, with the provider and endpoint each column came from. A field a provider does not publish says so rather than showing a blank, and rows where both agree are dimmed — the point is the difference. Pick either column from the comparison; it answers for that title only
- **Manual rename** — inline edit when auto-match fails: double-click, F2, or right-click → Edit

### UI / UX
- **Modern flat UI, two themes** — **Dark** (default) and **Light**; switch in Settings → Appearance, remembered per device
- **Folder picker** — Native OS file/folder picker on desktop (reaches your whole filesystem); a rich in-app browser on Docker/web with a shortcuts sidebar, editable path + breadcrumb, type-ahead filter, "media only" toggle, cross-folder multi-select, and full keyboard navigation
- **Template builder** — Type `{tokens}` with a live preview of the resulting path; the full token reference (click-to-copy, with meanings) lives in Settings → Template tokens
- **Bulk selection** — One-click "Matched", "High only" (at/above the review threshold), and "Clear unmatched"
- **Inline conflict resolution** — Resolve duplicate/exists conflicts in place with **Skip** or **Rename → (2)**
- **Drag & Drop** — Drop files or folders anywhere onto the app window (deb/AppImage, Wayland-aware)
- **Start over** — Click the CineSort logo to clear the session and begin fresh
- **Row reordering and remapping** — Drag within the left pane to reorder; drag onto a right-hand row to give two files each other's match (see *Remapping a match onto another file*)
- **Per-file Removal** — DEL key or right-click → Remove
- **Show in folder** — Reveal the original file in your file manager (desktop)
- **Remembers your setup** — Source, action, template, and last folder persist between sessions
- **Rename History** — Full log with per-operation undo; native confirm dialogs replaced with themed ones
- **Accessible** — ARIA roles, visible keyboard focus rings, modal dialogs that keep Tab inside them and give focus back on close, status messages announced to screen readers, and a keyboard route to every row action (see *Keyboard controls*)
- **Settings Panel** — Enter API keys in-app; no terminal required for desktop installs

### Platform & reliability
- **Docker Native** — ~284 MB image (historical build)
- **Desktop App** — `.deb`, `.rpm`, and AppImage packages for Linux, x86_64 **and** arm64 (Electron shell)
- **Install updates without a terminal** — Double-clicking a downloaded package often dead-ends in the distro's app store ("Installed", no upgrade offered) — so CineSort installs it for you. After **Download update** (verified: size + sha256, GitHub hosts only), the button becomes **Install update**: deb/rpm are installed through your system's native authorization dialog (polkit) — you approve with your password, `apt`/`dnf` do the actual install; AppImages are replaced in place, no privileges needed. Then the familiar **Restart to finish** prompt completes the switch. Nothing ever installs without your explicit click + authorization.
- **Conflict-free launch** — Picks a free port automatically, so a stale/duplicate instance can never block startup
- **Reliable rendering on Linux** — Software compositing avoids the all-black-window issue seen on Wayland/Intel (override with `CINESORT_ENABLE_GPU=1`)
- **Always-fresh UI** — Static assets sent with `Cache-Control: no-cache`, so a rebuilt container never serves stale JavaScript
- **No launcher collisions** — The AppImage won't shadow a deb install's menu entry, and stages itself to a stable path
- **Secure** — Non-root container, 0600 key file, contextIsolation, no eval
- **NAS/SMB Ready** — Actionable error messages for network mount limitations

---

## Quick Start

### Docker (recommended for servers / NAS)

```bash
mkdir -p ~/cinesort && cd ~/cinesort
wget https://raw.githubusercontent.com/aiulian25/cinesort/main/docker-compose.yml
nano docker-compose.yml # Set your media paths and optional API keys
docker compose up -d
```

Open **http://localhost:8888**. It asks for a password, which CineSort generates and prints in its log the first time the page is opened, once:

```bash
docker compose logs cinesort | grep 'Sign-in password'
```

Sign in, then change it to one of your own in **Settings → Access password**. Lost it? Delete `config/password.json` in the data volume and reload the page — a new one is printed. See *Reaching CineSort over a network*.

> **Multi-arch image — just pull, never build.** `aiulian25/cinesort:latest` is published as a multi-arch manifest covering **`linux/amd64`** and **`linux/arm64`**, so it runs out-of-the-box on x86 PCs/mini-PCs/servers **and** ARM devices (Synology DSM 7+, Raspberry Pi 4/5, Apple-silicon Docker). Docker automatically pulls the right architecture — no `--platform` flag and no local build required.

### Desktop (deb / rpm / AppImage — x86_64 and arm64)

Download the latest release from the [Releases page](https://github.com/aiulian25/cinesort/releases).
Every format ships for both **x86_64** (`amd64`/`x86_64`) and **arm64** (`arm64`/`aarch64` — Raspberry Pi 5, ARM laptops).

**Debian / Ubuntu:**
```bash
sudo dpkg -i cinesort_1.8.0_amd64.deb # arm64: cinesort_1.8.0_arm64.deb
cinesort # or launch from your application menu
```

**Fedora / RHEL / openSUSE:**
```bash
sudo dnf install ./cinesort-1.8.0.x86_64.rpm # arm64: cinesort-1.8.0.aarch64.rpm
cinesort
```

**AppImage (any distro):**
```bash
chmod +x CineSort-1.8.0.AppImage # arm64: CineSort-1.8.0-arm64.AppImage
./CineSort-1.8.0.AppImage
```
Unless a system installation already provides the launcher, on first launch the app **automatically** installs itself into your application launcher (writes a `.desktop` entry and all icon sizes). No installer script needed — just double-click or right-click → Open.

### The bundled Python runtime

CineSort requires Python 3.11 or later. Desktop packages include a Python environment compiled **for the machine that built it**, and the package says so: a manifest beside it records the architecture, the Python version and a fingerprint of the direct pins (`requirements.txt`). Release checks compare installed distributions against `requirements.lock`. At launch the app checks that declaration against the machine, and checks that the environment can actually import what the backend needs, before using it:

- **Right architecture, matching direct pins and imports** — used as is. The answer is cached against the interpreter, the app version, the dependency fingerprint and installed package metadata, so normal launches skip the Python probe; an app upgrade or a dependency change re-proves it.
- **Same Python version, broken symlinks** — repaired in place (instant, no network).
- **Different Python version, or a runtime built for another architecture** — the app builds its own in `~/.local/share/cinesort/venv` from the bundled `requirements.txt`. **This needs an internet connection, once.** It is built in a scratch directory and only swapped in after it passes the same version, architecture and import checks, so a failed attempt never replaces a working environment and is simply retried on the next launch. Missing `ensurepip` (Debian's `python3-venv` package) is reported as the package to install rather than as a network error.
- `cinesort-cli` and `--cli` resolve the runtime the same way and in the same order, so a machine whose window works has a working CLI. The deb and rpm install the launcher even when the bundled Python link is broken. Launch the window once to repair the runtime if prompted. Both launchers resolve relative media, destination and plan paths from the directory where you ran the command.

> **arm64 note:** the arm64 packages ship a **native arm64 runtime**, so they start offline like the x86_64 ones. The environment is compiled per build machine, so an arm64 package built on x86_64 used to carry x86_64 extensions that the app refused and rebuilt from the network on first launch. The build now installs the arm64 wheels of exactly the same package versions into the arm64 packages (pinned, hash-checked against PyPI, binary-only — `build/after-pack.js`) and checks every compiled extension by its ELF header. Only if those wheels cannot be fetched at build time does a package fall back to the old first-launch rebuild, and the build log says so.

### Updating the desktop app

Settings shows the running version and, when a newer release has a compatible verifiable package, a **Download update** button. Otherwise the desktop app offers the release page in your browser. What it does, and what that is worth trusting:

- **Only from GitHub, only over HTTPS.** The host is allow-listed (`github.com`, `*.githubusercontent.com`) on the original request *and on every redirect*, with a redirect cap. The asset name, URL, size and checksum come from CineSort's own backend reading the GitHub releases API — never from the page.
- **Size and sha256 are mandatory.** An asset the release does not describe with both is **not offered and not downloaded**; the card says so and points at the release page instead of quietly installing something it could not check. The transfer is also cut off the moment it exceeds the declared size.
- **What verification proves, and what it does not.** The checksum is published by the GitHub release *metadata*, fetched over TLS from the same place as the bytes. It proves the download matches what that release says — on its own it is **not** a publisher signature, and it does not protect against a compromised GitHub account or release. That matters more than it sounds, because a deb or rpm installs as root. So releases can also be **signed**, below.
- **Signed releases.** A build that embeds a release public key (`RELEASE_PUBLIC_KEY` in `electron/updater.js`) installs a package only if the release also carries `<package>.sig`: an Ed25519 signature over the package's name and sha256, made by a key that is never on GitHub. Signing the name too means an old signed package cannot be republished under a newer version. The signature is checked from the release metadata **before** the package is downloaded, and the download is then tied to the signed checksum. Until a key is embedded nothing changes — every release so far has shipped unsigned.
- **Staged privately, verified twice.** The package lands in a `0700` directory under the app's own data folder (not `~/Downloads`, where any local process could watch for the name), under a random name created exclusively, and becomes read-only once verified. It is re-hashed immediately before install, so a file swapped between the two clicks can never reach the package manager. One download and one install at a time.
- **deb / rpm** are installed by your distro's own package manager under a polkit prompt — CineSort never runs as root itself. If the package manager refuses, **nothing has changed**: the verified file stays staged, your file manager opens on it, and the running version is intact.
- **AppImage** is replaced in place, and the previous executable is kept as `CineSort.AppImage.backup` until the new one has actually started. If the new build will not launch, the old one is put back and CineSort keeps running; the backup is removed after the expected AppImage loads its backend and main window. Keep the app open during this check. A deferred restart leaves the backup in place until that launch succeeds. If a deferred launch fails, open the backup to run the previous version. Older builds may require manually moving the backup back into place. The copy in `~/.local/bin` that your menu entry points at is re-staged by **version**, so an update that happens to be the same size is no longer missed, and its `Exec=` line is quoted — an AppImage in a path with spaces launches correctly.

Disable the check entirely with `CINESORT_UPDATE_CHECK=0`. Nothing ever installs itself: every step is a button. Settings distinguishes disabled and failed checks from a confirmed current version. After a desktop upgrade, Restart later leaves the restart button in Settings for the rest of the session, even offline.

---

## API Keys

### Which keys do you need?

| Source | Key required? | What it unlocks |
|--------|:---:|---|
| **TVmaze** | No | Series, episode lists and series lookup by IMDb ID |
| **MusicBrainz** | No | Recording and release metadata |
| **TMDb** | Yes | Films and TV. CineSort ships without a key. |
| **OMDb** | Yes | IMDb records and film search. Automatic movie matching searches both configured film providers concurrently. |

### Getting a TMDb key (free)

1. Create a free account at [themoviedb.org](https://www.themoviedb.org/signup)
2. Go to **Settings → API** → request a Developer key
3. Copy the **API Key (v3 auth)** string

### Getting an OMDb key (free)

1. Go to [omdbapi.com/apikey.aspx](https://www.omdbapi.com/apikey.aspx)
2. Choose the **FREE** tier (1,000 requests/day)
3. Submit the form — your key arrives by e-mail within minutes

---

## Adding API Keys

### Option A — In-app Settings (desktop installs, easiest)

Click the **Settings** button in the top-right of the app.

- Paste your key into the relevant field (the eye button toggles visibility)
- Click **Save & Apply**
- Keys take effect immediately — **no restart required**
- They are stored in `~/.config/cinesort/keys.env` with permissions `0600` (owner read and write) and survive app upgrades

**How that file is written**, for anyone sharing a host:

- The directory (`~/.config/cinesort`, or `config/` under `CINESORT_DATA_DIR`) is created `0700` when CineSort creates it. An existing one is **left as you set it** — a shared volume may use group access deliberately — but Settings tells you when it is readable or writable by other accounts, because the keys live inside it.
- Each save writes a fresh file created `0600` under a random name in that directory, flushes it to disk, and renames it into place. The key bytes are never in a file another account could read, not even for an instant and not even under a permissive `umask`; an interrupted save leaves the previous file exactly as it was and no readable leftover.
- CineSort will **not** write credentials through a symbolic link at either path. If `keys.env` is a link, the save is refused with that reason — replace it with a regular file, or point `CINESORT_DATA_DIR` at the real location.
- To recover from wrong ownership after moving a volume between hosts: `chown -R you:you ~/.config/cinesort && chmod 700 ~/.config/cinesort && chmod 600 ~/.config/cinesort/keys.env`. For Docker, follow *Container identity and permissions* below.

### Option B — Docker Compose (server / NAS installs)

Uncomment and fill in the relevant lines in `docker-compose.yml`:

```yaml
environment:
  - PUID=1000
  - PGID=1000

  # TMDb — https://www.themoviedb.org/settings/api
  - TMDB_API_KEY=your_tmdb_api_key_here

  # OMDb — https://www.omdbapi.com/apikey.aspx
  - OMDB_API_KEY=your_omdb_api_key_here
```

Then restart:
```bash
docker compose up -d
```

> **Priority rule:** Environment variables always win over the `keys.env` file — on reads *and* on writes. If you set a value in `docker-compose.yml`, systemd or your shell, Settings will still **save** your edit to `keys.env` (so it applies wherever that variable is absent) but will not change the running process, and the card tells you which values are in that position. The environment is the single source of truth for a managed deployment; nothing in the UI can quietly diverge from it.

### Option C — Edit the config file manually (power users)

```bash
mkdir -p ~/.config/cinesort
nano ~/.config/cinesort/keys.env
```

```ini
# CineSort API keys
TMDB_API_KEY=your_tmdb_api_key_here
OMDB_API_KEY=your_omdb_api_key_here
```

```bash
chmod 600 ~/.config/cinesort/keys.env
```

Restart the app for changes to take effect when editing the file manually.

---

## Configuration Reference

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PUID` | `1000` | User ID for file permissions — run `id -u` on your host. Must be numeric and non-zero; see *Container identity and permissions* |
| `PGID` | `1000` | Group ID for file permissions — run `id -g` on your host. Must be numeric and non-zero |
| `CINESORT_ALLOW_ROOT` | *(unset)* | Set to `1` to allow `PUID=0`/`PGID=0`. Deliberate root mode — CineSort can then move and delete anything it can reach |
| `TMDB_API_KEY` | *(none)* | Your TMDb v3 API key |
| `OMDB_API_KEY` | *(none)* | OMDb API key; OMDb is silently disabled without it |
| `TMDB_LANGUAGE` | *(none — English)* | TMDb metadata language for titles/overviews used in filenames (ISO code, e.g. `de-DE`, `ro-RO`). Also settable in the app Settings. TVmaze/OMDb are English-only. |
| `CINESORT_UPDATE_CHECK` | `1` | Set to `0` to disable update checks against the GitHub releases API — both the once-per-day automatic check and the Settings "Check for updates" button (the only non-metadata outbound request; nothing ever auto-installs) |
| `CINESORT_LOW_CONFIDENCE` | `0.4` | Matches below this score are labelled "low" in the match details (0–1) |
| `CINESORT_REVIEW_CONFIDENCE` | `0.6` | Matches below this score are suggestions: unchecked in the page until you tick them, counted in "Review N matches", never renamed by a watch folder, and left in place by `cinesort rename` unless `--min-confidence` lowers the floor (0–1) |
| `CINESORT_CACHE_TTL` | `900` | Seconds that provider responses (searches, episode lists) are cached **in memory** — re-matching the same show costs zero requests within this window. `0` disables caching. Bounded (about 40 MB at most) and never written to disk; saving Settings empties it |
| `CINESORT_REMEMBER_MATCHES` | `0` | Set to `1` to keep, on disk, which film or episode each renamed file was (`matches.json`), so scanning it again needs no lookup. Off by default because it stores file paths. Also in Settings. See *What CineSort stores* |
| `CINESORT_WATCH_INTERVAL` | `60` | Seconds between watch-folder checks (Settings → Watch folders). 2 to 86400, including fractions |
| `CINESORT_WATCH_SETTLE_POLLS` | `2` | Consecutive unchanged checks a file must survive before a watch rule touches it. Minimum 2 |
| `CINESORT_HOST` | `0.0.0.0` | Server bind address |
| `CINESORT_PORT` | `8888` | Server port |
| `CINESORT_NO_SANDBOX` | unset | `1` runs the desktop app without the Chromium sandbox. Only needed when a correctly installed sandbox still breaks drag & drop — see Troubleshooting. |
| `CINESORT_TOKEN` | unset | A secret every API request must carry, for scripts and API clients. Setting it replaces the password sign-in page; the desktop app sets its own per launch. See "Reaching CineSort over a network". |
| `CINESORT_ALLOW_UNAUTHENTICATED` | unset | `1` lifts the loopback requirement, for an instance that sits behind a proxy doing its own authentication, and switches the password sign-in off. A `CINESORT_TOKEN` you *do* set is still required — setting both does not switch the token off. Cross-site requests are still refused. |
| `CINESORT_ALLOWED_ORIGINS` | unset | Extra browser origins to accept (comma-separated, scheme included), for a reverse proxy whose public hostname differs from the one it forwards to. |
| `CINESORT_DATA_DIR` | `/data` (Docker image) | Where history (`history.json`), the operation journal (`journal.jsonl`) and UI-saved API keys (`config/keys.env`) live. The image points it at the `/data` volume so all of them survive container recreation. Unset on desktop builds (per-user home paths are used). |
| `CINESORT_BROWSE_ROOTS` | *(your mounts)* | The folders the in-app browser may expose, **replacing** the ones CineSort finds (`:`-separated, e.g. `/srv/tv:/srv/movies`). Only name paths you also mount. Shown as quick-access shortcuts. Left unset, CineSort uses what is actually mounted under `/mnt` and `/media` — the volume itself, e.g. `/mnt/disk1/media`, never the parent. |
| `CINESORT_SCOPE_TO_BROWSE_ROOTS` | *(unset)* | Set to `1` to confine **everything that touches a file** to the roots the in-app browser may expose (your mounted libraries, or `CINESORT_BROWSE_ROOTS` when you set it) — paths outside them are refused with 403. Covers the API, the CLI, watch rules, undo, sidecars and album art; see "What the path restriction covers". Off by default because the desktop builds' native picker is meant to reach `$HOME`. Recommended for any Docker instance whose port is published beyond `127.0.0.1`. |
| `CINESORT_ENABLE_GPU` | *(unset)* | Desktop only: set to `1` to re-enable GPU hardware acceleration (disabled by default on Linux to avoid black-window issues) |

### Volume Mounts

> **Reflink copy in Docker:** a reflink cannot cross filesystems, so the source and destination must be inside the *same* mounted volume — two separate `-v` mounts will fail even if both are btrfs on the host.

| Mount | Purpose |
|-------|---------|
| `/data` | Rename history and configuration (persist this!) |
| `/media/...` | Your media libraries — mount each one where you want it, e.g. `/media/tv`, `/media/movies` |
| `/mnt/...` | The same, under the other conventional parent, e.g. `/mnt/disk1/media` |

**Mount the library, not the parent.** CineSort's browsable roots are what you actually mounted under `/mnt` and `/media` — read from the kernel's mount table, at whatever depth you mounted them — so `-v /srv/tv:/mnt/disk1/media` makes `/mnt/disk1/media` a root and nothing else under `/mnt`. Mounting `/mnt` itself as one volume still works; then that volume is what you mounted, and it is the root. Name the roots yourself with `CINESORT_BROWSE_ROOTS` to replace the discovered list entirely.

**Examples:**

```yaml
# Single library
volumes:
  - cinesort-data:/data
  - /mnt/media:/media

# Multiple libraries
volumes:
  - cinesort-data:/data
  - /mnt/movies:/media/movies
  - /mnt/tv:/media/tv
  - /mnt/downloads:/media/downloads

# NFS/SMB network share
volumes:
  - cinesort-data:/data
  - /mnt/nas:/media:rw
```

---

## Usage Guide

### 1. Scan files

- Enter a folder path in the scan bar, or **drag & drop** files/folders anywhere onto the app window
- Click **Browse**:
  - **Desktop (deb/AppImage):** opens your native OS picker — choose folders or files anywhere on the machine
  - **Docker / web:** opens the in-app browser — shortcuts sidebar, editable path/breadcrumb, type-ahead filter, "media only" toggle, and checkbox multi-select that **persists across folders**; navigate with ↑/↓, Space to select, Enter to open, Backspace to go up
  - **"Media only" shows audio too.** It lists every extension the scanner accepts — video, subtitles **and** audio — so `.flac`, `.mp3` and `.m4a` are no longer hidden by the one filter you would use to find them.
  - **A folder is listed 2,000 entries at a time.** Above that the dialog says how many entries the folder holds and how many were loaded, because the filter and **Select Visible** only ever see what arrived. Open a subfolder or type a path to reach the rest; **Scan** itself is not limited — point it at the folder and it walks all of it.
- Toggle **Subfolders** to include sub-folders
- Release samples (`*.sample.mkv`, anything under a `Sample/` folder) and media-server extras folders (`Extras`, `Featurettes`, `Behind The Scenes`, `Deleted Scenes`, `Trailers`, `Interviews`, `Scenes`, `Shorts`, `Other`) are **skipped by default** — a 60-second sample matches the same record as its feature and collides with it. The status line says how many were left out; tick **Samples & extras** to include them. Naming a sample directly, or scanning an extras folder itself, always returns it.
- Click **Scan**
- **Start over any time:** hover the CineSort logo/name in the top-left corner — a "Start over" hint appears; clicking it clears the file list, matches, and selections so you can begin a fresh session without removing files one by one

### 2. Match metadata

- Select a **Source** from the toolbar dropdown:
  - **TMDb** — best for mainstream movies and TV (default)
  - **TVMaze** — alternative TV source, completely free
  - **OMDb (IMDb)** — IMDb data; ideal for niche titles
- Audio files (`.mp3`, `.flac`, …) always match via **MusicBrainz** regardless of the selected Source — a mixed video + music batch matches in one click (music uses its own `{artist}/{album}/{track} - {title}` naming unless your template contains music tokens)
- Click **Match**
- If multiple shows are found you will be asked to choose one

### 3. Manual rename (when auto-match fails)

When a file shows **No match found** in the right pane:

- **Double-click** the row, or press **F2** with it focused, or **right-click → Edit name manually**
- Type the new filename stem (extension is preserved automatically)
- Press **Enter** to confirm or **Esc** to cancel
- The row gets an amber **manual** badge and the Rename button enables immediately

A hand-typed name goes through **exactly the rules a generated one does**: the same character sanitizing, the same per-component **255-byte** limit (so a long CJK name is shortened to fit rather than previewed and then refused by the filesystem), and the destination your chosen action implies — a name typed while a **Destination** is set lands there, except under **Rename (in-place)**, which never leaves the file's own folder. The status line says when a name was shortened or had characters removed, and a name that is nothing but forbidden characters is refused instead of silently becoming something else.

### 4. Choose a template

| Preset | Template | Use for |
|--------|----------|---------|
| **TV** | `{n}/Season {s}/{n} - {s00e00} - {t}` | Plex/Jellyfin TV libraries |
| **Film** (default) | `{n} ({y})/{n} ({y}){partN}` | Plex/Jellyfin movie libraries |
| **Anime** | `{n}/{n} - {absolute} - {t}` | Absolute-numbered anime |
| **Film (collections)** | `{collectionN}{name} ({year})/{name} ({year}){partN}` | Group matched franchises |
| **Music** | `{artist}/{album}/{track} - {title}` | Artist and album folders |
| **Flat** | `{n} - {s00e00} - {t}` | Rename in-place, no folders |

Or build your own: type tokens directly — the **tokens** link beside the template field opens the full click-to-copy reference (Settings → Template tokens) — and a **live preview** shows an example before final filename cleanup, using the first selected file, first scanned file or a placeholder as you edit, naming any token it does not recognise instead of leaving it in the name.

The table below is **generated** from `app/core/formatter.py` by `tools/gen_token_table.py`, and `tests/test_formatter.py` re-runs the generator and fails if the file on disk differs — the table, the Settings palette and the formatter cannot drift apart. Do not edit it by hand; run `.venv/bin/python3 tools/gen_token_table.py --write`.

<!-- tokens:start -->
| Token | Meaning | Example |
|---|---|---|
| **Every match** | | |
| `{n}` | Series or movie name | `Breaking Bad` |
| `{name}` | Series or movie name (same as {n}) | `Breaking Bad` |
| `{y}` | Year | `2008` |
| `{year}` | Year (same as {y}) | `2008` |
| `{t}` | Episode title, movie title, or track title | `Pilot` |
| `{title}` | Same as {t} | `Pilot` |
| `{id}` | Database id of the matched record (source-dependent) | `1396` |
| `{tmdbid}` | TMDb id — empty unless the match came from TMDb | `1396` |
| `{imdbid}` | IMDb id — films via OMDb/TMDb, series via TMDb/TVmaze | `tt0903747` |
| **TV series** | | |
| `{s}` | Season number | `1` |
| `{e}` | Episode number | `5` |
| `{s00}` | Season number, zero-padded | `01` |
| `{e00}` | Episode number, zero-padded | `05` |
| `{s00e00}` | S01E05 — range-aware for multi-episode files | `S01E05` |
| `{e_end}` | Last episode of a multi-episode file | `6` |
| `{absolute}` | Absolute episode number (anime) | `42` |
| `{d}` | Air date | `2008-01-20` |
| **Video files** | | |
| `{source}` | Release source | `WEB-DL` |
| `{vf}` | Video format / resolution | `1080p` |
| `{quality}` | Same as {vf} | `1080p` |
| `{group}` | Release group | `GROUP` |
| `{codec}` | Video codec | `x265` |
| `{audio}` | Audio codec | `DTS-HD` |
| **Movies** | | |
| `{edition}` | Edition tag — empty when none | `Extended` |
| `{part}` | Part number of a split release — empty when single | `2` |
| `{partN}` | " - Part 2" for a split release — empty otherwise | ` - Part 2` |
| `{collection}` | TMDb franchise name — empty when the film is standalone | `Iron Man Collection` |
| `{collectionN}` | Franchise name plus "/" — nests franchise films one folder deeper, standalone films unchanged | `Iron Man Collection/` |
| **Music** | | |
| `{artist}` | Track artist | `Radiohead` |
| `{albumartist}` | Album artist — the credit on the release, which on a compilation is not the track's artist | `Various Artists` |
| `{album}` | Album title | `OK Computer` |
| `{track}` | Track number, zero-padded | `03` |
| `{disc}` | Disc number — empty on a single-disc release | `2` |
| `{discN}` | "Disc 2/" — nests multi-disc releases one folder deeper, single-disc releases unchanged | `Disc 2/` |
<!-- tokens:end -->

**Separators are yours, text is the provider's.** The `/` you type in a template is what creates folders; a `/` inside a *value* is part of a name. The band **AC/DC** is one folder named `AC-DC`, and a film called **Face/Off** is `Face-Off (1997)` — neither splits into two levels, and no metadata can add a directory level or climb out of your Destination. Two tokens can add one folder each. `{collectionN}` adds a matched franchise folder and `{discN}` adds a folder such as `Disc 2/` on multi-disc releases. Slashes inside names remain text.

**A template that names nothing is refused.** `{episode}` (a typo — the token is `{e}`) or a template whose tokens are all empty for a given file used to resolve to the destination *folder* and then fail the rename with "a folder already exists there". Such a row now says so, by name, while the rest of the batch proceeds; the live preview flags it as you type.

`{id}` uses the ID of the provider that supplied the match, including a fallback. A TVmaze show keeps its TVmaze ID even when it also has an IMDb ID. Use `{imdbid}` for the external ID. If an older review lacks the provider ID, match again before using `{id}`.

Empty tokens collapse cleanly — `{n} ({y}) [{edition}]` renders as `Movie (2010) [Extended]` for an extended cut and plain `Movie (2010)` otherwise, matching Jellyfin/Plex edition naming. The id tokens enable agent hints like `{n} ({y}) [imdbid-{imdbid}]`: `{tmdbid}` is set for TMDb matches, and `{imdbid}` is set for films matched via OMDb **and for series** (TMDb's external ids, or TVmaze's own — previously TV always rendered an empty hint). TVmaze's internal show ids still map to neither token; an empty id collapses the whole `[imdbid-…]` hint. `{id}` keeps its source-dependent value for existing templates.

### 5. Choose an action

| Action | Description |
|--------|-------------|
| **Rename (in-place)** | Renames the file in its current folder — works on SMB/NAS |
| **Test (Dry Run)** | Makes the same checks a move or copy would — a file or folder already at the destination, the path restriction — without touching anything. See *What you see is what runs* |
| **Move** | Moves files to new paths built from the template |
| **Copy** | Copies to new path, keeps originals |
| **Hard Link** | Same-filesystem hard link at the new path |
| **Symlink** | Symbolic link — not supported on SMB/FAT |

Temporary names use a short random name beside the destination. Numbered conflicts and parked replacements reserve room for the marker and extension within the 255-byte UTF-8 limit, shortening the title where necessary.

**What "finished" means.** A copy, a reflink and a move that has to cross filesystems all build their content in a temporary file beside the destination (`.cinesort-partial-…`), and only then commit it into the final name with a single rename. So a copy that runs out of space, or one you interrupt, leaves the original untouched and **no file under the finished name** — never a half-written file that looks like media. The source of a cross-device move is removed only after the full copy has landed. In the one case where the data is complete but the final rename itself fails, the temporary file is **kept** and the error names it, because by then it may be the only copy.

For a failed final rename, choose **Copy recovery path** in Results or History. Inspect that file and the destination before moving anything, especially if the previous occupant was restored. The failed operation has no Undo. The CLI and API report `failure_phase` as `commit` and include `retained_path`. The watcher reports the location and skips retries for the unchanged file during this session.

**Move + Keep Link is two steps**, and they can part company: the move succeeds and the symbolic link it should leave behind is refused (SMB, FAT, a read-only source folder). That is reported as **incomplete** rather than as a success — the results dialog and the History row both say which link is missing and where the file went, and the row is undoable like any other. Counts separate the three outcomes: *succeeded*, *incomplete*, *failed*.

### Destination folder (optional)

Set **Destination** in the options card to build template paths under a target folder instead of next to each source file — the "sort my Downloads into my library" workflow: Destination `/mnt/media/TV`, template `{name}/Season {s}/…`, action **Move**. Leave it empty to organize in place (the default). Previews and conflict checks run against the real target, and Undo always returns files to their true origins.

- Not used by **Rename (in-place)** — that action never moves files, so the field is disabled while it's selected
- **Docker:** the destination must be inside a mounted volume, same rule as scanning (see Volume Mounts above)

### 6. Review and rename

- Check each match — **confirmed** (green) or **review** (amber: below 60%, or held for a stated reason). Review rows start unchecked; hover one to see why, and tick it to include it
- Use the bulk buttons in the New names header to quickly select **Matched**, **High only** (at/above the review threshold), or **Clear unmatched**
- Uncheck any rows you want to skip
- Click **Rename**
- If any **conflicts** are found (duplicate destination / file already exists), resolve them inline with **Skip** or **Rename → (N)**
- Results are shown immediately. Completed rows leave the review; failed, cancelled, held, and unselected rows stay available. Failed rows show a **Retry** message with the reason, and surviving rows keep their selections.
- **Test (dry run)** keeps the files, names, and selections in place so you can review them and choose a real action afterward.
- An incomplete operation that already changed files leaves the executable list too. Use its details in **Results** or **History** to recover; retrying its former source path would be unsafe.
- All operations are recorded in **History** (top-right button) with per-operation **Undo**

### Music libraries

**The file's own tags are read first.** A ripped library usually knows exactly what it holds, and a folder called `New Folder` full of `01.flac` is only uninformative from the outside. CineSort reads the embedded artist, album artist, album, title, track, disc, date and MusicBrainz IDs from **FLAC, MP3 and M4A/MP4** files, and uses them as the first evidence for the match — `01.flac` with proper tags now lands as `Radiohead/OK Computer/02 - Paranoid Android.flac` instead of scoring its own filename against itself.

For MP3 files, the MusicBrainz UFID identifies the recording. Picard’s Release Track Id identifies a track on a particular edition and is used only for edition matching. A clearly conflicting tagged title holds an inferred recording for review. CineSort reads older MP3 identifiers again before reuse and asks for a fresh match if the recording evidence changed.

A file carrying a **MusicBrainz recording ID** (anything tagged by Picard) is looked up by that ID rather than searched for: it already knows which recording it is.

**Nothing is written back.** CineSort opens audio files read-only and never edits a tag — the bytes of your media are not its to change. Other audio formats, and files whose tags cannot be read, simply fall back to the filename and folders, exactly as before.

**Where tags and folders disagree, you can see both.** The tag wins, because it is usually what a tagger curated rather than what a ripper guessed — but right-click → **View metadata** shows *File tags* beside *Filename* with the disagreements marked, so a correction can be told from an overwrite.

`Artist/Album (Year)/03 Title.flac` is the layout every ripper writes, and for most libraries the album name exists **only** in the folder. CineSort now reads it: the parent folder supplies the album (and its year), the grandparent the artist, and a bare `01 Title` / `01. Title` stem gives the track number. The artist also goes into the MusicBrainz query, which is the difference between the right recording and a random cover version.

A folder name that is a library root or a format bucket (`Music`, `Downloads`, `flac`, `Various Artists`…) is never taken as an artist or album.

MusicBrainz's answer still wins when it comes from a studio album — that spelling is canonical. When its top hit is a live set or a compilation that merely contains the track, your folder wins instead of being overwritten with `Unknown Album`.

#### Choosing a release

An automatic match answers *which song*. It does not answer *which pressing* — and MusicBrainz lists 39 releases of `OK Computer` alone. The edition decides the album artist, the track order and whether there is a disc 2 at all, so right-click a music row → **Choose release…**:

1. Search by artist and album (both prefilled from the row).
2. Each edition is listed with what tells them apart — year, country, format (`2×CD`), track count, and MusicBrainz's own disambiguation (`EMI SWINDON`, `UDEN`).
3. Picking one shows the **disc/track table** with every file in that album group placed on it, and *how* it was placed: by its own disc/track tags, by its title, or merely by file order.
4. **Use this release** applies the preview to that group alone. Tracks with uncertain placement stay unchecked. If you change the review or naming settings, preview the release again.

Automatic questions use the exact tracks sent for matching. When you open **Choose release** yourself, CineSort groups tracks by their tagged MusicBrainz release ID, or by album folder, album name and album artist. Disc subfolders stay together, and individual track artists can differ on a compilation.

**A placement nobody is sure of is applied but left unselected**, so Rename skips it until you say otherwise. Order is a guess, and renaming the wrong track of a 27-track box set is not a mistake you notice by looking at the result. The same goes for two files claiming one track.

#### Identify from audio

For a track with no tags, no usable filename and no folder that says anything, the audio itself is the last evidence left. Right-click a music row → **Identify from audio**.

**This is off until you turn it on, and it needs two things:**

| | What | Why it is not bundled |
|---|---|---|
| **An AcoustID key** | Register a free application at [acoustid.org](https://acoustid.org/new-application) and paste it into Settings | AcoustID requires every application to register its own key, and documents their example key as expiring within days. **With no key, CineSort never contacts AcoustID at all** — removing the key in Settings is how you turn the feature back off |
| **`fpcalc`** | Debian/Ubuntu `apt install libchromaprint-tools`, Fedora `dnf install chromaprint-tools`, or set `CINESORT_FPCALC` to its path | Bundling it was measured and refused on three counts, each paid by every user for a feature that is off by default: **204 MB** of image (284 MB → 488 MB, because Debian's `fpcalc` links the FFmpeg decoding libraries — 109 packages); **GPL-2+ binaries** inside an otherwise MIT image, which anyone redistributing it would redistribute too; and **85 more HIGH/CRITICAL CVEs, none fixed upstream** (49 → 134), in media-codec parsers that read the files you point them at. Installing it yourself scopes all three to the people who want the feature |

For Docker, a one-line derived image adds it — your image, your call on the three costs above:

```dockerfile
FROM aiulian25/cinesort:latest
RUN apt-get update && apt-get install -y --no-install-recommends libchromaprint-tools && rm -rf /var/lib/apt/lists/*
```

Or mount an `fpcalc` you already trust and point `CINESORT_FPCALC` at it — [Chromaprint publishes a self-contained 5 MB binary](https://github.com/acoustid/chromaprint/releases) for x86-64 and arm64, which needs no FFmpeg packages at all.

**What leaves your machine, exactly:** the acoustic fingerprint and the track's length. Not the file, not its name, not its path, not its tags. The fingerprint is computed locally by `fpcalc` and cannot be turned back into audio. CineSort explains this once, before the first lookup, and does nothing if you decline. AcoustID is a free, community-run service **for non-commercial use**.

**It answers, it does not act.** You get a list of candidate recordings with AcoustID's own confidence and how many people's submissions agree; picking one asks MusicBrainz for that exact recording ID. If MusicBrainz cannot confirm it, the previous name and selection stay in place. You can run **Match** separately to try the usual lookup. Nothing is renamed until you pick, an unrecognised track leaves the row untouched, and **no tag is ever written to your files**.

Three tokens exist for this layout: `{albumartist}` (the release credit — on a compilation that is `Various Artists`, not the track's artist), `{disc}`, and `{discN}`, which adds `Disc 2/` **only** when the release actually has more than one disc, exactly like `{collectionN}` for film franchises. A template of `{albumartist}/{album}/{discN}{track} - {title}` therefore gives:

```
Radiohead/OK Computer/Disc 1/01 - Airbag.flac
Radiohead/OK Computer/Disc 2/01 - Polyethylene, Parts 1 & 2.flac
```

on a double album, and plain `Radiohead/OK Computer/01 - Airbag.flac` on a single-disc one. The chosen recording, release and release-group IDs are kept with the match, so a later look can ask the same question again instead of guessing a second time.

**Album art travels with the tracks.** When a **Move** empties an album folder of audio, `cover.jpg` / `folder.jpg` / `front.jpg` move to the new album folder and are recorded in History, so **Undo** puts them back. Art stays put if any track stayed behind, if the action was a copy or a link, or if the destination already has its own.

### Subtitles without their video

A folder of `.srt` files — subtitles downloaded after the videos were already renamed and moved — now matches on its own. Previously every row read *"Subtitle skipped — companion video not in this batch"*, because subtitles were only ever renamed by copying a matched video's name.

When the video **is** in the batch, nothing changes: it still supplies the name, the score and its pinned flag, exactly as before. Only subtitles with no companion take the new path.

**Which video a subtitle belongs to** is decided in order, and anything the order cannot settle is refused with the reason on the row rather than guessed:

1. **The same folder, same name** — `/Film/Movie.mkv` for `/Film/Movie.en.srt`. A basename is not unique across a recursive scan, so a library laid out as one folder per film keeps each subtitle with its own video; `Movie.mkv` in two folders no longer pulls both `.srt` files into whichever was matched last.
2. **Same show and episode in the same folder** — a different release can still be the local owner. Subtitles stay with a held video even when another folder has a successful match.
3. **One video of that name anywhere in the batch** — subtitles kept in a sibling `Subs/` folder still pair, because one candidate is not an ambiguity. Several videos with that name in different folders are **skipped**.
4. **Same detected season/episode elsewhere** — for subtitles from a different release, which share no name with the video. A candidate in the subtitle's own folder wins; otherwise several candidates (quality doubles) are **skipped**.
5. **Nothing in the batch** — the subtitle is matched on its own, as above.

Two videos sharing a stem in one folder (`Movie.mkv` beside `Movie.avi`) are an ambiguity too, and are skipped for the same reason.

### Subtitle language tags

Subtitle suffixes are rewritten to the ISO-639-1 code Plex and Jellyfin index on, with flags after the language: `.eng` → `.en`, `.English` → `.en`, `.German` → `.de`, `.forced.eng` → `.en.forced`, `.hi`/`.cc` → `.sdh`. Previously `.English` was not recognised at all and the language was **lost** on rename.

Anything unrecognised is left exactly as it was — a region subtag like `.en-US`, an unknown word, or a bare `.hi` (Hindi or hearing-impaired? CineSort will not guess). A trailing word that is not a known language, such as `Show.S01E01.Pilot.srt`, is treated as part of the name and never moved.

### Film collections

The **Film (collections)** preset (`{collectionN}{name} ({year})/{name} ({year}){partN}`) nests franchise films under their TMDb collection folder and leaves standalone films exactly where they were:

```
Iron Man Collection/Iron Man (2008)/Iron Man (2008).mkv
Inception (2010)/Inception (2010).mkv
```

`{collection}` is the franchise name on its own; `{collectionN}` adds the trailing slash so one template serves both cases. The name is TMDb's verbatim, which is what Plex's collection agent matches on.

CineSort requests TMDb film details for `{collection}`, `{collectionN}` and `{imdbid}`. Even with the default template, matching may request details to compare IMDb IDs when TMDb and OMDb return the same title and year. An exact TMDb film pick also uses the details record. Cached results can avoid repeat requests.

### Split (multi-part) movies

A film delivered as `Movie.2010.CD1.mkv` / `CD2.mkv` used to render one destination twice — one part was skipped, or renamed `Movie (2010) (2).mkv`, which no media server stacks back into a single entry. `CD1`, `Part1`, `pt2`, `Disc 1` and `Disk 2` are now detected and exposed as `{part}` / `{partN}`; the fresh browser, **Film** preset and CLI or API movie matches without a template use `{partN}`, so the parts land as `Movie (2010) - Part 1.mkv` and `- Part 2.mkv` and Plex/Jellyfin play them as one film. Single-file releases are unaffected — the token renders empty. Existing saved and explicit templates keep their behavior.

`Part` is only read as a part number when it follows the year: in `Harry.Potter.and.the.Deathly.Hallows.Part.1.2010.mkv` it belongs to the title, and CineSort leaves it there.

### Finding a title by IMDb ID

Search metadata accepts a `tt…` ID directly. It used to require an OMDb key to even start; now whichever provider you have answers — OMDb for the richest record, TMDb for films and shows, and **TVmaze with no key at all** for series. A keyless deployment can resolve a show by ID and rename its episodes.

### Tray mode (desktop)

Watch folders only run while CineSort is running, so on the desktop packages closing the window used to stop them — while the Docker image organizes 24/7. Settings → **Keep running in the tray when the window is closed** closes that gap: the window hides to a tray icon, the backend and its watch loop keep going, and the tray menu offers **Open CineSort**, the active watch count, **Pause watching** and **Quit**.

It is **off by default**. Turning it on means a local HTTP server on `127.0.0.1` stays alive after you close the window — the tray icon is there so that is never invisible, and **Quit** from the tray stops both the app and the backend.

**Pause watching** is a runtime pause: your saved rules are untouched, so a restart resumes watching. It never silently disables the rules you configured.

> **GNOME users:** GNOME has no built-in tray. Install the *AppIndicator and KStatusNotifierItem Support* extension to see the icon. The deb and rpm packages depend on `libayatana-appindicator3-1` / `libayatana-appindicator-gtk3`; for the AppImage, install the equivalent package for your distribution.

### Saving a review for later

The scan and the match are repeatable. **The review is not** — the corrections, the remaps, the names you typed by hand and the boxes you unticked are decisions that cost you time, and they used to live only in the open tab.

**Save review** (beside Rename) names a snapshot of exactly that: every row, every match, every manual name, your selection and the template, action and destination behind them. **Resume** brings it back — on the desktop app or in a browser on another machine, because the sessions live beside your other CineSort state (`/data` in Docker) rather than in one browser.

Two things it deliberately does not do:

- **Resuming renames nothing.** It fills the review and stops. Nothing is scanned, matched or moved by loading a session.
- **It does not trust the snapshot about your disk.** Every path is checked when you resume. A file that has been deleted, moved or *replaced since you saved* comes back marked **Held**, with the reason on the row — it is left unselected and Rename skips it, because a decision made about a file that is no longer there is not a decision you can execute. If a video’s episode choice expires, any paired subtitle that inherited its name is held too. Rescan and match both files together.

Saving again under the same name updates just that review. A saved suffix choice is checked against current filenames when planning. Replacing an existing file always requires fresh approval. A review without a verifiable file identity needs a fresh match. CineSort keeps the 20 most recent and drops the oldest; **Delete** removes one outright. Saved reviews live in the **Reviews** menu beside Rename.

### Taking a plan somewhere else

A saved review is this instance's own state. A **plan** is the same decisions written down as a document: **Reviews → Export plan…** writes a JSON file you can read, keep as a record of what was about to happen, or carry to the machine that actually holds the media. **Import plan…** reads one back.

**Plans are portable because paths in them are relative.** A plan exported against `/mnt/media` imports against `/Volumes/media` or `/srv/tv` without any row changing identity — you say which folder the plan's root is *here*, and the roots the exporter used travel along only as a hint. Rows that would land outside the folders you named are refused outright.

A blank destination keeps a simple name beside the mapped source. For a nested proposal exported against a separate library, map the destination folder explicitly. CineSort holds missing or ambiguous targets for review. Refresh preserves proposed names. Editing the template or destination can re-render video names using the exported file details.

Three things a plan deliberately cannot do:

- **It cannot rename anything.** Importing fills the review and stops. Nothing arrives selected, either — a proposal from somewhere else is for the person at this machine to approve.
- **It cannot grant consent.** A `Replace (upgrade)` decision is made in front of the person whose file would be deleted, in the session that does it. A document that could arrive by email does not carry one.
- **It cannot vouch for your files.** Every row's fingerprint is re-checked against the disk on import; anything missing or no longer the same file comes back **Held**.

The CLI speaks the same format, for staging on a NAS over SSH:

```bash
cinesort export-plan /mnt/downloads/Show --source-root /mnt/downloads --destination /mnt/library --out plan.json
```

```bash
cinesort import-plan plan.json --source-root /srv/downloads --destination /srv/library
```

`import-plan` only reports what the plan would do here — it never renames, and exits non-zero when any row is held.

### Cancelling a long scan or match

A **Cancel** button appears in the status bar while a scan or match is running. It is needed most for music — MusicBrainz mandates one request per second, so a few hundred tracks is several minutes — and for a recursive scan pointed at the wrong folder on a NAS.

Cancelling a **match** keeps everything already matched; the files it never reached are listed as *"Cancelled before matching"* so nothing silently disappears from the list. Cancelling a **scan** discards the partial walk rather than presenting half a folder as the whole one. Cancelling a **rename** takes effect between files — the one being copied is never interrupted — and everything already done keeps its History row.

**Cancel stops the run you are watching, not whatever happens to be running.** Every scan, match and rename gets an id; the Cancel button sends it, and a cancel that names a run which has already finished is refused instead of arming the flag for the next one. That used to be a real hazard with two browser tabs: one client's Cancel stopped the other's work.
The browser tags each request with `X-CineSort-Request` and waits for a matching progress response before sending Cancel with the server job ID. An early click stays queued while admission or polling is pending. Older API clients can still omit `job_id`, which targets the current run of that kind and is unsafe across tabs. Duplicate comparisons have an indeterminate progress bar. Library inventory has no browser stop control.


### Keyboard controls

The panes are reachable without a pointer. Nothing here fires while you are typing in a field, and nothing here reaches the rows while a dialog is open.

| Key | What it does |
|---|---|
| `↑` / `↓` | Move the row focus (skips rows the filter is hiding) |
| `M` | Mark the focused row for remapping; `M` on a second row swaps the two matches |
| `Shift+F10` or `Menu` | Open all actions for the focused file. Use arrows or Tab to move, Enter or Space to activate and Escape to return. |
| `F2` | Edit the focused row's name by hand |
| `Delete` | Remove the selected files from the list |
| `Ctrl`+`A` | Select every file |
| `Ctrl`+`C` | Copy the focused row's path |
| `Escape` | Cancel a pending remap, otherwise close the dialog |

Dialogs are modal in the way the word is supposed to mean: opening one moves focus into it, `Tab` and `Shift`+`Tab` cycle **within** it, the shortcuts above stop reaching the page behind it, and closing it puts focus back on whatever opened it. The status line is mirrored into a polite live region, which announces a message once rather than on every progress tick.

Normal-size readable text — including placeholders, secondary hints and the dimmed text of an unchecked row — meets at least 4.5:1 against the surface it sits on, in both themes. `tests/frontend/accessibility.test.js` reads `app/static/tokens.css` and recomputes those ratios, so a token edited back below the threshold fails the suite. Screen-reader and platform conformance testing is a separate exercise; visible focus and measured contrast do not by themselves establish it.

### What a file actually is

A release tag is a claim somebody typed. `Movie.2010.1080p.x265.mkv` says 1080p and x265 because that is in the name, and a re-encode, a hand-rename or a careless uploader says whatever it says. For naming that is usually fine — for **Replace (upgrade)**, which parks the displaced file for recovery, it is a claim being used as a measurement.

Right-click a row → **Inspect media** reads the container instead: resolution, video codec and profile, frame rate, duration, bitrate, every audio track with its channel layout and language, and the subtitle tracks. With rows selected it inspects the batch. Everything it shows is tagged **measured**, and **View metadata** grows a *Technical* section once a file has been inspected.

**Measured and claimed are never merged.** They are shown side by side and compared, and the useful case is when they disagree:

> The name says **1080p**, the file is **720p** (resolution).
> The name says **x265**, the file is **h264** (codec).

A name that claims nothing is silent, not wrong, and release tags are matched against codec names (`x265` *is* `hevc`, `DD+` *is* `eac3`), so only real disagreements are reported.

**This needs `ffprobe`, and CineSort does not bundle it.** Inspection ignores flagged artwork and reports when more than 32 audio or subtitle tracks are present. Install it where you want it — `apt install ffmpeg`, `dnf install ffmpeg`, or set `CINESORT_FFPROBE` to a binary — and the action appears; without it, the dialog says exactly what is missing. Results are cached per file (by file identity, size, timestamps and tool path, so an unchanged file is read once), nothing is ever written back, and a file the probe cannot read fails on its own row.

### This release numbers the episodes differently

Anime and DVD releases are numbered in an order the provider does not publish. `Show - 12.mkv` is S02E05 on the DVD, and the aired list has an S01E12 that fits perfectly — so the match is confident and wrong.

**Shift episode numbers** (right-click a series row) still handles the simple case: one offset across one group, applied in the browser. What it cannot do is express a per-episode mapping, survive a reload, or be seen by the CLI and watch rules.

Each match job reads saved orders on its first series lookup and shares that snapshot across the batch. Changes made afterwards apply to the next job.

**Episode order** (right-click a matched series row) does. An order is a named table of *source position → aired episode*, stored against one provider show:

```
source, season, episode
4,  1, 1
S01E05, 1, 2
6,  1, 3
```

The source is `S01E05`, `1x05`, or a bare number for absolute numbering; a header line and `#` comments are ignored. Paste it in, or type the lines by hand.

**For a TMDb show you usually do not have to.** The same dialog lists the orders TMDb publishes for the show — DVD, absolute, digital, story arc — and previews each against the show's files in your review: how many it covers, which would be renumbered, which would be held, and where the files' own episode titles agree. A range counts as covered only when all its episodes map to one continuous aired run. Multiple encodes of the same episode count once toward a recommendation. The preview and rematch use the same provider and show ID. Select any unidentified held rows to include them when their detection group identifies only that show. Nothing changes until you choose one; it is then stored like any other order, with the TMDb group it came from, and **Refresh** asks TMDb again (the version only goes up if the order actually changed). An order you made by hand is never replaced by one of the same name. TVmaze publishes no alternate orders, so a TVmaze show keeps the CSV route; so does TMDb without a key.

Four things about it are deliberate:

- **Nothing is guessed.** Aired order is the default for every show, and a map applies only after it has been activated for that show — including for watch rules, which rename in the alternate order only once someone associated the map with the show.
- **A map that contradicts itself is refused when you save it**, naming the offending line: two rows claiming one source position have no correct interpretation, and two rows pointing at one aired episode would rename two files to one name.
- **A position the active map does not mention is held for review**, not renamed by the aired order. The silent fallback is the failure this exists to remove.
- **The score stays honest and the selection does not suffer for it.** The filename's own numbering disagrees with the episode the map chose — that disagreement is the whole point — so the confidence drops. The row stays selected anyway, the same way an explicitly picked show does: the number came from a decision, not a guess.

Each save bumps a version and records where the map came from, and the name and version are stored with the rename, so **History** can still answer "which order produced this name?" after the map has been edited or deleted.

### What is actually in this folder?

**Inventory** (beside **Scan**) answers a different question from scan-and-review. Scan asks *what shall I do with these files*; inventory asks *what is in here, and what looks wrong with it* — before deciding to change anything.

It reports only what can be observed from names and the filesystem:

- **Broken links** — a symlink whose target is gone. A scan shows one as an ordinary row, and a rename carries it along happily.
- **Orphan companions** — a `.srt`, `.nfo` or poster with no video beside it, and a video with no subtitle in a folder where its neighbours all have one. Folder artwork (`cover.jpg`, `poster.jpg`) is not an orphan.
- **Unnameable** — files detection cannot get a title out of, which are the ones that will come back unmatched. A bare `1.mkv` inside a folder named after a show is *not* one of these, because detection reads the folder too.
- **Inconsistent naming** — files out of step with the shape of their neighbours, reported only where there is a convention to be out of step with. A folder where everything differs is a mixed folder, not a finding.

Inventory uses filenames and filesystem metadata only. It flags a missing subtitle only when at least four videos share a folder and every other video has a matching subtitle. If more than 50,000 files are found or a directory or entry cannot be inspected, the report marks the inventory incomplete and omits companion and naming comparisons for the whole walk. Regular scans still read audio tags.

**It will not tell you an episode is missing.** "Season 2 is missing episode 7" means asking a provider about every show in the library, and being wrong about specials, multi-part episodes and regional orders. A guess dressed as an inventory finding is worse than no finding.

**It opens no media file and writes nothing** — names and `stat` only, so it is fast on a network share and costs nothing to run on a library you are not sure about. An empty folder that exists is reported as such, and named as a possible unmounted volume rather than as an empty library. Findings can be filtered by kind and sent into the normal review with **Send to review**, which is where acting on them belongs.

### Which of these did I download twice?

**Keep largest** and the conflict dialog compare names and sizes. Two different encodes of one episode can be exactly the same size by coincidence, and a real duplicate can be named nothing like its twin — so size is evidence, not an answer.

**Identical files** (beside the bulk-selection buttons) reads the bytes. Two things keep that affordable and honest:

- **Only files that share a size with another are ever read.** Two files of different sizes cannot be identical, so on a normal library that is a small fraction of it — and CineSort tells you how much it would read *before* reading it, because on a share this is minutes per gigabyte.
- **Whole-file comparisons.** Hashing the first few megabytes is how a deduplication tool is fast and wrong: two releases of one episode share a header and differ in the last reel. Identical here means every byte matched.

The estimate is an upper bound in bytes. CineSort reuses whole-file digests while the file identity, size and timestamps agree. Results count bytes actually read, including zero on a cache hit. Logical duplicate bytes include linked names. Estimated separate-copy savings exclude extra hard links and can differ from physical storage on compressed or shared filesystems. Missing, changed and unreadable files are marked unknown.

In the conflict dialog, a duplicate-destination group gains **Compare contents**, which answers the question that one actually poses: *same file, or two different encodes?*

**Nothing is ever deleted.** "Keep this one" changes which copy stays **selected**; the others stay in the list, stay on disk, and can be selected again. Comparing can be cancelled at any point, and cancelling costs only the reading — there is nothing to put back, because nothing was changed.

### Will this batch fit?

CineSort has always known how big your files are and reported the disk being full *after* filling it — halfway through a 400 GB copy onto a NAS with 80 GB left.

Folders on one device share a single free-space estimate. Changing the selection clears the previous estimate while the plan refreshes. Unknown costs remain marked unknown.

Once there is a plan, a strip above **New names** says what it would write and what is free where it lands. It is part of the plan itself, so it updates with every template, destination or action change rather than being a separate button you have to remember.

What it writes depends on the action, and that is the point:

| Action | Writes |
|---|---|
| Copy | every byte, at the destination |
| Move **within one filesystem** | **nothing** — it is a rename |
| Move across filesystems | every byte |
| Keep link | same as moving, plus a symbolic link at the source |
| Hard link, reflink | no full copy, requires one filesystem |
| Symlink | link only, may span filesystems |
| Test | nothing |
| Rename (in place) | nothing |

Telling you a same-disk move of 400 GB needs 400 GB free would scare you off the one operation that is free, so it does not.

**It reports; it does not promise.** Free space is what the filesystem says right now — it is not reserved, and quotas or thin-provisioned shares are invisible from inside a container. A destination that cannot answer is shown as **unknown**, never as fine. And if the destination folder does not exist yet, the figures come from the filesystem it *would* be created on, and the strip says so — because the case that matters is a NAS mountpoint that is not mounted, where writing fills your system disk instead of the array.

### Measured scale

Numbers from this machine (local disk, warm cache) rather than estimates, so you can judge where your own storage sits:

| Operation | Size | Measured |
|---|---|---|
| `GET /api/browse` on one directory | 10,000 entries | 18 ms of enumeration, ~0.5 MB returned (capped at 2,000) |
| A health request sent *during* that listing | — | answered immediately; the listing runs in a worker thread, so it no longer holds the event loop |
| Scan plus first render | 10,000 files | ~2.0 s end to end |
| Drawing both panes for the first time | 10,000 rows | about 8 ms in Chrome — 34 rows are on the page, not 10,000 (before windowing: about 1.5 s) |
| Redrawing after one row changed | 10,000 rows | about 2 ms |
| Refreshing the plan (every row re-planned by the server) | 10,000 rows | about 90 ms |
| Scrolling to the last row and back | 10,000 rows | 7–8 ms each way |
| Type-ahead filtering the panes | 10,000 rows | redraws only the rows in view |

What that means in practice: a 10,000-file batch is comfortable. Above 200 files a pane holds only the rows in view, so what you see no longer costs more as the batch grows; what does grow is the work done on *every* row — matching, and re-planning after a template or Destination change. The first-render and scan figures above the windowing rows were measured before it and were not repeated. **These are local-disk numbers.** On an SMB or NFS share the enumeration is dominated by the share's own latency, which is exactly why it now runs off the event loop; CineSort has not been benchmarked against network storage here, so no claim is made for it.

Directory scans count distinct resolved media paths after exclusions and scope checks. An oversized selection fails before metadata detection, including on the CLI. A watch rule holds the entire ready batch if it exceeds the limit. Inventory can still report a partial walk.

**One batch holds at most 50,000 files**, the same ceiling the library inventory uses — five times the comfortable figure above — and a request body is capped at 97 MB. Past either, CineSort refuses with a sentence saying so; scan a subfolder instead. Up to v1.7.1 neither limit existed, and one oversized match request could stall every other request for seconds: under a maximum batch, `/api/health` now answers within about a quarter of a second, measured.

### One operation at a time

CineSort runs **one** scan, match or rename per instance. A second request — another browser tab, a watch rule coming due, `cinesort rename` in a terminal — is answered immediately with *"A rename is already running"* rather than queued or run alongside. Nothing is lost: the client still has its plan and can ask again.

The review also prevents repeated activation while scanning, matching, or checking and executing a rename, including keyboard activation and drag/drop. Changing a checkbox cannot start a second batch. You can edit names while Match runs: a late answer only updates rows whose decisions have not changed, and keeps unselected matches. Name edits and remapping wait until an active rename finishes. If you change the review while a scan or plan check is pending, its outdated answer is discarded.

**Start over clears the review; it does not cancel a running operation.** New scan/match/rename work waits for that request to settle. The status message explains this, and **History** stays available for recorded file changes. A late response cannot restore cleared rows or open an old results dialog. Use **Cancel** before Start over if you want to request cancellation.

Why a refusal and not a queue: a queue holds a request open for the length of someone else's multi-gigabyte copy, and an honest "busy" is more useful than a request that appears to hang. Watch-folder runs take the same claim as interactive ones, so a background organize can never start underneath a rename you are doing, or the reverse — when a watch rule finds the instance busy it logs *"skipped this cycle"* and tries again on the next poll.

Across **processes** — the desktop app, the CLI, a second instance pointed at the same `CINESORT_DATA_DIR` — the claim is a lock file in that directory, so a `cinesort rename` while the app is mid-batch is told the library is busy instead of interleaving with it. Rename, recovery, Undo and history clearing take the library lock first and the history lock second. The worker keeps both until history is saved and the journal is updated. Startup reports deferred recovery if another instance is busy. Restart once the other writer finishes to retry. If a lock file cannot be opened, CineSort refuses the operation.

Some filesystems, including certain NFS and CIFS mounts, do not support `flock`. CineSort warns and continues without cross-process serialization there. Run only one instance on that storage. Before upgrading, stop all writers and back up the active history file and any `journal.jsonl` together.

**On shutdown** CineSort stops accepting new work, gives the operation in flight a few seconds to finish, and closes its provider connections. If the deadline passes, the operation appears in History as `interrupted`, naming both paths — the state of that one file is genuinely unknown, so it is reported rather than guessed at.

**A second desktop launch focuses the window you already have** instead of starting a second backend with a second watch loop on the same folders.

### Reflink copy (btrfs / XFS / ZFS)

**Reflink copy** clones a file copy-on-write: instant, no extra disk space, and — unlike a hard link — the two files are **independent**, so editing one does not change the other. It is the "keep seeding the original, organize a copy into the library" workflow at zero cost.

It needs a filesystem that supports reflinks (btrfs, XFS with `reflink=1`, ZFS, APFS) **and** both files on the *same* filesystem. On ext4, SMB or exFAT it fails immediately with a message naming what to use instead — it never silently falls back to a full byte copy, because a user who chose it to avoid duplicating 40 GB would otherwise spend it without being told.

Available as a rename action and as a watch-rule action; **Undo** removes the clone, exactly like an ordinary copy.

### Remapping a match onto another file

Two drags look alike and do different things:

- **Within the left pane** — *reorder*. Each file keeps its own match; only the row order changes.
- **Onto a row in the right pane** — *remap*. The two files swap the **titles** they were matched to, and each one's destination is rebuilt from **its own file**: its folder, its extension, and the technical tags read from its name (resolution, source, codec). Drag `Alpha.S01E01.mkv`'s match onto `Beta.S01E02.mp4` and the `.mkv` is renamed under Beta's title as a `.mkv`, in Alpha's folder — never the other way around.

Rename always operates on the file the left pane shows for a row. Earlier versions swapped the whole plan on a remap, so a row could end up renaming the *other* file, under the other file's extension; a row whose plan does not belong to its own file is now skipped and named in the status line instead.

A remap is refused, with nothing changed, for a row you named by hand (its name is literal, not a title), for music (the album folder is chosen from information a remap does not carry), and between a film and an episode. Run **Match** again for those. A remap also clears any **Replace (upgrade)** choice on both rows, because that consent was given for a different destination.

**Without a mouse:** `↑`/`↓` move the row focus, `M` marks the focused row, and `M` on a second row performs the same swap. The marked row is outlined while it waits, the status line says what it is waiting for, and `Escape` cancels the mark without touching anything.

### Fixing a whole season's episode numbers

Anime rips use absolute numbering (`Show - 105.mkv`) and some packs are numbered `E101`+ or start at `E00`, so an entire season lands on the wrong episode. Right-click any episode row → **Shift episode numbers…**, give an offset (and optionally a target season), and the numbered files in that detection group for the same show are renumbered and re-matched in one step. Manual names and explicit episode corrections stay in place.

The dialog tells you the current range and suggests the offset that starts the group at E1. An offset that would produce episode 0 or lower is refused before anything changes.

### What you see is what runs

The paths in the right pane, the conflicts, and what **Rename** submits are one plan, computed on the server for the template, Destination and action **currently on screen**:

- **Change any of the three after matching and every row re-renders.** No new Match is needed — nothing is fetched from a provider. Rename always asks for a fresh plan first, so paths drawn under earlier settings can never be the ones that run.
- **Conflicts are judged where the file will really land.** *Rename (in-place)* keeps a file in its own folder, so two files only collide in place if they share a folder — and a file already sitting beside the source *is* a conflict, even when the template path elsewhere is free.
- **One conflict per destination**, listing every file headed there. Skip, Replace and Keep largest re-check the whole plan afterwards, so the dialog only says *All conflicts resolved* when that is true.
- **Rename → (N)** picks the first suffix that is free on disk **and** not taken by another file in the batch: bump all three rows of a three-way collision and you get the name, *(2)* and *(3)* — or *(3)* and *(4)* if a *(2)* is already there. The row you did not bump keeps its name.
- **History records the template that produced the paths**, not whatever is in the box when you click.

Two kinds of row keep the destination they have. A **name you typed** takes precedence over any template. **Music** is re-bound from the album folder and MusicBrainz together, which a stored match cannot replay, so after a template or Destination change a music row is marked *run Match again* and left out of Rename until you do.

**What a dry run does and does not tell you.** *Test (Dry Run)* fails exactly where a move or copy would fail for a reason that can be known in advance: something already at the destination that you have not chosen to replace, a folder in the way, a path outside the configured roots. It cannot promise the real run will succeed — it does not test permissions, free space, or a file appearing between the dry run and the real one. The real run checks all of those at the moment it writes.

### Quality upgrades

Replace applies only to the reviewed action, source and occupied destination. Changing plan settings, resuming a session or changing either file requires a fresh decision. Update the browser and server together. Older approvals without a matching review are ignored.

When a rename lands on a file you already have, CineSort now shows both sides — `existing 720p · BluRay · 1.4 GB → incoming 2160p · BluRay · 18.2 GB` — because it already knew them. Alongside **Rename → (2)** and **Skip** there is **Replace (upgrade)**, and a **Prefer higher quality** checkbox that applies it to every conflict where the incoming resolution is strictly higher.

**Replace never deletes.** The existing file is moved aside as `Movie (2010).replaced-20260906-143012.mkv` in the same folder, both moves are recorded in one history batch, and **Undo** restores the original layout exactly. If the replacement itself fails, the old file is put straight back — and if it cannot be (the destination is no longer free), the error tells you where the file is waiting.

The sweep compares **resolution only**. A 2160p re-encode can be smaller than a 1080p remux, so sizes are shown to you but never used to decide on your behalf.

### What counts as a collision

CineSort claims a destination name before it writes a byte — one exclusive create, which either takes the name or fails. That is the whole collision check, and it is why the answers below hold even when something else is writing to the same library at the same time:

| At the destination | Outcome |
|---|---|
| Nothing | The rename proceeds |
| A regular file | Replace requires review. **Rename (in-place)** always refuses an occupied different name. Choose a suffix or Skip. |
| The exact current file path | No change |
| A **folder** | Always refused. Replace consent covers a file you were shown, not a directory of yours |
| A **symlink**, live or broken | Refused. Writing through a link changes whatever it points at, which may be nowhere near your library |
| The **same file** under another name (a hard link, or a case-only difference on a case-insensitive filesystem) | Refused, and said so in those words. A **Hard Link** action is the exception: the link you asked for already exists, so it reports no change |
| A file that appeared **since the preview** | Refused, and nothing is overwritten. Scan again to see the current state |

`.nfo` and poster sidecars follow the same rules: an existing one is never touched, a link where one would go is left alone, and a download that fails leaves nothing behind. Album art travelling with its tracks is held to it too.

One limit worth stating plainly: this protects you from anything that *creates* a destination — another CineSort window, a watch rule, a `*arr` import, `rsync`, `cp`. A program that deliberately truncates a file it can already see is not something a reservation can stop. The guarantees were tested on local Linux filesystems; SMB and NFS mounts honour exclusive creation, but CineSort does not claim to have verified every server implementation.

### History as an audit trail

Every rename now records **what CineSort decided**, not just what it did: the matched title, season/episode or year, the provider and its id, the confidence score, and the template used. The History dialog shows it under each row — `Breaking Bad · S01E01 · tmdb 1396 · 0.97` — so "why is this file called that?" has an answer months later.

Alongside that summary each row keeps a **naming record**: the resolved values the name was actually rendered from, the folder they were rooted at, the template and the action. That is a different thing from the match summary, and it has to be, because a name uses more than the match knows — the quality tag, source and codec come from the *file*, the episode range from its filename, and the album may be the one your folder said rather than the provider's. The record is versioned, and the CSV export carries that version per row.

### Exporting and reapplying history

- **Export CSV** summarizes up to the latest 1,000 retained entries by default, newest first. Export regularly before the 1,000-operation limit or clearing history removes older entries. The original columns through `naming_version` keep their meanings. They include the template, provider, confidence and selected title, year, episode and ID fields. The CSV omits file identities, full metadata and the naming record itself. Keep a history backup for Undo and exact reapplication.
- Read the appended `outcome` column for the current state. An `undone` operation keeps its original details. Undo itself has a separate row with action `undo`. Otherwise a row is `failed`, `partial` (for example, the move succeeded but creating the link failed), `noop` (nothing changed) or `success`. The original `success` flag can still be true for partial, unchanged or undone rows. The remaining columns are `partial` (detail), `noop`, `undone_at`, `failure_phase`, `retained_path` and `watch_rule`. Missing details are blank. Older entries without outcome details use their recorded success flag.
- **Re-apply** re-renders a past rename under your *current* template — computed entirely from what was stored, so **no provider is contacted** and it works with no API keys at all. The rename itself goes through the normal path, so it is undoable like any other. Re-applying the *same* template is a no-op, including for folder templates: the recorded base is used, so the folders the file already sits in are not created a second time.

Re-apply shows the full paths and uses the recorded action. Current records include the final folder, subtitle language tag and any numbered suffix chosen for a collision. If an older record cannot reproduce the recorded location, choose a Destination before continuing.

Before it acts, Re-apply checks that the row still describes the file: an entry that was **undone**, whose destination is **gone**, or whose file has been **replaced** since is refused with the reason rather than planned anyway.

**Older entries.** Rows written before the naming record (including by earlier versions of this app) still load and can still be re-applied, but only from the match summary — the quality tags, release group, episode range, part number and chosen album were never stored for them. Re-apply says so in the confirmation, and when the template builds folders it asks you to pick a Destination instead of guessing a base. Rows with no stored reasoning at all are refused outright, as before.

### If CineSort is interrupted while renaming

The history file is the thing undo works from, so it has to survive whatever interrupted the batch — a power cut, a `docker stop`, a laptop lid. Three things make that true:

- **Every operation is journalled at its own boundary.** Beside the history file (`history.json` or `~/.renamer_history.json`) is `journal.jsonl`, an append-only log that records each operation before it touches a file and again once it is done, flushed to the disk each time. On the next start, anything the journal holds that never reached history is written there, so the files that moved are undoable. CineSort clears completed journal records after saving history. If a journal remains after an interruption, preserve it for recovery.
- **An operation that was interrupted mid-flight becomes a visible row** marked `interrupted`, naming both paths, saying that whether the file moved is unknown. It offers no Undo, because nothing should act on a state nobody established.
- **A batch CineSort cannot record is not started.** If the data directory is read-only or full, the rename stops before the first file moves and says so, rather than doing work it cannot account for.

Anything recovered this way is reported at the top of the History dialog.

Moving a previous file aside, putting it back after a failed upgrade and moving each album image all get separate journal records. A completed rollback marks the original move as undone. If recording fails, CineSort stops before starting another move. Check both paths on any interrupted row before proceeding.

History keeps the latest 1,000 entries when adding a batch. This can leave only part of a batch in History. **Undo all** works only on retained rows. If the move to a `.replaced-` name aged out, that file stays beside the destination. Check the files before restoring it manually.

**A log that cannot be read is kept, never replaced.** A history file damaged by an earlier crash used to read as *empty* — and the next rename then wrote over it. Now it is moved aside by appending `.corrupt-<timestamp>` to its filename, a fresh log is started, and the History dialog tells you which file holds the operations recorded before the damage. Nothing is deleted and nothing is migrated in place: a log written by any earlier version still loads as it always did.

### What Undo will and will not do

Undo deletes a copy or a link, and moves a moved file back. Both are acts of authority over a file on disk, and a filename is not proof of ownership — so each entry now records *what* the operation left at the destination (kind, size, modification time, inode) and Undo checks that it is still that object:

- **Copies, reflinks and hard links require an unchanged original.** Undo checks both recorded file identities and requires hard links to still share the same object. If the original changed, disappeared or cannot be verified, the destination stays in place. This includes older records with only a destination identity. These checks use filesystem metadata, not a content comparison.
- **Nothing changed, nothing to undo.** An operation whose source and destination resolved to the same file is marked as such. Previously a "copy" onto itself reported success, and undoing it deleted the only copy of the file.
- **A destination that has changed since is refused**, whether it was edited, replaced or swapped for something else. The message names the full path so you can look and decide for yourself.
- **Undo happens exactly once per entry.** The row then reads *Undone* instead of offering the button again. Recreating a file under the old name no longer makes the entry replayable against whatever is standing there now.
- **A Move + Keep Link breadcrumb is only removed while it still points at the file being restored.** A link you re-pointed yourself is left alone, and an *incomplete* keeplink (one whose link was refused) undoes as a plain move.

Entries from before this update have no recorded identity. Their **moves still undo** — restoring a move is itself a move, so a mistake costs nothing. Their **copies and links are refused**, because deleting a file on the strength of a remembered name alone is exactly what these checks exist to prevent; the refusal gives you the path to remove by hand if it is the copy you meant. On the first rewrite of a nonempty log, CineSort tries to keep a copy beside it with the suffix `.pre-identity.bak`. Keep your own backup too.

### Shared presets and options

The template, action, destination, subfolder/sample toggles and your **custom presets** are stored on the server (`prefs.json`, beside your watch rules) as well as in the browser. One CineSort instance therefore behaves like one app: presets built on the desktop are there on the laptop, and a fresh browser or a cleared cache inherits them instead of starting from defaults. On Docker they live on the `/data` volume and survive redeploys.

The browser copy is still written first, so the options card never waits on a request and keeps working if the backend is unreachable. **Theme and the last-scanned path stay on the device** — they describe where you are sitting, not how you organize your library.

Because the card is usable before that first request answers, the answer only fills in the fields **you have not touched since it went out**: a template typed into a slow-starting tab stays typed. An empty shared destination is a destination somebody cleared, not a missing one, so clearing it on one machine clears it on the next — it used to be skipped, leaving a stale path nothing could get rid of.

`prefs.json` carries a revision, and a save quotes the revision it read. Two browsers that each add a preset therefore **both keep theirs**: the slower save is refused, merged on top of the newer list and sent again, where it previously replaced the list and deleted the other one. If both edited a preset under the *same name*, the stored version stays and CineSort says which name it kept rather than picking for you. An empty store and older files without a revision start at revision 1. The browser waits for that first read, then sends only changed fields. The theme and last scan path stay local. A deletion survives a conflicting save unless another browser edited that same preset. Older clients can still submit unquoted writes, which merge directly without conflict detection. If the server is unavailable, local settings remain usable. The next edit retries the read.

### Profiles

If CineSort cannot read `profiles.json` or `prefs.json`, the corresponding list or settings may appear empty. Saves to that file are refused until you restore access, repair the file, or open it with a version that supports its format. Keep the original before attempting repairs. Profiles outside the current allowed folders stay on disk while hidden. You can still edit other profiles.

A template preset changes one field. Switching from a film library to a music one changes five — the action, the destination, the template, the source and the scan toggles — in the right order, every time.

A **profile** is that bundle under a name. Pick one from the **Profile** dropdown beside the presets and every control moves together; **Manage…** saves the current settings as a new profile, or removes one. Template-only presets are untouched and keep working exactly as before.

A profile may also carry its own review threshold — and it may only make CineSort **stricter** than the instance-wide setting, never looser. A saved bundle is not a way to turn a safety gate off by picking it from a dropdown once and forgetting; a profile asking for 5% on an instance set to 60% is stored as asked and applied as 60%.

Applying a profile rebuilds the plan the way any settings change does, and **renames nothing**.

Watch rules gain a **Preset…** dropdown that fills the template field. The rule still stores the resolved template, so editing a preset later never silently repoints a rule built from it.

### Matching & performance settings

Settings → **Matching & performance** exposes five controls without requiring launcher environment changes.

| Setting | Meaning | Default |
|---|---|---|
| Weak-match warning | Rows below this score are flagged as weak for review | `0.4` |
| Auto-rename threshold | Watch folders never rename below this score | `0.6` |
| Watch interval | Seconds between checks, 2 to 86400 including fractions | `60` |
| Metadata cache | How long provider responses are reused; `0` disables | `900` |
| Remember what renamed files were matched as | Keeps each renamed file's identity on disk so a later scan needs no lookup | off |

Changes apply to the next match — no restart. Values are stored in `keys.env` alongside your API keys.

**Saved as one configuration.** Settings sends only changed values. Threshold edits must work both with the current environment and after restarting without overrides. A change is merged with the values in force and the whole result is checked, so a partial save cannot invert the pair: setting only the weak-match warning to `0.95` while auto-rename sits at `0.6` is **refused**, naming the threshold it would have crossed, rather than accepted into a state where every match reads as both weak and auto-renameable. A value outside its range is refused too — it used to report success and be discarded, leaving the card showing the old number. After a save the card shows the settings **actually in force**.

**The file is written before the process changes.** If the config file cannot be written (read-only volume, full disk) nothing is applied, so what you see after a restart is what you saw before it.

**Precedence, on reads and writes:** an environment variable wins over the saved value, so a Docker admin's `docker-compose.yml` is never overridden by a click in the UI. Such an edit is saved to the file and reported as *not applied*, naming the environment as the reason, instead of appearing to work until the next restart undoes it. When a knob is set that way the card says so, instead of showing a field that would silently not take effect.

On desktop, the backend reads the settings file directly. Removing a saved provider key leaves any deployment key active. Settings reports when that happens. The tray follows the active setting, and the metadata cache uses the saved lifetime from startup.

**A hand-edited `keys.env` is validated too.** A value outside its range, a line that is not `KEY=value`, or a pair of thresholds that contradict each other (`CINESORT_REVIEW_CONFIDENCE=0` with a weak-match of `0.9`) is **ignored** — the documented default applies — and Settings shows what was wrong. The message names the setting, never the value, because that file holds your API keys.

### Remembered matches

When several shows or films share a title, CineSort asks once. The record you pick is remembered (`aliases.json`, beside your watch rules), so later matches of the same files resolve to it silently — including watch-folder runs, which is what finally makes "match it once, then it stays automatic" true. Settings → **Remembered matches** lists them with a **Forget** button; forgetting one brings the prompt back.

Only picks *you* make are remembered — an automatic match never teaches itself, so a wrong guess can never become self-renewing.

**What a pick applies to.** A choice answers for one group of files: the same title, detected as the same kind (film or series), with the same year in the filename. So:

- Picking a film for *Alpha* changes only the *Alpha* rows. Everything else in the same Match keeps its own answer — and is matched straight away rather than waiting behind the question. With several ambiguous titles, you are asked about each in turn; **Skip this title** leaves that one unmatched and moves on.
- *Alpha* (1955) and *Alpha* (2010) are two titles with two answers. A film and a series with the same name are two as well: a remembered film never turns an episode into a movie.
- The memory uses the same rule. A file that looks like the ones you answered for gets your answer; one with a different year or kind is asked about. That also means a show whose filenames sometimes carry its year and sometimes do not may be asked about once for each spelling.

**Picks remembered by earlier versions** were stored against the title alone. They are still read, never rewritten, and used only where they cannot contradict the file — same kind, no disagreeing year. Even then such a match is not treated as your confirmed choice: the confidence gate reviews it like any other match. Answer the question again (or use Search metadata) and the new pick is stored with its full context, beside the old one.

The command line is the one exception, on purpose: `--show-id` and `--movie-id` mean "these files are this title", so they apply to every file the command matches.

### What may be renamed without you

A show name alone cannot identify an episode. Without a season number, a run such as `E01E02` must fit exactly one season, including both ends and every episode between them. If the position is unclear, choose the episode manually. Older reviews with unverified positions need a fresh match.

Every match now carries a **decision** — *confirmed*, *review* or *unmatched* — and, when it is not confirmed, the reasons. A watch rule and `cinesort rename` act on confirmed matches only. A review row arrives unticked. Tick an individual suggestion to approve a reviewable hold. Bulk selection never approves a match. Picking a show or episode order overrides low name similarity only. If an episode title contradicts the number, correct the episode before renaming. Its paired subtitle stays on hold with it.

A match is held for review, **whatever its score**, when the file itself disagrees with the record or does not single one out:

| Held because | Example |
|---|---|
| the year in the name is another release | `Heat.1995.mkv`, and the only film found is from 1986 |
| several records fit | two films of one title and year; a reboot with nothing to choose by |
| the episode, season or range is not there | `S01E05` of a two-episode season; `S02E02-E03` when season 2 ends at E02 |
| the date names no single episode | two episodes aired that day, or none is known to have |
| the episode title names another episode | numbered `S01E02`, titled as episode 3 |
| an id in the name or `.nfo` names another record | `Salt Road (2009) [tmdbid-…]` whose id is a different film |
| a music file's own tags say it is another track, or two files claim one track | swapped tags; a rip numbered against another edition |
| the provider did not answer | never treated as "no match": a watch rule retries with backoff |

Files with the same provider ID share a lookup. If one file’s folder or NFO disagrees with its ID, only that file and its paired subtitles are held for that disagreement. This check also applies when CineSort displays a previously stored match.

The cost of this is deliberate and measured: on the two sets of known answers below, the previous release renamed **14 of 46 files wrongly without asking**; this one renames none of them, and holds 21 instead of 7. Nothing that was renamed correctly before is held now.

The version 2 release report checks all 25 automatic decisions against expected identities and destination paths. The watch worker submitted 23 operations to a test recorder. Two more matches qualified for automatic use. The remaining 21 files were held. These counts describe synthetic fixtures, not a prediction for a personal library.

If a provider requests more than five seconds of waiting, CineSort reports the remaining delay and defers new requests to that provider across searches and tracks in the running process. Already dispatched requests may finish. Cached answers and other providers remain available.

### Correcting one file

- **A wrong show or film** — right-click → *Search metadata…*, or answer the question when several fit. The pick is remembered for that title (see *Remembered matches*).
- **One wrong episode** — right-click a series row → *Choose episode…*. If CineSort recognizes the show but cannot place the episode, the row stays held and the picker opens directly. For an unknown show, search for it first. Find the episode by number, date or title, tick it (or a continuous run, for a multi-part file), check where the file would go, apply. Only that file and its subtitles change; *Use detected numbering* in the same dialog takes it back. The choice stays with the file through re-matching, template changes and a saved review, and is dropped if the file is replaced. CineSort checks size, device, inode and nanosecond modification and change times again before matching. A metadata change can also invalidate a choice. Rescan and choose again when an older review lacks this evidence or the file cannot be verified.
- **A whole show numbered differently** — *Episode order…* (above).
- **A whole group off by a constant** — *Shift episode numbers…*.
- **An album on the wrong edition** — right-click a track → *Choose release…*. Each file is checked against the edition before it is placed on it.
- **A file named from an earlier rename** that should be looked up again — right-click → *Look up again*.

### What CineSort stores, how to clear it, and going back a version

CineSort skips malformed remembered matches, aliases and episode orders while reading healthy entries. Before a save would discard unrecognized data, it keeps an owner-only copy beside the store with a `.recovery-` suffix and a unique identifier. Stop writers before restoring a copy. Stores with unsupported schema versions require a compatible version of CineSort.

**Back up both configuration and Undo history.** Stop the app, CLI jobs and other writers first. The table below uses these locations.

| Installation | Configuration | History | Pending recovery |
|---|---|---|---|
| Docker default | `/data/config/` | `/data/history.json` | `/data/journal.jsonl` |
| Custom data directory | `$CINESORT_DATA_DIR/config/` | `$CINESORT_DATA_DIR/history.json` | `$CINESORT_DATA_DIR/journal.jsonl` |
| Desktop or CLI without a data directory | `$XDG_CONFIG_HOME/cinesort/` or `~/.config/cinesort/` | `~/.renamer_history.json` | `~/journal.jsonl` |

Copy the whole configuration folder, including `watches.json`, `profiles.json`, `prefs.json` and saved reviews. Keep backups private because `keys.env` can contain API keys. Include the history file and any adjacent journal from the same snapshot. Preserve adjacent files ending in `.pre-identity.bak` and `.corrupt-<timestamp>`, including hidden desktop files such as `~/.renamer_history.json.pre-identity.bak`. For Docker, backing up the entire mounted data volume covers all three columns.

To restore, keep writers stopped, save a separate copy of the current state, then restore the matching set to the locations above with the original access permissions. If the snapshot has no journal, move any existing journal into the separate backup before restoring history. Check media mounts and watch destinations before restarting. Verify the History view after startup recovery. This backup does not include your media.

When the configured history file is missing, CineSort copies an available `~/.renamer_history.json` into it on initialization. It leaves the home file in place and never merges an existing history. The home journal and configuration stay where they were. Even an empty `[]` history prevents this copy. The Docker entrypoint initializes a missing history to `[]`, so restore history explicitly in the volume before starting the container. Finish pending recovery in the old location before switching directories.

The following filenames are relative to the configuration folder unless marked otherwise.

| What | Where | Clear it | If you go back to v1.7.2 |
|---|---|---|---|
| Provider responses | memory only | Save Settings, or restart | Nothing to do — it was never on disk |
| What renamed files were matched as (**new, off by default**) | `matches.json` — portable: files are recognised by name, size and modification time, so the file can be copied between a Docker and a desktop install that see the same library | Settings → *Forget all remembered matches*; right-click → *Look up again* for one file | Ignored and left alone. Delete it if you will not come back |
| Remembered title picks | `aliases.json` | Settings → Remembered matches | Read as before. Picks made for a file carrying an id are kept but not used |
| Episode orders | `episode_orders.json` | The Episode order dialog | Orders keep working. The first time v1.7.2 **saves** that file, orders imported from TMDb lose the record of which TMDb order they came from: they stay usable, but a later *Refresh* on a newer version imports a second copy |
| Saved reviews | `sessions/` | Reviews → delete | Open as before. Per-file episode corrections in them are not applied by v1.7.2 |
| History | History column above, outside configuration | History → Clear | Read as before; the extra fields (episode order, corrected-from) are simply not shown |
| Settings | `keys.env` | Edit in Settings | `CINESORT_REMEMBER_MATCHES` is ignored |
| Sign-in password (network installs) | `password.json` | Settings → Access password (changes it; delete the file to have a new one generated) | Ignored: v1.7.2 has no sign-in page and protects network access with a token instead |

Two defaults changed in behaviour rather than in a file: matches the file contradicts are held (above), and audio files in one album are looked up as an album. Neither has a switch; going back a version is the way to undo them.

**Provider requirements.** TMDb needs a key for films, series and published episode orders. TVmaze needs none, and serves series only. OMDb needs a key and serves films. MusicBrainz needs none and is asked at most once a second; an album is one or two requests instead of one per track. AcoustID (identify from audio) needs your own key and `fpcalc`, and is only ever asked for files you choose.

### How this release was checked

Run it yourself: `PYTHONPATH=.devtools .venv/bin/python3 -m tests.release_report`. It matches two sets of files whose right answer is known — 19 files the matching work was developed against and 27 written afterwards and not adjusted to the app's answers — the way an unattended watch rule would, and counts what happened to each. All data is synthetic and offline.

| Files (both sets, 46) | v1.7.2 | This release |
|---|---|---|
| Renamed unattended, correctly | 23 | 25 |
| **Renamed unattended, wrongly** | **14** (38% of 37 automatic) | **0** (of 25 automatic) |
| Held, and should have been | 7 | 21 |
| Held, and should not have been | 0 | 0 |
| Should have matched, did not | 2 | 0 |

By kind, this release: films 6 renamed / 6 held of 12, series 14 / 14 of 28, music 5 / 1 of 6; no errors in any.

Timings, same machine, same synthetic providers with a 20 ms answer delay, 20 runs each, median (95th percentile):

| Workload | v1.7.2 | This release |
|---|---|---|
| 30 episodes whose position does not exist | 731 ms (805) | 1.7 ms (2.1) |
| First match of a 30-season show | 164 ms (166) | 63 ms (63) |
| 20 films on two providers | 823 ms (847) | 223 ms (230) |
| 500 titles with 500 remembered picks | 22.0 s (22.3) | 3.1 s (3.2) |
| One quiet watch poll of 2,000 files | 311 ms (335) | 48 ms (58) |
| Second poll of 100 unchanged audio files | 13.6 ms (21.2) | 2.0 ms (3.5) |
| A 12-track album | 248 ms (249) | 43 ms (44) |
| 300 recordings matched a second time | 6.39 s (6.42) | 50 ms (94) |
| 30 episodes whose position exists | 6.8 ms (10.7) | 6.1 ms (8.0) |
| Cancelling a match | 207 ms (208) | 207 ms (208) |

Nothing measured got slower. Not measured against v1.7.2 here: the 2,000-row plan (its benchmark needs this release's code; measured while it was changed, 230 ms → 139 ms).

**Not tested for this release:** the Electron desktop shell as a window (its tests run, and the page was exercised in Chrome and in a local server), macOS and Windows, arm64, network shares, and live providers — every check above uses synthetic provider data.

### Watch folders (auto-organize)

Settings → **Watch folders** turns CineSort into a hands-off pipeline: define up to 10 rules — folder, metadata source, naming template, action (Move/Copy/Hard Link/Symlink/Move + Keep Link), optional destination — and every enabled folder is checked once a minute (`CINESORT_WATCH_INTERVAL` to tune). New media files are picked up only after their **fingerprint — size, timestamp and inode identity — has been unchanged for two consecutive checks** (`CINESORT_WATCH_SETTLE_POLLS` to demand more patience), then matched headlessly and renamed **only at high confidence** (at/above the review threshold). Settling is *observation, not proof*: no watcher can know that some other program has finished writing a file, so a downloader that preallocates its file and pauses for longer than the window can still be picked up early. Where that matters, download to a staging folder and move the finished file into the watched one. Every run is a normal history batch — undo it from History like any manual rename. The card shows each rule's recent activity.

Rules that share a folder keep separate settling counts, decisions and retry histories. Identical rules count once per poll. Editing a rule starts a fresh settling window for that rule. Choose at least one media type before saving. Older rules with no filter still cover all types. Behind **Advanced** on a rule: **Subfolders** (recurse or stay at the top level), **Media** (organize only TV, only movies, only music, or any combination), **Samples & extras** (off by default — see above), and **Min confidence** (leave blank to follow the app-wide review threshold, or demand more before this rule touches your library — a rule can only ask for **more** than the app-wide floor, and a lower number is raised to it, with the reason in the activity log). The activity log names the threshold that held a file, so "nothing safe to organize" is never a mystery.

The first attempt counts toward the five-attempt limit. The four waits skip 1, 2, 4 and 8 polls, and a provider’s requested delay can extend a wait. Retry counters live in memory. Restarting, changing the rule identity or replacing a file resets its counter. Files targeting the same destination stay held for review until their own version or rule changes or the watcher restarts.

A failed operation is **retried** with the gap doubling each time, and after five attempts the rule says so and leaves the file alone — a full disk or a permissions problem is not hammered once a minute, and a transient failure is not suppressed until restart. A file the rule already decided about is reconsidered if it is **replaced** at the same path, and a file already sitting where the rule would put it is counted as *already organized* rather than renamed again, so a destination inside the watched folder cannot loop.

With a blank destination, a watch keeps the usual source-relative layout. It leaves a complete template path in place even inside a deeper library. A separate destination folder inside the watch is excluded from scanning. After restart the rule uses recent successful history to recognize unchanged outputs and the originals left by copies or links. Replacing a file in the scanned area starts a fresh settling window. If history has expired, a copy or link with an occupied destination is held for retry without writing another file.

What is deliberately left in place, with the reason in the activity log:
- **Ambiguous titles** (several same-named shows) — match the show once manually; automation resumes after
- **Low-confidence and unmatched files** — nothing renames below the review threshold, ever, whatever a rule's own Min confidence says
- **Docker:** watched folders and destinations must be mounted volumes; rules live on `/data` and survive container updates. **Desktop:** watches run while CineSort is open.

### Command line (headless)

The same scan → match → rename pipeline the UI drives, without a browser — for cron, systemd timers or a quick dry run over SSH.

```bash
python -m app.cli scan   ~/Downloads                       # what CineSort detects, no provider calls
python -m app.cli match  ~/Downloads --show-id 1396 --show-name "Breaking Bad"
python -m app.cli rename ~/Downloads --destination /media/TV --action move --yes
python -m app.cli watch  --once                            # run the saved watch rules one pass and exit
```

Useful flags: `--json` (machine-readable on stdout, notes on stderr — pipe straight into `jq`), `--action test` for a dry run, `--min-confidence`, `--template`, `--write-sidecars`, `--skip-conflicts`. Renames are recorded as normal history batches, so **Undo** in the UI works on them afterwards.

**`--json` gives you exactly one JSON document on stdout.** Every diagnostic — provider warnings included — goes to stderr, so `cinesort match … --json | jq` is safe even while a provider is failing. This applies after argument parsing, including empty runs and aborted commands. Help and invalid argument syntax use the standard parser output. With `export-plan --json` the document is the plan itself. Adding `--out FILE` writes the plan there and prints a receipt containing `out`, `counts` and `skipped`.

Scripts should check the exit status even when a file was written. **0** means complete or nothing to do (including settling). **1** means an error, busy worker or abort. **2** means incomplete work, including unmatched or skipped exports, held renames, watch retries and incomplete links. **3** means a choice is required. Watch errors take precedence over ambiguity, then incomplete work. Watch JSON includes per-poll `outcomes` alongside the recent activity log. Rename totals distinguish `success`, `partial` and `failed`. A move with a missing link remains undoable. Optional sidecar notes alone do not change the status.

When a title is ambiguous the candidate list says **which provider the ids belong to**. A TV search that found nothing on your chosen source falls back to the other one and offers *its* candidates, so pass `--show-source` with the id in that case (`--show-id 101 --show-source tvmaze`); without it the id would be looked up on the wrong provider. The chooser and CLI list up to ten local choices. `total_candidates` counts distinct provider records offered after ranking and duplicate removal, before that limit. Two providers can still describe the same work. When TMDb reports more results, `tmdb_more_available` flags unfetched pages separately. CineSort only requests the first page and never adds unseen results to the local count.

The CLI takes the same claim on your library as the app does (see *One operation at a time*): run it while the desktop app is mid-rename and it exits with *"Nothing was renamed"* and the reason, rather than interleaving two batches over the same folders. That makes it safe to schedule `cinesort watch --once` from cron or a systemd timer alongside a running app.

Exit codes: `0` all good · `1` error or aborted · `2` something unmatched or failed · `3` ambiguous (re-run with `--show-id` / `--movie-id`, which the output lists).

Renaming refuses to run unattended without `--yes` when stdin is not a terminal, so a cron job can never half-organize a library on a prompt nobody answered.

**Per install type:**

```bash
# Docker with the standard entrypoint and PUID/PGID
docker exec --user cinesort:cinesort cinesort python -m app.cli rename /media/incoming --yes --json

# For an explicit Compose user, substitute its actual UID and GID
docker exec --user 1507:1508 cinesort python -m app.cli scan /media/incoming --json

# deb / rpm (a shim is installed alongside the app)
cinesort-cli match ~/Downloads

# AppImage
./CineSort-1.8.0.AppImage --cli match ~/Downloads
```

`CINESORT_SCOPE_TO_BROWSE_ROOTS=1` confines the CLI to the same allow-list it confines the HTTP API to — including the destinations a template generates, not just the path you type. It is not a way around that setting.

### Change the theme

Open ** Settings → Appearance** and pick **Dark** or **Light**. The choice applies instantly and is remembered on this device.

---

## Troubleshooting

### Drag & Drop not working (deb / AppImage)

The desktop packages switch Electron to Wayland-native mode when `XDG_SESSION_TYPE=wayland`, and run with the Chromium sandbox when the install can support it (see below). If drag & drop still fails:

```bash
# Check which session type you are running
echo $XDG_SESSION_TYPE

# Run from terminal to see errors
/opt/CineSort/cinesort
```

If that output shows `Chromium sandbox: ON` and drag & drop returns empty paths, turn it off for one launch:

```bash
CINESORT_NO_SANDBOX=1 /opt/CineSort/cinesort
```

### The Chromium sandbox, and when CineSort turns it off

The desktop app renders filenames and provider metadata, so the renderer is the process that should not be able to reach the system directly — which is what the Chromium sandbox enforces. On Linux it needs `/opt/CineSort/chrome-sandbox` to be setuid root, which the deb and rpm `postinst` sets up.

CineSort now **checks** that at startup instead of assuming it failed, and prints which way it went:

```
[main] Chromium sandbox: ON (/opt/CineSort/chrome-sandbox is setuid root)
[main] Chromium sandbox: OFF (/opt/CineSort/chrome-sandbox is not setuid)
```

It turns the sandbox off by itself when the binary is missing, not setuid, or not owned by root — a non-root install, a read-only `/opt`, or a `nosuid` mount — because a *failed* sandbox launch is what breaks `getPathForFile()` and therefore drag & drop. AppImages cannot carry a setuid binary at all, so they always run with it off, as they always have.

To force it off: `CINESORT_NO_SANDBOX=1`, or pass `--no-sandbox` on the command line. Earlier versions put `--no-sandbox` in the desktop entry unconditionally; the installer now adds it only as a fallback, and removes it when the sandbox is set up correctly.

### Desktop app shows a black window (Linux)

As of v1.2.4 the desktop app uses software compositing on Linux, which fixes the all-black-window issue seen on some Wayland/Intel setups. If your GPU renders fine and you want hardware acceleration back, launch with:
```bash
CINESORT_ENABLE_GPU=1 /opt/CineSort/cinesort
```

### Desktop app won't launch from the app menu (spinner, then nothing)

Almost always a **stale `.desktop` entry** — e.g. you ran the AppImage once (it self-registers a launcher), then moved/deleted that AppImage, and its user-local entry now shadows the deb's and points at a missing file. Fix:
```bash
# Inspect what the menu entry runs:
gtk-launch cinesort
# Remove a stale user-local entry so the deb's entry is used:
rm -f ~/.local/share/applications/cinesort.desktop
update-desktop-database ~/.local/share/applications
```
v1.2.5+ AppImages detect an installed deb and no longer create a shadowing entry. (Running from a terminal — `/opt/CineSort/cinesort` — bypasses the menu entry and always works.)

### OMDb shows “needs key”

OMDb requires a key. Click **Settings** and enter your key, or check that `OMDB_API_KEY` is set in `docker-compose.yml`.

### Permission denied when renaming

```bash
# Find your user/group IDs
id -u && id -g
```

Update `PUID`/`PGID` in `docker-compose.yml` and restart. For network mounts add `:rw`:
```yaml
- /mnt/nas:/media:rw
```

### Container identity and permissions

CineSort starts as root only long enough to become the account you asked for, then drops to it with `gosu` and stays there. What that means in practice:

- **`PUID`/`PGID` must be numeric and non-zero.** Anything else stops the container with an explanation, instead of quietly falling back to `1000` and writing files your host account cannot read. `PUID=0` is refused because this app moves and deletes files; if running as root is genuinely what you want, add `CINESORT_ALLOW_ROOT=1`.
- **An id that cannot be applied is fatal.** A failed `usermod`/`groupmod` used to be ignored, so the app ran as whoever it happened to be.
- **Before changing accounts**, stop all writers, record the previous UID and GID and back up the configured state directory (`CINESORT_DATA_DIR`, normally `/data`) with ownership and modes preserved. Recreate the container with the new IDs. To roll back, stop it and recreate with the original IDs. Restore the backup if needed.
- **Startup checks state access** as the service account. The standard entrypoint changes ownership only for the state directory, private `config/` and `config/sessions/` directories, recognized session records, settings, profiles, credentials, history, journal and associated locks and staging files. It leaves unrelated files and media alone. Linked state files are refused.
- **Read-only state volumes cannot work.** Mount state read-write. If a NAS disallows ownership changes or you use an explicit user, prepare the listed paths on the host for that account. Set private directories to `0700` and private files to `0600`. If startup reports an inaccessible path, correct that path or revert to the original IDs. Avoid recursive ownership changes across a shared volume.
- **`user: "1000:1000"` on the service is supported** as an alternative to `PUID`/`PGID`. CineSort then cannot change identity, says so in the log, and still verifies the volume is writable by that account. Use one or the other, not both.

### Container won't start

```bash
docker logs cinesort
```

The log says which of these it is. Common causes: port 8888 already in use; volume path does not exist; `PUID`/`PGID` not numeric, zero, or not applicable; the data volume not writable by the requested account (see *Container identity and permissions*).

### Web UI unreachable

```bash
docker ps | grep cinesort # Is it running?
curl http://localhost:8888 # Does the page respond? (it needs no token)
docker inspect cinesort | grep Health
```

---

## API Sources

| Source | Free | Key | Rate limit | Notes |
|--------|:----:|:---:|-----------|-------|
| **TMDb** | | Optional | ~50 req/s | Mainstream movies & TV |
| **TVMaze** | | None | Reasonable use | TV only |
| **OMDb** | | Required | 1,000/day (free tier) | IMDb data |

This product uses the TMDB API but is not endorsed or certified by TMDB.

---

## Docker Compose Examples

### Minimal

```yaml
services:
  cinesort:
    image: aiulian25/cinesort:latest
    container_name: cinesort
    ports:
      - "8888:8888"
    environment:
      - PUID=1000
      - PGID=1000
    volumes:
      - cinesort-data:/data
      - /path/to/media:/media
    restart: unless-stopped

volumes:
  cinesort-data:
```

### Full (with API keys and resource limits)

```yaml
services:
  cinesort:
    image: aiulian25/cinesort:latest
    container_name: cinesort
    ports:
      - "8888:8888"
    environment:
      - PUID=1000
      - PGID=1000
      - TMDB_API_KEY=your_tmdb_api_key_here
      - OMDB_API_KEY=your_omdb_api_key_here
    volumes:
      - cinesort-data:/data
      - /mnt/movies:/media/movies
      - /mnt/tv:/media/tv
    restart: unless-stopped
    deploy:
      resources:
        limits:
          cpus: '2'
          memory: 1G
        reservations:
          memory: 256M
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"

volumes:
  cinesort-data:
```

---

## Technical Details

| Item | Detail |
|------|--------|
| **Docker base** | Python 3.11 (Debian slim) |
| **Image size** | ~284 MB (historical measurement, revision and platform unrecorded: `docker build . && docker images`) |
| **Docker architectures** | `linux/amd64` + `linux/arm64` (multi-arch manifest) |
| **Desktop architectures** | x86_64 + arm64 (deb, rpm, AppImage) |
| **Runtime** | FastAPI + Uvicorn |
| **RAM usage (Docker / server)** | ~150 MB — Python backend only; your browser renders the UI |
| **RAM usage (desktop app)** | ~600-800 MB — the Electron shell embeds Chromium to render the UI, plus the same Python backend. Typical for Electron apps; use the Docker/web version on memory-constrained machines |
| **Desktop shell** | Electron 43 (resolved by `package-lock.json`) |
| **User** | Non-root, enforced — `PUID`/`PGID` must be numeric and non-zero or the container refuses to start (see *Container identity and permissions*) |
| **Key storage** | `~/.config/cinesort/keys.env` by default, `$XDG_CONFIG_HOME/cinesort/keys.env` with XDG override or `$CINESORT_DATA_DIR/config/keys.env` when set (takes priority) — mode `0600` |
| **Health check** | `GET /api/health` every 30 s (loopback only) |
| **API authentication** | Automatic on desktop; password sign-in on a server (or your own `CINESORT_TOKEN`) |

### Reaching CineSort over a network

This API moves files. Three rules sit in front of it, and the first one is never optional:

1. **Cross-site requests are refused.** A page on another site cannot make your browser POST a rename to CineSort, whatever else it sends. This needs no configuration and cannot be turned off.
2. **A configured token must match.** The desktop app generates one per launch and attaches it to its own window's requests, so desktop users never see or set anything. On a server it is optional: set `CINESORT_TOKEN` only if you want a fixed secret for scripts instead of the sign-in page.
3. **Without a token, this machine is served and everyone else signs in** — "this machine" judged by where the connection really comes from, not by what the request claims. A request is local only when its peer address is loopback *and* it names the server as `localhost`/`127.0.0.1`: the address is the security property (a client cannot choose it), and the name is the defence against a web page using DNS to make your browser treat an attacker's domain as `localhost`.

**Signing in.** Any other browser gets a sign-in page asking for one password. CineSort generates it the first time a sign-in is needed and prints it in its log, once (`docker compose logs cinesort | grep 'Sign-in password'`); only a scrypt hash is kept, in `config/password.json` beside `keys.env`. Change it whenever you like in **Settings → Access password** — a new password needs at least 12 characters with a lowercase letter, an uppercase letter, a digit and a symbol, and changing it signs every other device out. Five wrong passwords in a row pause sign-in for a minute. **Lost it?** Delete `config/password.json` and reload the page: a new password is generated and printed. `curl` users can `POST /api/login` with `{"password": "…"}` and send the returned token as `X-CineSort-Token:` or `Authorization: Bearer`.

**Why Docker always asks.** Inside a container, your own browser does not arrive from loopback — Docker delivers a published port's traffic from the bridge gateway (`172.17.0.1` or similar), the same kind of address every other container on the network has. The container cannot tell them apart, so in Docker every browser signs in, the host's included. Up to v1.7.1 rule 3 trusted the `Host` header alone, so any client could send `Host: 127.0.0.1` and be treated as local; that is fixed.

**On a server, that means:** `docker-compose.yml` publishes to `127.0.0.1` only. To reach CineSort from another machine, publish the port and sign in. If you would rather use a fixed secret, set `CINESORT_TOKEN` to a long random one (`openssl rand -hex 32`) and open:

```
http://your-server:8888/#token=YOUR_SECRET
```

The token is in the URL **fragment** on purpose: fragments are never sent to the server, so the secret never lands in an access log or a proxy log. The app stores it in the browser and removes it from the address bar, so a reload and a bookmark keep working. With a token set there is no sign-in page and no password.

**If something else already authenticates** — a reverse proxy with its own login — set `CINESORT_ALLOW_UNAUTHENTICATED=1`, leave `CINESORT_TOKEN` unset, and make sure that proxy is the only route to the port. Rule 1 still applies, and so does a token if you set one: the stricter setting wins, so the two together mean "token required", never "token ignored". If the proxy presents a different hostname than it forwards to, list the public origin in `CINESORT_ALLOWED_ORIGINS` (comma-separated, scheme included).

**Upgrading an existing install:** a Docker install that used the token generated by v1.7.2 gets the sign-in page instead on its first visit after upgrading, and the new password is in the log. The old `/data/config/token` file is no longer read and can be deleted. An install with its own `CINESORT_TOKEN`, or behind the proxy escape hatch above, is unchanged.

Whichever you choose, `CINESORT_SCOPE_TO_BROWSE_ROOTS=1` is still worth setting: it confines CineSort to the libraries you actually mounted instead of everywhere the container user can reach. Signing in answers *who*, this answers *how much*.

### What the path restriction covers

The roots are the libraries you mounted — `/mnt/disk1/media`, not `/mnt`. Scoping to the parent would have scoped to every other volume on the host alongside the one you mounted, which is not what mounting one library asks for. With nothing mounted and nothing configured there are no roots, and with the flag on that means nothing is permitted: it fails closed rather than inventing a root.

With `CINESORT_SCOPE_TO_BROWSE_ROOTS=1`, a path outside the roots is refused no matter how the work arrived:

| Entry point | Behaviour |
|---|---|
| The API | Both ends of every operation are checked — 403 with the roots named |
| The **CLI** | The same check, on inputs and on the destinations it generates |
| **Watch rules** | Folder and destination when the rule is saved, *and* the destination a template produced when the rule runs |
| **Undo** | Against today's roots, not the ones in force when the entry was written |
| **Scans** | Per file, not just the folder you named |
| **Sidecars and album art** | Checked where they are written, because both are paths CineSort derived rather than paths you chose |

Two details worth knowing:

- **Symlinks are judged by where they lead.** A link inside the roots pointing outside them is refused as a destination and skipped (and counted) during a scan — its real location is outside. A root that is *itself* a symlink (`/media` → `/srv/media`) works normally: the roots are resolved too.
- **A history entry from before you turned the flag on stays readable but cannot be undone** if its paths are outside the roots. The log is an audit trail; it is not a way to move files the deployment has since been told to leave alone. The refusal says so and names the paths.

The check runs immediately before each write as well as against the whole plan, so a directory swapped for a symlink between the two does not get a second chance. CineSort does not hold directory handles open across an operation, so a sufficiently determined local attacker racing the filesystem is out of scope for this setting — it is a deployment boundary, not a defence against another process on the same host that can already write to your library.

### Filenames and metadata are untrusted input

Nothing CineSort displays is assumed to be well-behaved. A filename arrives from a torrent, a NAS share or a friend's drive; a title, overview or poster URL arrives from a provider record anyone with an account can edit. Any of them can contain quotes, angle brackets, or something shaped like an HTML attribute — and this page can move your files, so a name that escaped into the markup around it would be running code with that authority.

So every name, path, title and overview is escaped for both HTML text and attributes before it is rendered (`static/escape.js`), no untrusted value is ever placed inside an inline event handler, and poster and release URLs are checked to be `http(s)` before they reach an `src` or `href`. The app document also ships a Content-Security-Policy that blocks off-origin scripts, `<object>`, `<base>` rewriting, framing and form submission elsewhere.

In practice this means a file called `Movie" onmouseover="…".mkv` shows up in the list with that name, exactly as typed, and does nothing else.

---

## Building from Source

Use Python 3.11 or later for the project environment.

Start with a fresh checkout for either build path.

```bash
git clone https://github.com/aiulian25/cinesort.git
cd cinesort
```

**Local Docker build** — prepare the ignored override once. Review the volume mounts, network binding, user IDs and optional keys before starting. Keep the local file private.
```bash
if [ ! -e docker-compose.dev.yml ] && [ ! -L docker-compose.dev.yml ]; then
    cp -n docker-compose.dev.example.yml docker-compose.dev.yml
fi
docker compose -f docker-compose.dev.yml config --quiet
docker build -t cinesort:latest .
docker compose -f docker-compose.dev.yml up -d
```

**The Python environment** — needed for the test suite and for every desktop package, because the packages ship this checkout's `.venv`:
```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock
```

**The dev-only test runner**, installed beside `.venv` rather than into it, because `package.json` ships that venv wholesale into every deb/rpm/AppImage:
```bash
.venv/bin/pip install --target .devtools "pytest>=8.0"
```

**Run the suite** before building anything — it is the same gate the release scripts enforce:
```bash
npm test
```

**Desktop build:**
```bash
npm ci   # installs exactly package-lock.json; npm install may move it
npm run build # produces .deb, .rpm and AppImage (x64 + arm64) in dist/
```

**The bundled runtime comes from this checkout's `.venv`**, so build the packages on the architecture you are shipping to — or expect the first-launch rebuild described in *The bundled Python runtime*. Each pack prints what it is shipping (`[before-pack] Bundled runtime: x86_64, Python 3.14, requirements …`) and warns when that does not match the target. Bumping a pin in `requirements.txt` means rebuilding `.venv` in the same change: the fingerprint of that file is what tells an installed app its runtime still matches.

The `.rpm` needs `rpmbuild` (`sudo apt install rpm`). On hosts with RPM 4.20 or newer (Ubuntu 26.04+, Fedora 41+), electron-builder's bundled fpm stages files where rpmbuild no longer looks and the rpm targets fail with `File not found: …/BUILDROOT/…`. Install a current fpm with `gem install --user-install fpm`; `npm run build` uses it automatically when it is present.

### Tracked resolutions

Two lock files are tracked, and a build reads them rather than re-resolving:

- **`package-lock.json`** — the JavaScript build chain (Electron, electron-builder and everything under them). Nothing here ships to a user: `package.json` packs only `electron/**` and `app/**`. It is tracked so the versions a build resolved are reviewable in a diff instead of in somebody's `node_modules`. Install with `npm ci`, which installs exactly the lock, rather than `npm install`, which may move it.
- **`requirements.lock`** — the Python tree the Docker image runs, resolved *inside* `python:3.11-slim` (the image default, not the developer's interpreter — they do not resolve alike) and pinned with every sha256 PyPI publishes for each version, so one lock installs on x86_64 and aarch64. The image installs it with `pip install --require-hashes`, which fails the build rather than accept a substituted file. `requirements.txt` stays the human input: four direct pins. After changing it, regenerate with `python3 tools/gen_requirements_lock.py` (needs docker and network) and review the diff.

### The release gate

```bash
npm test          # the whole suite: pytest + node --test
npm run release   # verify → build → verify:desktop → release:sign → docker:release → gh:upload
```

**Publishing cannot skip the suite.** `docker:release` and `gh:upload` each carry an npm `pre` hook that runs `npm test` first, so the gate holds even when a half-finished release is finished one command at a time — which is how an ungated upload used to happen. A failing regression stops the push before anything reaches Docker Hub or a GitHub release.

**Check built packages locally** with `npm run verify:desktop` before signing or uploading. Install `dpkg-deb`, `rpm2cpio`, `cpio` and `unsquashfs` first. The check extracts the six current-version packages in disposable folders. It reports each package’s Linux architecture, Python version, installed dependencies and differences from `requirements.lock`. The baseline for both targets is the same set of pinned versions, with native wheels for the target Python and CPU. The report lists interpreter bootstrap tools separately. A matching version list does not prove wheel provenance.

Drift is advisory during rollout. Use `npm run verify:desktop -- --strict` to fail on drift. Missing packages and failed native smoke checks stop the command in either mode. The smoke check starts the packaged Python CLI and backend, checks the exact CLI version and requires a healthy response on a private loopback port. It runs only for the host architecture and needs the interpreter used to build the package. To check a single native build, append `-- --arch x64` or `-- --arch arm64`. This does not install packages or test the graphical window. Run the check on both architectures before release.

`npm run verify:images` builds disposable Docker images for both release platforms with Python 3.11 and checks health and CLI version before the registry build. It requires a Docker host that can run both architectures. These validation commands never upload artifacts.

CI runs on pushes to main, pull requests and manual dispatch. The workflow defines native x64 and ARM64 desktop jobs and image checks for Python 3.11, 3.12 and 3.13. It runs the regression suites, lists the Python pins and runs production and build-chain JavaScript advisory checks. Python advisory scanning remains manual.

---


### Signing releases (maintainers)

Turning signing on is a one-way step for every desktop install that receives the build, so it is deliberate:

1. Generate an Ed25519 key **somewhere that is not this repository or GitHub** (a password manager's secure note, an offline disk):
   ```bash
   openssl genpkey -algorithm ed25519 -out cinesort-release.pem
   openssl pkey -in cinesort-release.pem -pubout
   ```
2. Paste the **public** key (the second command's output) into `RELEASE_PUBLIC_KEY` in `electron/updater.js`, and release that build — signed, because:
3. From then on every release is signed by `npm run release` through `npm run release:sign`, with `CINESORT_SIGNING_KEY` set to the private key's path. `tools/sign_release.js` **refuses** to let a release go out unsigned once a key is embedded, and refuses a key whose signatures the embedded one would not accept — both would otherwise surface as every desktop install silently failing to update. `gh:upload` attaches the `.sig` files.

Losing the private key means installed apps can no longer verify an update, so they will refuse it; recovery is a manual reinstall of a build with a new public key. Keep a backup of the key where you keep other irreplaceable secrets.

## Contributing

Run `npm test` before opening a pull request — it is the same gate CI and the release scripts use. Frontend regressions alone run with `node --test tests/frontend/*.test.js` (Node.js 18 or newer). The lifecycle suite executes the application handlers with a simulated DOM, controlled timers, and delayed HTTP replies; it does not access media files or replace a full browser smoke test. The Python suite also runs it through `tests/test_frontend_lifecycle.py` when Node.js is available.

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/my-feature`)
3. Commit your changes
4. Open a pull request

### Checklist before a change lands

Most of these are enforced by a test, which is the point — the ones that are
not say so.

| When you… | Also do this | Enforced by |
|---|---|---|
| change anything | run `npm test` | `pregh:upload` / `predocker:release` refuse to publish without it |
| add a test file | add a row for it in `tests/README.md` | `test_release_gate.py` |
| add or change a template token | `.venv/bin/python3 tools/gen_token_table.py --write` | `test_formatter.py` re-runs the generator and compares |
| change `requirements.txt` | `python3 tools/gen_requirements_lock.py`, and rebuild `.venv` | `test_release_gate.py` compares the two; the runtime fingerprint uses `requirements.txt` |
| change the JS dependencies | commit the regenerated `package-lock.json` | `test_release_gate.py` checks it matches `package.json` |
| release a version | bump all four version files | `test_version.py` |
| state a version or size in `README.md` | derive it, do not recall it | `test_docs_consistency.py` for Electron and Python base versions and agreement between historical size labels |
| claim code came from somewhere | record it in `docs/PROVENANCE.md` | `test_docs_consistency.py` |
| touch the container entrypoint | run `tests/test_entrypoint.sh` | CI's `image` job; it is not part of `npm test` |

Provenance and licensing questions are tracked in
[docs/PROVENANCE.md](docs/PROVENANCE.md), including the ones that are still
open. No test can settle those.

---

## License

MIT License — see [LICENSE](LICENSE) for details.

---

## Changelog

### v1.8.0

**A reliability release: every file operation is journalled, Undo refuses what it cannot prove, and the settings you used to set in the launcher are in the app.** It follows a module-by-module review of v1.7.3; most of what changed is behaviour at the edges — an interrupted rename, two writers on one library, a damaged store, a provider that is down — rather than new screens.

**Read this first.** CineSort now requires **Python 3.11 or later**; the deb and rpm declare it and the Docker image refuses to build on anything older. Update the browser page and the server together (reload the tab after upgrading), because a Replace approved by an older page is ignored. Before upgrading, stop every writer and back up the history file together with `journal.jsonl`.

- **Each operation is journalled at its own boundary.** `journal.jsonl` beside the history file records an operation before it touches a file and again when it is done. Moving a previous file aside, restoring it after a failed upgrade and each album image get their own records, and an interrupted row is reported on the next start instead of being forgotten.
- **Undo checks the file, not the name.** Undoing a copy, reflink or hard link requires the original to be unchanged and verifiable; otherwise the destination stays where it is. A failed final rename keeps its staged file and offers **Copy recovery path** in Results and History; the CLI and API report `failure_phase` and `retained_path`.
- **One library, one writer at a time.** Rename, recovery, Undo and clearing history take a lock file in the data directory, so the CLI and the app no longer interleave. On filesystems without `flock` CineSort warns and continues.
- **Replace is approved for exactly what you reviewed.** The approval covers that action, source and occupied destination; changing the plan, resuming a session or changing either file asks again. **Rename (in-place)** never overwrites a different occupied name.
- **History can be exported and reapplied.** **Export CSV** adds an `outcome` column (`success`, `partial`, `failed`, `noop`, `undone`), and Re-apply shows full paths and uses the recorded action, folder, subtitle tag and suffix.
- **Settings → Matching & performance.** Five controls, including the review thresholds and the watch interval (2 to 86400 seconds), are saved as one checked configuration instead of launcher environment variables.
- **Damaged or unknown stores are kept, never overwritten.** Malformed remembered matches, aliases and episode orders are skipped while healthy entries load, and anything a save would drop is first copied to an owner-only `.recovery-` file. Unreadable `profiles.json` or `prefs.json` refuse saves until repaired.
- **Episodes and anime.** A run such as `E01E02` without a season must fit exactly one season; absolute numbers are held with the missing season named when an earlier season failed to download; an episode CineSort cannot place opens the picker directly.
- **Films in parts.** `CD1`, `Part1`, `pt2`, `Disc 1` and `Disk 2` are detected and exposed as `{part}` / `{partN}`, so two halves of one film no longer collide on one destination.
- **Music.** The MusicBrainz UFID identifies the recording and Picard's Release Track Id is used only for edition matching; a clearly conflicting tagged title holds the match for review. **Use this release** applies to that group alone.
- **Providers.** A provider asking for more than five seconds of waiting defers new requests to that provider for the running process and reports the remaining delay; cached answers and other providers stay available. Automatic film matching asks TMDb and OMDb concurrently.
- **Desktop runtime and CLI.** `cinesort-cli` and `--cli` choose the Python runtime the same way the window does, so a machine whose window works has a working CLI; the deb and rpm install the launcher themselves. The bundled runtime is proven against its manifest once and cached.
- **Updates.** The AppImage keeps `CineSort.AppImage.backup` until the new build has started and puts it back if it does not. Settings tells a disabled or failed check apart from a confirmed current version.
- **Keyboard.** `Shift+F10` or `Menu` opens every action for the focused file.
- **Limits that say so.** An oversized selection fails before metadata detection, on the CLI too; an inventory past 50,000 files is marked incomplete; names are shortened to fit the 255-byte limit including conflict markers.
- **Docker.** The entrypoint repairs ownership of its private directories, known stores and locks only — other files on the volume are left alone.

### v1.7.3

**Matching that holds back when it is not sure, large libraries that stay fast, and a sign-in page.** A match is now *confirmed*, *for review* or *unmatched*, and only confirmed matches rename by default — measured on 46 test files, wrong automatic renames went from 14 to 0. Films, episodes and albums are matched with more of the evidence a name carries (ids, years, episode titles, sidecars, folders), one file can be corrected on its own, and TMDb's alternate episode orders can be used directly. Reviews of thousands of rows open, scroll and plan quickly. A browser on another machine now signs in with a password instead of a token address.

**Read this first if you use Docker or reach CineSort from another machine.** The token address generated by v1.7.2 is replaced by a sign-in page: on the first visit after upgrading, the container prints a generated password once in its log (`docker logs cinesort`), and you can change it in Settings → Access password. A `CINESORT_TOKEN` you set yourself keeps working as before.

- **Security hardening from a scanner pass.** The page no longer allows inline script at all: its `Content-Security-Policy` is now `script-src 'self'`, with the row and dialog handlers declared in `data-on-…` attributes and the theme bootstrap moved to its own file, so an injected fragment cannot bring script with it. Every response — stylesheets, scripts, images, JSON and refusals, not just the page — now carries `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and `Cross-Origin-Resource-Policy: same-origin`. The build chain moved to electron-builder 26 with three transitive packages pinned to their fixed releases, which clears every `npm audit` advisory (none of them ever shipped: nothing under `node_modules` is packaged). CI actions are pinned to commit hashes instead of movable tags.
- **Remembered file matches follow the library, not the mount point.** A remembered match was found only at the exact path it was stored under, and only while the file kept its inode — so the same library seen at `/media/tv` in Docker and `/mnt/nas/tv` on the desktop, or a network share after a remount, was never recognised. A file is now recognised by its name, size and modification time (to the second) wherever it is reached from, and `matches.json` can be copied from one install to another. A file with the same name but another size or time is still a different file. If stored matches for one file identity disagree about the film, show, episode range or episode order, CineSort looks it up again at a new location. A compatible match at its original path remains usable.
- **Refreshing a TMDb episode order no longer switches the show to it.** In the Episode order dialog, *Refresh* on an order you had imported also made it the order in use — even when you had chosen a different one, such as an order you made by hand. Refresh now only updates the stored copy; the order in use changes when you pick one. The button says whether the copy is in use.
- **A library folder is never mistaken for a title.** A film whose title is a single digit, sitting directly in `Movies` or `Films`, was named after the folder: `Movies/9.2009.mkv` became "Movies". It is now "9" (2009). A short title that carries its own year keeps its place when its folder says something else (the folder is kept as an alternative), and a bare `7.mkv` inside `Se7en (1995)` still takes the folder's title, with its own kept beside it.
- **Every held match says why, in words, to every caller.** A match that was merely too weak came back with a reason code and no sentence, so `cinesort match`, `cinesort rename` and API clients had nothing to show for it; each result that is not confirmed now carries `decision_reason` ("Confidence 0.38 is below the review threshold 0.60."). `cinesort match` no longer prints a held suggestion with the same tick as a match it would act on — it is marked `?` with the reason — and `cinesort rename` lists the files it left in place and why (`held_files` in `--json`).
- **Very large reviews open and scroll instantly.** Every row of a review used to be on the page: 10,000 files took about a second and a half to build and lay out, in both panes. Above 200 files, each pane now holds only the rows in view plus a small buffer, and fills in as you scroll (10,000 rows: about 8 ms to draw, 34 rows on the page). Nothing else changes: selection, Rename, the plan, export and keyboard navigation still work on every file, an off-screen row is scrolled into view before it is focused or edited, both panes stay side by side, and screen readers are told each row's position and the total.
- **Large reviews stay responsive while you work in them.** Every change — one ticked box, one corrected episode, a plan that came back identical — used to rebuild both panes from nothing. Only the rows that actually look different are now redrawn, so the scroll position, the keyboard focus and a name being typed are left alone, and a plan that changes nothing redraws nothing. With 2,000 rows in Chrome, redrawing an unchanged right pane went from 150 ms to 35 ms and a plan refresh from 141 ms to 78 ms.
- **Large reviews plan faster and ask the disk far less.** Planning 2,000 rows made about 22,000 filesystem calls, plus 8,000 for the free-space forecast: every row resolved its source path even with path scoping off, every destination was looked up inside folders that did not exist yet, and every file asked which disk its destination folder was on. One plan now checks a missing folder once and a destination folder's disk once (360 and 2,199 calls for the same 2,000 rows). Nothing is carried from one plan to the next, and the checks made at rename time are unchanged. Matching no longer builds a move-only conflict list that the page immediately replaced with the real plan, and when it is built (CLI, API clients) it no longer blocks the server while it runs. If the plan cannot be checked, the page says so and Rename stays unavailable until it can.
- **Albums are matched as albums.** Each audio file used to get its own MusicBrainz search — twelve rate-limited requests for a twelve-track album — and took whichever release that search listed first, so one album could end up spread across editions. Files are now grouped into albums (by a MusicBrainz release ID in the tags, else by folder, album and album artist; `CD 1`/`Disc 2` folders belong to their album) and each album is looked up once: one request when the files name the release, two otherwise. Every file is then checked against that edition before it is named from it. When several editions of different lengths fit and nothing says which, the Choose-release dialog opens once for the album and its tracks are still matched one by one meanwhile. Single tracks, and albums that do not check out against one edition, are looked up per file as before.
- **Choosing an album release checks each file before placing it.** A disc and track number used to be accepted without another look, so tags copied from the wrong file, or a rip numbered against a different edition, renamed a file as a track it was not. A MusicBrainz recording ID in the file now outranks its track number, and the chosen track is checked against the file's tagged title, the track's own artist (so compilations work) and, for FLAC, its length. A disagreement is shown in the dialog and the file is held until ticked. A file with no disc number is no longer assumed to be on disc 1 of a multi-disc release, and when several files land on one track all of them are flagged, not only the later ones.
- **Renamed files can be remembered, so an organized library is not looked up again.** With *Remember what renamed files were matched as* switched on in Settings (off by default; `CINESORT_REMEMBER_MATCHES=1`), a successful rename records which film or episode the file was. Scanning that file again later — after a restart, or offline — names it from that record without asking a provider, including under a different template. A file that has been replaced, an episode order activated since, an ID in the name that says otherwise, a changed language, an undo, or forgetting the title's remembered choice all mean a normal lookup. Kept on this machine only, in `matches.json` beside the other settings: at most 5,000 files for a year, with no synopsis, artwork or key. *Look up again* on a row and *Forget all remembered matches* in Settings drop it; a problem with the file never affects a rename.
- **One wrongly numbered file can be corrected on its own.** Right-click a series row and pick *Choose episode…*: the show's episodes are listed and can be found by number, date or title. Tick the episode the file really is, or the run of episodes a multi-part file holds, see where it would go, and apply it. Only that file (and its subtitles) changes; the rest of the season, the remembered title and the show's episode order are left alone. The choice stays with the file through re-matching, template changes and a saved review, is dropped if the file is replaced, and can be reverted to the detected numbering. Episodes that are not one continuous run in one season are held with the reason.
- **Episode orders published by TMDb can be used without building a CSV.** The episode-order dialog now lists the DVD, absolute, digital and other orders TMDb has for the show. Each is previewed against the show's files in the review — how many it covers, which would be renumbered, where the files' own episode titles agree, which would be held — and the one the titles speak for is pointed out. Nothing changes until an order is chosen; it is then stored like any other order (with the TMDb group it came from), can be refreshed or switched off, and only that show's rows are matched again. A hand-made order of the same name is never replaced, and the CSV import is still there for shows and providers with no published order. History now records which order and version named a file, which it was meant to and did not.
- **A quiet watch folder is cheap to poll.** Every poll used to parse every file's name and folders, open every audio file for its tags and read sidecars, and only then ask whether anything was new. A poll now lists the files and checks which version of each is there; only files that have settled and are not already decided are examined further. A destination inside the watched folder is no longer walked at all. A provider that fails to answer is retried with backoff instead of the file being left until restart, a file that changes while it is being looked up is left for the next poll, and a mount that disappears no longer makes the rule forget what it has organized.
- **Different titles in one batch are matched side by side.** Each title used to wait for the one before it. Up to four are now looked up at once, sharing a per-provider request limit, and the rows and questions still come back in the order the files were given. A provider that rejects the API key is asked once per match instead of once per title, one title's provider error is no longer shown as the reason on another title's row, and cancelling stops new titles from starting while every file still gets a row.
- **Films are looked up on TMDb and OMDb at the same time.** OMDb's search used to wait for TMDb's to finish. The candidates are still listed in the same order whichever answers first, and one provider failing, timing out or being rate-limited leaves the other's answer usable. A rate limit that asks for a wait longer than five seconds is no longer shortened and retried: that provider is skipped for the lookup and reported.
- **Repeat matches of large batches no longer ask the providers again.** The response cache held 256 entries of any kind and dropped the oldest first, so a 300-track batch pushed out its own first tracks and matching it again made 300 requests. It is now two bounded stores — small lookups, and whole seasons or releases — that keep what was used most recently within a memory budget, and a running match keeps its own answers until it finishes. Two lookups for the same thing at the same moment share one request, and a settings change lets active requests finish without storing late answers in either the shared cache or the running match. `CINESORT_CACHE_TTL=0` still turns caching off.
- **Episode titles in filenames are used as evidence.** If a file is numbered as one episode but its title is plainly another's — `S01E02` titled "Health Care" when S01E02 is "Diversity Day" and "Health Care" is S01E03 — the match is held and the row names both; right-click it for "Use the episode its title names". The number in the name is never changed silently, and generic titles such as "Pilot" are ignored. CineSort compares episode titles for up to three lookalike shows. It picks one automatically only when the comparison is complete and at least two distinctive titles identify that show alone. More candidates or missing season data leave the choice to you, with the available evidence shown.
- **The AcoustID key is now actually saved.** Settings sent it, and the server ignored it and still reported success, so the key never reached `keys.env` and "Identify from audio" stayed off. Saving, keeping it on a blank field, and Remove now work as they do for TMDb and OMDb. If you entered a key before, enter it once more.
- **A busy MusicBrainz is waited out, and explained.** When MusicBrainz sheds load it answers 503 and says when to come back; CineSort waits up to five seconds per retry and retries at most twice. Longer waits defer subsequent tracks until the requested time. If it is still busy, the row says the problem is on their side and that there is nothing to change — MusicBrainz needs no key.
- **Searching and choosing between results is more careful.** A title is no longer searched for by its first word alone ("The"), and a sequel number or region is never dropped from the search, so `Iron Tide 3` is not matched to the first film when the third is missing. If the first search returns nothing that resembles the title, a shorter query is tried before giving up — at most four queries per title. When a TV search returns several shows, CineSort now picks the one that is clearly the title without asking, and still asks when two are the same or nearly so; for films, a near tie is asked about as well as an exact one. The candidates in that dialog are listed best first with how well each fits, and a match chosen from several shows what it was chosen over.
- **Sidecar ids are read back.** When a film has a `.nfo` with its own name beside it, or an episode sits under a show folder with a `tvshow.nfo`, CineSort reads the TMDb and IMDb ids from it and looks the record up by id, as it does for an id in the filename. Only those two places are read — a folder-level `movie.nfo` is ignored, because it cannot say which film in a folder it means — and only small, ordinary, well-formed files inside the allowed folders. A sidecar that disagrees with an id in the name holds the match and says so. In a watch folder, adding or correcting a sidecar makes a held file be looked at again. Scanning never writes or downloads anything.
- **Ids in names are used.** `[imdbid-tt0133093]` and `[tmdbid-603]` — the hints CineSort's own templates write — as well as `{imdb-tt0133093}`, `{tmdb-603}` and a bare IMDb id are now read from the filename or its title folder, and the record is fetched by that id with no title search. The usual checks still apply: the episode has to exist and the year has to agree. Files of one title that carry different ids are matched separately. If the id is contradicted by its folder, by the kind of file or by a remembered choice, the match is held; if the id cannot be looked up, the title search's answer is offered as a suggestion.
- **Detection keeps more of what a name says.** A film whose title is one letter or all digits (`X.2022.mkv`, `1984.mkv`) is no longer named after the folder it sits in. A file with a generic name (`Heat (1995)/movie.mkv`) takes its title and year from the nearest title folder, skipping library roots and quality folders. A year is borrowed from a folder only when that folder names the same title (`Severance (2022)/Season 01/Severance.S01E01.mkv` → 2022). The episode's own title is now read from the filename and kept with the file, without changing what is searched for.
- **Matching a TV episode no longer downloads the whole series.** For a file that names its season and episode, CineSort now asks TMDb for that season only, and gets the show's IMDb id in the same request as the show itself: three requests for one episode of a 30-season show, down from 33. A file named by date or by absolute number still loads the full episode list, because nothing less can place it. If you switch a reviewed batch to a template that uses `{absolute}`, rows matched without it ask to be matched again.
- **Two different films with the same title and year are no longer treated as one.** Candidates used to be merged on title and year, so the first one listed won silently. They are now merged only when they are the same record, or a TMDb and an OMDb entry that share an IMDb id. When different films are level at the top, CineSort asks once for the group; each choice shows its provider and id, and `cinesort` prints the `--movie-source` to pass with each id. With both TMDb and OMDb configured this costs one extra TMDb request per film, to check the IMDb id.
- **A film from a different year is no longer renamed as the one you have.** When the file's year and the matched record's year are more than one apart — `Heat.1995.mkv` against the only result, Heat (1986) — the match is shown as a suggestion with both years and is not renamed until you pick the right record. A one-year difference is still treated as the same release, and a record you pick by id is accepted whatever its year. For series, only a year that belongs to the show's name (before the episode marker, or from its folder) is compared with the premiere year; a broadcast date or a year after the episode marker no longer counts against the match.
- **Air dates and multi-episode files are checked in full.** A file named by date is matched only when exactly one episode fits — the exact date first, the day either side only when nothing aired on the date itself. Two episodes on one day, or one on each neighbouring day, are left for you to choose, and a date nothing aired near is no longer turned into the first episode. A multi-episode file (`S02E04-E06`) is named as a range only when every episode in it exists; under an active episode order the range is written with its aired numbers.
- **An episode that does not exist is no longer swapped for one that does.** A file naming a season and episode the show lacks — `S02E07` when season 2 has four episodes — used to be matched to the same number in another season, or to the pilot. It is now left unmatched and the row says exactly what is missing. The same applies to an absolute number past the end of the show and to an episode-order entry that points at an episode the show lacks.
- **A suggestion no longer renames by default.** Every match now carries a decision — confirmed, review or unmatched — and its reasons, and the page, watch folders and the CLI all act on that one answer. In the page, matches between 40% and 60% used to arrive checked; they now arrive unchecked, and ticking the row is what includes it. A match held for anything other than its score cannot be renamed until it is corrected, even through "select all matched". `cinesort rename --min-confidence` can lower the score floor but cannot release such a match. A subtitle is held together with its video instead of being matched again on its own. Imported plans arrive as suggestions.
- **A sign-in page replaces the generated token address.** A browser on another machine (and, in Docker, every browser) is asked for one password. CineSort generates it on the first sign-in and prints it in the log once; change it in **Settings → Access password**, where a new one must have at least 12 characters with a lowercase letter, an uppercase letter, a digit and a symbol. Changing it signs every other device out. The desktop app, an install with its own `CINESORT_TOKEN`, and one behind `CINESORT_ALLOW_UNAUTHENTICATED=1` are unchanged. See *Reaching CineSort over a network*.

### v1.7.2

**A security release. If you run CineSort in Docker, update.** It fixes a flaw that let a client on the network act on your files without a token, and eleven other problems found by an adversarial review of v1.7.1.

**Read this first if you use Docker.** The container now **generates an access token on its first start** when you have not set `CINESORT_TOKEN`. It keeps the token in `/data/config/token` and prints the address to open, once:

```bash
docker compose logs cinesort | grep '#token='
```

Open that address and the page remembers the token from then on. Until you do, the API answers 401 with instructions. Lost it? `docker exec cinesort cat /data/config/token`. Prefer your own secret? Set `CINESORT_TOKEN`. Behind a proxy that authenticates for you, `CINESORT_ALLOW_UNAUTHENTICATED=1` still works. **The desktop app needs none of this.**

**Fixed**

- **A client could claim to be local, and was believed.** Without a token, CineSort served only "this machine" — but it decided that from a header the client writes. Any client that could reach the port could send a forged one and rename, copy or delete files. Local now means the connection really comes from this machine *and* names it so. Inside a container your own browser does not arrive from loopback at all, which is why Docker now always has a token. The desktop app was not affected: it has always used a per-launch token.
- **The token no longer appears in the access log** when it is sent in the address (the desktop app's history export does this).
- **Setting both a token and the proxy opt-out no longer switches the token off.** The stricter setting wins.
- **One oversized request can no longer stall the server.** A batch holds at most 50,000 files and a request at most 97 MB, and the per-file work runs after the one-job-at-a-time check, off the event loop. Measured under a maximum batch, the health check answers in about a quarter of a second, down from 3.4 seconds with no limit at all.
- **Episode orders no longer rename `S01E12` by an absolute-numbered row.** A map that speaks only in absolute numbers now leaves an explicitly numbered file for review, as documented, instead of renaming it to the wrong episode.
- **Settings no longer lose writes when two CineSort processes save at once** — the server and the command line, or two containers sharing `/data`. On storage supporting file locks, keys.env, profiles, preferences, remembered matches and episode orders now take a lock that holds between processes. Other running processes pick up saved configuration on restart. Failing to remember a pick can no longer fail a whole match.
- **Folders inside a library root that is itself a symlink can be opened** in the browser.
- **The arm64 desktop packages ship a native arm64 runtime**, so they start offline. They used to rebuild it from the network on first launch.
- **The package installer runs only interpreters owned by root**, never a `python3` an ordinary account could have placed in a writable folder.
- **Writes go through the folder that was checked**, so a symlink swapped in between cannot redirect them.

**New, for maintainers:** desktop releases can be **signed**. A build that embeds a release public key installs an update only when it carries a valid signature, checked before the download. This release ships without a key, so updating works exactly as before; see *Signing releases* in the build section.

### v1.7.1

Three corrections to v1.7.0. No new features, and nothing in your library or history is touched.

- **The path restriction now means the library you mounted, not the folder it sits in.** `CINESORT_SCOPE_TO_BROWSE_ROOTS=1` confined CineSort to `/mnt` and `/media` — which, on a host where those hold several volumes, meant every other volume as well as the one you mounted. The roots are now read from the kernel's mount table at whatever depth you mounted them, so `-v /srv/tv:/mnt/disk1/media` makes `/mnt/disk1/media` a root and nothing else under `/mnt`. A library that is a plain directory rather than a mount still counts; with nothing mounted and nothing configured there are no roots, and the flag then permits nothing rather than inventing one. `CINESORT_BROWSE_ROOTS` now **replaces** the discovered list instead of extending it — naming the boundary should not widen it. The browser's shortcuts list your libraries instead of two parent folders.
- **The image no longer creates an anonymous `/media` volume.** `VOLUME ["/data", "/media"]` made Docker create one on every run whether you mounted anything there or not, which left dangling volumes behind and — because the kernel then reported `/media` as a mountpoint — reinstated the broad root above. Only `/data` is declared now. **If you have been running CineSort in Docker, `docker volume prune` will clear the leftovers.** Mounting your library *at* `/media` still works and still makes it your root, because then you did mount it.
- **Module headers no longer claim an origin the code does not have.** Four modules carried "ported from" headers that were inaccurate wording rather than a record of anything copied; they now describe what each module does. `docs/PROVENANCE.md` records that the detection, matching, formatting and rename logic is original work, and its redistribution inventory (section 2 — what actually ships inside the packages, and under which licence) is unchanged and still the part a packager needs.

Also recorded rather than changed: bundling `fpcalc` into the Docker image was built and measured, then refused — it costs 204 MB (284 MB → 488 MB), puts GPL-2+ binaries inside an otherwise MIT image, and adds 85 HIGH/CRITICAL CVEs with no fix upstream (49 → 134) in media-codec parsers. The reasons and both ways to add it yourself are in the README.

### v1.7.0

**A correctness release.** Thirty-one defects found by a full audit of the repository, and twelve new features. Every item was reproduced before it was fixed and verified at runtime afterwards; nothing here is a refactor for its own sake.

**Read this before upgrading a server or container.** Two defaults changed, and both will stop an existing deployment that relied on the old ones:

- **Docker publishes to `127.0.0.1` only, and the API now requires a token from anywhere else.** This API browses and moves files in your mounts, and it was reachable by anything that could route to the port. If you reach CineSort from another machine, set `CINESORT_TOKEN` to a long random secret (`openssl rand -hex 32`), publish the port explicitly in `docker-compose.yml` (`"8888:8888"`), and open `http://<host>:8888/#token=<the secret>`. Behind a proxy that already authenticates, set `CINESORT_ALLOW_UNAUTHENTICATED=1` and list the public origin in `CINESORT_ALLOWED_ORIGINS`. Cross-site requests are refused in every configuration. **The desktop app needs none of this** — it issues its own token per launch.
- **`PUID=0`/`PGID=0` now stops the container with an explanation.** This app moves and deletes files, and running it as root was being accepted silently. If root is genuinely what you want, set `CINESORT_ALLOW_ROOT=1` as well. Non-numeric ids are refused for the same reason, instead of falling back to `1000` and writing files your host account cannot read.

Nothing changes for the desktop packages, and no stored data or history is migrated or rewritten.

**Your files could be lost or misplaced — these are the ones that mattered**

- **Undo checks what it is undoing.** It used to act on a remembered path: if the file there had since been changed, replaced or deleted, undoing a copy deleted the only remaining data. Every operation now records the destination's identity (inode, device, size, modification time) and undo refuses anything that no longer matches. A rename that moved nothing is recorded as such, so undoing it can no longer delete the original.
- **Collisions are checked where the file is actually written.** The old check ran when the plan was built; anything appearing in between — another CineSort, another program, two rows of the same batch — was overwritten. The check now happens at the mutation itself.
- **Whole batches are validated before any file moves, and each operation is journalled durably.** A crash mid-batch used to leave no record of what had already happened; the journal is written and flushed before each step, so an interrupted rename is recoverable.
- **A partial copy is no longer left behind as if it succeeded.** A copy that fails halfway, or a move whose companion link the filesystem refuses, now says exactly what is on disk and what is missing.
- **The plan you see is the plan that runs.** Preview, the conflict list, dry-run and execution are produced from one validated plan object rather than being recomputed separately and drifting apart.
- **Template separators can no longer be swallowed by metadata.** A title containing a `/` used to create directories; filename validation is now shared by every path that builds a name.

**Who and what can reach your files**

- **An explicit trust boundary.** The API is an authority over your filesystem, and it is now enforced as middleware ahead of every route rather than per-endpoint: cross-site requests are refused, and an optional token decides who may call it at all. A new endpoint cannot be left out by accident.
- **The desktop shell authenticates its own backend**, restricts where the renderer may navigate and what it may ask for over IPC.
- **One path policy, at every entry point.** `CINESORT_SCOPE_TO_BROWSE_ROOTS` used to be checked in the HTTP request models only, so the CLI, the watch loop, undo and sidecar writes all ignored it. The policy now lives in one place and the filesystem primitives ask it directly. It remains off by default.
- **Filenames stopped being escaped for the wrong context.** Text escaping was being placed inside HTML attributes; the UI now has one escaping policy, loaded before anything renders.
- **Configuration holding secrets is created privately from the first byte** — owner-only through the whole write, under an unpredictable temporary name, flushed before the rename.
- **Update staging verifies before it installs** and recovers when it cannot.

**Matches that are right, or honest about not being**

- **A show's identity is scored before an episode match is called certain.** An exact `S01E01` exists in every series, so finding one says nothing about whether this is the right show.
- **Absolute episode numbers are no longer renumbered from an incomplete season list.** A season that failed to download shifts every number after it; such files are now held with the missing season named instead of being renamed confidently.
- **Consecutive multi-episode names are parsed before single episodes**, and bare numbers are read in their folder's context.
- **Subtitles are associated with a unique video in the right directory**, not with whatever shared a stem elsewhere.
- **Remembered picks are scoped to the title, year and media type.** One answer for a title used to apply to everything sharing the name — a pick for a 2010 film was applied to a 1955 file, and a movie alias routed a same-named episode into movie matching.
- **The unattended confidence floor is enforced**, and a watch rule reports a meaningful ready state.
- **Provider failures read the same way everywhere**, and CLI JSON output stays machine-readable when one occurs.
- **Settings are validated as one coherent configuration** rather than field by field.

**Names and picks that were quietly wrong**

- **A film whose title is also a release tag now keeps its name.** `Hybrid`, `IMAX`, `Extended`, `Remastered` and `Proper` were stripped as noise, which emptied the title — and detection then fell back to the *parent folder*, so `Movies/Hybrid.2007.1080p.mkv` was searched as a film called "Movies" and matched something unrelated with confidence. A title that merely contains a release tag still loses it.
- **`--show-id` works without `--show-name`.** The id alone fell through to a title search, so the override did nothing — silently, which is the worst way for an override to fail. The same gate blocked the one case the override exists for: recovering from a wrong media-type detection.
- **Re-planning keeps subtitle language tags.** A subtitle is named from its video's metadata, so editing the template rendered a *video* name and dropped `.en` — the tag a media server picks the track by, and the only thing telling two subtitles of one episode apart.
- **Re-planning keeps joined multi-episode titles.** An `S01E01E02` file re-rendered with only the first episode's title, so a template edit produced a different name than the review had shown.
- **A request carrying only file paths no longer fails the whole batch.** Scripted and command-line callers that sent paths without the scanner's detection fields got a 500 for every file in the request, not just the incomplete one.

**New: before you change anything**

- **Library inventory** — a read-only look at what is in a folder and what looks wrong with it: broken symlinks, orphan subtitles and artwork, names detection cannot read, and files out of step with their neighbours. It opens no media file and writes nothing. Findings filter by kind and can be sent into the normal review. It will not claim an episode is missing — that needs a provider call per show and is wrong about specials and regional orders.
- **Byte-identical duplicates** — reads the whole file, and only files that share a size with another, telling you how much it would read before reading it. Nothing is ever deleted.
- **Capacity forecast** — a strip above **New names** saying what the batch would write and what is free where it lands. A same-filesystem move writes nothing, and it says so; a destination that cannot answer is shown as unknown, never as fine; a mountpoint that is not mounted is named.
- **Technical media properties** — what the file *is*, next to what its name claims (`the name says 1080p, the file is 720p`). Needs `ffprobe`, which is detected rather than bundled.

**New: decisions that survive**

- **Saved reviews** — the scan and the match are repeatable; the review was not. Every correction, remap, manual name and selection can now be saved and resumed, and a file that moved or changed since comes back held.
- **Portable plans** — export a reviewed plan and import it elsewhere, placing correctly under a different root. Paths that escape the root are refused, and consent cannot arrive inside a file.
- **Named organization profiles** — a whole set of template, action, destination and options, saved and switched in one step.
- **Compare two candidates side by side** — for remakes and same-named reboots, where two cards reading identically is how the wrong season gets renamed. A field a provider does not publish is labelled, never blanked.
- **Alternate episode orders** — anime and DVD releases are numbered in an order the provider does not publish. A named map of source position to aired episode is stored per show, versioned, and applies only once activated for that show. A map that contradicts itself is refused when you save it; a position it does not mention is held rather than guessed. The CLI and watch rules honour it too.

**New: music**

- **Embedded tags are read as evidence** — the artist, album, track and disc inside the file, which for most libraries are more reliable than the filename.
- **Choose the release** — which edition and disc layout, because that is what decides the album artist and the track numbering.
- **Acoustic identification** — optional, for files whose names and tags say nothing. Needs `fpcalc` and an AcoustID key; both are detected rather than bundled.

**Build, packaging and documentation**

- **Reproducible dependencies.** `requirements.txt` is pinned, `requirements.lock` pins the transitive tree with hashes, `package-lock.json` is tracked, and the Docker image installs from the lock and refuses unhashed files. A release cannot be cut from an unlocked tree.
- **Continuous integration**, running the same gates as the release, so a change cannot be green here and red there.
- **The correct Python runtime for every desktop architecture** is shipped and validated, and the Docker container validates its identity and persistent directories before starting.
- **Documentation is derived, not recalled** — versions, sizes and runtime claims in this README are checked against the tree by tests, and `docs/PROVENANCE.md` records where the project's inputs come from.
- **Accessibility** — complete modal keyboard semantics and readable text contrast throughout.
- **Preferences no longer overwrite what you are typing.** A late synchronization used to replace edits in progress.
- **Browsing handles large directories** without holding the server, and understands music.

### v1.6.1

A packaging fix for the desktop app on Linux; nothing changes for Docker.

- **First launch no longer fails on Debian, Ubuntu and derivatives** without `python3-venv`. When the bundled Python environment doesn't match the system's Python, CineSort builds its own — which needs `ensurepip`, and Debian ships that separately from `python3`. Without it the setup failed and the dialog blamed the internet connection. The `.deb` now depends on `python3-venv` and the `.rpm` on `python3-pip`, so the package manager installs it.
- **A clear message when it's still missing** — the AppImage can't declare dependencies, so CineSort now checks before building the environment and names the exact package to install for your package manager (apt, dnf, zypper, pacman).
- **The manual recovery steps no longer install a broken combination.** They used to `pip install` packages by name, which could resolve pydantic 1 beside a FastAPI that needs pydantic 2 and then die at startup with `cannot import name 'TypeAdapter'`. They now install from the bundled, pinned `requirements.txt`, with resumable downloads for slow connections.
- **Bundled Python moves to 3.14.** Ubuntu 26.04, Fedora 42+ and Arch start instantly; on Ubuntu 24.04 and Debian 13 the installer rebuilds the environment for your Python once, which takes about 30 seconds and needs a network connection.

### v1.6.0

**Files that never matched before**

- **Folder-aware detection** — in Plex/Jellyfin/Sonarr layouts (`Show Name (Year)/Season NN/…`) the show, year and season are now read from the folders. Files named only `S01E01.mkv`, `E01.mkv` or `01.mkv` used to be grouped under the title "Season 01" — or, for `E01.mkv`, classified as a *movie* — and could never rename correctly. A bare number is still only an episode inside a season folder, so `300.mkv` stays the film.
- **Subtitles without their video** — a folder of `.srt` files downloaded after the videos were already renamed now matches on its own. Every row used to read "companion video not in this batch". When the video *is* present nothing changes: it still supplies the name and the score.
- **Split (multi-part) movies** — `CD1`/`CD2`, `Part1`, `pt2`, `Disc 1` are detected and exposed as `{part}` / `{partN}`; the **Film** preset renders them as `- Part 1` / `- Part 2` instead of colliding on one destination. "Part" is only read as a part number *after* the year, so *Harry Potter and the Deathly Hallows Part 1* keeps its title.
- **Music from the folder layout** — `Artist/Album (Year)/03 Title.flac` now yields the artist, album, track and year, which for most libraries exist nowhere else. The artist also reaches MusicBrainz, which is the difference between the right recording and a random cover version. Album art (`cover.jpg`, `folder.jpg`…) moves with the tracks and is restored by Undo.
- **Episode numbers you can fix in bulk** — anime absolute numbering and packs numbered `E101`+ put a whole season on the wrong episode. Right-click a row → **Shift episode numbers…**, give an offset and optional season, and the group is renumbered and re-matched in one step.

**Matches that stick**

- **Remembered matches** — the show or film you pick when asked is remembered, so the same title never asks again, and watch folders finally deliver the "match it once, then it stays automatic" they have always promised. Settings → **Remembered matches** lists them with a **Forget** button. Only picks *you* make are remembered — an automatic match never teaches itself.
- **A pick now outranks detection** — choosing a film for a file misdetected as a series (or the reverse) used to be discarded, which was exactly the case the override existed for.
- **`{imdbid}` works for series** — the Jellyfin/Plex agent hint `[imdbid-…]` rendered empty for every TV file. An IMDb ID also resolves through TVmaze now, so a deployment with no API keys at all can still find a show by ID.
- **`{collection}`** — a new **Film (collections)** preset groups franchise films under their TMDb collection folder and leaves standalone films where they are.

**Control over what happens**

- **Cancel a running scan or match** — a Cancel button in the status bar. Cancelling a match keeps everything already matched; the rest are listed as cancelled rather than vanishing.
- **Quality-aware conflicts** — when a rename lands on a file you already have, both sides are shown (`existing 720p · 1.4 GB → incoming 2160p · 18.2 GB`) with a **Replace (upgrade)** option. The existing file is moved aside as `.replaced-<timestamp>`, never deleted, and Undo restores it.
- **Samples and extras are skipped** — release samples and `Extras`/`Featurettes` folders no longer collide with the feature they belong to. A toggle includes them.
- **Per-rule watch settings** — each watch rule gets its own subfolder, media-type, samples and minimum-confidence settings behind **Advanced**.
- **Matching & performance settings** — the confidence thresholds, watch interval and metadata cache are editable in Settings. They previously required environment variables.
- **Tray mode (desktop)** — closing the window can now minimize to the tray so watch folders keep running, instead of stopping the moment you close it. Off by default.

**Metadata that travels with your files**

- **`.nfo` + poster sidecars** — optionally write Kodi/Jellyfin metadata and poster art beside each renamed file, so the ids CineSort matched are the ids your media server uses.
- **Subtitle language tags are normalized** — `.eng` and `.English` both become `.en`, with flags after the language (`.en.forced`). `.English` was previously not recognised at all and the language was lost on rename.
- **History remembers why** — each entry records the matched title, provider and id, confidence and template. Export a CSV summary, or **Re-apply** a past match under a new template without contacting any provider.

**Everything else**

- **A command line** — `python -m app.cli scan|match|rename|watch` for cron and SSH, on every install type (`cinesort-cli` on deb/rpm, `--cli` for the AppImage, `docker exec` for Docker).
- **Shared presets and options** — templates, options and custom presets are stored on the server as well as the browser, so one CineSort instance behaves like one app across every device pointing at it.
- **Reflink copy** — an instant, space-free, *independent* copy on btrfs/XFS/ZFS.
- **Long shows match ~4× faster** — season fetches now run concurrently (a 39-season show went from 4.4 s to 1.2 s).
- **One version number** — the version lived in five hand-edited places and two had already drifted; MusicBrainz was being told this was CineSort 1.4.2. A test now fails if they disagree.
- **A complete token reference** — every `{token}` in one table, served to the UI and the README from the same source. Seven working tokens were undocumented, and the **Anime** preset's `{absolute}` silently rendered as nothing on rename while the live preview claimed otherwise.

### v1.5.1
- **Picking a show by IMDb ID no longer fails silently** — selecting the right title (by IMDb ID or from the "which one is it?" dialog) could leave every file unmatched with nothing on screen to explain it. The backend was erroring out: TMDb returns a show's year as text while everything else uses a number, and comparing the two crashed the whole request, so all files failed at once — not just the one being matched. Selecting a show now works, and a stray value from a provider can no longer take down an entire match.
- **The year is no longer part of the show name it searches for** — a file like `Lucky.2026.S01E01.mkv` was searched as "Lucky 2026", which fuzzy-matched a *different* series ("Lucky Luke") and, returning a single result, skipped the "which one is it?" prompt entirely. The year is now used as a filter instead of being part of the title, so the right show is found and genuinely ambiguous names ask you to choose.
- **Films named after a number keep their names** — "1917", "2012" and "2046" were losing their titles completely (the number was read as the release year, leaving nothing behind), and "Blade Runner 2049" lost both its "2049" and its real year. A number is now only treated as the year when it plausibly is one and something is left of the title.

### v1.5.0
- **Match a show or film by its IMDb ID** — pasting a `tt…` ID into Search metadata now works for **series**, not just films. It never could before: IMDb data alone carries no episode list, so a series ID had nowhere to go and the pick was silently dropped. CineSort now translates the ID to the matching TMDb show and runs the normal episode match, so a file named nothing but `tt0903747.mkv` becomes `Breaking Bad - S01E01 - Pilot.mkv`. Needs a TMDb key; without one it says so instead of failing quietly.
- **A match you pick by hand is now honored, and stays** — choosing an exact title (by IMDb ID, or from the "which one is it?" dialog) used to be refused outright when the filename resembled nothing, and even when it worked, the next **Match** click silently unticked the row so Rename skipped it. Your choice is now treated as a decision rather than a guess: it always applies, keeps its tick through later matching, and shows as high-confidence. The honest score is still there in **View metadata**, so "why this match" never lies to you.
- **Naming a file by hand ticks it for renaming** — pressing F2 (or the pencil) on a file the confidence gate had unticked left it unticked, so "Manual name set: …" was followed by a Rename that ignored it. Typing a name now counts as consent; cancelling still doesn't.
- **Fewer wrong matches on long, noisy filenames** — release tags the detector never removed (`Hybrid`, `REMUX`, `HDR10Plus`, `GERMAN.DL`, `VOSTFR`, a trailing `-GROUP`) were being sent to the metadata providers as part of the title. That diluted the score enough to skip the "1987 or 2026?" prompt on remakes and to push good matches under the auto-select threshold. Those tags are now stripped — and carefully: *The Italian Job*, *The French Connection*, *Spider-Man* and *Ant-Man* keep every word of their titles.
- **Long titles no longer fail at the last step** — a name longer than the filesystem allows previously passed matching, passed **Test (Dry Run) reporting success**, then failed the real rename with a raw `[Errno 36]`. Names are now trimmed to fit when they are built, so the preview shows what will actually be written. The limit is counted in bytes, so Japanese, Chinese and Cyrillic titles are handled correctly, and subtitles that inherit a video's name are trimmed alongside it. If an over-long name still reaches the filesystem, the error says so in plain words.
- **History records missing files** — a rename that failed because the source had vanished was the one failure the history never logged. It now appears like every other outcome (and, correctly, can't be undone).
- **Optional path confinement for servers** — new `CINESORT_SCOPE_TO_BROWSE_ROOTS=1` limits scanning, rename destinations and watch rules to your mounted roots instead of everywhere the container user can reach. Off by default and unused by desktop installs; recommended for any Docker instance whose port is published beyond `127.0.0.1`. The README now spells out that the API has no authentication.
- **A test suite** — 59 regression tests covering detection, path building and the manual-match flows. The repo had none; every bug fixed in this release would have been caught by one.

### v1.4.3
- **Drag & drop actually works now** — v1.4.2 moved desktop builds to the native Wayland backend, but the bundled Chromium was older than Chromium's Wayland drag-and-drop rewrite: it read the drag data on the UI thread through several compositor roundtrips *before* telling the page a drag had entered, so the drop zone lit up seconds late and a normal-speed drop was discarded with no error. The desktop runtime is now current (Electron 43), which carries that rewrite — dropping files and folders from Nautilus, Dolphin, Nemo or Thunar registers immediately and lands every time. X11 sessions and the `CINESORT_OZONE` escape hatch are unchanged, and this also brings a year and a half of upstream security fixes.
- **A drop that can't be read now says so** — if the desktop ever hands over a drop with nothing readable in it, you get "Couldn't read the dropped files — try again, or use Add Files" instead of silence that looks like a frozen app. CineSort also recovers the files from a second source the browser engine sometimes uses, so fewer drops fail in the first place.
- **The window opens straight away** — CineSort used to start its backend first and only then draw anything, so a launch looked like nothing had happened for several seconds. The window now appears immediately with a "Starting CineSort…" splash and switches to the app the moment the backend is ready.
- **Faster launches after the first** — the startup check that verifies the bundled Python environment is now remembered between launches (re-run automatically after an update, or if the interpreter changes), removing a duplicate cost from every start.
- **AppImage: no more unpacking on every launch** — the menu entry CineSort installs for itself forced the AppImage to extract its full 125 MB to `/tmp` each time, a workaround only needed on systems without libfuse2 (Ubuntu 22.04+). It's now applied only where it's genuinely required, so systems that can mount the image start much faster. The entry is refreshed on each launch, so installing or removing libfuse2 corrects itself.

### v1.4.2
- **Wayland drag-and-drop fixed** — on a Wayland desktop session, dropping files from the file manager did nothing: the app ran under XWayland, and the compositor silently discarded the cross-protocol drag before it ever reached the window. Desktop builds now use the native Wayland backend when the session is Wayland (X11 sessions are unchanged). Escape hatch: `CINESORT_OZONE=x11` forces the old behavior.
- **Remove saved API keys** — each key stored on this machine now shows a **Remove** button beside its status in Settings, so a key can be deleted and replaced (blank = keep, type = change, Remove = delete). Keys provided by the environment (Docker compose) show a note instead — manage those where they're set. Fixes a latent issue where a saved key could only be overwritten, never cleared.
- **Deleting files fully clears them** — removing files from the list (context menu, Delete key) now also clears the template-preview sample, so a deleted title no longer lingers in the preview until "Start Over".
- **Browseable destination** — the Destination field has a **Browse** button to pick a target folder instead of typing a path (leave empty to organize in place).
- **Rename moved up** — the Rename button now sits beside Match at the top; the footer and the per-action explanatory line are gone, freeing vertical space.
- **Copy any text** — filenames and results are now selectable with the mouse and copyable with Ctrl/Cmd+C, even though rows stay draggable.
- **Clearer presets** — the live preview badges which preset/kind is active (Film vs TV, etc.), so the output format is unambiguous before you rename.
- **Adult content toggle removed** — matching is unrestricted; no toggle to tick.

### v1.4.1
- **Compact interface** — the chrome above the file list shrank from 335 px to ~217 px (controls 36→28 px, rows 42→30 px, tighter type and spacing): roughly **twice the files on screen** at every window size. The Insert-token palette moved to a click-to-copy **Template tokens** reference in Settings (now also documenting the music tokens); a small **tokens** link beside the template field opens it. Presets and the live preview share one row.
- **Native desktop layout** — on deb/rpm/AppImage the app now runs edge-to-edge inside its window with hairline separators, instead of web-page cards floating in a gutter ("border within a border"). Docker/browser keeps the card look — a browser tab provides no frame of its own.
- **Check for updates button** — the Settings update card can check on demand instead of waiting out the once-per-day window. Outcomes are honest: update found, up to date ("Checked just now"), or couldn't reach GitHub. A 30 s floor prevents API hammering, and deployments with `CINESORT_UPDATE_CHECK=0` stay fully offline — the button says so rather than sneaking a request.
- README screenshots recaptured on the new interface.

### v1.4.0
- **Watch folders (auto-organize)** — Settings → Watch folders turns CineSort into a hands-off pipeline: up to 10 rules (folder, source, template, action, destination), checked once a minute (`CINESORT_WATCH_INTERVAL`). Files are picked up only after their size settles (half-copied downloads never move), matched headlessly, and renamed **only at high confidence** — every run is a normal, undoable history batch. Ambiguous titles and low-confidence files stay in place, with the reason in the card's activity log. Rules live on `/data` in Docker and survive container updates.
- **Destination folder** — an optional Destination in the options card roots template paths under a target library instead of next to each file ("sort Downloads into `/mnt/media/TV`"). Previews and conflict checks run against the real target; Undo returns files to their true origins. Disabled under Rename (in-place), which never moves files.
- **Movies: remake disambiguation + id-accurate manual matching** — a no-year file whose candidates include same-titled remakes ("The Thing" 1982/2011) now prompts like series do, and manual picks (dialog or Search metadata) re-match through the backend by exact id — `{tmdbid}`/`{imdbid}`, year, poster and the real score breakdown all come out right. An explicit pick stays selected.
- **Mixed batches match in one click** — audio files always route to MusicBrainz whatever Source is selected; video follows the dropdown. Music keeps its own naming unless your template carries music tokens.
- **Smarter subtitles** — a subtitle from a different release (`show.s01e05.WEBRip.en.srt` beside your BluRay file) now pairs by detected season/episode when stems differ; quality-double ambiguity is refused honestly. Language tags are preserved as before.
- **TVmaze specials** — `SP01`-style files now match TVmaze specials (season 0, air order), same convention as TMDb.
- **Multi-episode titles** — `Show.S01E01-E02.mkv` renders both titles (`… - Rose & The End of the World`), capped at three (`A, B & N more`).
- **Move cleans up after itself** — a Move batch removes the source folders it emptied (`rmdir`-only, never touches folders still holding anything); undo recreates them. Watched folders are never removed.
- **Scan progress** — big NAS scans show live counts (`Scanning… 1,240 items · 312 media files`) instead of an indefinite bar.
- **Richer View metadata** — poster thumbnail and episode synopsis / movie plot, fetched from data the providers already sent.
- **Undo all from Rename Results** — revert the whole batch right where you see it, no trip to History.
- **Actionable History rows** — Show in folder (desktop) / Copy path per entry, Copy error on failures; full paths on hover.
- **Keep largest** — one-click duplicate triage in the conflicts dialog keeps the biggest copy selected and skips the rest.
- **Type-to-filter the panes** — find one file in an 800-row batch; visibility only, selection untouched.
- **Custom template presets** — save the current template under a name; presets persist like every other preference, right-click to remove.
- **Bulk-selection buttons restored** — Matched / High only / Clear unmatched are back in the New names header (the README promised them; now they exist).
- **Overlap-proof scanning** — dropping a folder plus files inside it lists each real file once (symlink twins collapse too); dropped folders honor the subfolder toggle.
- **Docker honors `CINESORT_PORT`/`CINESORT_HOST`** — the documented env vars now actually bind the server and the healthcheck follows.
- **Fixes** — the right-click menu works for filenames with apostrophes (`Ocean's Eleven.mkv`); stale README claims (Aurora theme, ≥60% wording) corrected.

### v1.3.8
- **Redesigned update experience** — a quiet dismissible banner announces new releases in the main window (once per version); Settings gains a proper **Software update** card with a real progress bar and byte counts, verification status, and honest error states; and the restart prompt is now an in-app CineSort-themed dialog whose button says **Restart CineSort** — no more OS-looking popup that read like a system reboot. Same two-click flow and identical security model (GitHub-only, sha256-verified, polkit-authorized) underneath.

### v1.3.7
- **Provider response cache** — searches and episode lists are cached in memory for 15 minutes, so re-matching the same show (or clicking through a disambiguation) costs zero repeat requests. Tune or disable with `CINESORT_CACHE_TTL` (seconds, `0` = off); cleared automatically when you change keys or language in Settings.
- **Non-blocking rename with live progress** — renames run off the main loop, so copying huge files no longer freezes the UI (or Docker's healthcheck); the status bar shows `Renaming 3/12: file…` with a real progress bar.
- **Series sources back each other up** — when TMDb finds no show, TVmaze is tried automatically (and vice versa) before reporting "No results"; View metadata shows which provider supplied the match, e.g. `Metadata source: TVMAZE (fallback)`.
- **Air-date matching tolerates ±1 day** — daily-show files stamped with the local broadcast date now match the adjacent provider air date at score 0.9 (exact dates still score higher).
- **Smarter music matching** — MusicBrainz queries prefer official studio-album recordings (no more live-bootleg albums for `Nirvana - Lithium`), results blend MusicBrainz's own relevance with filename similarity, and music matches now show the same "Why this match" breakdown as video.
- **New template tokens** — `{codec}` (x265), `{audio}` (DTS-HD), `{edition}` (Extended) and Jellyfin/Plex agent hints `{tmdbid}`/`{imdbid}` (`{n} ({y}) [imdbid-{imdbid}]`); empty tokens collapse cleanly, so files without an edition or id never get dangling `[]` brackets.
- **Undo cleans up after itself** — undoing a move/copy also removes the now-empty folders the rename created (never touches folders that still contain anything).
- **Actionable rename results** — every result row gets a button: Show in folder (desktop), Copy path (Docker/browser), Copy error on failures.
- **Richer show disambiguation** — the "multiple shows found" dialog shows status and genre chips (`Ended · Drama`), the fields that actually distinguish same-named reboots.
- **Desktop resilience** — a failed startup now shows the backend's own error log with one-click copy (instead of silently vanishing), and a backend crash mid-session restarts transparently once, with a Relaunch/Quit dialog if it keeps dying.

### v1.3.6
- **Resilient metadata fetches** — TMDb, TVmaze, and OMDb requests now retry exactly once on a rate limit (HTTP 429, waiting up to 5 s for `Retry-After` and deferring longer waits) or a network timeout, so one transient blip no longer fails a whole match group. Real errors (revoked key, not found) still fail fast and are reported exactly as before. MusicBrainz is deliberately excluded — its client already rate-limits itself to 1 request/s per MusicBrainz policy.

### v1.3.5
- **Install updates without a terminal (desktop)** — after **Download update**, the button becomes **Install update**: deb/rpm are installed through your system's native authorization dialog (polkit) — you approve with your password, `apt`/`dnf`/`zypper` do the actual install; AppImages are replaced in place, no privileges needed. The downloaded file is re-verified (size + sha256) immediately before install, and the app never runs as root itself. If authorization is cancelled, nothing changes and you can retry; if polkit is unavailable, the verified file + install command are provided as before.
- **Restart to finish (desktop)** — after a deb/rpm upgrade lands (via the new Install button *or* a manual package install), the running app notices the new version on disk and offers "Restart now" to switch over; AppImage installs offer an instant handover to the new version.

### v1.3.4
- **One-click update download (desktop)** — the update notice in Settings is now a button that downloads the correct package for your install (deb/rpm/AppImage, x86_64/arm64 — auto-detected) with live progress, verifies its size **and sha256 checksum** against the GitHub release, opens your file manager on the file, and shows the exact install command. Downloads are restricted to GitHub hosts; nothing auto-installs. Verification is mandatory and the package is staged in a private directory — see *Updating the desktop app*.
- **Releases on GitHub link** — the Settings footer always links to the releases page (up-to-date or not, on every platform) for release notes and manual downloads.

### v1.3.3
- **Configurable confidence gates** — the review (0.6) and auto-select (0.4) thresholds now live in the backend only and are served to the UI at startup, so all build targets share one source of truth. Override per deployment with `CINESORT_REVIEW_CONFIDENCE` / `CINESORT_LOW_CONFIDENCE` (0-1, clamped) — e.g. demand 0.8+ confidence before anything counts as a safe match.

### v1.3.2
- **Version & update notice** — Settings now shows the running version and, when a newer release exists, an update link (desktop) or the `docker compose pull` command (Docker). One GitHub check per day, 3-second timeout, disable with `CINESORT_UPDATE_CHECK=0`; nothing ever auto-installs.
- **Truthful season failures** — when an episode list or a single season can't be downloaded (network blip, provider error), affected files now say exactly that (`Season 3 could not be loaded from tmdb (…)`) instead of the misleading "No episode match"; they are also excluded from cross-season guessing at junk scores. API keys stay redacted in every error.
- **Natural sorting** — scan results list in human order (`E2` before `E10`, `Season 2` before `Season 10`) while keeping files grouped by folder.
- **Music preset live preview** — the template preview now renders real artist/album/track/title values for audio files instead of empty tokens.
- **Start over fix** — clicking the logo now also forgets the remembered scan path, so it no longer reappears after a page refresh or app restart.
- Removed two leftover debug prints from movie matching.

### v1.3.1
- **Start over** — the CineSort logo/name is now a reset button: hover reveals a "Start over" hint; clicking clears the file list, matches, and selections in one go (no more removing files one by one). In-flight scans/matches can't repopulate a cleared session.
- **Drag & drop fixed and widened** — drops are now accepted **anywhere in the app window**, and dropping new files while results are on screen no longer gets silently swallowed by the row-reorder handlers (the "takes a couple of tries" bug). Cancelled drags no longer leave a stuck highlight; drops are ignored while a modal is open.
- **Film is the default template** on fresh installs (previously TV); your saved template still wins.
- **README screenshots** — dark-theme captures of the real app (public-domain example files, masked keys) plus the TMDB attribution required by their API terms.

### v1.3.0
- **Complete UI redesign** — flat, modern interface (glassmorphism and animated backgrounds removed): app bar with logo tile, options card with friendly template tokens (`{name}`, `{year}`, `{title}`, `{quality}` — old short tokens still work), footer action bar with live "N of M files ready", All/Matched/Unmatched view filter, and per-row status icons. Themes reduced to **Dark** and **Light**.
- **Music renaming** — audio files (`.mp3`, `.flac`, …) now scan, match against **MusicBrainz** (keyless, rate-limit-respecting), and rename with the `{artist}/{album}/{track} - {title}` template. New Music source + preset.
- **Manual metadata search** — right-click any result row → *Search metadata…* to fix a wrong/failed match by title, year, or exact IMDb ID; series picks re-match the whole group.
- **Air-date matching** — daily shows named `Show.2024.03.05.mkv` now match the episode that aired that day (previously never matched).
- **Move + Keep Link action** — moves the file and leaves a symlink behind (seedbox-friendly); the action list is now served by the backend so it can't drift from the UI.
- **Smarter undo** — copy/hardlink/symlink operations are now undoable (destination removed, data-loss guarded), moves undo across filesystems, and History groups each Rename click into a batch with **Undo all**; "Show all history" reveals the full retained log.
- **Docker persistence** — rename history *and* keys/language saved from Settings now live on the `/data` volume and survive container updates (`CINESORT_DATA_DIR`).
- **Honest failures** — every unmatched row explains *why* (source error incl. invalid API key, no results, orphan subtitle, undetectable name); API keys are redacted from all error output.
- **Real match progress** — the status bar shows "Matching group 3/7: The Wire (25 files)…" with a filling bar instead of a fake timer.
- **TMDb metadata language** — new Settings field / `TMDB_LANGUAGE` env for localized titles in filenames (e.g. `de-DE`, `ro-RO`).
- **New packages** — `.rpm` (Fedora/RHEL/openSUSE) and **arm64** builds of deb/rpm/AppImage; packages now declare the `python3` dependency and the installer's Python detection is future-proof (works with Python 3.14+).
- **Performance/stability** — folder scans no longer block the server (a slow NAS scan froze every request); browse-dialog folder clicks navigate instead of silently selecting entire trees; "Include subfolders" is honored for browse selections.

### v1.2.6
- **Multi-arch Docker image** — `aiulian25/cinesort` is now published as a `linux/amd64` + `linux/arm64` manifest, so Synology/ARM users can pull and run it directly (no local build, no `--platform`).
- **File size on every result row** — after Match, each row in the New Names pane shows its file size (matched *and* unmatched), so you can compare duplicates and keep the right copy.
- **Go-to-top button** — appears once the file list is scrolled; jumps both panes back to the top.
- **Fix:** the toolbar **Scan** button now works when clicked (previously only Enter-in-path or Browse triggered a scan).

### v1.2.5
- **AppImage no longer shadows a deb install** — when a system (deb) install is detected, the AppImage skips self-registering its menu entry (and removes any stale one it left before), fixing "won't launch from the menu". It also stages itself to `~/.local/bin/CineSort.AppImage` so moving/deleting the downloaded file doesn't break the launcher.

### v1.2.4
- **Conflict-free launch** — the desktop app now resolves a free port at startup instead of hardcoding one, so a leftover/duplicate instance can no longer cause "fails to launch" (`address already in use`).

### v1.2.3
- **Black-window fix (Linux)** — disables GPU compositing by default on Linux (Wayland/Intel and others rendered an all-black window). Override with `CINESORT_ENABLE_GPU=1`.
- **Browse opens at a real root** — the in-app browser now opens at the first existing mounted volume (e.g. `/media`) instead of a hardcoded `/mnt` that may not exist in your container.
- **Always-fresh assets** — `Cache-Control: no-cache` on the web UI so a rebuilt container never serves stale JavaScript (one hard refresh needed the first time).

### v1.2.2
- **Three themes** — added **Light** and **Aurora** (neon-glass) alongside Dark, with a live theme picker in Settings → Appearance (remembered per device).
- **Fixed non-working modal buttons** — Cancel / Close / Done in Settings, History, and dialogs now work (they were broken by a scope bug).
- **Themed confirm dialogs** — replaced the off-theme native `confirm()` popups (Clear History, Undo) with in-app themed dialogs.
- **Consistent dropdown colours** — the Source `<select>` menu now matches the theme.

### v1.2.1
- **Better folder & file selection** — native OS picker on deb/AppImage; the in-app browser gained a shortcuts sidebar, editable path + breadcrumb, type-ahead filter, "media only" toggle, selection that persists across folders, and keyboard navigation. New `CINESORT_BROWSE_ROOTS` env var for extra browsable roots.
- **Better matching** — confidence gate (low-confidence matches flagged "review" and not auto-selected) with a three-tier colour legend; per-metric **match breakdown** in View metadata; fallback search queries; cross-source movie merge; O(1) exact-episode matching; real absolute (anime) numbering; year-based show disambiguation.
- **UI polish** — template token palette + live preview; bulk select (Matched / ≥60% / Clear unmatched); inline conflict resolution (Skip / Rename → (2)); "Show in folder" on desktop; remembers last-used source/action/template/folder; accessibility roles + focus rings; elapsed-time indicator during long matches.

### v1.2.0
- **OMDb / IMDb source** — third metadata source backed by IMDb data; falls back automatically when TMDb returns no results. Requires a free API key (1,000 req/day).
- **Adult-title support** — Adult checkbox in the toolbar passes `include_adult=true` to TMDb; OMDb never filters.
- **In-app Settings panel** — gear button opens a modal to enter/update API keys without touching a terminal or config file. Keys are saved to `~/.config/cinesort/keys.env` (mode 0600) and take effect immediately.
- **Manual rename** — When auto-match fails, double-click a row (or press F2, or right-click → Edit name manually) to type a custom filename. Extension is preserved automatically. Amber **manual** badge distinguishes manual entries from auto-matches. Right-click → Clear to revert.
- **Drag & Drop fixed on deb / AppImage** — Electron sandbox is now configured programmatically (`--no-sandbox` flag + `chrome-sandbox` setuid) so DnD works without manual desktop-entry patching. Wayland sessions automatically switch to ozone/Wayland mode so file managers (Nautilus, Dolphin) can hand paths to the app.
- **Improved movie scoring** — Uses `cascade_score` (year bonus/penalty, `original_title` comparison) instead of plain string similarity; score is capped at 1.0.
- **Keyboard shortcut** — F2 opens inline edit for the focused row; Delete/Ctrl+A are blocked during text input.
- **Duplicate function bug** — Removed a silently duplicated `showSelectionDialog` declaration.

### v1.1.0
- Rename In-Place action
- Per-file removal (DEL key / right-click)
- Action hint banner
- Flat template preset
- Improved SMB error handling

### v1.0.0
- Initial public release

---

## Acknowledgments

- **TMDb** — Movie and TV metadata (https://www.themoviedb.org/)
- **TVMaze** — TV show information (https://www.tvmaze.com/)
- **OMDb** — IMDb data API (https://www.omdbapi.com/)
- **FastAPI** — Modern Python web framework
- **Electron** — Cross-platform desktop shell
- **Docker** — Containerization platform

---

## Support

- **Issues**: [GitHub Issues](https://github.com/aiulian25/cinesort/issues)
- **Docker Hub**: [aiulian25/cinesort](https://hub.docker.com/r/aiulian25/cinesort)

---

**Made with for media enthusiasts**
