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

/* ─── A row drawn on its own is escaped like a row drawn with the rest —
 * CS-025. Rows used to be written only as one string for the whole pane.
 * They are now also written one at a time, straight into the page, so the
 * markup of a single row is checked here with the names that were
 * demonstrated against the running app. */

const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function rowMarkup(file, match) {
    class Stub {
        constructor() {
            this.value = ""; this.textContent = ""; this.innerHTML = ""; this.dataset = {};
            this.style = {}; this.options = []; this.checked = false;
            this.classList = { add() {}, remove() {}, toggle() {}, contains: () => true };
        }
        addEventListener() {} querySelector() { return new Stub(); } querySelectorAll() { return []; }
        closest() { return new Stub(); } append() {} appendChild() {} setAttribute() {}
        focus() {} select() {} scrollIntoView() {} remove() {}
    }
    const elements = new Map();
    const byId = id => elements.get(id) || elements.set(id, new Stub()).get(id);
    const sandbox = {
        console, URLSearchParams, structuredClone,
        document: Object.assign(new Stub(), { body: new Stub(), documentElement: new Stub(),
            getElementById: byId, querySelector: () => null, querySelectorAll: () => [],
            createElement: () => new Stub() }),
        location: { hash: "", search: "", pathname: "/" }, history: { replaceState() {} },
        navigator: {}, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
        requestAnimationFrame: run => run(), addEventListener() {},
        fetch: async () => ({ ok: true, json: async () => ({}) }),
    };
    sandbox.window = sandbox;
    const context = vm.createContext(sandbox);
    const staticDir = path.resolve(__dirname, "../../app/static");
    vm.runInContext(fs.readFileSync(path.join(staticDir, "escape.js"), "utf8"), context);
    const source = fs.readFileSync(path.join(staticDir, "app.js"), "utf8");
    const end = source.lastIndexOf("})();");
    vm.runInContext(source.slice(0, end) + `
        window.rowMarkup = (file, match) => {
            scannedFiles = [file]; matchResults = [match]; selectedSet = new Set([0]);
            return [leftRowHtml(0), rightRowHtml(0)];
        };
    ` + source.slice(end), context);
    return context.rowMarkup(file, match);
}

// Everything that could start a tag or leave an attribute, once the
// escaped forms are taken out: what is left must be the app's own markup.
const tagsIn = html => [...html.matchAll(/<([a-z]+)/g)].map(found => found[1]);

test("a hostile filename cannot leave its attribute in a row drawn on its own", () => {
    const [left] = rowMarkup({ path: `/m/${HOVER_PAYLOAD}`, filename: HOVER_PAYLOAD, size: 10 }, null);

    assert.ok(!left.includes('Hover" onmouseover='));
    assert.ok(left.includes("Hover&quot; onmouseover=&quot;window.__pwned=1&quot;"));
    assert.strictEqual((left.match(/onmouseover="/g) || []).length, 0);   // never as an attribute
    assert.deepStrictEqual(tagsIn(left), ["div", "div", "input", "span", "div", "span"]);
});

test("a hostile provider name, reason or error cannot start a tag in a row drawn on its own", () => {
    const hostile = '"><img src=x onerror=window.__pwned=1>';
    const file = { path: "/m/a.mkv", filename: "a.mkv" };
    const matched = { original: file.path, matched: true, score: 1, decision: "review",
                      reason_codes: ["needs_review"], reason: hostile, new_name: hostile,
                      preview: hostile, new_path: `/m/${hostile}`, plan_error: hostile,
                      execution_error: hostile,
                      metadata: { show: hostile, title: hostile, season: 1, episode: 1 } };
    const unmatched = { original: file.path, matched: false, reason: hostile };

    for (const match of [matched, unmatched]) {
        const [, right] = rowMarkup(file, match);
        assert.ok(!right.includes("<img"), right);
        assert.ok(right.includes("&lt;img src=x onerror=window.__pwned=1&gt;"));
        assert.ok(!right.includes('title=""><'));
    }
});
