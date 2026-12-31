const { contextBridge, ipcRenderer, webUtils } = require("electron");

contextBridge.exposeInMainWorld("electronAPI", {
    isElectron: true,
    // Open the native OS file/folder picker (main process owns the dialog).
    // Resolves to an array of absolute paths, or [] if the user cancelled.
    // `opts.properties` is a subset of Electron's dialog properties; the main
    // process clamps it to a safe whitelist.
    pickPaths: (opts) => ipcRenderer.invoke("dialog:open", opts),
    // Reveal a path in the OS file manager. Resolves to true if handled.
    showInFolder: (fullPath) => ipcRenderer.invoke("shell:showItem", fullPath),
    // Downloads have no UI in the Electron renderer — the CSV export hands its
    // URL to the OS browser instead (main.js restricts it to this backend).
    openExternal: (url) => ipcRenderer.invoke("shell:openExternal", url),
    openHelp: (key, version) => ipcRenderer.invoke("shell:openHelp", key, version),
    supportsUpdate: names => ipcRenderer.invoke("update:supports", names),
    // Desktop tray mode. Mirrors the saved setting into the running shell so
    // toggling it in Settings takes effect without a restart.
    setTray: (enabled) => ipcRenderer.invoke("tray:set", !!enabled),
    // webUtils.getPathForFile() is the Electron 32+ supported way to resolve
    // the real filesystem path from a File object dropped into the renderer.
    // We guard against failures so a broken sandbox or missing API never
    // surfaces as an uncaught exception in the renderer.
    getPathForFile: (file) => {
        try {
            return webUtils.getPathForFile(file) || "";
        } catch (err) {
            console.error("[preload] getPathForFile failed:", err.message);
            return "";
        }
    },
    // One-click update download (Settings). The main process picks the right
    // deb/rpm/AppImage for this install, requires a published size AND sha256
    // and verifies both, and stages the file in its private updates directory.
    // Takes no arguments by design — the renderer cannot influence what is
    // downloaded or from where.
    //
    // Every update call resolves to a STRUCTURED state, so the UI never has to
    // infer what happened from an error string:
    //   {ok:true,  state:"downloaded",      name, file, pkgType, latest, canInstall}
    //   {ok:false, state:"busy"|"none"|"unavailable"|"failed", error}
    // "unavailable" is also what a release whose assets carry no checksum
    // produces — the error says so rather than pretending none was published
    // for this platform.
    downloadUpdate: () => ipcRenderer.invoke("update:download"),
    // Install the update downloadUpdate() verified. deb/rpm go through the
    // system package manager under polkit authorization; AppImage is replaced
    // in place, keeping the previous executable until the new one starts.
    // Takes no arguments by design — the main process only installs the file
    // it downloaded itself, re-hashed immediately before install. States:
    //   {ok:true,  state:"installed"}                     deb/rpm done
    //   {ok:true,  state:"restart-pending", backup}       AppImage replaced
    //   {ok:false, state:"cancelled",  retryable:true}    polkit dismissed
    //   {ok:false, state:"failed",     retryable:true}    nothing was changed
    //   {ok:false, state:"busy"|"none"}
    installUpdate: () => ipcRenderer.invoke("update:install"),
    // Download progress callback. Payload is {pct, transferred, total} from
    // current mains, or a bare 0-100 number from older ones — the UI handles
    // both. Re-registering replaces the previous listener so reopening
    // Settings can't stack duplicates.
    onUpdateProgress: (cb) => {
        ipcRenderer.removeAllListeners("update:download-progress");
        ipcRenderer.on("update:download-progress", (_evt, p) => cb(p));
    },
    // Fired when an installed update awaits a restart (deb/rpm upgrade seen
    // on disk, or a replaced AppImage). Payload: {latest, running, mode}.
    // The renderer shows the themed restart prompt.
    pendingRestart: () => ipcRenderer.invoke("update:pending"),
    onUpdateRestartPending: (cb) => {
        ipcRenderer.removeAllListeners("update:restart-pending");
        ipcRenderer.on("update:restart-pending", (_evt, info) => cb(info));
    },
    // Perform the restart a pending update requires. Takes no arguments —
    // the main process decided relaunch-vs-AppImage-spawn at install time;
    // the button only expresses consent. States:
    //   {ok:true,  state:"restarting"}
    //   {ok:false, state:"restart-failed", restored, error}   old build is back
    //   {ok:false, state:"none"}
    restartApp: () => ipcRenderer.invoke("update:restart"),
});
