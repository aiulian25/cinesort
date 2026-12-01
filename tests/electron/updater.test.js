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
