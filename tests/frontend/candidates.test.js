/* Comparing two candidates, against the production IIFE — FEAT-003.
 *
 * The dialog this extends is the one that resolves a remake or a same-named
 * reboot, and its failure mode is quiet: two cards that read identically,
 * one of them picked, the wrong show renamed across a season. So the tests
 * here are about what the comparison SAYS, not that it renders:
 *
 *   - a field a provider does not publish is labelled, never blanked;
 *   - the provider and endpoint behind each column stay visible;
 *   - exactly two candidates can be compared, and the third tick is refused;
 *   - choosing from the comparison picks the same candidate the list would
 *     have, for that group only;
 *   - the whole thing is reachable and completable from the keyboard.
 */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
const STATIC_DIR = path.resolve(__dirname, '../../app/static');

class Element {
    constructor(tagName = 'DIV') {
        this.tagName = tagName;
        this.value = ''; this.textContent = ''; this._html = '';
        this.disabled = false; this.checked = false; this.dataset = {};
        this.style = {}; this.options = []; this.listeners = new Map();
        this.children = []; this.attributes = {};
        const classes = new Set(['hidden']);
        this.classList = {
            add: (...names) => names.forEach(n => classes.add(n)),
            remove: (...names) => names.forEach(n => classes.delete(n)),
            contains: name => classes.has(name),
            toggle: (name, on = !classes.has(name)) => on ? classes.add(name) : classes.delete(name),
        };
    }
    get innerHTML() { return this._html; }
    /* Enough of a parse for what these tests drive: the elements that carry
     * an id, a class and a data attribute, in document order. */
    set innerHTML(html) {
        this._html = html;
        this.children = [...html.matchAll(/<(button|input|td|th|tr|table)\b([^>]*)>/g)]
            .map(([, tag, attrs]) => {
                const el = new Element(tag.toUpperCase());
                const id = attrs.match(/id="([^"]+)"/);
                if (id) { el.id = id[1]; this.ids?.set(id[1], el); }
                const cls = attrs.match(/class="([^"]+)"/);
                if (cls) cls[1].split(/\s+/).forEach(name => el.classList.add(name));
                for (const [, key, value] of attrs.matchAll(/data-(\w+)="([^"]*)"/g)) {
                    el.dataset[key] = value;
                }
                if (/\bdisabled\b/.test(attrs)) el.disabled = true;
                el.ids = this.ids;
                el.ownerDocument = this.ownerDocument;   // focus() needs it
                el.owner = this;
                return el;
            });
    }
    addEventListener(type, cb) {
        this.listeners.set(type, [...(this.listeners.get(type) || []), cb]);
    }
    dispatch(type, props = {}) {
        return Promise.all((this.listeners.get(type) || []).map(cb => cb({
            target: this, preventDefault() {}, stopPropagation() {}, ...props,
        })));
    }
    setAttribute(name, value) { this.attributes[name] = value; }
    getAttribute(name) { return this.attributes[name] ?? null; }
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    querySelectorAll(selector) {
        const wanted = selector.replace(/^\./, '').replace(/^input\[type="checkbox"\]$/, 'INPUT');
        return this.children.filter(child =>
            child.classList.contains(wanted) || child.tagName === wanted);
    }
    contains(el) { return el === this || this.children.includes(el); }
    closest() { return null; }
    append() {} appendChild(kid) { this.children.push(kid); return kid; }
    focus() { if (this.ownerDocument) this.ownerDocument.activeElement = this; }
    select() {} scrollIntoView() {} remove() {}
}

function app() {
    const elements = new Map(), ids = new Map(), timeouts = new Map();
    const requests = [];
    let clockId = 0, handler = () => ({});
    // Rendered elements win over placeholders: the app writes innerHTML and
    // then looks its own controls up by id, so a test reading them has to see
    // the SAME objects the app just wired, not fresh empty stand-ins.
    const el = id => {
        if (ids.has(id)) return ids.get(id);
        const made = new Element();
        made.id = id;
        made.ids = ids;
        made.ownerDocument = document;
        elements.set(id, made);
        ids.set(id, made);
        return made;
    };
    const document = Object.assign(new Element(), {
        body: new Element(), documentElement: new Element(),
        getElementById: id => ids.get(id) || el(id),
        querySelector: () => null, querySelectorAll: () => [],
        createElement: tag => new Element(tag.toUpperCase()),
        activeElement: null,
    });
    document.ids = ids;
    document.ownerDocument = document;
    document.body.ownerDocument = document;
    const sandbox = {
        document, console, URLSearchParams, structuredClone,
        location: { hash: '', search: '', pathname: '/' },
        history: { replaceState() {} }, navigator: {},
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        setTimeout: cb => { const id = ++clockId; timeouts.set(id, cb); return id; },
        clearTimeout: id => timeouts.delete(id),
        setInterval: () => ++clockId, clearInterval() {},
        requestAnimationFrame: cb => cb(), addEventListener() {},
        getSelection: () => ({ toString: () => '' }),
        fetch: async (url, options = {}) => {
            const req = { url, method: options.method || 'GET',
                          body: options.body ? JSON.parse(options.body) : null };
            requests.push(req);
            const { status = 200, body = {} } = (await handler(req)) || {};
            return { ok: status < 400, status, statusText: `status ${status}`,
                     json: async () => body };
        },
    };
    sandbox.window = sandbox;
    const context = vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(path.join(STATIC_DIR, 'escape.js'), 'utf8'), context);
    const source = fs.readFileSync(path.join(STATIC_DIR, 'app.js'), 'utf8');
    const end = source.lastIndexOf('})();');
    vm.runInContext(source.slice(0, end) + `
        window.fixture = {
            showSelectionDialog, showComparison, wireCompare, comparisonCell,
            COMPARE_ROWS,
            setRows(files) { scannedFiles = files; matchResults = files.map(() => null); },
        };
    ` + source.slice(end), context);
    for (const value of ['tmdb', 'tvmaze', 'omdb', 'musicbrainz']) {
        el('datasource').options.push({ value });
    }
    el('datasource').value = 'tmdb';
    return { ...context.fixture, el, ids, document, requests, R: context.R,
             route: fn => { handler = fn; },
             body: () => el('modal-body') };
}

const CANDIDATES = [
    { id: 1396, name: 'Breaking Bad', year: 2008, overview: 'A chemistry teacher…',
      status: 'Ended', genres: ['Drama'], datasource: 'tmdb' },
    { id: 2000, name: 'Breaking Bad', year: 2023, overview: 'A chemistry teacher…',
      status: 'Running', genres: ['Drama'], datasource: 'tvmaze' },
];

const RECORDS = [
    { source: 'tmdb', kind: 'tv', id: 1396, title: 'Breaking Bad',
      original_title: 'Breaking Bad', year: 2008, overview: 'The 2008 one.',
      status: 'Ended', genres: ['Drama', 'Crime'], seasons: 5, episodes: 62,
      imdb_id: 'tt0903747', provenance: { provider: 'tmdb', endpoint: '/tv/1396' } },
    { source: 'tvmaze', kind: 'tv', id: 2000, title: 'Breaking Bad',
      original_title: null, year: 2023, overview: 'The reboot.',
      status: 'Running', genres: [], seasons: 1, episodes: 8,
      imdb_id: null, provenance: { provider: 'tvmaze', endpoint: '/shows/2000' } },
];

function openDialog(a, candidates = CANDIDATES) {
    a.setRows([{ path: '/media/a.mkv', filename: 'a.mkv', clean_name: 'Breaking Bad' }]);
    a.showSelectionDialog('Breaking Bad', candidates,
                          [{ path: '/media/a.mkv', filename: 'a.mkv' }], 'tv', candidates.length);
}

// ── the list grows a way in ──────────────────────────────────────────────

test('every candidate offers a compare tick, and two are needed to run', async () => {
    const a = app();
    openDialog(a);

    const boxes = a.body().querySelectorAll('cmp-box');
    assert.equal(boxes.length, 2, 'one tick per candidate');
    assert.equal(a.el('cmp-run').disabled, true, 'nothing to compare yet');

    boxes[0].checked = true;
    await boxes[0].dispatch('change');
    assert.equal(a.el('cmp-run').disabled, true, 'one is not a comparison');

    boxes[1].checked = true;
    await boxes[1].dispatch('change');
    assert.equal(a.el('cmp-run').disabled, false);
});

test('a third candidate cannot be ticked while two are chosen', async () => {
    const a = app();
    const three = [...CANDIDATES, { id: 3, name: 'Breaking Bad', year: 1999, datasource: 'tmdb' }];
    openDialog(a, three);

    const boxes = a.body().querySelectorAll('cmp-box');
    boxes[0].checked = true; await boxes[0].dispatch('change');
    boxes[1].checked = true; await boxes[1].dispatch('change');

    assert.equal(boxes[2].disabled, true, 'the third tick is refused, not silently ignored');
    assert.equal(boxes[0].disabled, false, 'either choice can still be undone');
});

// ── what the comparison says ─────────────────────────────────────────────

async function compared(a, records = RECORDS) {
    a.route(req => (req.url === '/api/compare' ? { body: { records } } : { body: {} }));
    await a.showComparison(CANDIDATES, false, 'tmdb', () => {}, () => {});
    await flush();
    return a.body().innerHTML;
}

test('the comparison asks the backend for exactly the two picked candidates', async () => {
    const a = app();
    await compared(a);

    const [request] = a.requests.filter(r => r.url === '/api/compare');
    assert.equal(request.method, 'POST');
    assert.deepEqual(request.body.candidates,
                     [{ id: 1396, source: 'tmdb' }, { id: 2000, source: 'tvmaze' }]);
    assert.equal(request.body.kind, 'tv');
});

test('a field a provider does not publish is labelled, not left blank', async () => {
    const a = app();
    const html = await compared(a);

    assert.match(html, /not provided/, 'the missing original title says so');
    assert.match(html, /does not publish this field/, 'and explains who did not');
    assert.match(html, /none listed/, 'an empty genre list is not the same as missing');
});

test('the provider and endpoint behind each column stay visible', async () => {
    const a = app();
    const html = await compared(a);

    assert.match(html, /tmdb \/tv\/1396/);
    assert.match(html, /tvmaze \/shows\/2000/);
});

test('the fields that actually differ are the ones not dimmed', async () => {
    const a = app();
    const html = await compared(a);

    // Title is identical in both records — that is the trap this dialog exists
    // for, so it is dimmed rather than presented as evidence.
    const rows = html.split('<tr');
    const titleRow = rows.find(r => r.includes('>Title<'));
    const yearRow = rows.find(r => r.includes('>Year<'));
    assert.match(titleRow, /cmp-same/, 'an identical title is not evidence');
    assert.doesNotMatch(yearRow, /cmp-same/, 'a different year is');
});

test('episode coverage is shown for a series and left out for a film', async () => {
    const a = app();
    const series = await compared(a);
    assert.match(series, />Seasons</);

    const b = app();
    b.route(req => ({ body: { records: RECORDS } }));
    await b.showComparison(CANDIDATES, true, 'tmdb', () => {}, () => {});
    await flush();
    assert.doesNotMatch(b.body().innerHTML, />Seasons</, 'a film has no seasons to compare');
});

test('one candidate failing still shows the other side and says why', async () => {
    const a = app();
    const html = await compared(a, [RECORDS[0],
        { source: 'tvmaze', id: 2000, kind: 'tv', error: 'that record is gone' }]);

    assert.match(html, /Breaking Bad/);
    assert.match(html, /that record is gone/);
});

test('a failed comparison offers the way back rather than a dead end', async () => {
    const a = app();
    let wentBack = false;
    a.route(() => ({ status: 502, body: { detail: 'provider is down' } }));

    await a.showComparison(CANDIDATES, false, 'tmdb', () => {}, () => { wentBack = true; });
    await flush();
    await a.el('cmp-back').dispatch('click');

    assert.match(a.body().innerHTML, /provider is down/);
    assert.equal(wentBack, true);
});

// ── choosing from the comparison ─────────────────────────────────────────

test('choosing a column picks that candidate, not the other', async () => {
    const a = app();
    const chosen = [];
    a.route(() => ({ body: { records: RECORDS } }));

    await a.showComparison(CANDIDATES, false, 'tmdb', c => chosen.push(c), () => {});
    await flush();
    const buttons = a.body().querySelectorAll('cmp-choose');
    await buttons[1].dispatch('click');

    assert.equal(chosen.length, 1);
    assert.equal(chosen[0].id, 2000, 'the second column picked the second candidate');
});

test('the comparison can be completed from the keyboard', async () => {
    const a = app();
    a.route(() => ({ body: { records: RECORDS } }));

    await a.showComparison(CANDIDATES, false, 'tmdb', () => {}, () => {});
    await flush();

    // Focus lands on a real control rather than nowhere, and every action is
    // a button the modal's focus trap can reach.
    assert.equal(a.document.activeElement?.id, 'cmp-back');
    const actionable = a.body().querySelectorAll('cmp-choose');
    assert.equal(actionable.length, 2);
    assert.ok(actionable.every(b => b.tagName === 'BUTTON'));
});

// ── the cell rule on its own ─────────────────────────────────────────────

test('a cell distinguishes missing, empty and present', () => {
    const a = app();
    const record = { source: 'tvmaze', title: 'Breaking Bad', genres: [], year: null };

    assert.match(a.comparisonCell(record, 'title'), /Breaking Bad/);
    assert.match(a.comparisonCell(record, 'genres'), /none listed/);
    assert.match(a.comparisonCell(record, 'year'), /not provided/);
    assert.match(a.comparisonCell(record, 'seasons'), /not provided/);
});
