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
            adoptEffectiveSettings, showSelectionDialog, showComparison, wireCompare, comparisonCell,
            sameMatchGroup,
            episodeTitleNote, showEvidenceNote,
            providerOrdersHtml, orderFiles, orderRowIndexes, episodeOrder,
            chooseEpisode,
            rightRowHtml,
            setMatches(results) { matchResults = results; },
            selectAll() { selectedSet = new Set(scannedFiles.map((_, index) => index)); },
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

// ── CS-006: two films with one title and one year ─────────────────────────

const NORTH = [
    { id: 3001, name: 'North', year: 2021, overview: '', status: '', genres: [], datasource: 'tmdb' },
    { id: 'tt0000999', name: 'North', year: 2021, overview: '', status: '', genres: [], datasource: 'omdb' },
];

test('cards that share a title and a year still say which record each one is', () => {
    const a = app();
    a.setRows([{ path: '/media/North.2021.mkv', filename: 'North.2021.mkv', clean_name: 'North' }]);
    a.showSelectionDialog('North', NORTH, [{ path: '/media/North.2021.mkv', filename: 'North.2021.mkv' }],
                          'movie', NORTH.length);

    const html = a.body().innerHTML;
    assert.match(html, /TMDb · 3001/);
    assert.match(html, /OMDb \(IMDb\) · tt0000999/);
});

test('comparing a mixed-provider pair asks for each record from its own provider', async () => {
    const a = app();
    a.setRows([{ path: '/media/North.2021.mkv', filename: 'North.2021.mkv', clean_name: 'North' }]);
    a.showSelectionDialog('North', NORTH, [{ path: '/media/North.2021.mkv', filename: 'North.2021.mkv' }],
                          'movie', NORTH.length);
    a.route(() => ({ body: { records: [] } }));

    const boxes = a.body().querySelectorAll('cmp-box');
    for (const box of boxes) { box.checked = true; await box.dispatch('change'); }
    await a.el('cmp-run').dispatch('click');
    await flush();

    const request = a.requests.find(r => r.url === '/api/compare');
    assert.deepEqual(JSON.parse(JSON.stringify(request.body.candidates)),
        [{ id: 3001, source: 'tmdb' }, { id: 'tt0000999', source: 'omdb' }]);
});

// ── CS-011: files that carry different ids are different groups ───────────

test('a pick for one id is not offered to a same-titled file that names another', () => {
    const a = app();
    const heat = ids => ({ clean_name: 'Heat', media_type: 'movie', year: null, provider_ids: ids });

    assert.equal(a.sameMatchGroup(heat({ imdb: 'tt0113277' }), heat({ imdb: 'tt0113277' })), true);
    assert.equal(a.sameMatchGroup(heat({ imdb: 'tt0113277' }), heat({ imdb: 'tt0091183' })), false);
    assert.equal(a.sameMatchGroup(heat({ tmdb: 949 }), heat(null)), false);
    assert.equal(a.sameMatchGroup(heat(null), heat(undefined)), true, 'no ids: grouped as before');
});

// ── CS-013: the ranking the server did is visible, and its order is kept ──

test('candidates are shown in the order they were ranked, with how well each fits', () => {
    const a = app();
    const ranked = [
        { id: 171, name: 'Northern Lights', year: 2006, datasource: 'tmdb', closeness: 1 },
        { id: 172, name: 'Northern Light', year: 2016, datasource: 'tmdb', closeness: 0.804 },
    ];
    a.setRows([{ path: '/media/a.mkv', filename: 'a.mkv', clean_name: 'Northern Lights' }]);
    a.showSelectionDialog('Northern Lights', ranked, [{ path: '/media/a.mkv', filename: 'a.mkv' }],
                          'tv', ranked.length);

    const html = a.body().innerHTML;
    assert.match(html, /100% fit/);
    assert.match(html, /80% fit/);
    assert.ok(html.indexOf('Northern Lights') < html.indexOf('80% fit'), 'best first');
    assert.ok(html.indexOf('TMDb · 171') < html.indexOf('TMDb · 172'));
});

test('a candidate without a ranking figure is shown as before', () => {
    const a = app();
    openDialog(a);

    assert.doesNotMatch(a.body().innerHTML, /% fit/);
});

// ── CS-014: the episode-title evidence behind a question or a choice ──────

test('a candidate says how many of the files\' episode titles agree with it', () => {
    const a = app();
    const offices = [
        { id: 2, name: 'The Office', year: 2005, datasource: 'tmdb', closeness: 1,
          title_agreements: 1, title_disagreements: 0 },
        { id: 1, name: 'The Office', year: 2001, datasource: 'tmdb', closeness: 1,
          title_agreements: 0, title_disagreements: 1 },
    ];
    a.setRows([{ path: '/media/a.mkv', filename: 'a.mkv', clean_name: 'The Office' }]);
    a.showSelectionDialog('The Office', offices, [{ path: '/media/a.mkv', filename: 'a.mkv' }],
                          'tv', offices.length);

    const html = a.body().innerHTML;
    assert.match(html, /1 episode title agrees/);
    assert.match(html, /0 episode titles agree, 1 does not/);
});

test('the notes read naturally for every count', () => {
    const a = app();
    assert.equal(a.episodeTitleNote({ title_agreements: 1, incomplete_seasons: [2, 3] }),
                 '1 episode title agrees · incomplete season data (2, 3)');
    assert.equal(a.episodeTitleNote({ title_agreements: 0, title_disagreements: 0 }),
                 'no episode titles to compare');
    assert.equal(a.episodeTitleNote({ title_agreements: 2, title_disagreements: 0 }),
                 '2 episode titles agree');
    assert.equal(a.episodeTitleNote({ title_agreements: 2, title_disagreements: 3 }),
                 '2 episode titles agree, 3 do not');
    assert.equal(a.showEvidenceNote({ agreed: [{ position: 'S01E02', title: 'Diversity Day' },
                                               { position: 'S01E03', title: 'Health Care' }],
                                      over: ['The Office'] }),
                 'Show chosen by its episode titles: S01E02 Diversity Day, S01E03 Health Care (not The Office)');
});

/* ─── Orders the provider publishes — CS-019 ─────────────────────────────
 * The dialog listed only orders someone had typed in as a CSV. It now also
 * lists what TMDb publishes for the show, each with what it would do to the
 * show's rows — and applies nothing until one is chosen. */

const ORDER_ROWS = [
    { path: '/tv/Show.S01E01.mkv', filename: 'Show.S01E01.mkv', clean_name: 'Show',
      season: 1, episode: 1, episode_title: 'Second Wind' },
    { path: '/tv/Show.S01E02.mkv', filename: 'Show.S01E02.mkv', clean_name: 'Show',
      season: 1, episode: 2 },
    { path: '/tv/Show.S09E01.mkv', filename: 'Show.S09E01.mkv', clean_name: 'Show',
      season: 9, episode: 1 },
    { path: '/tv/Other.S01E01.mkv', filename: 'Other.S01E01.mkv', clean_name: 'Other',
      season: 1, episode: 1 },
];
const SHOW_META = { show_id: 1396, datasource: 'tmdb', show: 'Show' };
const OTHER_META = { show_id: 77, datasource: 'tmdb', show: 'Other' };

const DVD = {
    group_id: 'abc123', name: 'DVD Order', description: 'As released on disc.',
    type: 3, type_name: 'DVD', episode_count: 7, group_count: 3,
    saved_as: null, saved_version: null, entries: 7, left_out: 0,
    preview: { files: 3, covered: 2, changed: 2, title_agreements: 1,
               aired_title_agreements: 0, gaps: ['S09E01'], gap_count: 1,
               samples: [{ filename: 'Show.S01E01.mkv', from: 'S01E01', to: 'S01E02',
                           title: 'Second Wind', title_agrees: true }] },
};
const ARCS = {
    group_id: 'def456', name: 'Story <Arcs>', description: '', type: 5,
    type_name: 'Story arc', episode_count: 9, group_count: 2,
    saved_as: null, saved_version: null,
    problem: 'entry 4: S01E02 is already the target of entry 1',
};

function orderApp(provider) {
    const a = app();
    a.setRows(ORDER_ROWS.map(row => ({ ...row })));
    // The unmapped row is held: unmatched, so it carries no metadata.
    a.setMatches([{ matched: true, metadata: SHOW_META }, { matched: true, metadata: SHOW_META },
                  { matched: false, metadata: null }, { matched: true, metadata: OTHER_META }]);
    a.selectAll();
    a.route(req => {
        if (req.url.startsWith('/api/episode-orders?')) return { body: { active: null, orders: {} } };
        if (req.url === '/api/episode-orders/provider') return { body: provider };
        if (req.url === '/api/episode-orders/provider/save') {
            return { body: { name: 'DVD Order', version: 1, unchanged: false } };
        }
        if (req.url === '/api/match') return { body: { results: [], conflicts: [] } };
        return { body: {} };
    });
    return a;
}

test('a provider order shows its coverage, gaps and sample rows', () => {
    const html = app().providerOrdersHtml({ available: true, groups: [DVD], suggested: 'abc123' });

    assert.match(html, /DVD Order/);
    assert.match(html, /covers 2 of 3 file\(s\) here/);
    assert.match(html, /2 would be renumbered/);
    assert.match(html, /episode titles agree on 1 \(0 with the current numbering\)/);
    assert.match(html, /held for review: S09E01/);
    assert.match(html, /S01E01 → S01E02/);
    assert.match(html, /title agrees/);
    assert.match(html, /fits these files' episode titles best/);
    assert.match(html, /Use this order/);
});

test('an order that cannot be used says why and offers no button', () => {
    const html = app().providerOrdersHtml({ available: true, groups: [ARCS], suggested: null });

    assert.match(html, /Cannot be used: entry 4: S01E02 is already the target/);
    assert.doesNotMatch(html, /order-use/);
    assert.match(html, /Story &lt;Arcs&gt;/);            // a provider's text is text
    assert.doesNotMatch(html, /fits these files/);
});

test('an order this show already has is offered as a refresh', () => {
    const saved = { ...DVD, saved_as: 'DVD Order', saved_version: 3 };
    const html = app().providerOrdersHtml({ available: true, groups: [saved], suggested: null });

    assert.match(html, /Refresh "DVD Order" \(v3\)/);
});

test('with no provider orders the reason is shown and the CSV form remains', async () => {
    const a = orderApp({ available: false, groups: [],
                         reason: 'TVmaze does not publish alternate orders.' });

    await a.episodeOrder(0);
    await flush();

    assert.match(a.el('order-provider').innerHTML, /TVmaze does not publish alternate orders/);
    assert.match(a.body().innerHTML, /ADD AN ORDER BY HAND/);
    assert.match(a.body().innerHTML, /id="order-csv"/);
});

test('the preview is asked for with this show\'s rows only, held ones included', async () => {
    const a = orderApp({ available: true, groups: [DVD], suggested: null });

    await a.episodeOrder(0);
    await flush();

    const asked = a.requests.find(req => req.url === '/api/episode-orders/provider');
    assert.equal(asked.body.show_id, '1396');
    assert.deepEqual(asked.body.files.map(file => file.filename),
                     ['Show.S01E01.mkv', 'Show.S01E02.mkv', 'Show.S09E01.mkv']);
    assert.equal(asked.body.files[0].episode_title, 'Second Wind');
});

test('choosing an order imports it and re-matches only that show', async () => {
    const a = orderApp({ available: true, groups: [DVD], suggested: null });
    await a.episodeOrder(0);
    await flush();

    await a.el('order-provider').querySelector('.order-use').dispatch('click');
    await flush();

    const saved = a.requests.find(req => req.url === '/api/episode-orders/provider/save');
    assert.deepEqual(saved.body, { datasource: 'tmdb', show_id: '1396',
                                   group_id: 'abc123', activate: true });
    const rematch = a.requests.find(req => req.url === '/api/match');
    assert.deepEqual(rematch.body.files.map(file => file.filename),
                     ['Show.S01E01.mkv', 'Show.S01E02.mkv', 'Show.S09E01.mkv']);
});

test('opening the dialog changes nothing by itself', async () => {
    const a = orderApp({ available: true, groups: [DVD], suggested: 'abc123' });

    await a.episodeOrder(0);
    await flush();

    const changing = a.requests.map(req => req.url).filter(url =>
        ['/api/match', '/api/episode-orders/activate', '/api/episode-orders/provider/save',
         '/api/episode-orders'].includes(url));
    assert.deepEqual(changing, []);
});

/* ─── Choose episode — CS-020 ────────────────────────────────────────────
 * The dialog itself: it lists the show's episodes, previews the choice on
 * the server before anything is applied, and applies it to one file. */

test('the episode picker previews a ticked episode and applies it to that file only', async () => {
    const a = app();
    const files = [1, 2].map(number => ({
        path: `/tv/Show.S01E0${number}.mkv`, filename: `Show.S01E0${number}.mkv`,
        clean_name: 'Show', media_type: 'series', season: 1, episode: number, size: 100, file_version: `1:${number}:100:45:67` }));
    a.setRows(files);
    a.setMatches(files.map((file, index) => ({
        original: file.path, matched: true, new_name: `Show - S01E0${index + 1}.mkv`,
        metadata: { show: 'Show', show_id: 1396, datasource: 'tmdb', season: 1, episode: index + 1 } })));
    a.route(req => {
        if (req.url.startsWith('/api/episodes?')) {
            return { body: { show: 'Show', failed_seasons: [], episodes: [
                { season: 1, episode: 1, title: 'One', air_date: '2010-01-01' },
                { season: 1, episode: 2, title: 'Two', air_date: '2010-01-08' },
                { season: 2, episode: 1, title: 'Three', air_date: '2011-01-01' }] } };
        }
        if (req.url === '/api/match') {
            const [file] = req.body.files;
            const [season, episode] = file.correction.positions[0];
            return { body: { conflicts: [], results: [{
                original: file.path, matched: true, decision: 'confirmed', reason_codes: [],
                new_name: `Show - S0${season}E0${episode}.mkv`,
                preview: `Show/Show - S0${season}E0${episode}.mkv`,
                metadata: { show: 'Show', show_id: 1396, season, episode } }] } };
        }
        return { body: { rows: [], conflicts: [] } };
    });

    await a.chooseEpisode(1);
    await flush();
    const boxes = a.body().querySelectorAll('.episode-choice');
    assert.deepEqual(boxes.map(box => box.dataset.pos), ['1:1', '1:2', '2:1']);
    assert.match(a.body().innerHTML, /data-pos="1:2" checked/);      // opens on what the row is

    // Untick the detected episode, tick S02E01.
    boxes[1].checked = false; await boxes[1].dispatch('change');
    boxes[2].checked = true; await boxes[2].dispatch('change');
    await flush();

    assert.equal(a.el('episode-preview').textContent, '→ Show/Show - S02E01.mkv');
    assert.equal(a.el('episode-apply').disabled, false);
    assert.equal(files[1].correction, undefined);                    // a preview applies nothing

    await a.el('episode-apply').dispatch('click');
    await flush();

    assert.deepEqual(structuredClone(files[1].correction),
                     { datasource: 'tmdb', show_id: '1396', positions: [[2, 1]], size: 100, version: "1:2:100:45:67" });
    assert.equal(files[0].correction, undefined);
    const applied = a.requests.filter(req => req.url === '/api/match').pop();
    assert.deepEqual(applied.body.files.map(file => file.filename), ['Show.S01E02.mkv']);
    assert.equal(applied.body.files[0].correction.version, files[1].file_version);
});

/* ─── What a row shows about its candidates is part of its markup — CS-025
 * A row is redrawn only when its markup changes, so everything a person
 * reads off it has to be in that markup. */

test('a row is redrawn when its runner-up or its evidence changes, and not otherwise', () => {
    const a = app();
    a.setRows([{ path: '/tv/a.mkv', filename: 'a.mkv', clean_name: 'Breaking Bad' }]);
    const match = { original: '/tv/a.mkv', matched: true, score: 0.9, decision: 'confirmed',
                    reason_codes: [], new_name: 'Breaking Bad - S01E01.mkv',
                    preview: 'Breaking Bad - S01E01.mkv',
                    metadata: { show: 'Breaking Bad', season: 1, episode: 1 } };
    a.setMatches([match]);
    const plain = a.rightRowHtml(0);

    assert.equal(a.rightRowHtml(0), plain);                 // drawn twice, the same

    match.runner_up = { name: 'Breaking Bad', year: 2023, datasource: 'tvmaze', score: 0.7 };
    const withRunnerUp = a.rightRowHtml(0);
    assert.notEqual(withRunnerUp, plain);

    match.show_evidence = { method: 'episode_titles', agreed: [{ position: 'S01E01', title: 'Pilot' }],
                            over: ['Breaking Bad (2023)'] };
    assert.notEqual(a.rightRowHtml(0), withRunnerUp);

    match.decision = 'review'; match.reason_codes = ['competing_candidates'];
    assert.match(a.rightRowHtml(0), /Needs review/);
});

/* ─── Refreshing an order is not choosing it ─────────────────────────────
 * The Refresh button used to send the same request as "Use this order",
 * which also made the refreshed order the one in use — over a hand-made
 * order the user had chosen. */

const importedDvd = active => ({ ...DVD, saved_as: 'DVD Order', saved_version: 2, active });

test('a refresh of an order that is not in use updates it and changes nothing else', async () => {
    const a = orderApp({ available: true, groups: [importedDvd(false)], suggested: null });
    await a.episodeOrder(0);
    await flush();
    assert.match(a.el('order-provider').innerHTML, /Refresh "DVD Order" \(v2\) — not in use/);

    await a.el('order-provider').querySelector('.order-use').dispatch('click');
    await flush();

    const saved = a.requests.find(req => req.url === '/api/episode-orders/provider/save');
    assert.equal(saved.body.activate, false);
    assert.equal(a.requests.filter(req => req.url === '/api/match').length, 0);      // nothing to re-match
    assert.match(a.body().innerHTML, /The order in use was not changed/);
});

test('a refresh of the order in use keeps it in use and re-matches the show', async () => {
    const a = orderApp({ available: true, groups: [importedDvd(true)], suggested: null });
    await a.episodeOrder(0);
    await flush();
    assert.match(a.el('order-provider').innerHTML, /Refresh "DVD Order" \(v2\) — in use/);

    await a.el('order-provider').querySelector('.order-use').dispatch('click');
    await flush();

    const saved = a.requests.find(req => req.url === '/api/episode-orders/provider/save');
    assert.equal(saved.body.activate, true);
    assert.equal(a.requests.filter(req => req.url === '/api/match').length, 1);
});

test('order activation retains the preview identity and bounds across namesakes', async () => {
    const a = orderApp({ available: true, groups: [DVD] });
    const rows = ORDER_ROWS.map(row => ({ ...row, clean_name: 'Show', media_type: 'series' }));
    rows[0].episode_end = 2;
    rows[2].year = 2020;
    a.setRows(rows);
    a.setMatches([SHOW_META, OTHER_META, null, { ...SHOW_META, datasource: 'tvmaze' }]
        .map(metadata => ({ matched: !!metadata, metadata })));
    await a.episodeOrder(0);
    const preview = a.requests.find(req => req.url === '/api/episode-orders/provider').body;
    assert.deepEqual(preview.files.map(f => f.filename), [rows[0].filename]);
    assert.equal(preview.files[0].episode_end, 2);
    await a.el('order-provider').querySelector('.order-use').dispatch('click');
    await flush();
    const match = a.requests.find(req => req.url === '/api/match').body;
    assert.deepEqual(match.files.map(f => f.path), [rows[0].path]);
    assert.equal(String(match.selected_show_id), preview.show_id);
    assert.equal(match.selected_show_source, preview.datasource);
    assert.equal(match.order_rematch, true);
});

test('deleting the active order rematches only its show in aired order', async () => {
    const a = orderApp({ available: true, groups: [] });
    a.route(req => {
        if (req.url.startsWith('/api/episode-orders?'))
            return { body: { active: 'DVD', orders: { DVD: { version: 1, entries: [] } } } };
        if (req.url === '/api/match') return { body: { results: [] } };
        return { body: {} };
    });
    await a.episodeOrder(0);
    await a.el('order-delete').dispatch('click');
    await flush();
    const match = a.requests.find(r => r.url === '/api/match');
    assert.deepEqual(match.body.files.map(f => f.path), ORDER_ROWS.slice(0, 3).map(f => f.path));
});

test('zero order targets never fall back to checked rows', async () => {
    const a = orderApp({ available: true, groups: [DVD] });
    a.setRows([{ ...ORDER_ROWS[0], correction: { positions: [[1, 1]] } }, ORDER_ROWS[3]]);
    a.setMatches([SHOW_META, OTHER_META].map(metadata => ({ matched: true, metadata })));
    await a.episodeOrder(0);
    await a.el('order-provider').querySelector('.order-use').dispatch('click');
    await flush();
    assert.equal(a.requests.filter(r => r.url === '/api/match').length, 0);
});

test('an optional IMDb failure leaves series details available', async () => {
    const html = await compared(app(), [
        { ...RECORDS[0], imdb_id: null, imdb_warning: 'IMDb lookup failed <tag>' }, RECORDS[1],
    ]);
    assert.match(html, /Unknown · IMDb lookup failed &lt;tag&gt;/);
    assert.match(html, /2008/);
    assert.match(html, /tmdb \/tv\/1396/);
});

for (const [provider, kind, id, key] of [
    ['tvmaze', 'tv', 42, 'tvmaze_id'], ['tmdb', 'movie', 603, 'tmdb_id'],
    ['omdb', 'movie', 'tt0133093', 'id'],
]) test('manual IMDb lookup selects the correct ' + provider + ' identity', async () => {
    const a = app();
    a.adoptEffectiveSettings({ tmdb_enabled: provider === 'tmdb', omdb_enabled: provider === 'omdb' });
    a.el('datasource').value = 'musicbrainz';
    a.setRows([{ filename: 'Film.mkv', path: '/media/Film.mkv', media_type: kind, clean_name: 'Film' }]);
    a.route(req => ({ body: { results: req.url.startsWith('/api/search?')
        ? [{ id: 'tt0133093', [key]: id, title: 'Film', type: kind, datasource: provider }] : [] } }));
    a.R.searchMetadata(0);
    assert.match(a.body().innerHTML, /id="search-imdb"/);
    a.el('search-type').value = kind;
    a.el('search-imdb').value = 'tt0133093';
    await a.el('search-go').dispatch('click');
    const search = a.requests.find(r => r.url.startsWith('/api/search?'));
    assert.match(search.url, /imdb_id=tt0133093/);
    assert.ok(search.url.includes('datasource=' + provider));
    await a.R.pickSearchResult(0, 0);
    const pick = a.requests.find(r => r.url === '/api/match').body;
    assert.equal(String(pick.selected_movie_id ?? pick.selected_show_id), String(id));
    assert.equal(pick.selected_movie_source ?? pick.datasource, provider);
    assert.equal(a.el('datasource').value, 'musicbrainz');
});

test('key removal keeps TV lookup and explains unavailable film searches', async () => {
    const a = app();
    a.adoptEffectiveSettings({ tmdb_enabled: true, omdb_enabled: false });
    a.adoptEffectiveSettings({ tmdb_enabled: false, omdb_enabled: false });
    assert.match(a.el('key-message').textContent, /TVmaze.*MusicBrainz/);
    a.setRows([{ filename: 'film.mkv', path: '/film.mkv', media_type: 'movie' }]);
    a.R.searchMetadata(0);
    a.el('search-q').value = 'Film';
    a.el('search-type').value = 'movie';
    await a.el('search-go').dispatch('click');
    assert.match(a.el('search-results').textContent, /TMDb.*OMDb/);
    a.route(() => ({ body: { results: [] } }));
    a.el('search-type').value = 'tv';
    await a.el('search-go').dispatch('click');
    assert.match(a.requests.at(-1).url, /datasource=tvmaze/);
});

test('held episode uses its own show context, previews, applies and reverts one row', async () => {
    const a = app();
    const files = [1, 7].map(episode => ({ path: '/tv/' + episode + '.mkv',
        filename: episode + '.mkv', clean_name: 'Show', media_type: 'series', season: 2, episode }));
    a.setRows(files);
    const held = { original: files[1].path, matched: false, metadata: null,
        show_context: { datasource: 'tvmaze', show_id: '42', show: 'Show' } };
    a.setMatches([null, held]);
    a.route(req => {
        if (req.url.startsWith('/api/episodes?')) return { body: {
            show: 'Show', failed_seasons: [3], episodes: [1, 2, 3, 4].map(episode =>
                ({ season: 2, episode, title: 'Episode ' + episode })) } };
        if (req.url === '/api/match') return { body: { results: [req.body.files[0].correction
            ? { original: held.original, matched: true, new_name: 'S02E04.mkv',
                metadata: { season: 2, episode: 4, datasource: 'tvmaze', show_id: '42' } }
            : held], conflicts: [] } };
        return { body: { rows: [], conflicts: [] } };
    });
    await a.chooseEpisode(1);
    assert.match(a.body().innerHTML, /Season\(s\) 3 could not be loaded/);
    assert.ok(a.requests.some(r => r.url === '/api/episodes?datasource=tvmaze&show_id=42'));
    const boxes = a.body().querySelectorAll('.episode-choice');
    assert.equal(boxes.length, 4);
    boxes[3].checked = true;
    await boxes[3].dispatch('change');
    await flush();
    assert.equal(a.el('episode-preview').textContent, '→ S02E04.mkv');
    assert.equal(files[1].correction, undefined);
    await a.el('episode-apply').dispatch('click');
    await flush();
    assert.equal(files[1].correction.show_id, '42');
    assert.deepEqual(structuredClone(files[1].correction.positions), [[2, 4]]);
    await a.chooseEpisode(1);
    await flush();
    await a.el('episode-revert').dispatch('click');
    await flush();
    assert.equal(files[1].correction, undefined);
    assert.equal(files[0].correction, undefined);
    for (const req of a.requests.filter(r => r.url === '/api/match'))
        assert.deepEqual(req.body.files.map(f => f.path), [held.original]);
    assert.ok(!a.requests.some(r => r.url.startsWith('/api/search')));
});

test('an unknown show still opens metadata search', async () => {
    const a = app();
    a.setRows([{ path: '/missing.mkv', filename: 'missing.mkv', media_type: 'series' }]);
    await a.chooseEpisode(0);
    assert.match(a.body().innerHTML, /id="search-q"/);
});

test('a failed season cannot leave an invisible correction selected', async () => {
    const a = app();
    a.setRows([{ filename: 'show.mkv', path: '/show.mkv', media_type: 'series',
        correction: { datasource: 'tmdb', show_id: '7', positions: [[2, 7]] } }]);
    a.route(() => ({ body: { show: 'Show', failed_seasons: [2], episodes: [] } }));
    await a.chooseEpisode(0);
    assert.match(a.body().innerHTML, /Season\(s\) 2 could not be loaded/);
    assert.equal(a.el('episode-apply').disabled, true);
    assert.ok(!a.requests.some(req => req.url === '/api/match'));
});

test('unfetched pages are separate from the local choice limit', () => {
    const a = app();
    const choices = [{ id: 1, name: 'Orbit', datasource: 'tmdb' }];
    a.showSelectionDialog('Orbit', choices, [], 'movie', 1, true);
    assert.match(a.body().innerHTML, /TMDb reports more search results/);
    assert.doesNotMatch(a.body().innerHTML, /Showing the first/);
    a.showSelectionDialog('Orbit', choices, [], 'movie', 12);
    assert.match(a.body().innerHTML, /1 of 12 local choices/);
    assert.doesNotMatch(a.body().innerHTML, /TMDb reports/);
});
