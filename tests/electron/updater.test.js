/**
 * The update download/staging boundary — FIX-015.
 *
 * Everything the desktop shell installs passes through electron/updater.js, so
 * this is where "these bytes may become an installer" is decided. No network
 * and no packages: https.get is replaced with a stream this file controls, so
 * a tampered body, an endless body, a squatted staging name and two concurrent
 * downloads are all ordinary test cases.
 */

"use strict";

const test = require("node:test");
const assert = require("node:assert");
const crypto = require("node:crypto");
const fs = require("node:fs");
const https = require("node:https");
const os = require("node:os");
const path = require("node:path");
const { PassThrough } = require("node:stream");

const updater = require("../../electron/updater.js");

const PAYLOAD = Buffer.from("PACKAGE-BYTES");
const DIGEST = crypto.createHash("sha256").update(PAYLOAD).digest("hex");
const GOOD = { expectedSize: PAYLOAD.length, digest: DIGEST };
const ASSET_URL = "https://github.com/aiulian25/cinesort/releases/download/v9/cinesort_9_amd64.deb";

function tmpdir() {
    return fs.mkdtempSync(path.join(os.tmpdir(), "cinesort-updater-"));
}

/** Answer the next https.get(s) with `chunks`; returns the restore function. */
function serve(chunks, { statusCode = 200, headers = {}, perChunkDelay = 0 } = {}) {
    const real = https.get;
    https.get = (u, opts, cb) => {
        const res = new PassThrough();
        res.statusCode = statusCode;
        res.headers = {
            "content-length": String(chunks.reduce((n, c) => n + c.length, 0)),
            ...headers,
        };
        setImmediate(async () => {
            cb(res);
            for (const chunk of chunks) {
                if (perChunkDelay) await new Promise(r => setTimeout(r, perChunkDelay));
                res.write(chunk);
            }
            res.end();
        });
        return { on() { return this; }, setTimeout() { return this; }, destroy() {} };
    };
    return () => { https.get = real; };
}

/** Answer with `count` redirects to `location`, then the payload. */
function serveRedirects(count, location, chunks = [PAYLOAD]) {
    const real = https.get;
    let seen = 0;
    https.get = (u, opts, cb) => {
        const res = new PassThrough();
        if (seen++ < count) {
            res.statusCode = 302;
            res.headers = { location };
        } else {
            res.statusCode = 200;
            res.headers = { "content-length": String(chunks[0].length) };
        }
        setImmediate(() => {
            cb(res);
            if (res.statusCode === 200) { for (const c of chunks) res.write(c); }
            res.end();
        });
        return { on() { return this; }, setTimeout() { return this; }, destroy() {} };
    };
    return () => { https.get = real; };
}

function partFiles(dir) {
    return fs.readdirSync(dir).filter(n => n.endsWith(".part"));
}

// ── verification is not optional ─────────────────────────────────────────

test("a release that publishes no checksum is not downloaded", async () => {
    const dir = tmpdir();
    const restore = serve([PAYLOAD]);
    await assert.rejects(
        updater.downloadAsset(ASSET_URL, path.join(dir, "pkg.deb"),
                              { expectedSize: PAYLOAD.length }),
        /does not publish a sha256 checksum/);
    restore();
    assert.deepStrictEqual(fs.readdirSync(dir), []);
});

test("a release that publishes no size is not downloaded", async () => {
    const dir = tmpdir();
    await assert.rejects(
        updater.downloadAsset(ASSET_URL, path.join(dir, "pkg.deb"), { digest: DIGEST }),
        /does not publish a size/);
    assert.deepStrictEqual(fs.readdirSync(dir), []);
});

test("an install-time check with no checksum is refused too", async () => {
    const dir = tmpdir();
    const file = path.join(dir, "pkg.deb");
    fs.writeFileSync(file, PAYLOAD);
    await assert.rejects(updater.verifyFile(file, { expectedSize: PAYLOAD.length }),
                         /does not publish a sha256 checksum/);
    // …and the same file passes once the release describes it.
    assert.strictEqual(await updater.verifyFile(file, GOOD), file);
});

test("a digest in any accepted spelling is the same digest", () => {
    assert.strictEqual(updater.normalizeDigest(`sha256:${DIGEST.toUpperCase()}`), DIGEST);
    assert.strictEqual(updater.normalizeDigest(DIGEST), DIGEST);
    assert.strictEqual(updater.normalizeDigest("sha256:short"), "");
    assert.strictEqual(updater.normalizeDigest("md5:" + "a".repeat(32)), "");
    assert.strictEqual(updater.normalizeDigest(null), "");
});

test("tampered bytes never reach the final name", async () => {
    const dir = tmpdir();
    const dest = path.join(dir, "pkg.deb");
    const restore = serve([Buffer.from("PACKAGE-BYTEZ")]);   // same length, one byte off
    await assert.rejects(updater.downloadAsset(ASSET_URL, dest, GOOD), /Checksum mismatch/);
    restore();
    assert.strictEqual(fs.existsSync(dest), false);
    assert.deepStrictEqual(partFiles(dir), []);
});

test("a truncated download never reaches the final name", async () => {
    const dir = tmpdir();
    const dest = path.join(dir, "pkg.deb");
    const restore = serve([PAYLOAD.subarray(0, 5)]);
    await assert.rejects(updater.downloadAsset(ASSET_URL, dest, GOOD), /Size mismatch/);
    restore();
    assert.strictEqual(fs.existsSync(dest), false);
});

test("a verified download lands read-only", async () => {
    const dir = tmpdir();
    const dest = path.join(dir, "pkg.deb");
    const restore = serve([PAYLOAD]);
    assert.strictEqual(await updater.downloadAsset(ASSET_URL, dest, GOOD), dest);
    restore();
    assert.strictEqual(fs.readFileSync(dest).toString(), PAYLOAD.toString());
    assert.strictEqual(fs.statSync(dest).mode & 0o777, updater.STAGED_MODE);
    assert.deepStrictEqual(partFiles(dir), []);
});

// ── the body cannot run away with the disk ───────────────────────────────

test("a response longer than the release says is cut off mid-stream", async () => {
    const dir = tmpdir();
    const dest = path.join(dir, "pkg.deb");
    const megabyte = Buffer.alloc(1024 * 1024, 0x41);
    // Four chunks offered; the first already exceeds a 13-byte asset.
    const restore = serve([megabyte, megabyte, megabyte, megabyte]);
    await assert.rejects(updater.downloadAsset(ASSET_URL, dest, GOOD),
                         /longer than this release says/);
    restore();
    assert.strictEqual(fs.existsSync(dest), false);
    assert.deepStrictEqual(partFiles(dir), []);
});

test("an asset the release claims is absurdly large is refused before any request", async () => {
    const dir = tmpdir();
    let requested = false;
    const real = https.get;
    https.get = () => { requested = true; throw new Error("should not be reached"); };
    await assert.rejects(
        updater.downloadAsset(ASSET_URL, path.join(dir, "pkg.deb"),
                              { expectedSize: updater.MAX_ASSET_BYTES + 1, digest: DIGEST }),
        /larger than the/);
    https.get = real;
    assert.strictEqual(requested, false);
});

// ── where the bytes are allowed to come from ─────────────────────────────

test("a non-GitHub host is refused", async () => {
    await assert.rejects(
        updater.downloadAsset("https://evil.example/pkg.deb", path.join(tmpdir(), "p.deb"), GOOD),
        /non-GitHub host/);
});

test("plain HTTP is refused", async () => {
    await assert.rejects(
        updater.downloadAsset("http://github.com/pkg.deb", path.join(tmpdir(), "p.deb"), GOOD),
        /non-GitHub host/);
});

test("a redirect off GitHub is refused", async () => {
    const dir = tmpdir();
    const restore = serveRedirects(1, "https://evil.example/pkg.deb");
    await assert.rejects(updater.downloadAsset(ASSET_URL, path.join(dir, "p.deb"), GOOD),
                         /non-GitHub host/);
    restore();
});

test("GitHub's own asset redirect is followed", async () => {
    const dir = tmpdir();
    const dest = path.join(dir, "pkg.deb");
    const restore = serveRedirects(1, "https://objects.githubusercontent.com/pkg.deb");
    assert.strictEqual(await updater.downloadAsset(ASSET_URL, dest, GOOD), dest);
    restore();
});

test("a redirect loop is capped", async () => {
    const dir = tmpdir();
    const restore = serveRedirects(99, "https://github.com/again");
    await assert.rejects(updater.downloadAsset(ASSET_URL, path.join(dir, "p.deb"), GOOD),
                         /Too many redirects/);
    restore();
});

// ── staging is private and unshared ──────────────────────────────────────

test("the staging directory is created private to this user", () => {
    const base = tmpdir();
    const dir = updater.stagingDir(base);
    assert.strictEqual(fs.statSync(dir).mode & 0o777, updater.STAGING_MODE);
    // An existing directory from an older version is tightened, not accepted.
    fs.chmodSync(dir, 0o755);
    assert.strictEqual(fs.statSync(updater.stagingDir(base)).mode & 0o777, updater.STAGING_MODE);
});

test("a staging name planted in advance cannot redirect the write", () => {
    const dir = tmpdir();
    const victim = path.join(dir, "somebody-elses-file");
    fs.writeFileSync(victim, "");
    // The name openExclusive would produce is random, so the realistic attack
    // is to plant the name itself — which O_EXCL refuses outright.
    const planted = path.join(dir, ".pkg.deb.planted.part");
    fs.symlinkSync(victim, planted);
    assert.throws(() => fs.openSync(planted, "wx", 0o600), /EEXIST/);
    const staged = updater.openExclusive(dir, "pkg.deb");
    fs.closeSync(staged.fd);
    assert.notStrictEqual(staged.path, planted);
    assert.strictEqual(fs.lstatSync(staged.path).isSymbolicLink(), false);
    assert.strictEqual(fs.readFileSync(victim).length, 0);
});

test("two staging files for one asset are never the same file", () => {
    const dir = tmpdir();
    const names = new Set();
    for (let i = 0; i < 20; i++) {
        const staged = updater.openExclusive(dir, "cinesort_9_amd64.deb");
        fs.closeSync(staged.fd);
        names.add(staged.path);
    }
    assert.strictEqual(names.size, 20);
});

test("two concurrent downloads of one asset both finish correctly", async () => {
    const dir = tmpdir();
    const dest = path.join(dir, "pkg.deb");
    const restore = serve([PAYLOAD.subarray(0, 6), PAYLOAD.subarray(6)], { perChunkDelay: 20 });
    const results = await Promise.all([
        updater.downloadAsset(ASSET_URL, dest, GOOD),
        updater.downloadAsset(ASSET_URL, dest, GOOD),
    ]);
    restore();
    assert.deepStrictEqual(results, [dest, dest]);
    assert.strictEqual(fs.readFileSync(dest).toString(), PAYLOAD.toString());
    assert.deepStrictEqual(partFiles(dir), []);
});

test("a staged file replaced by a symlink before install is refused", async () => {
    const dir = tmpdir();
    const dest = path.join(dir, "pkg.deb");
    const elsewhere = path.join(dir, "attacker.deb");
    fs.writeFileSync(elsewhere, PAYLOAD);          // same bytes, same size
    fs.symlinkSync(elsewhere, dest);
    await assert.rejects(updater.verifyFile(dest, GOOD), /not a regular file/);
});

// ── replacing the running executable ─────────────────────────────────────

test("the previous executable is kept and can be put back", () => {
    const dir = tmpdir();
    const target = path.join(dir, "CineSort.AppImage");
    const incoming = path.join(dir, "new.AppImage");
    fs.writeFileSync(target, "OLD BUILD");
    fs.writeFileSync(incoming, "NEW BUILD");

    const backup = updater.replaceExecutable(incoming, target);

    assert.strictEqual(fs.readFileSync(target).toString(), "NEW BUILD");
    assert.strictEqual(fs.statSync(target).mode & 0o777, 0o755);
    assert.strictEqual(fs.readFileSync(backup).toString(), "OLD BUILD");
    // No predictable `.new` left behind, and nothing else in the directory.
    assert.strictEqual(fs.existsSync(target + ".new"), false);
    assert.deepStrictEqual(partFiles(dir), []);

    assert.strictEqual(updater.restoreExecutable(backup, target), true);
    assert.strictEqual(fs.readFileSync(target).toString(), "OLD BUILD");
    assert.strictEqual(fs.existsSync(backup), false);
});

test("a first install with nothing to replace reports no backup", () => {
    const dir = tmpdir();
    const target = path.join(dir, "CineSort.AppImage");
    fs.writeFileSync(path.join(dir, "new.AppImage"), "NEW BUILD");

    assert.strictEqual(updater.replaceExecutable(path.join(dir, "new.AppImage"), target), null);
    assert.strictEqual(fs.readFileSync(target).toString(), "NEW BUILD");
});

test("restoring a backup that is gone fails without throwing", () => {
    const dir = tmpdir();
    assert.strictEqual(updater.restoreExecutable(path.join(dir, "nope.backup"),
                                                 path.join(dir, "t")), false);
    assert.strictEqual(updater.restoreExecutable(null, path.join(dir, "t")), false);
});

// ── the stable launcher copy ─────────────────────────────────────────────

test("a same-size new version still re-stages the stable copy", () => {
    const dir = tmpdir();
    const stable = path.join(dir, "CineSort.AppImage");
    const marker = `${stable}.version`;
    const running = path.join(dir, "running.AppImage");

    fs.writeFileSync(running, "AAAA");
    assert.strictEqual(updater.needsRestage(stable, marker, "1.6.1"), true);
    updater.stageStable(running, stable, marker, "1.6.1");
    assert.strictEqual(updater.needsRestage(stable, marker, "1.6.1"), false);

    // A new release of EXACTLY the same byte size: the old size comparison
    // left the menu entry on the previous build.
    fs.writeFileSync(running, "BBBB");
    assert.strictEqual(updater.needsRestage(stable, marker, "1.7.0"), true);
    updater.stageStable(running, stable, marker, "1.7.0");
    assert.strictEqual(fs.readFileSync(stable).toString(), "BBBB");
    assert.strictEqual(fs.readFileSync(marker, "utf8").trim(), "1.7.0");
    assert.strictEqual(fs.statSync(stable).mode & 0o777, 0o755);
});

test("a missing copy or marker means re-stage", () => {
    const dir = tmpdir();
    const stable = path.join(dir, "CineSort.AppImage");
    const marker = `${stable}.version`;
    assert.strictEqual(updater.needsRestage(stable, marker, "1.6.1"), true);
    fs.writeFileSync(stable, "x");
    assert.strictEqual(updater.needsRestage(stable, marker, "1.6.1"), true);
});

// ── the desktop entry ────────────────────────────────────────────────────

test("a path with spaces produces one launchable command", () => {
    assert.strictEqual(updater.desktopExecArg("/home/me/My Apps/CineSort.AppImage"),
                       '"/home/me/My Apps/CineSort.AppImage"');
});

test("the characters the desktop-entry spec reserves are escaped", () => {
    assert.strictEqual(updater.desktopExecArg('/a/b"c'), '"/a/b\\"c"');
    assert.strictEqual(updater.desktopExecArg("/a/$HOME/x"), '"/a/\\$HOME/x"');
    assert.strictEqual(updater.desktopExecArg("/a/b\\c"), '"/a/b\\\\c"');
    assert.strictEqual(updater.desktopExecArg("/a/`id`"), '"/a/\\`id\\`"');
});

// ── asset selection (unchanged behaviour, still pinned) ──────────────────

test("each package type and arch picks its own asset", () => {
    const assets = [
        { name: "cinesort_1.7.0_amd64.deb" }, { name: "cinesort_1.7.0_arm64.deb" },
        { name: "cinesort-1.7.0.x86_64.rpm" }, { name: "cinesort-1.7.0.aarch64.rpm" },
        { name: "CineSort-1.7.0.AppImage" }, { name: "CineSort-1.7.0-arm64.AppImage" },
    ];
    assert.strictEqual(updater.pickAsset(assets, "deb", "x64").name, "cinesort_1.7.0_amd64.deb");
    assert.strictEqual(updater.pickAsset(assets, "rpm", "arm64").name, "cinesort-1.7.0.aarch64.rpm");
    assert.strictEqual(updater.pickAsset(assets, "appimage", "x64").name, "CineSort-1.7.0.AppImage");
    assert.strictEqual(updater.pickAsset(assets, "appimage", "arm64").name,
                       "CineSort-1.7.0-arm64.AppImage");
    assert.strictEqual(updater.pickAsset(assets, "snap", "x64"), null);
    assert.strictEqual(updater.pickAsset(null, "deb", "x64"), null);
});

// ── M-5: a release can be signed, and a signed build insists on it ───────
//
// The digest alone comes from the same place as the bytes, and deb/rpm
// install as root through pkexec — so publishing a release used to be enough
// to ship root code. Keys here are throwaway pairs made for each test.

const signer = require("../../tools/sign_release.js");

function keyPair() {
    const { publicKey, privateKey } = crypto.generateKeyPairSync("ed25519");
    return {
        publicPem: publicKey.export({ type: "spki", format: "pem" }),
        privateKey,
        privatePem: privateKey.export({ type: "pkcs8", format: "pem" }),
    };
}

function sign(privateKey, name, digest) {
    return crypto.sign(null, updater.signedMessage(name, digest), privateKey).toString("base64");
}

const SIGNED_NAME = "cinesort_9_amd64.deb";

test("a valid signature over the name and digest verifies", () => {
    const keys = keyPair();
    const signature = sign(keys.privateKey, SIGNED_NAME, DIGEST);

    assert.strictEqual(updater.verifySignature(SIGNED_NAME, DIGEST, signature, keys.publicPem), true);
});

test("a signature does not cover a different package", () => {
    const keys = keyPair();
    const signature = sign(keys.privateKey, SIGNED_NAME, DIGEST);
    const other = crypto.createHash("sha256").update("OTHER").digest("hex");

    assert.strictEqual(updater.verifySignature(SIGNED_NAME, other, signature, keys.publicPem), false);
});

test("an old signed package cannot be republished under a newer name", () => {
    // The name carries the version; binding it stops a downgrade to a
    // signed-but-vulnerable release.
    const keys = keyPair();
    const signature = sign(keys.privateKey, "cinesort_1_amd64.deb", DIGEST);

    assert.strictEqual(updater.verifySignature(SIGNED_NAME, DIGEST, signature, keys.publicPem), false);
});

test("a signature by any other key is refused", () => {
    const trusted = keyPair();
    const stranger = keyPair();
    const signature = sign(stranger.privateKey, SIGNED_NAME, DIGEST);

    assert.strictEqual(updater.verifySignature(SIGNED_NAME, DIGEST, signature, trusted.publicPem), false);
});

test("garbage never verifies and never throws", () => {
    const keys = keyPair();
    for (const signature of ["", "not base64 at all!!", "AAAA", null]) {
        assert.strictEqual(updater.verifySignature(SIGNED_NAME, DIGEST, signature, keys.publicPem), false);
    }
    assert.strictEqual(updater.verifySignature(SIGNED_NAME, DIGEST, "AAAA", "not a key"), false);
    assert.strictEqual(updater.verifySignature(SIGNED_NAME, "md5:abc", "AAAA", keys.publicPem), false);
});

test("without an embedded key nothing is required and nothing is fetched", async () => {
    const real = https.get;
    let fetched = false;
    https.get = () => { fetched = true; throw new Error("should not be reached"); };
    try {
        await updater.requireSignedRelease({ name: SIGNED_NAME, digest: DIGEST }, [], tmpdir(), "");
    } finally {
        https.get = real;
    }
    assert.strictEqual(fetched, false);
    assert.strictEqual(updater.signatureRequired(""), false);
});

test("a signed build refuses a release that carries no signature", async () => {
    const keys = keyPair();
    await assert.rejects(
        updater.requireSignedRelease({ name: SIGNED_NAME, digest: DIGEST }, [], tmpdir(), keys.publicPem),
        /is not signed/);
});

function signatureAsset(text) {
    const body = Buffer.from(text);
    return {
        name: `${SIGNED_NAME}${updater.SIGNATURE_SUFFIX}`,
        url: ASSET_URL + updater.SIGNATURE_SUFFIX,
        size: body.length,
        digest: crypto.createHash("sha256").update(body).digest("hex"),
        body,
    };
}

test("a signed build accepts a release with a valid signature, and cleans up", async () => {
    const keys = keyPair();
    const asset = signatureAsset(sign(keys.privateKey, SIGNED_NAME, DIGEST) + "\n");
    const dir = tmpdir();
    const restore = serve([asset.body]);
    try {
        await updater.requireSignedRelease({ name: SIGNED_NAME, digest: DIGEST }, [asset], dir, keys.publicPem);
    } finally {
        restore();
    }
    assert.deepStrictEqual(fs.readdirSync(dir), []);
});

test("a signed build refuses a release whose signature does not verify", async () => {
    const trusted = keyPair();
    const stranger = keyPair();
    const asset = signatureAsset(sign(stranger.privateKey, SIGNED_NAME, DIGEST));
    const dir = tmpdir();
    const restore = serve([asset.body]);
    try {
        await assert.rejects(
            updater.requireSignedRelease({ name: SIGNED_NAME, digest: DIGEST }, [asset], dir, trusted.publicPem),
            /does not verify/);
    } finally {
        restore();
    }
    assert.deepStrictEqual(fs.readdirSync(dir), []);
});

test("something far too large to be a signature is refused before download", async () => {
    const keys = keyPair();
    const huge = { name: `${SIGNED_NAME}${updater.SIGNATURE_SUFFIX}`, url: ASSET_URL,
                   size: updater.MAX_SIGNATURE_BYTES + 1, digest: DIGEST };
    await assert.rejects(
        updater.requireSignedRelease({ name: SIGNED_NAME, digest: DIGEST }, [huge], tmpdir(), keys.publicPem),
        /too large to be a signature/);
});

test("the signing tool writes signatures the updater accepts", () => {
    const keys = keyPair();
    const dir = tmpdir();
    const keyFile = path.join(dir, "release.pem");
    fs.writeFileSync(keyFile, keys.privatePem);
    const pkg = path.join(dir, SIGNED_NAME);
    fs.writeFileSync(pkg, PAYLOAD);

    assert.strictEqual(signer.main([keyFile, pkg], keys.publicPem), 0);

    const signature = fs.readFileSync(`${pkg}${updater.SIGNATURE_SUFFIX}`, "utf8");
    assert.strictEqual(updater.verifySignature(SIGNED_NAME, DIGEST, signature, keys.publicPem), true);
});

test("the signing tool refuses to let an unsigned release follow a signed build", () => {
    const keys = keyPair();
    assert.strictEqual(signer.main(["", "whatever.deb"], keys.publicPem), 1);
});

test("the signing tool refuses a key the build does not trust", () => {
    const trusted = keyPair();
    const stranger = keyPair();
    const dir = tmpdir();
    const keyFile = path.join(dir, "wrong.pem");
    fs.writeFileSync(keyFile, stranger.privatePem);
    const pkg = path.join(dir, SIGNED_NAME);
    fs.writeFileSync(pkg, PAYLOAD);

    assert.strictEqual(signer.main([keyFile, pkg], trusted.publicPem), 1);
    assert.strictEqual(fs.existsSync(`${pkg}${updater.SIGNATURE_SUFFIX}`), false);
});

test("with no key and none embedded, the release goes out unsigned, as before", () => {
    assert.strictEqual(signer.main(["", "whatever.deb"], ""), 0);
});

test("the shell checks the signature before downloading the package", () => {
    // main.js runs under Electron, so the order is checked in its source:
    // the signature needs only metadata, and checking it after a 140 MB
    // download would fetch a forged package before refusing it.
    const source = fs.readFileSync(path.join(__dirname, "../../electron/main.js"), "utf8");
    const handler = source.slice(source.indexOf('"update:download"'));
    const signatureCheck = handler.indexOf("await requireSignedRelease(");
    const packageDownload = handler.indexOf("await downloadAsset(asset.url");

    assert.ok(signatureCheck > 0, "the download handler no longer checks signatures");
    assert.ok(signatureCheck < packageDownload, "the signature is checked after the download");
});

const { EventEmitter } = require("node:events");
const desktop = fs.readFileSync(path.join(__dirname, "../../electron/main.js"), "utf8");
const section = (start, end) => desktop.slice(desktop.indexOf(start), desktop.indexOf(end, desktop.indexOf(start)));

for (const scenario of ["throw", "error", "exit", "wrong image", "success"]) {
    test("restart handoff: " + scenario, async t => {
        const dir = tmpdir();
        t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
        const target = path.join(dir, "Cine Sort.AppImage");
        const file = path.join(dir, "stage");
        const marker = path.join(dir, "pending-restart.json");
        fs.writeFileSync(target, "old");
        fs.writeFileSync(file, "new", { mode: 0o400 });
        const backup = updater.replaceExecutable(file, target);
        assert.throws(() => updater.replaceExecutable(file, target), /awaiting confirmation/);
        fs.writeFileSync(marker, JSON.stringify({ version: "2", target, backup }));
        assert.equal(updater.confirmLaunch(marker, file, "2"), false);
        assert.equal(updater.confirmLaunch(marker, target, "1"), false);
        const calls = [];
        let restart;
        const backend = new EventEmitter();
        backend.kill = () => calls.push("drain");
        const context = {
            ...updater, fs, setTimeout, clearTimeout, console,
            process: { env: {} }, fromOwnPage: () => true, hasFuse2: () => false,
            pendingRestart: { mode: "spawn", latest: "2", target, backup },
            ipcMain: { handle: (_, fn) => { restart = fn; } },
            restartMarkerPath: () => marker, pyProc: backend, currentPython: "python",
            quitting: false, recovering: false, backendUp: true, mainWindow: null,
            dialog: { showErrorBox: () => calls.push("report") },
            startPython: () => calls.push("recover"), waitForServer: async () => {},
            app: {
                releaseSingleInstanceLock: () => calls.push("release"),
                requestSingleInstanceLock: () => calls.push("lock") > 0,
                quit: () => calls.push("quit"),
            },
            spawn(command, args, options) {
                calls.push("launch");
                if (scenario === "throw") throw new Error("denied");
                const child = new EventEmitter();
                child.unref = () => calls.push("ready");
                setImmediate(() => {
                    assert.ok(fs.existsSync(backup) && fs.existsSync(marker));
                    if (scenario === "error") return child.emit("error", new Error("denied"));
                    if (scenario === "exit") return child.emit("exit", 0);
                    const ok = updater.confirmLaunch(marker, scenario === "success" ? command : file,
                                                     "2", options.env.CINESORT_RESTART_ATTEMPT);
                    assert.ok(fs.existsSync(backup));
                    if (!ok) child.emit("exit", 1);
                });
                return child;
            },
        };
        require("node:vm").runInNewContext(section("let handingOff =", "// ──") +
            section("const BACKEND_STOP_TIMEOUT_MS =", 'app.on("before-quit"'), context);
        const run = restart();
        assert.deepEqual(calls, ["drain"]);
        assert.equal((await restart()).ok, false);
        backend.emit("close");
        const success = scenario === "success";
        assert.equal((await run).ok, success);
        assert.deepEqual(calls, ["drain", "release", "launch", ...(success
            ? ["ready", "quit"] : ["lock", "recover", "report"])]);
        assert.equal(fs.readFileSync(target, "utf8"), success ? "new" : "old");
        fs.accessSync(target, fs.constants.X_OK);
        assert.ok(!fs.existsSync(backup) && !fs.existsSync(marker));
    });
}

test("tray hides ordinary closes but lets intentional quit finish after drain", async () => {
    const app = new EventEmitter();
    const mainWindow = new EventEmitter();
    let hidden = 0;
    mainWindow.hide = () => hidden++;
    const context = { app, mainWindow, trayEnabled: true, handingOff: false,
        pyProc: null, quitting: false };
    require("node:vm").runInNewContext(section('mainWindow.on("close",', 'mainWindow.on("closed",')
        + desktop.slice(desktop.indexOf("const BACKEND_STOP_TIMEOUT_MS =")), context);
    const event = { preventDefault() {} };
    mainWindow.emit("close", event);
    assert.equal(hidden, 1);
    app.emit("before-quit", event);
    mainWindow.emit("close", event);
    assert.equal(hidden, 1);
});

test("timeout waits for the failed launcher to exit", async () => {
    const child = new EventEmitter();
    let stopped = false;
    child.kill = () => setImmediate(() => {
        stopped = true;
        child.emit("exit", null);
    });
    await assert.rejects(updater.superviseLaunch(() => child, "unused", {}, "unused", 10), /timed out/);
    assert.ok(stopped);
});

test("opening a retained legacy backup restores an unusable target", t => {
    const dir = tmpdir();
    t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
    const target = path.join(dir, "CineSort.AppImage");
    const backup = target + ".backup";
    const marker = path.join(dir, "pending-restart.json");
    fs.writeFileSync(target, "broken");
    fs.writeFileSync(backup, "working");
    fs.writeFileSync(marker, JSON.stringify({ version: "2", target, backup }));
    updater.confirmLaunch(marker, backup, "1");
    assert.equal(fs.readFileSync(target, "utf8"), "working");
    assert.ok(!fs.existsSync(marker));
});

test("external install is announced once and the shell keeps restart state", () => {
    const messages = [];
    let read;
    const context = {
        app: { getVersion: () => "1" }, pendingRestart: null,
        ipcMain: { handle: (channel, fn) => { assert.equal(channel, "update:pending"); read = fn; } },
        fromOwnPage: event => event.own, fs: { readFileSync: () => '{"version":"2"}' },
        path, process: { resourcesPath: "/test" },
        mainWindow: { webContents: { send: (...args) => messages.push(args) } },
    };
    require("node:vm").runInNewContext(section("let updatePromptShown", "function findCwd"), context);
    assert.equal(read({ own: true }), null);
    context.checkInstalledVersionChanged();
    context.checkInstalledVersionChanged();
    assert.equal(messages.length, 1);
    assert.equal(read({ own: false }), null);
    assert.deepEqual(structuredClone(read({ own: true })), { latest: "2", running: "1", mode: "relaunch" });
    context.pendingRestart = { latest: "3", mode: "spawn", target: "/private", backup: "/backup" };
    assert.deepEqual(structuredClone(read({ own: true })), { latest: "3", running: "1", mode: "spawn" });
});

test("desktop help hands only named destinations to the OS browser", async () => {
    const opened = [], handlers = {};
    const context = { ipcMain: { handle: (key, fn) => { handlers[key] = fn; } },
        shell: { openExternal: url => opened.push(url) }, fromOwnPage: event => event.own,
        process: { arch: 'x64', env: { APPIMAGE: '/example' } }, pickAsset: updater.pickAsset };
    require("node:vm").runInNewContext(section("const HELP_LINKS", "// ── Update download")
        + section("function detectPackageType", 'ipcMain.handle("update:download"'), context);
    const open = handlers['shell:openHelp'], own = { own: true };
    for (const name of ['tmdb', 'omdb', 'acoustid', 'releases']) assert.ok(await open(own, name, '2.0.0'));
    assert.equal(await open({}, 'tmdb'), false);
    assert.equal(await open(own, 'unknown'), false);
    assert.deepEqual(opened, ['https://www.themoviedb.org/settings/api', 'https://www.omdbapi.com/apikey.aspx',
        'https://acoustid.org/new-application', 'https://github.com/aiulian25/cinesort/releases/tag/v2.0.0']);
    assert.equal(handlers['update:supports'](own, ['other.rpm']), false);
    assert.equal(handlers['update:supports'](own, ['CineSort.AppImage']), true);
});

test("tray Open recreates one window on the running backend and then focuses it", () => {
    const windows = [];
    const context = {
        mainWindow: null, trayEnabled: true, quitting: false, handingOff: false,
        backendUp: true, pyProc: {}, PORT: 49123, getIconPath: () => null,
        path, __dirname, checkInstalledVersionChanged() {}, console,
        BrowserWindow: class extends EventEmitter {
            constructor(options) { super(); windows.push(this); this.options = options; }
            isDestroyed() { return false; }
            isMinimized() { return false; }
            show() {}
            focus() { this.focused = true; }
            async loadURL(url) { this.url = url; }
        },
    };
    require("node:vm").runInNewContext(section("function createMainWindow(", "app.whenReady()")
        + section("function showMainWindow()", "function buildTrayMenu"), context);
    context.showMainWindow();
    windows[0].emit("closed");
    context.showMainWindow();
    context.showMainWindow();
    assert.equal(windows.length, 2);
    assert.equal(windows[1].url, "http://127.0.0.1:49123");
    assert.equal(windows[1].options.webPreferences.sandbox, true);
    assert.ok(windows[1].focused);
    assert.equal(windows[1].listenerCount("focus"), 1);
});

test("AppImage registration respects system installs and packaged icon dimensions", t => {
    const home = fs.mkdtempSync(path.join(os.tmpdir(), "cinesort-icons-"));
    t.after(() => fs.rmSync(home, { recursive: true, force: true }));
    const icons = path.join(home, "usr/share/icons/hicolor");
    const resourcesPath = path.join(home, "resources");
    const sizes = [16, 24, 32, 48, 64, 96, 128, 256, 512];
    for (const size of sizes) {
        const dir = path.join(icons, size + "x" + size, "apps");
        fs.mkdirSync(dir, { recursive: true });
        fs.copyFileSync(path.join(__dirname, "../../build/icons", size + "x" + size + ".png"),
            path.join(dir, "cinesort.png"));
    }
    let system = false;
    const context = {
        path, os: { homedir: () => home }, console, __dirname: path.join(home, "electron"),
        process: { resourcesPath, env: { APPIMAGE: path.join(home, ".local/bin/CineSort.AppImage") } },
        hasFuse2: () => true, desktopExecArg: updater.desktopExecArg, execFileSync() {},
        fs: { ...fs, existsSync: file => file.startsWith(home) ? fs.existsSync(file) : system },
    };
    fs.mkdirSync(resourcesPath);
    fs.writeFileSync(path.join(resourcesPath, "CineSort.png"), "fallback");
    require("node:vm").runInNewContext(section("function installDesktopEntry()", "// Shown the instant"), context);
    context.installDesktopEntry();
    const launcher = path.join(home, ".local/share/applications/cinesort.desktop");
    assert.match(fs.readFileSync(launcher, "utf8"), /Exec=.*CineSort\.AppImage/);
    for (const size of sizes) {
        const png = fs.readFileSync(path.join(home, ".local/share/icons/hicolor",
            size + "x" + size, "apps/cinesort.png"));
        assert.deepEqual([png.readUInt32BE(16), png.readUInt32BE(20)], [size, size]);
    }
    system = true;
    context.installDesktopEntry();
    assert.ok(!fs.existsSync(launcher));
});
