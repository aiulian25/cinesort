/* Escaping and URL policy — FIX-005.
 *
 * Run by `node --test tests/frontend/`, and from the Python suite through
 * tests/test_frontend_security.py so one `pytest` covers both.
 *
 * The payloads here are the ones that were demonstrated against the running
 * app: a filename whose double quote closed an aria-label and turned what
 * followed into a real onmouseover handler, and a provider show name that did
 * the same to an inline onclick. */

const test = require("node:test");
const assert = require("node:assert");

const { esc, safeUrl } = require("../../app/static/escape.js");

// The exact filename that executed window.__pwned=1 on hover in a browser.
const HOVER_PAYLOAD = 'Hover" onmouseover="window.__pwned=1" x S02E02.mkv';

test("a double quote cannot close the attribute it sits in", () => {
    const out = esc(HOVER_PAYLOAD);
    assert.ok(!out.includes('"'), "no raw double quote survives");
    assert.ok(out.includes("&quot;"));
    // The payload text itself is still there — escaped, not stripped.
    assert.ok(out.includes("onmouseover=&quot;window.__pwned=1&quot;"));
});

test("a single quote cannot close a single-quoted attribute", () => {
    const out = esc("Movie' onfocus=alert(1) autofocus y.mkv");
    assert.ok(!out.includes("'"));
    assert.ok(out.includes("&#39;"));
});

test("angle brackets and ampersands stay escaped", () => {
    assert.strictEqual(esc("<img src=x onerror=alert(1)>"),
                       "&lt;img src=x onerror=alert(1)&gt;");
    assert.strictEqual(esc("Tom & Jerry"), "Tom &amp; Jerry");
});

test("ampersands are escaped once, not twice", () => {
    // &amp;quot; on screen instead of a quote is the bug a naive ordering gives.
    assert.strictEqual(esc('a & b "c"'), "a &amp; b &quot;c&quot;");
});

test("ordinary names are untouched", () => {
    for (const name of ["Breaking Bad - S01E01 - Pilot.mkv",
                        "Amélie (2001).mkv", "9½ Weeks.mkv", "日本語.mkv"]) {
        assert.strictEqual(esc(name), name);
    }
});

test("absent values render as nothing, not as \"undefined\"", () => {
    assert.strictEqual(esc(undefined), "");
    assert.strictEqual(esc(null), "");
    assert.strictEqual(esc(0), "0");
    assert.strictEqual(esc(false), "false");
});

test("a javascript: URL never reaches href or src", () => {
    for (const hostile of ["javascript:alert(1)", "JaVaScRiPt:alert(1)",
                           " javascript:alert(1)", "data:text/html,<script>",
                           "vbscript:msgbox", "file:///etc/passwd"]) {
        assert.strictEqual(safeUrl(hostile), "", hostile);
    }
});

test("the URLs the app actually uses are allowed through", () => {
    for (const url of ["https://image.tmdb.org/t/p/w342/x.jpg",
                       "http://static.tvmaze.com/a.jpg",
                       "https://github.com/aiulian25/cinesort/releases",
                       "/static/app.js"]) {
        assert.strictEqual(safeUrl(url), url);
    }
});

test("an empty or missing URL is simply empty", () => {
    for (const value of ["", "   ", null, undefined]) {
        assert.strictEqual(safeUrl(value), "");
    }
});
