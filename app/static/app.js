/* ═══════════════════════════════════════════════════════════════
   Media Renamer — Frontend Application
   Dual-pane layout: Original files ↔ New names
   ═══════════════════════════════════════════════════════════════ */

(() => {
"use strict";

/* ─── State ───────────────────────────────────────────────── */
let scannedFiles = [];   // raw from /api/scan
let matchResults = [];   // raw from /api/match
let selectedSet = new Set(); // indices in scannedFiles that are checked
let activeJob = null;         // owned from first await through cleanup, even after Start over
let sessionGen = 0;
let modalGen = 0;
let reviewRequest = 0;
let audioRequest = 0;
const pendingNames = new WeakMap();

function reviewGuard() {
    const id = ++reviewRequest, dialog = modalGen, revision = reviewRevision();
    return () => id === reviewRequest && dialog === modalGen && !activeJob
        && revision === reviewRevision();
}

function rowGuard(idx) {
    const file = scannedFiles[idx], revision = rowRevision(idx), gen = sessionGen;
    return () => {
        const i = scannedFiles.indexOf(file);
        return gen === sessionGen && i >= 0 && rowRevision(i) === revision ? i : -1;
    };
}
// Windowed rendering of large reviews (see "Only the rows in view are on the
// page"). Up here because restoring the theme at startup already asks whether
// the review is windowed.
const WINDOW_THRESHOLD = 200;        // rows; up to this every row is mounted
const WINDOW_BUFFER_ROWS = 16;       // mounted beyond each edge of what is visible
const FALLBACK_ROW_HEIGHT = 34;      // px, until a row has been measured
const FALLBACK_VIEWPORT_ROWS = 30;   // when the pane has no height to report
const SPACER_CLASS = "row-spacer";
// The height of a row, measured from one that is mounted, and measured again
// after anything that can change it: a resize or zoom, a theme, a font arriving.
let measuredRowHeight = null;
// Why the last plan request failed, or null once one has succeeded. While it
// is set Rename is unavailable: the match no longer carries a conflict list
// of its own, so a plan is the only check there is. Declared here because
// updateFooter reads it from the first render on.
let planFailure = null;
let forecastRows = null;
let planPending = false;

function beginJob(kind) {
    if (activeJob) return null;   // protects every activation route, not just disabled buttons
    const job = { kind, gen: sessionGen, polling: false, settings: planSettings() };
    activeJob = job;
    updateFooter();
    return job;
}
function ownsJob(job) { return !!job && activeJob === job && job.gen === sessionGen; }
function finishJob(job) {
    if (activeJob !== job) return;
    activeJob = null;
    if (planPending) schedulePlanRefresh();
    if (job.gen !== sessionGen && job.resetStatus === statusRevision) {
        status(job.kind === "rename"
            ? "Previous request ended. Check History for recorded file changes."
            : "Previous task ended. Ready to scan again.", 100, null);
    }
    updateFooter();
}

// A row's revision includes both its source data and its current decision.
// Compare by source identity, never by its former position in the arrays.
function rowRevision(i) { return JSON.stringify([scannedFiles[i], matchResults[i] || null]); }
function captureRows(files) {
    const indices = new Map(scannedFiles.map((f, i) => [f, i]));
    return new Map(files.map(f => {
        const i = indices.get(f);
        return [f.path, { file: f, revision: rowRevision(i), selected: selectedSet.has(i) }];
    }));
}
function rowUnchanged(snapshot, i) {
    return snapshot && snapshot.file === scannedFiles[i] && snapshot.revision === rowRevision(i);
}
function mergeMatches(results, snapshots, explicit, settings) {
    const applied = new Set();
    const indices = new Map(scannedFiles.map((f, i) => [f.path, i]));
    for (const result of results || []) {
        const i = indices.get(result.original);
        const before = snapshots.get(result.original);
        if (i === undefined || !rowUnchanged(before, i)) continue;
        if (result.reason === "Cancelled before matching") continue;
        if (isMusic(result) && (settings.template !== elTemplate.value
                || settings.output_dir !== (elDest?.value.trim() || null))) {
            result.stale = true;
            result.plan_error = "The template or Destination changed while matching — run Match again.";
        }
        matchResults[i] = result;
        applied.add(result.original);
        // A choice made for the file that used to be at this path: the
        // server did not use it, and it is not kept to be sent again.
        if (result.correction_outdated) delete scannedFiles[i].correction;
        // Selection changes made while waiting are decisions too.
        if (before.selected !== selectedSet.has(i)) continue;
        if (explicit && result.matched) selectedSet.add(i);
        applyConfidenceGate([i]);
    }
    return applied;
}

class StaleReview extends Error {
    constructor() { super("The review changed while checking it — review the rows and try again."); }
}
function reviewRevision() {
    return JSON.stringify([sessionGen, scannedFiles, matchResults, [...selectedSet], planSettings(), reviewFloor()]);
}
const isElectron = !!(window.electronAPI && window.electronAPI.isElectron);
const canShowInFolder = isElectron && typeof window.electronAPI.showInFolder === "function";

/* ─── API token ────────────────────────────────────────────────
   Every /api call is an authority over the user's files, so a server that
   requires a token gets one on every request. Three sources, in order:

     * the URL FRAGMENT (#token=…) — the recommended way to open a CineSort
       that lives on a server, because a fragment is never sent to the server
       and so never lands in an access log;
     * the query string (?token=…), for anyone who types it that way;
     * localStorage, so a reload and a bookmark keep working.

   Read once, saved, and removed from the address bar immediately. The desktop
   app needs none of this: its shell injects the header for its own window and
   the token never enters the page at all.

   Deliberately the first thing in this file after the Electron flag: the
   startup checks below call api() while the page is still parsing, so a
   token adopted any later is adopted too late. */
const RELEASES_URL = "https://github.com/aiulian25/cinesort/releases";
const TOKEN_KEY = "cinesort.token";
const TOKEN_HEADER = "X-CineSort-Token";

function readTokenFromUrl() {
    for (const raw of [location.hash.slice(1), location.search.slice(1)]) {
        const value = new URLSearchParams(raw).get("token");
        if (value) return value;
    }
    return "";
}

function adoptToken() {
    const fromUrl = readTokenFromUrl();
    if (!fromUrl) return;
    try { localStorage.setItem(TOKEN_KEY, fromUrl); } catch { /* private mode */ }
    // Out of the address bar, so it is not in the next screenshot or bookmark.
    history.replaceState(null, "", location.pathname);
}

function apiToken() {
    try {
        return sessionStorage.getItem(TOKEN_KEY) || localStorage.getItem(TOKEN_KEY) || "";
    } catch { return ""; }
}

/* `keep` chooses how long the device stays signed in: localStorage outlives
   the browser, sessionStorage ends with the tab. Never both, so signing out
   of one cannot leave the other behind. */
function storeToken(token, keep) {
    try {
        sessionStorage.removeItem(TOKEN_KEY);
        localStorage.removeItem(TOKEN_KEY);
        if (token) (keep ? localStorage : sessionStorage).setItem(TOKEN_KEY, token);
    } catch { /* private mode */ }
}

function tokenIsKept() {
    try { return !!localStorage.getItem(TOKEN_KEY); } catch { return false; }
}

adoptToken();

/* ─── Sign-in ──────────────────────────────────────────────────
   A server reached from another machine answers 401 with sign_in until the
   page holds its session token (app/core/login.py). The screen covers the
   app; a successful sign-in reloads, so the app starts once, signed in,
   rather than recovering from every request that was refused meanwhile. */
function showSignIn() {
    const screen = document.getElementById("login-screen");
    if (!screen.classList.contains("hidden")) return;
    screen.classList.remove("hidden");
    document.querySelector(".app").inert = true;
    document.getElementById("login-password").focus();
}

document.getElementById("login-form").addEventListener("submit", async event => {
    event.preventDefault();
    const field = document.getElementById("login-password");
    const button = document.getElementById("login-submit");
    const message = document.getElementById("login-error");
    button.disabled = true;
    message.textContent = "";
    try {
        const answer = await api("/api/login", {
            method: "POST", body: JSON.stringify({ password: field.value }),
        });
        storeToken(answer.token, document.getElementById("login-keep").checked);
        location.reload();
    } catch (error) {
        message.textContent = error.message;
        button.disabled = false;
        field.select();
    }
});

// Desktop presentation: the OS window frames the app, so sections go
// edge-to-edge (see style.css "Desktop edge-to-edge"). Browser/Docker
// keeps the card look. Same flag, presentation only.
if (isElectron) document.body.classList.add("desktop");
let draggedIdx = null;   // index being dragged
let draggedFrom = null;  // 'left' or 'right'
let focusedIdx = null;   // keyboard-focused row (DEL/arrow navigation)

// Confidence thresholds. These are STARTUP FALLBACKS only — the real values
// come from GET /api/settings (backend LOW_CONFIDENCE_THRESHOLD /
// REVIEW_CONFIDENCE_THRESHOLD, env-overridable per deployment), adopted in
// checkKeysOnStartup() so every build target shares one source of truth.
// low: at/below this a match is never auto-selected for renaming.
// review: below this a match shows the review triangle / footer count.
let LOW_CONFIDENCE = 0.4;
let instanceReview = 0.6;
let profileReview = null;
let settingsRevision = 0;

function reviewFloor() {
    return Math.max(instanceReview, profileReview ?? 0);
}

function setProfileReview(profile) {
    const previous = reviewFloor();
    profileReview = profile?.review_confidence ?? null;
    if (previous !== reviewFloor()) refreshReviewFloor();
}

function refreshReviewFloor() {
    if (!matchResults.some(m => m?.matched)) return;
    schedulePlanRefresh();
    renderLeft();
    renderRight();
    updateFooter();
}

/* ─── Suggestions and decisions ────────────────────────────────
   The server says whether a match may be renamed without a person
   (`decision`, with `reason_codes` — app/core/decision.py). A checked box
   selects a FILE, for matching as much as for renaming; whether its match
   may be renamed is a separate question, answered here:

     * a hand-typed name or a record picked by id is the user's own decision;
     * a confirmed match needs nothing more;
     * a suggestion held only for the reasons below becomes renameable when
       the user ticks that row (`approved`) — never through bulk selection;
     * a suggestion held for any other reason is a contradiction, and stays
       out of every rename until it is corrected by a pick or a typed name. */
const DECISION_CONFIRMED = "confirmed";
const DECISION_REVIEW = "review";
// A track conflict is approvable because the conflict has been SHOWN: the
// Choose-release dialog lists it, and ticking the row is the answer.
const APPROVABLE_REASONS = new Set(["below_floor", "needs_review", "imported_plan", "id_unresolved",
                                    "track_conflict", "track_claimed_twice"]);
const REVIEW_REASON_WORDS = {
    below_floor: "confidence is below the review threshold",
    needs_review: "the file could not be placed on the release for certain",
    track_conflict: "the file's own tags say it is a different track",
    track_claimed_twice: "another file was placed on the same track",
    imported_plan: "proposed by an imported plan",
    competing_candidates: "several records fit",
    year_conflict: "the year in the filename is a different release",
    title_position_conflict: "its episode title belongs to a different episode",
    id_conflict: "the id in the name is contradicted",
    id_unresolved: "the id in the name could not be looked up, so this is the title search's answer",
    companion_held: "its video is held",
};

function needsReview(m) {
    if (!m || !m.matched) return false;
    const codes = m.reason_codes || [];
    // Picking a series or episode order settles similarity only. A subtitle
    // can inherit both the pin and a contradiction from its video.
    if (m.needs_review || codes.some(code => code !== "below_floor")) return true;
    if (m.manual) return false;
    if (m.pinned) {
        return m.decision !== DECISION_CONFIRMED
            && !(m.decision === DECISION_REVIEW && codes.includes("below_floor"));
    }
    // Legacy unpinned results have only a score. Profiles may raise the floor.
    return codes.length > 0 || (m.decision && m.decision !== DECISION_CONFIRMED)
        || !(m.score >= reviewFloor());
}

function needsCorrection(m) {
    return needsReview(m) && (m.reason_codes || []).some(code => !APPROVABLE_REASONS.has(code));
}

function mayRename(m) {
    if (!m || !m.matched) return false;
    if (!needsReview(m)) return true;
    return !!m.approved && !needsCorrection(m);
}

function reviewReasons(m) {
    return (m.reason_codes || []).map(code => REVIEW_REASON_WORDS[code] || code.replaceAll("_", " "));
}

/* Leave every suggestion unchecked. Confirmed matches, hand-typed names,
   picks by id and rows the user has approved keep their selection. */
function applyConfidenceGate(indices = matchResults.map((_, i) => i)) {
    for (const i of indices) {
        const m = matchResults[i];
        if (m && m.matched && !mayRename(m)) selectedSet.delete(i);
    }
}

/* ─── DOM refs ────────────────────────────────────────────── */
const $ = s => document.querySelector(s);
const $id = s => document.getElementById(s);

const elScanPath    = $id("scan-path");
const elRecursive   = $id("recursive");
const elIncludeExtras = $id("include-extras");

/* Scan results carry a `skipped` count (release samples and Extras folders the
   scanner left out). Silence about them would read as files going missing. */
function scanSummary(data) {
    // A cancelled walk returns nothing on purpose — half a folder presented as
    // the whole folder is worse than no answer.
    if (data.cancelled) return "Scan cancelled — nothing was listed";
    const found = `Found ${data.files.length} media file(s)`;
    return data.skipped ? `${found} · ${data.skipped} sample(s)/extra(s) skipped` : found;
}
const elTemplate    = $id("template");
const elSource      = $id("datasource");
const elAction      = $id("action");
const elDest        = $id("dest-path");
const elWriteSidecars = $id("write-sidecars");
const elDestBrowse  = $id("btn-dest-browse");

const btnScan   = $id("btn-scan");
const btnBrowse = $id("btn-browse");
const btnMatch  = $id("btn-match");
const btnSaveReview = $id("btn-save-review");
const btnResumeReview = $id("btn-resume-review");
const btnRename = $id("btn-rename");
const btnHistory = $id("btn-history");

const leftList   = $id("left-list");
const rightList  = $id("right-list");
const leftCount  = $id("left-count");
const rightCount = $id("right-count");

const statusBar  = $id("status-bar");
const statusText = $id("status-text");
const progressFill = $id("progress-fill");

const modalOverlay = $id("modal-overlay");
const modalTitle   = $id("modal-title");
const modalBody    = $id("modal-body");
const modalClose   = $id("modal-close");

const keyBanner        = $id("key-banner");
const bannerOpenSettings = $id("banner-open-settings");
const bannerDismiss    = $id("banner-dismiss");

const btnReview        = $id("btn-review");
const statHigh         = $id("stat-high");
const statReview       = $id("stat-review");

/* View filter for the dual pane (All / Matched / Unmatched).
   Filters what is VISIBLE only — selection (checkboxes) decides what renames. */
let viewFilter = "all";
/* Text filter (the pane twin of the Browse dialog's "Filter this folder…").
   Same visibility-only contract as viewFilter; composes with it (AND). */
let paneFilterText = "";
function rowHiddenCls(i) {
    if (viewFilter !== "all") {
        const matched = !!(matchResults[i] && matchResults[i].matched);
        if ((viewFilter === "matched") !== matched) return " row-hidden";
    }
    if (paneFilterText) {
        const hay = (scannedFiles[i]?.filename || "") + " " + (matchResults[i]?.new_name || "");
        if (!hay.toLowerCase().includes(paneFilterText)) return " row-hidden";
    }
    return "";
}

/* Action controls: Rename button (label + enabled), Review button, the
   confidence chips, and the bulk-selection buttons — all in the top bar / New
   names header now that the footer is gone. */
function updateFooter() {
    let ready = 0, review = 0;
    let changed = forecastRows && forecastRows.length !== scannedFiles.length;
    for (let i = 0; i < scannedFiles.length; i++) {
        const m = matchResults[i];
        if (m && m.matched) {
            if (selectedSet.has(i) && mayRename(m) && !m.stale && !m.plan_error
                    && m.original === scannedFiles[i].path && m.new_path) ready++;
            if (needsReview(m)) review++;
        }
        const old = forecastRows?.[i];
        if (old && (old.file !== scannedFiles[i] || old.match !== m || old.path !== m?.new_path
                || old.selected !== (selectedSet.has(i) && mayRename(m) && !m.stale))) changed = true;
    }
    if (changed) schedulePlanRefresh();
    // A plan that could not be made means nobody has checked where these
    // files would land. Rename waits for one that succeeds.
    btnRename.disabled = !!activeJob || ready === 0 || !!planFailure;
    btnRename.title = planFailure
        ? `The plan could not be checked (${planFailure}) — Rename is available again once it can.`
        : "";
    btnScan.disabled = !!activeJob;
    btnBrowse.disabled = !!activeJob;
    btnMatch.disabled = !!activeJob || scannedFiles.length === 0;
    // There is nothing to save before a scan, and saving mid-run would
    // snapshot a review that is still moving.
    if (btnSaveReview) btnSaveReview.disabled = !!activeJob || scannedFiles.length === 0;
    if (btnResumeReview) btnResumeReview.disabled = !!activeJob;
    const label = btnRename.querySelector(".btn-label");
    if (label) label.textContent = ready > 0 ? `Rename ${ready} file${ready === 1 ? "" : "s"}` : "Rename";
    if (btnReview) {
        btnReview.classList.toggle("hidden", review === 0);
        btnReview.textContent = `Review ${review} match${review === 1 ? "" : "es"}`;
    }
    if (statHigh && statReview) {
        const high = matchResults.filter(r => r && r.matched && !needsReview(r)).length;
        statHigh.classList.toggle("hidden", high === 0);
        statHigh.textContent = `${high} high`;
        statReview.classList.toggle("hidden", review === 0);
        statReview.textContent = `${review} review`;
    }
    // Bulk-selection buttons only make sense once a match has produced rows to
    // act on — same appear-after-match rule as the high/review chips above.
    const anyResult = matchResults.some(r => r);
    for (const id of ["bulk-matched", "bulk-high", "bulk-clear-unmatched"]) {
        $id(id)?.classList.toggle("hidden", !anyResult);
    }
    // Identical-file comparison needs files, not matches: "which of these did
    // I download twice" is a question you ask before matching anything.
    $id("bulk-identical")?.classList.toggle("hidden", scannedFiles.length < 2);
}

/* ─── Start over (brand button) ───────────────────────────── */
/* Reset detaches the review, not the backend operation. Keep its job claim
   until its request settles; History remains available throughout. */
function startOver() {
    resetRemap();
    clearCapacity();
    sessionGen++;
    clearTimeout(_planTimer);
    clearTimeout(_planRetryTimer);
    planFailure = null;
    planRetries = 0;
    pendingEditions = [];
    pendingSelections = [];
    delete window._pendingMatchFiles;
    delete window._pendingSelectionGroup;
    closeModal();
    scannedFiles = [];
    matchResults = [];
    selectedSet = new Set();
    focusedIdx = null;
    elScanPath.value = "";
    viewFilter = "all";
    paneFilterText = "";
    const pf = $id("pane-filter");
    if (pf) pf.value = "";
    document.querySelectorAll("#view-filter .seg-btn").forEach(b =>
        b.classList.toggle("on", b.dataset.filter === "all"));
    btnMatch.disabled = true;
    btnRename.disabled = true;
    renderLeft();
    renderRight();
    updateFooter();
    updateTemplatePreview();   // back to the no-files hint state
    if (activeJob) {
        status(activeJob.kind === "rename"
            ? "Review cleared. The rename may still be running; check History for recorded results."
            : "Review cleared. The previous task may still be running; wait for it to finish.", 0, null);
        activeJob.resetStatus = statusRevision;
    } else statusHide();
    // Persist the cleared scan path — without this, restorePrefs() resurrects
    // the old folder on the next load and "Start over" looks like it did
    // nothing. (Template/source/action/theme are prefs, not session state;
    // they persist unchanged.)
    persistPrefs();
}
$id("btn-home")?.addEventListener("click", startOver);

/* Jump to the first match that needs review */
btnReview?.addEventListener("click", () => {
    for (let i = 0; i < matchResults.length; i++) {
        const m = matchResults[i];
        if (needsReview(m)) {
            revealRow(i, "center");
            focusRow(i);
            break;
        }
    }
});

/* Segmented view filter (left pane header) */
document.querySelectorAll("#view-filter .seg-btn").forEach(b => {
    b.addEventListener("click", () => {
        viewFilter = b.dataset.filter;
        document.querySelectorAll("#view-filter .seg-btn").forEach(x => x.classList.toggle("on", x === b));
        renderLeft();
        renderRight();
    });
});

/* Pane text filter. Debounced ~120 ms: both panes fully re-render on change,
   and typing a word over a 1,000-row batch shouldn't cost one render per
   keystroke (same reasoning as the template preview's debounce). */
let _paneFilterTimer = null;
$id("pane-filter")?.addEventListener("input", e => {
    clearTimeout(_paneFilterTimer);
    _paneFilterTimer = setTimeout(() => {
        paneFilterText = e.target.value.trim().toLowerCase();
        renderLeft();
        renderRight();
    }, 120);
});
// Shield the pane shortcuts: Delete over the panes REMOVES files from the
// batch — keystrokes typed into the filter box must never reach them.
$id("pane-filter")?.addEventListener("keydown", e => {
    if (e.key !== "Escape") e.stopPropagation();   // Esc still closes modals
});

/* ─── First-run key check ─────────────────────────────────── */
let appSettings = null;   // cached /api/settings (tmdb_enabled, omdb_enabled, …)
(async function checkKeysOnStartup() {
    try {
        const s = await api("/api/settings");
        if (settingsRevision) return;
        // Adopt the backend's confidence thresholds (single source of truth;
        // env-overridable per deployment). Fallback literals above cover the
        // brief window before this resolves and offline/startup races.
        adoptEffectiveSettings(s);
    } catch {
        // Non-fatal — banner stays hidden if the request fails
    }
})();

bannerOpenSettings.addEventListener("click", () => {
    keyBanner.classList.add("hidden");
    showSettings();
});
bannerDismiss.addEventListener("click", () => keyBanner.classList.add("hidden"));

/* ─── Helpers ─────────────────────────────────────────────── */
/* Which long-running job the Cancel button would stop, or null when there is
   nothing to stop. A scan and a match are never in flight at once — the UI
   disables the button that starts the other one. */
let cancellableJob = null;
// The id of the run this client is watching, learned from the progress poll.
// Cancelling by kind alone meant "stop whatever is running", which with a
// watch rule or a second tab in play is not necessarily this client's work.

const cancelBtn = $id("status-cancel");
let statusRevision = 0;
function hideStatusLater(ms) {
    const revision = statusRevision, gen = sessionGen;
    setTimeout(() => {
        if (revision === statusRevision && gen === sessionGen && !activeJob) statusHide();
    }, ms);
}

function showCancel(job) {
    cancellableJob = job || null;
    if (!cancelBtn) return;
    const stopping = !!(cancellableJob && activeJob?.stopping);
    cancelBtn.textContent = stopping ? "Cancelling…" : "Cancel";
    cancelBtn.disabled = stopping;
    cancelBtn.classList.toggle("hidden", !cancellableJob);
}

/* ─── Dialogs: one wrapper, because a dialog is more than a visible panel ──
   Showing an overlay used to be all there was: no name, no initial focus, no
   containment, and no way back. Tab walked straight out of the dialog into
   the page behind it — where the Rename button is — and the document
   shortcuts (F2, Delete, Ctrl+A) still acted on the rows underneath. Every
   overlay now opens and closes through here, so the semantics cannot be
   forgotten at one of twenty call sites. */
const openDialogs = [];   // innermost last

const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), ' +
                  'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function dialogIsOpen() {
    return openDialogs.length > 0;
}

function focusableWithin(panel) {
    return [...panel.querySelectorAll(FOCUSABLE)]
        .filter(el => !el.classList.contains("hidden"));
}

function openDialog(overlay, { labelledBy, initialFocus } = {}) {
    overlay.classList.remove("hidden");
    const panel = overlay.querySelector(".glass-panel") || overlay;
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    if (labelledBy) panel.setAttribute("aria-labelledby", labelledBy);
    // Re-rendered content is not a second opening: the browse dialog redraws
    // its own body, and taking a new `returnTo` then would hand focus back to
    // something inside the dialog on close.
    const already = openDialogs.find(entry => entry.overlay === overlay);
    if (already) { already.panel = panel; return; }
    openDialogs.push({ overlay, panel, returnTo: document.activeElement });
    (initialFocus || focusableWithin(panel)[0] || panel).focus?.();
}

function closeDialog(overlay) {
    overlay.classList.add("hidden");
    const index = openDialogs.findIndex(entry => entry.overlay === overlay);
    if (index < 0) return;
    const [entry] = openDialogs.splice(index, 1);
    entry.returnTo?.focus?.();
}

function openModal() {
    modalGen++;
    openDialog(modalOverlay, { labelledBy: "modal-title" });
}

function closeModal() {
    modalGen++;
    releaseQuestion = null;
    closeDialog(modalOverlay);
    if (pendingEditions.length) Promise.resolve().then(offerEditionChoice);
    modalOverlay.classList.remove("modal-wide");   // reset the browser's wide variant
}

/* Tab containment. Capture phase so it runs before anything a dialog's own
   body wired up, and only ever for the innermost dialog. */
document.addEventListener("keydown", e => {
    if (e.key !== "Tab" || !dialogIsOpen()) return;
    const { panel } = openDialogs[openDialogs.length - 1];
    const stops = focusableWithin(panel);
    if (stops.length === 0) { e.preventDefault(); return; }
    const first = stops[0], last = stops[stops.length - 1];
    const active = document.activeElement;
    if (!panel.contains?.(active)) { e.preventDefault(); first.focus(); return; }
    if (e.shiftKey && active === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && active === last) { e.preventDefault(); first.focus(); }
}, true);

/* ─── Announcements ───────────────────────────────────────────
   The visible status line is written on every progress tick ("Scanning… 1,240
   items"), which as a live region would read every tick out loud. The live
   element is separate and only hears a message whose WORDING changed — the
   numbers in it are stripped before comparing — so a run announces "Scanning…"
   once, not forty times. */
const statusLive = $id("status-live");
let lastAnnounced = null;

function announce(msg) {
    if (!statusLive) return;
    const shape = String(msg).replace(/\d[\d,.]*/g, "#");
    if (shape === lastAnnounced) return;
    lastAnnounced = shape;
    statusLive.textContent = msg;
}

function status(msg, pct, job) {
    statusRevision++;
    announce(msg);
    statusBar.classList.remove("hidden");
    statusText.textContent = msg;
    progressFill.classList.remove("loading");
    if (pct === undefined) {
        progressFill.classList.add("loading");
    } else {
        progressFill.style.width = pct + "%";
    }
    // A local edit can report a message while Match continues. Keep Cancel
    // attached to that job; explicit null marks a completed/detached status.
    showCancel(job === undefined
        ? (activeJob && ownsJob(activeJob) && activeJob.polling ? activeJob.kind : null)
        : job);
}
function statusDone(msg) {
    status(msg, 100, null);
    hideStatusLater(2500);
}
function statusHide() {
    statusRevision++;
    statusBar.classList.add("hidden");
    showCancel(null);
    // Nothing is being reported now, so the next message is news again even
    // if it repeats the last one.
    lastAnnounced = null;
    if (statusLive) statusLive.textContent = "";
}

async function pollOwnedJob(job) {
    if (!ownsJob(job) || !job.polling) return;
    try {
        const p = await api(`/api/${job.kind}-progress`);
        if (!ownsJob(job) || !job.polling || !p.job_id || p.request_id !== job.requestId) return;
        if (job.stopping && !job.sent) {
            job.sent = true;
            try {
                const answer = await api(`/api/${job.kind}-cancel?job_id=${encodeURIComponent(p.job_id)}`,
                                         { method: "POST" });
                if (!answer.ok) job.sent = false;
            } catch { job.sent = false; }
        }
        if (!p.active || job.stopping || !ownsJob(job) || !job.polling) return;
        if (job.kind === "scan") {
            statusText.textContent = `Scanning… ${p.seen.toLocaleString()} items · ${p.media.toLocaleString()} media files`;
        } else if (p.total > 0 && job.kind !== "duplicates") {
            const files = p.files ? ` (${p.files} file${p.files === 1 ? "" : "s"})` : "";
            statusText.textContent = job.kind === "match"
                ? `Matching group ${p.current}/${p.total}: ${p.group}${files}…`
                : `Renaming ${p.current}/${p.total}: ${p.file}…`;
            progressFill.classList.remove("loading");
            progressFill.style.width = Math.round(100 * p.current / p.total) + "%";
        }
    } catch { /* Retain an early stop across transient poll failures. */ }
}

function requestStop(job) {
    if (!ownsJob(job) || job.stopping) return;
    job.stopping = true;
    showCancel(job.kind);
    return pollOwnedJob(job);
}

cancelBtn?.addEventListener("click", () => {
    if (activeJob && cancellableJob === activeJob.kind) return requestStop(activeJob);
});

async function jobRequest(job, url, options) {
    if (!ownsJob(job)) throw new Error("Review changed");
    // Correlation only. The server assigns its own job ID at admission.
    job.requestId = globalThis.crypto?.getRandomValues
        ? Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-")
        : `${Date.now()}-${Math.random()}-${Math.random()}`;
    job.polling = true;
    const ticker = setInterval(() => pollOwnedJob(job), 1000);
    try {
        return await api(url, { ...options, headers: { "X-CineSort-Request": job.requestId } });
    } finally {
        clearInterval(ticker);
        job.polling = false;
        if (ownsJob(job)) showCancel(null);
    }
}

function fmt(bytes) {
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1048576) return (bytes/1024).toFixed(1) + " KB";
    if (bytes < 1073741824) return (bytes/1048576).toFixed(1) + " MB";
    return (bytes/1073741824).toFixed(2) + " GB";
}

async function api(url, opts = {}) {
    const token = apiToken();
    const res = await fetch(url, {
        ...opts,
        headers: {
            "Content-Type": "application/json",
            ...(token ? { [TOKEN_HEADER]: token } : {}),
            ...(opts.headers || {}),
        },
    });
    if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        if (body.sign_in) showSignIn();
        // Keep the readable sentence AND the structure, so a caller that can
        // place the errors on its fields does, and everything else still
        // shows words.
        const error = new Error(errorText(body, res.statusText));
        error.detail = body.detail;
        throw error;
    }
    return res.json();
}

/* A refusal as words, whichever of the three shapes the server sent. A
   per-field refusal carries an object, and FastAPI's own validation carries a
   LIST of {msg}; both used to read as "[object Object]" or a bare
   "Unprocessable Entity", including every batch-size limit. */
function errorText(body, statusText) {
    const detail = body.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
        const messages = detail.map(item => item && item.msg).filter(Boolean);
        if (messages.length) return messages.join("; ");
    }
    if (detail && detail.errors) {
        return Object.entries(detail.errors).map(([, why]) => why).join("; ");
    }
    return body.message || statusText;
}

/* ─── Drag & Drop (whole window) ──────────────────────────── */
/* External OS drags are accepted ANYWHERE in the window — a drop shouldn't
   miss just because it landed outside the left pane. Internal row drags
   (draggedIdx !== null) are owned by the row handlers in R; the document
   handlers ignore them. Everything hangs off document so re-rendering the
   panes' innerHTML can never detach a listener mid-drag. */
let dragCounter = 0;

function isFileDrag(e) {
    // During dragenter/dragover only the TYPES are readable, not the data.
    const types = (e.dataTransfer && e.dataTransfer.types) || [];
    return Array.from(types).some(t => t === "Files" || t === "text/uri-list");
}

function clearDragHighlight() {
    dragCounter = 0;
    const dz = $id("drop-zone");
    if (dz) dz.classList.remove("drag-hover");
    document.body.classList.remove("dragging-over");
}

document.addEventListener("dragenter", e => {
    e.preventDefault();
    if (!isFileDrag(e)) return;   // internal row drag — no highlight
    dragCounter++;
    const dz = $id("drop-zone");
    if (dz) dz.classList.add("drag-hover");
    document.body.classList.add("dragging-over");
});
document.addEventListener("dragleave", e => {
    e.preventDefault();
    if (!isFileDrag(e)) return;
    if (--dragCounter <= 0) clearDragHighlight();
});
document.addEventListener("dragover", e => {
    // Must be prevented continuously or the browser refuses the drop.
    e.preventDefault();
    // Don't clobber the "move" effect the row handlers set for internal drags.
    if (isFileDrag(e) && e.dataTransfer) e.dataTransfer.dropEffect = "copy";
});
// A cancelled drag (Esc / dropped outside the window) fires dragend but not
// necessarily dragleave — without this the highlight ring sticks forever.
document.addEventListener("dragend", clearDragHighlight);
document.addEventListener("drop", e => {
    e.preventDefault();
    clearDragHighlight();
    if (!isFileDrag(e)) return;   // internal row drag that missed a row
    // A modal (browse / history / settings) is open — don't scan behind it.
    if (!modalOverlay.classList.contains("hidden")) return;
    handleExternalDrop(e);
});

function handleExternalDrop(e) {
    let files = Array.from(e.dataTransfer.files || []);

    // Some Chromium builds (notably Linux/Wayland) deliver drops with an empty
    // `files` list while the same File objects sit in `items` — recover them.
    if (files.length === 0 && e.dataTransfer.items) {
        files = Array.from(e.dataTransfer.items)
            .filter(item => item.kind === "file")
            .map(item => item.getAsFile())
            .filter(Boolean);
    }

    // ── Electron: webUtils.getPathForFile gives full filesystem path ──
    if (window.electronAPI && window.electronAPI.getPathForFile && files.length > 0) {
        try {
            const paths = files
                .map(f => window.electronAPI.getPathForFile(f))
                .filter(p => p && p.length > 0);
            if (paths.length > 0) {
                handleDroppedPaths(paths);
                return;
            }
        } catch (ex) {
            console.warn("electronAPI.getPathForFile failed:", ex);
        }
    }

    // ── Also try legacy file.path (older Electron) ──
    if (files.length > 0 && files[0].path) {
        const paths = files.map(f => f.path).filter(Boolean);
        if (paths.length > 0) {
            handleDroppedPaths(paths);
            return;
        }
    }

    // ── Browser: try file:// URIs from data transfer ──
    let paths = [];
    for (const t of e.dataTransfer.types) {
        const data = e.dataTransfer.getData(t);
        if (data && data.includes("file://")) {
            paths = data
                .split(/\r?\n/)
                .filter(l => l.trim().startsWith("file://"))
                .map(u => decodeURIComponent(u.trim().replace(/^file:\/\//, "")));
            if (paths.length > 0) break;
        }
    }

    if (paths.length > 0) {
        handleDroppedPaths(paths);
        return;
    }

    // ── Fallback: ask user for the folder ──
    if (files.length > 0) {
        showLocateDialog(files.map(f => f.name));
        return;
    }

    // Nothing usable arrived (Wayland drops can deliver before the drag data
    // is readable). Never fail silently — silence reads as "the app is broken".
    statusDone("Couldn't read the dropped files — try again, or use Add Files.");
}

function showLocateDialog(filenames) {
    modalTitle.textContent = "Locate Files";
    const nameList = filenames.slice(0, 5).map(n => `<code>${esc(n)}</code>`).join("<br>");
    const more = filenames.length > 5 ? `<br><span style="color:var(--txt3)">…and ${filenames.length - 5} more</span>` : "";
    modalBody.innerHTML = `
        <p style="color:var(--txt2);margin-bottom:10px">
            Dropped <strong>${filenames.length}</strong> file(s):
        </p>
        <div style="margin-bottom:14px;font-size:11px;line-height:1.6;color:var(--txt3)">${nameList}${more}</div>
        <p style="color:var(--txt2);margin-bottom:8px">
            Enter the folder containing these files:
        </p>
        <div style="display:flex;gap:6px">
            <input type="text" id="locate-path" class="glass-input mono" style="flex:1;font-size:12px"
                   placeholder="/path/to/folder" spellcheck="false" value="${esc(elScanPath.value)}">
            <button class="glass-btn btn-scan" id="locate-go">Scan</button>
        </div>
        <p style="color:var(--txt3);font-size:10px;margin-top:8px">
            The browser can't read full file paths for security reasons.
        </p>`;
    openModal();

    const locateInput = $id("locate-path");
    const locateGo = $id("locate-go");
    locateInput.focus();
    setTimeout(() => locateInput.select(), 50);

    async function go() {
        const dir = locateInput.value.trim();
        if (!dir) { locateInput.focus(); return; }

        // Build full paths: dir + each filename
        const fullPaths = filenames.map(name => dir.replace(/\/$/, "") + "/" + name);
        closeModal();

        // Also set the scan path for convenience
        elScanPath.value = dir;

        await scanPaths(fullPaths);
    }

    locateGo.addEventListener("click", go);
    locateInput.addEventListener("keydown", e => { if (e.key === "Enter") go(); });
}

/* One question per ambiguous group, asked in turn. Each answer re-requests
   ONLY that group's files and names the group (`selected_group`), so the
   server applies the pick there and nowhere else. The dialog used to hold
   the whole file list of the Match click and re-send it all with the chosen
   id — which the server then applied to every group: two unrelated films
   both became the one the user picked, pinned and remembered. */
let pendingSelections = [];

function queueSelections(selections) {
    pendingSelections.push(...selections);
    showNextSelection();
}

function showNextSelection() {
    while (pendingSelections.length) {
        const selection = pendingSelections.shift();
        const paths = new Set(selection.group_files || []);
        const files = scannedFiles.filter(f => paths.has(f.path));
        if (!files.length) continue;       // those rows were removed meanwhile
        window._pendingSelectionGroup = selection.group_key || null;
        // Which provider these candidate ids belong to. A TV search that fell
        // back to the other source offers ITS candidates now, and answering
        // with one of those ids has to query that provider — not the one in
        // the Source dropdown, which would fetch a different show entirely.
        window._pendingSelectionSource = selection.source || null;
        showSelectionDialog(selection.group_name, selection.candidates, files,
                            selection.media, selection.total_candidates, selection.tmdb_more_available);
        return;
    }
    delete window._pendingSelectionGroup;
    delete window._pendingSelectionSource;
    // Every question answered (or skipped): now the plan can be checked as a
    // whole, the way a Match without questions is.
    refreshPlan()
        .then(plan => { if (plan.revision === reviewRevision() && plan.conflicts.length) showConflictsDialog(plan.conflicts); })
        .catch(() => { /* Rename re-checks before it submits anything */ })
        .finally(offerEditionChoice);
}

/* Same grouping the server uses: title, detected type and year. */
/* The id a file names, as one comparable word. Files that carry different
   ids are different records however alike their titles are — the matcher
   groups them apart (app/main.py _group_key), and so must a pick. */
function providerIdTag(file) {
    const ids = file.provider_ids || {};
    if (ids.tmdb !== undefined && ids.tmdb !== null) return `tmdb:${ids.tmdb}`;
    return ids.imdb ? `imdb:${ids.imdb}` : "";
}

function sameMatchGroup(a, b) {
    return a.clean_name === b.clean_name && a.media_type === b.media_type
        && (a.year ?? null) === (b.year ?? null)
        && providerIdTag(a) === providerIdTag(b);
}

/* The Technical section of View metadata. Only appears once a file has
   actually been inspected — an empty section claiming nothing is worse than
   no section, and the probe is an explicit act. */
function technicalHtml(file) {
    const m = file.probed;
    if (!m) return "";
    const video = m.video || {};
    const rows = [
        ["Resolution", video.width && video.height ? `${video.width}×${video.height}${m.resolution ? ` (${m.resolution})` : ""}` : null],
        ["Video codec", [video.codec, video.profile].filter(Boolean).join(" · ")],
        ["Frame rate", video.frame_rate ? `${video.frame_rate} fps` : null],
        ["Duration", describeDuration(m.duration)],
        ["Bitrate", describeBitrate(m.bitrate)],
        ["Container", m.container],
        ["Audio", (m.audio || []).map(describeStreamAudio).join("  |  ")],
        ["Subtitles", (m.subtitles || []).map(s => s.language || s.codec).filter(Boolean).join(", ")],
    ].filter(([, value]) => value);
    if (!rows.length) return "";

    let html = `<div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">
        <div><strong>Technical</strong> <span class="tag" title="Read from the file itself, not from its name">measured</span></div>`;
    html += rows.map(([label, value]) =>
        `<div><strong>${esc(label)}:</strong> ${esc(value)}</div>`).join("");
    return html + `</div>`;
}

/* ─── Reading what a file actually is — FEAT-005 ──────────────────
   The probe is optional and external (ffprobe), so the dialog says what is
   missing rather than hiding the action. Measured values are labelled as
   measured everywhere they appear; nothing merges them with the filename's
   claims. */

const PROBE_BATCH_LIMIT = 100;

function describeStreamAudio(stream) {
    return [stream.codec, stream.layout || (stream.channels ? `${stream.channels}ch` : null),
            stream.language, stream.title].filter(Boolean).join(" · ");
}

function describeDuration(seconds) {
    if (!seconds && seconds !== 0) return null;
    const whole = Math.round(seconds);
    const h = Math.floor(whole / 3600), m = Math.floor((whole % 3600) / 60), s = whole % 60;
    return h ? `${h}h ${m}m ${s}s` : `${m}m ${s}s`;
}

function describeBitrate(bits) {
    if (!bits) return null;
    return bits >= 1000000 ? `${(bits / 1000000).toFixed(1)} Mbps`
                           : `${Math.round(bits / 1000)} kbps`;
}

function probeRowHtml(row) {
    if (row.error) {
        return `<div style="padding:8px 0;border-top:1px solid var(--border)">
            <div style="font-size:12px;color:var(--txt)">${esc(row.filename)}</div>
            <div style="font-size:11px;color:var(--amber);margin-top:3px">${esc(row.error)}</div>
        </div>`;
    }
    const m = row.measured || {};
    const video = m.video || {};
    const facts = [
        video.width && video.height ? `${video.width}×${video.height}` : null,
        m.resolution, video.codec, video.frame_rate ? `${video.frame_rate} fps` : null,
        describeDuration(m.duration), describeBitrate(m.bitrate),
        m.streams_truncated ? "Track list shortened" : null,
    ].filter(Boolean).join("  ·  ");
    const audio = (m.audio || []).map(describeStreamAudio).filter(Boolean);
    const subtitles = (m.subtitles || []).map(s => s.language || s.codec).filter(Boolean);

    let html = `<div style="padding:8px 0;border-top:1px solid var(--border)">
        <div style="font-size:12px;color:var(--txt)">${esc(row.filename)}</div>
        <div style="font-size:11px;color:var(--txt2);margin-top:3px">${esc(facts) || "no video stream"}
            <span class="tag" title="Read from the file itself">measured</span></div>`;
    if (audio.length) {
        html += `<div style="font-size:11px;color:var(--txt3);margin-top:2px">Audio: ${esc(audio.join("  |  "))}</div>`;
    }
    if (subtitles.length) {
        html += `<div style="font-size:11px;color:var(--txt3);margin-top:2px">Subtitles: ${esc(subtitles.join(", "))}</div>`;
    }
    for (const clash of row.disagreements || []) {
        html += `<div style="font-size:11px;color:var(--amber);margin-top:3px">
            The name says <strong>${esc(String(clash.claimed))}</strong>, the file is
            <strong>${esc(String(clash.measured))}</strong> (${esc(clash.field)}).</div>`;
    }
    return html + `</div>`;
}

async function showMediaProbe(files) {
    modalTitle.textContent = files.length === 1 ? "Inspect media" : `Inspect ${files.length} files`;
    modalBody.innerHTML = `<div style="text-align:center;padding:18px;color:var(--txt3)"><span class="spinner"></span></div>`;
    openModal();

    const batch = files.slice(0, PROBE_BATCH_LIMIT);
    let data;
    try {
        data = await api("/api/media/probe", {
            method: "POST", body: JSON.stringify({ files: batch }),
        });
    } catch (err) {
        modalBody.innerHTML = `<p style="color:var(--txt2);font-size:12px;line-height:1.6">${esc(err.message)}</p>
            <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
                <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button>
            </div>`;
        return;
    }
    if (modalOverlay.classList.contains("hidden")) return;

    let html = `<p style="color:var(--txt2);font-size:12px;margin-bottom:4px">
        Read from the files themselves, not from their names.`;
    if (data.disagreeing) {
        html += ` <span style="color:var(--amber)">${data.disagreeing} file(s) are not what their name says.</span>`;
    }
    if (files.length > batch.length) {
        html += ` Showing the first ${batch.length} of ${files.length}.`;
    }
    html += `</p>`;
    // Remember it on the row: View metadata's Technical section shows what
    // was actually measured, and re-probing to render a dialog would be
    // a subprocess per click.
    for (const row of data.results || []) {
        const file = scannedFiles.find(f => f.path === row.path);
        if (file) file.probed = row.measured || null;
    }
    html += (data.results || []).map(probeRowHtml).join("");
    html += `<div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
        <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button>
    </div>`;
    modalBody.innerHTML = html;
}

/* ─── Named organization profiles — FEAT-004 ──────────────────────
   Switching from a film library to a music one means changing the action,
   the destination, the template, the source and how sure CineSort has to be.
   A profile is that bundle under a name: one choice instead of five, with no
   half-applied state in between.

   Applying one fills the same controls a person would have filled and then
   invalidates the plan the way any settings change does. It runs nothing.
   The template-only presets beside it are untouched — they answer a smaller
   question and some people only ever want that one. */

let _profiles = [];
let profileRequest = 0;

async function loadProfiles() {
    const request = ++profileRequest;
    try {
        const data = await api("/api/profiles");
        if (request !== profileRequest) return;
        _profiles = data.profiles || [];
    } catch {
        return;
    }
    renderProfileSelect();
}

function renderProfileSelect() {
    const select = $id("profile-select");
    if (!select) return;
    const current = select.value;
    select.textContent = "";
    const none = document.createElement("option");
    none.value = "";
    none.textContent = _profiles.length ? "None" : "No profiles yet";
    select.appendChild(none);
    for (const profile of _profiles) {
        const option = document.createElement("option");
        option.value = profile.name;
        // textContent, never markup: the name is whatever somebody typed.
        option.textContent = profile.name;
        select.appendChild(option);
    }
    const active = _profiles.find(p => p.name.toLowerCase() === current.toLowerCase());
    select.value = active?.name || "";
    setProfileReview(active);
}

function currentProfileSnapshot(name) {
    return {
        name,
        template: elTemplate.value,
        action: elAction.value,
        datasource: elSource.value,
        destination: elDest?.value.trim() || "",
        subfolders: !!(elRecursive && elRecursive.checked),
        include_extras: !!(elIncludeExtras && elIncludeExtras.checked),
        write_sidecars: !!(elWriteSidecars && elWriteSidecars.checked),
    };
}

function applyProfile(name) {
    const profile = _profiles.find(p => p.name === name);
    setProfileReview(profile);
    if (!profile) return;
    if (profile.template) elTemplate.value = profile.template;
    if (profile.action && [...elAction.options].some(o => o.value === profile.action)) elAction.value = profile.action;
    if (profile.datasource && [...elSource.options].some(o => o.value === profile.datasource)) elSource.value = profile.datasource;
    if (elDest && typeof profile.destination === "string") elDest.value = profile.destination;
    if (elRecursive && typeof profile.subfolders === "boolean") elRecursive.checked = profile.subfolders;
    if (elIncludeExtras && typeof profile.include_extras === "boolean") elIncludeExtras.checked = profile.include_extras;
    if (elWriteSidecars && typeof profile.write_sidecars === "boolean") elWriteSidecars.checked = profile.write_sidecars;

    persistPrefs();
    updateActionUI();
    updateTemplatePreview();
    highlightActivePreset?.();
    // Same path any settings change takes: the plan is invalidated and
    // rebuilt, visibly, rather than left describing the old settings.
    onPlanSettingsChanged();
    renderLeft();
    renderRight();
    updateFooter();
    const strict = profile.review_confidence != null
        ? ` · review at ${Math.round(reviewFloor() * 100)}%` : "";
    statusDone(`Profile "${profile.name}" applied${strict}`);
}

async function showProfileManager() {
    const request = ++profileRequest;
    modalTitle.textContent = "Profiles";
    modalBody.innerHTML = `<div style="text-align:center;padding:14px;color:var(--txt3)"><span class="spinner"></span></div>`;
    openModal();

    let data;
    try {
        data = await api("/api/profiles");
        if (request !== profileRequest) return;
    } catch (err) {
        modalBody.innerHTML = `<p class="browse-error">${esc(err.message)}</p>`;
        return;
    }
    _profiles = data.profiles || [];
    renderProfileSelect();

    let html = `<p style="color:var(--txt2);font-size:12px;margin-bottom:10px">
        A profile stores the action, destination, template, source and the
        scan toggles under one name. Its review threshold can only make
        CineSort <strong>stricter</strong> than this instance's
        ${Math.round((data.review_confidence ?? 0.6) * 100)}% — never looser.</p>`;
    html += `<div style="display:flex;gap:8px;align-items:center;padding-bottom:10px;border-bottom:1px solid var(--border)">
        <input type="text" id="profile-name" class="glass-input" style="flex:1"
               placeholder="Name this bundle…" maxlength="40" spellcheck="false">
        <label class="cb-label" title="Only ever raises the bar">
            <span>Review at</span>
            <input type="number" id="profile-threshold" class="glass-input mono" style="width:72px"
                   min="0" max="1" step="0.05" placeholder="default">
        </label>
        <button class="glass-btn btn-scan" id="profile-save">Save current settings</button>
    </div>`;

    if (!_profiles.length) {
        html += `<p style="color:var(--txt3);font-size:11px;margin-top:12px">
            No profiles yet. Set up the controls the way you want them, then save them here.</p>`;
    } else {
        html += `<div class="candidate-list" style="margin-top:12px">`;
        _profiles.forEach((profile, pi) => {
            const facts = [profile.action, profile.datasource,
                           profile.destination || "in place",
                           profile.review_confidence != null
                               ? `review ${Math.round(profile.effective_review_confidence * 100)}%` : null]
                .filter(Boolean).join("  ·  ");
            html += `<div class="candidate-item">
                <div style="flex:1;min-width:0">
                    <div style="font-weight:500;font-size:12px;color:var(--txt)">${esc(profile.name)}</div>
                    <div style="font-size:10px;color:var(--txt3);margin-top:3px">${esc(facts)}</div>
                    <div style="font-size:10px;color:var(--txt3);margin-top:2px;word-break:break-all"><code>${esc(profile.template || "(template unchanged)")}</code></div>
                </div>
                <button class="glass-btn profile-apply" data-pi="${pi}" style="padding:4px 12px;font-size:11px">Apply</button>
                <button class="glass-btn profile-delete" data-pi="${pi}" style="padding:4px 10px;font-size:11px">Delete</button>
            </div>`;
        });
        html += `</div>`;
    }
    html += `<p id="profile-error" style="color:var(--red);font-size:11px;min-height:14px;margin-top:8px"></p>`;

    modalBody.innerHTML = html;
    $id("profile-save")?.addEventListener("click", saveCurrentProfile);
    modalBody.querySelectorAll(".profile-apply").forEach(button =>
        button.addEventListener("click", () => {
            const profile = _profiles[Number(button.dataset.pi)];
            closeModal();
            $id("profile-select").value = profile.name;
            applyProfile(profile.name);
        }));
    modalBody.querySelectorAll(".profile-delete").forEach(button =>
        button.addEventListener("click", () => deleteProfile(_profiles[Number(button.dataset.pi)])));
    $id("profile-name")?.focus();
}

async function saveCurrentProfile() {
    const name = ($id("profile-name")?.value || "").trim();
    const error = $id("profile-error");
    if (!name) { $id("profile-name")?.focus(); return; }
    const thresholdField = $id("profile-threshold");
    const body = currentProfileSnapshot(name);
    if (thresholdField && thresholdField.value !== "") {
        body.review_confidence = Number(thresholdField.value);
    }
    try {
        await api("/api/profiles", { method: "POST", body: JSON.stringify(body) });
    } catch (err) {
        if (error) error.textContent = err.message;
        return;
    }
    await showProfileManager();
    statusDone(`Profile "${name}" saved`);
}

async function deleteProfile(profile) {
    if (!profile) return;
    if (!await confirmDialog(`Delete the profile "${profile.name}"?`,
                             { okText: "Delete", danger: true })) return;
    try {
        await api(`/api/profiles/${encodeURIComponent(profile.name)}`, { method: "DELETE" });
    } catch (err) {
        statusDone("Could not delete that profile: " + err.message);
        return;
    }
    _profiles = _profiles.filter(p => p.name !== profile.name);
    renderProfileSelect();
    await showProfileManager();
}

/* ─── Comparing two candidates — FEAT-003 ─────────────────────────
   A list of cards answers "which looks right". It does not answer "what is
   actually different between these two", which is the whole of a remake or
   a same-named reboot: both cards show a title, a year and a truncated
   overview, and both look the same.

   Ticking two fetches their detail and puts them side by side, field against
   field, with the provider and endpoint each came from. A field a provider
   does not carry is SAID to be missing rather than left blank — a blank cell
   reads as "no seasons", and "TVmaze does not publish this" is different
   information. */

const COMPARE_ROWS = [
    ["title", "Title"],
    ["original_title", "Original title"],
    ["year", "Year"],
    ["status", "Status"],
    ["genres", "Genres"],
    ["seasons", "Seasons"],
    ["episodes", "Episodes"],
    ["imdb_id", "IMDb ID"],
    ["id", "Provider ID"],
];

function selectionSource() {
    return window._pendingSelectionSource || elSource.value;
}

function wireCompare(candidates, isMovie, source, choose, back) {
    const run = $id("cmp-run"), hint = $id("cmp-hint");
    if (!run) return;
    const boxes = [...modalBody.querySelectorAll(".cmp-box")];
    const ticked = () => boxes.filter(b => b.checked).map(b => Number(b.dataset.ci));

    const refresh = () => {
        const picked = ticked();
        run.disabled = picked.length !== 2;
        hint.textContent = picked.length === 2
            ? "Ready — compare these two."
            : `Tick two to see what differs (${picked.length} ticked).`;
        // Never more than two: a third tick is the user changing their mind
        // about the first, not asking for a three-way table.
        boxes.forEach(b => { b.disabled = picked.length >= 2 && !b.checked; });
    };
    boxes.forEach(b => b.addEventListener("change", refresh));
    run.addEventListener("click", () => {
        const picked = ticked();
        if (picked.length === 2) {
            showComparison(picked.map(i => candidates[i]), isMovie, source, choose, back);
        }
    });
    refresh();
}

function comparisonCell(record, key) {
    if (key === "imdb_id" && record.imdb_warning) {
        return `<span style="color:var(--amber)">Unknown · ${esc(record.imdb_warning)}</span>`;
    }
    if (record.error) return `<span style="color:var(--amber)">—</span>`;
    const value = record[key];
    if (Array.isArray(value)) {
        return value.length ? esc(value.join(", "))
            : `<span style="color:var(--txt3)">none listed</span>`;
    }
    if (value === null || value === undefined || value === "") {
        return `<span style="color:var(--txt3)" title="${esc(record.source)} does not publish this field">not provided</span>`;
    }
    return esc(String(value));
}

async function showComparison(picked, isMovie, source, choose, back) {
    modalTitle.textContent = "Compare candidates";
    modalBody.innerHTML = `<div style="text-align:center;padding:18px;color:var(--txt3)"><span class="spinner"></span></div>`;

    let data;
    try {
        data = await api("/api/compare", {
            method: "POST",
            body: JSON.stringify({
                kind: isMovie ? "movie" : "tv",
                candidates: picked.map(c => ({ id: c.id, source: c.datasource || source })),
            }),
        });
    } catch (err) {
        modalBody.innerHTML = `<p class="browse-error">${esc(err.message)}</p>
            <div style="margin-top:12px"><button class="glass-btn" id="cmp-back">Back to the list</button></div>`;
        $id("cmp-back")?.addEventListener("click", back);
        return;
    }
    const records = data.records || [];

    let html = `<p style="color:var(--txt2);font-size:12px;margin-bottom:12px">
        What actually differs between these two. Pick one, or go back.</p>`;
    html += `<table class="cmp-table"><tr><th></th>`;
    records.forEach((record, index) => {
        const label = record.error ? `Candidate ${index + 1}` : (record.title || `Candidate ${index + 1}`);
        html += `<th>${esc(label)}</th>`;
    });
    html += `</tr>`;
    for (const [key, label] of COMPARE_ROWS) {
        if (isMovie && (key === "seasons" || key === "episodes")) continue;
        // A row where both sides agree is not evidence; the point is the
        // difference, so matching values are dimmed rather than hidden.
        const values = records.map(r => JSON.stringify(r[key] ?? null));
        const same = values.length === 2 && values[0] === values[1];
        html += `<tr${same ? ' class="cmp-same"' : ""}><td class="cmp-label">${esc(label)}</td>`;
        html += records.map(r => `<td>${comparisonCell(r, key)}</td>`).join("");
        html += `</tr>`;
    }
    html += `<tr><td class="cmp-label">Overview</td>`;
    html += records.map(r => `<td style="font-size:10.5px;color:var(--txt3);line-height:1.5">${
        r.error ? `<span style="color:var(--amber)">${esc(r.error)}</span>` : comparisonCell(r, "overview")}</td>`).join("");
    html += `</tr><tr><td class="cmp-label">Source</td>`;
    html += records.map(r => `<td style="font-size:10.5px;color:var(--txt3)">${
        esc(r.provenance ? `${r.provenance.provider} ${r.provenance.endpoint}` : (r.source || "—"))}</td>`).join("");
    html += `</tr></table>`;

    html += `<div style="display:flex;gap:8px;margin-top:14px;align-items:center">
        <button class="glass-btn" id="cmp-back">Back to the list</button>
        <span style="flex:1"></span>`;
    picked.forEach((c, index) => {
        html += `<button class="glass-btn btn-scan cmp-choose" data-pi="${index}"
                 style="padding:4px 12px;font-size:11px">Use ${esc(records[index]?.title || c.name || `candidate ${index + 1}`)}</button>`;
    });
    html += `</div>`;

    modalBody.innerHTML = html;
    $id("cmp-back")?.addEventListener("click", back);
    modalBody.querySelectorAll(".cmp-choose").forEach(button =>
        button.addEventListener("click", e => choose(picked[Number(button.dataset.pi)], e)));
    // Keyboard users land on the first action rather than nowhere; the modal's
    // focus trap (FIX-028) keeps Tab inside this table's buttons.
    $id("cmp-back")?.focus();
}

const PROVIDER_NAMES = { tmdb: "TMDb", omdb: "OMDb (IMDb)", tvmaze: "TVmaze" };

function showSelectionDialog(groupName, candidates, filesToMatch, media, total, tmdbMore = false) {
    const isMovie = media === "movie";
    modalTitle.textContent = "Select best match for \"" + groupName + "\"";

    // Say when the list is a slice. It was silently capped at ten, so a title
    // with twenty matches looked like a title with ten.
    const hidden = Math.max(0, (total || candidates.length) - candidates.length);
    let html = `<p style="color:var(--txt2);margin-bottom:12px;font-size:12px">Multiple matches found. Select the correct ${isMovie ? "movie" : "show"}:</p>`;
    if (hidden) {
        html += `<p style="color:var(--txt3);margin-bottom:10px;font-size:11px">Showing the first ${candidates.length} of ${total} local choices. If none of these is right, close this and rename the file with a more specific name, then Match again.</p>`;
    }
    if (tmdbMore) {
        html += `<p>TMDb reports more search results. Only the first page was fetched.</p>`;
    }
    html += `<div class="candidate-list">`;

    let candidateIndex = 0;
    for (const c of candidates) {
        const year = c.year ? ` (${c.year})` : "";
        const rating = c.rating ? ` ⭐ ${c.rating.toFixed(1)}` : "";
        const posterUrl = safeUrl(c.poster);
        const poster = posterUrl
            ? `<img src="${esc(posterUrl)}" style="width:40px;height:60px;object-fit:cover;border-radius:4px;">`
            : `<div style="width:40px;height:60px;background:var(--glass-hover);border-radius:4px;"></div>`;
        const overview = c.overview ? `<div style="font-size:10px;color:var(--txt3);margin-top:4px;line-height:1.4">${esc(c.overview)}</div>` : "";
        // Which record this is. Two films can share a title AND a year, and
        // then the provider and its id are all that tells the cards apart.
        const identity = c.datasource
            ? `<div class="candidate-identity">${esc(PROVIDER_NAMES[c.datasource] || c.datasource)} · ${esc(String(c.id))}</div>`
            : "";
        // How well this candidate fits the name, as the server ranked it. The
        // list arrives best first; the figure says how far apart they are.
        const fit = typeof c.closeness === "number"
            ? `<span class="tag candidate-fit">${Math.round(c.closeness * 100)}% fit</span>`
            : "";
        // What the files' own episode titles say about this candidate, when
        // the server compared them.
        const titles = typeof c.title_agreements === "number"
            ? `<span class="tag candidate-titles">${esc(episodeTitleNote(c))}</span>`
            : "";
        // Status/genre chips — what actually distinguishes same-named
        // reboots (TVmaze supplies them; TMDb candidates send empty fields).
        const chipParts = [c.status, ...(Array.isArray(c.genres) ? c.genres : [])].filter(Boolean);
        const chips = chipParts.length
            ? `<div style="margin-top:3px">${chipParts.map(t => `<span class="tag">${esc(t)}</span>`).join(" ")}</div>`
            : "";

        // Neither id nor name travels through an inline onclick attribute: the
        // name is provider-supplied, and inside onclick="f('…')" it sits in a
        // JavaScript string inside an attribute, where escaping cannot save it
        // (the HTML parser decodes the entity before the JS is parsed, handing
        // the quote back). Both kinds of candidate are index-bound listeners
        // over the candidates array — the results-modal / context-menu rule.
        const ci = candidateIndex++;
        const selectBtn =
            `<button class="glass-btn btn-scan sel-candidate" data-ci="${ci}" `
            + `style="padding:4px 12px;font-size:11px">Select</button>`;
        // Two cards that read the same are exactly the case this dialog is
        // bad at. Ticking two of these fetches what actually differs.
        const compareBox =
            `<label class="cb-label cmp-pick" title="Compare this candidate with another">`
            + `<input type="checkbox" class="cmp-box" data-ci="${ci}"><span>Compare</span></label>`;
        html += `<div class="candidate-item" data-name="${esc(c.name)}">
            ${poster}
            <div style="flex:1;min-width:0;">
                <div style="font-weight:500;font-size:12px;color:var(--txt)">${esc(c.name)}${year}${rating} ${fit} ${titles}</div>
                ${identity}
                ${chips}
                ${overview}
            </div>
            ${compareBox}
            ${selectBtn}
        </div>`;
    }

    html += `</div>`;
    html += `<div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border);display:flex;gap:8px;align-items:center">
        <button class="glass-btn" id="cmp-run" disabled title="Tick two candidates above">Compare selected</button>
        <span id="cmp-hint" style="font-size:11px;color:var(--txt3);flex:1">Tick two to see what differs.</span>
        <button class="glass-btn" data-on-click="skipSelection">${pendingSelections.length ? "Skip this title" : "Cancel"}</button>
    </div>`;

    modalBody.innerHTML = html;
    const choose = (c, e) => {
        if (!c) return;
        if (isMovie) R.selectMovie(c.id, c.datasource, e);
        else R.selectShow(c.id, c.name, e);
    };
    modalBody.querySelectorAll(".sel-candidate").forEach(btn => {
        btn.addEventListener("click", e => choose(candidates[Number(btn.dataset.ci)], e));
    });
    wireCompare(candidates, isMovie, selectionSource(), choose,
                () => showSelectionDialog(groupName, candidates, filesToMatch, media, total, tmdbMore));
    openModal();

    // Store filesToMatch for the selection callback
    window._pendingMatchFiles = filesToMatch;
}

/* ─── Themed confirm dialog (replaces native confirm() for theme consistency) ──
   Uses its own overlay so it can stack above an already-open modal (e.g. the
   History modal). Returns a Promise<boolean>. */
function confirmDialog(message, { okText = "OK", cancelText = "Cancel", danger = false } = {}) {
    return new Promise(resolve => {
        let overlay = $id("confirm-overlay");
        if (!overlay) {
            overlay = document.createElement("div");
            overlay.id = "confirm-overlay";
            overlay.className = "confirm-overlay hidden";
            document.body.appendChild(overlay);
        }
        overlay.innerHTML = `
            <div class="glass-panel confirm-box">
                <p class="confirm-msg" id="confirm-msg"></p>
                <div class="confirm-actions">
                    <button class="glass-btn" id="confirm-cancel">${esc(cancelText)}</button>
                    <button class="glass-btn ${danger ? "btn-danger" : "btn-scan"}" id="confirm-ok">${esc(okText)}</button>
                </div>
            </div>`;
        overlay.querySelector(".confirm-msg").textContent = message;   // textContent = no HTML injection

        const finish = (val) => {
            closeDialog(overlay);
            document.removeEventListener("keydown", onKey, true);
            resolve(val);
        };
        const onKey = (e) => {
            if (openDialogs.at(-1)?.overlay !== overlay || e.isComposing) return;
            // Buttons own Enter and Space. Capture Escape before the parent modal.
            if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); finish(false); }
        };
        $id("confirm-ok").addEventListener("click", () => finish(true));
        $id("confirm-cancel").addEventListener("click", () => finish(false));
        overlay.addEventListener("click", (e) => { if (e.target === overlay) finish(false); });
        document.addEventListener("keydown", onKey, true);
        openDialog(overlay, { labelledBy: "confirm-msg", initialFocus: $id("confirm-ok") });
    });
}

/* Themed multi-field prompt, same shape and keyboard handling as
   confirmDialog. Native prompt() is not an option twice over: this app
   deliberately uses no native dialogs, and ELECTRON DOES NOT IMPLEMENT
   window.prompt at all — a feature built on it would work in Docker and be
   dead on every desktop package.

   `fields` is [{name, label, value, placeholder, hint}]. Resolves to an object
   of trimmed values, or null on cancel. */
function promptDialog(title, fields, { okText = "OK", cancelText = "Cancel" } = {}) {
    return new Promise(resolve => {
        let overlay = $id("confirm-overlay");
        if (!overlay) {
            overlay = document.createElement("div");
            overlay.id = "confirm-overlay";
            overlay.className = "confirm-overlay hidden";
            document.body.appendChild(overlay);
        }
        overlay.innerHTML = `
            <div class="glass-panel confirm-box">
                <p class="confirm-msg" id="confirm-msg"></p>
                <div class="prompt-fields"></div>
                <p class="prompt-error" style="color:var(--red);font-size:11px;min-height:14px"></p>
                <div class="confirm-actions">
                    <button class="glass-btn" id="confirm-cancel">${esc(cancelText)}</button>
                    <button class="glass-btn btn-scan" id="confirm-ok">${esc(okText)}</button>
                </div>
            </div>`;
        overlay.querySelector(".confirm-msg").textContent = title;

        const holder = overlay.querySelector(".prompt-fields");
        const inputs = fields.map(field => {
            const wrap = document.createElement("label");
            wrap.className = "prompt-field";
            const label = document.createElement("span");
            label.textContent = field.label;          // textContent — never markup
            const input = document.createElement("input");
            input.className = "glass-input mono";
            input.type = "text";
            input.value = field.value != null ? String(field.value) : "";
            if (field.placeholder) input.placeholder = field.placeholder;
            wrap.append(label, input);
            if (field.hint) {
                const hint = document.createElement("small");
                hint.textContent = field.hint;
                wrap.appendChild(hint);
            }
            holder.appendChild(wrap);
            return [field.name, input];
        });

        const finish = (value) => {
            closeDialog(overlay);
            document.removeEventListener("keydown", onKey, true);
            resolve(value);
        };
        const submit = () => finish(Object.fromEntries(
            inputs.map(([name, input]) => [name, input.value.trim()])));
        const onKey = (e) => {
            if (openDialogs.at(-1)?.overlay !== overlay || e.isComposing) return;
            if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); finish(null); }
            else if (e.key === "Enter" && inputs.some(([, input]) => input === e.target)) {
                e.preventDefault();
                e.stopPropagation();
                submit();
            }
        };
        $id("confirm-ok").addEventListener("click", submit);
        $id("confirm-cancel").addEventListener("click", () => finish(null));
        overlay.addEventListener("click", (e) => { if (e.target === overlay) finish(null); });
        document.addEventListener("keydown", onKey, true);
        openDialog(overlay, { labelledBy: "confirm-msg", initialFocus: inputs[0][1] });
        inputs[0][1].select();
    });
}

// Active conflicts being resolved in the dialog. Each conflict gets a
// normalised `_origs` array (the source file(s) involved) so the inline
// Skip / Rename-to-(2) buttons can reference them by index.
let _activeConflicts = [];

function _findIdxByOriginal(origPath) {
    return scannedFiles.findIndex(f => f && f.path === origPath);
}

/* ─── The plan ────────────────────────────────────────────────
   The paths in the right pane, the conflicts, and what Rename submits are one
   thing, and /api/plan computes it for the CURRENT template, Destination and
   action. They used to be three: paths rendered once at Match time, conflicts
   checked once against the template path (blind to RENAME's in-place path),
   and "Rename → (2)" done here in the browser without looking at the disk or
   the rest of the batch. Rename now always asks for a fresh plan first and
   submits exactly what comes back — so nothing stale can be executed, however
   the settings were changed. */
let _planTimer = null;
// What a plan decides about a row.
const PLANNED_FIELDS = ["original", "new_path", "new_name", "preview"];
let _planRetryTimer = null;
let planRetries = 0;
const PLAN_RETRY_MS = 4000;
const PLAN_RETRY_LIMIT = 5;

function planSucceeded() {
    clearTimeout(_planRetryTimer);
    planRetries = 0;
    if (!planFailure) return;
    planFailure = null;
    updateFooter();
}

/* Shown, and tried again a few times on its own: the usual cause is a server
   that was busy or briefly unreachable, and the user should not have to
   guess that editing the template is what brings Rename back. */
function planFailed(err) {
    planFailure = err.message || "no answer";
    updateFooter();
    clearTimeout(_planRetryTimer);
    if (planRetries >= PLAN_RETRY_LIMIT) return;
    planRetries++;
    const gen = sessionGen;
    _planRetryTimer = setTimeout(() => {
        if (gen !== sessionGen || activeJob) return;
        refreshPlan().catch(() => {});
    }, PLAN_RETRY_MS);
}
let planRequest = 0;
const PLAN_DEBOUNCE_MS = 350;

function planSettings() {
    return {
        template: elTemplate.value,
        output_dir: elDest?.value.trim() || null,
        action: elAction.value,
    };
}

/* Rows whose destination the planner keeps rather than re-renders. A name you
   typed takes precedence over any template; music is re-bound from
   information a stored match does not keep, so it cannot follow a template
   or Destination change without matching again. */
function isHandNamed(m) { return !!(m.manual || !m.metadata); }
function isMusic(m) { return !!(m.metadata && (m.metadata.artist || m.metadata.album)); }

function replacementFields(m) {
    const review = typeof m.replace_existing === "string" ? m.replace_existing : null;
    return { replace_existing: !!review, replacement_review: review };
}

function clearReplacementReviews() {
    for (const m of matchResults) if (m) delete m.replace_existing;
    _activeConflicts = [];
}

function planRow(i) {
    const f = scannedFiles[i], m = matchResults[i];
    if (!f || !m || !m.matched || m.stale || (m.original && m.original !== f.path)) return null;
    const fixed = isHandNamed(m) || isMusic(m);
    // The destination such a row was GIVEN, kept apart from the effective one
    // the plan returns: under RENAME new_path becomes the in-place path, and
    // switching back to Move must not lose where the file was meant to go.
    if (fixed && m.fixed_path === undefined) m.fixed_path = m.new_path;
    return {
        original: f.path, file: f,
        metadata: fixed ? null : m.metadata,
        path: m.imported_path || (fixed ? m.fixed_path : null),
        naming: m.imported_path || fixed ? m.naming : undefined,
        // Selected FOR RENAMING: a ticked suggestion that still needs a
        // correction is not part of the plan, the conflicts or the forecast.
        selected: selectedSet.has(i) && mayRename(m),
        unique: !!m.unique,
        ...replacementFields(m),
    };
}

function captureForecastRows() {
    forecastRows = scannedFiles.map((file, i) => {
        const match = matchResults[i];
        return { file, match, path: match?.new_path,
                 selected: selectedSet.has(i) && mayRename(match) && !match.stale };
    });
}

function clearCapacity() {
    clearTimeout(_planTimer);
    planPending = false;
    forecastRows = null;
    planRequest++;
    renderCapacity(null);
}

async function refreshPlan() {
    clearCapacity();
    const request = planRequest;
    const settings = planSettings();
    const indices = [], rows = [];
    for (let i = 0; i < scannedFiles.length; i++) {
        const row = planRow(i);
        if (row) { indices.push(i); rows.push(row); }
    }
    if (!rows.length) {
        planSucceeded();
        return { conflicts: [], template: settings.template, revision: reviewRevision() };
    }
    captureForecastRows();
    const revision = reviewRevision();
    let plan;
    try {
        plan = await api("/api/plan", {
            method: "POST", body: JSON.stringify({ rows, ...settings }),
        });
    } catch (err) {
        if (request !== planRequest || revision !== reviewRevision()) throw new StaleReview();
        planFailed(err);
        throw err;
    }
    if (request !== planRequest || revision !== reviewRevision()) throw new StaleReview();
    planSucceeded();
    // A plan that says what the rows already say changes nothing on screen:
    // the common case after a match, and the whole of a 2,000-row re-plan
    // that used to rebuild the right pane to show the same names.
    const blocked = new Set(plan.conflicts.flatMap(c => c.files || [c.file]));
    let changed = 0;
    plan.rows.forEach((r, k) => {
        const m = matchResults[indices[k]];
        if (r.error || blocked.has(m.original) || m.new_path !== r.new_path) delete m.replace_existing;
        const error = r.error || null;
        if ((m.plan_error || null) !== error) { m.plan_error = error; changed++; }
        if (r.error) return;
        if (r.naming) m.naming = r.naming;
        for (const field of PLANNED_FIELDS) {
            if (m[field] === r[field]) continue;
            m[field] = r[field];
            changed++;
        }
    });
    captureForecastRows();
    renderCapacity(plan.capacity);
    if (changed) {
        renderRight();
    }
    updateFooter();
    return { ...plan, revision: reviewRevision() };
}

/* ─── Will this batch fit? — FEAT-006 ─────────────────────────────
   CineSort has always known how big the sources are and reported the disk
   being full AFTER filling it — halfway through a 400 GB copy onto a NAS
   with 80 GB left. The plan already knows every operation it would submit,
   so the forecast rides along with it rather than walking the rows again.

   What it will not do is promise. Free space is what the filesystem says
   right now, it is not reserved, and a quota or a thin-provisioned share is
   invisible from here — so this reports, labels what it could not determine,
   and leaves the execution path's own disk-full handling alone. */

let _capacity = null;

function renderCapacity(forecast) {
    _capacity = forecast || null;
    const bar = $id("capacity-bar"), summary = $id("capacity-summary"),
          details = $id("capacity-details");
    if (!bar || !summary) return;

    const destinations = forecast?.destinations || [];
    if (!destinations.length) {
        bar.classList.add("hidden");
        bar.classList.remove("tight");
        summary.textContent = "";
        if (details) details.hidden = true;
        return;
    }
    const needed = forecast.bytes_needed || 0;
    const devices = forecast.devices || destinations;
    const tight = devices.some(d => d.fits === false);
    const unknown = devices.some(d => d.fits === null) || forecast.unknown_files;

    let text;
    if (forecast.unknown_files) {
        text = `Write cost unknown for ${forecast.unknown_files} file(s)`;
        if (needed) text += ` · estimated ${fmt(needed)} including known sizes`;
    } else if (needed === 0) {
        text = "No media bytes to write";
    } else {
        const where = destinations.length === 1 ? "" : ` across ${destinations.length} destinations`;
        text = `Writes about ${fmt(needed)}${where}`;
        if (devices.length === 1 && devices[0].free != null) text += ` · ${fmt(devices[0].free)} free`;
    }
    if (tight) text += " — not enough free space";
    else if (unknown && !forecast.unknown_files) text += " · some free space unknown";
    // A destination that does not exist yet reports an ANCESTOR's space.
    // Usually harmless; the case that is not is an unmounted NAS mountpoint,
    // where these figures are the system disk's.
    else if (destinations.some(d => d.note)) text += " · check the destination";

    summary.textContent = text;
    bar.classList.toggle("tight", tight);
    bar.classList.remove("hidden");
    if (details) {
        details.hidden = destinations.length < 2 && !unknown && !tight
            && !destinations.some(d => d.note);
    }
}

function showCapacityDetails() {
    if (!_capacity) return;
    modalTitle.textContent = "Destination capacity";
    let html = `<p style="color:var(--txt2);font-size:12px;margin-bottom:10px">
        What this ${esc(_capacity.action)} would write, and what each destination
        reports as free.</p>`;
    html += `<table class="cmp-table"><tr>
        <th>Destination</th><th>Files</th><th>Writes</th><th>Free</th><th></th></tr>`;
    for (const device of _capacity.devices || []) {
        const status = device.fits == null ? "unknown" : device.fits ? "within reported space"
            : `short by ${fmt(device.bytes_needed - device.free)}`;
        html += `<tr><th colspan="5">Device ${esc(String(device.device ?? device.path))} ·
            ${esc(fmt(device.bytes_needed))} estimated · ${esc(status)}</th></tr>`;
    }
    for (const destination of _capacity.destinations) {
        const verdict = destination.device == null ? "unknown" : `Device ${esc(String(destination.device))}`;
        html += `<tr>
            <td style="word-break:break-all">${esc(destination.path)}</td>
            <td>${destination.files}</td>
            <td>${esc(destination.unknown_files ? "unknown" : fmt(destination.bytes_needed))}</td>
            <td>${esc(destination.free == null ? "—" : fmt(destination.free))}</td>
            <td>${verdict}</td></tr>`;
        if (destination.note) {
            html += `<tr><td colspan="5" style="font-size:10.5px;color:var(--txt3)">${esc(destination.note)}</td></tr>`;
        }
        if (destination.unknown_files) {
            html += `<tr><td colspan="5" style="font-size:10.5px;color:var(--amber)">${destination.unknown_files} file(s) could not be measured.</td></tr>`;
        }
    }
    html += `</table>`;
    html += `<p style="font-size:11px;color:var(--txt3);margin-top:10px;line-height:1.5">${esc(_capacity.caveat)}</p>`;
    html += `<div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
        <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button></div>`;
    modalBody.innerHTML = html;
    openModal();
}

/* A template, Destination or action edit after matching re-renders every row
   — debounced, because the template box fires per keystroke. Music rows
   cannot follow a template or Destination change and are marked as needing
   a new Match instead of silently keeping paths from the old settings. */
function onPlanSettingsChanged({ rerendersPaths = true } = {}) {
    clearReplacementReviews();
    if (!matchResults.some(m => m && m.matched)) return;
    if (rerendersPaths) {
        matchResults.forEach(m => {
            if (m?.imported_path && !isHandNamed(m)) delete m.imported_path;
            if (m && m.matched && isMusic(m)) {
                m.stale = true;
                m.plan_error = "The template or Destination changed after this file "
                             + "was matched — run Match again for it.";
            }
        });
    }
    schedulePlanRefresh();
    updateFooter();
}

function schedulePlanRefresh() {
    clearCapacity();
    if (!matchResults.some(m => m?.matched && !m.stale)) return;
    planPending = true;
    if (activeJob) return;
    const gen = sessionGen;
    _planTimer = setTimeout(() => {
        if (gen !== sessionGen || activeJob) return;
        refreshPlan().catch(err => {
            if (gen !== sessionGen || err instanceof StaleReview) return;
            status(`Could not update the plan: ${err.message}`);
            hideStatusLater(3000);
        });
    }, PLAN_DEBOUNCE_MS);
}

/* Every conflict action changes the plan, so the dialog is re-drawn from the
   planner's answer rather than by striking out the record that was clicked:
   resolving one pair of a three-way collision used to report the whole thing
   resolved. */
async function replanConflicts(message) {
    const gen = sessionGen;
    try {
        const plan = await refreshPlan();
        if (gen !== sessionGen || plan.revision !== reviewRevision()) return;
        showConflictsDialog(plan.conflicts);
        if (message) status(message);
    } catch (err) {
        if (gen !== sessionGen || err instanceof StaleReview) return;
        status(`Could not re-check conflicts: ${err.message}`);
    }
    hideStatusLater(2000);
}

/* Resolution ranking for the "prefer higher quality" sweep. Deliberately only
   RESOLUTION: a 2160p re-encode can be smaller than a 1080p remux, so size is
   shown to the user but never used to decide for them. */
const QUALITY_RANK = { "480p": 1, "576p": 1, "720p": 2, "1080p": 3, "2160p": 4, "4k": 4 };

function qualityRank(info) {
    const format = (info && info.video_format || "").toLowerCase();
    return QUALITY_RANK[format] || 0;
}

function qualityLabel(info) {
    const parts = [];
    if (info.video_format) parts.push(info.video_format);
    if (info.source) parts.push(info.source);
    if (info.size) parts.push(fmt(info.size));
    return parts.join(" · ") || "unknown";
}

/* A conflict the sweep may act on: an existing file this batch would replace
   with something of strictly higher resolution. Equal or unknown never counts
   — the user can still press Replace on the row itself. */
function isUpgrade(c) {
    return c.type === "file_exists" && c.replacement_review && c.existing && c.incoming
        && _findIdxByOriginal(c.file) >= 0
        && qualityRank(c.incoming) > qualityRank(c.existing);
}

function showConflictsDialog(conflicts) {
    _activeConflicts = conflicts.map(c => ({
        ...c,
        _origs: c.type === "duplicate_destination" ? (c.files || []) : (c.file ? [c.file] : []),
    }));
    renderConflictsDialog();
}

function renderConflictsDialog() {
    modalTitle.textContent = "⚠️ Rename Conflicts";

    if (_activeConflicts.length === 0) {
        modalBody.innerHTML = `<div style="text-align:center;padding:24px;color:var(--green);font-size:13px">✓ All conflicts resolved</div>
            <button class="glass-btn btn-scan" data-on-click="closeModal" style="width:100%;margin-top:8px">Done</button>`;
        return;
    }

    let html = `<p style="color:var(--txt2);margin-bottom:12px;font-size:12px">${_activeConflicts.length} conflict(s) remaining. Resolve each below:</p>`;
    html += `<div style="max-height:320px;overflow-y:auto;display:flex;flex-direction:column;gap:8px">`;

    _activeConflicts.forEach((c, ci) => {
        const isDup = c.type === "duplicate_destination";
        const accent = isDup ? "255,180,0" : "255,60,60";
        const icon = isDup ? "⚠ Duplicate Destination" : "⛔ File Exists";
        html += `<div style="padding:10px;background:rgba(${accent},0.1);border:1px solid rgba(${accent},0.3);border-radius:6px">`;
        html += `<div style="font-weight:500;font-size:11px;color:rgb(${accent});margin-bottom:4px">${icon}</div>`;
        html += `<div style="font-size:10px;color:var(--txt2);margin-bottom:6px">${esc(c.message)}</div>`;
        // One action row per involved source file
        c._origs.forEach((orig, j) => {
            const idx = _findIdxByOriginal(orig);
            const known = idx >= 0;
            html += `<div style="display:flex;align-items:center;gap:6px;margin-top:4px">`;
            html += `<span style="flex:1;font-size:10px;color:var(--txt3);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(Path.basename(orig))}</span>`;
            if (known) {
                html += `<button class="glass-btn" style="font-size:10px;padding:3px 8px" data-on-click="conflictBump ${ci} ${j}">Rename → (2)</button>`;
                html += `<button class="glass-btn" style="font-size:10px;padding:3px 8px" data-on-click="conflictSkip ${ci} ${j}">Skip</button>`;
            } else {
                html += `<span style="font-size:10px;color:var(--txt3)">(not in list)</span>`;
            }
            html += `</div>`;
        });
        // One-click triage for quality doubles: keep the biggest source
        // selected, skip the rest. Only for duplicate_destination with ≥2
        // KNOWN files — "keep largest source" says nothing about a
        // pre-existing destination (file_exists), so those never get it.
        if (isDup && c._origs.filter(o => _findIdxByOriginal(o) >= 0).length >= 2) {
            html += `<button class="glass-btn" style="font-size:10px;padding:3px 8px;margin-top:6px" data-on-click="conflictKeepLargest ${ci}">Keep largest</button>`;
            const files = c._origs.map(path => scannedFiles[_findIdxByOriginal(path)]);
            const size = files.reduce((sum, file) => sum + (file?.size || 0), 0);
            html += ` <button class="glass-btn dup-check" data-ci="${ci}">Compare contents (up to ${esc(fmt(size))})</button>`;
            if (c.comparison && c.comparison.revision === reviewRevision()
                    && files.every((file, i) => file === c.comparison.files[i])) {
                html += c.comparison.html;
            }
        }
        // file_exists is almost always a quality upgrade, and the app knows
        // both sides. Show them, and offer the answer the user actually wants.
        if (!isDup && c.existing && c.incoming && _findIdxByOriginal(c.file) >= 0) {
            html += `<div style="font-size:10px;color:var(--txt2);margin-top:6px">`;
            html += `existing ${esc(qualityLabel(c.existing))} &nbsp;→&nbsp; incoming ${esc(qualityLabel(c.incoming))}`;
            html += `</div>`;
            html += `<div style="overflow-wrap:anywhere">${esc(c.destination)}</div>`;
            if (c.replacement_review) html += `<button class="glass-btn" style="font-size:10px;padding:3px 8px;margin-top:6px" data-on-click="conflictReplace ${ci}" title="Rename over the existing file. The old one is moved aside as .replaced-… and Undo restores it — it is never deleted.">Replace (upgrade)</button>`;
        }
        html += `</div>`;
    });

    html += `</div>`;
    html += `<div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">`;
    const upgradable = _activeConflicts.filter(isUpgrade);
    if (upgradable.length) {
        html += `<label class="cb-label" style="margin-bottom:8px"><input type="checkbox" id="prefer-quality"><span>Prefer higher quality — replace ${upgradable.length} existing file(s) of lower resolution</span></label>`;
    }
    html += `<p style="font-size:10px;color:var(--txt3);margin-bottom:8px">Skip removes the file from the rename selection. Rename → (2) gives the file the first free name — (2), (3)… — checked against the disk and every other file in this batch.</p>`;
    if (_activeConflicts.some(c => c.replacement_review)) {
        html += `<p>Replace moves the existing file aside as <code>.replaced-…</code>. Undo restores it.</p>`;
    }
    html += `<button class="glass-btn" data-on-click="closeModal" style="width:100%">Close</button>`;
    html += `</div>`;

    modalBody.innerHTML = html;
    $id("prefer-quality")?.addEventListener("change", e => {
        if (!e.target.checked) return;
        _activeConflicts.filter(isUpgrade).forEach(c => R.conflictReplace(_activeConflicts.indexOf(c)));
    });
    modalBody.querySelectorAll(".dup-check").forEach(button =>
        button.addEventListener("click", () => compareConflictContents(Number(button.dataset.ci))));
    openModal();
}

/* ─── Alternate episode orders — FEAT-012 ─────────────────────────
   Shift episode numbers (above) applies one offset to one group in one tab.
   An ORDER is a stated per-episode mapping that belongs to a provider show,
   survives a restart and is honoured by the CLI and watch rules too — so it
   is stored on the server, and nothing here guesses: aired order stays the
   default until someone activates a map for that show. */

const AIRED_ORDER = "";       // the empty selection = the provider's own order

let _orderContext = null;     // { datasource, show_id, show, idx }

async function episodeOrder(idx) {
    const match = matchResults[idx];
    const meta = match && match.metadata;
    if (!meta?.show_id || !meta.datasource) return R.searchMetadata(idx);
    openModal();
    modalBody.textContent = "Loading episode orders…";
    const context = _orderContext = {
        datasource: meta.datasource,
        show_id: String(meta.show_id),
        show: meta.show || "",
        idx, current: reviewGuard(),
    };
    context.files = orderRowIndexes(context).map(i => scannedFiles[i]);
    await renderEpisodeOrders();
}

async function renderEpisodeOrders(message) {
    const context = _orderContext;
    if (!context) return;
    modalTitle.textContent = `Episode order — ${context.show}`;

    let stored;
    try {
        stored = await api(`/api/episode-orders?datasource=${encodeURIComponent(context.datasource)}`
                           + `&show_id=${encodeURIComponent(context.show_id)}`);
    } catch (err) {
        if (!context.current()) return;
        modalBody.innerHTML = `<p class="browse-error">${esc(err.message)}</p>`;
        return;
    }

    if (!context.current()) return;
    const names = Object.keys(stored.orders || {});
    const active = stored.active || AIRED_ORDER;
    let html = `<p style="color:var(--txt2);font-size:12px">Anime and DVD releases are numbered
        in an order the provider does not publish. A map says what each source position means;
        a position the active map does not mention is held for review rather than renamed by
        the aired order.</p>`;

    html += `<label style="display:block;margin:12px 0 4px;font-size:11px;color:var(--txt3)">ORDER USED FOR THIS SHOW</label>`;
    html += `<select id="order-active" class="glass-input" style="width:100%">`;
    html += `<option value="">Aired order (provider's own) — default</option>`;
    for (const name of names) {
        const order = stored.orders[name];
        html += `<option value="${esc(name)}" ${name === active ? "selected" : ""}>${esc(name)} — v${order.version}, ${order.entries.length} entries</option>`;
    }
    html += `</select>`;

    const selected = names.includes(active) ? stored.orders[active] : null;
    if (selected) {
        html += `<p style="font-size:10px;color:var(--txt3);margin-top:6px">${esc(selected.provenance)}${selected.updated ? ` · ${esc(selected.updated)}` : ""}</p>`;
        html += `<div style="max-height:22vh;overflow:auto;border:1px solid var(--border);border-radius:6px;padding:6px;margin-top:8px;font-size:11px;color:var(--txt2)">`;
        for (const entry of selected.entries) {
            const from = entry.from_season === null ? `absolute ${entry.from_episode}`
                                                    : `S${pad2(entry.from_season)}E${pad2(entry.from_episode)}`;
            html += `<div>${esc(from)} → S${pad2(entry.season)}E${pad2(entry.episode)}</div>`;
        }
        html += `</div>`;
        html += `<button class="glass-btn" id="order-delete" style="margin-top:8px;font-size:10px;padding:3px 8px">Delete "${esc(active)}"</button>`;
    }

    html += `<div id="order-provider"><p style="font-size:11px;color:var(--txt3);margin-top:14px">Looking for orders published for this show…</p></div>`;
    html += `<label style="display:block;margin:14px 0 4px;font-size:11px;color:var(--txt3)">ADD AN ORDER BY HAND</label>`;
    html += `<input id="order-name" class="glass-input" style="width:100%" placeholder="DVD order" maxlength="60">`;
    html += `<textarea id="order-csv" class="glass-input" rows="5" spellcheck="false"
        style="width:100%;margin-top:6px;font-family:var(--mono);font-size:11px"
        placeholder="source, season, episode&#10;4, 1, 1&#10;S01E05, 1, 2&#10;6, 1, 3"></textarea>`;
    html += `<p style="font-size:10px;color:var(--txt3)">One line per episode. The source is
        <code>S01E05</code>, <code>1x05</code> or a bare number for absolute numbering. A header
        line and <code>#</code> comments are ignored.</p>`;

    if (message) html += `<p id="order-message" style="font-size:11px;color:var(--amber);margin-top:6px">${esc(message)}</p>`;
    html += `<div style="display:flex;gap:8px;margin-top:12px">
        <button class="glass-btn btn-scan" id="order-import">Import &amp; use</button>
        <span style="flex:1"></span>
        <button class="glass-btn" data-on-click="closeModal">Close</button></div>`;

    modalBody.innerHTML = html;
    $id("order-active").addEventListener("change", event => activateEpisodeOrder(event.target.value));
    $id("order-delete")?.addEventListener("click", () => deleteEpisodeOrder(active));
    $id("order-import").addEventListener("click", importEpisodeOrder);
    await loadProviderOrders(context);
}

function pad2(value) { return String(value).padStart(2, "0"); }

/* ─── Choose episode — CS-020 ─────────────────────────────────────
   One file numbered wrongly used to mean shifting its whole group, remapping
   rows or typing a name. A correction says "this file is these episodes of
   this show". It lives on the file (`file.correction`), beside the numbers
   the scan detected and never instead of them, so it is sent with every
   match, saved with the review, and undone by deleting it. The server
   resolves and checks it; nothing here decides what a position means. */

const EPISODE_LIST_LIMIT = 300;
const SUBTITLE_SUFFIXES = [".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx", ".sup"];

let _episodePicker = null;   // { file, gen, datasource, show_id, show, episodes, chosen, filter, request }

const positionKey = (season, episode) => `${season}:${episode}`;
const positionLabel = (season, episode) => `S${pad2(season)}E${pad2(episode)}`;

/* Does this episode answer what was typed: a position (S02E05, 2x05, a bare
   number), a date or part of one, or part of the title. */
function episodeFilterMatches(episode, text) {
    const wanted = (text || "").trim().toLowerCase();
    if (!wanted) return true;
    const pair = wanted.match(/^s?(\d{1,3})\s*[ex]\s*(\d{1,4})$/);
    if (pair) return episode.season === Number(pair[1]) && episode.episode === Number(pair[2]);
    if (/^\d{1,3}$/.test(wanted)) return episode.episode === Number(wanted);
    if (/^\d{4}(-\d{0,2}){0,2}$/.test(wanted)) return (episode.air_date || "").startsWith(wanted);
    return (episode.title || "").toLowerCase().includes(wanted);
}

/* The subtitle rows that are named after this video, so they follow it. */
function companionsOf(file) {
    return captionsFor(new Set([file.path]));
}

function captionsFor(paths) {
    const stems = new Set([...paths].map(path => path.replace(/\.[^./\\]+$/, "")));
    return scannedFiles.filter((other, i) => {
        if (paths.has(other.path) || !SUBTITLE_SUFFIXES.some(ext => other.path.toLowerCase().endsWith(ext))) return false;
        const row = matchResults[i];
        if (row?.manual) return false;
        if (row?.companion) return paths.has(row.companion);
        if (row) return false;
        const stem = other.path.replace(/\.[^./\\]+$/, "");
        if (stems.has(stem)) return true;
        return stems.has(stem.replace(/(?:\.(?:[a-z]{2,3}|forced|default|sdh|cc))+$/i, ""));
    });
}

function correctionFor(picker) {
    const positions = [...picker.chosen].map(key => key.split(":").map(Number))
        .sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    return { datasource: picker.datasource, show_id: picker.show_id, positions,
             version: picker.file.file_version, size: Number.isFinite(picker.file.size) ? picker.file.size : null };
}

function matchBodyFor(files, extra = {}) {
    return JSON.stringify({ files, datasource: elSource.value, template: elTemplate.value,
                            output_dir: elDest?.value.trim() || null, ...extra });
}

/* ─── Remembered file matches — CS-021 ────────────────────────────
   A row named from an earlier confirmed rename asked no provider. "Look up
   again" forgets that for this one file and matches it afresh. */
async function lookUpAgain(idx) {
    const file = scannedFiles[idx];
    if (activeJob || !file) return;
    const job = beginJob("match");
    if (!job) return;
    const files = [file, ...companionsOf(file)];
    const snapshots = captureRows(files);
    status(`Looking ${file.filename} up again…`, undefined, "match");
    try {
        await api("/api/match-store/forget", {
            method: "POST", body: JSON.stringify({ paths: [file.path] }) });
        const data = await jobRequest(job, "/api/match", {
            method: "POST", body: matchBodyFor(files, { fresh: true }) });
        if (!ownsJob(job)) return;
        const applied = mergeMatches(data.results, snapshots, false, job.settings);
        renderLeft();
        renderRight();
        updateFooter();
        statusDone(applied.has(file.path) ? `${file.filename} was looked up again`
                                          : "The row changed meanwhile — nothing was applied");
    } catch (err) {
        if (ownsJob(job)) statusDone("Match failed: " + err.message);
    } finally {
        finishJob(job);
    }
}

async function showRememberedCount() {
    const note = $id("set-matches-count");
    if (!note) return;
    try {
        const kept = await api("/api/match-store");
        note.textContent = `${kept.entries} remembered (at most ${kept.max_entries}, for ${kept.max_age_days} days)`;
    } catch (err) {
        note.textContent = "";
    }
}

async function forgetAllMatches() {
    try {
        const cleared = await api("/api/match-store/clear", { method: "POST" });
        status(`Forgot ${cleared.removed} remembered match(es). No file was touched.`);
        hideStatusLater(4000);
    } catch (err) {
        status("Could not forget remembered matches: " + err.message);
    }
    await showRememberedCount();
}

/* What the server would make of this choice, without touching the review.
   null when the answer no longer concerns what the picker is showing. */
async function previewCorrection(picker, correction) {
    const request = picker.request = (picker.request || 0) + 1;
    if (picker.pending) await picker.pending.catch(() => {});
    if (picker.request !== request || picker !== _episodePicker) return null;
    const job = beginJob("match");
    if (!job) return null;
    const stop = $id("episode-stop");
    if (stop) {
        stop.hidden = false;
        stop.onclick = () => requestStop(job);
    }
    let data;
    try {
        picker.pending = jobRequest(job, "/api/match", {
            method: "POST", body: matchBodyFor([{ ...picker.file, correction }]),
        });
        data = await picker.pending;
    } finally {
        if (stop) { stop.hidden = true; stop.onclick = null; }
        finishJob(job);
    }
    const current = _episodePicker === picker && picker.request === request
        && picker.gen === sessionGen && scannedFiles.includes(picker.file);
    if (!current) return null;
    return (data.results || []).find(row => row.original === picker.file.path) || null;
}

/* Apply a correction to one file (or, with null, go back to the numbering
   the scan detected) and re-match that file and its subtitles — nothing
   else. A response is merged only into the row it was asked for: a file
   that was rescanned, removed or replaced meanwhile is left alone. */
async function correctEpisode(file, correction) {
    if (activeJob || !scannedFiles.includes(file)) return false;
    const previous = file.correction;
    const restore = () => {
        if (previous) file.correction = previous; else delete file.correction;
    };
    if (correction) file.correction = correction; else delete file.correction;

    const job = beginJob("match");
    if (!job) { restore(); return false; }
    const files = [file, ...companionsOf(file)];
    const snapshots = captureRows(files);
    status(correction ? `Applying the chosen episode to ${file.filename}…`
                      : `Returning ${file.filename} to its detected numbering…`,
           undefined, "match");
    let applied = new Set();
    try {
        const data = await jobRequest(job, "/api/match", { method: "POST", body: matchBodyFor(files) });
        if (!ownsJob(job)) return false;
        applied = mergeMatches(data.results, snapshots, true, job.settings);
        if (!applied.has(file.path)) {
            if (scannedFiles.includes(file)) restore();
            statusDone("The row changed while the episode was being looked up — nothing was applied");
            return false;
        }
        renderLeft();
        renderRight();
        updateFooter();
        if (matchResults[scannedFiles.indexOf(file)]?.correction_outdated) {
            statusDone("Episode choice expired. Rescan and choose the episode again.");
            return false;
        }
        // The corrected name may now collide with a sibling's.
        let conflicts = data.conflicts || [];
        try {
            conflicts = (await refreshPlan()).conflicts;
        } catch (err) { /* the match's own list stands */ }
        if (!ownsJob(job)) return true;
        if (conflicts.length) showConflictsDialog(conflicts);
        const row = matchResults[scannedFiles.indexOf(file)];
        statusDone(row?.matched
            ? `${file.filename} → ${row.new_name}${conflicts.length ? ` — ${conflicts.length} conflict(s) found` : ""}`
            : `${file.filename} is held: ${row?.reason || "no match"}`);
        return true;
    } catch (err) {
        if (scannedFiles.includes(file)) restore();
        if (ownsJob(job)) statusDone("Match failed: " + err.message);
        return false;
    } finally {
        finishJob(job);
    }
}

async function chooseEpisode(idx) {
    if (activeJob) return;
    const file = scannedFiles[idx];
    const match = matchResults[idx];
    if (!file) return;
    const known = file.correction || match?.show_context || (match?.metadata?.show_id && {
        datasource: match.metadata.datasource || elSource.value,
        show_id: String(match.metadata.show_id) });
    if (!known) {
        // No show to list episodes of: that question comes first, and it
        // already has a dialog.
        status("Choose the show first, then Choose episode again");
        hideStatusLater(4000);
        R.searchMetadata(idx);
        return;
    }
    const picker = _episodePicker = {
        file, gen: sessionGen, datasource: known.datasource, show_id: String(known.show_id),
        show: known.show || match?.metadata?.show || file.clean_name || "", episodes: [],
        chosen: new Set(), filter: "", request: 0,
    };
    modalTitle.textContent = `Choose episode — ${file.filename}`;
    modalBody.innerHTML = `<div style="text-align:center;padding:14px;color:var(--txt3)"><span class="spinner"></span></div>`;
    openModal();
    const dialog = modalGen, row = rowGuard(idx);
    const current = () => _episodePicker === picker && modalGen === dialog && row() >= 0;
    let listed;
    try {
        listed = await api(`/api/episodes?datasource=${encodeURIComponent(picker.datasource)}`
                           + `&show_id=${encodeURIComponent(picker.show_id)}`);
    } catch (err) {
        if (!current()) return;
        modalBody.innerHTML = `<p class="browse-error">${esc(err.message)}</p>
            <div style="display:flex;justify-content:flex-end;margin-top:12px">
                <button class="glass-btn" data-on-click="closeModal">Close</button></div>`;
        return;
    }
    if (!current()) return;
    picker.episodes = listed.episodes || [];
    picker.show = listed.show || picker.show;
    picker.failed = listed.failed_seasons || [];
    const available = new Set(picker.episodes.map(e => positionKey(e.season, e.episode)));
    const positions = currentPositions(file, match).map(([s, e]) => positionKey(s, e));
    if (positions.every(key => available.has(key))) picker.chosen = new Set(positions);
    renderEpisodePicker(picker);
}

/* What the row is now: its correction, else the episode(s) it matched as. */
function currentPositions(file, match) {
    if (file.correction) return file.correction.positions;
    const meta = match?.matched ? match.metadata : null;
    if (!meta || !Number.isFinite(meta.season) || !Number.isFinite(meta.episode)) return [];
    const last = Number.isFinite(meta.episode_end) ? meta.episode_end : meta.episode;
    const positions = [];
    for (let number = meta.episode; number <= last; number++) positions.push([meta.season, number]);
    return positions;
}

function episodeListHtml(picker) {
    const shown = picker.episodes.filter(episode => episodeFilterMatches(episode, picker.filter));
    let html = "";
    for (const episode of shown.slice(0, EPISODE_LIST_LIMIT)) {
        const key = positionKey(episode.season, episode.episode);
        html += `<label style="display:flex;gap:8px;padding:2px 4px;font-size:11px;color:var(--txt2)">
            <input type="checkbox" class="episode-choice" data-pos="${key}" ${picker.chosen.has(key) ? "checked" : ""}>
            <span style="font-family:var(--mono)">${positionLabel(episode.season, episode.episode)}</span>
            <span style="flex:1">${esc(episode.title)}</span>
            <span style="color:var(--txt3)">${esc(episode.air_date)}</span></label>`;
    }
    if (!shown.length) html = `<p style="font-size:11px;color:var(--txt3);padding:6px">No episode fits “${esc(picker.filter)}”.</p>`;
    if (shown.length > EPISODE_LIST_LIMIT) {
        html += `<p style="font-size:10px;color:var(--txt3);padding:4px">${shown.length - EPISODE_LIST_LIMIT} more — narrow the search.</p>`;
    }
    return html;
}

function renderEpisodePicker(picker) {
    const file = picker.file;
    const detected = Number.isFinite(file.episode)
        ? (Number.isFinite(file.season) ? positionLabel(file.season, file.episode) : `number ${file.episode}`)
          + (Number.isFinite(file.episode_end) ? `-E${pad2(file.episode_end)}` : "")
        : "no number";
    let html = `<p style="color:var(--txt2);font-size:12px">${esc(picker.show)} — the file's own numbering is
        <strong>${esc(detected)}</strong>. Tick the episode this file really is, or the run of episodes
        it holds. Only this file changes.</p>`;
    if (picker.failed?.length) {
        html += `<p style="font-size:11px;color:var(--amber)">Season(s) ${esc(picker.failed.join(", "))} could not be loaded and are not listed.</p>`;
    }
    html += `<input id="episode-filter" class="glass-input" style="width:100%;margin-top:8px"
        placeholder="Find by number (S02E05, 5), date (2010-03) or title" value="${esc(picker.filter)}">`;
    html += `<div id="episode-list" style="max-height:40vh;overflow:auto;border:1px solid var(--border);border-radius:6px;padding:4px;margin-top:6px">${episodeListHtml(picker)}</div>`;
    html += `<button class="glass-btn" id="episode-stop" hidden>Cancel preview</button>`;
    html += `<p id="episode-preview" style="font-size:11px;color:var(--txt3);margin-top:8px;min-height:2.4em">Tick an episode to see where the file would go.</p>`;
    html += `<div style="display:flex;gap:8px;margin-top:10px">
        <button class="glass-btn btn-primary" id="episode-apply" disabled>Apply to this file</button>
        ${file.correction ? `<button class="glass-btn" id="episode-revert">Use detected numbering</button>` : ""}
        <span style="flex:1"></span>
        <button class="glass-btn" data-on-click="closeModal">Cancel</button></div>`;
    modalBody.innerHTML = html;

    const wireList = () => modalBody.querySelectorAll(".episode-choice").forEach(box =>
        box.addEventListener("change", () => {
            if (box.checked) picker.chosen.add(box.dataset.pos); else picker.chosen.delete(box.dataset.pos);
            showCorrectionPreview(picker);
        }));
    wireList();
    $id("episode-filter").addEventListener("input", event => {
        picker.filter = event.target.value;
        $id("episode-list").innerHTML = episodeListHtml(picker);
        wireList();
    });
    $id("episode-apply").addEventListener("click", () => {
        closeModal();
        _episodePicker = null;
        correctEpisode(file, correctionFor(picker));
    });
    $id("episode-revert")?.addEventListener("click", () => {
        closeModal();
        _episodePicker = null;
        correctEpisode(file, null);
    });
    if (picker.chosen.size) showCorrectionPreview(picker);
}

async function showCorrectionPreview(picker) {
    const note = $id("episode-preview"), apply = $id("episode-apply");
    apply.disabled = true;
    if (!picker.chosen.size) {
        picker.request = (picker.request || 0) + 1;
        note.textContent = "Tick an episode to see where the file would go.";
        return;
    }
    note.textContent = "Checking…";
    let row;
    try {
        row = await previewCorrection(picker, correctionFor(picker));
    } catch (err) {
        if (_episodePicker === picker) note.textContent = `Could not check this choice: ${err.message}`;
        return;
    }
    if (!row) return;       // an answer to an earlier question
    if (row.correction_outdated) {
        note.textContent = "File changed or could not be verified. Rescan before choosing an episode.";
        apply.disabled = true;
        return;
    }
    note.textContent = row.matched ? `→ ${row.preview || row.new_name}`
                                   : `Cannot be applied: ${row.reason}`;
    apply.disabled = !row.matched;
}

/* ─── Orders the provider publishes — CS-019 ──────────────────────
   DVD, absolute and digital orders exist on TMDb; building the same map by
   hand in a CSV was the only way to use one. They are listed here on
   demand, each with what it would do to THIS show's files, and nothing is
   applied until one is chosen. */

/* Known identities win. A held legacy row needs explicit selection
   and a detection group pointing to only one show. */
function orderRowIndexes(context) {
    const known = i => matchResults[i]?.show_context || matchResults[i]?.metadata;
    const same = i => String(known(i)?.show_id) === context.show_id
        && known(i)?.datasource === context.datasource;
    const group = f => JSON.stringify([f.clean_name, f.media_type, f.year, providerIdTag(f)]);
    const anchors = new Set(), conflicts = new Set();
    scannedFiles.forEach((file, i) => {
        if (known(i)?.show_id && !matchResults[i]?.is_subtitle)
            (same(i) ? anchors : conflicts).add(group(file));
    });
    return scannedFiles.flatMap((file, i) => {
        const m = matchResults[i];
        if (file.correction || m?.manual || m?.is_subtitle || file.media_type === "movie"
                || SUBTITLE_SUFFIXES.some(ext => file.path.toLowerCase().endsWith(ext))) return [];
        if (known(i)?.show_id) return same(i) ? [i] : [];
        if (m?.matched || !selectedSet.has(i)) return [];
        const key = group(file);
        return anchors.has(key) && !conflicts.has(key) ? [i] : [];
    });
}

function orderFiles(context) {
    return context.files.map(file => {
        return { filename: file.filename, season: file.season ?? null,
                 episode: file.episode ?? null, episode_end: file.episode_end ?? null,
                 absolute: file.absolute ?? null,
                 episode_title: file.episode_title ?? null };
    });
}

function orderPreviewHtml(group) {
    if (group.problem) {
        return `<p class="order-problem" style="font-size:11px;color:var(--amber)">Cannot be used: ${esc(group.problem)}</p>`;
    }
    const preview = group.preview;
    const facts = [`${group.entries} episodes mapped`];
    if (group.left_out) facts.push(`${group.left_out} without an aired number left out`);
    if (preview.files) {
        facts.push(`covers ${preview.covered} of ${preview.files} file(s) here`);
        facts.push(`${preview.changed} would be renumbered`);
        if (preview.title_agreements || preview.aired_title_agreements) {
            facts.push(`episode titles agree on ${preview.title_agreements} `
                       + `(${preview.aired_title_agreements} with the current numbering)`);
        }
    }
    let html = `<p style="font-size:11px;color:var(--txt2);margin:4px 0">${esc(facts.join(" · "))}</p>`;
    if (preview.gap_count) {
        const more = preview.gap_count - preview.gaps.length;
        html += `<p class="order-gaps" style="font-size:11px;color:var(--amber);margin:4px 0">`
            + `Cannot be mapped as requested, held for review: ${esc(preview.gaps.join(", "))}`
            + `${more > 0 ? ` and ${more} more` : ""}</p>`;
    }
    if (preview.samples.length) {
        html += `<table class="order-samples" style="font-size:11px;color:var(--txt2);width:100%"><tbody>`;
        for (const row of preview.samples) {
            html += `<tr><td>${esc(row.filename)}</td><td>${esc(row.from)} → ${esc(row.to)}</td>`
                + `<td>${esc(row.title)}${row.title_agrees ? " ✓ title agrees" : ""}</td></tr>`;
        }
        html += `</tbody></table>`;
    }
    return html;
}

function providerOrdersHtml(data) {
    let html = `<label style="display:block;margin:14px 0 4px;font-size:11px;color:var(--txt3)">ORDERS PUBLISHED BY TMDB</label>`;
    if (!data.available) {
        return html + `<p id="order-provider-note" style="font-size:11px;color:var(--txt3)">${esc(data.reason)}</p>`;
    }
    if (!data.groups.length) {
        return html + `<p id="order-provider-note" style="font-size:11px;color:var(--txt3)">TMDb publishes no alternate order for this show. A CSV can still be imported below.</p>`;
    }
    data.groups.forEach((group, index) => {
        const suggested = group.group_id === data.suggested;
        html += `<div class="order-group" style="border:1px solid var(--border);border-radius:6px;padding:8px;margin-top:6px">`;
        html += `<div style="display:flex;gap:8px;align-items:center">`
            + `<strong style="font-size:12px">${esc(group.name)}</strong>`
            + `<span style="font-size:10px;color:var(--txt3)">${esc(group.type_name)} · ${group.episode_count} episodes in ${group.group_count} group(s)</span>`
            + `${suggested ? `<span class="order-suggested" style="font-size:10px;color:var(--green)">fits these files' episode titles best</span>` : ""}`
            + `<span style="flex:1"></span>`;
        if (!group.problem) {
            const copy = group.saved_as ? `"${esc(group.saved_as)}" (v${group.saved_version})` : "";
            const label = !group.saved_as ? "Use this order"
                : group.active ? `Refresh ${copy} — in use` : `Refresh ${copy} — not in use`;
            html += `<button class="glass-btn order-use" data-group="${index}" style="font-size:10px;padding:3px 8px">${label}</button>`;
        }
        html += `</div>`;
        if (group.description) html += `<p style="font-size:10px;color:var(--txt3);margin:4px 0">${esc(group.description)}</p>`;
        html += orderPreviewHtml(group);
        html += `</div>`;
    });
    if (data.not_shown) html += `<p style="font-size:10px;color:var(--txt3)">${data.not_shown} more order(s) not shown.</p>`;
    return html;
}

async function loadProviderOrders(context) {
    let data;
    try {
        data = await api("/api/episode-orders/provider", {
            method: "POST",
            body: JSON.stringify({ datasource: context.datasource, show_id: context.show_id,
                                   files: orderFiles(context) }),
        });
    } catch (err) {
        data = { available: false, groups: [],
                 reason: `${err.message} A CSV can still be imported below.` };
    }
    // The dialog may have been closed or pointed at another show meanwhile.
    const holder = $id("order-provider");
    if (!context.current() || _orderContext !== context || !holder) return;
    holder.innerHTML = providerOrdersHtml(data);
    holder.querySelectorAll(".order-use").forEach(button =>
        button.addEventListener("click", () =>
            useProviderOrder(data.groups[Number(button.dataset.group)])));
}

/* "Use this order" is a choice: the order is imported and the show renames by
   it. "Refresh" is not: it updates the copy the show already has, and the
   order in use — a hand-made one, another import, or aired order — stays
   the one the user chose. Only a copy that IS in use is re-applied. */
async function useProviderOrder(group) {
    const context = _orderContext;
    if (!context?.current()) return;
    const choosing = !group.saved_as || !!group.active;
    let saved;
    try {
        saved = await api("/api/episode-orders/provider/save", {
            method: "POST",
            body: JSON.stringify({ datasource: context.datasource, show_id: context.show_id,
                                   group_id: group.group_id, activate: choosing }),
        });
    } catch (err) {
        if (context.current()) await renderEpisodeOrders(err.message);
        return;
    }
    if (!context.current()) return;
    if (!choosing) {
        await renderEpisodeOrders(saved.unchanged
            ? `"${saved.name}" is unchanged on TMDb (v${saved.version}). The order in use was not changed.`
            : `"${saved.name}" was refreshed to v${saved.version}. The order in use was not changed — pick it above to use it.`);
        return;
    }
    closeModal();
    status(saved.unchanged
        ? `"${saved.name}" is unchanged on TMDb (v${saved.version}) — re-matching ${context.show}…`
        : `Using "${saved.name}" v${saved.version} for ${context.show} — re-matching…`);
    return rematchShow(context);
}

/* Re-matching is what makes the choice visible — and only this show's rows
   have a different answer now. */
function rematchShow(context, changes = null) {
    const paths = new Set(context.files.map(file => file.path));
    for (const sub of captionsFor(paths)) paths.add(sub.path);
    if (!paths.size) return statusDone("Order updated. No files in this review use it.");
    if (!changes) {
        // The order was persisted. Old destinations cannot run if matching fails.
        scannedFiles.forEach((file, i) => {
            if (!paths.has(file.path) || !matchResults[i]) return;
            matchResults[i].stale = true;
            matchResults[i].plan_error = "Episode order changed. Match again.";
        });
        renderRight();
        updateFooter();
    }
    return doMatch(paths, context, changes);
}

/* The order is applied on the server, so there is nothing to recompute
   here: the show's rows are matched again. */
async function activateEpisodeOrder(name) {
    const context = _orderContext;
    if (!context?.current()) return;
    try {
        await api("/api/episode-orders/activate", {
            method: "POST",
            body: JSON.stringify({ datasource: context.datasource, show_id: context.show_id,
                                   name: name || null }),
        });
    } catch (err) {
        if (context.current()) await renderEpisodeOrders(err.message);
        return;
    }
    if (!context.current()) return;
    closeModal();
    status(name ? `Using "${name}" for ${context.show} — re-matching…`
                : `Back to aired order for ${context.show} — re-matching…`);
    return rematchShow(context);
}

async function importEpisodeOrder() {
    const context = _orderContext;
    if (!context?.current()) return;
    const name = $id("order-name").value.trim();
    const csv = $id("order-csv").value;
    if (!name || !csv.trim()) {
        await renderEpisodeOrders("Give the order a name and at least one line.");
        return;
    }
    try {
        await api("/api/episode-orders", {
            method: "POST",
            body: JSON.stringify({ datasource: context.datasource, show_id: context.show_id,
                                   name, csv, activate: true }),
        });
    } catch (err) {
        // The server refuses a map that contradicts itself and names the
        // offending line; that message is the whole value of showing it here.
        if (context.current()) await renderEpisodeOrders(err.message);
        return;
    }
    if (!context.current()) return;
    closeModal();
    status(`Saved "${name}" for ${context.show} — re-matching…`);
    return rematchShow(context);
}

async function deleteEpisodeOrder(name) {
    const context = _orderContext;
    if (!context?.current()) return;
    try {
        await api("/api/episode-orders/forget", {
            method: "POST",
            body: JSON.stringify({ datasource: context.datasource, show_id: context.show_id, name }),
        });
    } catch (err) {
        if (context.current()) await renderEpisodeOrders(err.message);
        return;
    }
    if (!context.current()) return;
    closeModal();
    status(`Deleted "${name}" — re-matching in aired order…`);
    return rematchShow(context);
}

/* ─── Library health inventory — FEAT-008 ─────────────────────────
   Scan-and-review answers "what shall I do with these files". This answers
   "what is in here, and what looks wrong with it", before deciding to change
   anything. Read-only in the strongest sense: it opens no media file and
   writes nothing — and what it finds can be sent into the normal review,
   which is where acting on it belongs. */

const INVENTORY_KINDS = [
    ["broken_link", "Broken links"],
    ["orphan_companion", "Orphan companions"],
    ["missing_subtitle", "Missing subtitles"],
    ["unnameable", "Unnameable"],
    ["inconsistent_naming", "Inconsistent naming"],
];

let _inventory = null;
let _inventoryFilter = "";

async function takeInventory(path) {
    if (activeJob) return;
    const target = (path || elScanPath.value.trim());
    if (!target) { elScanPath.focus(); return; }

    modalTitle.textContent = "Library inventory";
    modalBody.innerHTML = `<div style="text-align:center;padding:18px;color:var(--txt3)"><span class="spinner"></span>
        <p style="font-size:11px;margin-top:8px">Reading names only — no media file is opened.</p></div>`;
    openModal();

    let data;
    try {
        data = await api("/api/inventory", {
            method: "POST",
            body: JSON.stringify({ path: target, recursive: !!(elRecursive && elRecursive.checked) }),
        });
    } catch (err) {
        modalBody.innerHTML = `<p class="browse-error">${esc(err.message)}</p>
            <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
                <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button></div>`;
        return;
    }
    if (data.cancelled) { closeModal(); statusDone("Inventory cancelled"); return; }
    _inventory = data;
    _inventoryFilter = "";
    renderInventory();
}

function renderInventory() {
    if (!_inventory) return;
    const summary = _inventory.summary || {};
    const observations = _inventory.observations || [];
    const shown = _inventoryFilter
        ? observations.filter(o => o.kind === _inventoryFilter)
        : observations;

    let html = `<p style="color:var(--txt2);font-size:12px;margin-bottom:8px">
        <code>${esc(_inventory.root)}</code> — ${summary.files} file(s),
        ${summary.media} media, ${esc(fmt(summary.total_size || 0))}.
        Nothing here was opened or changed.</p>`;
    if (_inventory.note) {
        html += `<p style="color:var(--amber);font-size:11px;margin-bottom:8px">${esc(_inventory.note)}</p>`;
    }

    // Filters, with their counts — a kind with nothing to show is not offered.
    html += `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px">`;
    html += `<button class="glass-btn inv-filter" data-kind="" style="font-size:10px;padding:3px 8px">All (${observations.length})</button>`;
    for (const [kind, label] of INVENTORY_KINDS) {
        const count = (summary.by_kind || {})[kind] || 0;
        if (!count) continue;
        html += `<button class="glass-btn inv-filter" data-kind="${esc(kind)}" style="font-size:10px;padding:3px 8px">${esc(label)} (${count})</button>`;
    }
    html += `</div>`;

    if (!observations.length && _inventory.complete !== false) {
        html += `<p style="color:var(--green);font-size:12px">Nothing looks wrong here.</p>`;
    } else if (observations.length) {
        html += `<div style="max-height:46vh;overflow:auto;border:1px solid var(--border);border-radius:6px;padding:8px">`;
        for (const observation of shown) {
            html += `<div style="display:flex;gap:6px;align-items:center;padding:3px 0">
                <span style="flex:1;font-size:11px;color:var(--txt2);word-break:break-all">${esc(observation.detail)}</span>
                <span style="font-size:10px;color:var(--txt3);white-space:nowrap">${esc(observation.kind.replace(/_/g, " "))}</span>
            </div>`;
        }
        html += `</div>`;
    }

    // What the button promises is FILES, not findings: one file can carry
    // several observations, and a broken link carries no file at all. Both
    // made the count promise more than arrived.
    const brokenPaths = new Set(observations.filter(o => o.kind === "broken_link")
                                            .map(o => o.path));
    const sendable = [...new Set(shown.map(o => o.path))].filter(path => !brokenPaths.has(path));
    const dropped = new Set(shown.map(o => o.path)).size - sendable.length;
    html += `<div style="display:flex;gap:8px;margin-top:12px;align-items:center">
        <button class="glass-btn btn-scan" id="inv-review" ${sendable.length ? "" : "disabled"}
                title="Scan these files into the normal review, where you can act on them">Send ${sendable.length} to review</button>
        ${dropped ? `<span style="font-size:10px;color:var(--txt3)">${dropped} broken link(s) cannot be reviewed — there is no file to rename.</span>` : ""}
        <span style="flex:1"></span>
        <button class="glass-btn" data-on-click="closeModal">Close</button></div>`;

    modalBody.innerHTML = html;
    modalBody.querySelectorAll(".inv-filter").forEach(button =>
        button.addEventListener("click", () => {
            _inventoryFilter = button.dataset.kind || "";
            renderInventory();
        }));
    $id("inv-review")?.addEventListener("click", () => sendInventoryToReview(sendable));
}

/* Acting on a finding happens in the review, not here. This scans exactly
   the files behind the shown observations — nothing is renamed by looking. */
async function sendInventoryToReview(paths) {
    if (!paths.length) return;
    closeModal();
    await scanPaths(paths);
}

/* ─── Byte-identical duplicates — FEAT-007 ────────────────────────
   "Keep largest" compares sizes. Two different encodes of one episode can be
   the same size by coincidence, and two identical files can be named nothing
   alike — so size is evidence, not an answer. This reads the bytes.

   It changes nothing: no file is deleted, moved or deselected by finding out
   that it is a duplicate. Choosing which copy to keep stays a selection the
   person makes. */

function unknownFiles(failures = []) {
    return failures.map(f => `<p style="color:var(--amber)">Unknown · ${esc(f.path)} — ${esc(f.error)}</p>`).join("");
}

async function compareConflictContents(ci) {
    const conflict = _activeConflicts[ci];
    if (!conflict) return;
    const files = conflict._origs
        .map(path => scannedFiles.find(f => f.path === path))
        .filter(Boolean);
    if (files.length < 2) return;

    if (activeJob) return;
    delete conflict.comparison;
    closeModal();
    const modal = modalGen;
    const data = await compareFiles(files);
    if (!data || modal !== modalGen || conflict !== _activeConflicts[ci]) return;
    if (!data.cancelled) {
        const missing = conflict._origs.filter(path => !files.some(f => f.path === path));
        let html = unknownFiles([...(data.failures || []),
            ...missing.map(path => ({ path, error: "Not in review" }))]);
        for (const group of data.groups || []) {
            html += `<p>These files are byte-identical: ${group.files.map(f => esc(f.path)).join(", ")}</p>`;
        }
        if (!html) html = "<p>No identical files in this group.</p>";
        conflict.comparison = { revision: reviewRevision(), files, html };
    }
    renderConflictsDialog();
}

/* The batch question: which files in this scan are the same file? */
async function findIdenticalFiles() {
    if (activeJob || scannedFiles.length < 2) return;

    const revision = reviewRevision();
    const modal = modalGen;
    let estimate;
    try {
        estimate = await api("/api/duplicates/estimate",
                             { method: "POST", body: JSON.stringify({ files: scannedFiles }) });
    } catch (err) {
        if (revision !== reviewRevision() || modal !== modalGen) return;
        statusDone("Could not check for duplicates: " + err.message);
        return;
    }
    if (revision !== reviewRevision() || modal !== modalGen) return;
    if (!estimate.candidate_files) {
        modalTitle.textContent = "Identical files";
        modalBody.innerHTML = `<p style="color:var(--txt2);font-size:12px;line-height:1.6">
            No shared positive sizes in this scan. Empty or unmeasured files are unknown. Nothing was read.</p>
            <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
                <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button></div>`;
        openModal();
        return;
    }

    // The cost, before paying it: on a share this is minutes per gigabyte.
    const proceed = await confirmDialog(
        `Compare ${estimate.candidate_files} file(s) byte for byte?\n\n` +
        `Only files that share a size with another can be identical, so that is up to ` +
        `${fmt(estimate.bytes_to_read)} to read — on a network share this takes a while. ` +
        `Nothing is deleted or deselected; you get a list.`,
        { okText: "Compare", cancelText: "Cancel" });
    if (!proceed) return;

    if (revision !== reviewRevision()) return;
    const before = modalGen;
    const data = await compareFiles(scannedFiles);
    if (before === modalGen && data && !data.cancelled) showDuplicateGroups(data);
}

async function compareFiles(files) {
    const job = beginJob("duplicates");
    if (!job) return;
    const revision = reviewRevision();
    status("Comparing file contents…", undefined, "duplicates");
    try {
        const data = await jobRequest(job, "/api/duplicates", {
            method: "POST", body: JSON.stringify({ files }) });
        if (!ownsJob(job)) return;
        if (revision !== reviewRevision()) return statusDone("Review changed. Compare again.");
        if (data.cancelled) statusDone("Comparison cancelled — nothing was changed");
        else statusHide();
        return data;
    } catch (err) {
        if (ownsJob(job)) statusDone("Could not compare them: " + err.message);
    } finally {
        finishJob(job);
    }
}

function showDuplicateGroups(data) {
    modalTitle.textContent = "Identical files";
    const groups = data.groups || [];
    window._duplicateGroups = groups;
    window._comparedFiles = new Set(scannedFiles);
    let html = unknownFiles(data.failures);
    if (!groups.length && !html) html = "<p>No byte-identical files.</p>";
    html += `<p>${esc(fmt(data.bytes_read || 0))} read · ${groups.length} confirmed group(s).</p>`;
    if (groups.length) html += `<p>${esc(fmt(data.logical_duplicate_bytes || 0))} in duplicate names ·
        up to ${esc(fmt(data.reclaimable || 0))} in separate copies.
        <strong>Nothing is deleted.</strong> "Keep this one" only changes selection.</p>`;
    groups.forEach((group, gi) => {
        html += `<div style="padding:8px 0;border-top:1px solid var(--border)">
            <div style="font-size:11px;color:var(--txt3)">${esc(fmt(group.size))} each ·
                ${group.files.length} copies · ${esc(group.algorithm)} ${esc(group.digest.slice(0, 12))}…</div>`;
        group.files.forEach((file, fi) => {
            html += `<div style="display:flex;align-items:center;gap:6px;margin-top:4px">
                <span style="flex:1;font-size:11px;color:var(--txt2);word-break:break-all">${esc(file.path)}</span>
                <button class="glass-btn dup-keep" data-gi="${gi}" data-fi="${fi}"
                        style="font-size:10px;padding:3px 8px">Keep this one</button>
            </div>`;
        });
        html += `</div>`;
    });
    html += `<div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
        <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button></div>`;
    modalBody.innerHTML = html;
    modalBody.querySelectorAll(".dup-keep").forEach(button =>
        button.addEventListener("click", () => keepOneCopy(Number(button.dataset.gi),
                                                           Number(button.dataset.fi))));
    openModal();
}

/* Selection only. The other copies stay in the list, stay on disk, and can
   be selected again — this is a review decision, not a deletion. */
function keepOneCopy(gi, fi) {
    const group = (window._duplicateGroups || [])[gi];
    if (!group || !group.files.every(file => window._comparedFiles.has(
        scannedFiles[_findIdxByOriginal(file.path)]))) return;
    const keep = group.files[fi];
    let changed = 0;
    group.files.forEach(file => {
        const index = scannedFiles.findIndex(f => f.path === file.path);
        if (index < 0) return;
        if (file.path === keep.path) selectedSet.add(index);
        else if (selectedSet.delete(index)) changed++;
    });
    renderLeft();
    renderRight();
    updateFooter();
    statusDone(`Keeping ${Path.basename(keep.path)} — ${changed} copy(ies) deselected, none deleted`);
}

async function handleDroppedPaths(paths) {
    if (paths.length > 1) return scanPaths(paths);
    if (paths.length) return runScan("/api/scan", { path: paths[0] });
}

function showNotice(msg) {
    modalTitle.textContent = "Notice";
    modalBody.innerHTML = `<p style="white-space:pre-wrap;color:var(--txt2)">${esc(msg)}</p>`;
    openModal();
}

// Helper: Path utilities
const Path = {
    basename(path) {
        return path.split('/').pop().split('\\').pop();
    }
};

/* esc() and safeUrl() come from static/escape.js, loaded first. They are the
   reason a filename containing a double quote can no longer close the
   attribute it is rendered into. */

/* ─── Action → Destination availability ───────────────────────
   Rename (in-place) never moves files, so the Destination field + Browse
   can't apply — disable them. (The old per-action explanation line was
   removed; the action labels are self-explanatory.) */
function updateActionUI() {
    if (!elDest) return;
    const inPlace = elAction.value === "rename";
    elDest.disabled = inPlace;
    if (elDestBrowse) elDestBrowse.disabled = inPlace;
    elDest.title = inPlace
        ? "Rename (in-place) never moves files — destination not used"
        : "Optional: build template paths under this folder instead of next to each file";
}

elAction.addEventListener("change", () => {
    updateActionUI();
    persistPrefs();
    // RENAME lands beside the source, so the action changes the effective
    // paths and the conflicts — but not what a template renders.
    onPlanSettingsChanged({ rerendersPaths: false });
});
elSource.addEventListener("change", persistPrefs);

/* ─── Last-used preferences (shared localStorage, all build targets) ──────
   localStorage is per-origin and persists across sessions identically in the
   Electron renderer and a Docker browser tab, so one implementation covers all
   targets with no file-permission or config-path differences. */
const PREFS_KEY = "cinesort.prefs.v1";
// "aurora" was removed in the flat-UI redesign; applyTheme() maps any
// persisted unknown theme (incl. aurora) back to "dark".
const VALID_THEMES = ["dark", "light"];

function currentTheme() {
    return document.documentElement.getAttribute("data-theme") || "dark";
}
function applyTheme(name) {
    const t = VALID_THEMES.includes(name) ? name : "dark";
    document.documentElement.setAttribute("data-theme", t);
    // Reflect the choice in the Settings picker if it's open.
    document.querySelectorAll(".theme-swatch").forEach(b =>
        b.classList.toggle("active", b.dataset.theme === t));
    persistPrefsLocal();
    onViewportChange();      // a theme may set a different row height
}

/* Preferences live in two places on purpose.
   localStorage is the SYNCHRONOUS mirror: it restores instantly at startup, so
   the options card never flashes defaults while a fetch is in flight, and it
   still works when the backend is unreachable.
   The server copy is what makes one instance behave like one app — the Docker
   image is the recommended NAS deployment, so "the app" is one backend with a
   desktop browser, a laptop and a phone in front of it.
   What stays local-only: the theme and the last-scanned path. Those describe
   the device you are sitting at, not how you organize your library. */
const SHARED_PREFS_DEBOUNCE_MS = 500;
let sharedPrefsTimer = null;
const CUSTOM_PRESETS_KEY = "cinesort.customPresets";
const CUSTOM_PRESETS_MAX = 12;
const SYNCED_PRESETS_KEY = "cinesort.syncedPresets";
let sharedRevision = null, readGeneration = 0, readingPrefs = false;
let observedPrefs, pendingPrefs = {}, savingPrefs = false;
let presetBase = loadCustomPresets(SYNCED_PRESETS_KEY);

function sharedPrefsPayload() {
    return {
        datasource: elSource.value,
        action: elAction.value,
        template: elTemplate.value,
        destination: elDest ? elDest.value : "",
        subfolders: !!(elRecursive && elRecursive.checked),
        include_extras: !!(elIncludeExtras && elIncludeExtras.checked),
        write_sidecars: !!(elWriteSidecars && elWriteSidecars.checked),
    };
}

function pushSharedPrefs(extra) {
    const now = sharedPrefsPayload();
    for (const [key, value] of Object.entries(now)) {
        if (value !== observedPrefs[key]) pendingPrefs[key] = value;
    }
    observedPrefs = now;
    Object.assign(pendingPrefs, extra);
    if (sharedRevision === null) {
        if (!readingPrefs) syncPrefsFromServer();
        return;
    }
    schedulePrefsSave();
}

function schedulePrefsSave(retry = false) {
    if (savingPrefs || !Object.keys(pendingPrefs).length) return;
    clearTimeout(sharedPrefsTimer);
    sharedPrefsTimer = setTimeout(() => flushPrefs(retry), SHARED_PREFS_DEBOUNCE_MS);
}

async function flushPrefs(retry) {
    let conflicted = false;
    const patch = pendingPrefs;
    pendingPrefs = {};
    savingPrefs = true;
    try {
        const saved = await api("/api/prefs", { method: "PUT",
            body: JSON.stringify({ ...patch, revision: sharedRevision }) });
        sharedRevision = saved.revision;
        if (patch.custom_presets) rememberPresetBase(saved.custom_presets ?? patch.custom_presets);
    } catch (err) {
        const newer = Object.keys(pendingPrefs).length > 0;
        pendingPrefs = { ...patch, ...pendingPrefs };
        const current = err?.detail?.current;
        if (!Number.isInteger(current?.revision)) {
            status("Preferences not synced. " + (typeof err?.detail === "string"
                ? err.detail : "Retry by editing a preference."), 0);
            return;
        }
        sharedRevision = current.revision;
        if (pendingPrefs.custom_presets) reconcilePresets(current.custom_presets || []);
        if (retry && !newer) {
            status("Preferences changed again elsewhere. Edit a preference to retry.", 0);
            return;
        }
        conflicted = true;
    } finally {
        savingPrefs = false;
    }
    schedulePrefsSave(conflicted);
}

function rememberPresetBase(list) {
    presetBase = list;
    try { localStorage.setItem(SYNCED_PRESETS_KEY, JSON.stringify(list)); }
    catch { /* The in-memory baseline still protects this session. */ }
}

// Replay only local changes against the latest server list. A plain union
// would bring back a preset somebody deliberately removed.
function reconcilePresets(stored) {
    const base = new Map(presetBase.map(p => [p.label, p.template]));
    const mine = new Map((pendingPrefs.custom_presets ?? loadCustomPresets())
        .map(p => [p.label, p.template]));
    const result = new Map(stored.map(p => [p.label, p.template]));
    const conflicts = [];
    for (const label of new Set([...base.keys(), ...mine.keys()])) {
        if (mine.get(label) === base.get(label)) continue;
        if (result.get(label) !== base.get(label) && result.get(label) !== mine.get(label)) {
            conflicts.push(label);
        } else if (!mine.has(label)) {
            result.delete(label);
        } else if (result.has(label) || result.size < CUSTOM_PRESETS_MAX) {
            result.set(label, mine.get(label));
        } else {
            conflicts.push(label);
        }
    }
    const list = Array.from(result, ([label, template]) => ({ label, template }));
    rememberPresetBase(stored);
    saveCustomPresets(list, { push: false });
    renderCustomPresets();
    if (conflicts.length) status("Kept shared presets. Check conflicts or preset limit for " + conflicts.join(", "), 0);
    if (JSON.stringify(list) === JSON.stringify(stored)) delete pendingPrefs.custom_presets;
    else pendingPrefs.custom_presets = list;
}

function persistPrefsLocal() {
    try {
        localStorage.setItem(PREFS_KEY, JSON.stringify({
            datasource: elSource.value,
            action: elAction.value,
            template: elTemplate.value,
            scanPath: elScanPath.value,
            destPath: elDest ? elDest.value : "",
            subfolders: !!(elRecursive && elRecursive.checked),
            includeExtras: !!(elIncludeExtras && elIncludeExtras.checked),
            writeSidecars: !!(elWriteSidecars && elWriteSidecars.checked),
            theme: currentTheme(),
        }));
    } catch { /* storage disabled — non-fatal */ }
}

function persistPrefs() {
    persistPrefsLocal();
    pushSharedPrefs();
}
function restorePrefs() {
    let p;
    try { p = JSON.parse(localStorage.getItem(PREFS_KEY) || "{}"); }
    catch { p = {}; }
    if (!p || typeof p !== "object") p = {};
    // Only apply values that are still valid options (guards against stale data).
    if (p.datasource && [...elSource.options].some(o => o.value === p.datasource)) elSource.value = p.datasource;
    if (p.action && [...elAction.options].some(o => o.value === p.action)) elAction.value = p.action;
    if (typeof p.template === "string" && p.template) elTemplate.value = p.template;
    if (typeof p.scanPath === "string" && p.scanPath) elScanPath.value = p.scanPath;
    if (elDest && typeof p.destPath === "string") elDest.value = p.destPath;
    if (elRecursive && typeof p.subfolders === "boolean") elRecursive.checked = p.subfolders;
    if (elIncludeExtras) elIncludeExtras.checked = p.includeExtras === true;
    if (elWriteSidecars) elWriteSidecars.checked = p.writeSidecars === true;
    applyTheme(p.theme || "dark");
}

/* Second pass: adopt whatever this INSTANCE knows, so a fresh browser inherits
   the options and presets the user built elsewhere. Runs after the synchronous
   restore above, and silently does nothing when the backend is unreachable. */
async function syncPrefsFromServer() {
    const request = ++readGeneration;
    readingPrefs = true;
    let shared;
    try { shared = await api("/api/prefs"); }
    catch { return; }
    finally { if (request === readGeneration) readingPrefs = false; }
    if (request !== readGeneration) return;
    if (!Number.isInteger(shared?.revision)) {
        status("Preferences not synced. Check access to prefs.json and its format.", 0);
        return;
    }
    sharedRevision = shared.revision;

    // Only the fields the user has not touched since this request went out.
    // The options card is deliberately usable while it is in flight, so a
    // slow answer must never undo a template typed in the meantime.
    const previousPlan = JSON.stringify(planSettings());
    const now = sharedPrefsPayload();
    for (const key of Object.keys(now)) {
        if (now[key] !== observedPrefs[key]) pendingPrefs[key] = now[key];
    }
    const untouched = key => !(key in pendingPrefs);

    if (untouched("datasource") && shared.datasource && [...elSource.options].some(o => o.value === shared.datasource)) elSource.value = shared.datasource;
    if (untouched("action") && shared.action && [...elAction.options].some(o => o.value === shared.action)) elAction.value = shared.action;
    if (untouched("template") && typeof shared.template === "string" && shared.template) elTemplate.value = shared.template;
    // Empty is a destination somebody cleared, not a missing value: skipping
    // it left a browser holding a stale path nothing could get rid of.
    if (elDest && untouched("destination") && typeof shared.destination === "string") elDest.value = shared.destination;
    if (elRecursive && untouched("subfolders") && typeof shared.subfolders === "boolean") elRecursive.checked = shared.subfolders;
    if (elIncludeExtras && untouched("include_extras") && typeof shared.include_extras === "boolean") elIncludeExtras.checked = shared.include_extras;
    if (elWriteSidecars && untouched("write_sidecars") && typeof shared.write_sidecars === "boolean") elWriteSidecars.checked = shared.write_sidecars;

    if (previousPlan !== JSON.stringify(planSettings())) onPlanSettingsChanged();
    reconcilePresets(shared.custom_presets || []);
    observedPrefs = sharedPrefsPayload();
    schedulePrefsSave();
    updateActionUI();
    updateTemplatePreview();
    // Mirror what the server just told us, WITHOUT echoing it back. Skipping
    // this left localStorage holding the startup defaults, so the next load
    // with an unreachable backend would silently drop the shared template.
    persistPrefsLocal();
}
restorePrefs();
observedPrefs = sharedPrefsPayload();
for (const toggle of [elRecursive, elIncludeExtras, elWriteSidecars]) {
    toggle?.addEventListener("change", persistPrefs);
}

updateActionUI(); // run once on load (after prefs restore so it reflects the saved action)

// Then adopt this instance's shared preferences, if it has any. Deliberately
// not awaited: the UI is already usable from localStorage, and a slow or
// absent backend must not delay it.
syncPrefsFromServer();

/* ─── Custom template presets ─────────────────────────────────
   Saved under their own localStorage key (same per-origin persistence as
   PREFS_KEY — identical in the Electron renderer and any browser). Labels
   and templates are USER-CONTROLLED strings: buttons are built with
   createElement + textContent + index closures, never innerHTML — esc()
   doesn't escape quotes in attribute context, so string-built markup would
   be injectable here. */
function loadCustomPresets(key = CUSTOM_PRESETS_KEY) {
    try {
        const raw = JSON.parse(localStorage.getItem(key) || "[]");
        if (!Array.isArray(raw)) return [];
        return raw
            .filter(p => p && typeof p.label === "string" && typeof p.template === "string"
                          && p.label.trim() && p.template.trim()
                          && p.label.length <= 24 && p.template.length <= 500)
            .slice(0, CUSTOM_PRESETS_MAX);
    } catch { return []; }   // malformed storage degrades to no custom presets
}
function saveCustomPresets(list, { push = true } = {}) {
    try { localStorage.setItem(CUSTOM_PRESETS_KEY, JSON.stringify(list)); }
    catch { /* storage disabled — non-fatal, presets just don't persist */ }
    // push:false when the list CAME from the server — echoing it straight back
    // would be a pointless round trip.
    if (push) pushSharedPrefs({ custom_presets: list });
}

function renderCustomPresets() {
    const slot = $id("custom-presets");
    if (!slot) return;
    slot.textContent = "";
    const presets = loadCustomPresets();
    presets.forEach(p => {
        const btn = document.createElement("button");
        btn.className = "preset-btn preset-custom";
        btn.textContent = p.label;
        btn.title = p.template + "  ·  right-click to remove";
        btn.addEventListener("click", () => {
            elTemplate.value = p.template;
            persistPrefs();
            updateTemplatePreview();
            onPlanSettingsChanged();
        });
        btn.addEventListener("contextmenu", async e => {
            e.preventDefault();
            if (!await confirmDialog(`Remove preset "${p.label}"?`, { okText: "Remove", danger: true })) return;
            const list = loadCustomPresets();
            const index = list.findIndex(item => item.label === p.label && item.template === p.template);
            if (index < 0) return;
            list.splice(index, 1);
            saveCustomPresets(list);
            renderCustomPresets();
            status(`Preset removed: ${p.label}`);
            hideStatusLater(1500);
        });
        slot.appendChild(btn);
    });
    // A saved preset may match the current template — reflect its active state.
    if (typeof highlightActivePreset === "function") highlightActivePreset();
}

$id("template-save")?.addEventListener("click", () => {
    const tpl = elTemplate.value.trim();
    if (!tpl) { elTemplate.focus(); return; }
    const list = loadCustomPresets();
    if (list.length >= CUSTOM_PRESETS_MAX) {
        status(`Preset limit reached (${CUSTOM_PRESETS_MAX}) — right-click one to remove it first`);
        hideStatusLater(2500);
        return;
    }
    modalTitle.textContent = "Save preset";
    modalBody.innerHTML = `
        <p style="color:var(--txt2);font-size:12px;margin-bottom:8px">
            Name for this template preset:</p>
        <code style="display:block;font-size:11px;color:var(--txt3);margin-bottom:10px;word-break:break-all" id="save-preset-tpl"></code>
        <div style="display:flex;gap:8px">
            <input type="text" id="preset-name" class="glass-input" style="flex:1" maxlength="24" spellcheck="false">
            <button class="glass-btn btn-scan" id="preset-name-ok">Save preset</button>
        </div>
        <p style="font-size:10px;color:var(--txt3);margin-top:8px">Saving under an existing name replaces it. Right-click a saved preset to remove it.</p>`;
    // textContent, not markup — the template is user input.
    $id("save-preset-tpl").textContent = tpl;
    const nameEl = $id("preset-name");
    nameEl.value = tpl.slice(0, 18);
    openModal();
    nameEl.focus();
    nameEl.select();

    const commit = () => {
        const label = nameEl.value.trim().slice(0, 24);
        if (!label) { nameEl.focus(); return; }
        const fresh = loadCustomPresets().filter(p => p.label !== label);
        fresh.push({ label, template: tpl });
        saveCustomPresets(fresh);
        renderCustomPresets();
        R.closeModal();
        status(`Preset saved: ${label}`);
        hideStatusLater(1500);
    };
    $id("preset-name-ok").addEventListener("click", commit);
    nameEl.addEventListener("keydown", e => {
        e.stopPropagation();   // shield the pane shortcuts, as every modal input does
        if (e.key === "Enter") { e.preventDefault(); commit(); }
    });
});

renderCustomPresets();   // initial render from storage

/* Rebuild the Action dropdown from the backend (GET /api/actions) so the
   option list always mirrors the RenameAction enum — the hardcoded HTML list
   is only a fallback for offline/startup races. Runs after restorePrefs(),
   preserving the user's saved action across the rebuild. */
(async function initActions() {
    let actions;
    try {
        actions = await api("/api/actions");
    } catch { return; }   // backend unreachable — keep the static fallback list
    if (!Array.isArray(actions) || actions.length === 0) return;

    const saved = elAction.value;
    elAction.innerHTML = "";
    for (const a of actions) {
        if (!a || typeof a.value !== "string") continue;
        const o = document.createElement("option");
        o.value = a.value;
        o.textContent = a.label || a.value;
        elAction.appendChild(o);
    }
    if ([...elAction.options].some(o => o.value === saved)) elAction.value = saved;
    updateActionUI();
})();


elScanPath.addEventListener("keydown", e => { if (e.key === "Enter") doScan(); });
elDest?.addEventListener("input", () => { persistPrefs(); onPlanSettingsChanged(); });

/* ─── Destination browse ──────────────────────────────────────
   Same thin adapter as the scan Browse button: native OS folder picker on
   desktop (reaches $HOME/mounts, can create a new folder), the allow-listed
   HTML browser (mounted volumes only) on Docker/web. Both write the chosen
   folder into #dest-path. */
function setDestination(dir) {
    if (!elDest || !dir) return;
    elDest.value = dir;
    persistPrefs();
    onPlanSettingsChanged();
    status(`Destination: ${dir}`);
    hideStatusLater(1800);
}
async function pickDestFolder() {
    let paths = [];
    try {
        paths = await window.electronAPI.pickPaths({
            properties: ["openDirectory", "createDirectory", "showHiddenFiles"],
        });
    } catch (err) {
        statusDone("Picker failed: " + err.message);
        return;
    }
    if (paths && paths[0]) setDestination(paths[0]);   // single folder (no multiSelections)
}
elDestBrowse?.addEventListener("click", () => {
    if (elDestBrowse.disabled) return;
    if (isElectron && typeof window.electronAPI.pickPaths === "function") {
        pickDestFolder();
    } else {
        // Start where the field already points (if valid), else the default root.
        showBrowseDialog(elDest?.value.trim() || undefined,
                         { mode: "pickFolder", onPick: setDestination });
    }
});
// The toolbar Scan button previously had no handler — clicking it did nothing
// (scan only worked via Enter in the path field or the Browse dialog). Wire it.
btnScan.addEventListener("click", doScan);

/* ─── Browse ──────────────────────────────────────────────── */
// Desktop builds (deb/AppImage) use the native OS picker, which reaches $HOME
// and any mount/share. Docker and plain-browser builds fall back to the
// server-side HTML browser, which stays restricted to mounted volumes.
btnBrowse.addEventListener("click", () => {
    if (isElectron && typeof window.electronAPI.pickPaths === "function") {
        showNativePicker();
    } else {
        // No arg → showBrowseDialog resolves the default root from /api/browse-roots
        // (first existing mounted volume, e.g. /media). Avoids landing on a
        // non-existent /mnt in Docker, which looked like "nothing to select".
        showBrowseDialog();
    }
});

/* Shared: scan a list of file/folder paths and load them into the panes. */
async function scanPaths(paths) {
    if (paths.length) return runScan("/api/scan-batch", { paths });
}

async function runScan(endpoint, input) {
    const job = beginJob("scan");
    if (!job) return;
    // Starting a new scan invalidates old plans, choice dialogs and previews.
    resetRemap();
    clearCapacity();
    sessionGen++;
    job.gen = sessionGen;
    pendingEditions = [];
    pendingSelections = [];
    delete window._pendingMatchFiles;
    delete window._pendingSelectionGroup;
    clearTimeout(_planTimer);
    const revision = reviewRevision();
    job.polling = true;
    status("Scanning…", undefined, "scan");
    try {
        const data = await jobRequest(job, endpoint, {
            method: "POST", body: JSON.stringify({ ...input, recursive: elRecursive.checked,
                                                   include_extras: elIncludeExtras.checked }),
        });
        if (!ownsJob(job)) return;
        job.polling = false;
        if (revision !== reviewRevision()) {
            statusDone("Scan results ignored because the review changed — scan again when ready.");
            return;
        }
        if (!data.cancelled) {
            planSucceeded();
            scannedFiles = data.files;
            matchResults = new Array(scannedFiles.length).fill(null);
            selectedSet = new Set(scannedFiles.map((_, i) => i));
            focusedIdx = null;
            renderLeft(); renderRight();
            persistPrefs();
            updateTemplatePreview();
        }
        statusDone(scanSummary(data));
    } catch (err) {
        if (ownsJob(job)) statusDone("Scan failed: " + err.message);
    } finally {
        job.polling = false;
        finishJob(job);
    }
}

/* Native picker chooser (Electron only). On Linux a single GTK dialog can be
   either a file or a folder selector, not both, so we offer the choice. */
function showNativePicker() {
    modalTitle.textContent = "Add Media";
    modalBody.innerHTML = `
        <p style="color:var(--txt2);font-size:12px;margin-bottom:16px;line-height:1.6">
            Pick folders or files anywhere on this computer — your home folder,
            mounted drives, or network shares. You can also drag &amp; drop them
            onto the window.
        </p>
        <div style="display:flex;gap:10px">
            <button class="glass-btn btn-scan" id="pick-folders" style="flex:1;padding:16px;font-size:13px">
                📁 Choose Folder(s)
            </button>
            <button class="glass-btn" id="pick-files" style="flex:1;padding:16px;font-size:13px">
                📄 Choose File(s)
            </button>
        </div>`;
    openModal();
    $id("pick-folders").addEventListener("click", () => nativePick("folders"));
    $id("pick-files").addEventListener("click", () => nativePick("files"));
}

async function nativePick(mode) {
    const gen = sessionGen;
    const properties = mode === "folders"
        ? ["openDirectory", "multiSelections", "showHiddenFiles", "createDirectory"]
        : ["openFile", "multiSelections", "showHiddenFiles"];

    let paths = [];
    try {
        paths = await window.electronAPI.pickPaths({ properties });
    } catch (err) {
        if (gen !== sessionGen) return;
        closeModal();
        statusDone("Picker failed: " + err.message);
        return;
    }

    if (gen !== sessionGen) return;
    closeModal();
    if (!paths || paths.length === 0) return;   // cancelled
    await scanPaths(paths);
}

// Cached /api/browse-roots payload (shortcuts + default path + media exts).
let _browseRootsCache = null;
async function getBrowseRoots() {
    if (_browseRootsCache) return _browseRootsCache;
    try {
        return await api("/api/browse-roots");
    } catch {
        // Fallback to the historical defaults if the endpoint is unavailable.
        return {
            default_path: "/mnt",
            shortcuts: [{ name: "mnt", path: "/mnt" }, { name: "media", path: "/media" }],
            media_extensions: [],
        };
    }
}

async function showBrowseDialog(startPath, opts = {}) {
    // mode "scan" (default): multi-select files/folders → scanPaths.
    // mode "pickFolder": navigate to ONE folder and commit it via opts.onPick
    // (the Destination browse). Same allow-listed /api/browse either way.
    const pickFolder = opts.mode === "pickFolder";
    modalTitle.textContent = pickFolder ? "Choose Destination Folder" : "Browse Folders";
    // Wide, height-aware modal variant; removed again by R.closeModal().
    modalOverlay.classList.add("modal-wide");

    modalBody.innerHTML = '<p>Loading folders…</p>';
    openModal();
    const dialog = modalGen;
    let navigation = 0;
    const rootsInfo = await getBrowseRoots();
    if (dialog !== modalGen) return;
    _browseRootsCache = rootsInfo;
    const shortcuts = rootsInfo.shortcuts || [];
    const mediaExts = new Set(rootsInfo.media_extensions || []);
    // Nothing mounted: there is no folder to open on, and guessing one only
    // produces a 404. Say what is missing instead — the server supplies the
    // sentence because it knows which roots it would have accepted.
    if (!shortcuts.length && !startPath && rootsInfo.note) {
        modalBody.innerHTML = `<p class="browse-error">${esc(rootsInfo.note)}</p>
            <div style="display:flex;justify-content:flex-end;margin-top:12px">
                <button class="glass-btn" data-on-click="closeModal">Close</button></div>`;
        return;
    }
    if (!startPath) startPath = rootsInfo.default_path || "/mnt";

    // State persists across navigation (selection is no longer cleared on cd).
    const selectedPaths = new Set();
    let currentItems = [];
    let currentPath  = startPath;
    let mediaOnly    = false;
    let filterText   = "";
    // What the server actually holds, versus what it sent. A folder with more
    // children than one listing carries has to say so — the filter below
    // searches what arrived, not the folder.
    let listingTotal     = 0;
    let listingTruncated = false;
    let kbIndex      = -1;   // keyboard-focused index into the *visible* list

    function isMediaName(name) {
        const dot = name.lastIndexOf(".");
        if (dot < 0) return false;
        return mediaExts.has(name.slice(dot).toLowerCase());
    }

    function visibleItems() {
        const ft = filterText.trim().toLowerCase();
        return currentItems.filter(item => {
            if (item.type === "parent") return true;
            if (ft && !item.name.toLowerCase().includes(ft)) return false;
            if (mediaOnly && item.type === "file" && !isMediaName(item.name)) return false;
            return true;
        });
    }

    async function loadPath(path) {
        const request = ++navigation;
        const current = () => request === navigation && dialog === modalGen;
        try {
            const data = await api(`/api/browse?path=${encodeURIComponent(path)}`);
            if (!current()) return;
            currentItems = data.items;
            currentPath  = data.path;
            listingTotal     = data.total || 0;
            listingTruncated = !!data.truncated;
            filterText   = "";
            kbIndex      = -1;
            renderAll();
        } catch (err) {
            if (!current()) return;
            currentItems = [];
            currentPath  = path;
            listingTotal = 0;
            listingTruncated = false;
            renderAll(err.message);
        }
    }

    /* ── Full chrome (sidebar, path bar, crumbs, toolbar, list shell, actions) ── */
    function renderAll(error = null) {
        // Sidebar shortcuts
        let side = `<div class="browse-side"><div class="browse-side-title">Shortcuts</div>`;
        for (const sc of shortcuts) {
            const active = (currentPath === sc.path) ? " active" : "";
            side += `<button class="browse-shortcut${active}" data-path="${esc(sc.path)}" title="${esc(sc.path)}">📂 ${esc(sc.name || sc.path)}</button>`;
        }
        side += `</div>`;

        // Breadcrumb (clickable segments)
        const parts = currentPath.split("/").filter(Boolean);
        let crumbs = `<button class="crumb" data-path="/">/</button>`;
        let acc = "";
        for (const part of parts) {
            acc += "/" + part;
            crumbs += `<span class="crumb-sep">›</span><button class="crumb" data-path="${esc(acc)}">${esc(part)}</button>`;
        }

        let main = `<div class="browse-main">`;
        main += `<div class="browse-pathrow">
            <input type="text" id="browse-path-input" class="glass-input mono" spellcheck="false"
                   value="${esc(currentPath)}" placeholder="/path/to/folder">
            <button class="glass-btn" id="browse-go">Go</button>
        </div>`;
        main += `<div class="browse-crumbs">${crumbs}</div>`;
        main += `<div class="browse-toolbar">
            <input type="text" id="browse-filter" class="glass-input" spellcheck="false"
                   placeholder="Filter this folder…" value="${esc(filterText)}">
            <label class="cb-label"><input type="checkbox" id="browse-mediaonly" ${mediaOnly ? "checked" : ""}><span>Media only</span></label>
        </div>`;
        if (error) {
            main += `<p class="browse-error">${esc(error)}</p>`;
        }
        // A folder bigger than one listing says so. Not an error — the rows
        // below are usable — but the filter and "Select Visible" only ever see
        // what arrived, and presenting a slice as the whole folder is how a
        // scan quietly misses half a share.
        if (listingTruncated) {
            const loaded = currentItems.filter(it => it.type !== "parent").length;
            main += `<p class="browse-partial">This folder holds ${listingTotal.toLocaleString()} entries and the first ${loaded.toLocaleString()} were loaded. Filtering and Select Visible apply to those; open a subfolder or type a path to reach the rest.</p>`;
        }
        main += `<div id="browser-list" tabindex="0" class="browse-list" role="listbox" aria-multiselectable="${!pickFolder}" aria-label="Folder contents"></div>`;
        if (pickFolder) {
            main += `<div class="browse-tray" id="browse-tray"></div>`;
            main += `<div class="browse-actions">
                <button class="glass-btn" id="browse-cancel">Cancel</button>
                <button class="glass-btn btn-scan" id="browse-use">Use this folder</button>
            </div>`;
        } else {
            main += `<div class="browse-tray" id="browse-tray"></div>`;
            main += `<div class="browse-actions">
                <button class="glass-btn" id="browse-select-visible">Select Visible</button>
                <button class="glass-btn" id="browse-cancel">Cancel</button>
                <button class="glass-btn btn-scan" id="browse-scan">Scan</button>
            </div>`;
        }
        main += `</div>`;

        modalBody.innerHTML = `<div class="browse-wrap">${side}${main}</div>`;

        // Wire chrome-level handlers (these elements survive across list re-renders)
        modalBody.querySelectorAll(".browse-shortcut").forEach(b =>
            b.addEventListener("click", () => loadPath(b.dataset.path)));
        modalBody.querySelectorAll(".crumb").forEach(b =>
            b.addEventListener("click", () => loadPath(b.dataset.path)));

        const pathInput = $id("browse-path-input");
        const go = () => { const v = pathInput.value.trim(); if (v) loadPath(v); };
        $id("browse-go").addEventListener("click", go);
        pathInput.addEventListener("keydown", e => {
            e.stopPropagation();
            if (e.key === "Enter") { e.preventDefault(); go(); }
        });

        const filterInput = $id("browse-filter");
        filterInput.addEventListener("input", () => { filterText = filterInput.value; kbIndex = -1; renderList(); });
        filterInput.addEventListener("keydown", e => e.stopPropagation());

        $id("browse-mediaonly").addEventListener("change", e => { mediaOnly = e.target.checked; kbIndex = -1; renderList(); });

        $id("browse-select-visible")?.addEventListener("click", () => {
            for (const item of visibleItems()) {
                if (item.type !== "parent") selectedPaths.add(item.path);
            }
            renderList();
        });
        $id("browse-cancel").addEventListener("click", () => R.closeModal());
        $id("browse-scan")?.addEventListener("click", doScanSelection);
        $id("browse-use")?.addEventListener("click", commitFolderPick);

        // Keyboard navigation — attached once per chrome render (the list element
        // persists across cheap renderList() calls, so wiring it there would
        // stack duplicate handlers).
        $id("browser-list").addEventListener("keydown", e => {
            // Stop browser-list keys from reaching the document-level shortcuts
            // (Delete/Ctrl+A/F2) so they can't act on the panes behind the modal.
            // Escape is intentionally left to bubble so it still closes the modal.
            if (e.key !== "Escape") e.stopPropagation();
            const vis = visibleItems();
            if (e.key === "ArrowDown") { e.preventDefault(); kbIndex = Math.min(kbIndex + 1, vis.length - 1); renderList(); }
            else if (e.key === "ArrowUp") { e.preventDefault(); kbIndex = Math.max(kbIndex - 1, 0); renderList(); }
            else if (e.key === "Backspace") {
                e.preventDefault();
                const parent = vis.find(it => it.type === "parent");
                if (parent) loadPath(parent.path);
            }
            else if ((e.ctrlKey || e.metaKey) && e.key === "a") {
                e.preventDefault();
                for (const it of vis) if (it.type !== "parent") selectedPaths.add(it.path);
                renderList();
            }
            else if (kbIndex >= 0 && kbIndex < vis.length) {
                const it = vis[kbIndex];
                if (e.key === "Enter") {
                    e.preventDefault();
                    if (it.type === "directory" || it.type === "parent") loadPath(it.path);
                    else if (pickFolder) commitFolderPick();   // files aren't the target — use the folder we're in
                    else doScanSelection();
                } else if (e.key === " " && !pickFolder) {
                    e.preventDefault();
                    if (it.type !== "parent") {
                        if (selectedPaths.has(it.path)) selectedPaths.delete(it.path); else selectedPaths.add(it.path);
                        renderList();
                    }
                }
            }
        });

        renderList();
    }

    /* ── Just the list + selection tray (cheap re-render on filter/select) ── */
    function renderList() {
        const items = visibleItems();
        const listEl = $id("browser-list");
        if (!listEl) return;

        if (items.length === 0) {
            listEl.innerHTML = `<div class="browse-empty">Nothing to show here</div>`;
        } else {
            let html = "";
            for (let i = 0; i < items.length; i++) {
                const item = items[i];
                const isParent = item.type === "parent";
                const isDir = item.type === "directory" || isParent;
                const icon = isParent ? "↩️" : isDir ? "📁" : "📄";
                const size = item.size != null ? fmt(item.size) : "";
                const checked = selectedPaths.has(item.path) ? "checked" : "";
                const kb = (i === kbIndex) ? " kb-focus" : "";
                // pickFolder mode: no checkboxes — you navigate to a folder and
                // commit it; files play no part in choosing a destination.
                const checkbox = (isParent || pickFolder) ? "" : `<input type="checkbox" ${checked} data-idx="${i}" aria-label="Select ${esc(item.name)}">`;
                const ariaSel = isParent ? "" : ` role="option" aria-selected="${selectedPaths.has(item.path)}"`;
                html += `<div class="browser-item${isDir ? " browser-dir" : ""}${kb}"${ariaSel} data-path="${esc(item.path)}" data-idx="${i}" data-is-dir="${isDir}" data-is-parent="${isParent}">
                    ${checkbox}
                    <span class="bi-icon">${icon}</span>
                    <span class="bi-name">${esc(item.name)}</span>
                    ${size ? `<span class="bi-size">${size}</span>` : ""}
                </div>`;
            }
            listEl.innerHTML = html;
        }

        // Checkbox toggles
        listEl.querySelectorAll('input[type="checkbox"]').forEach(cb => {
            cb.addEventListener("change", e => {
                e.stopPropagation();
                const item = items[parseInt(cb.dataset.idx)];
                if (cb.checked) selectedPaths.add(item.path); else selectedPaths.delete(item.path);
                updateTray();
            });
        });

        // Row click: directories NAVIGATE (like every file manager); selecting a
        // directory requires an explicit click on its checkbox. The old behavior
        // (click = toggle checkbox) silently selected huge folders while browsing,
        // and "Scan N Selected" then crawled entire NAS trees the user never
        // meant to include. Files still toggle on click.
        listEl.querySelectorAll(".browser-item").forEach(el => {
            el.addEventListener("click", e => {
                if (e.target.tagName === "INPUT") return;
                if (el.dataset.isDir === "true") { loadPath(el.dataset.path); return; }
                if (pickFolder) return;   // files don't select in destination mode
                const cb = el.querySelector('input[type="checkbox"]');
                if (cb) { cb.checked = !cb.checked; cb.dispatchEvent(new Event("change")); }
            });
        });

        setTimeout(() => {
            listEl.focus();
            listEl.querySelector(".kb-focus")?.scrollIntoView({ block: "nearest" });
        }, 0);

        updateTray();
    }

    function updateTray() {
        const tray = $id("browse-tray");
        if (pickFolder) {
            if (tray) tray.innerHTML =
                `<span class="browse-tray-empty">Files here won't be touched — "Use this folder" sets it as the destination.</span>`;
            const useBtn = $id("browse-use");
            if (useBtn) useBtn.textContent = `Use “${Path.basename(currentPath) || currentPath}”`;
            return;
        }
        const scanBtn = $id("browse-scan");
        const n = selectedPaths.size;
        if (tray) {
            tray.innerHTML = n > 0
                ? `<span>${n} selected (across folders)</span> <button class="linklike" id="browse-clearsel">clear</button>`
                : `<span class="browse-tray-empty">Nothing selected — Scan will use the current folder</span>`;
            const clr = $id("browse-clearsel");
            if (clr) clr.addEventListener("click", () => { selectedPaths.clear(); renderList(); });
        }
        if (scanBtn) scanBtn.textContent = n > 0 ? `Scan ${n} Selected` : "Scan Current Folder";
    }

    function commitFolderPick() {
        const dir = currentPath;
        R.closeModal();
        if (typeof opts.onPick === "function" && dir) opts.onPick(dir);
    }

    async function doScanSelection() {
        R.closeModal();
        if (selectedPaths.size > 0) {
            await scanPaths(Array.from(selectedPaths));
        } else {
            elScanPath.value = currentPath;
            doScan();
        }
    }

    modalBody.innerHTML = `<div style="text-align:center;padding:40px;color:var(--txt3)">Loading...</div>`;
    await loadPath(startPath);
}

async function doScan() {
    const path = elScanPath.value.trim();
    if (!path) { elScanPath.focus(); return; }
    return runScan("/api/scan", { path });
}

/* ─── Match ───────────────────────────────────────────────── */
btnMatch.addEventListener("click", () => doMatch());

/* `onlyPaths` (a Set) re-runs just those rows — a change that concerns one
   show has no business re-asking the providers about every other. */
async function doMatch(onlyPaths, show = null, changes = null) {
    if (scannedFiles.length === 0) return;

    const filesToMatch = scannedFiles.filter((file, i) =>
        onlyPaths ? onlyPaths.has(file.path) : selectedSet.has(i));
    if (filesToMatch.length === 0) return;

    const job = beginJob("match");
    if (!job) return;
    const snapshots = captureRows(filesToMatch);
    job.polling = true;

    // /api/match is a single request (kept that way to preserve cross-file
    // grouping + subtitle pairing + conflict detection). Real progress comes
    // from polling GET /api/match-progress once a second — the backend updates
    // a snapshot as it works through each detected group.
    const src = elSource.value.toUpperCase();
    status(`Matching ${filesToMatch.length} file(s) against ${src}…`, undefined, "match");

    try {
        const data = await jobRequest(job, "/api/match", {
            method: "POST",
            body: JSON.stringify({
                files: changes ? filesToMatch.map(f => changes.get(f) || f) : filesToMatch,
                datasource: show?.datasource || elSource.value,
                ...(show && { selected_show_id: show.show_id, selected_show_source: show.datasource,
                              order_rematch: true, fresh: true }),
                template: elTemplate.value,
                    output_dir: elDest?.value.trim() || null,
                // The plan below is the one preview: for the action that is
                // actually chosen, where the match could only assume a move.
                skip_conflicts: true,
            }),
        });
        if (!ownsJob(job)) return;
        job.polling = false;

        // Ambiguous titles no longer abort the match: their files arrive as
        // unmatched rows, every other group's answer is kept, and the
        // questions come in `selections` — asked one at a time below.
        const applied = mergeMatches(data.results, snapshots, false, job.settings);
        // Stage shifted coordinates until the request succeeds, so a failed
        // lookup or intervening edit leaves the original detection intact.
        if (changes) for (const [file, shifted] of changes) {
            if (applied.has(file.path)) Object.assign(file, shifted);
        }
        const editions = (data.release_choices || []).filter(choice =>
            choice.files?.length && choice.files.every(path => applied.has(path)));
        const byPath = new Map(scannedFiles.map((file, i) => [file.path, i]));
        pendingEditions = editions.map(choice => ({
            choice, gen: sessionGen, files: choice.files.map(path => scannedFiles[byPath.get(path)]),
            matches: choice.files.map(path => matchResults[byPath.get(path)]),
        }));
        const selections = (data.selections || (data.needs_selection ? [data] : []))
            .map(selection => ({ ...selection,
                group_files: (selection.group_files || []).filter(path => applied.has(path)) }))
            .filter(selection => selection.group_files.length);

        renderLeft();   // reflect any rows the gate deselected
        renderRight();
        updateFooter();
        const matched = matchResults.filter((r, i) => r?.matched && applied.has(scannedFiles[i].path)).length;

        // Status line: conflicts and/or source errors, both truthful at once.
        const suffix = [];
        if (data.results?.some(row => row.correction_outdated && applied.has(row.original))) {
            suffix.push("Episode choice expired. Rescan and choose the episode again.");
        }
        const cancelledRows = (data.results || [])
            .filter(r => r && r.reason === "Cancelled before matching").length;
        if (cancelledRows) suffix.push(`cancelled — ${cancelledRows} file(s) not looked up`);
        if (selections.length) {
            // Questions first: conflicts are re-checked after the answers, and
            // again before any Rename.
            suffix.push(`${selections.length} title(s) need a choice`);
            statusDone(`Matched ${matched} of ${filesToMatch.length} file(s) — ${suffix.join(" · ")}`);
            queueSelections(selections);
            return;
        }

        // The match's own list is judged as a move would see it; the plan is
        // judged for the action actually chosen (a RENAME lands in place).
        let conflicts = data.conflicts || [];
        try {
            const plan = await refreshPlan();
            if (plan.revision !== reviewRevision()) throw new StaleReview();
            conflicts = plan.conflicts;
        } catch (err) {
            conflicts = [];
            suffix.push(err instanceof StaleReview
                ? `could not re-check conflicts: ${err.message}`
                : `the plan could not be checked (${err.message}) — Rename is unavailable until it can`);
        }
        if (!ownsJob(job)) return;
        if (conflicts.length > 0) {
            showConflictsDialog(conflicts);
            suffix.push(`${conflicts.length} conflict(s) found`);
        }
        const srcErrs = Object.entries(data.source_errors || {});
        if (srcErrs.length) {
            suffix.push(srcErrs.map(([s, e]) => `${s.toUpperCase()} error: ${e}`).join("; "));
            // A 401 means the key is invalid/revoked — resurface the key banner
            // at the exact moment it matters.
            const denied = srcErrs.filter(([, e]) => e.includes("401")).map(([name]) => name);
            if (denied.length) {
                $id("key-message").textContent = "Check credentials for " + denied.join(", ") + ".";
                keyBanner.classList.remove("hidden");
            }
        }
        if (editions.length) {
            suffix.push(`${editions.length} album(s) have several editions that fit — choose the release`);
        }
        statusDone(`Matched ${matched} of ${filesToMatch.length} file(s)${suffix.length ? " — " + suffix.join(" · ") : ""}`);

    } catch (err) {
        if (ownsJob(job)) statusDone("Match failed: " + err.message);
    } finally {
        job.polling = false;
        finishJob(job);
    }
    offerEditionChoice();
}

/* An album whose tracks fit several editions is ONE question, asked once:
   the Choose-release dialog opens for it after the match, unless another
   dialog is already up. Its tracks were still matched one by one meanwhile,
   so closing the dialog loses nothing. */
let pendingEditions = [];
let releaseQuestion = null;

function offerEditionChoice() {
    if (activeJob || dialogIsOpen() || pendingSelections.length) return;
    while (pendingEditions.length) {
        const { choice, gen, files, matches } = pendingEditions.shift();
        if (gen !== sessionGen || !files.every((file, k) => {
            const i = scannedFiles.indexOf(file);
            return i >= 0 && matchResults[i] === matches[k];
        })) continue;
        return R.chooseRelease(scannedFiles.indexOf(files[0]), choice);
    }
}

function sameReleasePaths(paths, expected) {
    return paths.length === expected.size && new Set(paths).size === expected.size
        && paths.every(path => expected.has(path));
}

/* ─── Rename ──────────────────────────────────────────────── */
btnRename.addEventListener("click", doRename);

/* The two figures a video score is the lower of (matcher.cascade_breakdown).
   Without them the table below reads as a weighted average, and an exact
   S01E01 on the wrong show looked like strong evidence for it. */
function scoreBasisHtml(m) {
    const basis = m.score_basis;
    if (!basis) return "";
    const pct = v => `${Math.round(v * 100)}%`;
    const hasPosition = (m.score_detail || []).some(c => c.group === "position");
    let html = `<div style="margin-top:4px;color:var(--txt3);font-size:11px">Title identity ${pct(basis.identity)}`;
    if (hasPosition) {
        html += ` · all evidence ${pct(basis.evidence)} — the score is the lower of the two, ` +
            `because a season/episode number confirms an episode within a show, not which show it is`;
    }
    html += `</div>`;
    const shownTitle = m.metadata?.show || m.metadata?.title;
    if (basis.compared_name && basis.compared_name !== shownTitle) {
        html += `<div style="margin-top:2px;color:var(--txt3);font-size:11px">Compared with the original title: ${esc(basis.compared_name)}</div>`;
    }
    return html;
}

/* What a remap moves between two rows: the title a file was matched to, and
   nothing about the file itself. This used to be the WHOLE match object —
   `original` and `new_path` included — so after a drag the row the user
   selected renamed the OTHER file, under the other file's extension, and the
   "remap" had in fact changed no operation at all, only which row displayed
   it. Each row's plan is rebuilt by /api/plan from that row's own file. */
const MATCH_IDENTITY_FIELDS = [
    "matched", "metadata", "score", "score_detail", "score_basis", "pinned", "reason",
    "needs_selection", "candidates", "naming", "decision", "reason_codes",
];

function remappable(m) {
    // Hand-named rows carry a literal name, not a title; music re-binds the
    // album from information a stored match does not keep. Both are refused
    // rather than approximated.
    if (!m || !m.matched) return true;
    if (m.manual || !m.metadata) return false;
    return !(m.metadata.artist || m.metadata.album);
}

function mediaKind(m) {
    if (!m || !m.matched || !m.metadata) return null;
    return m.metadata.show ? "series" : "movie";
}

function settleSwappedRow(idx) {
    const m = matchResults[idx];
    delete m.imported_path;
    m.original = scannedFiles[idx].path;
    if (!m.matched) {
        // Became unmatched by the swap: no plan, and say why in its own words
        // rather than inheriting the other file's failure reason.
        Object.assign(m, { new_path: null, new_name: null, preview: null,
                           reason: "Unmatched after a remap — run Match for this file" });
    }
}

async function remapRows(fromIdx, toIdx) {
    if (activeJob?.kind === "rename") return;
    if (!scannedFiles[fromIdx] || !scannedFiles[toIdx]) return;
    const a = matchResults[fromIdx];
    const b = matchResults[toIdx];
    if (!a && !b) return;
    if (!remappable(a) || !remappable(b)) {
        status("Hand-named and music rows can't be remapped — rename the row or run Match again.");
        hideStatusLater(3500);
        return;
    }
    const kindA = mediaKind(a), kindB = mediaKind(b);
    if (kindA && kindB && kindA !== kindB) {
        status("A film's match can't be given to an episode, or the reverse.");
        hideStatusLater(3500);
        return;
    }

    const gen = sessionGen;
    const files = [scannedFiles[fromIdx], scannedFiles[toIdx]];
    // Snapshot both rows so a failed replan can put everything back.
    const before = [structuredClone(a ?? null), structuredClone(b ?? null)];
    const left = a ? structuredClone(a) : { matched: false, metadata: null };
    const right = b ? structuredClone(b) : { matched: false, metadata: null };
    const nextA = { ...left }, nextB = { ...right };
    for (const field of MATCH_IDENTITY_FIELDS) {
        nextA[field] = right[field];
        nextB[field] = left[field];
    }
    // Consent to replace an existing file was given for the OLD destination;
    // it does not carry over to a different file or a different target.
    nextA.replace_existing = false;
    nextB.replace_existing = false;
    // So was an approval: it was given to a suggestion for a different file.
    nextA.approved = false;
    nextB.approved = false;
    matchResults[fromIdx] = nextA;
    matchResults[toIdx] = nextB;

    settleSwappedRow(fromIdx);
    settleSwappedRow(toIdx);
    try {
        // One plan for everything, so the remapped rows get their own paths
        // and the rest are re-checked against them in the same pass.
        await refreshPlan();
        if (gen !== sessionGen) return;
        status(`Remapped file ${fromIdx + 1} ⇄ ${toIdx + 1} — each keeps its own file`);
    } catch (err) {
        if (gen !== sessionGen || err instanceof StaleReview) return;
        for (const [k, file] of files.entries()) {
            const i = scannedFiles.indexOf(file);
            if (i >= 0 && matchResults[i] === [nextA, nextB][k]) matchResults[i] = before[k];
        }
        status(`Remap refused: ${err.message}`);
        renderRight();
        updateFooter();
    }
    hideStatusLater(3000);
}

async function doRename() {
    const job = beginJob("rename");
    if (!job) return;
    clearTimeout(_planTimer);
    try {
        // Never submit a plan rendered for settings that are no longer on screen:
        // the template, Destination or action may have changed since the paths
        // were drawn, by any route.
        let plan;
        try {
            plan = await refreshPlan();
            if (!ownsJob(job)) return;
            if (plan.revision !== reviewRevision()) throw new StaleReview();
        } catch (err) {
            if (!ownsJob(job)) return;
            status(`Rename stopped: could not check the plan (${err.message})`);
            hideStatusLater(4000);
            return;
        }
        if (plan.conflicts.length) {
            showConflictsDialog(plan.conflicts);
            status(`Resolve ${plan.conflicts.length} conflict(s) before renaming`);
            hideStatusLater(3000);
            return;
        }

        const ops = [];
        const mismatched = [];
        const unplanned = [];
        const heldForReview = [];
        for (let i = 0; i < scannedFiles.length; i++) {
            if (!selectedSet.has(i)) continue;
            const m = matchResults[i];
            if (!m || !m.matched) continue;
            // The last gate before the worker, whatever selected the row.
            if (!mayRename(m)) {
                heldForReview.push(scannedFiles[i].filename);
                continue;
            }
            if (m.stale || m.plan_error || !m.new_path) {
                unplanned.push(scannedFiles[i].filename);
                continue;
            }
            // The source is the file the LEFT pane shows for this row. A plan
            // whose `original` is some other file is a plan for a different row,
            // however it got here — it is skipped and reported, never executed.
            const source = scannedFiles[i].path;
            if (m.original !== source) {
                mismatched.push(scannedFiles[i].filename);
                continue;
            }
            ops.push({
                original: source, new_path: m.new_path,
                // Only read server-side when write_sidecars is on; harmless otherwise.
                metadata: m.metadata, is_subtitle: !!m.is_subtitle,
                // The name is the match's own: not typed by hand, and not a
                // row from an imported plan. Only then may the server
                // remember what this file was confirmed as.
                confirmed_match: !m.manual && !(m.reason_codes || []).includes("imported_plan"),
                // Recorded in history so the log can say WHY this file was renamed,
                // and be re-applied later without asking a provider again.
                confidence: m.score, datasource: m.metadata && m.metadata.datasource,
                // The template that produced THESE paths, not whatever is in the
                // box now — History has to explain the name the file got.
                template: m.naming?.template || plan.template,
                // What the name was rendered FROM. History rebuilt a re-apply
                // from the match metadata, which never held the file's quality
                // tags, its release group, an episode range or the album
                // actually chosen — so re-applying a template dropped them.
                naming: m.naming,
                // Set by the conflicts dialog: rename over the existing file,
                // parking it rather than deleting it.
                ...replacementFields(m),
            });
        }
        const notes = [];
        if (heldForReview.length) {
            notes.push(`left ${heldForReview.length} suggestion(s) for review `
                       + `(${heldForReview.slice(0, 2).join(", ")}${heldForReview.length > 2 ? "…" : ""})`);
        }
        if (mismatched.length) {
            notes.push(`skipped ${mismatched.length} row(s) whose plan belongs to another file `
                       + `(${mismatched.slice(0, 2).join(", ")}${mismatched.length > 2 ? "…" : ""})`);
        }
        if (unplanned.length) {
            notes.push(`skipped ${unplanned.length} row(s) that need Match again `
                       + `(${unplanned.slice(0, 2).join(", ")}${unplanned.length > 2 ? "…" : ""})`);
        }
        const skippedNote = notes.length ? " — " + notes.join("; ") : "";
        if (ops.length === 0) {
            if (skippedNote) {
                status("Nothing renamed" + skippedNote);
                hideStatusLater(4000);
            }
            return;
        }

        const action = elAction.value;
        const submittedPaths = new Set(ops.map(op => op.original));
        const submitted = captureRows(scannedFiles.filter(f => submittedPaths.has(f.path)));
        job.polling = true;
        status(`Renaming ${ops.length} file(s) (${action})…`, undefined, "rename");
        clearReplacementReviews();

        try {
            const data = await jobRequest(job, "/api/rename", {
                method: "POST",
                body: JSON.stringify({
                    operations: ops, action,
                    write_sidecars: !!(elWriteSidecars && elWriteSidecars.checked),
                }),
            });
            if (!ownsJob(job)) return;
            job.polling = false;
            showRenameResults(data);
            const partialNote = data.partial ? `, ${data.partial} incomplete` : "";
            statusDone(`${data.success} succeeded, ${data.failed} failed${partialNote}${skippedNote}`);
        
            if (action !== "test") {
                const results = new Map(data.results.map(r => [r.original, r]));
                const keptFiles = [], keptMatches = [], keptSelected = new Set();
                const focusedFile = scannedFiles[focusedIdx];
                for (let i = 0; i < scannedFiles.length; i++) {
                    const f = scannedFiles[i], m = matchResults[i];
                    const result = submitted.get(f.path)?.file === f ? results.get(f.path) : null;
                    // Partial successes already moved their source too: retrying the
                    // old path is unsafe. Their recovery detail stays in Results/History.
                    // A complete staged file requires inspection, not an automatic retry.
                    if (result?.success || result?.retained_path) continue;
                    if (result && m) m.execution_error = result.error || "Not completed — review and retry.";
                    if (selectedSet.has(i)) keptSelected.add(keptFiles.length);
                    keptFiles.push(f); keptMatches.push(m);
                }
                resetRemap();
                scannedFiles = keptFiles;
                matchResults = keptMatches;
                selectedSet = keptSelected;
                const focus = scannedFiles.indexOf(focusedFile);
                focusedIdx = focus < 0 ? null : focus;
                renderLeft(); renderRight();
                updateTemplatePreview();
            }
        } catch (err) {
            if (ownsJob(job)) statusDone("Rename failed: " + err.message);
        }
    } finally {
        job.polling = false;
        finishJob(job);
    }
}

function showRenameResults(data) {
    modalTitle.textContent = `Rename Results — ${data.action}`;
    const partialCount = data.partial || 0;
    let html = `<p style="margin-bottom:10px;color:var(--txt2)">
        ${data.success} succeeded, ${data.failed} failed${partialCount ? `, ${partialCount} incomplete` : ""} of ${data.total}</p>`;
    // Undo at the point of regret: revert the whole batch right from the
    // results. Only when something actually changed on disk — dry runs and
    // all-failed batches get no button. R.undoBatch owns the confirm dialog,
    // the API call, and the History follow-up.
    // An incomplete outcome moved its file too, so it is just as undoable.
    const changed = data.success + partialCount;
    if (data.batch_id && changed > 0 && data.action !== "test") {
        html += `<button class="glass-btn" id="res-undo-all"
                style="margin-bottom:10px;padding:4px 12px;font-size:11px">Undo all (${changed})</button>`;
    }
    // Per-row action: verify where the file landed with one click. Desktop
    // reveals it via the existing shell:showItem IPC; Docker/browser falls
    // back to Copy path — the same graceful degradation the context menu uses.
    const okLabel = canShowInFolder ? "Show in folder" : "Copy path";
    data.results.forEach((r, i) => {
        if (r.success && r.partial) {
            // The file is where it should be, so Show in folder still applies;
            // what is missing, and how to finish it, is the row's own text.
            html += `<div class="res-row">
                <span class="res-icon" style="color:var(--amber)">!</span>
                <span class="res-text">${esc(r.destination)}</span>
                <button class="glass-btn res-act" data-i="${i}"
                        style="margin-left:auto;flex-shrink:0;padding:3px 10px;font-size:10px">${okLabel}</button>
            </div>
            <div class="res-err" style="color:var(--amber)">${esc(r.partial)}</div>`;
        } else if (r.success) {
            html += `<div class="res-row">
                <span class="res-icon ok">✓</span>
                <span class="res-text">${esc(r.destination)}</span>
                <button class="glass-btn res-act" data-i="${i}"
                        style="margin-left:auto;flex-shrink:0;padding:3px 10px;font-size:10px">${okLabel}</button>
            </div>`;
        } else {
            html += `<div class="res-row">
                <span class="res-icon fail">✗</span>
                <span class="res-text">${esc(r.original)}</span>
                <button class="glass-btn res-act" data-i="${i}"
                        style="margin-left:auto;flex-shrink:0;padding:3px 10px;font-size:10px">${r.retained_path ? "Copy recovery path" : "Copy error"}</button>
            </div>
            <div class="res-err">${esc(r.error)}</div>`;
        }
    });
    // Sidecars are best-effort by design (a failed poster fetch must never
    // mark a moved file as failed), so their failures get their own block
    // instead of being folded into the per-file rows.
    if (data.sidecar_errors && data.sidecar_errors.length) {
        html += `<p style="margin-top:12px;color:var(--txt2)">Sidecar files:
            ${data.sidecar_errors.length} could not be written</p>`;
        data.sidecar_errors.forEach(e => { html += `<div class="res-err">${esc(e)}</div>`; });
    }
    modalBody.innerHTML = html;
    $id("res-undo-all")?.addEventListener("click", () => R.undoBatch(data.batch_id));
    // Real listeners over data.results — not inline onclick with a quoted
    // path, which would break (and be attribute-injectable) for filenames
    // containing quotes/apostrophes ("Ocean's Eleven").
    modalBody.querySelectorAll(".res-act").forEach(btn => {
        btn.addEventListener("click", (e) => {
            const r = data.results[Number(btn.dataset.i)];
            if (!r) return;
            if (!r.success) {
                R.copyPath(r.retained_path || r.error || "unknown error", e);
            } else if (canShowInFolder) {
                R.showInFolderPath(r.destination);
            } else {
                R.copyPath(r.destination, e);
            }
        });
    });
    openModal();
}

/* ─── Software update: banner, Settings card, restart prompt ──
   One state machine feeds three surfaces:
     - a dismissible banner in the main window (announces a release once),
     - the "Software update" card in Settings (idle → downloading → ready →
       installing → done, plus manual-fallback and error states),
     - a themed in-app restart prompt (replaces the native OS dialog, whose
       "Restart now" read like a system reboot).
   The underlying trust model is untouched: the renderer passes no arguments
   to download/install/restart — the main process owns what happens. */
let updInfo = null;       // last /api/version payload
let updPhase = "idle";    // idle | downloading | ready | manual | installing | error
let updResult = null;     // downloadUpdate() result ({name, pkgType, …})
let updError = "";
let updNote = "";         // transient note (e.g. cancelled authorization)
let updCheck = "unknown", updRequest = 0;
let restartPending = null;
let updateUnavailable = "";

async function readVersion(force = false) {
    const request = ++updRequest;
    updCheck = "checking";
    renderUpdateCard();
    try {
        const v = await api(force ? "/api/version?force=1" : "/api/version");
        let unavailable = "";
        if (updCanAutoDl() && v.update?.latest) {
            const assets = v.update.assets || [];
            if (!assets.length) {
                unavailable = v.update.unverified_assets
                    ? "No verifiable package was published with a size and checksum."
                    : "No packages were published for this release.";
            } else if (window.electronAPI.supportsUpdate &&
                       !await window.electronAPI.supportsUpdate(assets.map(asset => asset.name))) {
                unavailable = "No verifiable package fits this platform.";
            }
        }
        if (request !== updRequest) return;
        updateUnavailable = unavailable;
        updInfo = v;
        updCheck = v.check_disabled || v.check_state === "disabled" ? "disabled"
            : v.check_failed || v.check_state === "failed" ? "failed"
            : v.update?.latest ? "newer" : v.version && v.check_state === "current" ? "current" : "unknown";
        return v;
    } catch {
        if (request === updRequest) updCheck = "failed";
    } finally {
        if (request === updRequest) renderUpdateCard();
    }
}

function updCanAutoDl() {
    return isElectron && window.electronAPI && typeof window.electronAPI.downloadUpdate === "function";
}
function updCanInstall() {
    return isElectron && window.electronAPI && typeof window.electronAPI.installUpdate === "function";
}

function renderUpdateCard() {
    const slot = $id("update-card-slot");
    if (!slot) return;                    // Settings not open — state persists for next open
    if (restartPending) {
        slot.innerHTML = `<div class="update-card highlight">
            <h4>Update v${esc(restartPending.latest)} installed</h4>
            <button class="glass-btn btn-scan" id="btn-upd-restart">Restart CineSort</button></div>`;
        $id("btn-upd-restart").onclick = e => attemptRestart(e.target);
        return;
    }
    const v = updInfo;
    const upd = v?.update;
    const relUrl = safeUrl(upd && upd.url) || RELEASES_URL;
    if (updCheck !== "newer" || !upd?.latest) {
        const labels = { unknown: "Update status unknown", checking: "Checking…",
            disabled: "Update checks disabled (CINESORT_UPDATE_CHECK=0)",
            failed: "Update check failed. Check your connection and try again.",
            current: "✓ Up to date" };
        slot.innerHTML = `<div class="update-card"><div class="update-row">
            <span class="update-chip ${updCheck === "current" ? "ok" : ""}">${labels[updCheck]}</span>
            ${v?.version ? `<span>CineSort v${esc(v.version)}</span>` : ""}
            ${updCheck === "current" ? '<span class="up-tiny">automatic check once per day</span>' : ""}
            <button class="glass-btn" id="btn-upd-check" ${["checking", "disabled"].includes(updCheck) ? "disabled" : ""}>Check for updates</button>
            <a class="up-tiny" data-on-click="openHelp event releases" href="${esc(relUrl)}" target="_blank" rel="noopener noreferrer">Releases on GitHub</a>
            </div></div>`;
        $id("btn-upd-check")?.addEventListener("click", updCheckNow);
        return;
    }

    const latest = esc(upd.latest);
    const whatsNew = `<a data-on-click="openHelp event releases" href="${esc(relUrl)}" target="_blank" rel="noopener noreferrer">What's new</a>`;

    if (updateUnavailable) {
        slot.innerHTML = `<div class="update-card highlight">
            <h4>CineSort v${latest} is available</h4>
            <p>${esc(updateUnavailable)}</p>
            <a data-on-click="openHelp event releases" href="${esc(relUrl)}" target="_blank" rel="noopener noreferrer">Open release page for manual installation</a></div>`;
        return;
    }

    // Docker / plain browser: same card, pull command instead of buttons.
    if (!updCanAutoDl()) {
        slot.innerHTML = `
            <div class="update-card highlight">
                <h4><span class="update-chip new">New</span> CineSort v${latest} is available</h4>
                <div class="up-muted">You're on v${esc(v.version)} · ${whatsNew}</div>
                ${isElectron ? "" : `<div class="up-tiny" style="margin-top:6px">Update with: <code>docker compose pull &amp;&amp; docker compose up -d</code></div>`}
            </div>`;
        return;
    }

    let html = "";
    if (updPhase === "downloading") {
        html = `
            <div class="update-card highlight">
                <h4>Downloading CineSort v${latest}…</h4>
                <div class="update-bar"><i id="upd-bar-fill"></i></div>
                <div class="update-row">
                    <span class="up-muted" id="upd-bytes" style="flex:1;margin-top:0">Starting download… · from github.com</span>
                    <span class="up-muted" id="upd-pct" style="margin-top:0">0%</span>
                </div>
            </div>`;
    } else if (updPhase === "ready") {
        const appimage = updResult && updResult.pkgType === "appimage";
        html = `
            <div class="update-card highlight">
                <div class="update-row">
                    <div style="flex:1;min-width:0">
                        <h4><span style="color:var(--green)">✓</span> Downloaded and verified</h4>
                        <div class="up-muted">sha256 checksum matches the GitHub release · <span class="mono">${esc(updResult && updResult.name || "")}</span></div>
                        <div class="up-tiny">${appimage
                            ? "Replaced in place — no password needed."
                            : "Your system will ask for your password — the package manager does the actual install."}</div>
                        ${updNote ? `<div class="up-tiny" style="color:var(--amber)">${esc(updNote)}</div>` : ""}
                    </div>
                    <button class="glass-btn btn-scan" id="btn-upd-install" style="flex-shrink:0">Install update</button>
                </div>
            </div>`;
    } else if (updPhase === "installing") {
        html = `
            <div class="update-card highlight">
                <h4>Installing v${latest}…</h4>
                <div class="update-bar indet"><i></i></div>
                <div class="up-muted">Waiting for your authorization, then the package manager installs the update. Nothing runs as root inside CineSort.</div>
            </div>`;
    } else if (updPhase === "manual") {
        const r = updResult || {};
        const staged = r.file || r.name || "";
        const hint = r.pkgType === "deb" ? `sudo apt install ${esc(staged)}`
                   : r.pkgType === "rpm" ? `sudo dnf install ${esc(staged)}`
                   : `chmod +x ${esc(staged)} && ${esc(staged)}`;
        html = `
            <div class="update-card">
                <h4><span style="color:var(--green)">✓</span> Downloaded and verified</h4>
                <div class="up-muted">Staged <span class="mono">${esc(r.name || "")}</span> (opened in your file manager).</div>
                <div class="up-tiny">Install it with: <code>${hint}</code></div>
            </div>`;
    } else if (updPhase === "error") {
        html = `
            <div class="update-card error">
                <div class="update-row">
                    <div style="flex:1;min-width:0">
                        <h4><span style="color:var(--red)">✕</span> Update didn't finish</h4>
                        <div class="up-muted">${esc(updError || "unknown error")}</div>
                        ${updResult && updResult.file ? `<div class="up-tiny">The verified package is still at <span class="mono">${esc(updResult.file)}</span> if you prefer to install it yourself.</div>` : ""}
                    </div>
                    <button class="glass-btn" id="btn-upd-retry" style="flex-shrink:0">Try again</button>
                </div>
            </div>`;
    } else {
        // idle — update available.
        html = `
            <div class="update-card highlight">
                <div class="update-row">
                    <div style="flex:1;min-width:0">
                        <h4><span class="update-chip new">New</span> CineSort v${latest} is available</h4>
                        <div class="up-muted">You're on v${esc(v.version)} · ${whatsNew} · verified download from GitHub</div>
                    </div>
                    <button class="glass-btn btn-scan" id="btn-upd-download" style="flex-shrink:0">Download update</button>
                </div>
            </div>`;
    }
    slot.innerHTML = html;
    $id("btn-upd-download")?.addEventListener("click", updDownload);
    $id("btn-upd-retry")?.addEventListener("click", updDownload);
    $id("btn-upd-install")?.addEventListener("click", updInstall);
}

/* The restart can fail — a replaced AppImage that will not launch. The main
   process puts the previous executable back and keeps running, so the only
   wrong thing to do here is leave a dead disabled button behind. */
async function attemptRestart(button) {
    if (!window.electronAPI || !window.electronAPI.restartApp) return;
    if (button) { button.disabled = true; button.textContent = "Starting…"; }
    let result;
    try { result = await window.electronAPI.restartApp(); }
    catch (err) { result = { ok: false, error: err.message }; }
    // ok means the app is quitting; anything else means it is not.
    if (result && result.ok === false) {
        if (button) { button.disabled = false; button.textContent = "Try again"; }
        if (result.state === "restart-failed" || result.state === "none") {
            restartPending = null;
            $id("restart-overlay")?.classList.add("hidden");
            updPhase = "error";
            updError = result.error;
            renderUpdateCard();
        }
        statusDone(result.error || "The restart did not happen.");
    }
}

async function updCheckNow() {
    await readVersion(true);
}

async function updDownload() {
    updPhase = "downloading"; updError = ""; updNote = "";
    renderUpdateCard();
    window.electronAPI.onUpdateProgress(p => {
        // {pct, transferred, total} from current mains; bare number from older.
        const pct = typeof p === "number" ? p : (p && p.pct) || 0;
        const fill = $id("upd-bar-fill");
        if (fill) fill.style.width = pct + "%";
        const lab = $id("upd-pct");
        if (lab) lab.textContent = pct + "%";
        const bytes = $id("upd-bytes");
        if (bytes && p && typeof p === "object" && p.total) {
            bytes.textContent = `${fmt(p.transferred)} of ${fmt(p.total)} · from github.com`;
        }
    });
    const r = await window.electronAPI.downloadUpdate();
    updResult = r;
    if (r && r.ok && r.canInstall && updCanInstall()) updPhase = "ready";
    else if (r && r.ok) updPhase = "manual";       // no pkexec / older main
    else if (r?.state === "unavailable") {
        updPhase = "idle";
        updateUnavailable = r.error || "No package fits this platform.";
    }
    else { updPhase = "error"; updError = "Download failed: " + ((r && r.error) || "unknown error"); }
    renderUpdateCard();
}

async function updInstall() {
    updPhase = "installing"; updNote = "";
    renderUpdateCard();
    const r = await window.electronAPI.installUpdate();
    if (r && r.ok) {
        rememberRestart({ latest: r.latest || updInfo?.update?.latest });
    } else if (r && r.cancelled) {
        updPhase = "ready";
        updNote = "Authorization was cancelled — nothing was changed.";
    } else {
        updPhase = "error";
        updError = "Install failed: " + ((r && r.error) || "unknown error");
    }
    renderUpdateCard();
}

/* Update banner: one quiet row at the top of the main window, shown once
   per release. Dismiss is remembered per-version — never nags again until
   the NEXT release. */
(async function checkUpdateOnStartup() {
    try {
        const v = await readVersion();
        if (restartPending || updCheck !== "newer" || !v?.version) return;
        const latest = v.update && v.update.latest;
        if (!latest) return;
        if (localStorage.getItem("cinesort.dismissedUpdate") === latest) return;
        $id("update-banner-title").textContent = `CineSort v${latest} is available`;
        $id("update-banner-sub").textContent = updCanAutoDl() && !updateUnavailable
            ? "verified download · installs without a terminal"
            : (isElectron ? "download from GitHub releases" : "one docker pull away");
        $id("update-banner").classList.remove("hidden");
    } catch { /* offline — no banner */ }
})();
$id("update-banner-view").addEventListener("click", () => {
    $id("update-banner").classList.add("hidden");
    showSettings("update");
});
$id("update-banner-dismiss").addEventListener("click", () => {
    const latest = updInfo && updInfo.update && updInfo.update.latest;
    if (latest) localStorage.setItem("cinesort.dismissedUpdate", latest);
    $id("update-banner").classList.add("hidden");
});

/* In-app restart prompt — replaces the native dialog. Shown when the main
   process reports an installed update awaiting a restart (deb/rpm upgrade
   detected on disk, or a replaced AppImage). Asked once; "Restart later"
   is respected — the Settings card keeps the persistent affordance. */
function showRestartModal(info) {
    let overlay = $id("restart-overlay");
    if (!overlay) {
        overlay = document.createElement("div");
        overlay.id = "restart-overlay";
        overlay.className = "confirm-overlay hidden";
        document.body.appendChild(overlay);
    }
    const spawnMode = info && info.mode === "spawn";
    const latest = esc((info && info.latest) || "");
    const running = esc((info && info.running) || "");
    overlay.innerHTML = `
        <div class="glass-panel confirm-box restart-box">
            <div class="restart-head">
                <img src="/CineSort.png" class="restart-logo" alt="">
                <div>
                    <div class="restart-title">${spawnMode ? "Ready to switch" : "Update installed"}</div>
                    <div class="restart-sub">CineSort v${latest}${spawnMode ? " · AppImage replaced in place" : ""}</div>
                </div>
            </div>
            <div class="restart-body">${spawnMode
                ? `CineSort will check that v${latest} opens before closing this window.`
                : `v${latest} is ready to go — this window is still running v${running}.`}</div>
            <div class="restart-fine">Restarting only reopens CineSort. Your files, history and settings are untouched.</div>
            <div class="restart-actions">
                <button class="glass-btn" id="restart-later">Restart later</button>
                <button class="glass-btn btn-scan" id="restart-now">${spawnMode ? `Start CineSort v${latest}` : "Restart CineSort"}</button>
            </div>
        </div>`;
    overlay.classList.remove("hidden");
    $id("restart-later").addEventListener("click", () => overlay.classList.add("hidden"));
    $id("restart-now").addEventListener("click", async () => {
        await attemptRestart($id("restart-now"));
    });
    overlay.addEventListener("click", e => { if (e.target === overlay) overlay.classList.add("hidden"); });
}
function rememberRestart(info) {
    if (!info?.latest) return;
    restartPending = info;
    $id("update-banner").classList.add("hidden");
    renderUpdateCard();
}

if (isElectron) {
    window.electronAPI.onUpdateRestartPending?.(info => {
        rememberRestart(info);
        showRestartModal(info);
    });
    window.electronAPI.pendingRestart?.().then(info => {
        if (!restartPending) rememberRestart(info);
    }).catch(() => {});
}

/* ─── Settings ────────────────────────────────────────────── */
const btnSettings = $id("btn-settings");
btnSettings.addEventListener("click", () => showSettings());

/* ─── Watch folders card (Settings) ────────────────────────────
   Folders/templates/destinations are USER strings — every element is built
   with createElement + textContent/value, never innerHTML (the F38 rule). */
/* Token reference for the Settings card. Fixed literals (never user data),
   same descriptions the palette tooltips carried — plus the music tokens the
   one-line palette never had room to show. */
/* The token reference comes from GET /api/tokens — the same table
   apply_template validates against, so the palette can never list a token the
   formatter does not know or miss one it does. Fetched once per session. */
let tokenReference = null;

async function loadTokenReference() {
    if (tokenReference) return tokenReference;
    try { tokenReference = await api("/api/tokens"); }
    catch { tokenReference = []; }   // backend unreachable — grid simply empty
    return tokenReference;
}

const TOKEN_GROUPS = [
    ["all", "Every match"],
    ["series", "TV series"],
    ["video", "Video files"],
    ["movie", "Movies"],
    ["music", "Music"],
];

/* An environment variable wins over keys.env on every restart, so a Settings
   edit to such a knob would silently not survive one. Say so rather than
   pretending the field is authoritative. */
/* Values the config file holds that the backend refused at startup. The
   default is in force instead, which is invisible from the card unless it
   says so — and a hand-edited keys.env is exactly where an inverted pair of
   thresholds comes from. Never contains the rejected value: that file holds
   API keys. */
function configProblemsNote(current) {
    const problems = current.config_problems || [];
    if (!problems.length) return "";
    return `<p class="settings-hint" style="color:var(--amber)">`
        + problems.map(p => esc(p)).join("<br>") + `</p>`;
}

function envManagedTuningNote(current) {
    const managed = current.tuning_managed_in_env || {};
    const labels = {
        low_confidence: "weak-match warning", review_confidence: "auto-rename threshold",
        watch_interval: "watch interval", cache_ttl: "metadata cache",
    };
    const names = Object.keys(labels).filter(k => managed[k]).map(k => labels[k]);
    if (!names.length) return "";
    return `<p class="settings-hint" style="color:var(--amber,#d98e00)">
        Set in this deployment's environment: ${esc(names.join(", "))}.
        Changes here are saved but the environment value wins now and on restart.</p>`;
}

/* Token palette, grouped by where each token has a value. Descriptions come
   from the backend, so they are placed with textContent — never markup. */
async function renderTokensGrid() {
    const grid = $id("tokens-grid");
    if (!grid) return;
    const tokens = await loadTokenReference();
    if ($id("tokens-grid") !== grid) return;   // modal changed meanwhile

    grid.textContent = "";
    TOKEN_GROUPS.forEach(([kind, label]) => {
        const inGroup = tokens.filter(t => t.kind === kind);
        if (!inGroup.length) return;
        const heading = document.createElement("div");
        heading.className = "tok-sub";
        heading.textContent = label;
        grid.appendChild(heading);
        inGroup.forEach(t => {
            const item = document.createElement("div");
            item.className = "tok-item";
            const button = document.createElement("button");
            button.className = "token-btn";
            button.dataset.tok = t.name;
            button.textContent = t.name;
            const description = document.createElement("span");
            description.textContent = t.description;
            item.append(button, description);
            grid.appendChild(item);
        });
    });
}

/* Remembered matches (F2). Show/film names are user-influenced strings that
   arrive from providers, so every one is placed with textContent — never
   innerHTML — exactly like the watch card below. */
async function renderAliasesCard() {
    const slot = $id("aliases-card-slot");
    if (!slot) return;
    let data;
    try { data = await api("/api/aliases"); }
    catch { return; }   // backend unreachable — card simply absent
    if ($id("aliases-card-slot") !== slot) return;   // modal changed meanwhile

    const mk = (tag, props = {}, style = "") => {
        const el = document.createElement(tag);
        Object.assign(el, props);
        if (style) el.style.cssText = style;
        return el;
    };

    slot.textContent = "";
    const card = mk("div", { className: "settings-row" });
    card.appendChild(mk("div", { className: "settings-label", textContent: "Remembered matches" }));
    card.appendChild(mk("p", { className: "settings-hint", textContent:
        "Shows and films you picked by hand. Matching uses them automatically, " +
        "so watch folders keep organizing new episodes without asking again." }));

    const aliases = data.aliases || [];
    if (!aliases.length) {
        card.appendChild(mk("p", { className: "settings-hint", textContent:
            "Nothing remembered yet — picks made in the match dialog or Search metadata appear here." }));
        slot.appendChild(card);
        return;
    }

    const rows = mk("div", {}, "display:flex;flex-direction:column;gap:6px");
    aliases.slice().reverse().forEach(a => {
        const row = mk("div", {}, "display:flex;gap:8px;align-items:center;padding:6px 8px;" +
            "background:var(--surface-2);border:1px solid var(--border);border-radius:6px");
        const title = a.year ? `${a.name} (${a.year})` : a.name;
        row.appendChild(mk("span", { textContent: title }, "flex:1;min-width:0;font-size:11px;overflow:hidden;text-overflow:ellipsis"));
        row.appendChild(mk("span", { textContent: `${a.media} · ${a.datasource}` },
            "font-size:10px;color:var(--txt3);flex-shrink:0"));
        const forget = mk("button", { className: "glass-btn", textContent: "Forget" },
            "font-size:10px;padding:3px 8px;flex-shrink:0");
        forget.addEventListener("click", async () => {
            forget.disabled = true;
            try {
                await api(`/api/aliases/${encodeURIComponent(a.key)}`, { method: "DELETE" });
                renderAliasesCard();
            } catch { forget.disabled = false; }
        });
        row.appendChild(forget);
        rows.appendChild(row);
    });
    card.appendChild(rows);
    slot.appendChild(card);
}

async function renderWatchesCard() {
    const slot = $id("watches-card-slot");
    if (!slot) return;
    let data, logData;
    try {
        [data, logData] = await Promise.all([api("/api/watches"), api("/api/watch-log")]);
    } catch { return; }   // backend unreachable — card simply absent
    if ($id("watches-card-slot") !== slot) return;   // modal changed meanwhile

    const watches = data.watches || [];
    const mk = (tag, props = {}, style = "") => {
        const el = document.createElement(tag);
        Object.assign(el, props);
        if (style) el.style.cssText = style;
        return el;
    };
    const shield = el => el.addEventListener("keydown", e => { if (e.key !== "Escape") e.stopPropagation(); });

    slot.textContent = "";
    const card = mk("div", { className: "settings-row" });
    card.appendChild(mk("div", { className: "settings-label", textContent: "Watch folders" }));
    const settlePolls = appSettings?.watch_settle_polls || 2;
    const interval = data.interval || 60;
    card.appendChild(mk("p", { className: "settings-hint", textContent:
        `Auto-organize: each enabled folder is checked every ${interval} s; ` +
        `new files that match confidently are renamed automatically — every run is undoable from History. ` +
        `Ambiguous titles are skipped until you match them once manually. Watches run while CineSort is open.` }));
    // The two unattended safety rules, stated where the rules are written: the
    // floor cannot be lowered per rule, and settling is observation, not proof.
    card.appendChild(mk("p", { className: "settings-hint", textContent:
        `A file is organized once its size, timestamp and identity have been unchanged for ` +
        `${settlePolls} checks in a row (about ${settlePolls * interval} s) — ` +
        `that is observation, not proof that a download finished. ` +
        `Nothing renames below the app-wide floor of ${Math.round(instanceReview * 100)}%; ` +
        `a rule's Min confidence can only ask for more.` }));

    const rows = mk("div", {}, "display:flex;flex-direction:column;gap:8px");
    const sources = [["tmdb", "TMDb"], ["tvmaze", "TVmaze"], ["omdb", "OMDb"], ["musicbrainz", "MusicBrainz"]];
    const actions = [["move", "Move"], ["copy", "Copy"], ["reflink", "Reflink copy"], ["hardlink", "Hard Link"], ["symlink", "Symlink"], ["keeplink", "Move + Keep Link"]];

    function addRow(w) {
        const row = mk("div", {}, "display:flex;flex-wrap:wrap;gap:6px;align-items:center;" +
            "padding:8px;background:var(--surface-2);border:1px solid var(--border);border-radius:6px");
        const enabled = mk("input", { type: "checkbox", checked: w.enabled !== false, title: "Enabled" });
        const folder = mk("input", { className: "glass-input mono", value: w.folder || "", placeholder: "/path/to/downloads", spellcheck: false }, "flex:2;min-width:160px;font-size:11px");
        const src = mk("select", { className: "glass-select" }, "font-size:11px");
        sources.forEach(([v, l]) => src.appendChild(mk("option", { value: v, textContent: l, selected: v === (w.datasource || "tvmaze") })));
        const tpl = mk("input", { className: "glass-input mono", value: w.template || elTemplate.value, placeholder: "{name}/Season {s}/…", spellcheck: false }, "flex:2;min-width:160px;font-size:11px");
        // Presets by name. The rule still STORES the resolved template string,
        // so watches.py is unchanged and editing a preset later cannot silently
        // repoint a rule that was built from it.
        const preset = mk("select", { className: "glass-select", title: "Fill the template from a preset" }, "font-size:11px;max-width:120px");
        preset.appendChild(mk("option", { value: "", textContent: "Preset…" }));
        // Built-ins are read from the preset buttons themselves, so the two
        // lists cannot drift; custom ones come from the shared prefs.
        const builtins = [...document.querySelectorAll(".template-presets .preset-btn")]
            .map(b => ({ label: b.textContent.trim(), template: b.dataset.template }));
        [...builtins, ...loadCustomPresets()].forEach(entry =>
            preset.appendChild(mk("option", { value: entry.template, textContent: entry.label })));
        preset.addEventListener("change", () => {
            if (preset.value) tpl.value = preset.value;
            preset.value = "";
        });
        const act = mk("select", { className: "glass-select" }, "font-size:11px");
        actions.forEach(([v, l]) => act.appendChild(mk("option", { value: v, textContent: l, selected: v === (w.action || "move") })));
        const dest = mk("input", { className: "glass-input mono", value: w.output_dir || "", placeholder: "Destination (optional)", spellcheck: false }, "flex:2;min-width:160px;font-size:11px");
        const nfo = mk("input", { type: "checkbox", checked: w.write_sidecars === true,
            title: "Write .nfo + poster for files this rule organizes" });
        const nfoLabel = mk("label", {}, "display:flex;align-items:center;gap:3px;font-size:10px;color:var(--txt2)");
        nfoLabel.append(nfo, mk("span", { textContent: ".nfo" }));
        const rm = mk("button", { className: "glass-btn", textContent: "Remove" }, "font-size:10px;padding:3px 8px");
        rm.addEventListener("click", () => row.remove());

        // ── Advanced: what this rule will look at, and how sure it must be.
        // Folded away because the defaults reproduce the old behaviour — a
        // user who never opens it sees no change.
        const check = (label, checked, title) => {
            const box = mk("input", { type: "checkbox", checked, title });
            const wrap = mk("label", { title }, "display:flex;align-items:center;gap:4px;font-size:10px;color:var(--txt2)");
            wrap.append(box, mk("span", { textContent: label }));
            return [box, wrap];
        };
        const [recursive, recursiveLabel] = check("Subfolders", w.recursive !== false,
            "Scan sub-folders of this watched folder");
        const [extras, extrasLabel] = check("Samples & extras", w.include_extras === true,
            "Also organize release samples and Extras/Featurettes folders");
        const typeBoxes = [["series", "TV"], ["movie", "Movies"], ["music", "Music"]].map(([value, label]) => {
            const [box, wrap] = check(label, !w.media_types || w.media_types.includes(value),
                `Organize ${label.toLowerCase()} found in this folder`);
            box.dataset.mediaType = value;
            return [value, box, wrap];
        });
        const minConf = mk("input", {
            className: "glass-input mono", type: "number", min: "0", max: "1", step: "0.05",
            value: w.min_confidence != null ? String(w.min_confidence) : "",
            placeholder: "default",
            title: `Minimum match confidence before this rule renames anything. Blank follows the `
                + `app-wide floor of ${Math.round(instanceReview * 100)}%; a lower number is raised to it.`,
        }, "width:82px;font-size:11px");
        const minConfLabel = mk("label", {}, "display:flex;align-items:center;gap:4px;font-size:10px;color:var(--txt2)");
        minConfLabel.append(mk("span", { textContent: "Min confidence" }), minConf);

        const advanced = mk("details", {}, "flex-basis:100%;margin-top:2px");
        advanced.appendChild(mk("summary", { textContent: "Advanced" },
            "font-size:10px;color:var(--txt3);cursor:pointer"));
        const advRow = mk("div", {}, "display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:6px");
        advRow.append(recursiveLabel, extrasLabel,
            mk("span", { textContent: "Media:" }, "font-size:10px;color:var(--txt3)"),
            ...typeBoxes.map(([, , wrap]) => wrap), minConfLabel);
        advanced.appendChild(advRow);

        [folder, tpl, dest, minConf].forEach(shield);
        row.append(enabled, folder, src, preset, tpl, act, dest, nfoLabel, rm, advanced);
        row._collect = () => {
            const chosen = typeBoxes.filter(([, box]) => box.checked).map(([value]) => value);
            return {
                enabled: enabled.checked, folder: folder.value.trim(),
                datasource: src.value, template: tpl.value.trim(),
                action: act.value, output_dir: dest.value.trim(),
                write_sidecars: nfo.checked,
                recursive: recursive.checked,
                include_extras: extras.checked,
                // All three ticked is the default — send nothing rather than a
                // list, so the rule keeps meaning "every type" if one is added.
                media_types: chosen.length === typeBoxes.length ? null : chosen,
                min_confidence: minConf.value === "" ? null : Number(minConf.value),
            };
        };
        rows.appendChild(row);
    }
    watches.forEach(addRow);
    card.appendChild(rows);

    const btns = mk("div", {}, "display:flex;gap:8px;margin-top:8px;align-items:center");
    const addBtn = mk("button", { className: "glass-btn", textContent: "Add watch" }, "font-size:11px");
    addBtn.addEventListener("click", () => addRow({
        folder: "", datasource: elSource.value === "musicbrainz" ? "tvmaze" : elSource.value,
        template: elTemplate.value, action: "move",
        output_dir: elDest ? elDest.value.trim() : "", enabled: true,
    }));
    const saveBtn = mk("button", { className: "glass-btn btn-scan", textContent: "Save watches" }, "font-size:11px");
    const msg = mk("span", {}, "font-size:11px;min-height:14px");
    saveBtn.addEventListener("click", async () => {
        const list = [...rows.children].map(r => r._collect()).filter(w => w.folder);
        if (list.some(w => w.media_types?.length === 0)) {
            msg.style.color = "var(--red)";
            msg.textContent = "Choose at least one media type for each watch.";
            return;
        }
        saveBtn.disabled = true;
        try {
            await api("/api/watches", { method: "POST", body: JSON.stringify({ watches: list }) });
            msg.style.color = "var(--green)";
            msg.textContent = "Saved.";
            renderWatchesCard();   // re-render normalized state + fresh log
        } catch (err) {
            msg.style.color = "var(--red)";
            msg.textContent = err.message;
        } finally {
            saveBtn.disabled = false;
        }
    });
    btns.append(addBtn, saveBtn, msg);
    card.appendChild(btns);

    const log = (logData.log || []).slice(-5).reverse();
    if (log.length) {
        const logBox = mk("div", {}, "margin-top:8px;font-size:10px;color:var(--txt3);line-height:1.6");
        logBox.appendChild(mk("div", { textContent: "Recent activity:" }, "font-weight:600"));
        for (const l of log) {
            const index = watches.findIndex(w => w.rule_id && w.rule_id === l.rule_id);
            const rule = index < 0 ? "" : `Watch #${index + 1} · `;
            logBox.appendChild(mk("div", { textContent: `${l.ts}  ${rule}${Path.basename(l.folder)} — ${l.message}` }));
        }
        card.appendChild(logBox);
    }
    slot.appendChild(card);
}

/* Settings → Access password. Present only where sign-in is in use. */
function bindAccessCard() {
    const change = $id("access-change");
    if (!change) return;
    const message = $id("access-msg");
    const say = (text, color) => { message.textContent = text; message.style.color = color; };

    change.addEventListener("click", async () => {
        const current = $id("access-current").value;
        const next = $id("access-new").value;
        if (next !== $id("access-repeat").value) {
            say("The two new passwords are not the same.", "var(--red)");
            return;
        }
        change.disabled = true;
        try {
            const answer = await api("/api/password", {
                method: "POST", body: JSON.stringify({ current, new: next }),
            });
            storeToken(answer.token, tokenIsKept());
            ["access-current", "access-new", "access-repeat"].forEach(id => { $id(id).value = ""; });
            say("Password changed. Every other device is signed out.", "var(--green)");
        } catch (error) {
            say(error.message, "var(--red)");
        }
        change.disabled = false;
    });

    $id("access-sign-out").addEventListener("click", () => {
        storeToken("", false);
        location.reload();
    });
}

async function showSettings(scrollTo) {
    modalTitle.textContent = "Settings";
    modalBody.innerHTML = `<div style="text-align:center;padding:20px;color:var(--txt3)">Loading…</div>`;
    openModal();
    const dialog = modalGen;

    let current;
    try {
        current = await api("/api/settings");
    } catch {
        if (dialog !== modalGen) return;
        modalBody.innerHTML = `<p style="color:var(--red);font-size:12px">Failed to load settings.</p>`;
        return;
    }

    if (dialog !== modalGen) return;
    adoptEffectiveSettings(current);
    const tmdbSet  = current.tmdb_key_set;
    const omdbSet  = current.omdb_key_set;
    const acoustidSet = current.acoustid_key_set;
    const cfgFile  = current.config_file || "";

    const badge = set => set
        ? `<span class="settings-badge ok">● Active</span>`
        : `<span class="settings-badge missing">○ Not set</span>`;

    // Right-hand affordance in a key's label row: a Remove button when the key
    // is stored in keys.env (UI-owned), a "managed in the environment" note
    // when it's active but came from Docker compose / systemd, nothing when
    // it isn't set. `which` is "tmdb" | "omdb" | "acoustid".
    const keyAction = (which, isSet, removable) => {
        if (!isSet) return "";
        if (removable) {
            return `<button class="settings-remove" data-remove-key="${which}" title="Remove this saved key">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2m-9 0v14a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2V6"/></svg>Remove</button>`;
        }
        return `<span class="settings-envnote">set in the environment — manage it there</span>`;
    };

    const th = currentTheme();
    const swatch = (id, label) =>
        `<div class="theme-swatch ${th === id ? "active" : ""}" data-theme="${id}">
            <span class="theme-dot dot-${id}"></span>${label}
        </div>`;

    modalBody.innerHTML = `
        <div class="settings-row">
            <div class="settings-label"><span>Appearance</span></div>
            <p class="settings-hint">Theme is remembered on this device.</p>
            <div class="theme-picker" id="theme-picker">
                ${swatch("dark", "Dark")}
                ${swatch("light", "Light")}
            </div>
        </div>

        <p style="color:var(--txt3);font-size:11px;margin:16px 0;line-height:1.6">
            Keys are saved to <code class="settings-path">${esc(cfgFile)}</code> and take
            effect immediately — no restart needed. In Docker this lives on the
            <code>/data</code> volume, so keys saved here persist across container
            updates; environment variables in <code>docker-compose.yml</code>
            always take precedence.
        </p>

        <div class="settings-row">
            <div class="settings-label">
                <span>TMDb API key</span>${badge(tmdbSet)}${keyAction("tmdb", tmdbSet, current.tmdb_key_removable)}
            </div>
            <p class="settings-hint">
                Enables TMDb films and TV. TVmaze and MusicBrainz work without keys.
                Get a free key at
                <a data-on-click="openHelp event tmdb" href="https://www.themoviedb.org/settings/api" target="_blank" rel="noopener noreferrer">themoviedb.org</a>.
            </p>
            <div class="settings-input-row">
                <input type="password" id="set-tmdb" class="glass-input mono"
                       placeholder="${tmdbSet ? "••••••••  (leave blank to keep current)" : "Paste key here…"}"
                       autocomplete="off" spellcheck="false">
                <button class="settings-eye" data-target="set-tmdb" title="Show/hide">👁</button>
            </div>
        </div>

        <div class="settings-row">
            <div class="settings-label">
                <span>OMDb API key</span>${badge(omdbSet)}${keyAction("omdb", omdbSet, current.omdb_key_removable)}
            </div>
            <p class="settings-hint">
                Enables IMDb records and movie search alongside TMDb.
                Get a free key at
                <a data-on-click="openHelp event omdb" href="https://www.omdbapi.com/apikey.aspx" target="_blank" rel="noopener noreferrer">omdbapi.com</a>.
            </p>
            <div class="settings-input-row">
                <input type="password" id="set-omdb" class="glass-input mono"
                       placeholder="${omdbSet ? "••••••••  (leave blank to keep current)" : "Paste key here…"}"
                       autocomplete="off" spellcheck="false">
                <button class="settings-eye" data-target="set-omdb" title="Show/hide">👁</button>
            </div>
        </div>

        <div class="settings-row">
            <div class="settings-label">
                <span>AcoustID API key</span>${badge(acoustidSet)}${keyAction("acoustid", acoustidSet, current.acoustid_key_removable)}
            </div>
            <p class="settings-hint">
                Optional. Enables <strong>Identify from audio</strong> on music rows: CineSort
                fingerprints a track on this machine and asks AcoustID what it is.
                <strong>Without a key here, nothing is ever sent.</strong> Free, for
                non-commercial use — register an application at
                <a data-on-click="openHelp event acoustid" href="https://acoustid.org/new-application" target="_blank" rel="noopener noreferrer">acoustid.org</a>.
                ${current.fpcalc_available
                    ? `<span style="color:var(--green)">fpcalc is installed.</span>`
                    : `<span style="color:var(--amber)">fpcalc is not installed — it ships with Chromaprint (<code>libchromaprint-tools</code>), and identification needs it as well as the key.</span>`}
            </p>
            <div class="settings-input-row">
                <input type="password" id="set-acoustid" class="glass-input mono"
                       placeholder="${acoustidSet ? "••••••••  (leave blank to keep current)" : "Paste key here…"}"
                       autocomplete="off" spellcheck="false">
                <button class="settings-eye" data-target="set-acoustid" title="Show/hide">👁</button>
            </div>
        </div>

        <div class="settings-row">
            <div class="settings-label"><span>Metadata language</span></div>
            <p class="settings-hint">
                TMDb language for the titles and overviews used in filenames
                (e.g. <code>de-DE</code>, <code>ro-RO</code>, or just <code>de</code>).
                Empty = English. TVmaze and OMDb are English-only.
            </p>
            <input type="text" id="set-tmdb-lang" class="glass-input mono" style="width:130px"
                   value="${esc(current.tmdb_language || "")}" placeholder="en-US"
                   maxlength="5" autocomplete="off" spellcheck="false">
        </div>

        <div class="settings-row">
            <div class="settings-label"><span>Matching &amp; performance</span></div>
            <p class="settings-hint">
                How sure CineSort must be before it acts, and how often it looks.
                These applied only through environment variables before, which a
                desktop launcher cannot pass — so they were Docker-only.
            </p>
            <div class="tuning-grid">
                <label>Weak-match warning
                    <input type="number" id="set-low-conf" class="glass-input mono"
                           min="0" max="1" step="0.05" value="${esc(String(current.low_confidence ?? 0.4))}"
                           title="Rows scoring below this are flagged as weak in the review list">
                </label>
                <label>Auto-rename threshold
                    <input type="number" id="set-review-conf" class="glass-input mono"
                           min="0" max="1" step="0.05" value="${esc(String(current.review_confidence ?? 0.6))}"
                           title="Watch folders never rename below this score. Must be above the weak-match warning.">
                </label>
                <label>Watch interval (s)
                    <input type="number" id="set-watch-interval" class="glass-input mono"
                           min="2" max="86400" step="any" value="${esc(String(current.watch_interval ?? 60))}"
                           title="Seconds between watch-folder checks">
                </label>
                <label>Metadata cache (s)
                    <input type="number" id="set-cache-ttl" class="glass-input mono"
                           min="0" step="60" value="${esc(String(current.cache_ttl ?? 900))}"
                           title="How long provider responses are reused. 0 disables caching.">
                </label>
            </div>
            ${envManagedTuningNote(current)}
            ${configProblemsNote(current)}
            <label class="cb-label" style="margin-top:10px" title="After a file is renamed, keep which film or episode it was — so scanning it again later needs no lookup. Stored on this machine only, with the file's path. Off by default.">
                <input type="checkbox" id="set-remember-matches" ${current.remember_matches ? "checked" : ""}>
                <span>Remember what renamed files were matched as</span>
            </label>
            <div style="display:flex;gap:8px;align-items:center;margin-top:4px">
                <button class="glass-btn" id="set-forget-matches" style="font-size:10px;padding:3px 8px">Forget all remembered matches</button>
                <span id="set-matches-count" style="font-size:10px;color:var(--txt3)"></span>
            </div>
            ${isElectron ? `
            <label class="cb-label" style="margin-top:10px" title="Closing the window minimizes CineSort to the tray so watch folders keep organizing in the background">
                <input type="checkbox" id="set-keep-tray" ${current.keep_in_tray ? "checked" : ""}>
                <span>Keep running in the tray when the window is closed</span>
            </label>` : ""}
        </div>

        ${current.sign_in_enabled ? `
        <div class="settings-row">
            <div class="settings-label"><span>Access password</span></div>
            <p class="settings-hint">
                What a browser on another machine signs in with. A new password
                needs at least ${esc(String(current.password_min_length))} characters
                with a lowercase letter, an uppercase letter, a digit and a symbol.
                Changing it signs every other device out.
            </p>
            <div class="access-fields">
                <input type="password" id="access-current" class="glass-input"
                       placeholder="Current password" autocomplete="current-password">
                <input type="password" id="access-new" class="glass-input"
                       placeholder="New password" autocomplete="new-password">
                <input type="password" id="access-repeat" class="glass-input"
                       placeholder="New password again" autocomplete="new-password">
            </div>
            <div class="access-actions">
                <button class="glass-btn" id="access-change">Change password</button>
                <button class="glass-btn" id="access-sign-out">Sign out</button>
            </div>
            <p class="access-msg" id="access-msg" role="status"></p>
        </div>` : ""}

        <div class="settings-row" id="tokens-card">
            <div class="settings-label"><span>Template tokens</span></div>
            <p class="settings-hint">
                Click a token to copy it, then paste it into the naming template.
                Empty tokens collapse cleanly — brackets around them disappear
                when there is no value.
            </p>
            <div class="tokens-grid" id="tokens-grid"></div>
            <div class="tokens-copied" id="tokens-copied"></div>
        </div>

        <div id="watches-card-slot"></div>

        <div id="aliases-card-slot"></div>

        <div id="update-card-slot"></div>

        <div style="display:flex;gap:8px;margin-top:18px;padding-top:14px;border-top:1px solid var(--border)">
            <button class="glass-btn" data-on-click="closeModal" style="flex:1">Cancel</button>
            <button class="glass-btn btn-scan" id="settings-save" style="flex:2">Save &amp; Apply</button>
        </div>
        <p id="settings-msg" style="font-size:11px;margin-top:10px;min-height:16px"></p>
        <p id="settings-version" style="font-size:11px;margin-top:4px;color:var(--txt3)"></p>`;

    renderTokensGrid();
    bindAccessCard();

    // Watch-folders card (best-effort, like the update card below).
    renderWatchesCard();
    renderAliasesCard();

    // Software update card + version footer (best-effort; the modal works
    // without it). One shared endpoint on every build target; only the
    // affordance differs: desktop gets the download+install flow, Docker/
    // browser gets the pull command. States live in renderUpdateCard().
    readVersion().then(v => {
        if (dialog !== modalGen || !v?.version) return;
        const el = $id("settings-version");
        if (el) {
            const relUrl = safeUrl(v.update && v.update.url) || RELEASES_URL;
            el.innerHTML = `CineSort v${esc(v.version)} · <a data-on-click="openHelp event releases" href="${esc(relUrl)}" target="_blank" rel="noopener noreferrer">Releases on GitHub</a>`;
        }
        if (scrollTo === "update") {
            $id("update-card-slot")?.scrollIntoView({ block: "center" });
        }
    }).catch(() => { /* version line stays empty — non-fatal */ });

    // Theme picker — applies instantly and persists.
    modalBody.querySelectorAll(".theme-swatch").forEach(sw => {
        sw.addEventListener("click", () => applyTheme(sw.dataset.theme));
    });

    // Remove a saved key: confirm → POST the explicit clear flag → re-render
    // Settings so the badge/affordance update. Blank fields never clear a key;
    // only this does.
    modalBody.querySelectorAll(".settings-remove").forEach(btn => {
        btn.addEventListener("click", async () => {
            const which = btn.dataset.removeKey;   // "tmdb" | "omdb"
            const name = { tmdb: "TMDb", omdb: "OMDb", acoustid: "AcoustID" }[which];
            if (!await confirmDialog(`Remove the saved ${name} key? The provider will stay active if the deployment supplies a key.`,
                                     { okText: "Remove key", danger: true })) return;
            try {
                if (dialog !== modalGen) return;
                const body = { tmdb: { clear_tmdb: true }, omdb: { clear_omdb: true },
                               acoustid: { clear_acoustid: true } }[which];
                const result = await api("/api/settings", { method: "POST", body: JSON.stringify(body) });
                adoptEffectiveSettings(result.effective);
                if (dialog !== modalGen) return;
                await showSettings();
                if (modalGen !== dialog + 1) return;
                const msg = $id("settings-msg");
                if (msg) msg.textContent = result[which + "_enabled"]
                    ? `Saved ${name} key removed. The environment still supplies an active key.`
                    : `${name} key removed.`;
            } catch (err) {
                if (dialog !== modalGen) return;
                status(`Couldn't remove the ${name} key: ${err.message}`);
                hideStatusLater(2500);
            }
        });
    });

    // Template tokens: click-to-copy with inline confirmation (the main
    // status bar sits behind the modal, so feedback lives in the card).
    $id("tokens-card")?.addEventListener("click", e => {
        const btn = e.target.closest(".token-btn[data-tok]");
        if (!btn) return;
        const tok = btn.dataset.tok;
        navigator.clipboard.writeText(tok).then(() => {
            const msg = $id("tokens-copied");
            if (msg) msg.textContent = `Copied ${tok} — paste it into the naming template.`;
        }).catch(() => { /* clipboard unavailable — selection still possible */ });
    });
    if (scrollTo === "tokens") {
        $id("tokens-card")?.scrollIntoView({ block: "center" });
    }

    // Show/hide toggles
    modalBody.querySelectorAll(".settings-eye").forEach(btn => {
        btn.addEventListener("click", () => {
            const inp = $id(btn.dataset.target);
            inp.type = inp.type === "password" ? "text" : "password";
        });
    });

    $id("set-forget-matches")?.addEventListener("click", forgetAllMatches);
    showRememberedCount();
    $id("settings-save").addEventListener("click", async () => {
        const tmdbVal = $id("set-tmdb").value.trim();
        const omdbVal = $id("set-omdb").value.trim();
        const langVal = $id("set-tmdb-lang").value.trim();
        const msg     = $id("settings-msg");

        // Basic client-side length check (mirrors server-side validation)
        for (const [label, val] of [["TMDb key", tmdbVal], ["OMDb key", omdbVal]]) {
            if (val && (val.length < 8 || val.length > 256 || /\s/.test(val))) {
                msg.style.color = "var(--red)";
                msg.textContent = `${label}: must be 8–256 characters with no spaces.`;
                return;
            }
        }
        if (langVal && !/^[a-z]{2}(-[A-Z]{2})?$/.test(langVal)) {
            msg.style.color = "var(--red)";
            msg.textContent = "Language: use an ISO code like de or de-DE (empty = English).";
            return;
        }

        const saveBtn = $id("settings-save");
        saveBtn.disabled = true;
        saveBtn.textContent = "Saving…";
        msg.textContent = "";

        try {
            // A blank tuning field means "leave it alone" — the backend treats
            // null as untouched, so an empty box can never reset a threshold.
            const num = id => {
                const el = $id(id);
                return el && el.value !== "" ? Number(el.value) : null;
            };
            const tray = $id("set-keep-tray")?.checked ?? null;
            const changes = {
                tmdb_key: tmdbVal, omdb_key: omdbVal, tmdb_language: langVal,
                acoustid_key: ($id("set-acoustid")?.value || "").trim(),
                low_confidence: num("set-low-conf"),
                review_confidence: num("set-review-conf"),
                watch_interval: num("set-watch-interval"),
                cache_ttl: num("set-cache-ttl"),
                keep_in_tray: tray,
                remember_matches: $id("set-remember-matches")?.checked,
            };
            for (const [field, value] of Object.entries(changes)) {
                if (value == null || value === current[field] ||
                    (value === "" && (field !== "tmdb_language" || !current.tmdb_language))) {
                    delete changes[field];
                }
            }
            const result = await api("/api/settings", {
                method: "POST", body: JSON.stringify(changes),
            });
            adoptEffectiveSettings(result.effective);
            // A completed save also applies if the user closed Settings.
            if (isElectron && typeof window.electronAPI.setTray === "function"
                    && typeof result.effective?.keep_in_tray === "boolean") {
                window.electronAPI.setTray(result.effective.keep_in_tray);
            }
            if (dialog !== modalGen) return;
            const deferred = Object.entries(result.not_applied || {});
            msg.style.color = deferred.length ? "var(--amber)" : "var(--green)";
            msg.textContent = deferred.length
                ? `Saved to the config file, but ${deferred.map(([f]) => tuningLabel(f)).join(", ")} `
                  + `${deferred.length > 1 ? "are" : "is"} set in this deployment's environment, `
                  + `which wins — the saved value applies where that is not set.`
                : "✓ Saved. Settings are active for this session.";
            saveBtn.textContent = "Saved!";
            // Refresh badge status
            setTimeout(() => { if (dialog === modalGen) showSettings(); }, 1200);
        } catch (err) {
            if (dialog !== modalGen) return;
            // A validation refusal names the fields it refused; show the
            // reason against each, and re-show what is actually in force so
            // the card cannot sit there displaying a rejected number.
            const errors = err.detail && err.detail.errors;
            msg.style.color = "var(--red)";
            msg.textContent = errors
                ? Object.entries(errors)
                      .map(([field, why]) => `${tuningLabel(field)} ${why}`).join(" · ")
                : "Error: " + err.message;
            if (err.detail && err.detail.effective) {
                adoptEffectiveSettings(err.detail.effective);
                applyTuningInputs(err.detail.effective);
                Object.assign(current, err.detail.effective);
            }
            saveBtn.disabled = false;
            saveBtn.textContent = "Save & Apply";
        }
    });
}

/* The labels the Settings card uses, by request field name — so a server-side
   message about `low_confidence` reads as the control the user is looking at. */
const TUNING_LABELS = {
    low_confidence: "Weak-match warning",
    review_confidence: "Auto-rename threshold",
    watch_interval: "Watch interval",
    cache_ttl: "Metadata cache",
    tray: "Keep running in the tray",
    tmdb_api_key: "TMDb API key",
    omdb_api_key: "OMDb API key",
    acoustid_api_key: "AcoustID API key",
    tmdb_key: "TMDb API key",
    omdb_key: "OMDb API key",
    acoustid_key: "AcoustID API key",
    tmdb_language: "Metadata language",
    file: "Settings file",
};

function tuningLabel(field) {
    return TUNING_LABELS[field] || field;
}

/* The gate this page applies has to be the one the backend is using. */
function adoptEffectiveSettings(effective) {
    if (!effective) return;
    if (typeof effective.low_confidence === "number") LOW_CONFIDENCE = effective.low_confidence;
    settingsRevision++;
    const previous = reviewFloor();
    if (typeof effective.review_confidence === "number") instanceReview = effective.review_confidence;
    if (previous !== reviewFloor()) refreshReviewFloor();
    const changed = ["tmdb_enabled", "omdb_enabled"].some(key =>
        typeof effective[key] === "boolean" && appSettings?.[key] !== effective[key]);
    appSettings = Object.assign(appSettings || {}, effective);
    if (changed) {
        const { tmdb_enabled: tmdb, omdb_enabled: omdb } = appSettings;
        $id("key-message").textContent = "TMDb is not configured. TVmaze and MusicBrainz work without keys. "
            + (omdb ? "OMDb is available for films." : "Add TMDb or OMDb for films.");
        keyBanner.classList.toggle("hidden", !!tmdb);
        for (const option of elSource.options) {
            if (option.value === "tmdb") option.textContent = tmdb ? "TMDb" : "TMDb (needs key)";
            if (option.value === "omdb") option.textContent = omdb ? "OMDb (IMDb)" : "OMDb (needs key)";
        }
    }
    if (previous === reviewFloor()) {
        renderRight();
        updateFooter();
    }
}

function applyTuningInputs(effective) {
    const fields = {
        "set-low-conf": effective.low_confidence,
        "set-review-conf": effective.review_confidence,
        "set-watch-interval": effective.watch_interval,
        "set-cache-ttl": effective.cache_ttl,
    };
    for (const [id, value] of Object.entries(fields)) {
        const el = $id(id);
        if (el && typeof value === "number") el.value = String(value);
    }
}

/* ─── History ─────────────────────────────────────────────── */
btnHistory.addEventListener("click", showHistory);

/* "Breaking Bad · S01E01 · tmdb 1396 · 0.97" — the reasoning behind a rename,
   which the log used to lose the moment the dialog closed. */
function historySummary(entry) {
    const meta = entry.metadata;
    if (!meta) return "";
    const parts = [];
    const title = meta.show || meta.title;
    if (title) parts.push(title);
    if (meta.season != null && meta.episode != null) {
        parts.push(`S${String(meta.season).padStart(2, "0")}E${String(meta.episode).padStart(2, "0")}`);
    } else if (meta.show_year || meta.year) {
        parts.push(String(meta.show_year || meta.year));
    }
    const source = meta.datasource || entry.datasource;
    const id = source === "tvmaze" ? meta.show_id
        : source === "omdb" ? meta.imdbid : meta.tmdbid || meta.show_id;
    if (source) parts.push(id ? `${source} ${id}` : source);
    if (entry.confidence != null) parts.push(Number(entry.confidence).toFixed(2));
    return parts.join(" · ");
}

/* Re-render one past rename under the CURRENT template. The new path is
   computed server-side from stored metadata — no provider call — and then goes
   through the ordinary /api/rename, so history and undo stay the one path that
   touches files. */
/* A plain download in a browser. The Electron renderer has no download UI, so
   the desktop build hands the URL to the OS browser instead — the same
   split the update card already makes. */
async function exportHistoryCsv() {
    const url = new URL("/api/history/export.csv", location.origin).href;
    if (isElectron && typeof window.electronAPI.openExternal === "function") {
        // Downloads have no UI in the Electron renderer, so the OS browser
        // takes it; main.js adds the token to the URL on the way out.
        window.electronAPI.openExternal(url);
        return;
    }
    // Fetched rather than navigated to: a navigation cannot carry the token
    // header, and putting the token in the URL would log it server-side.
    let blob;
    try {
        const res = await fetch(url, {
            headers: apiToken() ? { [TOKEN_HEADER]: apiToken() } : {},
        });
        if (!res.ok) throw new Error(res.statusText);
        blob = await res.blob();
    } catch (err) {
        status(`Export failed: ${err.message}`);
        hideStatusLater(3000);
        return;
    }
    const href = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = href;
    link.download = "cinesort-history.csv";
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(href);
}

/* ─── Portable review plans — FEAT-002 ────────────────────────────
   A saved session is this instance's own state. A plan is the same decisions
   written down as a document: reviewed here, checked on the machine that
   holds the media, or kept as a record of what was about to happen.

   The roots are the whole point. A plan made against /mnt/media has to
   import against /Volumes/media without any row changing identity, so the
   document carries paths RELATIVE to a named root and the importer says
   which folder that root is here. */

function downloadDocument(text, filename) {
    const blob = new Blob([text], { type: "application/json" });
    const href = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = href;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(href);
}

function planFilename() {
    const stamp = new Date().toISOString().slice(0, 10);
    const base = Path.basename(elScanPath.value.trim()) || "review";
    return `cinesort-plan-${base}-${stamp}.json`.replace(/[^\w.-]+/g, "-");
}

async function exportPlan() {
    if (activeJob || scannedFiles.length === 0) return;
    const answer = await promptDialog("Export this review as a plan", [
        { name: "source", label: "Source folder", value: elScanPath.value.trim(),
          hint: "Paths in the plan are stored relative to this folder, so it can be imported elsewhere." },
        { name: "destination", label: "Destination folder (optional)",
          value: elDest?.value.trim() || "",
          hint: "Leave empty when the plan renames files where they are." },
    ]);
    if (!answer || !answer.source) return;

    let exported;
    try {
        exported = await api("/api/plan/export", {
            method: "POST",
            body: JSON.stringify({
                files: scannedFiles, matches: matchResults,
                settings: { template: elTemplate.value, action: elAction.value,
                            datasource: elSource.value },
                source_root: answer.source,
                destination_root: answer.destination || null,
            }),
        });
    } catch (err) {
        statusDone("Could not export the plan: " + err.message);
        return;
    }
    // The server's own bytes, saved unparsed. A fingerprint's mtime_ns is
    // past JavaScript's exact integer range (measured: …291403 comes back
    // as …291500), so parsing and re-serializing here would quietly make
    // every row of the plan import as "changed".
    downloadDocument(exported.document, planFilename());
    const skipped = (exported.skipped || []).length;
    statusDone(skipped
        ? `Exported ${exported.counts.rows} row(s) — ${skipped} left out, not under the source folder`
        : `Exported ${exported.counts.rows} row(s)`);
}

async function importPlan() {
    if (activeJob) return;
    const current = reviewGuard();
    // In the document rather than detached: a detached input cannot be
    // cleaned up by anything but the garbage collector, and an element the
    // page can find is one a test can drive without an OS file dialog.
    $id("plan-file")?.remove();
    const picker = document.createElement("input");
    picker.type = "file";
    picker.id = "plan-file";
    picker.accept = "application/json,.json";
    picker.style.display = "none";
    picker.addEventListener("change", async () => {
        const file = picker.files && picker.files[0];
        picker.remove();
        if (!file || !current()) return;
        let text;
        try {
            text = await file.text();
        } catch (err) {
            if (!current()) return;
            statusDone("Could not read that file: " + err.message);
            return;
        }
        if (current()) await applyImportedPlan(text, current);
    });
    document.body.appendChild(picker);
    picker.click();
}

async function applyImportedPlan(text, current = reviewGuard()) {
    // The roots the exporter used travel in the document as a HINT, never as
    // a path to use — the media is somewhere else by now, which is the point.
    let hint = {};
    try { hint = (JSON.parse(text).roots) || {}; } catch { /* the backend will say so */ }

    const answer = await promptDialog("Import a plan", [
        { name: "source", label: "Source folder here",
          value: elScanPath.value.trim() || hint.source || "",
          hint: hint.source ? `The plan was made against ${hint.source}` : "Where this plan's files are on this machine." },
        { name: "destination", label: "Destination folder here (optional)",
          value: elDest?.value.trim() || hint.destination || "",
          hint: "Leave empty to keep the names beside their files." },
    ]);
    if (!current() || !answer || !answer.source) return;

    let data;
    try {
        data = await api("/api/plan/import", {
            method: "POST",
            body: JSON.stringify({ plan: text, source_root: answer.source,
                                   destination_root: answer.destination || null }),
        });
    } catch (err) {
        if (!current()) return;
        statusDone("Could not import that plan: " + err.message);
        return;
    }
    if (!current()) return;
    closeModal();

    resetRemap();
    clearCapacity();
    sessionGen++;
    scannedFiles = data.files || [];
    matchResults = data.matches || [];
    // Nothing arrives selected. An imported plan is a proposal from somewhere
    // else; the person at this machine decides what to run.
    selectedSet = new Set();
    focusedIdx = null;

    const settings = data.settings || {};
    if (settings.template) elTemplate.value = settings.template;
    if (settings.action && [...elAction.options].some(o => o.value === settings.action)) elAction.value = settings.action;
    if (settings.datasource && [...elSource.options].some(o => o.value === settings.datasource)) elSource.value = settings.datasource;
    clearReplacementReviews();
    elScanPath.value = answer.source;
    if (elDest) elDest.value = answer.destination || "";
    persistPrefs();
    updateActionUI();
    updateTemplatePreview();

    renderLeft();
    renderRight();
    updateFooter();
    planSucceeded();
    captureForecastRows();
    const notes = [];
    if (data.held) notes.push(`${data.held} held`);
    if (data.refused) notes.push(`${data.refused} refused`);
    statusDone(`Imported ${scannedFiles.length} row(s)${notes.length ? " — " + notes.join(", ") : ""}. Nothing is selected: choose what to run.`);
}

/* Can this history row still be undone? Undo is one-way and a same-path
   operation created nothing, so neither offers a button — the row explains
   itself instead. Mirrors the backend's guards in app/core/history.py. */
function isUndoable(e) {
    return e.success && e.action !== "test" && e.action !== "undo"
        && !e.noop && !e.undone_at;
}

async function reapplyHistoryEntry(entry) {
    const template = elTemplate.value;
    let plan;
    try {
        plan = await api("/api/history/reapply", {
            method: "POST",
            body: JSON.stringify({ id: entry.id, template,
                                   output_dir: elDest?.value.trim() || null }),
        });
    } catch (err) {
        status("Re-apply failed: " + err.message);
        hideStatusLater(3000);
        return;
    }
    if (plan.unchanged) {
        status("Already named that way under the current template");
        hideStatusLater(2500);
        return;
    }
    // An entry written before naming records existed can only be re-rendered
    // from the matched title, so the name on offer may differ from the one the
    // file actually got. Say so in the dialog rather than after the rename.
    const caveats = (plan.warnings || []).join(" ");
    const ok = await confirmDialog(
        `${plan.action} from "${plan.original}"\nto "${plan.new_path}"?`
        + (caveats ? `\n\n${caveats}` : ""),
        { okText: plan.action });
    if (!ok) return;
    const job = beginJob("rename");
    if (!job) return;
    closeModal();
    status("Re-applying name…", undefined, "rename");
    try {
        const batch = await jobRequest(job, "/api/rename", {
            method: "POST",
            body: JSON.stringify({
                operations: [{ original: plan.original, new_path: plan.new_path,
                               metadata: entry.metadata, template,
                               confidence: entry.confidence, datasource: entry.datasource,
                               is_subtitle: plan.is_subtitle, naming: plan.naming }],
                action: plan.action,
            }),
        });
        if (!ownsJob(job)) return;
        statusHide();
        const result = batch.results?.[0];
        if (!result?.success || result.partial) {
            const reason = result?.error || result?.partial || "No successful result";
            const retained = result?.retained_path ? " Retained at " + result.retained_path : "";
            status("Re-apply failed: " + reason + retained, 0);
            return;
        }
        showHistory();
    } catch (err) {
        if (!ownsJob(job)) return;
        status("Rename failed: " + err.message);
        hideStatusLater(3000);
    } finally {
        finishJob(job);
    }
}

async function showHistory(limit) {
    // Called from a click listener too, where the arg is an Event — guard.
    limit = typeof limit === "number" ? limit : 50;
    modalTitle.textContent = "Rename History";
    modalBody.innerHTML = `<div style="text-align:center;padding:20px;color:var(--txt3)">Loading...</div>`;
    openModal();

    try {
        const data = await api(`/api/history?limit=${limit}`);
        const entries = data.history || [];

        // A quarantined log or a batch recovered from an interrupted run. The
        // user cannot act on what they are never told.
        const warnings = (data.warnings || []).map(w =>
            `<div style="padding:8px 10px;margin-bottom:8px;border:1px solid var(--amber);border-radius:6px;background:var(--surface-2);font-size:11px;color:var(--txt2)">${esc(w)}</div>`
        ).join("");

        if (entries.length === 0) {
            modalBody.innerHTML = warnings +
                `<div style="text-align:center;padding:20px;color:var(--txt3)">No history yet</div>`;
            return;
        }

        // Entries in RENDER order — .hist-act buttons carry data-h indices
        // into this array so paths/errors never travel through onclick
        // attributes (the F11 results-modal pattern; esc() doesn't escape
        // quotes, so attribute-quoted paths break on apostrophes).
        const flat = [];
        const rowHtml = (e) => {
            const hIdx = flat.push(e) - 1;
            const time = new Date(e.timestamp).toLocaleString();
            const actionColor = e.action === "move" ? "var(--green)" : e.action === "copy" ? "var(--info)" : "var(--amber)";
            const statusIcon = e.success ? "✓" : "✗";
            const statusColor = e.success ? "var(--green)" : "var(--red)";
            // Basenames keep rows scannable; the tooltip carries the full paths.
            let h = `<div style="padding:10px;background:var(--surface-2);border:1px solid var(--border);border-radius:6px" title="${esc(e.original)} → ${esc(e.destination)}">`;
            h += `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">`;
            h += `<div style="display:flex;gap:8px;align-items:center">`;
            h += `<span style="color:${statusColor};font-weight:600">${statusIcon}</span>`;
            h += `<span style="color:${actionColor};font-weight:500;font-size:11px;text-transform:uppercase">${e.action}</span>`;
            h += `<span style="color:var(--txt3);font-size:10px">${time}</span>`;
            h += `</div>`;
            h += `<div style="display:flex;gap:6px;align-items:center">`;
            // Per-row action mirroring the Rename Results modal: reveal/copy the
            // destination (for undo entries that's where the file went BACK to),
            // or copy the error. Test rows changed nothing on disk — no button.
            const actLabel = e.success
                ? (e.action === "test" ? "" : (canShowInFolder ? "Show in folder" : "Copy path"))
                : (e.retained_path ? "Copy recovery path" : "Copy error");
            if (actLabel) {
                h += `<button class="glass-btn hist-act" data-h="${hIdx}" style="padding:3px 10px;font-size:10px">${actLabel}</button>`;
            }
            if (isUndoable(e)) {
                // data-h, not an inline onclick: an id reaching an attribute as
                // part of a JavaScript string is the one context escaping
                // cannot make safe, and history rows are a file on disk.
                h += `<button class="glass-btn hist-undo" data-h="${hIdx}" style="padding:3px 10px;font-size:10px">Undo</button>`;
            } else if (e.undone_at) {
                h += `<span style="padding:3px 10px;font-size:10px;color:var(--txt3)" title="Undone on ${esc(new Date(e.undone_at).toLocaleString())} — an operation is undone once">Undone</span>`;
            } else if (e.noop) {
                h += `<span style="padding:3px 10px;font-size:10px;color:var(--txt3)" title="Source and destination were the same file, so nothing changed on disk and there is nothing to undo">No change</span>`;
            }
            // Only where there is something to re-apply FROM: entries written
            // before rich history carry no metadata and the backend 409s.
            if (e.metadata && e.success && e.action !== "test" && e.action !== "undo") {
                h += `<button class="glass-btn hist-reapply" data-h="${hIdx}" style="padding:3px 10px;font-size:10px" title="Rename this file using the CURRENT template, without asking a provider again">Re-apply</button>`;
            }
            h += `</div>`;
            h += `</div>`;
            h += `<div style="font-size:10px;color:var(--txt3);line-height:1.6">`;
            h += `<div>From: ${esc(Path.basename(e.original))}</div>`;
            h += `<div>To: ${esc(Path.basename(e.destination))}</div>`;
            // What CineSort decided, not just what it did.
            const why = historySummary(e);
            if (why) h += `<div class="hist-meta">${esc(why)}</div>`;
            if (e.error) h += `<div style="color:var(--red)">Error: ${esc(e.error)}</div>`;
            // A step this entry promised and could not finish — the file is
            // where the row says, something beside it is missing.
            if (e.partial) h += `<div style="color:var(--amber)">${esc(e.partial)}</div>`;
            h += `</div>`;
            h += `</div>`;
            return h;
        };

        // Batch ids for the "Undo all" buttons, addressed by index for the
        // same reason as the per-row ids above.
        const batches = [];
        // Group CONSECUTIVE entries sharing a batch_id (one Rename click).
        const groups = [];
        for (const e of entries) {
            const last = groups[groups.length - 1];
            if (e.batch_id && last && last.batchId === e.batch_id) {
                last.entries.push(e);
            } else {
                groups.push({ batchId: e.batch_id || null, entries: [e] });
            }
        }

        let html = warnings;
        html += `<div style="max-height:400px;overflow-y:auto;display:flex;flex-direction:column;gap:8px">`;
        for (const g of groups) {
            if (g.batchId && g.entries.length >= 2) {
                const first = g.entries[0];
                const undoable = g.entries.filter(isUndoable).length;
                html += `<div style="border:1px solid var(--border);border-radius:8px;padding:8px;display:flex;flex-direction:column;gap:6px">`;
                html += `<div style="display:flex;justify-content:space-between;align-items:center;padding:0 2px">`;
                html += `<div style="display:flex;gap:8px;align-items:center">`;
                html += `<span style="color:var(--txt);font-weight:600;font-size:11.5px">Batch — ${g.entries.length} files</span>`;
                html += `<span style="color:var(--txt3);font-size:10px">${new Date(first.timestamp).toLocaleString()}</span>`;
                html += `</div>`;
                if (undoable > 0) {
                    html += `<button class="glass-btn hist-undo-batch" data-b="${batches.push(g.batchId) - 1}" style="padding:3px 10px;font-size:10px">Undo all (${undoable})</button>`;
                }
                html += `</div>`;
                html += g.entries.map(rowHtml).join("");
                html += `</div>`;
            } else {
                html += g.entries.map(rowHtml).join("");
            }
        }
        html += `</div>`;

        html += `<div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border);display:flex;gap:8px">`;
        if (entries.length === limit && limit < 1000) {
            html += `<button class="glass-btn" data-on-click="showAllHistory" style="flex:1;font-size:11px">Show all history</button>`;
        }
        html += `<button class="glass-btn" data-on-click="exportHistoryCsv" style="flex:1;font-size:11px" title="Export retained outcomes and match summaries">Export CSV</button>`;
        html += `<button class="glass-btn" data-on-click="clearHistory" style="flex:1;font-size:11px">Clear History</button>`;
        html += `<button class="glass-btn" data-on-click="closeModal" style="flex:1;font-size:11px">Close</button>`;
        html += `</div>`;
        html += `<p style="font-size:10px;color:var(--txt3);margin-top:8px">CSV summarizes the latest 1,000 entries. Back up history separately for Undo.</p>`;

        modalBody.innerHTML = html;
        // Same dispatch as the results modal's .res-act buttons.
        modalBody.querySelectorAll(".hist-reapply").forEach(btn => {
            btn.addEventListener("click", () => reapplyHistoryEntry(flat[Number(btn.dataset.h)]));
        });
        modalBody.querySelectorAll(".hist-undo").forEach(btn => {
            btn.addEventListener("click", () => {
                const e = flat[Number(btn.dataset.h)];
                if (e) R.undoOperation(e.id);
            });
        });
        modalBody.querySelectorAll(".hist-undo-batch").forEach(btn => {
            btn.addEventListener("click", () => {
                const batchId = batches[Number(btn.dataset.b)];
                if (batchId) R.undoBatch(batchId);
            });
        });
        modalBody.querySelectorAll(".hist-act").forEach(btn => {
            btn.addEventListener("click", (ev) => {
                const e = flat[Number(btn.dataset.h)];
                if (!e) return;
                if (!e.success) {
                    R.copyPath(e.retained_path || e.error || "unknown error", ev);
                } else if (canShowInFolder) {
                    R.showInFolderPath(e.destination);
                } else {
                    R.copyPath(e.destination, ev);
                }
            });
        });
    } catch (err) {
        modalBody.innerHTML = `<div style="text-align:center;padding:20px;color:var(--red)">Failed to load history: ${esc(err.message)}</div>`;
    }
}

/* ─── Render Left Pane (Original Files) ───────────────────── */
/* ─── Drawing rows — CS-025 ───────────────────────────────────────
   Both panes used to be rebuilt from nothing for every change: one ticked
   box, one corrected episode, a plan that came back identical — 2,000 rows
   torn down and laid out again each time. A row's markup is a function of
   that row's state, so the markup last drawn is kept and compared: only the
   rows that would look different are replaced. Selection, scroll position,
   keyboard focus and an open name editor belong to rows that are simply not
   touched.

   A list of a different length, a pane showing something other than rows,
   or a change to most of the rows is drawn whole, exactly as before. */

const drawn = { left: { rows: null }, right: { rows: null } };
// How much of the last render was a rebuild and how much a patch. Read by
// the tests and the browser benchmark; nothing in the app depends on it.
const drawStats = { full: 0, rows: 0 };
// Above this share of changed rows, one rebuild is cheaper than many patches.
const PATCH_LIMIT_SHARE = 0.5;
// The file whose name is being typed in the right pane, if any. Its row is
// left alone by a patch: a plan arriving mid-edit must not eat the editor.
let inlineEditing = null;

/* ─── Only the rows in view are on the page — CS-026 ──────────────
   Above WINDOW_THRESHOLD rows a pane no longer holds a row for every file:
   10,000 rows took about 1.5 seconds to build and lay out, and every one of
   them was in the page for the dozens a person can see. It holds the rows in
   view plus a buffer, between two spacers as tall as the rows that are not
   there, so the scrollbar and the scroll position mean what they always did.

   What is mounted is a VIEW. Selection, focus, edits, the plan and the
   rename all work on scannedFiles/matchResults/selectedSet, which hold every
   row whether it is on the page or not. Both panes are given the same
   window, from the same scroll position, so their rows stay side by side. */

function rowHeight() {
    if (measuredRowHeight) return measuredRowHeight;
    const declared = typeof getComputedStyle === "function"
        ? parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--row-h"))
        : NaN;
    return declared > 0 ? declared : FALLBACK_ROW_HEIGHT;
}

function isWindowed() { return scannedFiles.length > WINDOW_THRESHOLD; }

function viewportHeight() {
    return leftList.clientHeight || FALLBACK_VIEWPORT_ROWS * rowHeight();
}

/* Which rows to mount, for both panes: `indexes` in the order they are
   shown, the spacer heights around them, and where each visible row stands
   among the visible rows (what a screen reader is told). A small list mounts
   everything, filtered-out rows included, exactly as it always has. */
function rowWindow() {
    const { visible, position } = visibleRows();
    if (!isWindowed()) {
        return { key: `all:${scannedFiles.length}`, windowed: false, position, total: visible.length,
                 indexes: scannedFiles.map((_, index) => index), before: 0, after: 0 };
    }
    const height = rowHeight();
    const inView = Math.ceil(viewportHeight() / height);
    const top = Math.min(Math.floor((leftList.scrollTop || 0) / height), visible.length);
    const { first, last } = mountedRange(top, inView, visible.length, height);
    const indexes = visible.slice(first, last);
    return { key: `window:${height}:${first}:${visible.length}:${indexes.join(",")}`, windowed: true,
             position, total: visible.length, indexes,
             before: first * height, after: (visible.length - last) * height };
}

// The range last mounted, and what it was mounted for.
let mountedRows = null;

/* Which slice of the visible rows to mount for a viewport starting at row
   `top`. The range last mounted is kept for as long as it still covers the
   viewport with half a buffer to spare on each side — so scrolling a few
   rows mounts nothing — and is otherwise laid out afresh around the
   viewport. */
function mountedRange(top, inView, count, height) {
    const spare = WINDOW_BUFFER_ROWS / 2;
    const kept = mountedRows;
    const stillCovers = kept && kept.count === count && kept.height === height
        && kept.first <= Math.max(0, top - spare)
        && kept.last >= Math.min(count, top + inView + spare)
        && kept.last - kept.first <= inView + 2 * WINDOW_BUFFER_ROWS;
    if (stillCovers) return kept;
    mountedRows = { count, height, first: Math.max(0, top - WINDOW_BUFFER_ROWS),
                    last: Math.min(count, top + inView + WINDOW_BUFFER_ROWS) };
    return mountedRows;
}

// The window the panes are being drawn for. Row markup reads its position
// and the total from it.
let currentWindow = null;

function spacer(height) {
    return `<div class="${SPACER_CLASS}" style="height:${height}px" aria-hidden="true"></div>`;
}

function forgetDrawnRow(pane, index) {
    const slot = pane.indexes ? pane.indexes.indexOf(index) : -1;
    if (slot >= 0) pane.rows[slot] = null;
}

function canPatch(list, pane, view) {
    const kids = list.children;
    const lead = view.windowed ? 1 : 0;
    return !!pane.rows && pane.key === view.key && view.indexes.length > 0
        && !!kids && kids.length === view.indexes.length + lead * 2
        && !!kids[lead].classList && kids[lead].classList.contains("row-item");
}

function drawRows(list, pane, htmlFor, wireAll, wireOne) {
    const view = currentWindow = rowWindow();
    const fresh = view.indexes.map(htmlFor);
    const lead = view.windowed ? 1 : 0;

    const editing = inlineEditing && pane === drawn.right
        ? view.indexes.indexOf(scannedFiles.indexOf(inlineEditing)) : -1;
    const changed = [];
    const patchable = canPatch(list, pane, view);
    if (patchable) {
        for (let slot = 0; slot < fresh.length; slot++) {
            if (fresh[slot] !== pane.rows[slot] && slot !== editing) changed.push(slot);
        }
    }
    if (!patchable || changed.length > fresh.length * PATCH_LIMIT_SHARE) {
        list.innerHTML = view.windowed
            ? spacer(view.before) + fresh.join("") + spacer(view.after)
            : fresh.join("");
        wireAll();
        Object.assign(pane, { rows: fresh, key: view.key, indexes: view.indexes });
        inlineEditing = null;
        drawStats.full++;
        return;
    }
    for (const slot of changed) {
        const stale = list.children[slot + lead];
        const hadFocus = stale.contains(document.activeElement);
        stale.outerHTML = fresh[slot];
        const row = list.children[slot + lead];
        wireOne(row);
        if (hadFocus) row.focus();
        drawStats.rows++;
    }
    if (editing >= 0) fresh[editing] = null;       // drawn again when the editor closes
    Object.assign(pane, { rows: fresh, key: view.key, indexes: view.indexes });
}

function markFocusedRow() {
    if (focusedIdx === null || focusedIdx >= scannedFiles.length) return;
    leftList.querySelector(`.row-item[data-idx="${focusedIdx}"]`)?.classList.add("row-focused");
    rightList.querySelector(`.row-item[data-idx="${focusedIdx}"]`)?.classList.add("row-focused");
}

/* Mount the rows for where the panes are scrolled to now. Nothing about the
   review changed, so nothing else is recomputed. */
function redrawWindow() {
    if (!isWindowed() || !drawn.left.rows) return;
    drawRows(leftList, drawn.left, leftRowHtml, wireLeftRows, wireLeftRow);
    if (drawn.right.rows) drawRows(rightList, drawn.right, rightRowHtml, wireRightRows, wireRightRow);
    markFocusedRow();
    markRemapSource();
    measureRowHeight();
}

/* Either pane may be the one that was scrolled. The other is brought to the
   same place HERE, before the window is worked out: the frame-throttled sync
   below can skip a scroll event, and a pane left behind would be showing a
   spacer where its rows are — measured, with two scrolls inside one frame. */
function onPaneScroll(event) {
    if (!isWindowed() || !drawn.left.rows) return;
    const scrolled = event && event.target === rightList ? rightList : leftList;
    const other = scrolled === leftList ? rightList : leftList;
    if (other.scrollTop !== scrolled.scrollTop) other.scrollTop = scrolled.scrollTop;
    if (rowWindow().key !== drawn.left.key) redrawWindow();
}

/* A row's real height, from one that is mounted. A different answer than
   the one the window was laid out with means the spacers are wrong, so the
   window is drawn once more with the right one. */
function measureRowHeight() {
    const row = leftList.querySelector(".row-item");
    const height = row ? row.offsetHeight : 0;
    if (!height || height === measuredRowHeight) return;
    const assumed = rowHeight();
    measuredRowHeight = height;
    if (height !== assumed) redrawWindow();
}

function onViewportChange() {
    measuredRowHeight = null;
    redrawWindow();
}

/* Put a row on the page and in view. In a windowed pane the row may not be
   mounted at all, so the panes are scrolled to where it is and drawn there;
   after this the row can be focused, edited or pointed at. */
function revealRow(idx, block = "nearest") {
    if (!isWindowed()) {
        leftList.querySelector(`.row-item[data-idx="${idx}"]`)?.scrollIntoView({ block });
        return;
    }
    const at = (visibleRows().position.get(idx) || 0) - 1;
    if (at < 0) return;
    const height = rowHeight(), view = viewportHeight(), current = leftList.scrollTop || 0;
    const top = at * height;
    let target = current;
    if (block === "center") target = top - (view - height) / 2;
    else if (top < current) target = top;
    else if (top + height > current + view) target = top + height - view;
    leftList.scrollTop = rightList.scrollTop = Math.max(0, Math.round(target));
    redrawWindow();
}

/* Where a row stands among the rows that are shown, and how many there are:
   with only a window of them mounted, counting the elements says nothing. */
function ariaPosition(i) {
    const at = currentWindow && currentWindow.position.get(i);
    return at ? `aria-posinset="${at}" aria-setsize="${currentWindow.total}"` : "";
}

function onLeftTick(e) {
    const idx = parseInt(e.target.dataset.idx);
    if (e.target.checked) selectedSet.add(idx);
    else selectedSet.delete(idx);
    approveByTick(idx, e.target.checked);
    schedulePlanRefresh();
    e.target.closest(".row-item")?.classList.toggle("row-dim", !e.target.checked);
    // The box and the dimming were changed in place: what is on screen is
    // no longer what was drawn, so the next render compares against nothing.
    forgetDrawnRow(drawn.left, idx);
    updateFooter();
}

function wireLeftRow(row) {
    row.querySelector('input[type="checkbox"]')?.addEventListener("change", onLeftTick);
    // Row click → set keyboard focus (ignore checkbox clicks)
    row.addEventListener("click", e => {
        if (e.target.tagName === "INPUT") return;
        focusRow(parseInt(row.dataset.idx));
    });
}

function wireLeftRows() {
    leftList.querySelectorAll('input[type="checkbox"]').forEach(cb =>
        cb.addEventListener("change", onLeftTick));
    leftList.querySelectorAll(".row-item[data-idx]").forEach(el => {
        el.addEventListener("click", e => {
            if (e.target.tagName === "INPUT") return;
            focusRow(parseInt(el.dataset.idx));
        });
    });
}

function wireRightRow(row) {
    // Row click → set keyboard focus
    row.addEventListener("click", e => {
        if (e.target.closest(".row-edit-btn")) return;
        focusRow(parseInt(row.dataset.idx));
    });
}

function wireRightRows() {
    rightList.querySelectorAll(".row-item[data-idx]").forEach(wireRightRow);
}

function leftRowHtml(i) {
    const f = scannedFiles[i];
    const checked = selectedSet.has(i) ? "checked" : "";
    const dimCls = selectedSet.has(i) ? "" : " row-dim";
    const sizeTag = f.size ? `<span class="tag tag-size" title="File size">${fmt(f.size)}</span>` : "";
    const musicTag = f.media_type === "music" ? `<span class="tag music" title="Audio file — matches via MusicBrainz">♪</span>` : "";
    // Detection details (type, SxE, quality) live in the row tooltip and
    // the "View metadata" dialog; rows stay clean: checkbox + name + size.
    const tip = [f.path,
                 f.media_type === "series" ? "TV" : f.media_type === "movie" ? "Film" : f.media_type === "music" ? "Music" : "",
                 f.season != null ? `S${String(f.season).padStart(2,"0")}E${String(f.episode).padStart(2,"0")}` : "",
                 f.video_format || ""].filter(Boolean).join("  ·  ");

    return `<div class="row-item${rowHiddenCls(i)}${dimCls}" data-idx="${i}" draggable="true"
                  role="option" tabindex="-1" aria-selected="${selectedSet.has(i)}"
                  ${ariaPosition(i)}
                  aria-label="${esc(f.filename)}"
                  data-on-mouseenter="hoverRow ${i}" data-on-mouseleave="unhoverRow ${i}"
                  data-on-contextmenu="showContextMenu event ${i} left"
                  data-on-dragstart="dragStart event ${i} left"
                  data-on-dragover="dragOver event ${i} left"
                  data-on-drop="drop event ${i} left"
                  data-on-dragend="dragEnd event">
        <div class="row-cb"><input type="checkbox" ${checked} data-idx="${i}" aria-label="Select ${esc(f.filename)}"></div>
        <span class="row-text original" title="${esc(tip)}">${esc(f.filename)}</span>
        <div class="row-tags">${musicTag}${sizeTag}</div>
    </div>`;
}

function renderLeft() {
    visibleCache = null;
    leftCount.textContent = scannedFiles.length;

    if (scannedFiles.length === 0) {
        // Build-aware hint: the desktop app has a native picker reaching $HOME,
        // while Docker users browse their mounted volumes.
        const hint = isElectron
            ? "or click Browse to choose a folder or files"
            : "or enter a folder path above, or click Browse, then Scan";
        drawn.left.rows = null;
        leftList.innerHTML = `
            <div class="drop-zone active" id="drop-zone">
                <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.2" opacity="0.25">
                    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
                    <polyline points="17 8 12 3 7 8"/>
                    <line x1="12" y1="3" x2="12" y2="15"/>
                </svg>
                <p>Drop media files here</p>
                <p class="drop-hint">${hint}</p>
            </div>`;
        return;
    }

    drawRows(leftList, drawn.left, leftRowHtml, wireLeftRows, wireLeftRow);
    markFocusedRow();        // the highlight is not part of a row's markup
    measureRowHeight();

    updateFooter();
}

/* ─── Render Right Pane (New Names) ───────────────────────── */
const ICON_OK   = `<svg class="ric ok" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" aria-label="High confidence"><path d="M20 6 9 17l-5-5"/></svg>`;
const ICON_REV  = `<svg class="ric rev" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-label="Needs review"><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/></svg>`;
const ICON_NONE = `<svg class="ric none" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-label="No match"><circle cx="12" cy="12" r="10"/><path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3"/><path d="M12 17h.01"/></svg>`;
const PENCIL_SVG = `<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>`;

function rightRowHtml(i) {
    const m = matchResults[i];
    // Show file size on every result row — matched OR not — so duplicates can
    // be compared and the right copy kept. Source: scannedFiles[i].size (already
    // returned by /api/scan and /api/scan-batch).
    const fsize = scannedFiles[i]?.size;
    const sizeTag = fsize ? `<span class="tag tag-size" title="File size">${fmt(fsize)}</span>` : "";

    /* ── Not yet attempted (scan done, match not run) ── */
    if (!m) {
        return `<div class="row-item${rowHiddenCls(i)}" data-idx="${i}"
                      data-on-mouseenter="hoverRow ${i}" data-on-mouseleave="unhoverRow ${i}"
                      data-on-contextmenu="showContextMenu event ${i} right"
                      data-on-dblclick="startInlineEdit ${i}">
            <span class="row-text unmatched">—</span>
            <div class="row-tags">${sizeTag}</div>
            <button class="row-edit-btn" title="Set name manually (double-click or F2)"
                    data-on-click="stop startInlineEdit ${i}">${PENCIL_SVG}</button>
        </div>`;
    }

    /* ── Auto-matched or manually named ── */
    if (m.matched) {
        const isManual = !!m.manual;
        // Status icon replaces the old %-score tag: check = high confidence
        // or manual, triangle = needs review. Exact score + per-metric
        // breakdown remain in the right-click "View metadata" dialog.
        const isHigh = !needsReview(m);
        const icon = isHigh && !m.execution_error ? ICON_OK : ICON_REV;
        const manualTag = isManual ? `<span class="tag manual">manual</span>` : "";

        // For rename (in-place) show only the filename, not the full template path
        const displayName = elAction.value === "rename"
            ? (m.new_name || "")
            : (m.preview || m.new_name || "");

        // Rich tooltip: full path + matched show/episode metadata
        let tip = m.new_path || displayName;
        if (!isManual && m.metadata?.show) {
            tip += `\n${m.metadata.show} • S${String(m.metadata.season||0).padStart(2,"0")}E${String(m.metadata.episode||0).padStart(2,"0")}`;
            if (m.metadata.title) tip += ` • ${m.metadata.title}`;
        } else if (!isManual && m.metadata?.title) {
            tip += `\n${m.metadata.title}${m.metadata.year ? " (" + m.metadata.year + ")" : ""}`;
        }
        tip += `\nConfidence: ${Math.round(m.score * 100)}%`;
        if (!isHigh) tip += `\n${reviewNote(m)}`;
        // The server's own sentence, when it has one (both years of a
        // conflict, for instance) — on a pick as well as on a hold.
        if (m.reason) tip += `\n${m.reason}`;
        if (m.runner_up && m.runner_up.name) tip += `\n${runnerUpNote(m.runner_up)}`;
        if (m.show_evidence) tip += `\n${showEvidenceNote(m.show_evidence)}`;
        if (m.execution_error) tip += `\nLast attempt: ${m.execution_error}`;

        return `<div class="row-item${rowHiddenCls(i)}" data-idx="${i}" draggable="true"
                      data-on-mouseenter="hoverRow ${i}" data-on-mouseleave="unhoverRow ${i}"
                      data-on-contextmenu="showContextMenu event ${i} right"
                      data-on-dragstart="dragStart event ${i} right"
                      data-on-dragover="dragOver event ${i} right"
                      data-on-drop="drop event ${i} right"
                      data-on-dragend="dragEnd event"
                      data-on-dblclick="startInlineEdit ${i}">
            ${icon}
            <span class="row-text newname" title="${esc(tip)}">${esc(displayName)}</span>
            <div class="row-tags">
                ${manualTag}
                ${m.execution_error ? `<span class="tag" title="${esc(m.execution_error)}">Retry: ${esc(m.execution_error)}</span>` : ""}
                ${m.plan_error ? `<span class="tag tag-held" title="${esc(m.plan_error)}">Held</span>` : ""}
                ${sizeTag}
                <button class="row-edit-btn" title="Edit name (double-click or F2)"
                        data-on-click="stop startInlineEdit ${i}">${PENCIL_SVG}</button>
            </div>
        </div>`;
    }

    /* ── Match attempted, failed → prominent edit CTA ── */
    return `<div class="row-item row-unmatched-cta${rowHiddenCls(i)}" data-idx="${i}"
                  data-on-mouseenter="hoverRow ${i}" data-on-mouseleave="unhoverRow ${i}"
                  data-on-contextmenu="showContextMenu event ${i} right"
                  data-on-dblclick="startInlineEdit ${i}">
        ${ICON_NONE}
        <span class="row-text unmatched" title="${esc(m.reason || "")}">${esc(m.reason || "No match — name manually")}</span>
        <div class="row-tags">${sizeTag}</div>
        <button class="row-edit-btn row-edit-btn-cta" title="Name this file manually"
                data-on-click="stop startInlineEdit ${i}">${PENCIL_SVG} Edit</button>
    </div>`;
}

function renderRight() {
    // A plan can change a filtered name in place without a left-pane render.
    if (paneFilterText || viewFilter !== "all") {
        const previous = visibleCache?.visible;
        visibleCache = null;
        const { visible } = visibleRows();
        if (drawn.left.rows && (!previous || previous.length !== visible.length ||
                previous.some((index, at) => index !== visible[at]))) renderLeft();
    }
    const matched = matchResults.filter(r => r && r.matched).length;
    rightCount.textContent = matched;

    if (matchResults.every(r => r === null)) {
        drawn.right.rows = null;
        inlineEditing = null;
        rightList.innerHTML = `<div class="empty-right"><p>Click <strong>Match</strong> to look up metadata</p><p class="drop-hint" style="margin-top:6px">Right-click or press F2 to name files manually</p></div>`;
        return;
    }

    drawRows(rightList, drawn.right, rightRowHtml, wireRightRows, wireRightRow);
    markFocusedRow();

    updateFooter();
}

/* ─── Context menu ─────────────────────────────────────────── */
let contextMenu = null;
// Row the open menu refers to. Items carry only a data-act marker and the
// dispatcher below reads these — no filename or path ever travels through an
// HTML attribute (esc() doesn't escape quotes, so inline onclick with a
// quoted path broke — and was attribute-injectable — for names like
// "Ocean's Eleven"; same bug class the results modal fixed with listeners).
let menuRow = null;

function createContextMenu() {
    const menu = document.createElement("div");
    menu.className = "context-menu glass-panel";
    menu.setAttribute("role", "group");
    menu.setAttribute("aria-label", "File actions");
    menu.style.display = "none";
    // ONE delegated listener for every menu item, bound once at creation —
    // innerHTML rebuilds on each open can never detach it.
    menu.addEventListener("click", e => {
        const item = e.target.closest("[data-act]");
        if (!item || item.classList.contains("ctx-disabled")) return;
        const act = item.dataset.act;
        const ctxIdx = hideContextMenu(true);
        if (ctxIdx < 0) return;
        const f = scannedFiles[ctxIdx];
        switch (act) {
            case "remove": R.removeFile(ctxIdx); break;
            case "copy":   if (f) R.copyPath(f.path, e); break;
            case "reveal": R.showInFolder(ctxIdx); break;
            case "search": R.searchMetadata(ctxIdx); break;
            case "release": R.chooseRelease(ctxIdx); break;
            case "identify": R.identifyFromAudio(ctxIdx); break;
            case "inspect": R.inspectMedia(ctxIdx); break;
            case "edit":   R.startInlineEdit(ctxIdx); break;
            case "meta":   R.showMetadata(ctxIdx); break;
            case "clear":  R.clearManual(ctxIdx); break;
            case "shift":  R.shiftEpisodes(ctxIdx); break;
            case "by-title": R.matchByEpisodeTitle(ctxIdx); break;
            case "order":  R.episodeOrder(ctxIdx); break;
            case "episode": R.chooseEpisode(ctxIdx); break;
            case "relookup": R.lookUpAgain(ctxIdx); break;
        }
    });
    document.body.appendChild(menu);
    return menu;
}

/* Shift every episode number in one detection group.

   Anime rips use ABSOLUTE numbering ("Show - 105.mkv"), and some packs start
   at E00: the whole season lands on the wrong episode, and the only fix today
   is editing 24 rows by hand. The backend already honours per-file
   season/episode (MatchRequest.files), so this rewrites them and re-matches —
   no backend change at all. */
async function shiftEpisodes(idx) {
    if (activeJob) return;
    const anchor = scannedFiles[idx];
    if (!anchor) return;
    const groupKey = anchor.clean_name;
    const meta = matchResults[idx]?.metadata;
    if (!meta?.show_id || !meta.datasource) return R.searchMetadata(idx);
    const context = { datasource: meta.datasource, show_id: String(meta.show_id) };
    const group = orderRowIndexes(context).map(i => scannedFiles[i]).filter(f =>
        sameMatchGroup(f, anchor) && typeof f.episode === "number");
    const current = reviewGuard();
    if (!group.length) {
        status("No episode numbers to shift in this group");
        hideStatusLater(2500);
        return;
    }

    const lowest = Math.min(...group.map(f => f.episode));
    const highest = Math.max(...group.map(f => f.episode_end ?? f.episode));
    const answer = await promptDialog(`Shift ${group.length} episode(s) of "${groupKey}"`, [
        { name: "offset", label: "Episode offset", placeholder: "-100",
          hint: `Currently E${lowest}–E${highest}. Use -${lowest - 1} to start at E1.` },
        { name: "season", label: "Season (leave empty to keep)", placeholder: "" },
    ], { okText: "Shift & re-match" });
    if (!answer || !current()) return;

    const offset = parseInt(answer.offset, 10);
    if (!Number.isFinite(offset)) {
        status("Offset must be a whole number, e.g. -100");
        hideStatusLater(3000);
        return;
    }
    let season = null;
    if (answer.season !== "") {
        season = parseInt(answer.season, 10);
        if (!Number.isFinite(season) || season < 0) {
            status("Season must be a whole number (0 = specials)");
            hideStatusLater(3000);
            return;
        }
    }
    // Checked BEFORE anything is written: a partially-applied shift would
    // leave the group in a state the user cannot reason about.
    if (lowest + offset < 1) {
        status(`Offset would produce episode ${lowest + offset} — nothing changed`);
        hideStatusLater(3500);
        return;
    }

    const changes = new Map();
    group.forEach(file => {
        const f = { ...file };
        changes.set(file, f);
        f.episode += offset;
        if (typeof f.episode_end === "number") f.episode_end += offset;
        if (season !== null) f.season = season;
        // Absolute numbering is what made the file wrong; keep it from
        // out-voting the numbers we just set.
        f.absolute = null;
        // The group is being re-evaluated from scratch — an earlier pinned
        // pick should not survive a renumbering.
        f.pinned = false;
    });

    status(`Shifted ${group.length} file(s) by ${offset >= 0 ? "+" : ""}${offset}` +
           (season !== null ? ` into season ${season}` : "") + " — re-matching…");
    return rematchShow({ ...context, files: group }, changes);
}

function showContextMenu(e, idx, pane) {
    e.preventDefault();
    focusRow(idx); // focus the right-clicked row so DEL works for the next one
    if (!contextMenu) contextMenu = createContextMenu();
    menuRow = rowGuard(idx);

    const f = scannedFiles[idx];
    const m = matchResults[idx];

    let html = `<button type="button" class="ctx-item ctx-delete" data-act="remove"><span>🗑 Remove from list</span><kbd>Del</kbd></button>`;
    html += `<div class="ctx-sep"></div>`;
    if (pane !== "right" && f) {
        html += `<button type="button" class="ctx-item" data-act="copy">📋 Copy path</button>`;
        // "Show in folder" works only on desktop (Electron exposes shell). In
        // Docker/browser there is no OS file manager to reveal into, so it stays
        // disabled rather than silently doing nothing.
        if (canShowInFolder) {
            html += `<button type="button" class="ctx-item" data-act="reveal">📁 Show in folder</button>`;
        } else {
            html += `<button type="button" class="ctx-item ctx-disabled" disabled title="Available in the desktop app">📁 Show in folder</button>`;
        }
    }
    if (pane !== "left") {
        // Music does not use the TV/movie search — /api/search is tv|movie —
        // and what a music row actually needs is the EDITION, which decides
        // the album artist and the disc layout.
        if (f && f.media_type === "music") {
            html += `<button type="button" class="ctx-item" data-act="release">💿 Choose release…</button>`;
            html += `<button type="button" class="ctx-item" data-act="identify">🎧 Identify from audio…</button>`;
        } else {
            html += `<button type="button" class="ctx-item" data-act="search">🔍 Search metadata…</button>`;
        }
        // What the FILE says, as opposed to what its name says. Offered for
        // anything with media in it, which is every row in this pane.
        html += `<button type="button" class="ctx-item" data-act="inspect">📊 Inspect media…</button>`;
        html += `<button type="button" class="ctx-item" data-act="edit"><span>✏ Edit name manually</span><kbd>F2</kbd></button>`;
        if (m && m.matched && !m.manual) {
            html += `<button type="button" class="ctx-item" data-act="meta">ℹ️ View metadata</button>`;
        }
        if (m && m.matched && m.manual) {
            html += `<button type="button" class="ctx-item" data-act="clear">↺ Clear manual name</button>`;
        }
        // Only for series files that actually carry an episode number — the
        // whole group is renumbered, so it is a group action shown on a row.
        if (f && f.media_type === "series" && typeof f.episode === "number") {
            html += `<div class="ctx-sep"></div>`;
            html += `<button type="button" class="ctx-item" data-act="shift">↔ Shift episode numbers…</button>`;
            if (m?.title_evidence?.points_to) {
                html += `<button type="button" class="ctx-item" data-act="by-title">Use the episode its title names (${esc(m.title_evidence.points_to_title || "")})</button>`;
            }
        }
        // Named from an earlier confirmed rename, without asking a
        // provider. This asks again.
        if (m?.reused) {
            html += `<button type="button" class="ctx-item" data-act="relookup">↻ Look up again (remembered ${esc((m.reused.saved || "").slice(0, 10))})</button>`;
        }
        // One file, one episode: the fix for a single wrong number, where
        // Shift would move the whole group.
        if (f && f.media_type !== "music" && (f.media_type === "series" || f.correction
                                               || m?.show_context?.show_id || m?.metadata?.show_id)) {
            const from = m?.corrected?.detected;
            html += `<button type="button" class="ctx-item" data-act="episode">🎯 Choose episode…${from ? ` (now corrected from ${esc(from)})` : ""}</button>`;
        }
        // An order belongs to a provider SHOW, so it can only be offered once
        // this row has been matched to one.
        if (m && m.matched && m.metadata && m.metadata.show_id) {
            html += `<button type="button" class="ctx-item" data-act="order">🔢 Episode order…</button>`;
        }
    }

    contextMenu.innerHTML = html;
    contextMenu.style.display = "block";
    const anchor = leftList.querySelector(`.row-item[data-idx="${idx}"]`)?.getBoundingClientRect?.();
    const x = e.clientX ?? anchor?.left ?? 0;
    const y = e.clientY ?? anchor?.bottom ?? 0;
    // Pointer and row coordinates are viewport pixels. CSS zoom scales
    // both the fixed offsets and the scrollable menu's available space.
    const scale = contextMenu.currentCSSZoom || 1;
    const width = window.innerWidth / scale, height = window.innerHeight / scale;
    contextMenu.style.maxHeight = height + "px";
    contextMenu.style.maxWidth = width + "px";
    contextMenu.style.minWidth = Math.min(190, width) + "px";
    contextMenu.style.left = Math.max(0, Math.min(x / scale, width - contextMenu.offsetWidth)) + "px";
    contextMenu.style.top = Math.max(0, Math.min(y / scale, height - contextMenu.offsetHeight)) + "px";
    contextMenu.scrollTop = 0;
    contextMenu.querySelectorAll("button[data-act]")[0].focus();
    document.addEventListener("click", dismissRowMenu);
}

function dismissRowMenu(e) {
    if (!contextMenu.contains(e.target)) hideContextMenu();
}

function hideContextMenu(restore = false) {
    if (!menuRow) return -1;
    const idx = menuRow();
    menuRow = null;
    document.removeEventListener("click", dismissRowMenu);
    contextMenu.style.display = "none";
    if (idx < 0 || rowHiddenCls(idx)) return -1;
    if (restore) {
        revealRow(idx);
        focusRow(idx);
        leftList.querySelector(`.row-item[data-idx="${idx}"]`)?.focus();
    }
    return idx;
}

function rowMenuKey(e) {
    // Let the browser activate buttons once on Enter or Space.
    if (e.key === "Enter" || e.key === " ") return;
    if (e.key === "Escape") {
        e.preventDefault();
        hideContextMenu(true);
        return;
    }
    const items = [...contextMenu.querySelectorAll("button[data-act]")];
    const current = items.indexOf(document.activeElement);
    let next;
    switch (e.key) {
        case "Home": next = 0; break;
        case "End": next = items.length - 1; break;
        case "ArrowUp": next = current - 1; break;
        case "ArrowDown": next = current + 1; break;
        case "Tab": next = current + (e.shiftKey ? -1 : 1); break;
        default: return;
    }
    e.preventDefault();
    items[(next + items.length) % items.length].focus();
}

/* ─── Saved review sessions — FEAT-001 ─────────────────────────────
   The scan and the match are repeatable; the review is not. Every manual
   correction, remap, hand-written name and selection decision lived in three
   arrays and died with the tab. These save and restore that work, and
   NOTHING here executes anything: resuming fills the review, and any file
   that moved or changed since the save comes back held. */

function reviewSnapshot(name) {
    return {
        name,
        files: scannedFiles,
        matches: matchResults,
        // Paths, not indices: an index stops meaning anything the moment a
        // row is removed, and the selection is the decision least worth
        // corrupting.
        selected: scannedFiles.filter((_, i) => selectedSet.has(i)).map(f => f.path),
        settings: {
            template: elTemplate.value,
            action: elAction.value,
            destination: elDest?.value.trim() || "",
            datasource: elSource.value,
            subfolders: !!(elRecursive && elRecursive.checked),
            include_extras: !!(elIncludeExtras && elIncludeExtras.checked),
            write_sidecars: !!(elWriteSidecars && elWriteSidecars.checked),
        },
    };
}

async function saveReview() {
    if (activeJob || scannedFiles.length === 0) return;
    const answer = await promptDialog("Save this review", [{
        name: "name", label: "Name",
        value: Path.basename(elScanPath.value.trim()) || "Review",
        hint: "Saving again under the same name replaces it.",
    }]);
    if (!answer || !answer.name) return;

    try {
        const saved = await api("/api/sessions", {
            method: "POST",
            body: JSON.stringify(reviewSnapshot(answer.name)),
        });
        statusDone(`Saved "${saved.name}" — ${saved.counts.files} file(s), ${saved.counts.selected} selected`);
    } catch (err) {
        statusDone("Could not save the review: " + err.message);
    }
}

/* The plan half of the review menu: a document in, a document out. */
function planActionsHtml() {
    return `<div style="display:flex;gap:8px;align-items:center;padding-bottom:10px;border-bottom:1px solid var(--border)">
        <button class="glass-btn" id="plan-export" ${scannedFiles.length === 0 ? "disabled" : ""}
                title="Write this review to a file you can review or run elsewhere">Export plan…</button>
        <button class="glass-btn" id="plan-import"
                title="Read a plan made here or on another machine">Import plan…</button>
        <span style="font-size:11px;color:var(--txt3);flex:1">A plan is portable: it stores paths relative to a folder you name.</span>
    </div>`;
}

function wirePlanActions() {
    $id("plan-export")?.addEventListener("click", exportPlan);
    $id("plan-import")?.addEventListener("click", importPlan);
}

async function showSavedReviews() {
    if (activeJob) return;
    modalTitle.textContent = "Reviews";
    modalBody.innerHTML = `<div style="text-align:center;padding:14px;color:var(--txt3)"><span class="spinner"></span></div>`;
    openModal();
    const dialog = modalGen;

    let data;
    try {
        data = await api("/api/sessions");
    } catch (err) {
        if (dialog !== modalGen) return;
        modalBody.innerHTML = `<p class="browse-error">${esc(err.message)}</p>`;
        return;
    }
    if (dialog !== modalGen) return;
    const saved = data.sessions || [];
    if (!saved.length) {
        modalBody.innerHTML = planActionsHtml() + `
            <p style="color:var(--txt2);font-size:12px;line-height:1.6;margin-top:12px">
                No saved reviews yet. Scan and match a batch, make your corrections,
                then use <strong>Save review</strong> — it keeps your selections and
                manual names so you can stop and come back.
            </p>
            <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
                <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button>
            </div>`;
        wirePlanActions();
        return;
    }

    window._savedReviews = saved;
    let html = planActionsHtml();
    html += `<p style="color:var(--txt2);font-size:12px;margin:12px 0 10px">
        Resuming replaces what is on screen now. Nothing is renamed — files that
        moved or changed since the save come back held.</p>`;
    html += `<div class="candidate-list">`;
    saved.forEach((session, si) => {
        const when = new Date((session.saved_at || 0) * 1000).toLocaleString();
        const counts = session.counts || {};
        const facts = [`${counts.files || 0} file${counts.files === 1 ? "" : "s"}`,
                       `${counts.matched || 0} matched`,
                       `${counts.selected || 0} selected`, when].join("  ·  ");
        html += `<div class="candidate-item">
            <div style="flex:1;min-width:0">
                <div style="font-weight:500;font-size:12px;color:var(--txt)">${esc(session.name)}</div>
                <div style="font-size:10px;color:var(--txt3);margin-top:3px">${esc(facts)}</div>
            </div>
            <button class="glass-btn session-resume" data-si="${si}"
                    style="padding:4px 12px;font-size:11px">Resume</button>
            <button class="glass-btn session-delete" data-si="${si}"
                    style="padding:4px 10px;font-size:11px">Delete</button>
        </div>`;
    });
    modalBody.innerHTML = html + `</div>`;
    wirePlanActions();
    modalBody.querySelectorAll(".session-resume").forEach(button =>
        button.addEventListener("click", () => R.resumeReview(Number(button.dataset.si))));
    modalBody.querySelectorAll(".session-delete").forEach(button =>
        button.addEventListener("click", () => R.deleteReview(Number(button.dataset.si))));
}

/* The one-time explanation before any audio-derived data leaves the machine.
   Said plainly, and only once: what is computed, what is sent, to whom, and
   what is NOT sent. Declining is a real answer — nothing happens. */
const AUDIO_LOOKUP_KEY = "cinesort.acoustidAccepted";

async function acceptedAudioLookup(file, current) {
    try {
        if (localStorage.getItem(AUDIO_LOOKUP_KEY) === "1") return true;
    } catch { /* storage disabled — ask every time, which is the safe side */ }

    const accepted = await confirmDialog(
        `Identify "${file.filename}" by its audio?\n\n` +
        "CineSort computes an acoustic fingerprint of the track on this machine, " +
        "then sends that fingerprint and the track's length to AcoustID to ask what it is.\n\n" +
        "The file itself is never uploaded, and neither is its name, its path or its tags. " +
        "A fingerprint cannot be turned back into audio.\n\n" +
        "AcoustID is a free, community-run service for non-commercial use. " +
        "Nothing is renamed until you pick a result.",
        { okText: "Identify", cancelText: "Cancel" });

    if (!accepted || !current()) return false;
    try { localStorage.setItem(AUDIO_LOOKUP_KEY, "1"); } catch { /* ask again next time */ }
    return true;
}

/* File tags beside filename evidence — FEAT-009.
   An audio file usually knows what it is, and the folders it sits in usually
   claim something too. CineSort prefers the tag, and this is where that
   choice is visible: both columns, with the disagreements marked, so a
   correction can be told from an overwrite. */
const MUSIC_EVIDENCE_FIELDS = [
    ["artist", "Artist"],
    ["album", "Album"],
    ["track", "Track"],
    ["title", "Title"],
];

function musicEvidenceHtml(file) {
    const tags = file.tags || null;
    const named = file.filename_evidence || null;
    if (!tags && !named) return "";
    const conflicts = new Set(file.tag_conflicts || []);

    let rows = "";
    for (const [key, label] of MUSIC_EVIDENCE_FIELDS) {
        const tagged = tags ? tags[key] : null;
        const fromName = named ? named[key] : null;
        if (tagged == null && fromName == null) continue;
        const clash = conflicts.has(key);
        rows += `<tr>
            <td style="padding:2px 8px 2px 0;color:var(--txt3)">${label}</td>
            <td style="padding:2px 8px 2px 0${clash ? ";color:var(--amber)" : ""}">${esc(tagged == null ? "—" : String(tagged))}</td>
            <td style="padding:2px 0;color:var(--txt3)">${esc(fromName == null ? "—" : String(fromName))}</td>
        </tr>`;
    }
    if (!rows) return "";

    const extra = [];
    if (tags) {
        if (tags.album_artist) extra.push(`Album artist: ${tags.album_artist}`);
        if (tags.disc) extra.push(`Disc ${tags.disc}${tags.disc_total ? ` of ${tags.disc_total}` : ""}`);
        if (tags.year) extra.push(`Year: ${tags.year}`);
        if (tags.musicbrainz_recording_id) extra.push("Carries a MusicBrainz recording ID");
    }

    let html = `<div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">`;
    html += `<div><strong>Evidence</strong></div>`;
    html += `<table style="width:100%;margin-top:6px;font-size:11px;border-collapse:collapse">
        <tr><td></td>
            <th style="text-align:left;padding:0 8px 4px 0;color:var(--txt3);font-weight:600">File tags</th>
            <th style="text-align:left;padding:0 0 4px;color:var(--txt3);font-weight:600">Filename</th></tr>
        ${rows}</table>`;
    if (conflicts.size) {
        html += `<div style="margin-top:6px;font-size:11px;color:var(--amber)">The tag was used where the two disagree (${[...conflicts].join(", ")}).</div>`;
    }
    if (extra.length) {
        html += `<div style="margin-top:6px;font-size:11px;color:var(--txt3)">${esc(extra.join("  ·  "))}</div>`;
    }
    return html + `</div>`;
}

/* ─── Sync hover between panes ────────────────────────────── */
/* One re-match against an explicitly picked id, for both the movie and the
   show pick. `body` carries the selected_* fields and the provider they
   belong to; `done` turns the answer into the status line. */
async function matchWithPick({ event, body, startingStatus, done }) {
    const filesToMatch = (window._pendingMatchFiles || [])
        .filter(f => scannedFiles.includes(f));
    if (!filesToMatch.length) return;
    const job = beginJob("match");
    if (!job) return;
    const snapshots = captureRows(filesToMatch);
    job.polling = true;
    if (event && event.target) {
        event.target.disabled = true;
        event.target.textContent = "Loading...";
    }
    closeModal();
    status(startingStatus, undefined, "match");


    try {
        const data = await jobRequest(job, "/api/match", {
            method: "POST",
            body: JSON.stringify({
                files: filesToMatch,
                template: elTemplate.value,
                output_dir: elDest?.value.trim() || null,
                // The group this answer is for; see queueSelections.
                selected_group: window._pendingSelectionGroup || null,
                ...body,
            }),
        });
        if (!ownsJob(job)) return;
        job.polling = false;

        // Select explicit picks, then apply any holds beyond name similarity.
        const applied = mergeMatches(data.results, snapshots, true, job.settings);
        const matched = data.results.filter(r => r.matched && applied.has(r.original)).length;
        renderLeft();   // reflect any rows the gate deselected
        renderRight();
        updateFooter();
        statusDone(done(matched, filesToMatch.length, data.results, applied));
    } catch (err) {
        if (ownsJob(job)) statusDone("Match failed: " + err.message);
    } finally {
        job.polling = false;
        finishJob(job);
    }

    if (job.gen !== sessionGen) return;
    delete window._pendingMatchFiles;
    delete window._pendingSelectionGroup;
    showNextSelection();
}

window.R = {
    // What markup may name in a data-on-<event> attribute (see
    // runDeclaredHandler). Nothing here is reached through an inline
    // on<event> attribute: the page's policy does not allow inline script.
    closeModal() { closeModal(); },
    hideMenu() { hideContextMenu(); },
    hoverRow(idx) {
        leftList.querySelector(`.row-item[data-idx="${idx}"]`)?.classList.add("peer-hover");
        rightList.querySelector(`.row-item[data-idx="${idx}"]`)?.classList.add("peer-hover");
    },
    unhoverRow(idx) {
        leftList.querySelector(`.row-item[data-idx="${idx}"]`)?.classList.remove("peer-hover");
        rightList.querySelector(`.row-item[data-idx="${idx}"]`)?.classList.remove("peer-hover");
    },
    showContextMenu,
    removeFile(idx) {
        removeSingleFile(idx);
    },
    focusRow,
    showInFolder(idx) {
        hideContextMenu();
        const f = scannedFiles[idx];
        if (!f || !canShowInFolder) return;
        window.electronAPI.showInFolder(f.path);
    },
    // Path-based variant for the Rename Results modal: scannedFiles is
    // already cleared after a successful rename, so an index can't be used —
    // the result rows carry the destination path directly.
    showInFolderPath(path) {
        if (!canShowInFolder || typeof path !== "string" || !path) return;
        window.electronAPI.showInFolder(path);
    },

    /* Inline conflict resolution (item 7) */
    async conflictSkip(ci, j) {
        if (activeJob?.kind === "rename") return;
        const c = _activeConflicts[ci];
        if (!c) return;
        const orig = c._origs[j];
        const idx = _findIdxByOriginal(orig);
        if (matchResults[idx]) delete matchResults[idx].replace_existing;
        if (idx >= 0) selectedSet.delete(idx);   // exclude from the rename batch
        renderLeft();
        await replanConflicts(`Skipped ${Path.basename(orig)}`);
    },
    /* Replace: accept this rename over the file already on disk. The existing
       file is MOVED aside by the backend (.replaced-<timestamp>), never
       deleted, and both moves land in one history batch so Undo restores the
       original layout. Marked on the match result so doRename carries it. */
    async conflictReplace(ci) {
        if (activeJob?.kind === "rename") return;
        const c = _activeConflicts[ci];
        if (!c || c.type !== "file_exists" || !c.replacement_review) return;
        const idx = _findIdxByOriginal(c.file);
        if (idx < 0) return;
        matchResults[idx].replace_existing = c.replacement_review;
        selectedSet.add(idx);            // Skip may have removed it earlier
        renderLeft();
        await replanConflicts(
            `Will replace ${Path.basename(c.destination)} — the existing file is kept as .replaced-…`);
    },
    /* Keep largest: one-click duplicate triage. Keeps the biggest known
       source SELECTED and deselects the rest (Skip's mechanism, applied in
       bulk) — smaller files stay in the list, unchecked, one click away from
       reversal. First wins ties, and the status says so. */
    async conflictKeepLargest(ci) {
        if (activeJob?.kind === "rename") return;
        const c = _activeConflicts[ci];
        if (!c || c.type !== "duplicate_destination") return;
        const known = c._origs
            .map(orig => _findIdxByOriginal(orig))
            .filter(idx => idx >= 0);
        if (known.length < 2) return;   // rows were removed meanwhile — nothing to triage
        let maxIdx = known[0];
        for (const idx of known) {
            if ((scannedFiles[idx].size || 0) > (scannedFiles[maxIdx].size || 0)) maxIdx = idx;
        }
        const tie = known.some(idx => idx !== maxIdx
            && (scannedFiles[idx].size || 0) === (scannedFiles[maxIdx].size || 0));
        for (const idx of known) {
            if (idx !== maxIdx) selectedSet.delete(idx);
        }
        renderLeft();
        await replanConflicts(
            `Kept largest: ${Path.basename(scannedFiles[maxIdx].path)}${tie ? " (tie — kept first)" : ""}`);
    },
    /* "Rename → (N)": the planner picks the first suffix that is free on disk
       AND not claimed by another selected row, so bumping every row of a
       three-way collision resolves it — (2), (3) — and an existing "(2)" is
       stepped over rather than landed on. */
    async conflictBump(ci, j) {
        if (activeJob?.kind === "rename") return;
        const c = _activeConflicts[ci];
        if (!c) return;
        const idx = _findIdxByOriginal(c._origs[j]);
        const m = matchResults[idx];
        if (!m) return;
        delete m.replace_existing;
        m.unique = true;
        await replanConflicts(null);
        if (m.new_name) status(`Renamed to ${m.new_name}`);
    },
    copyPath(path, e) {
        e?.stopPropagation();
        navigator.clipboard.writeText(path).then(() => {
            status("Copied to clipboard");
            hideStatusLater(1500);
        });
    },
    clearManual(idx) {
        if (activeJob?.kind === "rename") return;
        if (!matchResults[idx]?.manual) return;
        matchResults[idx] = null;
        renderRight();
        updateFooter();
    },
    showMetadata(idx) {
        const m = matchResults[idx];
        if (!m || !m.matched) return;
        
        modalTitle.textContent = "Metadata";
        let html = `<div style="line-height:1.8;color:var(--txt2);font-size:12px">`;

        // Identity block: the fields that answer "is this the right match?".
        // Built separately so it can sit beside the poster when one exists.
        let idFields = "";
        if (m.metadata?.show) {
            idFields += `<div><strong>Show:</strong> ${esc(m.metadata.show)}</div>`;
            idFields += `<div><strong>Season:</strong> ${m.metadata.season} <strong>Episode:</strong> ${m.metadata.episode}</div>`;
            if (m.metadata.title) idFields += `<div><strong>Title:</strong> ${esc(m.metadata.title)}</div>`;
        } else if (m.metadata?.title) {
            idFields += `<div><strong>Title:</strong> ${esc(m.metadata.title)}</div>`;
            if (m.metadata.year) idFields += `<div><strong>Year:</strong> ${m.metadata.year}</div>`;
        }
        // Episode synopsis / movie plot — providers sent it, show it where
        // the user verifies the match.
        if (m.metadata?.overview) {
            idFields += `<div style="font-size:11px;color:var(--txt3);margin-top:4px;line-height:1.5">${esc(m.metadata.overview)}</div>`;
        }
        // Which provider supplied the match — "(fallback)" when the selected
        // source found nothing and the other TV source stepped in. Labeled
        // "Metadata source" because "Source" below is the release tag (BluRay…).
        if (m.metadata?.datasource) {
            idFields += `<div><strong>Metadata source:</strong> ${esc(m.metadata.datasource.toUpperCase())}${m.metadata.fallback ? " (fallback)" : ""}</div>`;
        }
        const posterUrl = safeUrl(m.metadata?.poster);
        if (posterUrl) {
            // Same safeUrl()+esc() pattern the disambiguation/search dialogs use.
            html += `<div style="display:flex;gap:12px;align-items:flex-start">
                <img src="${esc(posterUrl)}" alt=""
                     style="width:92px;height:138px;object-fit:cover;border-radius:6px;flex-shrink:0;background:var(--surface-2)">
                <div style="flex:1;min-width:0">${idFields}</div>
            </div>`;
        } else {
            html += idFields;
        }

        const f = scannedFiles[idx];
        if (f) {
            html += `<div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">`;
            html += `<div><strong>Original:</strong> <code style="font-size:10px;color:var(--txt3)">${esc(f.filename)}</code></div>`;
            if (f.size) html += `<div><strong>Size:</strong> ${fmt(f.size)}</div>`;
            if (f.video_format) html += `<div><strong>Quality:</strong> ${f.video_format}</div>`;
            if (f.source) html += `<div><strong>Source:</strong> ${f.source}</div>`;
            if (f.group) html += `<div><strong>Group:</strong> ${f.group}</div>`;
            html += `</div>`;
            html += musicEvidenceHtml(f);
            html += technicalHtml(f);
        }
        
        html += `<div style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border)">`;
        html += `<div><strong>New path:</strong></div>`;
        html += `<code style="font-size:10px;color:var(--txt);display:block;margin-top:4px;word-break:break-all">${esc(m.new_path || "")}</code>`;
        html += `</div>`;
        
        if (m.reason) {
            html += `<div style="margin-top:12px;color:var(--amber);font-size:11px"><strong>Note:</strong> ${esc(m.reason)}</div>`;
        }
        html += `<div style="margin-top:12px;color:var(--txt3);font-size:11px"><strong>Match score:</strong> ${Math.round(m.score * 100)}%`;
        if (m.score < LOW_CONFIDENCE) html += ` <span style="color:var(--amber)">(low — review)</span>`;
        html += `</div>`;
        html += scoreBasisHtml(m);

        // Why this match was chosen — per-metric breakdown (item 7).
        if (Array.isArray(m.score_detail) && m.score_detail.length) {
            html += `<div style="margin-top:8px"><strong style="font-size:11px;color:var(--txt3)">Why this match</strong>`;
            html += `<table style="width:100%;margin-top:6px;font-size:11px;border-collapse:collapse">`;
            for (const c of m.score_detail) {
                const pct = Math.round(c.value * 100);
                const pos = c.value >= 0;
                const barColor = pos ? "var(--green)" : "var(--red)";
                const barW = Math.min(100, Math.abs(pct));
                html += `<tr>
                    <td style="color:var(--txt2);padding:2px 8px 2px 0;white-space:nowrap">${esc(c.label || c.metric)}</td>
                    <td style="width:100%">
                        <div style="background:var(--glass-hover);border-radius:3px;height:8px;overflow:hidden">
                            <div style="height:100%;width:${barW}%;background:${barColor}"></div>
                        </div>
                    </td>
                    <td style="color:var(--txt3);padding:2px 0 2px 8px;text-align:right;white-space:nowrap">${pct}% ·×${c.weight}</td>
                </tr>`;
            }
            html += `</table></div>`;
        }
        html += `</div>`;

        modalBody.innerHTML = html;
        openModal();
    },
    
    /* ─── Manual metadata search (wires the previously-dead /api/search) ── */
    /* Put a saved review back on screen. Fills the panes and stops — no
       scan, no match, no rename. */
    async resumeReview(si) {
        const session = (window._savedReviews || [])[si];
        if (activeJob || !session) return;
        const current = reviewGuard();

        let data;
        try {
            data = await api(`/api/sessions/${encodeURIComponent(session.id)}`);
        } catch (err) {
            if (!current()) return;
            statusDone("Could not resume that review: " + err.message);
            return;
        }
        if (!current()) return;
        delete window._savedReviews;
        closeModal();

        // A new session generation: anything still in flight from the review
        // being replaced cannot write into the one being restored.
        resetRemap();
        clearCapacity();
        sessionGen++;
        scannedFiles = data.files || [];
        matchResults = data.matches || [];
        clearReplacementReviews();
        const wanted = new Set(data.selected || []);
        selectedSet = new Set();
        scannedFiles.forEach((file, i) => {
            // A held row is not re-selected: it cannot be executed anyway,
            // and a checked box that Rename silently skips is a lie.
            if (wanted.has(file.path) && file.state === "ok" && !matchResults[i]?.stale) selectedSet.add(i);
        });
        applyConfidenceGate();
        focusedIdx = null;

        const settings = data.settings || {};
        if (settings.template) elTemplate.value = settings.template;
        if (settings.action && [...elAction.options].some(o => o.value === settings.action)) elAction.value = settings.action;
        if (settings.datasource && [...elSource.options].some(o => o.value === settings.datasource)) elSource.value = settings.datasource;
        if (elDest && typeof settings.destination === "string") elDest.value = settings.destination;
        if (elRecursive && typeof settings.subfolders === "boolean") elRecursive.checked = settings.subfolders;
        if (elIncludeExtras && typeof settings.include_extras === "boolean") elIncludeExtras.checked = settings.include_extras;
        if (elWriteSidecars && typeof settings.write_sidecars === "boolean") elWriteSidecars.checked = settings.write_sidecars;
        persistPrefs();
        updateActionUI();
        updateTemplatePreview();

        renderLeft();
        renderRight();
        updateFooter();
        planSucceeded();
        schedulePlanRefresh();
        statusDone(data.held
            ? `Resumed "${session.name}" — ${data.held} file(s) held for a fresh match`
            : `Resumed "${session.name}"`);
    },

    async deleteReview(si) {
        const session = (window._savedReviews || [])[si];
        if (!session) return;
        const current = reviewGuard();
        if (!await confirmDialog(`Delete the saved review "${session.name}"?`,
                                 { okText: "Delete", danger: true })) return;
        if (!current()) return;
        try {
            await api(`/api/sessions/${encodeURIComponent(session.id)}`, { method: "DELETE" });
        } catch (err) {
            if (!current()) return;
            statusDone("Could not delete that review: " + err.message);
            return;
        }
        if (!current()) return;
        showSavedReviews();
    },

    /* What a file actually is — FEAT-005.

       Everything else CineSort knows about a video came from its NAME.
       "Movie.2010.1080p.x265.mkv" says 1080p and x265 because somebody typed
       that, and quality replacement — which deletes one of two copies — has
       been comparing those claims. This reads the container instead, and
       keeps the two apart: a number from a file and a number from a filename
       are different kinds of evidence, and the useful case is disagreement. */
    async inspectMedia(idx) {
        if (activeJob) return;
        hideContextMenu();
        // The selection when there is one — inspecting a batch is the point
        // for a library you just acquired — otherwise the row you clicked.
        const picked = selectedSet.size > 1
            ? scannedFiles.filter((_, i) => selectedSet.has(i))
            : [scannedFiles[idx]].filter(Boolean);
        if (!picked.length) return;
        await showMediaProbe(picked);
    },

    /* Identify one track by its audio — FEAT-011.

       The last resort, and the only thing in CineSort that derives data from
       a file's CONTENT and sends it anywhere. So: one row, explicitly
       chosen; an explanation of what leaves the machine before the first
       one ever does; candidates for review, never an automatic rename; and
       nothing at all unless the user configured a key and has fpcalc. */
    async identifyFromAudio(idx) {
        if (activeJob) return;
        hideContextMenu();
        const f = scannedFiles[idx];
        if (!f) return;

        const dialog = modalGen, request = ++audioRequest, index = rowGuard(idx);
        const current = () => !activeJob && dialog === modalGen
            && request === audioRequest && index() >= 0;
        let capability;
        try {
            capability = await api("/api/music/identify");
        } catch (err) {
            if (!current()) return;
            statusDone("Could not check acoustic identification: " + err.message);
            return;
        }
        if (!current()) return;
        if (!capability.available) {
            modalTitle.textContent = "Identify From Audio";
            modalBody.innerHTML = `
                <p style="color:var(--txt2);font-size:12px;line-height:1.6">${esc(capability.reason)}</p>
                <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
                    <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button>
                </div>`;
            openModal();
            return;
        }

        if (!await acceptedAudioLookup(f, current) || !current()) return;
        await R.runIdentify(index());
    },

    async runIdentify(idx) {
        const f = scannedFiles[idx];
        if (!f) return;
        modalTitle.textContent = "Identify From Audio";
        modalBody.innerHTML = `
            <p style="color:var(--txt2);font-size:12px;margin-bottom:10px">
                Fingerprinting <code>${esc(f.filename)}</code> and asking AcoustID…
            </p>
            <div style="text-align:center;padding:14px;color:var(--txt3)"><span class="spinner"></span></div>`;
        openModal();
        const dialog = modalGen, index = rowGuard(idx), request = audioRequest;
        const current = () => dialog === modalGen && request === audioRequest && index() >= 0;

        let data;
        try {
            data = await api("/api/music/identify", {
                method: "POST",
                body: JSON.stringify({ files: [f] }),
            });
        } catch (err) {
            if (!current()) return;
            modalBody.innerHTML = `<p class="browse-error">${esc(err.message)}</p>
                <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
                    <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button>
                </div>`;
            return;
        }
        if (!current()) return;
        window._identifyCurrent = current;

        const row = (data.results || [])[0] || {};
        const candidates = row.candidates || [];
        window._identifyCandidates = candidates;
        window._identifyFile = f;

        if (!candidates.length) {
            modalBody.innerHTML = `
                <p style="color:var(--txt2);font-size:12px;line-height:1.6">
                    ${esc(row.error || "AcoustID does not know this recording.")}
                </p>
                <p style="color:var(--txt3);font-size:11px;margin-top:8px">
                    Nothing was changed. The name this row already had is untouched.
                </p>
                <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
                    <button class="glass-btn btn-scan" data-on-click="closeModal">Close</button>
                </div>`;
            return;
        }

        let html = `<p style="color:var(--txt2);font-size:12px;margin-bottom:10px">
            AcoustID matched <code>${esc(f.filename)}</code>${row.duration ? ` (${Math.round(row.duration)}s)` : ""}.
            Pick the recording to look up — nothing is renamed until you do.</p>`;
        html += `<div class="candidate-list">`;
        candidates.forEach((c, ci) => {
            const facts = [`${Math.round(c.score * 100)}% confidence`,
                           c.album,
                           c.sources ? `${c.sources} submission${c.sources === 1 ? "" : "s"}` : null,
                           "via AcoustID"].filter(Boolean).join("  ·  ");
            html += `<div class="candidate-item">
                <div style="flex:1;min-width:0">
                    <div style="font-weight:500;font-size:12px;color:var(--txt)">${esc(c.artist || "Unknown artist")} — ${esc(c.title || "Untitled")}</div>
                    <div style="font-size:10px;color:var(--txt3);margin-top:3px">${esc(facts)}</div>
                </div>
                <button class="glass-btn btn-primary identify-pick" data-ci="${ci}"
                        style="padding:4px 12px;font-size:11px">Use this</button>
            </div>`;
        });
        modalBody.innerHTML = html + `</div>`;
        modalBody.querySelectorAll(".identify-pick").forEach(button =>
            button.addEventListener("click", () => R.pickIdentified(Number(button.dataset.ci))));
    },

    /* Resolve a picked recording through the same MusicBrainz path a tagged
       file takes — the id is the answer, and /api/match knows what to do
       with one. */
    async pickIdentified(ci) {
        const candidate = (window._identifyCandidates || [])[ci];
        const f = window._identifyFile;
        if (activeJob || !candidate || !f || !window._identifyCurrent?.()) return;
        const requested = candidate.recording_id?.trim().toLowerCase();
        if (!requested) return statusDone("No recording ID. Use Match to search by text.");
        delete window._identifyCandidates;
        delete window._identifyFile;

        const job = beginJob("match");
        if (!job) return;
        const snapshots = captureRows([f]);
        job.polling = true;
        closeModal();
        status(`Matching ${candidate.artist} — ${candidate.title}…`, undefined, "match");

        try {
            const data = await jobRequest(job, "/api/match", {
                method: "POST",
                body: JSON.stringify({
                    files: [f],
                    datasource: elSource.value,
                    template: elTemplate.value,
                    output_dir: elDest?.value.trim() || null,
                    selected_recording_id: candidate.recording_id,
                }),
            });
            if (!ownsJob(job)) return;
            job.polling = false;
            const i = scannedFiles.indexOf(f);
            if (i < 0 || selectedSet.has(i) !== snapshots.get(f.path).selected
                    || !rowUnchanged(snapshots.get(f.path), i)
                    || JSON.stringify(job.settings) !== JSON.stringify(planSettings())) {
                return statusDone("The review changed. Nothing was applied.");
            }
            const row = data.results?.[0];
            if (data.results?.length !== 1 || row.original !== f.path || !row.matched || !row.new_path
                    || row.metadata?.recording_id?.toLowerCase() !== requested) {
                const why = row?.reason || "MusicBrainz did not confirm the selected recording.";
                return statusDone(`${why} Nothing changed. Use Match for a separate lookup.`);
            }
            const applied = mergeMatches([row], snapshots, true, job.settings);
            renderLeft();
            renderRight();
            updateFooter();
            statusDone(applied.has(f.path)
                ? `Named from AcoustID: ${candidate.artist} — ${candidate.title}`
                : "The row changed while identifying — nothing was applied");
        } catch (err) {
            if (ownsJob(job)) statusDone("Match failed: " + err.message);
        } finally {
            job.polling = false;
            finishJob(job);
        }
    },

    /* Choose which EDITION of an album these files are — FEAT-010.

       A recording search answers "what song is this"; it picks one of the
       thirty-nine OK Computers for you and never says which. The album
       artist, the track order and whether there is a disc 2 all come from
       the release, so this is where a collector decides. The whole album
       group moves together, and nothing outside it is touched. */
    async chooseRelease(idx, choice = null) {
        if (activeJob) return;
        hideContextMenu();
        const f = scannedFiles[idx];
        if (!f) return;

        modalTitle.textContent = "Choose Release";
        modalBody.textContent = "Finding album tracks…";
        openModal();
        const dialog = modalGen, gen = sessionGen;
        if (!choice) {
            const revision = reviewRevision();
            try {
                choice = await api("/api/music/release/members", {
                    method: "POST", body: JSON.stringify({ path: f.path,
                        files: scannedFiles.filter(file => file.media_type === "music") }),
                });
            } catch (err) {
                if (dialog === modalGen) modalBody.textContent = err.message;
                return;
            }
            if (dialog !== modalGen || revision !== reviewRevision()) return;
        }
        const paths = new Set(choice.files || []);
        const group = scannedFiles.filter(file => paths.has(file.path) && file.media_type === "music");
        if (paths.size !== choice.files?.length || !group.includes(f) || !sameReleasePaths(group.map(file => file.path), paths)) {
            modalBody.textContent = "Album membership changed. Choose the release again.";
            return;
        }
        const snapshots = captureRows(group), settings = planSettings();
        const question = releaseQuestion = { group, snapshots, settings, paths, request: 0 };
        question.current = mine => {
            if (releaseQuestion !== question || dialog !== modalGen || gen !== sessionGen
                    || mine !== question.request || activeJob
                    || JSON.stringify(settings) !== JSON.stringify(planSettings())) return false;
            const indices = new Map(scannedFiles.map((file, i) => [file, i]));
            return group.every(file => {
                const i = indices.get(file), before = snapshots.get(file.path);
                return i !== undefined && rowUnchanged(before, i) && before.selected === selectedSet.has(i);
            });
        };

        modalBody.innerHTML = `
            <p style="color:var(--txt2);font-size:12px;margin-bottom:10px">
                Pick the edition these ${group.length === 1 ? "file" : `${group.length} files`} belong to.
                The album artist, track order and disc layout come from it.
            </p>
            <div style="display:flex;gap:6px;align-items:center">
                <input type="text" id="release-artist" class="glass-input" style="flex:1"
                       value="${esc(choice.artist || "")}" spellcheck="false" placeholder="Artist…">
                <input type="text" id="release-album" class="glass-input" style="flex:1"
                       value="${esc(choice.album || "")}" spellcheck="false" placeholder="Album…">
                <button class="glass-btn btn-primary" id="release-go">Search</button>
            </div>
            <div id="release-results" style="margin-top:12px"></div>`;
        const artistEl = $id("release-artist"), albumEl = $id("release-album"),
              out = $id("release-results");
        artistEl.value = choice.artist || "";
        albumEl.value = choice.album || "";
        const run = async () => {
            if (!question.current(question.request)) return;
            const mine = ++question.request;
            question.plan = question.items = null;
            const album = albumEl.value.trim();
            if (!album) { albumEl.focus(); return; }
            out.innerHTML = `<div style="text-align:center;padding:14px;color:var(--txt3)"><span class="spinner"></span></div>`;
            let res;
            try {
                res = await api("/api/music/releases", {
                    method: "POST",
                    body: JSON.stringify({ artist: artistEl.value.trim() || null, album }),
                });
            } catch (err) {
                if (question.current(mine)) out.innerHTML = `<p class="browse-error">${esc(err.message)}</p>`;
                return;
            }
            if (question.current(mine)) show(res.results || []);
        };
        const show = items => {
            if (!items.length) {
                out.innerHTML = `<p style="text-align:center;padding:14px;color:var(--txt3);font-size:12px">No releases — adjust the artist or album and try again.</p>`;
                return;
            }
            question.items = items;
            const search = question.request;
            let html = `<div class="candidate-list">`;
            items.forEach((r, ri) => {
                const facts = [r.year, r.country, r.formats,
                               `${r.track_count} track${r.track_count === 1 ? "" : "s"}`,
                               r.disc_total > 1 ? `${r.disc_total} discs` : null,
                               r.status && r.status !== "Official" ? r.status : null]
                    .filter(Boolean).join("  ·  ");
                const note = r.disambiguation
                    ? `<div style="font-size:10px;color:var(--txt3);margin-top:3px">${esc(r.disambiguation)}</div>` : "";
                html += `<div class="candidate-item">
                    <div style="flex:1;min-width:0">
                        <div style="font-weight:500;font-size:12px;color:var(--txt)">${esc(r.title)} — ${esc(r.artist)}</div>
                        <div style="font-size:10px;color:var(--txt3);margin-top:3px">${esc(facts)}</div>
                        ${note}
                    </div>
                    <button class="glass-btn btn-primary release-pick" data-ri="${ri}"
                            style="padding:4px 12px;font-size:11px">Select</button>
                </div>`;
            });
            out.innerHTML = html + `</div>`;
            out.querySelectorAll(".release-pick").forEach(button =>
                button.addEventListener("click", () => {
                    if (question.current(search)) R.previewRelease(Number(button.dataset.ri), question);
                }));
        };

        $id("release-go").addEventListener("click", run);
        [artistEl, albumEl].forEach(el => el.addEventListener("keydown", e => {
            e.stopPropagation();
            if (e.key === "Enter") { e.preventDefault(); run(); }
        }));
        if (choice.editions?.length) show(choice.editions);
        else if (choice.album) await run();
        else albumEl.focus();
    },

    /* The disc/track table for a chosen edition, with each file placed on it.
       Shown BEFORE anything is applied: a mapping the app is unsure of is
       marked, because renaming the wrong track of a 27-track box set is not
       something you notice by looking at the result. */
    async previewRelease(ri, question = releaseQuestion) {
        const release = question?.items?.[ri];
        if (!release || !question.current(question.request)) return;
        const mine = ++question.request, files = question.group;
        question.plan = null;
        const out = $id("release-results");
        if (out) out.innerHTML = `<div style="text-align:center;padding:14px;color:var(--txt3)"><span class="spinner"></span></div>`;

        let data;
        try {
            data = await api("/api/music/release/apply", {
                method: "POST",
                body: JSON.stringify({
                    release_id: release.id,
                    files,
                    template: elTemplate.value,
                    output_dir: elDest?.value.trim() || null,
                }),
            });
        } catch (err) {
            if (question.current(mine)) out.innerHTML = `<p class="browse-error">${esc(err.message)}</p>`;
            return;
        }
        if (!question.current(mine)) return;
        if (data.release?.id !== release.id
                || !sameReleasePaths((data.results || []).map(r => r.original), question.paths)
                || !sameReleasePaths((data.mapping || []).map(r => r.path), question.paths)) {
            out.textContent = "The preview does not cover this album. Choose the release again.";
            return;
        }
        question.plan = data;

        let rows = "";
        for (const row of data.mapping) {
            const where = row.disc == null ? "—"
                : `${data.release.disc_total > 1 ? `Disc ${row.disc} · ` : ""}${row.position}`;
            rows += `<tr${row.needs_review ? ' style="color:var(--amber)"' : ""}>
                <td style="padding:3px 8px 3px 0;white-space:nowrap">${esc(where)}</td>
                <td style="padding:3px 8px 3px 0">${esc(row.title || "—")}</td>
                <td style="padding:3px 8px 3px 0;color:var(--txt3);word-break:break-all">${esc(row.filename)}</td>
                <td style="padding:3px 0;color:var(--txt3);white-space:nowrap">${esc(row.reason || "")}</td>
            </tr>`;
        }
        const review = data.needs_review;
        out.innerHTML = `
            <div style="font-size:12px;color:var(--txt);margin-bottom:6px">
                ${esc(data.release.title)} — ${esc(data.release.artist)}
                <span style="color:var(--txt3);font-size:11px">${esc([data.release.year, data.release.country, data.release.formats].filter(Boolean).join("  ·  "))}</span>
            </div>
            <div style="max-height:46vh;overflow:auto;border:1px solid var(--border);border-radius:6px;padding:8px">
                <table style="width:100%;font-size:11px;border-collapse:collapse">
                    <tr><th style="text-align:left;padding:0 8px 4px 0;color:var(--txt3)">Track</th>
                        <th style="text-align:left;padding:0 8px 4px 0;color:var(--txt3)">Title</th>
                        <th style="text-align:left;padding:0 8px 4px 0;color:var(--txt3)">File</th>
                        <th style="text-align:left;padding:0 0 4px;color:var(--txt3)">Placed by</th></tr>
                    ${rows}
                </table>
            </div>
            ${review ? `<p style="margin-top:8px;font-size:11px;color:var(--amber)">${review} file${review === 1 ? "" : "s"} could not be placed confidently — those rows are applied but left <strong>unselected</strong>, so Rename skips them until you say otherwise.</p>` : ""}
            <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:10px">
                <button class="glass-btn" data-on-click="closeModal">Cancel</button>
                <button class="glass-btn btn-scan" id="release-apply">Use this release</button>
            </div>`;
        $id("release-apply").addEventListener("click", () => R.applyRelease(question, mine));
    },

    /* Write the chosen edition's names into the rows it mapped — and only
       those rows. */
    applyRelease(question = releaseQuestion, mine = question?.request) {
        const data = question?.plan;
        if (!data || !question.current(mine)) return;
        closeModal();
        const applied = mergeMatches(data.results, question.snapshots, true, question.settings);
        const uncertain = new Set(data.mapping.filter(row => row.needs_review).map(row => row.path));

        // A mapping the backend was unsure of is applied but NOT selected:
        // the name is there to look at, and Rename leaves it alone until the
        // user decides. (mergeMatches selects every explicit match, which is
        // right for a pick the user made file by file, not for a guess.)
        let held = 0;
        scannedFiles.forEach((file, i) => {
            if (!applied.has(file.path) || !(uncertain.has(file.path) || matchResults[i]?.needs_review)) return;
            selectedSet.delete(i);
            held++;
        });

        renderLeft();
        renderRight();
        updateFooter();
        const named = data.results.filter(r => r.matched && applied.has(r.original)).length;
        statusDone(held
            ? `Named ${named} file(s) from ${data.release.title} — ${held} left unselected for review`
            : `Named ${named} file(s) from ${data.release.title}`);
    },

    searchMetadata(idx) {
        if (activeJob) return;
        hideContextMenu();
        const f = scannedFiles[idx];
        if (!f) return;

        modalTitle.textContent = "Search Metadata";
        const isTv = f.media_type !== "movie";
        const imdbRow = `<div style="display:flex;gap:6px;align-items:center;margin-top:8px">
                   <input type="text" id="search-imdb" class="glass-input mono" style="flex:1"
                          placeholder="…or exact IMDb ID (tt1234567)" spellcheck="false" maxlength="12">
               </div>`;

        modalBody.innerHTML = `
            <p style="color:var(--txt2);font-size:12px;margin-bottom:10px">
                Search for the correct title, then pick a result to re-match
                <code>${esc(f.filename)}</code>.
            </p>
            <div style="display:flex;gap:6px;align-items:center">
                <input type="text" id="search-q" class="glass-input" style="flex:1"
                       value="${esc(f.clean_name || "")}" spellcheck="false" placeholder="Title…">
                <input type="text" id="search-year" class="glass-input" style="width:74px"
                       value="${esc(f.year || "")}" placeholder="Year" maxlength="4" inputmode="numeric">
                <select id="search-type" class="glass-select" style="width:104px">
                    <option value="tv" ${isTv ? "selected" : ""}>TV</option>
                    <option value="movie" ${isTv ? "" : "selected"}>Movie</option>
                </select>
                <button class="glass-btn btn-primary" id="search-go">Search</button>
            </div>
            ${imdbRow}
            <div id="search-results" style="margin-top:12px"></div>`;
        openModal();

        const qEl = $id("search-q"), yEl = $id("search-year"),
              tEl = $id("search-type"), out = $id("search-results"),
              imdbEl = $id("search-imdb");

        const gen = sessionGen;
        let searchRequest = 0;
        const run = async () => {
            const request = ++searchRequest;
            const current = () => gen === sessionGen && request === searchRequest
                && scannedFiles.includes(f) && $id("search-results") === out
                && !modalOverlay.classList.contains("hidden");
            const q = qEl.value.trim();
            const imdb = imdbEl.value.trim() || (/^tt[0-9]{7,8}$/i.test(q) ? q.toLowerCase() : "");
            if (!q && !imdb) { qEl.focus(); return; }
            out.innerHTML = `<div style="text-align:center;padding:14px;color:var(--txt3)"><span class="spinner"></span></div>`;

            const t = tEl.value;
            const tmdb = appSettings?.tmdb_enabled !== false;
            const omdb = appSettings?.omdb_enabled !== false;
            let ds;
            if (t === "tv") {
                ds = elSource.value === "tvmaze" || !tmdb ? "tvmaze" : "tmdb";
            } else if (omdb && (elSource.value === "omdb" || !tmdb)) {
                ds = "omdb";
            } else if (tmdb) {
                ds = "tmdb";
            } else if (imdb) {
                ds = "tvmaze"; // An exact ID can identify a misclassified series.
            } else {
                out.textContent = "Add a TMDb or OMDb key in Settings to search films.";
                return;
            }

            let url = `/api/search?q=${encodeURIComponent(q || "x")}&type=${t}&datasource=${ds}`;
            const y = parseInt(yEl.value, 10);
            if (y) url += `&year=${y}`;
            if (imdb) url += `&imdb_id=${encodeURIComponent(imdb)}`;

            let res;
            try {
                res = await api(url);
            } catch (err) {
                if (!current()) return;
                out.innerHTML = `<p class="browse-error">${esc(err.message)}</p>`;
                return;
            }
            if (!current()) return;
            const items = res.results || [];
            if (items.length === 0) {
                out.innerHTML = `<p style="text-align:center;padding:14px;color:var(--txt3);font-size:12px">${imdb ? "No result for this IMDb ID. Check the ID or search by title." : "No results — adjust the title or year and try again."}</p>`;
                return;
            }
            // Stash candidates so Select handlers don't re-serialize into HTML.
            window._searchCandidates = items;
            window._searchFile = f;
            let html = `<div class="candidate-list">`;
            items.forEach((c, ci) => {
                const year = c.year ? ` (${c.year})` : "";
                const rating = c.rating ? ` ⭐ ${Number(c.rating).toFixed(1)}` : "";
                const posterUrl = safeUrl(c.poster);
                const poster = posterUrl
                    ? `<img src="${esc(posterUrl)}" style="width:40px;height:60px;object-fit:cover;border-radius:4px;">`
                    : `<div style="width:40px;height:60px;background:var(--surface-2);border-radius:4px;"></div>`;
                const overview = c.overview ? `<div style="font-size:10px;color:var(--txt3);margin-top:4px;line-height:1.4">${esc(c.overview)}</div>` : "";
                html += `<div class="candidate-item">
                    ${poster}
                    <div style="flex:1;min-width:0;">
                        <div style="font-weight:500;font-size:12px;color:var(--txt)">${esc(c.title)}${year}${rating}</div>
                        ${overview}
                    </div>
                    <button class="glass-btn btn-primary" style="padding:4px 12px;font-size:11px"
                            data-on-click="pickSearchResult ${idx} ${ci}">Select</button>
                </div>`;
            });
            html += `</div>`;
            out.innerHTML = html;
        };

        $id("search-go").addEventListener("click", run);
        [qEl, yEl, imdbEl].forEach(el => el && el.addEventListener("keydown", e => {
            e.stopPropagation();   // keep Del/Ctrl+A off the panes behind the modal
            if (e.key === "Enter") { e.preventDefault(); run(); }
        }));
        qEl.focus();
        qEl.select();
    },

    /* Re-match the detected series group or the selected film by provider ID. */
    async pickSearchResult(idx, ci) {
        const c = (window._searchCandidates || [])[ci];
        const f = window._searchFile;
        if (activeJob || !c || !f || !scannedFiles.includes(f)) return;
        delete window._searchCandidates;
        delete window._searchFile;

        // "tv" comes from a TMDb/TVmaze title search; "series" is OMDb's own
        // word, returned by the IMDb-ID lookup. Both are shows and must take
        // the show flow — testing only for "tv" sent every tt-ID series pick
        // into the movie branch, where the backend silently discarded it.
        if (c.type === "tv" || c.type === "series") {
            // The show flow needs a numeric provider id. A TMDb id resolved
            // from the tt-ID (backend /api/search) is preferred; c.id is only
            // numeric for a title search. An OMDb series that could not be
            // resolved leaves the tt-string here — refuse honestly rather
            // than POST a string the backend would fail to use.
            // TVmaze resolves a tt-ID with no API key at all, so a
            // TMDb-less deployment gets a usable id here too.
            const showId = c.tmdb_id ?? c.tvmaze_id ?? c.id;
            if (typeof showId !== "number") {
                statusDone("No TV database has a series record for that IMDb ID — search by title instead.");
                return;
            }
            // Send the source the id actually BELONGS to, not whatever the
            // Source dropdown happens to show: a TMDb id posted with
            // datasource "tvmaze" fetches a different show entirely.
            const ds = c.tmdb_id ? "tmdb"
                : (c.tvmaze_id || c.datasource === "tvmaze") ? "tvmaze" : "tmdb";
            // Whole detection group — the backend's grouping key: title,
            // detected type AND year. Title alone re-matched a same-named film
            // or a different year's remake with the show picked here.
            window._pendingMatchFiles = scannedFiles.filter(x => sameMatchGroup(x, f));
            await R.selectShow(showId, c.title, null, ds);
            return;
        }

        if (c.type === "episode") {
            statusDone("Search for the series IMDb ID or title to match an episode.");
            return;
        }

        // Movie: re-match through the backend by exact id — the SAME
        // pipeline auto-matches use, so {tmdbid}/{imdbid}/{y}, score_detail,
        // poster and overview all come out real. (The old client-side
        // formatting forced score 1.0, emptied the id tokens, and duplicated
        // build_new_path's sanitize in JS.)
        window._pendingMatchFiles = [f];
        await R.selectMovie(c.tmdb_id ?? c.id, c.datasource);
    },

    /* Re-match through the backend with an exact picked id — the movie and
       the show pick are the same sequence, so they share one. They used to be
       two ~55-line copies, and that duplication IS how F5 happened: one copy
       ran the confidence gate over the picked rows and the other did not, so
       the same decision stuck in one dialog and was silently undone in the
       other. */
    async selectMovie(movieId, movieSource, e) {
        return matchWithPick({
            event: e,
            body: {
                datasource: movieSource || elSource.value,
                selected_movie_id: String(movieId),
                selected_movie_source: movieSource,
            },
            startingStatus: "Matching…",
            done: (matched, total, results, applied) => {
                const name = results.find(r => r.matched && applied.has(r.original))
                    ?.metadata?.title || "selected movie";
                return matched ? `Matched ${matched} file(s) with ${name}`
                               : "Match failed — the selected movie could not be fetched";
            },
        });
    },

    async selectShow(showId, showName, e, dsOverride) {
        return matchWithPick({
            event: e,
            body: {
                // dsOverride: the provider the picked id belongs to. Omitted
                // by the disambiguation dialog, whose candidate ids come from
                // req.datasource by construction — so the dropdown is the
                // right answer there.
                datasource: dsOverride || elSource.value,
                selected_show_id: showId,
                selected_show_name: showName,
                // The provider that produced this id (see showNextSelection).
                selected_show_source: dsOverride || window._pendingSelectionSource || null,
            },
            startingStatus: `Matching against ${showName}…`,
            done: (matched, total) =>
                `Matched ${matched} of ${total} file(s) with ${showName}`,
        });
    },

    /* Cancel / "Skip this title" in the disambiguation dialog: the group's
       files stay unmatched, and the next question (if any) is asked. */
    skipSelection() {
        R.closeModal();
        delete window._pendingMatchFiles;
        delete window._pendingSelectionGroup;
        showNextSelection();
    },

    // ─── Drag & Drop for manual match adjustment ───────────────
    dragStart(e, idx, pane) {
        draggedIdx = idx;
        draggedFrom = pane;
        e.dataTransfer.effectAllowed = "move";
        e.dataTransfer.setData("text/plain", idx);
        e.target.classList.add("dragging");
    },
    
    dragOver(e, idx, pane) {
        // External OS drag over a row: leave it to the document-level
        // handlers (whole window accepts file drops) — don't claim "move".
        // isFileDrag beats a draggedIdx check: it can't go stale.
        if (draggedIdx === null || isFileDrag(e)) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = "move";

        // Highlight drop target
        if (draggedIdx !== idx) {
            e.currentTarget.classList.add("drag-over");
        }
    },

    drop(e, targetIdx, targetPane) {
        // External OS drag dropped on a row: bubble up to the document
        // handler so the files get scanned — previously this swallowed the
        // drop, making drag&drop "randomly" fail whenever the panes had rows.
        if (draggedIdx === null || isFileDrag(e)) return;
        e.preventDefault();
        e.stopPropagation();

        if (draggedIdx === targetIdx) return;
        
        // Case 1: Drag from left to right (or right to right) = swap matches.
        // Only the MATCH moves; each row keeps its own file — see remapRows.
        if (targetPane === "right") {
            remapRows(draggedIdx, targetIdx);
        }
        // Case 2: Drag within left pane = reorder files
        else if (targetPane === "left" && draggedFrom === "left") {
            remapSource = remapIndex = null;
            const focusedFile = scannedFiles[focusedIdx];
            const [movedFile] = scannedFiles.splice(draggedIdx, 1);
            scannedFiles.splice(targetIdx, 0, movedFile);
            if (focusedFile) focusedIdx = scannedFiles.indexOf(focusedFile);
            
            const [movedMatch] = matchResults.splice(draggedIdx, 1);
            matchResults.splice(targetIdx, 0, movedMatch);
            
            // Update selectedSet indices
            const newSelected = new Set();
            selectedSet.forEach(i => {
                if (i === draggedIdx) newSelected.add(targetIdx);
                else if (i > draggedIdx && i <= targetIdx) newSelected.add(i - 1);
                else if (i < draggedIdx && i >= targetIdx) newSelected.add(i + 1);
                else newSelected.add(i);
            });
            selectedSet = newSelected;

            renderLeft();
            renderRight();
            updateTemplatePreview();   // first row may have changed — re-sample it
        }
    },

    dragEnd(e) {
        e.target.classList.remove("dragging");
        document.querySelectorAll(".drag-over").forEach(el => el.classList.remove("drag-over"));
        draggedIdx = null;
        draggedFrom = null;
    },
    
    async undoOperation(operationId) {
        if (!await confirmDialog("Undo this operation? Moves the file back, or removes the created copy/link.", { okText: "Undo" })) return;

        try {
            const data = await api(`/api/undo/${operationId}`, { method: "POST" });
            status(data.message);
            hideStatusLater(2000);
            
            // Refresh history dialog
            closeModal();
            setTimeout(() => showHistory(), 300);
        } catch (err) {
            status(`Undo failed: ${err.message}`);
            hideStatusLater(3000);
        }
    },
    
    async openHelp(event, key) {
        if (!isElectron) return;
        event.preventDefault();
        try {
            if (await window.electronAPI.openHelp(key, updInfo?.update?.latest)) return;
        } catch { /* show the same message if the OS browser failed */ }
        statusDone("Could not open the help page in your browser.");
    },
    exportHistoryCsv() { exportHistoryCsv(); },
    shiftEpisodes(idx) { return shiftEpisodes(idx); },
    matchByEpisodeTitle(idx) { return matchByEpisodeTitle(idx); },
    episodeOrder(idx) { return episodeOrder(idx); },
    chooseEpisode(idx) { return chooseEpisode(idx); },
    lookUpAgain(idx) { return lookUpAgain(idx); },
    showAllHistory() {
        showHistory(1000);
    },

    async undoBatch(batchId) {
        if (!await confirmDialog("Undo this entire batch? Files are restored in reverse order.", { okText: "Undo all", danger: true })) return;
        try {
            const r = await api("/api/undo-batch/" + encodeURIComponent(batchId), { method: "POST" });
            status(`Reverted ${r.success} of ${r.total}`);
            hideStatusLater(2500);
            R.closeModal();
            setTimeout(() => showHistory(), 300);
        } catch (err) {
            status("Batch undo failed: " + err.message);
            hideStatusLater(3000);
        }
    },

    async clearHistory() {
        if (!await confirmDialog("Clear all history? This cannot be undone.", { okText: "Clear History", danger: true })) return;

        try {
            await api("/api/history", { method: "DELETE" });
            closeModal();
            status("History cleared");
            hideStatusLater(1500);
        } catch (err) {
            status(`Failed to clear history: ${err.message}`);
            hideStatusLater(3000);
        }
    },

    /* ─── Manual rename (inline edit) ─────────────────────── */
    startInlineEdit(idx) {
        if (activeJob?.kind === "rename") return;
        const f = scannedFiles[idx];
        if (!f) return;

        // Derive stem and extension from the original filename
        const dotPos = f.filename.lastIndexOf(".");
        const ext  = dotPos > 0 ? f.filename.slice(dotPos) : "";         // ".mkv"
        const origStem = dotPos > 0 ? f.filename.slice(0, dotPos) : f.filename;

        // Pre-fill with the existing manual/auto name if available
        const m = matchResults[idx];
        let prefill = origStem;
        if (m && m.matched) {
            const cur = m.new_name || f.filename;
            const curDot = cur.lastIndexOf(".");
            prefill = curDot > 0 ? cur.slice(0, curDot) : cur;
        }

        // F2 on the focused row, which may have been scrolled away from.
        if (!rightList.querySelector(`.row-item[data-idx="${idx}"]`)) revealRow(idx);
        const rowEl = rightList.querySelector(`.row-item[data-idx="${idx}"]`);
        if (!rowEl || rowEl.classList.contains("editing")) return;

        rowEl.classList.add("editing");
        rowEl.draggable = false;
        // This row now shows an editor, not what was drawn for it — and it
        // stays that way through any render until the edit ends.
        pendingNames.delete(f);
        inlineEditing = f;
        forgetDrawnRow(drawn.right, idx);
        rowEl.innerHTML = `
            <div class="row-icon">${editIcon()}</div>
            <div style="flex:1;min-width:0;display:flex;align-items:center;gap:4px;overflow:hidden">
                <input class="row-edit-input" type="text" spellcheck="false"
                       value="${esc(prefill)}" title="Type a new filename stem — extension is kept automatically">
                <span class="tag" style="flex-shrink:0;color:var(--txt3);font-size:10px">${esc(ext) || "(no ext)"}</span>
            </div>
            <button class="row-edit-confirm" title="Confirm (Enter)">✓</button>
            <button class="row-edit-cancel-btn" title="Cancel (Esc)">✗</button>`;

        const input = rowEl.querySelector(".row-edit-input");
        input.focus();
        input.select();

        const gen = sessionGen;
        const commit = () => {
            const current = scannedFiles.indexOf(f);
            if (gen === sessionGen && current >= 0) R.commitInlineEdit(current, input.value);
        };
        const cancel  = () => { pendingNames.delete(f); inlineEditing = null; renderRight(); };

        input.addEventListener("keydown", e => {
            // Prevent global shortcuts (Delete, Ctrl+A, Esc) from firing while typing
            e.stopPropagation();
            if (e.key === "Enter")  { e.preventDefault(); commit(); }
            if (e.key === "Escape") { e.preventDefault(); cancel(); }
        });
        rowEl.querySelector(".row-edit-confirm").addEventListener("click",     e => { e.stopPropagation(); commit(); });
        rowEl.querySelector(".row-edit-cancel-btn").addEventListener("click",  e => { e.stopPropagation(); cancel(); });

        focusRow(idx);
    },

    async commitInlineEdit(idx, rawStem) {
        if (activeJob?.kind === "rename") return;
        const f = scannedFiles[idx];
        if (!f) return;
        const currentIndex = rowGuard(idx), settings = planSettings();
        pendingNames.set(f, currentIndex);
        const current = () => pendingNames.get(f) === currentIndex
            && activeJob?.kind !== "rename" && settings.action === elAction.value
            && settings.output_dir === (elDest?.value.trim() || null) && currentIndex() >= 0;
        inlineEditing = null;
        if (!rawStem.trim()) { renderRight(); return; }   // empty → cancel

        // The backend decides where a hand-typed name lands, by the same
        // rules every generated name goes through: its sanitizer, its
        // per-component BYTE budget (a 200-character CJK name is ~600 bytes
        // and used to be previewed and then fail the rename), and the base
        // the chosen action implies — this used to force the source folder
        // and quietly ignore the Destination.
        let named;
        try {
            named = await api("/api/name", {
                method: "POST",
                body: JSON.stringify({
                    original: f.path,
                    stem: rawStem,
                    output_dir: elDest?.value.trim() || null,
                    action: elAction.value,
                }),
            });
        } catch (err) {
            if (!current()) return;
            renderRight();
            statusDone(`Could not set that name: ${err.message}`);
            return;
        }

        if (!current()) return;
        idx = currentIndex();
        matchResults[idx] = {
            matched:  true,
            manual:   true,
            score:    1.0,
            original: f.path,
            new_name: named.new_name,
            new_path: named.new_path,
            preview:  named.new_name,
            metadata: null,
        };
        // Naming a file IS consent to rename it — the same rule the explicit
        // id-pick paths follow. Without this a row the confidence gate had
        // deselected (precisely the rows people hand-name) keeps its
        // deselection through the edit, and Rename silently skips the file
        // the user just named.
        selectedSet.add(idx);
        schedulePlanRefresh();

        renderLeft();     // restore the checkbox + undim the left row
        renderRight();
        updateFooter();
        focusRow(idx);

        // Say what was changed about the name rather than shortening it in
        // silence.
        const notes = [];
        if (named.sanitized) notes.push("characters a filename cannot contain were removed");
        if (named.truncated) notes.push(`shortened to fit ${named.limit_bytes} bytes`);
        status(`Manual name set: ${named.new_name}`
               + (notes.length ? ` — ${notes.join("; ")}` : ""));
        hideStatusLater(notes.length ? 4000 : 1800);
    },
};

/* ─── Sync scroll between panes ───────────────────────────── */
let scrolling = false;
leftList.addEventListener("scroll", () => {
    if (scrolling) return;
    scrolling = true;
    rightList.scrollTop = leftList.scrollTop;
    requestAnimationFrame(() => { scrolling = false; });
});
rightList.addEventListener("scroll", () => {
    if (scrolling) return;
    scrolling = true;
    leftList.scrollTop = rightList.scrollTop;
    requestAnimationFrame(() => { scrolling = false; });
});

/* ─── Go to top (appears when the list is scrolled; both panes scroll in sync) ─ */
const btnGoTop = $id("go-top");
const GO_TOP_THRESHOLD = 300;  // px scrolled before the button appears
function updateGoTop() {
    if (!btnGoTop) return;
    const scrolled = Math.max(leftList.scrollTop, rightList.scrollTop);
    btnGoTop.classList.toggle("visible", scrolled > GO_TOP_THRESHOLD);
}
leftList.addEventListener("scroll", updateGoTop);
rightList.addEventListener("scroll", updateGoTop);
leftList.addEventListener("scroll", onPaneScroll);
rightList.addEventListener("scroll", onPaneScroll);
window.addEventListener("resize", onViewportChange);
// A web font arriving changes the height the rows were measured at.
document.fonts?.ready?.then(onViewportChange);
btnGoTop?.addEventListener("click", () => {
    // Scrolling the left pane smoothly drags the right pane along via the sync
    // handler above; scroll both explicitly so it works regardless of focus.
    leftList.scrollTo({ top: 0, behavior: "smooth" });
    rightList.scrollTo({ top: 0, behavior: "smooth" });
});

/* ─── Template presets ────────────────────────────────────── */
/* [data-template] scope: custom saved presets (renderCustomPresets) share
   the .preset-btn class for styling but carry their template in a closure,
   not a data attribute — binding this handler to them would clobber the
   applied value with the string "undefined". */
document.querySelectorAll(".preset-btn[data-template]").forEach(btn => {
    btn.addEventListener("click", () => {
        elTemplate.value = btn.dataset.template;
        persistPrefs();
        updateTemplatePreview();
        onPlanSettingsChanged();
    });
});

/* ─── Template tokens ─────────────────────────────────────────────
   The insert palette moved to Settings → Template tokens (density pass).
   The "tokens" link beside the Template label opens Settings scrolled to
   the reference card — the same scroll-to mechanism the update banner uses. */
$id("tokens-link")?.addEventListener("click", () => showSettings("tokens"));

/* Ticking one row is the explicit choice a suggestion waits for; unticking
   takes it back. A suggestion that needs a correction is told so instead —
   the tick still selects the file, so it can be matched again. */
function approveByTick(idx, checked) {
    const m = matchResults[idx];
    if (!needsReview(m)) return;
    if (needsCorrection(m)) {
        if (!checked) return;
        status(`${scannedFiles[idx].filename} will not be renamed until it is corrected: ${reviewReasons(m).join("; ")}.`);
        hideStatusLater(4500);
        return;
    }
    m.approved = checked;
    renderRight();
}

/* What an automatic choice was chosen over — kept so "why this one?" has an
   answer that names the alternative. */
function runnerUpNote(other) {
    const year = other.year ? ` (${other.year})` : "";
    const fit = typeof other.closeness === "number" ? `, ${Math.round(other.closeness * 100)}% fit` : "";
    return `Chosen over: ${other.name}${year}${fit}`;
}

/* Episode titles as evidence, in words. */
function episodeTitleNote(candidate) {
    const agree = candidate.title_agreements, differ = candidate.title_disagreements || 0;
    const plural = n => `${n} episode title${n === 1 ? "" : "s"}`;
    const note = !agree && !differ ? "no episode titles to compare"
        : `${plural(agree)} agree${agree === 1 ? "s" : ""}`
            + (differ ? `, ${differ} do${differ === 1 ? "es" : ""} not` : "");
    return candidate.incomplete_seasons?.length
        ? `${note} · incomplete season data (${candidate.incomplete_seasons.join(", ")})`
        : note;
}

function showEvidenceNote(evidence) {
    const agreed = (evidence.agreed || []).map(a => `${a.position} ${a.title}`).join(", ");
    const over = (evidence.over || []).length ? ` (not ${evidence.over.join(", ")})` : "";
    return `Show chosen by its episode titles: ${agreed}${over}`;
}

/* A file whose title names another episode than its number: try the title's
   episode instead. One file, re-matched — the user asked for exactly this
   reading of exactly this file, and nothing else is renumbered. */
function matchByEpisodeTitle(idx) {
    if (activeJob) return;
    const file = scannedFiles[idx];
    const named = matchResults[idx]?.title_evidence?.points_to;
    if (!file || !Array.isArray(named)) return;
    const meta = matchResults[idx]?.metadata;
    if (!meta?.show_id || !meta.datasource) return R.searchMetadata(idx);
    return correctEpisode(file, { datasource: meta.datasource, show_id: String(meta.show_id),
        positions: [named], version: file.file_version, size: Number.isFinite(file.size) ? file.size : null });
}

function reviewNote(m) {
    const reasons = reviewReasons(m).join("; ") || (m.pinned
        ? "the saved pick needs confirmation" : "confidence is below the review threshold");
    if (needsCorrection(m)) return `Needs a correction before it can be renamed: ${reasons}`;
    return m.approved ? `Approved by you (was held: ${reasons})` : `Suggestion — tick the file to include it: ${reasons}`;
}

/* ─── Bulk selection actions (operate on the left-pane checkboxes) ── */
function bulkSelect(predicate) {
    selectedSet = new Set();
    for (let i = 0; i < scannedFiles.length; i++) {
        if (predicate(matchResults[i], i)) selectedSet.add(i);
    }
    renderLeft();
    renderRight();
}
$id("bulk-matched")?.addEventListener("click", () => bulkSelect(m => !!(m && m.matched)));
$id("bulk-high")?.addEventListener("click", () => bulkSelect(m => !!(m && m.matched && !needsReview(m))));
$id("bulk-clear-unmatched")?.addEventListener("click", () => {
    // Deselect rows that have no match; leave matched selections untouched.
    for (let i = 0; i < scannedFiles.length; i++) {
        const m = matchResults[i];
        if (!m || !m.matched) selectedSet.delete(i);
    }
    renderLeft();
    renderRight();
});

/* ─── Live template preview (item 6) ──────────────────────────── */
/* Media-appropriate placeholder per preset kind, so a no-files preview reads
   as what it actually produces — "Movie Name (2024)" for Film, not the TV-ish
   "Show Name". Flat reuses TV (it's a TV rename in place). */
const PRESET_SAMPLE = {
    TV:    { clean_name: "Series Name", year: 2024, season: 1, episode: 1, title: "Pilot", media_type: "series" },
    "Film (collections)": { clean_name: "Movie Name", year: 2024, media_type: "movie" },
    Film:  { clean_name: "Movie Name",  year: 2024, media_type: "movie" },
    Anime: { clean_name: "Anime Name",  year: 2024, absolute: 1, title: "The Journey Begins", media_type: "series" },
    Flat:  { clean_name: "Series Name", year: 2024, season: 1, episode: 1, title: "Pilot", media_type: "series" },
    Music: { disc: 1, disc_total: 2, artist: "Artist", album: "Album", track: 1, title: "Song Title", media_type: "music" },
};

/* Best-effort kind from a custom template's tokens (for the badge + sample when
   the template matches no named preset). */
function inferKind(tpl) {
    if (/\{(albumartist|discN?)\}/.test(tpl)) return "Music";
    if (/\{artist\}|\{album\}|\{track\}/.test(tpl)) return "Music";
    if (/\{absolute\}/.test(tpl)) return "Anime";
    if (/\{s00e00\}|\{season\}|\{s\}|\{e\}|\{title\}/.test(tpl)) return "TV";
    if (/\{year\}|\{y\}/.test(tpl)) return "Film";
    return null;
}

/* Which built-in preset buttons exist (direct children only — custom presets
   live in #custom-presets and carry their template in a closure, not a
   data-template attribute). */
function builtinPresetButtons() {
    return [...document.querySelectorAll(".template-presets > .preset-btn[data-template]")];
}

/* Highlight the preset (built-in OR custom) matching the current template, and
   return the label to badge the preview with. Runs on every template change. */
function highlightActivePreset() {
    const cur = elTemplate.value.trim();
    let label = null;
    builtinPresetButtons().forEach(b => {
        const on = b.dataset.template === cur;
        b.classList.toggle("active", on);
        if (on) label = b.textContent.trim();
    });
    const custom = (typeof loadCustomPresets === "function") ? loadCustomPresets() : [];
    const customBtns = document.querySelectorAll("#custom-presets .preset-btn");
    custom.forEach((p, i) => {
        const on = p.template === cur;
        customBtns[i]?.classList.toggle("active", on);
        if (on && label === null) label = p.label;
    });
    return label;
}

/* {label, sample} for the preview: the matched preset's kind + placeholder, or
   an inferred kind for a custom template, or "Custom" with no override. */
function templateKindInfo() {
    const cur = elTemplate.value.trim();
    const btn = builtinPresetButtons().find(b => b.dataset.template === cur);
    if (btn) { const k = btn.textContent.trim(); return { label: k, sample: PRESET_SAMPLE[k] || null }; }
    const inferred = inferKind(cur);
    // A saved custom preset shows its own name (more specific); an unsaved
    // custom shows the inferred media kind so the badge matches the preview;
    // otherwise just "Custom".
    const cust = ((typeof loadCustomPresets === "function") ? loadCustomPresets() : []).find(p => p.template === cur);
    const label = cust ? cust.label : (inferred || "Custom");
    return { label, sample: inferred ? PRESET_SAMPLE[inferred] : null };
}

let _previewTimer = null;
let previewRequest = 0;
function updateTemplatePreview() {
    const request = ++previewRequest, gen = sessionGen;
    clearTimeout(_previewTimer);
    const el = $id("template-preview");
    if (!el) return;
    highlightActivePreset();
    const tpl = elTemplate.value.trim();
    if (!tpl) { el.textContent = ""; return; }
    const info = templateKindInfo();
    // A real scanned file always wins; otherwise a media-appropriate sample so
    // the placeholder matches the chosen preset.
    const idx = scannedFiles.findIndex((_, i) => selectedSet.has(i));
    const sample = scannedFiles[idx] || scannedFiles[0] || info.sample || {};
    clearTimeout(_previewTimer);
    _previewTimer = setTimeout(async () => {
        try {
            const data = await api("/api/preview-template", {
                method: "POST",
                body: JSON.stringify({ template: tpl, sample }),
            });
            if (request !== previewRequest || gen !== sessionGen || tpl !== elTemplate.value.trim()) return;
            el.classList.remove("preview-error");
            el.textContent = "";
            const badge = document.createElement("span");
            badge.className = "preview-kind";
            badge.textContent = info.label;                 // fixed set / user label — set as text, never markup
            const path = document.createElement("span");
            path.className = "preview-path";
            path.textContent = data.empty ? "Template produces an empty name" : data.preview ? "→ " + data.preview : "";
            el.append(badge, path);
            // An unrecognised token renders as literal text in the name, which
            // reads as a bug rather than a typo — say which one.
            if (data.unknown && data.unknown.length) {
                const warning = document.createElement("span");
                warning.className = "preview-unknown";
                warning.textContent = "  ⚠ unknown: " + data.unknown.map(t => `{${t}}`).join(" ");
                el.appendChild(warning);
            }
        } catch (err) {
            if (request !== previewRequest || gen !== sessionGen || tpl !== elTemplate.value.trim()) return;
            el.textContent = "⚠ " + err.message;
            el.classList.add("preview-error");
        }
    }, 250);
}
elTemplate.addEventListener("input", () => {
    persistPrefs();
    updateTemplatePreview();
    onPlanSettingsChanged();
});

/* Let a filename be mouse-selected even though its row is draggable: pressing
   on .row-text disables that row's drag just for this gesture, so dragging
   across the name SELECTS it; releasing restores drag so reorder/remap still
   works from the rest of the row (checkbox, icon, tags, padding). Delegated on
   the persistent list containers so it survives the frequent innerHTML
   re-renders. Confirmed the only reliable way to select text in a draggable
   row — the drag otherwise always wins. */
let _selDragRow = null;
function armRowTextSelect(e) {
    if (e.button !== 0) return;                       // left button only
    const txt = e.target.closest(".row-text");
    if (!txt) return;
    const row = txt.closest(".row-item");
    if (row && row.getAttribute("draggable") === "true") {
        row.setAttribute("draggable", "false");
        _selDragRow = row;
    }
}
leftList.addEventListener("mousedown", armRowTextSelect);
rightList.addEventListener("mousedown", armRowTextSelect);
document.addEventListener("mouseup", () => {
    if (_selDragRow) { _selDragRow.setAttribute("draggable", "true"); _selDragRow = null; }
});

/* ─── Keyboard row navigation and remapping ───────────────────
   The panes were pointer-only in two ways: a row could only be focused by
   clicking it, and remapping a match from one row to another was drag and
   drop with no equivalent. Arrows move the focus, M marks a row and M on a
   second row swaps the two matches — the same operation the drag performs. */
let remapSource = null;
let remapIndex = null;
function resetRemap() {
    remapSource = remapIndex = draggedIdx = null;
}

// Data renders invalidate membership. Scrolling only changes the mounted slice.
let visibleCache = null;
function visibleRows() {
    if (!visibleCache || visibleCache.count !== scannedFiles.length ||
            visibleCache.filter !== viewFilter || visibleCache.text !== paneFilterText) {
        const visible = [], position = new Map();
        for (let i = 0; i < scannedFiles.length; i++) {
            if (rowHiddenCls(i) === "") position.set(i, visible.push(i));
        }
        visibleCache = { visible, position, count: scannedFiles.length,
                         filter: viewFilter, text: paneFilterText };
    }
    return visibleCache;
}

function moveRowFocus(step) {
    const { visible, position } = visibleRows();
    if (visible.length === 0) return;
    const at = (position.get(focusedIdx) || 0) - 1;
    // No focus yet (or the focused row is filtered away): start at the end
    // the user is heading towards rather than refusing to move.
    const next = at < 0
        ? (step > 0 ? visible[0] : visible[visible.length - 1])
        : visible[Math.min(Math.max(at + step, 0), visible.length - 1)];
    revealRow(next);
    focusRow(next);
    leftList.querySelector(`.row-item[data-idx="${next}"]`)?.focus();
}

function markRemapSource() {
    document.querySelectorAll(".row-item.row-remap-src")
        .forEach(el => el.classList.remove("row-remap-src"));
    if (remapSource === null) return;
    leftList.querySelector(`.row-item[data-idx="${remapSource}"]`)?.classList.add("row-remap-src");
    rightList.querySelector(`.row-item[data-idx="${remapSource}"]`)?.classList.add("row-remap-src");
}

function cancelRemap() {
    if (remapSource === null) return false;
    remapSource = null;
    markRemapSource();
    statusDone("Remap cancelled");
    return true;
}

function keyboardRemap() {
    if (focusedIdx === null) {
        status("Move to a row with the arrow keys first, then press M to remap it.");
        hideStatusLater(3500);
        return;
    }
    if (remapSource === null) {
        remapSource = focusedIdx;
        remapIndex = rowGuard(focusedIdx);
        markRemapSource();
        const name = scannedFiles[remapSource]?.filename || "this row";
        status(`Remapping ${name} — move to the other row and press M again, or Escape to cancel.`);
        return;
    }
    if (remapIndex?.() !== remapSource || remapSource === focusedIdx) { cancelRemap(); return; }
    const from = remapSource;
    remapSource = null;
    markRemapSource();
    remapRows(from, focusedIdx);
}

/* ─── Keyboard shortcuts ──────────────────────────────────── */
document.addEventListener("keydown", e => {
    // A dialog owns the keyboard while it is open. Without this, F2 started an
    // inline edit on a row behind the dialog and Delete removed the selection
    // underneath it — the dialog looked modal and was not.
    if (dialogIsOpen() && e.key !== "Escape") return;
    if (menuRow && !dialogIsOpen()) return rowMenuKey(e);
    if (!dialogIsOpen() && (e.key === "ContextMenu" || (e.shiftKey && e.key === "F10"))) {
        const row = e.target.closest?.(".row-item");
        const idx = row ? Number(row.dataset.idx) : focusedIdx;
        if (!e.target.closest?.('textarea, select, input:not([type="checkbox"]), [contenteditable]')
                && idx !== null && scannedFiles[idx] && !rowHiddenCls(idx)) {
            revealRow(idx);
            showContextMenu(e, idx, "both");
        }
        return;
    }
    // Typing is typing: these shortcuts are for the panes, and Delete in the
    // template field used to remove the selected FILES.
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || "")
                   || document.activeElement?.isContentEditable;
    if (typing && !(e.ctrlKey || e.metaKey) && e.key !== "Escape") return;
    // Arrows move the row focus; M remaps.
    if (!e.ctrlKey && !e.metaKey && !e.altKey && (e.key === "ArrowDown" || e.key === "ArrowUp")
            && scannedFiles.length > 0 && !document.querySelector(".row-edit-input")) {
        e.preventDefault();
        moveRowFocus(e.key === "ArrowDown" ? 1 : -1);
        return;
    }
    if ((e.key === "m" || e.key === "M") && !e.ctrlKey && !e.metaKey && !e.altKey
            && scannedFiles.length > 0 && !document.querySelector(".row-edit-input")) {
        e.preventDefault();
        keyboardRemap();
        return;
    }
    // F2: edit focused row name manually
    if (e.key === "F2" && focusedIdx !== null && scannedFiles.length > 0) {
        e.preventDefault();
        R.startInlineEdit(focusedIdx);
        return;
    }
    // Ctrl/Cmd+C: copy the focused row's path — but only when the user isn't
    // typing and hasn't selected text (a real selection copies natively).
    if ((e.ctrlKey || e.metaKey) && (e.key === "c" || e.key === "C")) {
        const inEditable = /^(INPUT|TEXTAREA)$/.test(document.activeElement?.tagName || "");
        const hasSelection = !!(window.getSelection && window.getSelection().toString().trim());
        if (!inEditable && !hasSelection && focusedIdx !== null && scannedFiles[focusedIdx]) {
            e.preventDefault();
            R.copyPath(scannedFiles[focusedIdx].path);
        }
        return;
    }
    // Delete: remove selected files (skip when editing inline)
    if (e.key === "Delete" && scannedFiles.length > 0 && !document.querySelector(".row-edit-input")) {
        e.preventDefault();
        removeSelected();
    }
    // Ctrl+A: select all FILES — but not while a dialog is open (there the
    // browser's native select-all should work on the dialog's text) or while
    // editing inline.
    if (e.key === "a" && e.ctrlKey && scannedFiles.length > 0
            && modalOverlay.classList.contains("hidden")
            && !document.querySelector(".row-edit-input")) {
        e.preventDefault();
        selectedSet = new Set(scannedFiles.map((_, i) => i));
        renderLeft();
    }
    // Escape: cancel a pending remap first — it is the thing the user just
    // started — then close the modal.
    if (e.key === "Escape") {
        if (cancelRemap()) return;
        closeModal();
    }
});

/* Focus a single row by index (syncs both panes visually). */
function focusRow(idx) {
    document.querySelectorAll(".row-item.row-focused").forEach(el => el.classList.remove("row-focused"));
    focusedIdx = idx;
    if (idx === null) return;
    leftList.querySelector(`.row-item[data-idx="${idx}"]`)?.classList.add("row-focused");
    rightList.querySelector(`.row-item[data-idx="${idx}"]`)?.classList.add("row-focused");
}

/* Remove one file by index and advance keyboard focus to the next row. */
function removeSingleFile(idx) {
    if (idx < 0 || idx >= scannedFiles.length) return;

    // Determine which index to focus after removal
    const nextFocus = scannedFiles.length === 1
        ? null
        : idx < scannedFiles.length - 1 ? idx : idx - 1;

    resetRemap();
    scannedFiles.splice(idx, 1);
    matchResults.splice(idx, 1);

    // Remap selectedSet indices after splice
    const newSelected = new Set();
    selectedSet.forEach(i => {
        if (i < idx) newSelected.add(i);
        else if (i > idx) newSelected.add(i - 1);
        // i === idx: removed — drop it
    });
    selectedSet = newSelected;
    focusedIdx = nextFocus; // set before render so restoreRowFocus() picks it up

    renderLeft();
    renderRight();
    leftCount.textContent = scannedFiles.length;
    btnMatch.disabled = scannedFiles.length === 0;
    updateFooter();
    updateTemplatePreview();   // preview samples scannedFiles[0] — re-sync after removal
}

function removeSelected() {
    if (selectedSet.size === 0) return;
    focusedIdx = null;
    const toRemove = Array.from(selectedSet).sort((a, b) => b - a);
    for (const idx of toRemove) {
        resetRemap();
        scannedFiles.splice(idx, 1);
        matchResults.splice(idx, 1);
    }
    selectedSet.clear();
    renderLeft();
    renderRight();
    leftCount.textContent = scannedFiles.length;
    btnMatch.disabled = scannedFiles.length === 0;
    updateFooter();
    updateTemplatePreview();   // preview samples scannedFiles[0] — re-sync after removal
}

$id("capacity-details")?.addEventListener("click", showCapacityDetails);
$id("bulk-identical")?.addEventListener("click", findIdenticalFiles);
$id("btn-inventory")?.addEventListener("click", () => takeInventory());

$id("profile-select")?.addEventListener("change", e => {
    applyProfile(e.target.value);
});
$id("profile-manage")?.addEventListener("click", showProfileManager);
loadProfiles();

btnSaveReview?.addEventListener("click", saveReview);
btnResumeReview?.addEventListener("click", showSavedReviews);

/* ─── Modal ───────────────────────────────────────────────── */
modalClose.addEventListener("click", () => R.closeModal());
modalOverlay.addEventListener("click", e => {
    if (e.target === modalOverlay) R.closeModal();
});

function editIcon() {
    return `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="#f59e0b" stroke-width="2">
        <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/>
        <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>
    </svg>`;
}

/* ─── Declared handlers ───────────────────────────────────── */
// Markup names its handler as data-on-<event>="method argument…" — or
// "stop method argument…" to keep the event from the listeners beneath —
// instead of carrying script in an on<event> attribute. That is what lets
// the Content-Security-Policy refuse inline script altogether.
const DECLARED_EVENTS = ["click", "dblclick", "contextmenu", "dragstart", "dragover",
                         "drop", "dragend", "mouseenter", "mouseleave"];
// These do not bubble: only the element itself may answer for them.
const UNBUBBLED_EVENTS = new Set(["mouseenter", "mouseleave"]);
const STOP_WORD = "stop";
const EVENT_WORD = "event";
const WHOLE_NUMBER = /^-?\d+$/;

function declaredArgument(word, event) {
    if (word === EVENT_WORD) return event;
    return WHOLE_NUMBER.test(word) ? Number(word) : word;
}

function declaringElement(event) {
    const attribute = `data-on-${event.type}`;
    const target = event.target;
    if (!target || typeof target.closest !== "function") return null;
    if (UNBUBBLED_EVENTS.has(event.type)) return target.hasAttribute(attribute) ? target : null;
    return target.closest(`[${attribute}]`);
}

function runDeclaredHandler(event) {
    const element = declaringElement(event);
    if (!element) return;
    const words = element.getAttribute(`data-on-${event.type}`).split(" ").filter(Boolean);
    if (words[0] === STOP_WORD) {
        event.stopPropagation();
        words.shift();
    }
    const [method, ...rest] = words;
    if (!Object.hasOwn(window.R, method)) return;
    window.R[method](...rest.map(word => declaredArgument(word, event)));
}

// Capture phase: mouseenter/mouseleave never bubble up to the document, and
// "stop" has to act before the listeners on the panes.
DECLARED_EVENTS.forEach(type => document.addEventListener(type, runDeclaredHandler, true));

/* ─── Init ────────────────────────────────────────────────── */
renderLeft();             // build-aware empty state (replaces the static drop-zone)
updateTemplatePreview();  // show a preview for the restored/default template

})();
