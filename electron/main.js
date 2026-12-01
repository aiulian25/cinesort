const { app, BrowserWindow, dialog, ipcMain, Menu, nativeImage, session, shell, Tray, clipboard } = require("electron");
const { spawn, execFileSync } = require("child_process");
const path = require("path");
const fs = require("fs");
const os = require("os");
const http = require("http");
const net = require("net");
const crypto = require("crypto");
const { instanceId, isOwnBackendHealth, isTrustedUrl,
        sandboxStatus } = require("./security.js");
const runtime = require("./runtime.js");

// ── Headless CLI passthrough ─────────────────────────────────────────────────
// `CineSort.AppImage --cli match ~/Downloads` runs the SAME app/cli.py every
// other target runs; the shell's only job is knowing where the bundled
// interpreter lives. Deliberately the first thing this file does: with no
// --cli in argv indexOf returns -1 and nothing below changes, and running it
// before app.whenReady() means no window, no port probe and no venv repair
// dialog can appear in front of a terminal.
{
    const cliAt = process.argv.indexOf("--cli");
    if (cliAt !== -1) {
        const { spawnSync } = require("child_process");
        const { resolveExistingRuntime } = require("./runtime.js");
        const cwd = fs.existsSync(path.join(process.resourcesPath || "", "app", "app", "main.py"))
            ? path.join(process.resourcesPath, "app")
            : path.join(__dirname, "..");

        // The SAME ordered, verified answer the window uses. It used to take
        // the packaged venv whenever that file existed, so on a machine whose
        // bundled runtime was the wrong architecture — exactly the machine
        // that has a working user-local rebuild — the GUI worked and the CLI
        // died on an import error.
        const resolved = resolveExistingRuntime({
            resourcesPath: process.resourcesPath || "",
            projectRoot: path.join(__dirname, ".."),
        });
        if (!resolved || !resolved.python) {
            // No repair attempt: rebuilding a venv is a multi-minute side
            // effect nobody asked a one-line command for.
            const why = resolved && resolved.problems
                ? `\n  ${resolved.problems.join("\n  ")}\n` : " none was found.\n";
            process.stderr.write(
                `CineSort: no usable Python runtime —${why}` +
                "Launch the app once so it can repair its runtime, then retry.\n");
            process.exit(1);
        }
        const { status } = spawnSync(resolved.python,
            ["-m", "app.cli", ...process.argv.slice(cliAt + 1)],
            { cwd, stdio: "inherit" });
        process.exit(status === null ? 1 : status);
    }
}

// ── Linux sandbox & Wayland fix ───────────────────────────────────────────────
// Must be called BEFORE app.whenReady().
// On Linux, chrome-sandbox needs to be setuid root for the renderer sandbox to
// work. When it is not, the sandbox launch FAILS and webUtils.getPathForFile()
// — used by drag-and-drop — returns empty paths, so the app has to run without
// it. That used to be assumed rather than checked, which meant the deb and rpm
// installs disabled a sandbox their own postinst had correctly set up. Now the
// capability decides, and the fallback says why in the log. Force the old
// behaviour with CINESORT_NO_SANDBOX=1 if a distribution needs it.
//
if (process.platform === "linux") {
    const sandbox = sandboxStatus({
        execPath: process.execPath, platform: process.platform,
        argv: process.argv, env: process.env,
    });
    if (sandbox.usable) {
        console.log(`[main] Chromium sandbox: ON (${sandbox.reason})`);
    } else {
        console.log(`[main] Chromium sandbox: OFF (${sandbox.reason})`);
        app.commandLine.appendSwitch("no-sandbox");
        app.commandLine.appendSwitch("disable-gpu-sandbox");
    }

    // ── Display backend: native Wayland when the session is Wayland ────────────
    // Drag-and-drop FROM a native-Wayland file manager (Nautilus, Dolphin ≥ 23,
    // Nautilus/GTK4) into the window ONLY works when Electron owns a native
    // Wayland surface. Under XWayland — Electron's Linux default — the Wayland
    // compositor refuses to route the cross-protocol drag, so the drop is
    // discarded before any `dragenter` reaches the renderer: to the user,
    // "nothing happens." "auto" selects native Wayland on a Wayland session and
    // X11 on an X11 session, so a single build does the right thing on both.
    //
    // Why this is safe now (it wasn't before): native Wayland was previously
    // avoided because on hybrid GPUs (NVIDIA Optimus + Intel) the ozone Wayland
    // backend fought the GPU compositor and produced a BLANK window. That was a
    // GPU-compositing failure — and the software compositing forced just below
    // (disableHardwareAcceleration + disable-gpu-compositing, kept from the
    // XWayland black-window fix) removes the GPU compositing path entirely.
    // Painting then goes through Wayland shared-memory buffers (wl_shm), the
    // most compositor-agnostic path there is, so the window paints reliably on
    // native Wayland too. Software compositing is what fixes BOTH window bugs
    // AND unblocks DnD — the two fixes reinforce each other.
    //
    // Escape hatch: CINESORT_OZONE=x11 forces the old XWayland behavior for any
    // setup that regresses (DnD stays broken there, but the window is
    // guaranteed to paint); CINESORT_OZONE=wayland forces native Wayland.
    const ozone = process.env.CINESORT_OZONE;
    const hint = ozone === "x11" ? "x11" : ozone === "wayland" ? "wayland" : "auto";
    app.commandLine.appendSwitch("ozone-platform-hint", hint);

    // ── Black-window / blank-window fix ────────────────────────────────────────
    // Under XWayland, GPU compositing produces an all-black window on many
    // Linux/Wayland setups (Intel + Wayland confirmed); under native Wayland on
    // hybrid GPUs it produced a blank window. The page itself renders fine
    // (verified via offscreen capturePage), so the failure is purely GPU
    // compositing to the on-screen surface. Disabling hardware acceleration
    // forces software compositing, which paints reliably everywhere — across
    // X11, XWayland, native Wayland, Intel/AMD/NVIDIA. This UI is lightweight
    // (static panels + CSS blur), so the CPU cost is negligible. Correctness for
    // every machine beats marginal GPU smoothness on the ones where it already
    // worked. Power users can opt back into GPU with CINESORT_ENABLE_GPU=1
    // (note: on a hybrid-GPU Wayland session that may reintroduce the blank
    // window — pair it with CINESORT_OZONE=x11 if so).
    if (process.env.CINESORT_ENABLE_GPU !== "1") {
        app.disableHardwareAcceleration();
        app.commandLine.appendSwitch("disable-gpu-compositing");
    }
}
// ─────────────────────────────────────────────────────────────────────────────

// ── One instance ─────────────────────────────────────────────────────────────
// A second launch used to start a second backend, with a second watch loop
// polling the same folders and a second set of writers on the same history
// file. Nothing in the app made that visible: the user saw two windows and
// assumed one of them was harmless. The lock is taken before anything is
// spawned, and the second process hands its launch to the first instead.
//
// Placed after the --cli passthrough above on purpose: a headless
// `cinesort --cli …` must not be refused because a window is open.
if (!app.requestSingleInstanceLock()) {
    console.log("[main] Another CineSort is already running — handing over to it.");
    app.quit();
    process.exit(0);
}

let pyProc = null;
let mainWindow = null;
// Preferred port, but resolved to an actually-free port at launch (see
// findFreePort). Hardcoding it meant a leftover/orphaned instance holding 47299
// (e.g. a not-fully-closed window or a stranded Python child) made every future
// launch fail with "address already in use" → the app appeared to "not launch".
let PORT = 47299;

// ── Per-launch capability for this window's own backend ──────────────────────
// The backend is an authority over the user's files, and binding to 127.0.0.1
// only means "no other machine" — every other process and every page the user
// visits can still reach it. This secret is generated fresh each launch, passed
// to the Python child in its environment, and attached to requests from this
// app's session by attachBackendToken(). It is deliberately never exposed to
// the renderer: the page cannot read it, so a bug in the page cannot leak it.
const BACKEND_TOKEN = crypto.randomBytes(32).toString("hex");
const BACKEND_TOKEN_HEADER = "X-CineSort-Token";

/** Headers for main-process HTTP calls to our own backend. */
function backendHeaders(extra = {}) {
    return { [BACKEND_TOKEN_HEADER]: BACKEND_TOKEN, ...extra };
}

/** The two places this window is allowed to be: its splash, and its backend. */
function isOwnPage(url) {
    return isTrustedUrl(url, { port: PORT, splashUrl: SPLASH_URL });
}

/**
 * Refuse an IPC call that did not come from this window's own top frame.
 *
 * Each of these handlers is a native capability — a file picker, the OS file
 * manager, a package install under polkit. Electron delivers them from
 * whatever frame called, so without this an iframe, or a window that had
 * navigated elsewhere, would have been holding the same authority as the app.
 */
function fromOwnPage(event) {
    if (!mainWindow || mainWindow.isDestroyed()) return false;
    // Three independent facts, none of which rely on comparing frame objects:
    // the call came from this window's contents, from its TOP frame (not an
    // embedded one), and that frame is on a page we trust.
    if (event.sender !== mainWindow.webContents) {
        console.warn("[main] IPC refused: not this window's contents");
        return false;
    }
    let frame;
    try {
        frame = event.senderFrame;      // throws once the frame is gone
    } catch (err) {
        return false;
    }
    if (!frame || frame.parent !== null) {
        console.warn("[main] IPC refused: not the top frame");
        return false;
    }
    if (!isOwnPage(frame.url)) {
        console.warn(`[main] IPC refused: frame is at ${frame.url}`);
        return false;
    }
    return true;
}

/**
 * Deny navigation away from the app, unsolicited windows, and webviews.
 *
 * Applied to every WebContents this process creates. A window that follows a
 * link out of the app keeps its preload, so whatever loads next inherits the
 * bridge to those native capabilities; a popup or a <webview> is the same
 * problem with extra steps. The app's own "open in browser" path does not go
 * through here — it is the shell:openExternal handler, which checks the URL.
 */
function lockDownNavigation(contents) {
    contents.on("will-navigate", (event, url) => {
        if (isOwnPage(url)) return;
        console.warn(`[main] blocked navigation to ${url}`);
        event.preventDefault();
    });
    contents.setWindowOpenHandler(({ url }) => {
        console.warn(`[main] blocked window.open for ${url}`);
        return { action: "deny" };
    });
    contents.on("will-attach-webview", (event) => {
        console.warn("[main] blocked <webview> attachment");
        event.preventDefault();
    });
    contents.on("will-frame-navigate", (event) => {
        // Electron 30+: covers a subframe navigating, which will-navigate
        // (top-level only) does not see.
        if (isOwnPage(event.url)) return;
        console.warn(`[main] blocked frame navigation to ${event.url}`);
        event.preventDefault();
    });
}

/**
 * Attach the capability to every request this app's pages make to the backend.
 *
 * Done at the session level rather than through the preload bridge so the token
 * never enters the renderer at all — the window authenticates because of where
 * it runs, not because the page holds a secret. Covers the document load, fetch
 * and XHR alike.
 */
function attachBackendToken() {
    const filter = { urls: [`http://127.0.0.1:${PORT}/*`, `http://localhost:${PORT}/*`] };
    session.defaultSession.webRequest.onBeforeSendHeaders(filter, (details, callback) => {
        callback({ requestHeaders: { ...details.requestHeaders,
                                     [BACKEND_TOKEN_HEADER]: BACKEND_TOKEN } });
    });
}

// Every WebContents, including any this app has not been written to create
// yet: a guard attached per window is one a future window can be added
// without.
app.on("web-contents-created", (_event, contents) => lockDownNavigation(contents));

/**
 * Resolve a free TCP port on 127.0.0.1. Tries the preferred port first; if it's
 * taken, asks the OS for an ephemeral free port (listen on 0). Guarantees a
 * fresh launch never collides with a stale instance.
 */
function findFreePort(preferred) {
    const tryListen = (p) => new Promise((resolve, reject) => {
        const srv = net.createServer();
        srv.once("error", reject);
        srv.listen(p, "127.0.0.1", () => {
            const got = srv.address().port;
            srv.close(() => resolve(got));
        });
    });
    return tryListen(preferred).catch(() => tryListen(0));
}

// ── Native file/folder picker (desktop builds only) ───────────────────────────
// The renderer invokes this through the contextBridge `pickPaths()` API. It
// returns the chosen absolute paths (or [] when cancelled) and the renderer
// feeds them straight to the Python /api/scan-batch endpoint.
//
// Why this matters: /api/browse is intentionally restricted to mounted volumes
// (/mnt, /media) so the Docker server can't be walked over the network. The
// native OS picker bypasses that HTML browser entirely for deb/AppImage, letting
// desktop users reach $HOME and any mount/share while the OS file permissions —
// not an app-level allow-list — remain the security boundary. Docker (no
// Electron) never sees this handler and keeps using the restricted HTML browser.
//
// `properties` is clamped to a known-safe whitelist so a compromised renderer
// can only ever open a user-driven picker, never change its semantics.
const ALLOWED_PICKER_PROPS = new Set([
    "openFile", "openDirectory", "multiSelections", "showHiddenFiles", "createDirectory",
]);
ipcMain.handle("dialog:open", async (event, opts = {}) => {
    if (!fromOwnPage(event)) return [];
    const requested = Array.isArray(opts && opts.properties) ? opts.properties : [];
    let properties = requested.filter(p => ALLOWED_PICKER_PROPS.has(p));
    if (properties.length === 0) {
        // Sensible default: multi-select folders, hidden files visible.
        properties = ["openDirectory", "multiSelections", "showHiddenFiles"];
    }
    const options = { properties };
    const result = mainWindow
        ? await dialog.showOpenDialog(mainWindow, options)
        : await dialog.showOpenDialog(options);
    return result.canceled ? [] : result.filePaths;
});

// Reveal a file/folder in the OS file manager (desktop builds only). The
// renderer already knows the path (it scanned it), so this exposes no new
// information; it only asks the OS to open its file manager at that location.
ipcMain.handle("shell:showItem", (event, fullPath) => {
    if (!fromOwnPage(event)) return false;
    if (typeof fullPath !== "string" || !fullPath) return false;
    shell.showItemInFolder(fullPath);
    return true;
});

// Hand a URL to the OS browser. Constrained to this instance's own backend:
// openExternal will happily launch any protocol handler the desktop knows, so
// a renderer bug must not be able to turn it into "run whatever I pass you".
ipcMain.handle("shell:openExternal", (event, url) => {
    if (!fromOwnPage(event)) return false;
    if (typeof url !== "string") return false;
    let parsed;
    try { parsed = new URL(url); } catch { return false; }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
    if (parsed.hostname !== "127.0.0.1" && parsed.hostname !== "localhost") return false;
    if (PORT && parsed.port && Number(parsed.port) !== Number(PORT)) return false;
    // The OS browser is not this app's session, so it cannot be given the
    // header; the one URL we hand it (the history CSV) carries the capability
    // as a parameter instead. Local, and the token only lives for this launch.
    parsed.searchParams.set("token", BACKEND_TOKEN);
    shell.openExternal(parsed.href);
    return true;
});

// ── Update download + install (desktop builds only) ───────────────────────────
// One click in Settings downloads the CORRECT package for this install —
// deb/rpm/AppImage × x64/arm64 — into this user's PRIVATE staging directory
// and verifies size + sha256, both mandatory. A second click installs it:
// deb/rpm through the system package manager under polkit authorization (the
// user approves in the OS's own dialog; apt/dnf do the actual install — we
// never run as root ourselves), AppImage by replacing the running file in
// place (user-owned, no privileges involved) while keeping the old executable
// as a backup until the new one has actually started.
//
// Trust model: the renderer passes NO arguments to any step. Asset
// names/URLs/digests come from our own backend (/api/version → GitHub API),
// updater.js refuses non-GitHub download hosts and refuses an asset the
// release cannot describe, and update:install acts only on the file THIS
// process downloaded and verified (pendingUpdate) — re-hashed immediately
// before install, so a file swapped between the two clicks can never be
// escalated to the package manager. Staging in userData rather than
// ~/Downloads is what makes that swap hard in the first place: the directory
// is 0700 and the staged file read-only.
const {
    pickAsset, downloadAsset, verifyFile, stagingDir, requireSignedRelease,
    replaceExecutable, restoreExecutable,
    desktopExecArg, needsRestage, stageStable,
} = require("./updater");

// Set only after a fully verified download; the sole thing update:install may act on.
let pendingUpdate = null;
let installInFlight = false;
// One download at a time: two clicks used to run two transfers whose
// verification and bytes could belong to different responses.
let downloadInFlight = false;
// Set once an update is installed on disk and a restart would activate it.
// update:restart (renderer's "Restart CineSort" button) consumes it — the
// renderer never chooses HOW to restart, only WHETHER.
let pendingRestart = null;   // { mode: "relaunch" | "spawn", target?, backup?, latest }

// Where verified packages are staged, and the note that says an AppImage
// replacement has not yet been proven to start.
function updatesDir() {
    return stagingDir(app.getPath("userData"));
}

function restartMarkerPath() {
    return path.join(updatesDir(), "pending-restart.json");
}

/** Settle the previous AppImage replacement, if there was one.
 *
 *  Running at all is the health check: if this process IS the version the
 *  replacement installed, the new executable starts, and the old one is no
 *  longer worth keeping. If it is not — the new image failed to launch and
 *  the user started the old one some other way, or the target vanished — the
 *  backup is put back so the menu entry points at something that runs.
 */
function reconcileAppImageBackup() {
    let marker;
    try { marker = JSON.parse(fs.readFileSync(restartMarkerPath(), "utf8")); }
    catch { return; }
    if (!marker || !marker.target) return;
    const healthy = marker.version === app.getVersion() && fs.existsSync(marker.target);
    if (healthy) {
        fs.rmSync(marker.backup || "", { force: true });
        fs.rmSync(restartMarkerPath(), { force: true });
        console.log("[main] Update confirmed running; removed the previous executable backup.");
        return;
    }
    if (!fs.existsSync(marker.target) && restoreExecutable(marker.backup, marker.target)) {
        fs.rmSync(restartMarkerPath(), { force: true });
        console.warn("[main] The updated AppImage was missing; restored the previous one.");
    }
}

// polkit's pkexec is how the user authorizes the package-manager step. Present
// on effectively every desktop distro; when absent we fall back to the old
// "here is the verified file + install command" flow instead of failing later.
function hasPkexec() {
    return ["/usr/bin/pkexec", "/usr/local/bin/pkexec", "/bin/pkexec"].some(p => fs.existsSync(p));
}

function detectPackageType() {
    // AppImage runtime always sets $APPIMAGE (see installDesktopEntry below).
    if (process.env.APPIMAGE) return "appimage";
    // deb/rpm installs register the "cinesort" package with their manager.
    try { execFileSync("dpkg", ["-s", "cinesort"], { stdio: "ignore" }); return "deb"; } catch {}
    try { execFileSync("rpm", ["-q", "cinesort"], { stdio: "ignore" }); return "rpm"; } catch {}
    // Unpackaged (dev run, manual extract): AppImage is the universal fallback.
    return "appimage";
}

ipcMain.handle("update:download", async (evt) => {
    if (!fromOwnPage(evt)) return { ok: false, error: "Request refused." };
    if (downloadInFlight) {
        return { ok: false, state: "busy", error: "A download is already in progress." };
    }
    if (installInFlight) {
        return { ok: false, state: "busy", error: "An install is already in progress." };
    }
    downloadInFlight = true;
    try {
        // Ask our own backend (cached GitHub check) — never the renderer.
        const info = await new Promise((resolve, reject) => {
            http.get(`http://127.0.0.1:${PORT}/api/version`,
                     { headers: backendHeaders() }, res => {
                let body = "";
                res.on("data", d => { body += d; });
                res.on("end", () => {
                    try { resolve(JSON.parse(body)); } catch (e) { reject(e); }
                });
            }).on("error", reject);
        });
        if (!info || !info.update) return { ok: false, state: "none", error: "No update available." };

        const pkgType = detectPackageType();
        const arch = process.arch === "arm64" ? "arm64" : "x64";
        const asset = pickAsset(info.update.assets || [], pkgType, arch);
        if (!asset) {
            // The backend drops assets it cannot describe, so "none for this
            // platform" and "none we could verify" are different answers.
            const unverified = info.update.unverified_assets || 0;
            const why = unverified
                ? `Release v${info.update.latest} publishes no verifiable ${pkgType} package `
                  + `for ${arch} (${unverified} asset(s) without a size and sha256 checksum). `
                  + `Install it manually from the release page.`
                : `Release v${info.update.latest} has no ${pkgType} package for ${arch}.`;
            return { ok: false, state: "unavailable", error: why };
        }

        // Signed, when this build carries a release key — checked from the
        // metadata alone, before a single package byte is fetched. A no-op
        // until RELEASE_PUBLIC_KEY is set (electron/updater.js).
        await requireSignedRelease(asset, info.update.assets || [], updatesDir());

        // basename(): asset names come from our own GitHub release via the
        // backend, but a name is still external input — never let it steer
        // the write path out of the staging directory.
        const dest = path.join(updatesDir(), path.basename(asset.name));
        // A previous attempt's verified file is read-only; replace it rather
        // than failing on it.
        fs.rmSync(dest, { force: true });
        await downloadAsset(asset.url, dest, {
            expectedSize: asset.size,
            digest: asset.digest,
            // Object payload so the card can render byte counts; the renderer
            // also accepts a bare number from older mains.
            onProgress: (pct, transferred, total) =>
                evt.sender.send("update:download-progress", { pct, transferred, total }),
        });

        pendingUpdate = {
            file: dest,
            name: asset.name,
            pkgType,
            latest: info.update.latest,
            size: asset.size,
            digest: asset.digest,
        };

        // AppImage replace-in-place never needs privileges; deb/rpm need
        // pkexec for the authorized package-manager step. Without it, reveal
        // the verified file so the manual flow still works.
        const canInstall = pkgType === "appimage" || hasPkexec();
        if (!canInstall) shell.showItemInFolder(dest);
        return { ok: true, state: "downloaded", name: asset.name, file: dest, pkgType,
                 latest: info.update.latest, canInstall };
    } catch (err) {
        console.error("[main] update download failed:", err.message);
        return { ok: false, state: "failed", error: err.message };
    } finally {
        downloadInFlight = false;
    }
});

// ── Update install ────────────────────────────────────────────────────────────
// Second click of the Settings button. Takes no renderer arguments by design
// (see trust model above).
ipcMain.handle("update:install", async (event) => {
    if (!fromOwnPage(event)) return { ok: false, error: "Request refused." };
    if (installInFlight) return { ok: false, state: "busy", error: "An install is already in progress." };
    if (downloadInFlight) return { ok: false, state: "busy", error: "A download is still in progress." };
    if (!pendingUpdate) {
        return { ok: false, state: "none",
                 error: "No verified update download to install. Download the update first." };
    }
    installInFlight = true;
    const { file, name, pkgType, latest, size, digest } = pendingUpdate;
    try {
        // TOCTOU guard: re-verify against the release digest right before use.
        await verifyFile(file, { expectedSize: size, digest });

        if (pkgType === "appimage") {
            // Replace the file this install actually runs from ($APPIMAGE).
            // replaceExecutable stages beside the target under an exclusive
            // random name and commits with a rename, so the menu entry never
            // points at a half-written image and no predictable `.new` path
            // can be squatted; the old executable is MOVED aside, not
            // overwritten, so until the new one starts it is still there.
            // The new version's first launch re-stages ~/.local/bin and the
            // desktop entry, and settles the backup (reconcileAppImageBackup).
            // Unpackaged fallback (no $APPIMAGE): just start the staged file.
            const target = process.env.APPIMAGE || file;
            let backup = null;
            if (target !== file) {
                backup = replaceExecutable(file, target);
                try {
                    fs.writeFileSync(restartMarkerPath(),
                        JSON.stringify({ version: latest, target, backup }), { mode: 0o600 });
                } catch (err) {
                    console.warn("[main] Could not record the update backup note:", err.message);
                }
            }
            pendingUpdate = null;
            // The renderer shows the themed "Start CineSort vX" prompt —
            // no native dialog (looked like an OS message, and "Restart now"
            // read like a system reboot).
            pendingRestart = { mode: "spawn", target, backup, latest };
            if (mainWindow) {
                mainWindow.webContents.send("update:restart-pending",
                    { latest, running: app.getVersion(), mode: "spawn" });
            }
            return { ok: true, state: "restart-pending", installed: true, pkgType, latest,
                     restartPending: true, backup };
        }

        // deb/rpm: the distro's own package manager does the install, under
        // polkit authorization. pkexec resolves the command on its hardened
        // PATH; the only argument we add is the re-verified absolute path.
        const cmd = pkgType === "deb"
            ? ["apt-get", "install", "-y", file]
            : fs.existsSync("/usr/bin/dnf")
            ? ["dnf", "install", "-y", file]
            : fs.existsSync("/usr/bin/zypper")
            ? ["zypper", "--non-interactive", "install", "--allow-unsigned-rpm", file]
            : ["rpm", "-U", file];

        const res = await new Promise((resolve, reject) => {
            const p = spawn("pkexec", cmd, { stdio: ["ignore", "ignore", "pipe"] });
            let err = "";
            p.stderr.on("data", d => { err += d; });
            p.on("error", reject);
            // Generous guard so a wedged dpkg/rpm lock can't hang the promise
            // forever; polkit's own auth dialog timeout is far shorter.
            const timer = setTimeout(() => {
                p.kill();
                reject(new Error("Install timed out after 10 minutes"));
            }, 10 * 60_000);
            p.on("exit", code => { clearTimeout(timer); resolve({ code, err: err.trim() }); });
        });

        // pkexec: 126 = user dismissed the auth dialog, 127 = not authorized.
        if (res.code === 126 || res.code === 127) {
            // pendingUpdate is deliberately kept: the verified file is still
            // there and the user may simply authorize the next attempt.
            return { ok: false, state: "cancelled", cancelled: true, retryable: true,
                     name, pkgType,
                     error: "Authorization was not granted — nothing was installed." };
        }
        if (res.code !== 0) {
            // The package manager refused or broke. Nothing about this app has
            // changed, the verified file is still staged and still install-
            // able, and the user gets it revealed for a manual install — no
            // restart is implied, because nothing was replaced.
            shell.showItemInFolder(file);
            const tail = res.err.split("\n").filter(Boolean).pop() || `exit ${res.code}`;
            return { ok: false, state: "failed", retryable: true, name, file, pkgType,
                     error: `${cmd[0]} failed: ${tail}. The verified package is still at `
                            + `${file} — nothing was changed, so the running version is intact.` };
        }

        pendingUpdate = null;
        // The focus/interval watcher would notice within a minute; fire the
        // familiar "Restart to finish" prompt right away instead.
        setImmediate(checkInstalledVersionChanged);
        return { ok: true, state: "installed", installed: true, pkgType, latest };
    } catch (err) {
        console.error("[main] update install failed:", err.message);
        return { ok: false, state: "failed", retryable: true, error: err.message, name, pkgType };
    } finally {
        installInFlight = false;
    }
});

// ── Update restart ────────────────────────────────────────────────────────────
// Consumes pendingRestart. Takes no renderer arguments: the renderer's
// "Restart CineSort" button only expresses consent — what actually happens
// (app.relaunch vs spawning the replaced AppImage) was decided when the
// install landed.
ipcMain.handle("update:restart", (event) => {
    if (!fromOwnPage(event)) return { ok: false, error: "Request refused." };
    if (!pendingRestart) return { ok: false, state: "none", error: "No update awaiting a restart." };
    if (pendingRestart.mode === "spawn") {
        // Extract-and-run only where FUSE2 is unavailable (same policy as the
        // .desktop entry). Drop an inherited flag so a FUSE-capable system
        // isn't stuck extracting forever just because THIS instance was
        // launched that way.
        const env = { ...process.env };
        if (hasFuse2()) delete env.APPIMAGE_EXTRACT_AND_RUN;
        else env.APPIMAGE_EXTRACT_AND_RUN = "1";
        try {
            const child = spawn(pendingRestart.target, [], {
                detached: true,
                stdio: "ignore",
                env,
            });
            child.unref();
        } catch (err) {
            // The replacement cannot even be launched. Put the old executable
            // back and stay running: quitting here would leave the user with
            // a menu entry that starts nothing.
            const restored = restoreExecutable(pendingRestart.backup, pendingRestart.target);
            if (restored) fs.rmSync(restartMarkerPath(), { force: true });
            console.error("[main] Updated AppImage would not start:", err.message);
            return {
                ok: false,
                state: "restart-failed",
                restored,
                error: restored
                    ? `The updated CineSort would not start (${err.message}). The previous `
                      + `version has been put back and is still running.`
                    : `The updated CineSort would not start (${err.message}), and the previous `
                      + `version could not be restored. Download the AppImage again from the `
                      + `release page.`,
            };
        }
    } else {
        app.relaunch();   // re-executes /opt/CineSort/cinesort — now the new build
    }
    app.quit();
    return { ok: true, state: "restarting" };
});
// ─────────────────────────────────────────────────────────────────────────────

function getIconPath() {
    // Try multiple locations for the icon (order: packaged app → dev fallbacks)
    const locations = [
        path.join(process.resourcesPath, "app", "app", "CineSort.png"),
        path.join(process.resourcesPath, "app", "CineSort.png"),
        path.join(__dirname, "..", "app", "CineSort.png"),
        path.join(__dirname, "..", "build", "icons", "512x512.png"),
        path.join(__dirname, "..", "build", "icons", "256x256.png"),
    ];
    
    for (const loc of locations) {
        try {
            fs.accessSync(loc);
            return loc;
        } catch {}
    }
    return null;
}

// ── Python version constants ──────────────────────────────────────────────────
// ── Python runtime resolution ─────────────────────────────────────────────────
// The decisions live in electron/runtime.js (plain Node, unit-tested): which
// architecture a venv is for, whether it can import what the server needs,
// whether a cached health answer still applies, and how a repair is built and
// promoted. What stays here is the Electron part: where state lives, what the
// user is told, and when to give up.

/** Where the health marker goes. resources/ is root-owned on deb/rpm and
 *  read-only inside an AppImage mount, so it cannot live beside the venv. */
function runtimeStateDir() {
    return app.getPath("userData");
}

function requirementsFile() {
    return path.join(process.resourcesPath || "", "requirements.txt");
}

function runtimeContext() {
    return {
        appVersion: app.getVersion(),
        requirements: runtime.readRequirementsFingerprint(requirementsFile()),
        stateDir: runtimeStateDir(),
    };
}

// Set when venv creation is impossible rather than merely failing, so the
// dialog can tell the user what to install instead of blaming the network.
let venvBlockedReason = null;

/**
 * Build the user-local runtime, or null with `venvBlockedReason` set.
 *
 * Unlike the old ensureUserVenv this never accepts an existing directory on
 * the strength of its interpreter symlink (the caller has already asked
 * runtime.runtimeHealth about it), never clears a working environment before
 * a replacement exists, and never leaves a half-installed one behind.
 */
async function buildUserRuntime(sysPyPath) {
    try {
        const python = await runtime.buildRuntime({
            systemPython: sysPyPath,
            targetDir: runtime.userVenvDir(),
            requirementsFile: requirementsFile(),
            onProgress: step => console.log(`[main] User runtime: ${step}…`),
        });
        console.log("[main] User runtime ready.");
        return python;
    } catch (e) {
        console.error("[main] Failed to build the user runtime:", e.message);
        venvBlockedReason = /ensurepip/.test(e.message)
            ? `${e.message}\n\nInstall it and relaunch CineSort:\n  ${runtime.venvPackageHint()}`
            : null;
        return null;
    }
}

/**
 * Locate or repair the Python interpreter to use.
 *
 * Strategy (in order):
 *   1. Any runtime that is verifiably healthy — a user-local rebuild first,
 *      because it only exists when the bundled one could not be used.
 *   2. Bundled venv unusable + system has the EXACT same minor version
 *      → repair symlinks (no network, instant), re-probe.
 *   3. Still unusable (different version, or foreign-arch .so files)
 *      → build a user runtime in ~/.local/share/cinesort/venv (one-time pip
 *        install — needs network; this is the normal first launch on arm64).
 *   4. Dev mode → use .venv in the project root.
 *
 * Returns { python: string, firstRun: boolean }
 */
async function findOrCreatePython() {
    const venvDir = path.join(process.resourcesPath, "venv");
    const isPackaged = fs.existsSync(venvDir);

    if (!isPackaged) {
        // Development mode
        return { python: path.join(__dirname, "..", ".venv", "bin", "python3"), firstRun: false };
    }

    const context = runtimeContext();

    // ── Fast path: any runtime that actually works ───────────────────────────
    // Health is cached per interpreter + app version + requirements
    // fingerprint, so this costs one stat on a normal launch and re-proves
    // itself after an upgrade or a dependency change.
    const existing = runtime.resolveExistingRuntime({
        resourcesPath: process.resourcesPath,
        projectRoot: path.join(__dirname, ".."),
        ...context,
    });
    if (existing && existing.python) {
        console.log(`[main] Python runtime: ${existing.source} (${existing.health.reason})`);
        return { python: existing.python, firstRun: false };
    }
    if (existing && existing.problems) {
        console.warn(`[main] No usable runtime yet — ${existing.problems.join("; ")}`);
    }

    const venvVer = runtime.readVenvPythonVersion(venvDir);
    const preferMinor = venvVer ? venvVer.minor : null;
    const sysPy = runtime.probeSystemPython(preferMinor);

    if (!sysPy) {
        await dialog.showMessageBox({
            type: "error",
            title: "Python not found",
            message: "CineSort requires Python 3.9 or later.",
            detail:
                "No compatible Python installation was found on this system.\n\n" +
                "Install Python 3.9+ from your distribution's package manager:\n" +
                "  sudo apt install python3        (Debian / Ubuntu)\n" +
                "  sudo dnf install python3        (Fedora / RHEL)\n\n" +
                "Then relaunch CineSort.",
            buttons: ["Quit"],
        });
        app.quit();
        return { python: null, firstRun: false };
    }

    // ── Repair path: system Python matches the venv's built-for version ───────
    // Only attempted when the bundled runtime is for THIS architecture: a
    // symlink repair cannot make x86_64 extensions import on arm64, and
    // trying it there only rewrote files inside a package for nothing.
    const bundledArchProblem = runtime.architectureProblem(venvDir, process.arch);
    if (bundledArchProblem) {
        console.warn(`[main] Bundled runtime is unusable here (${bundledArchProblem}) — `
                     + `rebuilding instead of repairing.`);
    } else if (venvVer && sysPy.minor === venvVer.minor) {
        const bundledPython = runtime.venvPython(venvDir);
        if (runtime.fixVenvSymlinks(venvDir, venvVer, sysPy.path)) {
            console.log(`[main] Repaired venv symlinks → ${sysPy.path}`);
            // Re-probe, uncached: the repair just changed the interpreter the
            // health answer would be about.
            if (runtime.runtimeHealth(venvDir, { ...context, stateDir: null }).ok) {
                return { python: bundledPython, firstRun: false };
            }
        }
        // repair failed or the runtime is still unusable — rebuild below
    }

    // ── Rebuild path: different version → create user venv ───────────────────
    // The C extensions in the bundled venv (pydantic-core, uvloop, httptools)
    // are compiled for Python ${venvVer?.minor ?? '?'}, so we cannot reuse them
    // with a different minor version.  Build a fresh venv instead.
    if (venvVer) {
        console.warn(
            `[main] System Python 3.${sysPy.minor} ≠ bundled venv Python 3.${venvVer.minor} — ` +
            `building user venv with system Python…`
        );
    }

    const userPython = await buildUserRuntime(sysPy.path);
    if (!userPython) {
        const reqFile = requirementsFile();
        const detail = venvBlockedReason ||
            `Python ${sysPy.minor} was found at ${sysPy.path} but installing ` +
            "the required packages failed.\n\n" +
            "Check your internet connection and try relaunching CineSort — the " +
            "next launch retries this from scratch; nothing half-installed is " +
            "kept.\n" +
            "If the problem persists, run:\n" +
            `  python3 -m venv ${runtime.userVenvDir()}\n` +
            `  ${path.join(runtime.userVenvDir(), "bin", "pip")} install --resume-retries 10 -r ${reqFile}`;
        await dialog.showMessageBox({
            type: "error",
            title: "Setup failed",
            message: "CineSort could not set up its Python environment.",
            detail,
            buttons: ["Quit"],
        });
        app.quit();
        return { python: null, firstRun: false };
    }

    return { python: userPython, firstRun: true };
}

// ── Restart-to-finish-update prompt (deb/rpm) ─────────────────────────────────
// A package upgrade replaces /opt/CineSort under the RUNNING process: the old
// code keeps running until relaunch, which looks like "the update did
// nothing". Detect it by re-reading the installed package.json (fresh from
// disk) and comparing to the version this process started with; when they
// differ, offer a restart. Checked on window focus (the natural moment —
// the user just came back from the package manager) plus a slow timer.
// AppImage upgrades don't replace files under us (the instant-switch prompt
// in update:download covers them), but the check is harmless there too.
let updatePromptShown = false;

function installedVersion() {
    try {
        const pkg = JSON.parse(fs.readFileSync(
            path.join(process.resourcesPath, "app", "package.json"), "utf8"));
        return pkg.version || null;
    } catch {
        // Dev run (no packaged resources) or a half-written file mid-upgrade —
        // try again on the next check.
        return null;
    }
}

function checkInstalledVersionChanged() {
    if (updatePromptShown || !mainWindow) return;
    const disk = installedVersion();
    if (!disk || disk === app.getVersion()) return;
    updatePromptShown = true;   // announce once per session; "Restart later" isn't nagged
    // Themed in-app prompt instead of a native dialog — the OS chrome made
    // "Restart now" read like a system reboot. The Settings update card keeps
    // a persistent restart affordance for anyone who dismissed the prompt.
    if (!pendingRestart) pendingRestart = { mode: "relaunch", latest: disk };
    mainWindow.webContents.send("update:restart-pending",
        { latest: disk, running: app.getVersion(), mode: "relaunch" });
}

function findCwd() {
    const packaged = path.join(process.resourcesPath, "app");
    const dev = path.join(__dirname, "..");
    try {
        require("fs").accessSync(path.join(packaged, "app", "main.py"));
        return packaged;
    } catch {
        return dev;
    }
}

// ── Backend log capture + crash recovery ─────────────────────────────────────
// Ring buffer of the backend's recent output. When startup fails or the
// backend keeps dying, the LAST lines are exactly what a bug report needs —
// today they only reach the terminal nobody launched the app from.
const PYLOG_MAX = 200;
const pyLog = [];
function pushPyLog(chunk) {
    for (const line of String(chunk).split(/\r?\n/)) {
        if (!line.trim()) continue;
        pyLog.push(line);
        if (pyLog.length > PYLOG_MAX) pyLog.shift();
    }
}

let quitting = false;       // set on before-quit: an exiting backend is then expected
let backendUp = false;      // false until the first waitForServer succeeds: a backend
                            // dying during startup belongs to the startup error
                            // dialog, not the crash-recovery restart
let currentPython = null;   // interpreter in use — needed to restart the backend
let lastCrashAt = 0;        // Date.now() of the previous unexpected backend exit
let recovering = false;     // a restart is in flight; don't stack a second one

/**
 * Unexpected backend exit while the window is open.
 * First crash (none in the last 60 s): restart it once, transparently —
 * covers one-off failures (OOM kill, a provider bug crashing uvicorn).
 * A second death within 60 s means restarting won't help; show the log and
 * offer Relaunch/Quit instead of leaving a dead UI.
 */
async function handleBackendExit() {
    if (quitting || !mainWindow || !backendUp) return;   // normal shutdown / still starting
    if (recovering) return;                // in-flight recovery surfaces the outcome
    recovering = true;
    try {
        const firstCrash = Date.now() - lastCrashAt > 60_000;
        lastCrashAt = Date.now();
        if (firstCrash && currentPython) {
            console.warn("[main] Backend exited unexpectedly — restarting it…");
            startPython(currentPython);
            await waitForServer(20_000);
            console.log("[main] Backend recovered.");
            if (mainWindow) mainWindow.reload();
            return;
        }
    } catch (err) {
        console.error("[main] Backend restart failed:", err.message);
    } finally {
        recovering = false;
    }

    // Repeated crash or failed restart — tell the user why, with the log.
    if (quitting || !mainWindow) return;
    const r = await dialog.showMessageBox(mainWindow, {
        type: "error",
        title: "CineSort backend stopped",
        message: "The CineSort backend keeps stopping.",
        detail: "Last backend output:\n\n" + (pyLog.slice(-30).join("\n") || "(no output captured)"),
        buttons: ["Relaunch", "Quit"],
        defaultId: 0,
        cancelId: 1,
    });
    if (r.response === 0) {
        app.relaunch();
    }
    app.quit();
}

function startPython(python) {
    currentPython = python;
    const cwd = findCwd();
    console.log(`[main] Starting uvicorn: ${python} in ${cwd}`);

    // ── Load user API keys from ~/.config/cinesort/keys.env ──────────────────
    // This ensures deb/AppImage users who set keys via the Settings UI have
    // them available to the Python process from the very first request.
    // Keys already present in process.env (e.g. from systemd or a wrapper
    // script) are never overwritten — they always take priority.
    // The backend requires this on every /api request; see attachBackendToken.
    const childEnv = { ...process.env, CINESORT_TOKEN: BACKEND_TOKEN };
    try {
        const xdgConfig = process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config");
        const keysFile  = path.join(xdgConfig, "cinesort", "keys.env");
        if (fs.existsSync(keysFile)) {
            const lines = fs.readFileSync(keysFile, "utf8").split(/\r?\n/);
            for (const line of lines) {
                const trimmed = line.trim();
                if (!trimmed || trimmed.startsWith("#")) continue;
                const eq = trimmed.indexOf("=");
                if (eq < 1) continue;
                const key   = trimmed.slice(0, eq).trim();
                const value = trimmed.slice(eq + 1).trim();
                // Only inject managed keys; never overwrite existing env vars
                if (["TMDB_API_KEY", "OMDB_API_KEY", "TMDB_LANGUAGE"].includes(key) && !(key in childEnv) && value) {
                    childEnv[key] = value;
                    console.log(`[main] Loaded ${key} from keys.env`);
                }
            }
        }
    } catch (err) {
        console.warn("[main] Could not read keys.env:", err.message);
    }
    // ─────────────────────────────────────────────────────────────────────────

    pyProc = spawn(python, ["-m", "uvicorn", "app.main:app", "--port", String(PORT), "--host", "127.0.0.1"], {
        cwd,
        env: childEnv,
        stdio: ["ignore", "pipe", "pipe"],
    });

    pyProc.stdout.on("data", d => { console.log("[py]", d.toString().trim()); pushPyLog(d); });
    pyProc.stderr.on("data", d => { console.log("[py]", d.toString().trim()); pushPyLog(d); });
    pyProc.on("exit", (code) => {
        console.log(`[py] exited with code ${code}`);
        pyProc = null;
        handleBackendExit();   // no-op on normal quit (quitting / closed window)
    });
}

/**
 * Resolve once OUR backend is serving on PORT — not merely once something is.
 *
 * The old check resolved on any HTTP response at all, a 404 from a stranger
 * included, and the window then loaded that stranger's page as the
 * application origin. findFreePort makes that reachable rather than
 * theoretical: it closes its socket before uvicorn binds, so anything local
 * can take the port in the gap. So the response has to be a 200 AND carry the
 * instance digest only a process holding this launch's token can compute.
 */
function waitForServer(timeout = 20000) {
    const expected = instanceId(BACKEND_TOKEN);
    return new Promise((resolve, reject) => {
        const start = Date.now();
        const retryOr = (reason) => {
            if (Date.now() - start > timeout) {
                reject(new Error(`Python server did not start in time (${reason})`));
            } else {
                setTimeout(check, 100);
            }
        };
        const check = () => {
            const request = http.get(
                { host: "127.0.0.1", port: PORT, path: "/api/health",
                  headers: backendHeaders() },
                (res) => {
                    let body = "";
                    res.setEncoding("utf8");
                    res.on("data", chunk => { body += chunk.slice(0, 512); });
                    res.on("end", () => {
                        if (isOwnBackendHealth(res.statusCode, body, expected)) {
                            return resolve();
                        }
                        // Either not up yet, or something else owns this port.
                        // Never treat the second case as the app: the window
                        // would load that server's pages as our own origin.
                        retryOr(`unexpected health response (HTTP ${res.statusCode})`);
                    });
                });
            request.setTimeout(5000, () => request.destroy(new Error("health timeout")));
            request.on("error", () => retryOr("not listening yet"));
        };
        check();
    });
}

/**
 * Whether libfuse2 is available. With FUSE the AppImage runtime mounts the
 * squashfs — effectively instant. Without it (Ubuntu 22.04+ default) the only
 * way to launch is APPIMAGE_EXTRACT_AND_RUN=1, which unpacks the whole
 * ~125 MB image to /tmp on EVERY launch — a multi-second startup tax that
 * FUSE-capable systems should never pay. So: force extraction only where
 * mounting genuinely can't work.
 */
function hasFuse2() {
    try {
        return execFileSync("ldconfig", ["-p"], { encoding: "utf8" }).includes("libfuse.so.2");
    } catch {
        return [
            "/usr/lib/x86_64-linux-gnu/libfuse.so.2",
            "/usr/lib/aarch64-linux-gnu/libfuse.so.2",
            "/usr/lib64/libfuse.so.2",
            "/usr/lib/libfuse.so.2",
        ].some(p => fs.existsSync(p));
    }
}

function installDesktopEntry() {
    // Detect AppImage: $APPIMAGE is set by the AppImage runtime in all modes
    // (FUSE-mounted AND --appimage-extract-and-run). The /.mount_ path check
    // only covers FUSE mode, so prefer the env var.
    const isAppImage = !!process.env.APPIMAGE || process.resourcesPath.includes("/.mount_") || process.resourcesPath.includes("/tmp/appimage_extracted");
    if (!isAppImage) return;

    const homeDir = os.homedir();
    const appsDir = path.join(homeDir, ".local", "share", "applications");
    const desktopFile = path.join(appsDir, "cinesort.desktop");

    // ── Don't shadow a system (deb/rpm) install ──────────────────────────────
    // A user-local .desktop in ~/.local/share/applications takes PRIORITY over
    // /usr/share/applications. If the deb is installed and we also register our
    // own entry, ours overrides the deb's — and if this AppImage is later moved
    // or deleted, the menu launcher runs a dead path (spinner, no window). So
    // when a system install is present we step aside, and we clean up any stale
    // entry a previous AppImage run may have left behind.
    const systemInstalled = fs.existsSync("/usr/share/applications/cinesort.desktop")
                         || fs.existsSync("/opt/CineSort/cinesort");
    if (systemInstalled) {
        try {
            if (fs.existsSync(desktopFile)) {
                fs.unlinkSync(desktopFile);
                try { execFileSync("update-desktop-database", [appsDir]); } catch {}
                console.log("[main] Removed stale AppImage desktop entry (system install present).");
            }
        } catch (e) {
            console.warn("[main] Could not remove stale desktop entry:", e.message);
        }
        console.log("[main] System (deb) install detected — skipping AppImage self-registration to avoid shadowing it.");
        return;
    }

    try {
        const iconsDir = path.join(homeDir, ".local", "share", "icons", "hicolor", "512x512", "apps");

        // ── Stable launcher path ─────────────────────────────────────────────
        // Point Exec at a copy in ~/.local/bin instead of wherever the AppImage
        // was double-clicked from, so moving/deleting the original file doesn't
        // break the menu entry (a common "won't launch" cause).
        const runningPath = process.env.APPIMAGE || process.execPath;
        const binDir = path.join(homeDir, ".local", "bin");
        const stablePath = path.join(binDir, "CineSort.AppImage");
        // Which VERSION that copy holds. The old check compared byte size, so
        // an update that happened to be the same size left the menu entry
        // launching the previous build — with no way to tell from the outside.
        const stableMarker = `${stablePath}.version`;
        let appImagePath = runningPath;
        try {
            if (runningPath !== stablePath) {
                fs.mkdirSync(binDir, { recursive: true });
                if (needsRestage(stablePath, stableMarker, app.getVersion())) {
                    stageStable(runningPath, stablePath, stableMarker, app.getVersion());
                    console.log(`[main] Staged AppImage v${app.getVersion()} to stable path: ${stablePath}`);
                }
                appImagePath = stablePath;
            }
        } catch (e) {
            console.warn("[main] Could not stage AppImage to ~/.local/bin; using original path:", e.message);
            appImagePath = runningPath;
        }

        // Find icon: search multiple locations to cover FUSE mount and extract-and-run
        const iconCandidates = [
            path.join(process.resourcesPath, "app", "app", "CineSort.png"),
            path.join(process.resourcesPath, "app", "CineSort.png"),
            path.join(__dirname, "..", "app", "CineSort.png"),
        ];
        const iconSrc = iconCandidates.find(p => fs.existsSync(p));

        fs.mkdirSync(appsDir, { recursive: true });
        fs.mkdirSync(iconsDir, { recursive: true });

        // Install all available icon sizes
        const hicolorBase = path.join(homeDir, ".local", "share", "icons", "hicolor");
        const iconSizes = ["16x16", "24x24", "32x32", "48x48", "64x64", "96x96", "128x128", "256x256", "512x512"];
        for (const size of iconSizes) {
            const sizeSrc = path.join(__dirname, "..", "build", "icons", `${size}.png`);
            if (fs.existsSync(sizeSrc)) {
                const sizeDir = path.join(hicolorBase, size, "apps");
                fs.mkdirSync(sizeDir, { recursive: true });
                fs.copyFileSync(sizeSrc, path.join(sizeDir, "cinesort.png"));
            }
        }
        // Also install the highest-res source icon
        if (iconSrc) {
            fs.copyFileSync(iconSrc, path.join(iconsDir, "cinesort.png"));
        }

        // FUSE mounting when available (fast); extract-and-run only when it
        // isn't (Ubuntu 22.04+ without libfuse2). The entry is rewritten on
        // every launch, so installing/removing libfuse2 self-corrects on the
        // next run.
        const execPrefix = hasFuse2() ? "" : "env APPIMAGE_EXTRACT_AND_RUN=1 ";
        const desktop = [
            "[Desktop Entry]",
            "Version=1.0",
            "Type=Application",
            "Name=CineSort",
            "Comment=Professional media file organizer",
            // Quoted: an AppImage under "~/My Apps" used to produce an entry
            // whose command was the text before the first space.
            `Exec=${execPrefix}${desktopExecArg(appImagePath)} --no-sandbox %U`,
            "Icon=cinesort",
            "Categories=AudioVideo;Video;Utility;",
            "Terminal=false",
            "StartupNotify=true",
            "StartupWMClass=CineSort",
        ].join("\n") + "\n";

        fs.writeFileSync(desktopFile, desktop, { mode: 0o644 });

        // Refresh icon cache and desktop database
        try { execFileSync("gtk-update-icon-cache", ["-f", "-t", path.join(homeDir, ".local", "share", "icons", "hicolor")]); } catch {}
        try { execFileSync("update-desktop-database", [appsDir]); } catch {}

        console.log("[main] Desktop entry installed:", desktopFile);
    } catch (err) {
        console.error("[main] Failed to install desktop entry:", err.message);
    }
}

// Shown the instant the window exists, while the backend is still booting.
// Colors mirror tokens.css (dark theme) so the handoff to the real UI is
// seamless. A data: URL — static, inline, no network, no new files.
const SPLASH_URL = "data:text/html;charset=utf-8," + encodeURIComponent(
    `<!doctype html><meta charset="utf-8"><title>CineSort</title><style>
    html,body{height:100%;margin:0;background:#0a0a0b;color:#6d6d76;
      font:13px system-ui,sans-serif;display:flex;align-items:center;justify-content:center}
    div{display:flex;flex-direction:column;align-items:center;gap:14px}
    i{width:22px;height:22px;border:2px solid #26262b;border-top-color:#2563eb;
      border-radius:50%;animation:s .8s linear infinite}
    @keyframes s{to{transform:rotate(1turn)}}
    </style><div><i></i>Starting CineSort…</div>`);

app.whenReady().then(async () => {
    // Set app name for proper window class matching
    app.setName("CineSort");

    // ── Window first, backend second ─────────────────────────────────────────
    // The window used to be created only after Python was probed, spawned AND
    // serving — the user stared at nothing for the entire backend boot (plus
    // the AppImage self-staging copy on first launch). Show the shell with a
    // splash immediately; the real UI replaces it the moment the server answers.
    const iconPath = getIconPath();
    console.log("[main] Icon path:", iconPath);
    const icon = iconPath ? nativeImage.createFromPath(iconPath) : null;

    mainWindow = new BrowserWindow({
        width: 1440,
        height: 920,
        minWidth: 900,
        minHeight: 500,
        title: "CineSort",
        icon: icon,
        backgroundColor: "#0a0a0b",
        autoHideMenuBar: true,
        webPreferences: {
            nodeIntegration: false,
            contextIsolation: true,
            // Explicit, though it is also Electron's default: the renderer is
            // the thing that parses filenames and provider metadata, so it is
            // the process that should not be able to reach the system
            // directly. Whether the OS-level sandbox can actually be used is
            // decided at startup — see sandboxStatus().
            sandbox: true,
            // The page has no business loading anything over http from
            // elsewhere, and nothing it loads is off-origin by design.
            webSecurity: true,
            preload: path.join(__dirname, "preload.js"),
        },
    });

    // Try setting icon again after window creation
    if (icon && !icon.isEmpty()) {
        mainWindow.setIcon(icon);
    }

    mainWindow.loadURL(SPLASH_URL);

    // In tray mode the window is hidden, not destroyed: "closed" then never
    // fires, mainWindow stays valid, and re-opening from the tray is instant.
    mainWindow.on("close", (event) => {
        if (trayEnabled && !app.isQuitting) {
            event.preventDefault();
            mainWindow.hide();
        }
    });

    mainWindow.on("closed", () => {
        mainWindow = null;
    });

    // Resolve a free port BEFORE starting Python so a stale instance holding
    // 47299 can never block this launch.
    PORT = await findFreePort(47299);
    console.log(`[main] Using port ${PORT}`);

    // Before anything loads that URL: the backend will refuse every /api
    // request that does not carry this launch's capability.
    attachBackendToken();

    // Resolve Python — repairs broken venv symlinks or builds a user venv as
    // needed.  Must complete before startPython() is called.
    const { python, firstRun } = await findOrCreatePython();
    if (!python) return;  // dialog shown + app.quit() already called
    if (!mainWindow) return;  // splash closed by the user — app is quitting

    startPython(python);

    // Allow more time on the very first launch (user venv pip install already
    // completed, but uvicorn cold-start with freshly installed packages is slower).
    const serverTimeout = firstRun ? 60_000 : 20_000;

    try {
        await waitForServer(serverTimeout);
        // The backend owns the preference (one value for the shell and the
        // page); read it once the server can answer.
        const settings = await getBackend("/api/settings");
        if (settings && settings.keep_in_tray) setTrayEnabled(true);
    } catch (err) {
        // Same UX family as the "Python not found" dialog: never vanish
        // silently — show WHY, and make the log one click away from a bug
        // report. (Missing dependency in a user-built venv is the classic
        // cause, seen live during v1.3.0 rpm testing on Fedora.)
        console.error(err.message);
        const r = await dialog.showMessageBox({
            type: "error",
            title: "CineSort could not start",
            message: "The backend server did not start.",
            detail: "Last backend output:\n\n" + (pyLog.slice(-30).join("\n") || "(no output captured)"),
            buttons: ["Copy details & Quit", "Quit"],
            defaultId: 0,
            cancelId: 1,
        });
        if (r.response === 0) {
            clipboard.writeText(pyLog.join("\n") || err.message);
        }
        app.quit();
        return;
    }

    backendUp = true;
    if (!mainWindow) return;  // splash closed during backend boot

    mainWindow.loadURL(`http://127.0.0.1:${PORT}`);

    // Restart-to-finish-update watcher (see checkInstalledVersionChanged).
    // Registered only now: firing it against the splash page would consume the
    // once-per-session prompt where no renderer is listening.
    mainWindow.on("focus", checkInstalledVersionChanged);
    setInterval(checkInstalledVersionChanged, 60_000);

    // AppImage self-registration (desktop entry, icons, ~/.local/bin staging).
    // Synchronous fs work — on first launch it copies the whole AppImage — so
    // it runs deliberately AFTER the UI is up, off the perceived-startup path.
    installDesktopEntry();

    // Running IS the health check for the last AppImage replacement: this
    // process either is the new version (drop the backup) or is not and the
    // new executable is gone (put the backup back).
    try { reconcileAppImageBackup(); }
    catch (err) { console.warn("[main] Could not settle the update backup:", err.message); }
});

// ── Tray mode ────────────────────────────────────────────────────────────────
// Watch folders only run while the backend lives, so on the desktop the
// flagship background feature stopped the moment the window closed — while the
// Docker image ran it 24/7. Tray mode closes that gap. Opt-in: the backend is
// an HTTP server on 127.0.0.1, and keeping one alive invisibly is not something
// to switch on for people who never asked.
let tray = null;
let trayEnabled = false;
let watchesPaused = false;
let watchCount = 0;
let watchPollTimer = null;

const WATCH_POLL_MS = 60_000;

function showMainWindow() {
    if (!mainWindow) { createWindow(); return; }
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.show();
    mainWindow.focus();
}

function buildTrayMenu() {
    if (!tray) return;
    const watching = watchesPaused
        ? "Watching paused"
        : `Watch folders: ${watchCount} active`;
    tray.setContextMenu(Menu.buildFromTemplate([
        { label: "Open CineSort", click: showMainWindow },
        { type: "separator" },
        { label: watching, enabled: false },
        {
            label: watchesPaused ? "Resume watching" : "Pause watching",
            click: async () => {
                // A runtime pause on the backend — the saved rules are never
                // rewritten, so "pause" cannot outlive the session as
                // "everything is disabled and I don't remember why".
                const next = !watchesPaused;
                if (await postBackend("/api/watch-pause", { paused: next })) {
                    watchesPaused = next;
                    buildTrayMenu();
                }
            },
        },
        { type: "separator" },
        { label: "Quit CineSort", click: () => { app.isQuitting = true; app.quit(); } },
    ]));
    tray.setToolTip(watchesPaused ? "CineSort — watching paused" : `CineSort — ${watching}`);
}

function postBackend(pathname, body) {
    return new Promise(resolve => {
        const payload = JSON.stringify(body);
        const req = http.request(
            { host: "127.0.0.1", port: PORT, path: pathname, method: "POST",
              headers: backendHeaders({ "Content-Type": "application/json",
                                        "Content-Length": Buffer.byteLength(payload) }) },
            res => { res.resume(); resolve(res.statusCode === 200); });
        req.on("error", () => resolve(false));
        req.write(payload);
        req.end();
    });
}

function getBackend(pathname) {
    return new Promise(resolve => {
        http.get({ host: "127.0.0.1", port: PORT, path: pathname,
                   headers: backendHeaders() }, res => {
            let data = "";
            res.on("data", c => { data += c; });
            res.on("end", () => { try { resolve(JSON.parse(data)); } catch { resolve(null); } });
        }).on("error", () => resolve(null));
    });
}

async function refreshWatchState() {
    const data = await getBackend("/api/watches");
    if (!data) return;
    watchCount = (data.watches || []).filter(w => w.enabled !== false).length;
    if (typeof data.paused === "boolean") watchesPaused = data.paused;
    buildTrayMenu();
}

function enableTray() {
    if (tray) return;
    // The same icon the window and the Docker image use.
    const icon = nativeImage
        .createFromPath(path.join(findCwd(), "app", "CineSort.png"))
        .resize({ width: 22, height: 22 });
    tray = new Tray(icon);
    tray.on("click", showMainWindow);
    buildTrayMenu();
    refreshWatchState();
    watchPollTimer = setInterval(refreshWatchState, WATCH_POLL_MS);
}

function disableTray() {
    if (watchPollTimer) { clearInterval(watchPollTimer); watchPollTimer = null; }
    if (tray) { tray.destroy(); tray = null; }
}

function setTrayEnabled(enabled) {
    trayEnabled = !!enabled;
    if (trayEnabled) enableTray(); else disableTray();
}

// The renderer's Settings save mirrors the value here so the change is live
// without a restart. A boolean is the entire payload — nothing to validate
// beyond its shape.
ipcMain.handle("tray:set", (event, enabled) => {
    if (!fromOwnPage(event)) return false;
    setTrayEnabled(!!enabled);
    return trayEnabled;
});

app.on("second-instance", () => {
    // Whatever the user double-clicked, what they wanted was this window.
    if (!mainWindow || mainWindow.isDestroyed()) return;
    if (!mainWindow.isVisible()) mainWindow.show();
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
});

app.on("window-all-closed", () => {
    // In tray mode the app deliberately outlives its window: quitting here
    // would kill the very watch loop the feature exists to keep running.
    if (trayEnabled) return;
    quitting = true;   // the backend's SIGTERM exit below is expected — no recovery
    if (pyProc) {
        pyProc.kill("SIGTERM");
    }
    app.quit();
});

// How long the backend gets to finish what it was doing. SIGTERM starts
// uvicorn's graceful shutdown, which is where CineSort stops admitting work,
// waits for the job in flight and closes its provider connections. Quitting
// out from under that turns a finishing batch into an interrupted one.
const BACKEND_STOP_TIMEOUT_MS = 12_000;
let stoppingBackend = false;

app.on("before-quit", (event) => {
    quitting = true;
    if (!pyProc) return;
    if (stoppingBackend) return;        // second pass: let the quit through
    stoppingBackend = true;
    event.preventDefault();

    const child = pyProc;
    const finish = () => {
        clearTimeout(deadline);
        app.quit();                     // now unopposed
    };
    const deadline = setTimeout(() => {
        console.warn("[main] backend did not stop in time; killing it");
        try { child.kill("SIGKILL"); } catch (err) { /* already gone */ }
        finish();
    }, BACKEND_STOP_TIMEOUT_MS);

    child.once("exit", finish);
    child.kill("SIGTERM");
});
