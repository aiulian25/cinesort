/**
 * Update-download helpers for the desktop shell (deb / rpm / AppImage).
 *
 * Plain Node — no Electron imports — so the logic is unit-testable outside
 * the app. main.js owns the platform wiring (package-type detection, IPC,
 * staging directory, reveal-in-file-manager); this module owns the jobs that
 * decide whether bytes may become an installer: picking the right release
 * asset, downloading it, and judging a staged file.
 *
 * Safety properties of downloadAsset():
 *  - HTTPS only, host allow-listed to GitHub (github.com /
 *    *.githubusercontent.com — release assets redirect there), redirects
 *    capped. A poisoned asset URL can never make the app fetch from
 *    elsewhere.
 *  - Size AND sha256 digest are MANDATORY. An asset the release cannot
 *    describe is not downloaded at all, so "no checksum published" can never
 *    quietly become "installed without one".
 *  - The response is cut off the moment it exceeds the size the release
 *    declared, so a compromised or buggy mirror cannot fill the disk.
 *  - Bytes land in a file created with O_EXCL under a random name, mode
 *    0600, inside the private staging directory: two downloads can never
 *    share one temporary file, and a name planted in advance is a refusal
 *    rather than a redirected write.
 *  - The final name appears only after both checks pass, and read-only.
 *
 * The digest alone comes from the GitHub release metadata over TLS — the same
 * source as the bytes — so it proves the download matches what the release
 * says, not who published it. Anyone able to publish a release could ship a
 * package with a matching digest, and deb/rpm install it as ROOT via pkexec.
 * So a release can also be SIGNED (requireSignedRelease below): once
 * RELEASE_PUBLIC_KEY is set, an asset installs only with an Ed25519 signature
 * over its name and digest, made by a key that does not live on GitHub.
 */

"use strict";

const https = require("https");
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { URL } = require("url");

const ALLOWED_HOSTS = /(^|\.)github\.com$|(^|\.)githubusercontent\.com$/i;

// Suffix per (packageType, arch). x64 AppImage is the unsuffixed one, so it
// is matched by exclusion in pickAsset() rather than listed here.
const SUFFIX = {
    "deb:x64": "_amd64.deb",
    "deb:arm64": "_arm64.deb",
    "rpm:x64": ".x86_64.rpm",
    "rpm:arm64": ".aarch64.rpm",
    "appimage:arm64": "-arm64.AppImage",
};

const MAX_REDIRECTS = 5;
// Far above any package this project ships (~145 MB) and far below a disk.
// A ceiling has to exist: the declared size is the real limit, and this is
// the backstop for the moment that number is itself wrong.
const MAX_ASSET_BYTES = 1024 * 1024 * 1024;
const SHA256_HEX = /^[0-9a-f]{64}$/;
// Read-only once staged. Not immutability — root or the owner can still
// change it — but a staged installer is not something to write to, and the
// privileged step re-verifies it anyway.
const STAGED_MODE = 0o400;
const STAGING_MODE = 0o700;

// The release-signing public key, PEM-encoded Ed25519. EMPTY means
// signatures are not checked — how every release before this mechanism
// shipped, and how this one ships until the maintainer generates a key. Once
// set, a package installs only when the release carries a valid
// `<asset name>.sig` beside it, so every later release MUST be signed
// (tools/sign_release.js refuses to let a release go out unsigned then).
const RELEASE_PUBLIC_KEY = "";
const SIGNATURE_SUFFIX = ".sig";
// Domain separation: a signature over this message cannot be replayed as a
// signature over anything else the key ever signs.
const SIGNATURE_CONTEXT = "cinesort-release-signature:v1";
// A signature file is 88 bytes of base64; anything far larger is not one.
const MAX_SIGNATURE_BYTES = 4096;

/** The sha256 hex a release declared, or "" when it declared nothing usable.
 *  GitHub writes "sha256:<hex>"; a bare hex string is accepted too. */
function normalizeDigest(digest) {
    const hex = String(digest || "").trim().replace(/^sha256:/i, "").toLowerCase();
    return SHA256_HEX.test(hex) ? hex : "";
}

/** Throw unless this asset's metadata is complete enough to verify against.
 *  Verification is not optional: an asset we cannot check is not downloaded,
 *  because the alternative is installing one we could not check. */
function requireMetadata({ expectedSize, digest } = {}) {
    const size = Number(expectedSize);
    if (!Number.isSafeInteger(size) || size <= 0) {
        throw new Error("This release does not publish a size for its package, "
                        + "so the download cannot be verified. Install it manually "
                        + "from the release page.");
    }
    if (size > MAX_ASSET_BYTES) {
        throw new Error(`This release's package is ${size} bytes, larger than the `
                        + `${MAX_ASSET_BYTES}-byte limit — refusing to download it.`);
    }
    const hex = normalizeDigest(digest);
    if (!hex) {
        throw new Error("This release does not publish a sha256 checksum for its "
                        + "package, so the download cannot be verified. Install it "
                        + "manually from the release page.");
    }
    return { size, digest: hex };
}

/** The exact bytes a release signature covers. The asset NAME is part of it
 *  because the name carries the version: without it, an old signed package
 *  (with a known vulnerability) could be re-published under a new release and
 *  still verify. basename() so a path can never be smuggled into the name. */
function signedMessage(assetName, digest) {
    return Buffer.from(
        `${SIGNATURE_CONTEXT}\n${path.basename(String(assetName || ""))}\n${normalizeDigest(digest)}`,
        "utf8");
}

function signatureRequired(publicKey = RELEASE_PUBLIC_KEY) {
    return Boolean(String(publicKey || "").trim());
}

/** True only for a valid signature by `publicKey` over (name, digest). Never
 *  throws: a malformed key, signature or digest is simply not valid. */
function verifySignature(assetName, digest, signatureText, publicKey = RELEASE_PUBLIC_KEY) {
    if (!normalizeDigest(digest)) return false;
    try {
        const key = crypto.createPublicKey(String(publicKey));
        const signature = Buffer.from(String(signatureText || "").trim(), "base64");
        return crypto.verify(null, signedMessage(assetName, digest), key, signature);
    } catch {
        return false;
    }
}

/** Refuse a release asset that is not signed, when signing is in force.
 *
 *  Needs only the release METADATA (the asset's name and declared digest),
 *  so a forged release is refused before its 140 MB package is downloaded;
 *  downloadAsset then ties the bytes to that signed digest, and the install
 *  step re-verifies them against it right before pkexec. */
async function requireSignedRelease(asset, assets, dir, publicKey = RELEASE_PUBLIC_KEY) {
    if (!signatureRequired(publicKey)) return;
    const wanted = `${asset.name}${SIGNATURE_SUFFIX}`;
    const signatureAsset = (assets || []).find(candidate => candidate && candidate.name === wanted);
    if (!signatureAsset) {
        throw new Error(`Release asset ${asset.name} is not signed (no ${wanted}), and this `
                        + `build only installs signed releases. Install it manually from `
                        + `the release page if you trust it.`);
    }
    if (Number(signatureAsset.size) > MAX_SIGNATURE_BYTES) {
        throw new Error(`${wanted} is too large to be a signature — refusing the update.`);
    }
    const dest = path.join(dir, path.basename(wanted));
    fs.rmSync(dest, { force: true });
    await downloadAsset(signatureAsset.url, dest,
                        { expectedSize: signatureAsset.size, digest: signatureAsset.digest });
    try {
        if (!verifySignature(asset.name, asset.digest, fs.readFileSync(dest, "utf8"), publicKey)) {
            throw new Error(`The signature on ${asset.name} does not verify — this package `
                            + `was not published by CineSort's release key. Refusing it.`);
        }
    } finally {
        fs.rmSync(dest, { force: true });
    }
}

/** Pick the release asset matching this install's package type + CPU arch.
 *  `assets` is the list from /api/version → update.assets. Returns the asset
 *  object or null when the release carries no matching package. */
function pickAsset(assets, pkgType, arch) {
    if (!Array.isArray(assets)) return null;
    if (pkgType === "appimage" && arch !== "arm64") {
        return assets.find(a => a && typeof a.name === "string"
            && a.name.endsWith(".AppImage") && !/arm64/i.test(a.name)) || null;
    }
    const suffix = SUFFIX[`${pkgType}:${arch}`];
    if (!suffix) return null;
    return assets.find(a => a && typeof a.name === "string" && a.name.endsWith(suffix)) || null;
}

/** This user's private staging directory, created 0700, or throw.
 *
 *  Downloads used to land in ~/Downloads, where every local process can see
 *  the name coming and act between the verification and the install. Here the
 *  directory itself is the first guard, and `dest` names inside it are ours.
 */
function stagingDir(base) {
    const dir = path.join(base, "updates");
    fs.mkdirSync(dir, { recursive: true, mode: STAGING_MODE });
    // recursive:true does not re-apply the mode to a directory that already
    // existed, and an earlier version of this app created it as 0755.
    fs.chmodSync(dir, STAGING_MODE);
    const st = fs.lstatSync(dir);
    if (!st.isDirectory()) throw new Error(`Staging path is not a directory: ${dir}`);
    if (typeof process.getuid === "function" && st.uid !== process.getuid()) {
        throw new Error(`Staging directory is not owned by this user: ${dir}`);
    }
    return dir;
}

/** Create a file nobody else can be holding, and return `{fd, path}`.
 *
 *  "wx" is O_CREAT|O_EXCL|O_WRONLY: it either creates the name or fails, and
 *  POSIX makes it fail on a symlink however that link points — so a name
 *  planted in advance cannot redirect the write. The random component is what
 *  keeps two concurrent downloads of one asset apart.
 */
function openExclusive(dir, label) {
    const name = `.${path.basename(label)}.${crypto.randomBytes(9).toString("hex")}.part`;
    const file = path.join(dir, name);
    return { fd: fs.openSync(file, "wx", 0o600), path: file };
}

/** Download `url` to `dest` with redirect following (max 5), MANDATORY size
 *  and sha256 verification, a streaming byte ceiling, and per-percent
 *  progress callbacks. Resolves to `dest`. */
function downloadAsset(url, dest, { expectedSize, digest, onProgress } = {}, redirects = 0) {
    let required;
    try { required = requireMetadata({ expectedSize, digest }); }
    catch (err) { return Promise.reject(err); }

    return new Promise((resolve, reject) => {
        let u;
        try { u = new URL(url); } catch { return reject(new Error(`Bad download URL`)); }
        if (u.protocol !== "https:" || !ALLOWED_HOSTS.test(u.hostname)) {
            return reject(new Error(`Refusing download from non-GitHub host: ${u.hostname}`));
        }

        const req = https.get(u, {
            headers: { "User-Agent": "CineSort-updater", "Accept": "application/octet-stream" },
        }, res => {
            // GitHub asset URLs redirect to objects.githubusercontent.com.
            if ([301, 302, 303, 307, 308].includes(res.statusCode)) {
                res.resume();
                if (redirects >= MAX_REDIRECTS) return reject(new Error("Too many redirects"));
                let next;
                try { next = new URL(res.headers.location, u).toString(); }
                catch { return reject(new Error("Bad redirect location")); }
                return resolve(downloadAsset(next, dest, { expectedSize, digest, onProgress },
                                             redirects + 1));
            }
            if (res.statusCode !== 200) {
                res.resume();
                return reject(new Error(`Download failed: HTTP ${res.statusCode}`));
            }

            let staged;
            try { staged = openExclusive(path.dirname(dest), path.basename(dest)); }
            catch (err) {
                res.resume();
                return reject(new Error(`Could not create a staging file: ${err.message}`));
            }
            const tmp = staged.path;
            const out = fs.createWriteStream(null, { fd: staged.fd, autoClose: true });
            const hash = crypto.createHash("sha256");
            const total = required.size;
            let got = 0;
            let lastPct = -1;
            let settled = false;

            const fail = err => {
                if (settled) return;
                settled = true;
                req.destroy();
                res.destroy();
                // Reject only once the partial file is actually gone. The
                // unlink used to be fire-and-forget alongside the reject, so
                // a caller that looked at the staging directory the moment
                // the promise settled could still see the .part — and since
                // openExclusive never reuses a name, a retry left the orphan
                // behind for good. The write stream has to close first:
                // unlinking under a still-open fd removes the path, but a
                // queued chunk can still be flushing when destroy() returns.
                const discard = () => fs.unlink(tmp, () => reject(err));
                const alreadyClosed = out.destroyed || out.closed;
                out.destroy();
                if (alreadyClosed) discard();
                else out.once("close", discard);
            };

            res.on("data", chunk => {
                got += chunk.length;
                if (got > total) {
                    // The ceiling, enforced while the bytes arrive rather than
                    // after: a mirror sending an endless body used to be
                    // written to disk in full and only then refused.
                    return fail(new Error(
                        `The download is longer than this release says (${total} bytes) — `
                        + `stopped after ${got} bytes and discarded it.`));
                }
                hash.update(chunk);
                if (onProgress) {
                    const pct = Math.min(100, Math.round((100 * got) / total));
                    // Extra args are backward-compatible: old callers that
                    // only read the pct keep working; the UI uses the byte
                    // counts for "36 MB of 86 MB".
                    if (pct !== lastPct) { lastPct = pct; onProgress(pct, got, total); }
                }
            });
            res.pipe(out);

            out.on("finish", () => out.close(() => {
                if (settled) return;
                try {
                    if (got !== total) {
                        throw new Error(`Size mismatch: got ${got} bytes, expected ${total}`);
                    }
                    if (hash.digest("hex") !== required.digest) {
                        throw new Error("Checksum mismatch — the download is corrupted or tampered with");
                    }
                    // The final name appears only now, and read-only: a
                    // complete, verified file is not something to write to.
                    fs.chmodSync(tmp, STAGED_MODE);
                    fs.renameSync(tmp, dest);
                    settled = true;
                    resolve(dest);
                } catch (err) {
                    fail(err);
                }
            }));
            out.on("error", fail);
            res.on("error", fail);
        });

        req.on("error", reject);
        // Inactivity timeout (not total duration — big files on slow links are fine).
        req.setTimeout(30000, () => req.destroy(new Error("Download timed out (no data for 30 s)")));
    });
}

/** Re-verify an already-downloaded file (size + sha256) by streaming it —
 *  never loads it into memory. Called immediately before install to close the
 *  window between download-time verification and install-time use: a file
 *  swapped after the download can never reach the package manager. The digest
 *  is mandatory here too, so this can never degrade into a size check.
 *  Resolves to `file`, rejects on any mismatch. */
function verifyFile(file, { expectedSize, digest } = {}) {
    let required;
    try { required = requireMetadata({ expectedSize, digest }); }
    catch (err) { return Promise.reject(err); }

    return new Promise((resolve, reject) => {
        let st;
        try { st = fs.lstatSync(file); }
        catch { return reject(new Error("Downloaded update is no longer there — download it again")); }
        if (!st.isFile()) {
            // A symlink or directory where the staged file was means something
            // replaced it; there is nothing here to hash and trust.
            return reject(new Error("Staged update is not a regular file — refusing to install it"));
        }
        if (st.size !== required.size) {
            return reject(new Error("File size changed since download — refusing to install it"));
        }
        const hash = crypto.createHash("sha256");
        const s = fs.createReadStream(file);
        s.on("data", c => hash.update(c));
        s.on("error", reject);
        s.on("end", () => {
            if (hash.digest("hex") !== required.digest) {
                reject(new Error("File checksum changed since download — refusing to install it"));
            } else {
                resolve(file);
            }
        });
    });
}

/** Replace `target` with `source`, keeping the old file as a recoverable
 *  backup. Returns the backup path, or null when there was nothing to keep.
 *
 *  The staged copy is written beside the target (same filesystem, so the
 *  commit is a rename) under an exclusive random name, never a predictable
 *  `target + ".new"`. The old executable is MOVED aside rather than
 *  overwritten: until the new one has actually started, it is the only thing
 *  that can be launched.
 */
function replaceExecutable(source, target, { mode = 0o755 } = {}) {
    if (fs.existsSync(target + ".backup")) throw new Error("Previous update still awaiting confirmation.");
    const dir = path.dirname(target);
    const staged = openExclusive(dir, path.basename(target));
    fs.closeSync(staged.fd);
    try {
        fs.copyFileSync(source, staged.path);
        fs.chmodSync(staged.path, mode);
    } catch (err) {
        fs.unlinkSync(staged.path);
        throw err;
    }
    let backup = null;
    if (fs.existsSync(target)) {
        backup = `${target}.backup`;
        fs.renameSync(target, backup);
    }
    try {
        fs.renameSync(staged.path, target);
    } catch (err) {
        if (backup) fs.renameSync(backup, target);   // put the old one back
        fs.rmSync(staged.path, { force: true });
        throw err;
    }
    return backup;
}

/** Put a backup made by replaceExecutable() back. True when it was restored. */
function restoreExecutable(backup, target) {
    try {
        if (!backup || !fs.existsSync(backup)) return false;
        fs.chmodSync(backup, 0o755);
        fs.renameSync(backup, target);
        return true;
    } catch {
        return false;
    }
}

/** One value in a desktop-entry Exec line, quoted per the freedesktop spec.
 *
 *  An unquoted path split on its spaces, so an AppImage under "My Apps" gave
 *  a menu entry that ran "/home/me/My" with arguments. Inside double quotes
 *  the spec requires backslash-escaping of `"`, `` ` ``, `$` and `\`.
 */
function desktopExecArg(value) {
    const escaped = String(value).replace(/(["`$\\])/g, "\\$1");
    return `"${escaped}"`;
}

/** Whether the stable ~/.local/bin copy has to be re-staged for `version`.
 *
 *  The old check compared byte size, so a new release that happened to be the
 *  same size left the menu entry pointing at the previous build forever. A
 *  version marker beside the copy is both exact and cheap — hashing 145 MB on
 *  every launch is not something to do for a file we wrote ourselves.
 */
function needsRestage(stablePath, markerPath, version) {
    try {
        if (!fs.existsSync(stablePath)) return true;
        return fs.readFileSync(markerPath, "utf8").trim() !== String(version);
    } catch {
        return true;
    }
}

/** Copy `source` to `stablePath` atomically and record `version` beside it. */
function stageStable(source, stablePath, markerPath, version) {
    const staged = openExclusive(path.dirname(stablePath), path.basename(stablePath));
    fs.closeSync(staged.fd);
    try {
        fs.copyFileSync(source, staged.path);
        fs.chmodSync(staged.path, 0o755);
        fs.renameSync(staged.path, stablePath);
    } catch (err) {
        fs.rmSync(staged.path, { force: true });
        throw err;
    }
    fs.writeFileSync(markerPath, `${version}\n`, { mode: 0o644 });
}

// Called only after the authenticated backend and main page have loaded.
// A supervised launch signals its parent. A deferred launch settles its own
// marker, including markers left by older releases.
function confirmLaunch(marker, image, version, attempt) {
    if (!fs.existsSync(marker)) return !attempt;
    const record = JSON.parse(fs.readFileSync(marker, "utf8"));
    const { target, backup } = record;
    if (!target || !path.isAbsolute(target) || (backup && backup !== target + ".backup"))
        return false;
    // Opening the retained backup is also an explicit recovery path for
    // deferred updates whose replacement exists but cannot start.
    if (!fs.existsSync(target) || (backup && image === backup)) {
        if (!attempt && restoreExecutable(backup, target)) fs.unlinkSync(marker);
        return false;
    }
    if (!image || version !== record.version ||
        fs.realpathSync(image) !== fs.realpathSync(target)) return false;
    if (attempt) {
        if (!/^[a-f0-9]{32}$/.test(attempt)) return false;
        fs.writeFileSync(marker + "." + attempt, "", { flag: "wx", mode: 0o600 });
    } else {
        if (backup) fs.rmSync(backup, { force: true });
        fs.unlinkSync(marker);
    }
    return true;
}

function superviseLaunch(spawn, target, env, marker, timeout = 120000) {
    const attempt = crypto.randomBytes(16).toString("hex");
    const ready = marker + "." + attempt;
    return new Promise((resolve, reject) => {
        const child = spawn(target, [], { detached: true, stdio: "ignore",
            env: { ...env, CINESORT_RESTART_ATTEMPT: attempt } });
        let expired = false;
        const poll = setInterval(() => {
            if (expired || !fs.existsSync(ready)) return;
            cleanup();
            child.unref();
            resolve();
        }, 100);
        const deadline = setTimeout(() => {
            expired = true;
            // Extract-and-run can have a wrapper and a backend in the group.
            if (!child.pid) return child.kill("SIGKILL");
            try { process.kill(-child.pid, "SIGKILL"); }
            catch { child.kill("SIGKILL"); }
        }, timeout);
        function cleanup() {
            clearInterval(poll);
            clearTimeout(deadline);
            child.removeListener("exit", exited);
            try { fs.unlinkSync(ready); } catch { /* absent before readiness */ }
        }
        function exited(code) {
            cleanup();
            reject(new Error(expired ? "Startup timed out" : "Exited before readiness (" + code + ")"));
        }
        child.once("error", err => { cleanup(); reject(err); });
        child.once("exit", exited);
    });
}

module.exports = {
    confirmLaunch, superviseLaunch,
    pickAsset, downloadAsset, verifyFile, stagingDir, openExclusive,
    normalizeDigest, requireMetadata, replaceExecutable, restoreExecutable,
    desktopExecArg, needsRestage, stageStable,
    signedMessage, signatureRequired, verifySignature, requireSignedRelease,
    SUFFIX, ALLOWED_HOSTS, MAX_ASSET_BYTES, MAX_REDIRECTS, STAGED_MODE, STAGING_MODE,
    RELEASE_PUBLIC_KEY, SIGNATURE_SUFFIX, SIGNATURE_CONTEXT, MAX_SIGNATURE_BYTES,
};
