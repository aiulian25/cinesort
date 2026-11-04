/* ═══════════════════════════════════════════════════════════════
   What the desktop shell trusts.

   The shell holds authority the page does not: native pickers, the OS file
   manager, downloading and installing a package under polkit. Which process
   and which frame may ask for that has to be a decision, not an assumption —
   so the predicates behind it live here, as plain functions, and are tested
   in tests/electron/security.test.js rather than reasoned about in a review.
   ═══════════════════════════════════════════════════════════════ */

"use strict";

const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

// Domain separation: this digest proves "the process that answered knows the
// launch token" and must never collide with the token being used anywhere
// else. Both sides compute it — Electron here, the backend in app/core/auth.py.
const INSTANCE_PREFIX = "cinesort-instance:";
const INSTANCE_LENGTH = 32;

// setuid bit, and the only owner that makes it meaningful.
const SETUID_BIT = 0o4000;
const ROOT_UID = 0;

/**
 * Identifier derived from a launch token, safe to send over the wire.
 *
 * Readiness used to be "something answered on that port". A foreign listener
 * therefore counted: findFreePort closes its socket before uvicorn binds, so
 * anything local can take the port in between, and the window would have
 * loaded that server's page as the application origin. The backend echoes
 * this value, which only a process holding the token can compute.
 */
function instanceId(token) {
    if (!token) return "";
    return crypto.createHash("sha256")
        .update(INSTANCE_PREFIX + token, "utf8")
        .digest("hex")
        .slice(0, INSTANCE_LENGTH);
}

/**
 * Is `url` somewhere this window is allowed to be?
 *
 * Exactly two places: the splash document the main process built itself, and
 * this launch's backend on loopback. Anything else — a link in metadata, a
 * redirect, an injected iframe — is navigation away from the app, and the
 * thing on the other side would inherit a window whose preload bridges to
 * native capabilities.
 */
function isTrustedUrl(url, { port, splashUrl } = {}) {
    if (typeof url !== "string" || !url) return false;
    if (splashUrl && url === splashUrl) return true;
    let parsed;
    try {
        parsed = new URL(url);
    } catch (err) {
        return false;
    }
    if (parsed.protocol !== "http:") return false;
    if (parsed.hostname !== "127.0.0.1" && parsed.hostname !== "localhost") return false;
    return Number(parsed.port) === Number(port);
}

/**
 * Whether the Chromium sandbox can be left ON for this install.
 *
 * The flags were unconditional, with a comment explaining that a *failed*
 * sandbox launch breaks webUtils.getPathForFile() and therefore drag and drop.
 * That is true when chrome-sandbox is not setuid root — but the deb/rpm
 * postinst makes it setuid root, so those installs were disabling a sandbox
 * that works. The capability is checkable, so check it.
 *
 * Returns {usable, reason}; `reason` is logged, not shown.
 */
function sandboxStatus({ execPath, platform, argv = [], env = {},
                         statSync = fs.statSync } = {}) {
    if (platform !== "linux") {
        return { usable: true, reason: "not linux; Electron's own default applies" };
    }
    if (env.CINESORT_NO_SANDBOX === "1") {
        return { usable: false, reason: "CINESORT_NO_SANDBOX=1" };
    }
    if (argv.includes("--no-sandbox")) {
        // The launcher (AppImage desktop entry, or the user) already decided.
        return { usable: false, reason: "--no-sandbox passed on the command line" };
    }
    const binary = path.join(path.dirname(execPath || ""), "chrome-sandbox");
    let stats;
    try {
        stats = statSync(binary);
    } catch (err) {
        return { usable: false, reason: `${binary} is missing` };
    }
    if (stats.uid !== ROOT_UID) {
        return { usable: false, reason: `${binary} is not owned by root` };
    }
    if (!(stats.mode & SETUID_BIT)) {
        return { usable: false, reason: `${binary} is not setuid` };
    }
    return { usable: true, reason: `${binary} is setuid root` };
}

/**
 * Is this HTTP response our own backend saying it is ready?
 *
 * Readiness used to be "a response arrived". It has to be: the right status,
 * a readable answer, and the instance digest for this launch — because the
 * port was chosen and released before the backend bound it, and the thing
 * that answers may not be the thing that was started.
 *
 * `expectedInstance` empty means no token is configured (a server
 * deployment), and then the digest cannot be demanded.
 */
function isOwnBackendHealth(statusCode, body, expectedInstance) {
    if (statusCode !== 200) return false;
    let answer;
    try {
        answer = JSON.parse(body);
    } catch (err) {
        return false;
    }
    if (!answer || answer.status !== "ok") return false;
    if (!expectedInstance) return true;
    return answer.instance === expectedInstance;
}

module.exports = {
    instanceId, isTrustedUrl, isOwnBackendHealth, sandboxStatus, INSTANCE_PREFIX,
};
