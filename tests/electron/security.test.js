/* What the desktop shell trusts — FIX-006.
 *
 * Run by `node --test tests/electron/security.test.js`, and from the Python
 * suite through tests/test_electron_security.py so one `pytest` covers both.
 *
 * These are the predicates main.js decides with. They are tested here because
 * the alternative is a code review of four separate judgement calls that only
 * ever run on a user's machine. */

const test = require("node:test");
const assert = require("node:assert");

const {
    instanceId, isOwnBackendHealth, isTrustedUrl, sandboxStatus,
} = require("../../electron/security.js");

const PORT = 47299;
const SPLASH = "data:text/html;charset=utf-8,%3Chtml%3E";

// ── the window may only be in two places ─────────────────────────────────

test("its own backend origin is trusted", () => {
    for (const url of [`http://127.0.0.1:${PORT}/`,
                       `http://127.0.0.1:${PORT}/api/scan`,
                       `http://localhost:${PORT}/static/app.js`]) {
        assert.ok(isTrustedUrl(url, { port: PORT, splashUrl: SPLASH }), url);
    }
});

test("the splash document it built itself is trusted", () => {
    assert.ok(isTrustedUrl(SPLASH, { port: PORT, splashUrl: SPLASH }));
    // ...but not any other data: URL.
    assert.ok(!isTrustedUrl("data:text/html,<script>alert(1)</script>",
                            { port: PORT, splashUrl: SPLASH }));
});

test("everything else is refused", () => {
    const hostile = [
        "https://attacker.example/",
        "http://attacker.example/",
        `http://127.0.0.1:${PORT + 1}/`,          // another local service
        `https://127.0.0.1:${PORT}/`,             // right port, wrong scheme
        `http://127.0.0.1.attacker.example:${PORT}/`,
        `http://attacker.example:${PORT}/`,
        "file:///etc/passwd",
        "javascript:alert(1)",
        "",
        null,
        undefined,
    ];
    for (const url of hostile) {
        assert.ok(!isTrustedUrl(url, { port: PORT, splashUrl: SPLASH }), String(url));
    }
});

test("a port is compared as a number, not as text", () => {
    assert.ok(isTrustedUrl(`http://127.0.0.1:${PORT}/`,
                           { port: String(PORT), splashUrl: SPLASH }));
    assert.ok(!isTrustedUrl("http://127.0.0.1:4729/", { port: PORT }));
});

// ── readiness ────────────────────────────────────────────────────────────

const INSTANCE = instanceId("a-launch-token");

test("the real backend's health answer is accepted", () => {
    const body = JSON.stringify({ status: "ok", instance: INSTANCE });
    assert.ok(isOwnBackendHealth(200, body, INSTANCE));
});

test("a foreign listener on the same port is not readiness", () => {
    // The reproduction: the old check resolved on a 404 from a stranger in 7ms.
    assert.ok(!isOwnBackendHealth(404, "<h1>not CineSort at all</h1>", INSTANCE));
    assert.ok(!isOwnBackendHealth(200, "<h1>not CineSort at all</h1>", INSTANCE));
    // A squatter that knows the shape but not the token.
    assert.ok(!isOwnBackendHealth(200, JSON.stringify({ status: "ok" }), INSTANCE));
    assert.ok(!isOwnBackendHealth(
        200, JSON.stringify({ status: "ok", instance: instanceId("guessed") }), INSTANCE));
});

test("a non-200 from our own backend is not readiness either", () => {
    const body = JSON.stringify({ status: "ok", instance: INSTANCE });
    for (const status of [301, 401, 403, 500, 503]) {
        assert.ok(!isOwnBackendHealth(status, body, INSTANCE));
    }
});

test("without a token the digest cannot be demanded", () => {
    // A server deployment: no CINESORT_TOKEN, so no instance to compare.
    assert.ok(isOwnBackendHealth(200, JSON.stringify({ status: "ok", instance: "" }), ""));
    assert.ok(!isOwnBackendHealth(200, JSON.stringify({ status: "starting" }), ""));
});

test("the instance digest is stable, 32 hex characters, and token-specific", () => {
    assert.match(INSTANCE, /^[0-9a-f]{32}$/);
    assert.strictEqual(INSTANCE, instanceId("a-launch-token"));
    assert.notStrictEqual(INSTANCE, instanceId("a-launch-token "));
    assert.strictEqual(instanceId(""), "");
    assert.strictEqual(instanceId(undefined), "");
    // Must match app/core/auth.py's instance_id() for token "abc"; the two
    // implementations are the two halves of one handshake.
    assert.strictEqual(instanceId("abc"), "873de4493f4f4da8e2356dc2b7b7c9c0");
});

// ── the sandbox is a capability, not an assumption ───────────────────────

const setuidRoot = { uid: 0, mode: 0o104755 };
const plainExecutable = { uid: 0, mode: 0o100755 };

function status(overrides = {}) {
    return sandboxStatus({
        execPath: "/opt/CineSort/cinesort", platform: "linux",
        argv: ["/opt/CineSort/cinesort"], env: {},
        statSync: () => setuidRoot,
        ...overrides,
    });
}

test("a setuid-root chrome-sandbox keeps the sandbox on", () => {
    assert.strictEqual(status().usable, true);
});

test("a chrome-sandbox that is not setuid falls back", () => {
    const result = status({ statSync: () => plainExecutable });
    assert.strictEqual(result.usable, false);
    assert.match(result.reason, /not setuid/);
});

test("a chrome-sandbox owned by someone other than root falls back", () => {
    const result = status({ statSync: () => ({ uid: 1000, mode: 0o104755 }) });
    assert.strictEqual(result.usable, false);
    assert.match(result.reason, /not owned by root/);
});

test("a missing chrome-sandbox falls back", () => {
    const result = status({ statSync: () => { throw new Error("ENOENT"); } });
    assert.strictEqual(result.usable, false);
    assert.match(result.reason, /missing/);
});

test("an explicit --no-sandbox is respected", () => {
    // The AppImage desktop entry passes it, and so may the user.
    const result = status({ argv: ["/opt/CineSort/cinesort", "--no-sandbox"] });
    assert.strictEqual(result.usable, false);
    assert.match(result.reason, /command line/);
});

test("CINESORT_NO_SANDBOX=1 is the documented escape hatch", () => {
    const result = status({ env: { CINESORT_NO_SANDBOX: "1" } });
    assert.strictEqual(result.usable, false);
    assert.match(result.reason, /CINESORT_NO_SANDBOX/);
});

test("the flags are a Linux concern only", () => {
    for (const platform of ["darwin", "win32"]) {
        assert.strictEqual(status({ platform }).usable, true);
    }
});
