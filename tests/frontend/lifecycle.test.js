/* Run the production IIFE with a small DOM/clock and deferred HTTP replies.
 * No lifecycle functions are copied or replaced. Unrelated startup requests
 * stay pending; each test controls only the endpoints it exercises. */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const deferred = () => {
    let resolve, reject;
    const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
    return { promise, resolve, reject };
};
const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };

class Element {
    constructor() {
        this.value = ''; this.textContent = ''; this.innerHTML = '';
        this.disabled = false; this.checked = false; this.dataset = {};
        this.style = {}; this.options = []; this.listeners = new Map();
        const classes = new Set(['hidden']);
        this.classList = {
            add: (...names) => names.forEach(n => classes.add(n)),
            remove: (...names) => names.forEach(n => classes.delete(n)),
            contains: name => classes.has(name),
            toggle: (name, on = !classes.has(name)) => on ? classes.add(name) : classes.delete(name),
        };
    }
    addEventListener(type, cb) {
        this.listeners.set(type, [...(this.listeners.get(type) || []), cb]);
    }
    dispatch(type, props = {}) {
        return Promise.all((this.listeners.get(type) || []).map(cb => cb({
            target: this, preventDefault() {}, stopPropagation() {}, ...props,
        })));
    }
    querySelector() { return new Element(); }
    querySelectorAll(selector) {
        if (selector !== 'input[type="checkbox"]') return [];
        this.checkboxes = [...this.innerHTML.matchAll(/<input type="checkbox" ([^>]+)>/g)].map(([, attrs]) => {
            const el = new Element();
            el.dataset.idx = attrs.match(/data-idx="(\d+)"/)[1];
            el.checked = attrs.includes('checked');
            return el;
        });
        return this.checkboxes;
    }
    closest() { return new Element(); }
    append() {}
    appendChild() {}
    setAttribute() {}
    getAttribute() { return null; }
    focus() {}
    select() {}
    scrollIntoView() {}
    remove() {}
}

/* A pane whose rows can be replaced one at a time, as in a browser — for the
   tests of what a render rebuilds and what it only patches (CS-025). The
   plain Element above has no children, so the app draws it whole, which is
   what every older test here was written against. */
class Row extends Element {
    constructor(pane, html) {
        super();
        this.pane = pane; this.html = html;
        // A spacer stands in for unmounted rows; it is a child, not a row.
        this.isItem = html.startsWith('<div class="row-item');
        if (this.isItem) this.classList.add('row-item');
        const idx = html.match(/data-idx="(\d+)"/);
        if (idx) this.dataset.idx = idx[1];
    }
    set outerHTML(html) { this.html = html; this.pane.replaced.push(Number(this.dataset.idx)); }
    contains() { return false; }
}

class RowPane extends Element {
    get innerHTML() { return this.rows ? this.rows.map(row => row.html).join('') : (this.markup || ''); }
    set innerHTML(html) {
        this.markup = html;
        this.rebuilds = (this.rebuilds || 0) + 1;
        this.replaced = [];
        const parts = html ? html.split(/(?=<div class="row-(?:item|spacer))/) : [];
        const allRows = parts.length > 0 && parts.every(part => /^<div class="row-(item|spacer)/.test(part));
        this.rows = allRows ? parts.map(part => new Row(this, part)) : null;
    }
    get children() { return this.rows || []; }
    /* The rows on the page, by index — and nothing for one that is not mounted. */
    querySelector(selector) {
        const idx = selector.match(/data-idx="(\d+)"/);
        const items = this.children.filter(row => row.isItem);
        if (idx) return items.find(row => row.dataset.idx === idx[1]) || null;
        return selector.includes('.row-item') ? items[0] || null : new Element();
    }
    mounted() { return this.children.filter(row => row.isItem).map(row => Number(row.dataset.idx)); }
    spacers() {
        return this.children.filter(row => !row.isItem)
            .map(row => Number(row.html.match(/height:(\d+(?:\.\d+)?)px/)[1]));
    }
    async scrollTo(top) { this.scrollTop = top; await this.dispatch('scroll'); }
    /* Forget what has been counted so far; a test then reads what ITS step did. */
    watch() { this.rebuilds = 0; this.replaced = []; return this; }
}

const markup = fs.readFileSync(path.join(__dirname, '../../app/static/index.html'), 'utf8');
const staticIds = new Set([...markup.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]));

function app({ patchable = false, naming = name, electronAPI, film } = {}) {
    const elements = new Map(), intervals = new Map(), timeouts = new Map();
    const requests = [];
    let clockId = 0, handler = () => new Promise(() => {});
    const el = id => {
        if (!elements.has(id)) elements.set(id, new Element());
        return elements.get(id);
    };
    if (patchable) ['left-list', 'right-list'].forEach(id => elements.set(id, new RowPane()));
    const document = Object.assign(new Element(), {
        body: new Element(), documentElement: new Element(),
        getElementById(id) {
            if (elements.has(id) || staticIds.has(id)) return el(id);
            // Dialog controls are mounted by the renderer after startup.
            for (const node of elements.values()) {
                if (node.innerHTML?.includes(`id="${id}"`)) return el(id);
            }
            return null;
        },
        querySelector: () => null,
        querySelectorAll: selector => film && selector.endsWith(".preset-btn[data-template]") ? [film] : [], createElement: () => new Element(),
    });
    document.body.appendChild = node => { if (node.id) elements.set(node.id, node); return node; };
    const sandbox = {
        electronAPI, document, console, URL, URLSearchParams, structuredClone,
        location: { origin: 'http://127.0.0.1:8888', hash: '', search: '', pathname: '/' },
        history: { replaceState() {} }, navigator: {},
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        setTimeout: cb => { const id = ++clockId; timeouts.set(id, cb); return id; },
        clearTimeout: id => timeouts.delete(id),
        setInterval: cb => { const id = ++clockId; intervals.set(id, cb); return id; },
        clearInterval: id => intervals.delete(id), requestAnimationFrame: cb => cb(),
        addEventListener() {},
        fetch: async (url, options = {}) => {
            const req = { url, headers: options.headers, body: options.body ? JSON.parse(options.body) : null };
            requests.push(req);
            // Naming is infrastructure now, not a per-test endpoint: a manual
            // edit asks the backend where the name lands (FIX-021), and every
            // test here is about ordering rather than about naming rules.
            // Answered centrally so each test keeps routing only what it
            // exercises, with the shape app/main.py returns.
            const body = url === '/api/name' ? await naming(req) : await handler(req);
            // A handler answers { refusal: { status, statusText, body } } to
            // play a server that said no.
            if (body && body.refusal) {
                const { statusText = '', body: errorBody = {} } = body.refusal;
                return { ok: false, statusText, json: async () => errorBody };
            }
            return { ok: true, json: async () => body };
        },
    };
    sandbox.window = sandbox;
    const context = vm.createContext(sandbox);
    const staticDir = path.resolve(__dirname, '../../app/static');
    if (film) el("template").value = film.initial;
    vm.runInContext(fs.readFileSync(path.join(staticDir, 'escape.js'), 'utf8'), context);
    const source = fs.readFileSync(process.env.CINESORT_LIFECYCLE_SOURCE || path.join(staticDir, 'app.js'), 'utf8');
    const end = source.lastIndexOf('})();');
    // Expose closure state to fixtures; all handlers remain production code.
    vm.runInContext(source.slice(0, end) + `
        window.fixture = {
            renderUpdateCard, updCheckNow,
            doScan, scanPaths, handleDroppedPaths, doMatch, doRename, takeInventory, findIdenticalFiles, showConflictsDialog, showDuplicateGroups,
            startOver, refreshPlan, onPlanSettingsChanged, remapRows, updateFooter, updateTemplatePreview,
            status, statusDone, removeSingleFile,
            reapplyHistoryEntry, historySummary, loadProfiles, showBrowseDialog, showSettings, closeModal, applyImportedPlan, keyboardRemap, planRow,
            prompt(answer) { promptDialog = async () => answer; },
            consent(answer) { confirmDialog = async message => typeof answer === "function" ? answer(message) : answer; },
            saved() { window._savedReviews = [{ id: 'old' }]; },
            remap() { return remapSource; },
            correctEpisode, previewCorrection, episodeFilterMatches, companionsOf,
            lookUpAgain, onViewportChange, moveRowFocus,
            filter(text) { paneFilterText = text; renderLeft(); renderRight(); },
            currentPositions, correctionFor,
            picker(value) { _episodePicker = value; return value; },
            pending(files) { window._pendingMatchFiles = files; },
            setRows(files, matches, selected) {
                scannedFiles = files; matchResults = matches;
                selectedSet = new Set(selected); renderLeft(); renderRight(); updateFooter();
            },
            state() { return { files: scannedFiles, matches: matchResults,
                selected: [...selectedSet], focused: focusedIdx }; },
        };
    ` + source.slice(end), context);
    el('action').value = 'move'; if (!film) el('template').value = '{n}'; el('scan-path').value = '/media';
    return { ...context.fixture, R: context.R, el, document, intervals, timeouts, requests,
        route: fn => { handler = fn; },
        count: url => requests.filter(r => r.url === url).length,
        rows(names = ['a', 'b', 'c'], selected = [0, 1]) {
            const files = names.map(n => ({ path: `/media/${n}.mkv`, filename: `${n}.mkv` }));
            const matches = files.map(f => ({ original: f.path, matched: true, manual: true,
                score: 1, metadata: null, new_path: `/media/new-${f.filename}`, new_name: `new-${f.filename}` }));
            context.fixture.setRows(files, matches, selected);
            return { files, matches };
        },
    };
}

const name = req => {
    const dot = req.body.original.lastIndexOf('.');
    const ext = dot > 0 ? req.body.original.slice(dot) : '';
    const base = req.body.action !== 'rename' && req.body.output_dir
        ? req.body.output_dir
        : req.body.original.slice(0, req.body.original.lastIndexOf('/'));
    return { new_name: req.body.stem + ext, new_path: `${base}/${req.body.stem}${ext}`,
             truncated: false, sanitized: false, limit_bytes: 251 };
};

const plan = req => ({ template: req.body.template, conflicts: [], rows: req.body.rows.map(r => ({
    original: r.original, new_path: r.path || `/media/planned-${path.basename(r.original)}`,
    new_name: path.basename(r.path || r.original), preview: r.path || r.original,
})) });
const result = (original, success, extra = {}) => ({ original, success, destination: '/media/done.mkv', ...extra });
const batch = (results, action = 'move') => ({ action, batch_id: 'batch', total: results.length,
    success: results.filter(r => r.success && !r.partial).length,
    failed: results.filter(r => !r.success).length,
    partial: results.filter(r => r.partial).length, results });
const paths = app => Array.from(app.state().files, f => f.path);

test('mixed results retain failed, held, and unselected rows with selection and retry error', async () => {
    const a = app(); a.rows(['a', 'b', 'c', 'held'], [0, 1, 3]);
    a.state().matches[3].stale = true;
    a.route(req => req.url === '/api/plan' ? plan(req) : batch([
        result('/media/a.mkv', true), result('/media/b.mkv', false, { error: 'Permission denied' }),
    ]));
    await a.doRename();
    assert.deepEqual(paths(a), ['/media/b.mkv', '/media/c.mkv', '/media/held.mkv']);
    assert.deepEqual(Array.from(a.state().selected), [0, 2]);
    assert.match(a.el('right-list').innerHTML, /Permission denied/);
});

test('TEST leaves every row, plan, and selection available for a real run', async () => {
    const a = app(); a.rows(); a.el('action').value = 'test';
    a.route(req => req.url === '/api/plan' ? plan(req) : batch([
        result('/media/a.mkv', true), result('/media/b.mkv', true),
    ], 'test'));
    await a.doRename();
    assert.deepEqual(paths(a), ['/media/a.mkv', '/media/b.mkv', '/media/c.mkv']);
    assert.deepEqual(Array.from(a.state().selected), [0, 1]);
    assert.equal(a.state().matches[0].new_path, '/media/new-a.mkv');
    assert.equal(a.el('btn-rename').disabled, false);
});

test('duplicate activation is guarded before planning and after checkbox changes', async () => {
    const a = app(); a.rows();
    const planning = deferred(), renaming = deferred();
    a.route(req => req.url === '/api/plan' ? planning.promise : renaming.promise);
    const first = a.el('btn-rename').dispatch('click');
    const second = a.doRename(); // same handler reached by keyboard/native button activation
    assert.equal(a.count('/api/plan'), 1);
    planning.resolve(plan(a.requests.find(r => r.url === '/api/plan')));
    await flush();
    const cb = a.el('left-list').checkboxes[2]; cb.checked = true; await cb.dispatch('change');
    assert.equal(a.el('btn-rename').disabled, true);
    await a.doRename();
    assert.equal(a.count('/api/rename'), 1);
    renaming.resolve(batch([result('/media/a.mkv', false, { error: 'Cancelled' })]));
    await Promise.all([first, second]);
});

test('match merges by source and preserves a later manual edit and unselected matches', async () => {
    const a = app(); a.rows(); const reply = deferred();
    a.route(req => req.url === '/api/match' ? reply.promise : plan(req));
    const work = a.doMatch();
    await a.R.commitInlineEdit(0, 'Hand picked');
    reply.resolve({ results: [0, 1].map(i => ({ original: `/media/${i ? 'b' : 'a'}.mkv`,
        matched: true, score: 1, metadata: { title: 'Auto' }, new_path: '/media/auto.mkv' })) });
    await work;
    assert.equal(a.state().matches[0].manual, true);
    assert.equal(a.state().matches[0].new_name, 'Hand picked.mkv');
    assert.equal(a.state().matches[1].metadata.title, 'Auto');
    assert.equal(a.state().matches[2].new_path, '/media/new-c.mkv');
});

test('reset detaches rename without claiming cancellation or replacing a newer review', async () => {
    const a = app(); a.rows(); const reply = deferred();
    a.route(req => req.url === '/api/plan' ? plan(req) : reply.promise);
    const work = a.doRename(); await flush();
    a.startOver();
    assert.match(a.el('status-text').textContent, /continu|still (be )?running/i);
    assert.match(a.el('status-text').textContent, /History/);
    a.rows(['new'], [0]);
    reply.resolve(batch([result('/media/a.mkv', true)]));
    await work;
    assert.deepEqual(paths(a), ['/media/new.mkv']);
    assert.equal(a.el('modal-overlay').classList.contains('hidden'), true);
});

test('a late progress response cannot replace a completed job status or cancellation target', async () => {
    const a = app(); a.rows(); const reply = deferred(), poll = deferred();
    a.route(req => req.url === '/api/match' ? reply.promise : req.url.endsWith('-progress') ? poll.promise : plan(req));
    const work = a.doMatch();
    const tick = [...a.intervals.values()].at(-1)();
    reply.resolve({ results: [] }); await work;
    const text = a.el('status-text').textContent;
    poll.resolve({ active: true, job_id: 'old', total: 4, current: 2, group: 'OLD' }); await tick;
    assert.equal(a.el('status-text').textContent, text);
    assert.equal(a.el('status-cancel').classList.contains('hidden'), true);
});

test('an old plan cannot overwrite a manual edit or a newer plan', async () => {
    const a = app(); a.rows(); const old = deferred();
    a.route(req => a.count('/api/plan') === 1 ? old.promise : plan(req));
    const first = a.refreshPlan().catch(() => {});
    await a.R.commitInlineEdit(0, 'Later edit');
    await a.refreshPlan();
    old.resolve(plan(a.requests.find(r => r.url === '/api/plan'))); await first;
    assert.equal(a.state().matches[0].new_path, '/media/Later edit.mkv');
});

test('cancelled operations stay retryable; partial disk changes go to Results and History', async () => {
    const a = app(); a.rows(['partial', 'cancelled', 'unselected'], [0, 1]);
    a.route(req => req.url === '/api/plan' ? plan(req) : batch([
        result('/media/partial.mkv', true, { partial: 'Source cleanup failed' }),
        result('/media/cancelled.mkv', false, { error: 'Cancelled before rename' }),
    ]));
    await a.doRename();
    assert.deepEqual(paths(a), ['/media/cancelled.mkv', '/media/unselected.mkv']);
    assert.match(a.el('right-list').innerHTML, /Cancelled before rename/);
    assert.match(a.el('modal-body').innerHTML, /Source cleanup failed/);
    assert.equal(a.state().selected[0], 0);
});

test('transport failure retains the review and releases the job for retry', async () => {
    const a = app(); a.rows();
    a.route(req => req.url === '/api/plan' ? plan(req) : Promise.reject(new Error('Disconnected')));
    await a.doRename();
    assert.deepEqual(paths(a), ['/media/a.mkv', '/media/b.mkv', '/media/c.mkv']);
    assert.match(a.el('status-text').textContent, /Disconnected/);
    assert.equal(a.el('btn-rename').disabled, false);
    assert.equal(a.el('btn-scan').disabled, false);
});

test('changed settings during preflight stop submission and retain the review', async () => {
    const a = app(); a.rows(); const reply = deferred();
    a.route(() => reply.promise);
    const work = a.doRename();
    a.el('template').value = '{n} changed';
    reply.resolve(plan(a.requests.find(r => r.url === '/api/plan')));
    await work;
    assert.equal(a.count('/api/rename'), 0);
    assert.equal(paths(a).length, 3);
    assert.equal(a.el('btn-rename').disabled, false);
});

for (const start of ['doScan', 'scanPaths', 'handleDroppedPaths']) {
    test(`${start} shares the job guard and ignores reset responses`, async () => {
        const a = app(); a.rows(); const reply = deferred();
        a.route(() => reply.promise);
        const work = a[start](['/media/drop']);
        await a.document.dispatch('keydown', { key: 'Enter' });
        await a.el('scan-path').dispatch('keydown', { key: 'Enter' });
        await a.scanPaths(['/media/second']); await a.doMatch(); await a.doRename();
        assert.equal(a.count('/api/scan') + a.count('/api/scan-batch'), 1);
        assert.equal(a.count('/api/match') + a.count('/api/rename'), 0);
        a.startOver();
        assert.equal(a.el('btn-scan').disabled, true);
        const status = a.el('status-text').textContent;
        a.rows(['new'], [0]); a.status('New review');
        reply.resolve({ files: [{ path: '/media/old', filename: 'old' }] }); await work;
        assert.deepEqual(paths(a), ['/media/new.mkv']);
        assert.equal(a.el('status-text').textContent, 'New review');
        assert.notEqual(status, 'New review');
        assert.equal(a.el('btn-scan').disabled, false);
    });
}

test('scan results cannot erase an edit made while scanning', async () => {
    const a = app(); a.rows(); const reply = deferred();
    a.route(() => reply.promise);
    const work = a.doScan();
    await a.R.commitInlineEdit(0, 'Keep this');
    reply.resolve({ files: [{ path: '/media/other', filename: 'other' }] }); await work;
    assert.equal(a.state().matches[0].new_name, 'Keep this.mkv');
    assert.equal(paths(a).length, 3);
});

for (const pick of ['selectMovie', 'selectShow']) {
    test(`${pick} preserves edits and rejects duplicate submissions`, async () => {
        const a = app(); const { files } = a.rows(); const reply = deferred();
        a.pending([files[0]]);
        a.route(req => req.url === '/api/match' ? reply.promise : plan(req));
        const work = a.R[pick](42, 'Picked');
        await a.R[pick](42, 'Picked');
        assert.equal(a.count('/api/match'), 1);
        await a.R.commitInlineEdit(0, 'New decision');
        reply.resolve({ results: [{ original: files[0].path, matched: true,
            metadata: { title: 'Old decision' }, score: 1, new_path: '/media/old.mkv' }] });
        await work; await flush();
        assert.equal(a.state().matches[0].new_name, 'New decision.mkv');
        assert.equal(a.state().matches[1].new_path, '/media/new-b.mkv');
    });
}

/* The movie and the show pick share one sequence now (open finding 7). The
   duplication they replaced is how F5 happened — one copy ran the confidence
   gate over the picked rows and the other did not — so what matters is that
   each still sends ITS OWN selected_* fields and provider. */
test('each pick sends its own id fields through the shared sequence', async () => {
    const a = app(); const { files } = a.rows();
    const seen = [];
    a.route(req => {
        if (req.url === '/api/match') { seen.push(req.body); return { results: [] }; }
        return plan(req);
    });

    a.pending([files[0]]);
    await a.R.selectMovie(42, 'omdb');
    a.pending([files[0]]);
    await a.R.selectShow(1396, 'Test Show', null, 'tvmaze');
    await flush();

    assert.equal(seen.length, 2);
    assert.equal(seen[0].selected_movie_id, '42');
    assert.equal(seen[0].selected_movie_source, 'omdb');
    assert.equal(seen[0].selected_show_id, undefined);
    assert.equal(seen[1].selected_show_id, 1396);
    assert.equal(seen[1].selected_show_name, 'Test Show');
    assert.equal(seen[1].datasource, 'tvmaze');       // the id's provider, not the dropdown
    assert.equal(seen[1].selected_movie_id, undefined);
});

/* H-1 made batches refuse past a ceiling, through FastAPI's own validation,
   which answers with a LIST of {loc, msg}. The page only read string details
   and {errors} objects, so every such refusal reached the user as a bare
   "Unprocessable Entity". */
test('a validation refusal reaches the user as words', async () => {
    const a = app(); const { files } = a.rows();
    a.pending([files[0]]);
    a.route(req => req.url === '/api/match'
        ? { refusal: { statusText: 'Unprocessable Entity', body: { detail: [
            { loc: ['body', 'files'], msg: 'List should have at most 50000 items' }] } } }
        : plan(req));

    await a.R.selectShow(1396, 'Show', null, 'tmdb');
    await flush();

    const shown = a.el('status-text').textContent;
    assert.match(shown, /at most 50000 items/);
    assert.doesNotMatch(shown, /Unprocessable Entity/);
});

test('a refusal with a plain sentence is shown as it was sent', async () => {
    const a = app(); const { files } = a.rows();
    a.pending([files[0]]);
    a.route(req => req.url === '/api/match'
        ? { refusal: { statusText: 'Forbidden', body: { detail: 'Refused: this request came from another site.' } } }
        : plan(req));

    await a.R.selectShow(1396, 'Show', null, 'tmdb');
    await flush();

    assert.match(a.el('status-text').textContent, /came from another site/);
});

test('a removed row is never resurrected by Match and other rows still match by source', async () => {
    const a = app(); const { files } = a.rows(); const reply = deferred();
    a.route(req => req.url === '/api/match' ? reply.promise : plan(req));
    const work = a.doMatch(); a.removeSingleFile(0);
    reply.resolve({ results: files.slice(0, 2).map(f => ({ original: f.path,
        matched: true, metadata: { title: f.filename }, score: 1 })) });
    await work;
    assert.deepEqual(paths(a), ['/media/b.mkv', '/media/c.mkv']);
    assert.equal(a.state().matches[0].metadata.title, 'b.mkv');
});

test('late errors and progress from an old job cannot replace a new scan', async () => {
    const a = app(); a.rows(); const old = deferred(), poll = deferred(), scan = deferred();
    a.route(req => req.url === '/api/match' ? old.promise : req.url.endsWith('-progress') ? poll.promise : scan.promise);
    const work = a.doMatch(); const tick = [...a.intervals.values()].at(-1)();
    a.startOver(); a.status('Reset notice');
    old.reject(new Error('Old error')); await work;
    assert.equal(a.el('status-text').textContent, 'Reset notice');
    a.el('scan-path').value = '/media/new'; const newer = a.doScan();
    const status = a.el('status-text').textContent;
    poll.resolve({ active: true, total: 3, current: 2, group: 'OLD', job_id: 'old' }); await tick;
    assert.equal(a.el('status-text').textContent, status);
    scan.resolve({ files: [{ path: '/media/new', filename: 'new' }] }); await newer;
    assert.deepEqual(paths(a), ['/media/new']);
});

test('reset during rename preflight never submits a disk operation', async () => {
    const a = app(); a.rows(); const reply = deferred();
    a.route(() => reply.promise);
    const work = a.doRename(); a.startOver();
    reply.resolve(plan(a.requests.find(r => r.url === '/api/plan'))); await work;
    assert.equal(a.count('/api/rename'), 0);
    assert.equal(a.el('btn-scan').disabled, false);
});

test('an old status timeout cannot hide a newer running job', async () => {
    const a = app(); a.rows();
    a.statusDone('Previous result');
    const timers = [...a.timeouts.values()];
    const reply = deferred(); a.route(() => reply.promise);
    const work = a.doMatch();
    for (const timer of timers) timer();
    assert.equal(a.el('status-bar').classList.contains('hidden'), false);
    assert.equal(a.el('status-cancel').classList.contains('hidden'), false);
    reply.resolve({ results: [] });
    a.startOver(); await work;
});

test('an old sample-preview reply cannot repaint a new template', async () => {
    const a = app(); const reply = deferred();
    a.route(() => reply.promise);
    a.el('template').value = 'old'; a.updateTemplatePreview();
    const work = [...a.timeouts.values()].at(-1)();
    a.el('template').value = ''; a.updateTemplatePreview();
    reply.reject(new Error('old preview failure')); await work;
    assert.equal(a.el('template-preview').textContent, '');
});

test('a remap failure after reset cannot roll old rows into a new review', async () => {
    const a = app(); a.rows(['a', 'b'], [0, 1]); const reply = deferred();
    for (const m of a.state().matches) { delete m.manual; m.metadata = { title: m.original }; }
    a.route(() => reply.promise);
    const work = a.remapRows(0, 1);
    a.startOver(); a.rows(['new'], [0]);
    reply.reject(new Error('old failure')); await work;
    assert.deepEqual(paths(a), ['/media/new.mkv']);
    assert.equal(a.state().matches.length, 1);
    assert.equal(a.state().matches[0].original, '/media/new.mkv');
});

test('a late failed plan is reported as stale and leaves the newer plan intact', async () => {
    const a = app(); a.rows(); const old = deferred();
    a.route(req => a.count('/api/plan') === 1 ? old.promise : plan(req));
    const first = a.refreshPlan();
    const rejected = assert.rejects(first, /review changed/i);
    await a.R.commitInlineEdit(0, 'Newer');
    await a.refreshPlan();
    old.reject(new Error('Outdated plan error')); await rejected;
    assert.equal(a.state().matches[0].new_path, '/media/Newer.mkv');
});

test('music returned for older settings is held for a fresh match', async () => {
    const a = app(); const { files } = a.rows(['song'], [0]); const reply = deferred();
    a.route(req => req.url === '/api/match' ? reply.promise : plan(req));
    const work = a.doMatch();
    a.el('dest-path').value = '/media/new-destination';
    reply.resolve({ results: [{ original: files[0].path, matched: true, score: 1,
        metadata: { artist: 'Artist', album: 'Album' }, new_path: '/media/old/song.mkv' }] });
    await work;
    assert.equal(a.state().matches[0].stale, true);
    await a.doRename();
    assert.equal(a.count('/api/rename'), 0);
    assert.deepEqual(paths(a), ['/media/song.mkv']);
});

/* ── CS-002: a suggestion is not a decision ─────────────────────────────
 * The server marks each match confirmed / review / unmatched. A checked box
 * selects a file; only a confirmed match, the user's own pick or name, or a
 * suggestion the user ticked may reach the rename worker. */
const suggested = (a, rows, selected = []) => {
    const files = rows.map(r => ({ path: `/media/${r.name}.mkv`, filename: `${r.name}.mkv` }));
    const matches = rows.map((r, i) => ({ original: files[i].path, matched: true,
        metadata: { title: r.name }, new_path: `/media/out-${r.name}.mkv`,
        new_name: `out-${r.name}.mkv`, ...r.match }));
    a.setRows(files, matches, selected);
};
const renamed = a => a.requests.filter(r => r.url === '/api/rename')
    .flatMap(r => r.body.operations.map(op => op.original));
const ordinary = req => req.url === '/api/plan' ? plan(req)
    : batch(req.body.operations.map(op => result(op.original, true)));
const CONFIRMED = { score: 1, decision: 'confirmed', reason_codes: [] };
const WEAK = { score: 0.5, decision: 'review', reason_codes: ['below_floor'] };
const CONFLICT = { score: 1, decision: 'review', reason_codes: ['year_conflict'] };

test('a conflict at full score never reaches the worker, even through bulk select', async () => {
    const a = app();
    suggested(a, [{ name: 'sure', match: CONFIRMED }, { name: 'conflict', match: CONFLICT }]);
    a.route(ordinary);
    await a.el('bulk-matched').dispatch('click');
    assert.deepEqual(Array.from(a.state().selected), [0, 1]);
    assert.match(a.el('right-list').innerHTML, /Needs a correction/);
    await a.doRename();
    assert.deepEqual(renamed(a), ['/media/sure.mkv']);
});

test('ticking a conflict selects the file but does not approve the match', async () => {
    const a = app();
    suggested(a, [{ name: 'conflict', match: CONFLICT }]);
    a.route(ordinary);
    const cb = a.el('left-list').checkboxes[0]; cb.checked = true; await cb.dispatch('change');
    assert.deepEqual(Array.from(a.state().selected), [0]);
    assert.ok(!a.state().matches[0].approved);
    assert.equal(a.el('btn-rename').disabled, true);
    await a.doRename();
    assert.deepEqual(renamed(a), []);
});

test('an ordinary 0.50 suggestion arrives unchecked and renames only once ticked', async () => {
    const a = app();
    const files = ['sure', 'weak'].map(n => ({ path: `/media/${n}.mkv`, filename: `${n}.mkv` }));
    a.setRows(files, [null, null], [0, 1]);
    a.route(req => req.url === '/api/match' ? { results: [
        { original: '/media/sure.mkv', matched: true, metadata: { title: 'Sure' },
          new_path: '/media/out-sure.mkv', ...CONFIRMED },
        { original: '/media/weak.mkv', matched: true, metadata: { title: 'Weak' },
          new_path: '/media/out-weak.mkv', ...WEAK },
    ] } : ordinary(req));
    await a.doMatch();
    assert.deepEqual(Array.from(a.state().selected), [0]);

    await a.el('bulk-matched').dispatch('click');          // bulk select is not an approval
    await a.doRename();
    assert.deepEqual(renamed(a), ['/media/sure.mkv']);
});

test('ticking a weak suggestion is the explicit choice that includes it', async () => {
    const a = app();
    suggested(a, [{ name: 'weak', match: WEAK }]);
    a.route(ordinary);
    const cb = a.el('left-list').checkboxes[0]; cb.checked = true; await cb.dispatch('change');
    assert.equal(a.state().matches[0].approved, true);
    await a.doRename();
    assert.deepEqual(renamed(a), ['/media/weak.mkv']);
});

test('a pick by id and a typed name stay renameable whatever their score', async () => {
    const a = app();
    suggested(a, [{ name: 'picked', match: { ...WEAK, pinned: true } },
                  { name: 'typed', match: { ...WEAK, manual: true } }], [0, 1]);
    a.route(ordinary);
    await a.doRename();
    assert.deepEqual(renamed(a), ['/media/picked.mkv', '/media/typed.mkv']);
});

test('a match from before decisions existed is judged by its score', async () => {
    const a = app();
    suggested(a, [{ name: 'old-high', match: { score: 0.9 } },
                  { name: 'old-low', match: { score: 0.5 } }], [0, 1]);
    a.route(ordinary);
    await a.doRename();
    assert.deepEqual(renamed(a), ['/media/old-high.mkv']);
});

test('a remap moves the decision with the match and drops the approval', async () => {
    const a = app();
    suggested(a, [{ name: 'weak', match: { ...WEAK, approved: true } },
                  { name: 'sure', match: CONFIRMED }], [0, 1]);
    a.route(ordinary);
    await a.remapRows(0, 1);
    const [first, second] = a.state().matches;
    assert.equal(first.decision, 'confirmed');
    assert.deepEqual(Array.from(second.reason_codes), ['below_floor']);
    assert.ok(!first.approved && !second.approved);
});

/* ─── One file's episode, chosen by hand — CS-020 ────────────────────────
 * A correction is applied to ONE row: its siblings' matches, paths and
 * ticks are not touched, and an answer that arrives for a row which has
 * since become a different file is dropped. */

const EPISODES = [1, 2, 3].map(number => ({
    path: `/tv/Show.S01E0${number}.mkv`, filename: `Show.S01E0${number}.mkv`,
    clean_name: 'Show', media_type: 'series', season: 1, episode: number, size: 100 }));
const matchedAs = (file, season, episode) => ({
    original: file.path, filename: file.filename, matched: true, ...CONFIRMED,
    new_path: `/tv/Show/Show - S0${season}E0${episode}.mkv`,
    new_name: `Show - S0${season}E0${episode}.mkv`,
    metadata: { show: 'Show', show_id: '1396', datasource: 'tmdb', season, episode } });
const CHOICE = { datasource: 'tmdb', show_id: '1396', positions: [[2, 1]], size: 100 };

function corrected(a, { subtitles = false } = {}) {
    const files = EPISODES.map(file => ({ ...file }));
    if (subtitles) {
        files.push({ path: '/tv/Show.S01E02.en.srt', filename: 'Show.S01E02.en.srt',
                     clean_name: 'Show', media_type: 'series', season: 1, episode: 2 });
    }
    const matches = files.map((file, index) => index < 3 ? matchedAs(file, 1, index + 1) : null);
    a.setRows(files, matches, [0, 2]);                    // the middle row is NOT ticked
    return files;
}

// The server's answer to a match that carries corrections: each file as the
// position its correction names, else as detected.
const serverMatch = req => ({ conflicts: [], results: req.body.files.map(file => {
    const [season, episode] = file.correction ? file.correction.positions[0]
                                              : [file.season, file.episode];
    return { ...matchedAs(file, season, episode),
             ...(file.correction ? { corrected: { ...file.correction, detected: 'S01E02' } } : {}) };
}) });
// The planner renders from the row's stored metadata, as the server does.
const planFromMetadata = req => ({ template: req.body.template, conflicts: [],
    rows: req.body.rows.map(row => {
        const name = `Show - S0${row.metadata.season}E0${row.metadata.episode}.mkv`;
        return { original: row.original, new_path: `/tv/Show/${name}`, new_name: name, preview: name };
    }) });
const correcting = req => req.url === '/api/match' ? serverMatch(req)
    : req.url === '/api/plan' ? planFromMetadata(req) : ordinary(req);

test('correcting one of three episodes leaves its siblings exactly as they were', async () => {
    const a = app();
    const files = corrected(a);
    a.route(correcting);
    const before = structuredClone(a.state().matches);

    assert.equal(await a.correctEpisode(files[1], CHOICE), true);

    const sent = a.requests.find(req => req.url === '/api/match').body.files;
    assert.deepEqual(sent.map(file => file.filename), ['Show.S01E02.mkv']);
    assert.deepEqual(sent[0].correction, CHOICE);
    const { matches, selected } = a.state();
    assert.equal(matches[1].new_name, 'Show - S02E01.mkv');
    const answer = row => [row.new_path, row.new_name, row.decision, row.metadata];
    assert.deepEqual(answer(matches[0]), answer(before[0]));
    assert.deepEqual(answer(matches[2]), answer(before[2]));
    assert.deepEqual(Array.from(selected).filter(index => index !== 1), [0, 2]);   // their ticks stand
    assert.equal(files[1].episode, 2);                                 // detected numbers stand
});

test('the subtitles named after the file go with it, and no other row does', async () => {
    const a = app();
    const files = corrected(a, { subtitles: true });
    a.route(correcting);

    await a.correctEpisode(files[1], CHOICE);

    const sent = a.requests.find(req => req.url === '/api/match').body.files;
    assert.deepEqual(sent.map(file => file.filename), ['Show.S01E02.mkv', 'Show.S01E02.en.srt']);
});

test('a correction is sent again with every later match, and with a saved review', async () => {
    const a = app();
    const files = corrected(a);
    a.route(correcting);
    await a.correctEpisode(files[1], CHOICE);

    await a.doMatch();

    const rematch = a.requests.filter(req => req.url === '/api/match').pop().body.files;
    assert.deepEqual(rematch.map(file => file.correction || null), [null, CHOICE, null]);
    assert.equal(a.state().matches[1].new_name, 'Show - S02E01.mkv');   // still the chosen episode
});

test('editing the template re-plans the corrected position, not the detected one', async () => {
    const a = app();
    const files = corrected(a);
    a.route(correcting);
    await a.correctEpisode(files[1], CHOICE);

    await a.refreshPlan();

    const row = a.requests.filter(req => req.url === '/api/plan').pop().body.rows
        .find(planned => planned.original === files[1].path);
    assert.equal(row.metadata.season, 2);
    assert.equal(row.metadata.episode, 1);
});

test('an answer that arrives for a row which became another file is not applied', async () => {
    const a = app();
    const files = corrected(a);
    let answer;
    a.route(req => req.url === '/api/match'
        ? new Promise(resolve => { answer = () => resolve(serverMatch(req)); })
        : ordinary(req));

    const pending = a.correctEpisode(files[1], CHOICE);
    await flush();
    // The same path is rescanned meanwhile: it is a different file now.
    const replaced = { ...EPISODES[1], size: 999 };
    const rows = a.state().files;
    rows[1] = replaced;
    answer();

    assert.equal(await pending, false);
    assert.equal(a.state().matches[1].new_name, 'Show - S01E02.mkv');   // as it was
    assert.equal(replaced.correction, undefined);
});

test('a failed lookup puts the previous state back', async () => {
    const a = app();
    const files = corrected(a);
    a.route(req => req.url === '/api/match'
        ? { refusal: { statusText: 'Bad Gateway', body: { detail: 'TMDb is down' } } }
        : correcting(req));

    assert.equal(await a.correctEpisode(files[1], CHOICE), false);

    assert.equal(files[1].correction, undefined);
    assert.equal(a.state().matches[1].new_name, 'Show - S01E02.mkv');
});

test('reverting removes the correction and matches the file as detected again', async () => {
    const a = app();
    const files = corrected(a);
    a.route(correcting);
    await a.correctEpisode(files[1], CHOICE);

    await a.correctEpisode(files[1], null);

    assert.equal(files[1].correction, undefined);
    assert.equal(a.state().matches[1].new_name, 'Show - S01E02.mkv');
    assert.equal(a.state().matches[1].corrected, undefined);
});

test('a correction the server says is outdated is dropped from the file', async () => {
    const a = app();
    const files = corrected(a);
    files[1].correction = { ...CHOICE, size: 5 };
    a.setRows(files, a.state().matches, [0, 1, 2]);
    a.route(req => req.url === '/api/match' ? { conflicts: [], results: req.body.files.map(
        file => ({ ...matchedAs(file, file.season, file.episode),
                   ...(file.correction ? { correction_outdated: true } : {}) })) } : ordinary(req));

    await a.doMatch();

    assert.equal(a.state().files[1].correction, undefined);
});

test('a preview changes nothing, and a late one is ignored', async () => {
    const a = app();
    const files = corrected(a);
    a.route(correcting);
    const before = structuredClone(a.state());
    const picker = a.picker({ file: files[1], gen: 0, datasource: 'tmdb', show_id: '1396',
                              chosen: new Set(['2:1']), request: 0 });

    const row = await a.previewCorrection(picker, a.correctionFor(picker));

    assert.equal(row.new_name, 'Show - S02E01.mkv');
    assert.deepEqual(structuredClone(a.state()), before);
    assert.equal(files[1].correction, undefined);

    const late = a.previewCorrection(picker, a.correctionFor(picker));
    a.picker({ ...picker, file: files[2] });              // the picker moved to another file
    assert.equal(await late, null);
});

test('episodes are found by number, date or title', () => {
    const a = app();
    const episode = { season: 2, episode: 5, title: 'Breakage', air_date: '2009-04-05' };
    const fits = text => a.episodeFilterMatches(episode, text);

    assert.ok(fits('') && fits('S02E05') && fits('2x05') && fits('5') && fits('s2e5'));
    assert.ok(fits('2009') && fits('2009-04') && fits('2009-04-05') && fits('break'));
    assert.ok(!fits('S02E06') && !fits('6') && !fits('2010') && !fits('pilot'));
});

test('the picker opens on what the row is now', () => {
    const a = app();
    const range = { matched: true, metadata: { season: 1, episode: 3, episode_end: 4 } };

    assert.deepEqual(Array.from(a.currentPositions({}, range), pair => Array.from(pair)),
                     [[1, 3], [1, 4]]);
    assert.deepEqual(Array.from(a.currentPositions({ correction: CHOICE }, range)), CHOICE.positions);
    assert.deepEqual(Array.from(a.currentPositions({}, { matched: false })), []);
});

/* ─── Remembered file matches — CS-021 ───────────────────────────────────
 * The server remembers what a file was confirmed as only when the page says
 * the name is the match's own. */

test('only a name the match produced is offered to be remembered', async () => {
    const a = app();
    suggested(a, [{ name: 'matched', match: CONFIRMED },
                  { name: 'typed', match: { ...CONFIRMED, manual: true } },
                  { name: 'imported', match: { score: 1, decision: 'review',
                                               reason_codes: ['imported_plan'], approved: true } }],
              [0, 1, 2]);
    a.route(ordinary);

    await a.doRename();

    const operations = a.requests.find(req => req.url === '/api/rename').body.operations;
    assert.deepEqual(operations.map(op => op.confirmed_match), [true, false, false]);
});

test('look up again forgets that one file and matches it afresh', async () => {
    const a = app();
    const files = EPISODES.map(file => ({ ...file }));
    a.setRows(files, files.map((file, index) => ({
        ...matchedAs(file, 1, index + 1), reused: { evidence: 'renamed', saved: '2026-12-01T10:00:00' } })),
        [0, 1, 2]);
    a.route(req => req.url === '/api/match-store/forget' ? { removed: 1 }
        : req.url === '/api/match' ? { conflicts: [], results: req.body.files.map(
            file => matchedAs(file, file.season, file.episode)) }
        : ordinary(req));

    await a.lookUpAgain(1);

    const forgotten = a.requests.find(req => req.url === '/api/match-store/forget');
    assert.deepEqual(Array.from(forgotten.body.paths), ['/tv/Show.S01E02.mkv']);
    const rematch = a.requests.find(req => req.url === '/api/match');
    assert.equal(rematch.body.fresh, true);
    assert.deepEqual(rematch.body.files.map(file => file.filename), ['Show.S01E02.mkv']);
    const { matches } = a.state();
    assert.equal(matches[1].reused, undefined);
    assert.ok(matches[0].reused && matches[2].reused);          // the others still are
});

/* ─── A track the file's own tags argue with — CS-022 ───────────────────── */

test('a track conflict is never selected for the user, and ticking it is the acceptance', async () => {
    const a = app();
    const held = code => ({ score: 1, decision: 'review', reason_codes: [code, 'needs_review'] });
    suggested(a, [{ name: 'clean', match: CONFIRMED },
                  { name: 'swapped', match: held('track_conflict') },
                  { name: 'double', match: held('track_claimed_twice') }]);
    a.route(ordinary);

    await a.el('bulk-matched').dispatch('click');          // bulk select is not an approval
    await a.doRename();
    assert.deepEqual(renamed(a), ['/media/clean.mkv']);
    const boxes = a.el('left-list').checkboxes;
    assert.equal(boxes.length, 2);                         // the two held rows are what is left

    boxes[0].checked = true; await boxes[0].dispatch('change');
    await a.doRename();
    assert.equal(a.requests.filter(req => req.url === '/api/rename').length, 2);
});

/* ─── An album several editions fit — CS-023 ─────────────────────────── */

test('competing editions of an album are put to the user once, after the match', async () => {
    const a = app();
    const files = ['01', '02'].map(n => ({ path: `/music/Album/${n}.flac`, filename: `${n}.flac`,
                                           media_type: 'music', album: 'Album', artist: 'Band' }));
    a.setRows(files, [null, null], [0, 1]);
    a.route(req => req.url === '/api/match' ? {
        conflicts: [],
        results: files.map(file => ({ original: file.path, matched: true, ...CONFIRMED,
                                      new_path: `/music/out/${file.filename}`,
                                      metadata: { artist: 'Band', album: 'Album', title: 'T' } })),
        release_choices: [{ album: 'Album', artist: 'Band', files: files.map(file => file.path),
                            editions: [{ id: 'a', track_count: 12 }, { id: 'b', track_count: 15 }] }],
    } : ordinary(req));

    await a.doMatch();
    await flush();

    assert.match(a.el('status-text').textContent, /1 album\(s\) have several editions that fit/);
    assert.equal(a.el('modal-title').textContent, 'Choose Release');
    assert.equal(a.state().matches.filter(match => match && match.matched).length, 2);   // still matched
});

test('a match with no competing editions opens nothing', async () => {
    const a = app();
    const files = [{ path: '/music/Album/01.flac', filename: '01.flac', media_type: 'music' }];
    a.setRows(files, [null], [0]);
    a.route(req => req.url === '/api/match' ? { conflicts: [], results: [
        { original: files[0].path, matched: true, ...CONFIRMED, new_path: '/music/out/01.flac',
          metadata: { artist: 'Band', album: 'Album', title: 'T' } }] } : ordinary(req));

    await a.doMatch();
    await flush();

    assert.notEqual(a.el('modal-title').textContent, 'Choose Release');
});

/* ─── One preview pass, and a plan that has to succeed — CS-024 ─────────
 * The match used to compute a move-only conflict list that the page threw
 * away for the plan it asked for next. The page now says it does not want
 * it — so the plan is the only check, and without one there is no Rename. */

const planned = files => req => req.url === '/api/match' ? { conflicts: [], results: files.map(
    file => ({ original: file.path, matched: true, ...CONFIRMED, metadata: { title: 'T' },
               new_path: `/media/out-${file.filename}` })) } : ordinary(req);

test('a match asks for one preview: no conflict pass of its own, then the plan', async () => {
    const a = app();
    const files = [{ path: '/media/a.mkv', filename: 'a.mkv' }];
    a.setRows(files, [null], [0]);
    a.route(planned(files));

    await a.doMatch();

    const match = a.requests.find(req => req.url === '/api/match');
    assert.equal(match.body.skip_conflicts, true);
    assert.equal(a.requests.filter(req => req.url === '/api/plan').length, 1);
    assert.equal(a.el('btn-rename').disabled, false);
});

test('a plan that fails is said so, and Rename is unavailable until one succeeds', async () => {
    const a = app();
    const files = [{ path: '/media/a.mkv', filename: 'a.mkv' }];
    a.setRows(files, [null], [0]);
    let planWorks = false;
    a.route(req => req.url === '/api/plan' && !planWorks
        ? { refusal: { statusText: 'Service Unavailable', body: { detail: 'the server is busy' } } }
        : planned(files)(req));

    await a.doMatch();

    assert.match(a.el('status-text').textContent,
                 /the plan could not be checked \(the server is busy\) — Rename is unavailable/);
    assert.equal(a.el('btn-rename').disabled, true);
    assert.match(a.el('btn-rename').title, /could not be checked/);
    await a.doRename();
    assert.deepEqual(renamed(a), []);

    planWorks = true;
    await a.refreshPlan();
    assert.equal(a.el('btn-rename').disabled, false);
    assert.equal(a.el('btn-rename').title, '');
    await a.doRename();
    assert.deepEqual(renamed(a), ['/media/a.mkv']);
});

test('a failed plan is tried again on its own, a few times and no more', async () => {
    const a = app();
    const files = [{ path: '/media/a.mkv', filename: 'a.mkv' }];
    a.setRows(files, [null], [0]);
    a.route(req => req.url === '/api/plan'
        ? { refusal: { statusText: 'Service Unavailable', body: { detail: 'busy' } } }
        : planned(files)(req));
    await a.doMatch();
    const plans = () => a.requests.filter(req => req.url === '/api/plan').length;

    for (let round = 0; round < 12; round++) {
        const pending = [...a.timeouts.values()];
        a.timeouts.clear();
        pending.forEach(run => run());
        await flush();
    }

    assert.equal(plans(), 1 + 5);                          // the first, and five retries
    assert.equal(a.el('btn-rename').disabled, true);
});

test('starting over forgets a failed plan', async () => {
    const a = app();
    const files = [{ path: '/media/a.mkv', filename: 'a.mkv' }];
    a.setRows(files, [null], [0]);
    a.route(req => req.url === '/api/plan'
        ? { refusal: { statusText: 'Service Unavailable', body: { detail: 'busy' } } }
        : planned(files)(req));
    await a.doMatch();

    a.startOver();
    a.setRows(files, [{ original: files[0].path, matched: true, ...CONFIRMED,
                        new_path: '/media/out.mkv', metadata: { title: 'T' } }], [0]);

    assert.equal(a.el('btn-rename').title, '');
    assert.equal(a.el('btn-rename').disabled, false);
});

/* ─── Only the rows that changed are redrawn — CS-025 ────────────────────
 * Every change used to rebuild both panes: 2,000 rows torn down and laid
 * out again for one ticked box, or for a plan that came back identical. */

function reviewOf(count = 6) {
    const a = app({ patchable: true });
    const files = Array.from({ length: count }, (_, n) => ({
        path: `/media/f${n}.mkv`, filename: `f${n}.mkv`, size: 10 }));
    const matches = files.map((file, n) => ({
        original: file.path, matched: true, ...CONFIRMED, metadata: { title: `Film ${n}` },
        new_path: `/media/out/Film ${n}.mkv`, new_name: `Film ${n}.mkv`, preview: `Film ${n}.mkv` }));
    a.setRows(files, matches, files.map((_, n) => n));
    return { a, files, matches, left: a.el('left-list').watch(), right: a.el('right-list').watch() };
}

// A planner that answers with exactly what each row already says.
const samePlan = matches => req => req.url === '/api/plan' ? {
    template: req.body.template, conflicts: [],
    rows: req.body.rows.map(row => {
        const match = matches.find(m => m.original === row.original);
        return { original: row.original, new_path: match.new_path,
                 new_name: match.new_name, preview: match.preview };
    }) } : ordinary(req);

test('a plan that changes nothing rebuilds neither pane and replaces no row', async () => {
    const { a, matches, left, right } = reviewOf(40);
    a.route(samePlan(matches));

    await a.refreshPlan();

    assert.equal(left.rebuilds + right.rebuilds, 0);
    assert.deepEqual([left.replaced, right.replaced], [[], []]);
});

test('a plan that renames one row replaces that row and no other', async () => {
    const { a, matches, left, right } = reviewOf();
    a.route(req => {
        const plan = samePlan(matches)(req);
        if (req.url === '/api/plan') Object.assign(plan.rows[3], { new_name: 'Moved.mkv', preview: 'Moved.mkv' });
        return plan;
    });

    await a.refreshPlan();

    assert.equal(right.rebuilds, 0);
    assert.deepEqual(right.replaced, [3]);
    assert.match(right.children[3].html, /Moved\.mkv/);
    assert.deepEqual(left.replaced, []);
});

test('a one-row edit redraws that row and the counts, and nothing else', async () => {
    const { a, matches, left, right } = reviewOf();
    a.route(samePlan(matches));

    await a.R.commitInlineEdit(2, 'Named by hand');
    await flush();

    assert.equal(left.rebuilds + right.rebuilds, 0);
    assert.deepEqual(right.replaced, [2]);
    assert.match(right.children[2].html, /Named by hand\.mkv/);
    assert.match(right.children[2].html, /manual/);
    assert.deepEqual(left.replaced, []);
    assert.equal(a.el('right-count').textContent, 6);       // the summary is still kept
    assert.equal(a.state().matches[2].manual, true);
});

test('selecting through the toolbar redraws the rows whose tick changed', async () => {
    const { a, left } = reviewOf();
    const { files, matches } = a.state();
    a.setRows(files, matches, [0, 1, 2]);                   // three of six ticked
    left.watch();

    await a.el('bulk-matched').dispatch('click');           // tick every matched row

    assert.equal(left.rebuilds, 0);
    assert.deepEqual(left.replaced, [3, 4, 5]);
    assert.deepEqual(Array.from(a.state().selected), [0, 1, 2, 3, 4, 5]);   // the whole set is kept
});

test('a list of a different length is drawn whole, as it always was', async () => {
    const { a, left, right } = reviewOf();

    a.removeSingleFile(1);

    assert.ok(left.rebuilds >= 1 && right.rebuilds >= 1);
    assert.equal(left.children.length, 5);
    assert.doesNotMatch(left.innerHTML, /f1\.mkv/);
});

test('when most rows change the pane is rebuilt rather than patched row by row', async () => {
    const { a, matches, right } = reviewOf();
    a.route(req => {
        const plan = samePlan(matches)(req);
        if (req.url === '/api/plan') {
            plan.rows.forEach((row, n) => Object.assign(row, { new_name: `New ${n}.mkv`, preview: `New ${n}.mkv` }));
        }
        return plan;
    });

    await a.refreshPlan();

    assert.equal(right.rebuilds, 1);
    assert.deepEqual(right.replaced, []);
});

test('a name being typed survives a plan that redraws the rows around it', async () => {
    const { a, matches, right } = reviewOf();
    a.route(req => {
        const plan = samePlan(matches)(req);
        if (req.url === '/api/plan') {
            [0, 2].forEach(n => Object.assign(plan.rows[n], { new_name: `Planned ${n}.mkv`, preview: `Planned ${n}.mkv` }));
        }
        return plan;
    });

    a.R.startInlineEdit(2);
    await a.refreshPlan();

    assert.deepEqual(right.replaced, [0]);                   // row 2 holds the editor: left alone

    a.R.clearManual(2);                                      // any later render closes nothing by itself
    await a.R.commitInlineEdit(2, '');                       // an empty name cancels the edit
    assert.ok(right.replaced.includes(2));                   // and now the row is drawn again
});

test('a tick made by hand is kept, and the row is simply drawn again next time', async () => {
    const { a, left } = reviewOf();
    const box = a.el('left-list').checkboxes[4];
    left.watch();

    box.checked = false; await box.dispatch('change');
    const { files, matches } = a.state();
    a.setRows(files, matches, a.state().selected);          // any later render

    assert.deepEqual(Array.from(a.state().selected), [0, 1, 2, 3, 5]);
    assert.equal(left.rebuilds, 0);
    assert.deepEqual(left.replaced, [4]);
    assert.doesNotMatch(left.children[4].html, / checked /);
});

test('a patched pane reads exactly as one drawn from nothing', async () => {
    const patched = reviewOf(), fresh = app({ patchable: true });
    patched.a.route(req => {
        const plan = samePlan(patched.matches)(req);
        if (req.url === '/api/plan') {
            Object.assign(plan.rows[1], { new_name: 'Changed <b>.mkv', preview: 'Changed <b>.mkv' });
            plan.rows[4] = { original: plan.rows[4].original, error: 'This row cannot be planned.' };
        }
        return plan;
    });
    await patched.a.refreshPlan();
    assert.deepEqual(patched.right.replaced, [1, 4]);

    const { files, matches, selected } = patched.a.state();
    fresh.setRows(structuredClone(files), structuredClone(matches), Array.from(selected));

    assert.equal(patched.right.innerHTML, fresh.el('right-list').innerHTML);
    assert.equal(patched.left.innerHTML, fresh.el('left-list').innerHTML);
});

/* ─── Late answers still cannot overwrite what came after them ───────────
 * The checks that decide this compare the whole review, as they did before
 * rows were patched: what is drawn changed, what is trusted did not. */

test('a late plan cannot undo a name typed while it was on its way', async () => {
    const { a, matches } = reviewOf();
    let answer;
    a.route(req => req.url === '/api/plan'
        ? new Promise(resolve => { answer = () => resolve(samePlan(matches)(req)); })
        : ordinary(req));

    const planning = a.refreshPlan().catch(err => err);
    await flush();
    a.state().matches[1] = { ...a.state().matches[1], manual: true, new_name: 'Typed.mkv',
                             new_path: '/media/out/Typed.mkv', preview: 'Typed.mkv' };
    answer();
    const outcome = await planning;

    assert.match(String(outcome.message), /review changed/);
    assert.equal(a.state().matches[1].new_name, 'Typed.mkv');
});

test('a late match cannot restore a review that was cleared', async () => {
    const { a, files } = reviewOf(3);
    let answer;
    a.route(req => req.url === '/api/match'
        ? new Promise(resolve => { answer = () => resolve({ conflicts: [], results: files.map(
            file => ({ original: file.path, matched: true, ...CONFIRMED,
                       new_path: '/media/late.mkv', metadata: { title: 'Late' } })) }); })
        : ordinary(req));

    const matching = a.doMatch();
    await flush();
    a.startOver();
    answer();
    await matching;

    assert.deepEqual(Array.from(a.state().files), []);
    assert.deepEqual(Array.from(a.state().matches), []);
});

test('a late rename answer cannot bring back rows that were cleared', async () => {
    const { a, matches } = reviewOf(3);
    let answer;
    a.route(req => req.url === '/api/rename'
        ? new Promise(resolve => { answer = () => resolve(batch(req.body.operations.map(
            op => result(op.original, false, { error: 'disk full' })))); })
        : samePlan(matches)(req));

    const renaming = a.doRename();
    await flush();
    a.startOver();
    answer();
    await renaming;

    assert.deepEqual(Array.from(a.state().files), []);
    assert.equal(a.el('left-list').children.length, 0);
});

/* ─── Only the rows in view are mounted — CS-026 ─────────────────────────
 * Every row of a review was on the page: 10,000 of them took a second and a
 * half to build and lay out. A large review now mounts a window of rows
 * between two spacers — and everything that acts on the review still acts
 * on all of it. */

const ROW_PX = 34, VIEWPORT_ROWS = 30, BUFFER_ROWS = 16;
// What is in view, and the buffer above and below it.
const MOUNT_LIMIT = VIEWPORT_ROWS + 2 * BUFFER_ROWS;

function largeReview(count = 1000) {
    const made = reviewOf(count);
    return { ...made, panes: [made.left, made.right] };
}

test('a large review mounts a bounded window of rows in each pane, not every row', () => {
    const { left, right } = largeReview(1000);

    assert.ok(left.mounted().length <= MOUNT_LIMIT, `${left.mounted().length} rows mounted`);
    assert.deepEqual(left.mounted(), right.mounted());                  // the same rows, side by side
    assert.equal(left.mounted()[0], 0);
    const [before, after] = left.spacers();
    assert.equal(before + left.mounted().length * ROW_PX + after, 1000 * ROW_PX);   // as tall as the whole list
    assert.deepEqual(left.spacers(), right.spacers());
});

test('a small review mounts every row, as it always did', () => {
    const { left, right } = reviewOf(200);

    assert.equal(left.mounted().length, 200);
    assert.equal(right.mounted().length, 200);
    assert.deepEqual(left.spacers(), []);
});

test('scrolling to the last row and back mounts the rows that are there, in both panes', async () => {
    const { left, right } = largeReview(1000);

    await left.scrollTo(1000 * ROW_PX);
    assert.equal(left.mounted().at(-1), 999);
    assert.ok(!left.mounted().includes(0));
    assert.ok(left.mounted().length <= MOUNT_LIMIT);
    assert.deepEqual(right.mounted(), left.mounted());
    assert.equal(right.scrollTop, left.scrollTop);
    assert.equal(left.spacers()[1], 0);

    await right.scrollTo(0);                                           // dragged by the other pane
    assert.equal(left.mounted()[0], 0);
    assert.deepEqual(right.mounted(), left.mounted());
    assert.equal(left.scrollTop, 0);
});

test('a small scroll inside the buffer mounts nothing new', async () => {
    const { left } = largeReview(1000);
    left.watch();

    await left.scrollTo(3 * ROW_PX);

    assert.equal(left.rebuilds, 0);
});

test('a taller or shorter pane mounts more or fewer rows', async () => {
    const { a, left, right } = largeReview(1000);
    const before = left.mounted().length;

    left.clientHeight = 10 * ROW_PX;
    a.onViewportChange();
    const shorter = left.mounted().length;
    left.clientHeight = 60 * ROW_PX;
    a.onViewportChange();

    assert.ok(shorter < before && left.mounted().length > before);
    assert.equal(shorter, 10 + BUFFER_ROWS);                // at the top: nothing above to buffer
    assert.deepEqual(right.mounted(), left.mounted());
});

test('a filter windows what it leaves, and counts the rest out of the spacers', async () => {
    const { a, left, right } = largeReview(1000);

    a.filter('f9');                                         // f9, f9x, f9xx: 111 rows
    const shown = left.mounted();

    assert.ok(shown.length > 0 && shown.every(index => String(index).startsWith('9')));
    assert.deepEqual(right.mounted(), shown);
    assert.ok(shown.length <= MOUNT_LIMIT);
    const [before, after] = left.spacers();
    assert.equal(before + shown.length * ROW_PX + after, 111 * ROW_PX);   // only what the filter left
    assert.equal(a.state().files.length, 1000);             // nothing left the review

    a.filter('');
    assert.equal(left.mounted()[0], 0);
});

test('editing a row that is not on the page brings it there first', async () => {
    const { a, matches, right } = largeReview(1000);
    a.route(samePlan(matches));
    assert.ok(!right.mounted().includes(900));

    a.R.startInlineEdit(900);
    assert.ok(right.mounted().includes(900));

    await a.R.commitInlineEdit(900, 'Typed far down the list');
    await flush();
    assert.equal(a.state().matches[900].new_name, 'Typed far down the list.mkv');
    assert.match(right.querySelector('[data-idx="900"]').html, /Typed far down the list\.mkv/);
});

test('deleting a row keeps the window bounded and the panes side by side', async () => {
    const { a, left, right } = largeReview(1000);
    await left.scrollTo(500 * ROW_PX);

    a.removeSingleFile(500);

    assert.equal(a.state().files.length, 999);
    assert.ok(left.mounted().length <= MOUNT_LIMIT);
    assert.deepEqual(right.mounted(), left.mounted());
    assert.ok(left.mounted().includes(500));                // the row that took its place
    const [before, after] = left.spacers();
    assert.equal(before + left.mounted().length * ROW_PX + after, 999 * ROW_PX);
});

test('arrow keys walk past the edge of the window and the rows follow', async () => {
    const { a, left, right } = largeReview(1000);

    for (let step = 0; step < 120; step++) a.moveRowFocus(1);

    assert.equal(a.state().focused, 119);
    assert.ok(left.mounted().includes(119) && right.mounted().includes(119));
    assert.ok(left.scrollTop > 0 && left.scrollTop === right.scrollTop);
    assert.ok(!left.mounted().includes(0));
});

test('rename, plan and selection act on every row, mounted or not', async () => {
    const { a, files, matches, left } = largeReview(1000);
    a.route(samePlan(matches));
    assert.ok(left.mounted().length < 100);

    await a.refreshPlan();
    await a.doRename();

    const planned = a.requests.find(req => req.url === '/api/plan').body.rows;
    const renamedPaths = renamed(a);
    assert.equal(planned.length, 1000);
    assert.deepEqual(renamedPaths, files.map(file => file.path));       // all of them, in order
});

test('selecting through the toolbar reaches rows that are not on the page', async () => {
    const { a, left } = largeReview(1000);
    const { files, matches } = a.state();
    a.setRows(files, matches, []);

    await a.el('bulk-matched').dispatch('click');

    assert.equal(a.state().selected.length, 1000);
    assert.ok(left.mounted().length <= MOUNT_LIMIT);
    assert.match(left.querySelector('[data-idx="0"]').html, / checked /);
});

/* ── Declared handlers ─────────────────────────────────────────────────────
   Markup used to carry script in on<event> attributes, which kept
   'unsafe-inline' in the page's policy. It now names a method in
   data-on-<event>, and one listener on the document runs it. */

function declaring(attribute, value, { asChild = false } = {}) {
    const owner = {
        hasAttribute: name => name === attribute,
        getAttribute: name => (name === attribute ? value : null),
        closest: () => owner,
    };
    if (!asChild) return owner;
    return { hasAttribute: () => false, getAttribute: () => null, closest: () => owner };
}

test('a declared handler runs its method with whole numbers and words', async () => {
    const a = app(), seen = [];
    a.R.showContextMenu = (...received) => seen.push(received);
    let stopped = false;

    await a.document.dispatch('contextmenu', { type: 'contextmenu',
        target: declaring('data-on-contextmenu', 'showContextMenu event 7 left', { asChild: true }),
        stopPropagation() { stopped = true; },
    });

    assert.strictEqual(seen.length, 1);
    const [event, index, pane] = seen[0];
    assert.strictEqual(typeof event.stopPropagation, 'function');
    assert.deepStrictEqual([index, pane], [7, 'left']);
    assert.strictEqual(stopped, false);
});

test('"stop" keeps the event from the listeners beneath', async () => {
    const a = app(), seen = [];
    a.R.startInlineEdit = index => seen.push(index);
    let stopped = false;

    await a.document.dispatch('click', { type: 'click',
        target: declaring('data-on-click', 'stop startInlineEdit 3'),
        stopPropagation() { stopped = true; },
    });

    assert.deepStrictEqual(seen, [3]);
    assert.strictEqual(stopped, true);
});

test('entering a child of a row is not entering the row', async () => {
    const a = app(), seen = [];
    a.R.hoverRow = index => seen.push(index);

    await a.document.dispatch('mouseenter', { type: 'mouseenter',
        target: declaring('data-on-mouseenter', 'hoverRow 4', { asChild: true }) });
    await a.document.dispatch('mouseenter', { type: 'mouseenter', target: declaring('data-on-mouseenter', 'hoverRow 4') });

    assert.deepStrictEqual(seen, [4]);
});

test('a declared handler can only name one of the page\'s own methods', async () => {
    const a = app();

    for (const name of ['constructor', 'toString', 'noSuchMethod', '']) {
        await a.document.dispatch('dblclick', { type: 'dblclick', target: declaring('data-on-dblclick', name) });
    }
});

test('rows are drawn without script in their attributes', async () => {
    const a = app();
    a.setRows([{ path: '/media/a.mkv', filename: 'a.mkv', type: 'movie', size: 1 }],
              [{ path: '/media/a.mkv', new_name: 'A (2020).mkv', matched: true }], [0]);

    const drawn = a.el('left-list').innerHTML + a.el('right-list').innerHTML;

    assert.ok(drawn.includes('data-on-contextmenu="showContextMenu event 0 left"'));
    assert.strictEqual((drawn.match(/\son[a-z]+="/g) || []).length, 0);
});

test('Replace requires a fresh click after settings edits or occupant drift', async () => {
    const a = app();
    const { files, matches } = a.rows(['a'], [0]);
    let version = 'first';
    a.route(req => {
        if (req.url === '/api/rename') return batch([result(files[0].path, false)]);
        const response = plan(req);
        const row = req.body.rows[0];
        if (!row.replace_existing || row.replacement_review !== version) {
            response.conflicts.push({ type: 'file_exists', file: files[0].path,
                destination: matches[0].new_path, message: 'Occupied', existing: {},
                incoming: {}, replacement_review: version });
        }
        return response;
    });
    for (const [id, value] of [['dest-path', '/new'], ['template', '{y}'], ['action', 'copy']]) {
        await a.doRename();
        await a.R.conflictReplace(0);
        assert.equal(a.requests.at(-1).body.rows[0].replacement_review, version);
        const old = a.el(id).value;
        a.el(id).value = value;
        a.onPlanSettingsChanged();
        a.el(id).value = old;
        await a.doRename();
        assert.equal(a.count('/api/rename'), 0);
    }
    await a.R.conflictReplace(0);
    version = 'second';
    await a.doRename();
    await a.doRename();
    assert.equal(a.count('/api/rename'), 0);
    await a.R.conflictReplace(0);
    await a.doRename();
    assert.equal(a.requests.find(r => r.url === '/api/rename').body.operations[0].replacement_review, version);
    await a.doRename();
    assert.equal(a.count('/api/rename'), 1);
});

test('complete stages show a recovery path and leave the retry list', async () => {
    const a = app();
    a.rows(['movie'], [0]);
    const retained = '/media/.cinesort-partial-<movie>';
    a.route(req => req.url === '/api/plan' ? plan(req) : batch([
        result('/media/movie.mkv', false, { retained_path: retained,
            failure_phase: 'commit', error: 'Complete file at ' + retained }),
    ]));
    await a.doRename();
    assert.deepEqual(paths(a), []);
    assert.match(a.el('modal-body').innerHTML, /Copy recovery path/);
    assert.match(a.el('modal-body').innerHTML, /&lt;movie&gt;/);
});

test('unsupported conflicts offer neither individual nor bulk replacement', async () => {
    const a = app();
    const { files, matches } = a.rows(['movie'], [0]);
    a.route(req => ({ ...plan(req), conflicts: [{ type: 'file_exists',
        file: files[0].path, destination: matches[0].new_path, message: 'Symbolic link',
        incoming: { video_format: '2160p' }, existing: { video_format: '720p' },
        replacement_review: null }] }));
    await a.doRename();
    const dialog = a.el('modal-body').innerHTML;
    assert.match(dialog, /Symbolic link/);
    assert.doesNotMatch(dialog, /conflictReplace|prefer-quality|Replace moves/);
    await a.R.conflictReplace(0);
    assert.ok(!matches[0].replace_existing);
    assert.equal(a.count('/api/rename'), 0);
});

test('a pinned title conflict holds its video and subtitle through bulk selection', async () => {
    const a = app();
    const files = ['show.mkv', 'show.srt'].map(filename => ({ filename, path: '/media/' + filename }));
    a.setRows(files, [null, null], [0, 1]);
    const results = files.map((f, i) => ({ original: f.path, matched: true,
        new_path: '/out/' + f.filename, new_name: f.filename, metadata: { show: 'Show' },
        score: 1, pinned: true, decision: 'review', approved: true,
        reason_codes: i ? ['companion_held', 'title_position_conflict'] : ['title_position_conflict'],
        ...(i ? { is_subtitle: true, companion: files[0].path } : {}) }));
    a.route(req => req.url === '/api/match' ? { results } : ordinary(req));
    await a.doMatch();
    assert.deepEqual(Array.from(a.state().selected), []);
    assert.match(a.el('right-list').innerHTML, /episode title belongs to a different episode/);
    await a.el('bulk-high').dispatch('click');
    assert.equal(a.state().selected.length, 0);
    await a.el('bulk-matched').dispatch('click');
    await a.refreshPlan();
    assert.ok(a.requests.at(-1).body.rows.every(row => !row.selected));
    await a.doRename();
    assert.equal(a.count('/api/rename'), 0);
});

test('pins exempt score alone and imported manual names need a local decision', async () => {
    const a = app();
    suggested(a, [
        { name: 'clean', match: { ...CONFIRMED, pinned: true, score: 0.1 } },
        { name: 'unknown', match: { score: 1, pinned: true } },
        { name: 'mixed', match: { ...WEAK, pinned: true, reason_codes: ['below_floor', 'id_unresolved'] } },
        { name: 'typed', match: { score: 1, manual: true } },
        { name: 'import', match: { score: 1, manual: true, decision: 'review', reason_codes: ['imported_plan'] } },
        { name: 'contradiction', match: { ...CONFIRMED, pinned: true, reason_codes: ['id_conflict'] } },
    ]);
    a.route(ordinary);
    await a.el('bulk-matched').dispatch('click');
    await a.doRename();
    assert.deepEqual(renamed(a), ['/media/clean.mkv', '/media/typed.mkv']);
});

test('individual approval can resolve an approvable pinned hold', async () => {
    const a = app();
    suggested(a, [{ name: 'picked', match: { ...WEAK, pinned: true, reason_codes: ['id_unresolved'] } }]);
    a.route(ordinary);
    const cb = a.el('left-list').checkboxes[0];
    cb.checked = true;
    await cb.dispatch('change');
    assert.equal(a.state().matches[0].approved, true);
    await a.doRename();
    assert.deepEqual(renamed(a), ['/media/picked.mkv']);
});

test('delayed name follows a surviving source and never its old index', async () => {
    for (const idx of [0, 1]) {
        const reply = deferred();
        const a = app({ naming: () => reply.promise }); a.rows(['a', 'b'], []);
        const work = a.R.commitInlineEdit(idx, 'Edited');
        a.removeSingleFile(0);
        reply.resolve({ new_name: 'Edited.mkv', new_path: '/media/Edited.mkv' });
        await work;
        assert.equal(a.state().matches[0].new_name, idx ? 'Edited.mkv' : 'new-b.mkv');
        assert.equal(a.state().selected.includes(0), !!idx);
    }
});

test('delayed name loses to a newer submission even if it returns first', async () => {
    const replies = [deferred(), deferred()];
    const a = app({ naming: req => replies[Number(req.body.stem)].promise }); a.rows();
    const edits = [0, 1].map(i => a.R.commitInlineEdit(0, String(i)));
    for (const i of [0, 1]) {
        replies[i].resolve({ new_name: i + '.mkv', new_path: '/media/' + i + '.mkv' });
        await edits[i];
        assert.equal(a.state().matches[0].new_name, i ? '1.mkv' : 'new-a.mkv');
    }
});

test('delayed audio availability and consent never identify a replacement', async () => {
    for (const delayConsent of [false, true]) {
        const a = app(); a.rows(); const reply = deferred();
        a.route(req => req.body ? { results: [] } : delayConsent ? { available: true } : reply.promise);
        a.consent(delayConsent ? reply.promise : true);
        const work = a.R.identifyFromAudio(0); await flush();
        a.removeSingleFile(0);
        reply.resolve(delayConsent ? true : { available: true });
        await work;
        assert.equal(a.count('/api/music/identify'), 1);
    }
});

test('delayed import and resume respect dismissal and newer edits', async () => {
    for (const resume of [true, false]) for (const dismiss of [true, false]) {
        const a = app(); a.rows(); a.saved(); a.prompt({ source: '/media' });
        const reply = deferred(); a.route(() => reply.promise);
        const work = resume ? a.R.resumeReview(0) : a.applyImportedPlan('{}');
        await flush();
        assert.equal(a.count(resume ? "/api/sessions/old" : "/api/plan/import"), 1);
        if (dismiss) a.closeModal();
        else await a.R.commitInlineEdit(0, 'Current');
        reply.resolve({ files: [], matches: [] });
        await work;
        assert.equal(a.state().matches[0].new_name, dismiss ? 'new-a.mkv' : 'Current.mkv');
    }
});

test('delayed settings and browse roots cannot redraw a dismissed modal', async () => {
    for (const settings of [true, false]) {
        const a = app(); const reply = deferred(); a.route(() => reply.promise);
        const work = settings ? a.showSettings() : a.showBrowseDialog();
        a.closeModal(); a.el('modal-body').innerHTML = 'new dialog';
        reply.resolve(settings ? { refusal: {} } : { note: 'No folders' });
        await work;
        assert.equal(a.el('modal-body').innerHTML, 'new dialog');
        assert.ok(a.el('modal-overlay').classList.contains('hidden'));
    }
});

test('delayed remap cannot retain a deleted source', () => {
    const a = app(); a.rows(); a.moveRowFocus(1); a.keyboardRemap();
    assert.notEqual(a.remap(), null);
    a.removeSingleFile(0);
    assert.equal(a.remap(), null);
});

test('folder navigation ignores a late error from the previous path', async () => {
    const a = app(), old = deferred();
    a.route(req => req.url === '/api/browse-roots' ? { shortcuts: [] }
        : req.url.endsWith('slow') ? old.promise
        : { items: [], path: req.url.endsWith('latest') ? '/latest' : '/initial' });
    await a.showBrowseDialog('/initial');
    const navigate = async path => {
        a.el('browse-path-input').value = path;
        await a.el('browse-go').dispatch('click');
        await flush();
    };
    await navigate('/slow');
    await navigate('/latest');
    assert.match(a.el('modal-body').innerHTML, /latest/);
    old.reject(new Error('late folder error'));
    await flush();
    assert.match(a.el('modal-body').innerHTML, /latest/);
    assert.doesNotMatch(a.el('modal-body').innerHTML, /late folder error/);
});

test('settings badge refresh cannot reopen a dismissed dialog', async () => {
    const a = app();
    a.route(req => req.url === '/api/settings' ? { effective: {} } : new Promise(() => {}));
    await a.showSettings();
    await a.el('settings-save').dispatch('click');
    assert.equal(a.el('settings-save').textContent, 'Saved!');
    a.closeModal();
    for (const timer of [...a.timeouts.values()]) timer();
    assert.ok(a.el('modal-overlay').classList.contains('hidden'));
});

test('a fresh copy of the same path rejects an older name and mismatched plan', async () => {
    const reply = deferred(), a = app({ naming: () => reply.promise });
    a.rows();
    const work = a.R.commitInlineEdit(0, 'Old');
    const { matches } = a.rows();
    reply.resolve({ new_name: 'Old.mkv', new_path: '/media/Old.mkv' });
    await work;
    assert.equal(matches[0].new_name, 'new-a.mkv');
    matches[0].original = '/media/b.mkv';
    assert.equal(a.planRow(0), null);
});

test('a late audio lookup cannot paint over a replacement modal', async () => {
    const a = app(), reply = deferred(); a.rows(); a.consent(true);
    a.route(req => req.body ? reply.promise : { available: true });
    const work = a.R.identifyFromAudio(0); await flush();
    assert.equal(a.count('/api/music/identify'), 2);
    a.closeModal();
    a.el('modal-body').innerHTML = 'replacement';
    reply.reject(new Error('late failure'));
    await work;
    assert.equal(a.el('modal-body').innerHTML, 'replacement');
});

test('current resume and import still replace the review', async () => {
    for (const resume of [true, false]) {
        const a = app(); a.rows(); a.saved(); a.prompt({ source: '/media' });
        a.route(() => ({ files: [{ path: '/media/new.mkv', filename: 'new.mkv' }],
            matches: [null], selected: [], settings: {}, session: { name: 'new' } }));
        if (resume) await a.R.resumeReview(0);
        else await a.applyImportedPlan('{}');
        assert.equal(a.state().files[0].path, '/media/new.mkv');
    }
});

test('episode title correction targets the unchecked file and its caption', async () => {
    const a = app(), files = corrected(a, { subtitles: true });
    a.state().matches[1].title_evidence = { points_to: [2, 1] };
    a.route(correcting);
    await a.R.matchByEpisodeTitle(1); await flush();
    const sent = a.requests.find(r => r.url === '/api/match').body.files;
    assert.deepEqual(sent.map(f => f.path), [files[1].path, files[3].path]);
    assert.deepEqual(sent[0].correction, CHOICE);
    assert.equal(files[1].episode, 2);
});

test('episode shift isolates a namesake and rolls back on failure', async () => {
    for (const fail of [true, false]) {
        const a = app(), files = corrected(a);
        a.state().matches[0].metadata.show_id = '88';
        files[2].year = 2020;
        a.prompt({ offset: '2', season: '' });
        a.route(req => fail ? Promise.reject(new Error('offline')) : correcting(req));
        await a.R.shiftEpisodes(1); await flush();
        const sent = a.requests.find(r => r.url === '/api/match').body;
        assert.deepEqual(sent.files.map(f => f.path), [files[1].path]);
        assert.equal(String(sent.selected_show_id), '1396');
        assert.deepEqual(a.state().files.map(f => f.episode), [1, fail ? 2 : 4, 3]);
    }
});

function albums(a) {
    const files = ['A/CD1/1', 'A/CD2/2', 'B/1', 'B/2', 'A/extra'].map(n => ({
        path: '/music/' + n + '.flac', filename: n + '.flac', media_type: 'music',
        album: 'Hits', artist: n[0] }));
    a.setRows(files, files.map(() => null), [0, 1, 2, 3]);
    return files;
}
function editions(files) {
    return { results: files.slice(0, 4).map(f => ({ original: f.path, matched: true, ...CONFIRMED,
        new_path: f.path + '.old', metadata: { album: 'Hits', artist: f.artist } })),
        release_choices: [0, 2].map(i => ({ album: 'Hits', artist: files[i].artist,
            files: files.slice(i, i + 2).map(f => f.path), editions: [{ id: files[i].artist }, { id: 'alt' }] })) };
}
function releaseReply(req) {
    const { files, release_id: id } = req.body;
    return { release: { id, title: id, artist: id }, needs_review: 1,
        mapping: files.map((f, i) => ({ ...f, needs_review: i === 1 })),
        results: files.map(f => ({ original: f.path, matched: true, ...CONFIRMED,
            new_path: f.path + '.' + id, metadata: { artist: id, album: 'Hits' } })) };
}

test('release questions keep exact paths, disc membership and held ticks', async () => {
    const a = app(), files = albums(a);
    a.route(req => req.url === '/api/match' ? editions(files)
        : req.url === '/api/music/release/apply' ? releaseReply(req) : ordinary(req));
    await a.doMatch(); await flush();
    const other = structuredClone(a.state().matches.slice(2));
    await a.R.previewRelease(0);
    const preview = a.requests.find(r => r.url === '/api/music/release/apply');
    assert.deepEqual(preview.body.files.map(f => f.path), files.slice(0, 2).map(f => f.path));
    a.R.applyRelease(); await flush();
    assert.deepEqual(a.state().matches.slice(2), other);
    assert.equal(a.state().matches[0].new_path, files[0].path + '.A');
    assert.deepEqual([...a.state().selected], [0, 2, 3]);
    await a.R.previewRelease(0);
    assert.equal(a.requests.filter(r => r.url === '/api/music/release/apply')[1].body.release_id, 'B');
});

test('out of order release replies and intervening edits invalidate old previews', async () => {
    const a = app(), files = albums(a), late = deferred();
    a.route(req => req.url === '/api/match' ? editions(files)
        : req.url === '/api/music/release/apply'
            ? req.body.release_id === 'A' ? late.promise : releaseReply(req) : ordinary(req));
    await a.doMatch(); await flush();
    const first = a.R.previewRelease(0);
    await a.R.previewRelease(1);
    late.resolve(releaseReply(a.requests.find(r => r.url === '/api/music/release/apply')));
    await first;
    assert.match(a.el('release-results').innerHTML, /alt/);
    await a.R.commitInlineEdit(0, 'Keep');
    a.R.applyRelease();
    assert.equal(a.state().matches[0].new_name, 'Keep.flac');
});

test('manual release preview uses the server group and rejects foreign tracks', async () => {
    const a = app(), files = albums(a);
    a.route(req => {
        if (req.url === '/api/music/release/members') {
            assert.equal(req.body.path, files[0].path);
            return { files: files.slice(0, 2).map(f => f.path), artist: null, album: 'Hits' };
        }
        if (req.url === '/api/music/releases') {
            assert.equal(req.body.artist, null);
            return { results: [{ id: 'compilation' }] };
        }
        const data = releaseReply(req);
        assert.deepEqual(req.body.files.map(f => f.path), files.slice(0, 2).map(f => f.path));
        data.results[0].original = files[2].path;
        return data;
    });
    await a.R.chooseRelease(0);
    await a.R.previewRelease(0);
    assert.match(a.el('release-results').textContent, /does not cover/);
    a.R.applyRelease();
    assert.ok(a.state().matches.every(m => m === null));
});

test('acoustic picks require a matching recording before replacing a reviewed row', async () => {
    for (const outcome of ['missing', 'wrong', 'empty', 'timeout', 'changed', 'valid']) {
        const a = app(), reply = deferred(); a.rows(['a'], []);
        const before = structuredClone(a.state().matches[0]);
        const id = '12345678-aaaa-4000-8000-000000000000';
        a.route(req => req.url === '/api/music/identify' ? { results: [
            { candidates: [{ recording_id: id, title: 'Picked', artist: 'Band' }] }
        ] } : reply.promise);
        await a.R.runIdentify(0);
        const work = a.R.pickIdentified(0);
        if (outcome === 'changed') a.setRows(a.state().files, a.state().matches, [0]);
        if (outcome === 'timeout') reply.reject(new Error('timeout'));
        else reply.resolve({ results: [{ original: before.original, ...CONFIRMED,
            matched: outcome !== 'missing', new_path: '/music/selected.flac',
            metadata: { artist: 'Band', recording_id: outcome === 'wrong' ? 'other'
                : outcome === 'empty' ? null : id.toUpperCase() } }] });
        await work;
        const success = outcome === 'valid';
        assert.equal(/Named from AcoustID/.test(a.el('status-text').textContent), success, outcome);
        if (!success) assert.deepEqual(a.state().matches[0], before);
        assert.equal(a.state().selected.includes(0), success || outcome === 'changed');
    }
});

test('settings send only edits and preserve fractional and environment values', async () => {
    for (const interval of [2.5, 5]) {
        const a = app();
        const current = { low_confidence: .4, review_confidence: .6, watch_interval: interval,
            cache_ttl: 900, remember_matches: false, keep_in_tray: false, tmdb_language: 'en',
            tuning_managed_in_env: { review_confidence: true, watch_interval: true } };
        a.route(req => req.url === '/api/settings' ? current : new Promise(() => {}));
        await a.showSettings();
        const html = a.el('modal-body').innerHTML;
        assert.match(html, /min="2" max="86400" step="any"/);
        assert.ok(html.includes('value="' + interval + '"'));
        for (const [id, value] of Object.entries({ 'low-conf': .4, 'review-conf': .6,
            'watch-interval': interval, 'cache-ttl': 900, 'tmdb-lang': 'de' })) {
            a.el('set-' + id).value = String(value);
        }
        await a.el('settings-save').dispatch('click');
        assert.deepEqual(a.requests.find(r => r.url === '/api/settings' && r.body).body,
                         { tmdb_language: 'de' });
    }
});

test('bulk high respects the selected profile after a language save', async () => {
    const a = app();
    a.route(req => {
        if (req.url === '/api/profiles') return { profiles: [{ name: 'Strict', review_confidence: .9 }] };
        if (req.url === '/api/settings') return req.body ? { effective: { review_confidence: .6 } }
            : { review_confidence: .6, tmdb_language: 'en' };
        return new Promise(() => {});
    });
    await a.loadProfiles();
    a.el('profile-select').value = 'Strict';
    await a.el('profile-select').dispatch('change');
    const { matches } = a.rows(['first', 'second']);
    matches.forEach((m, i) => Object.assign(m, { manual: false, decision: 'confirmed', score: i ? .91 : .75 }));
    await a.showSettings();
    a.el('set-tmdb-lang').value = 'de';
    await a.el('settings-save').dispatch('click');
    assert.equal(a.el('settings-save').textContent, 'Saved!');
    a.closeModal();
    await a.el('bulk-high').dispatch('click');
    assert.deepEqual([...a.state().selected], [1]);
    a.el('profile-select').value = '';
    await a.el('profile-select').dispatch('change');
    await a.el('bulk-high').dispatch('click');
    assert.deepEqual([...a.state().selected], [0, 1]);
});

test('desktop applies the effective tray value and distinguishes a still-active key', async () => {
    const tray = [];
    const a = app({ electronAPI: { isElectron: true, setTray: value => tray.push(value) } });
    const remove = a.el('remove-tmdb');
    remove.dataset.removeKey = 'tmdb';
    a.el('modal-body').querySelectorAll = selector => selector === '.settings-remove' ? [remove] : [];
    const state = { tmdb_enabled: true, tmdb_key_set: true, keep_in_tray: false };
    a.route(req => req.url === '/api/settings'
        ? { ...state, effective: state, not_applied: { tray: 'environment' } }
        : new Promise(() => {}));
    await a.showSettings();
    a.el('set-keep-tray').checked = true;
    await a.el('settings-save').dispatch('click');
    assert.deepEqual(tray, [false]);
    a.consent(true);
    await remove.dispatch('click');
    assert.match(a.el('settings-msg').textContent, /environment still supplies/);
});

test('resumed pinned caption keeps its suffix request and skips stale rows', async () => {
    const a = app(); a.saved();
    const files = ['film.mkv', 'caption.en.srt', 'held.mkv'].map(filename =>
        ({ filename, path: '/media/' + filename, state: 'ok' }));
    const matches = files.map((f, i) => ({ original: f.path, matched: true, pinned: true,
        decision: 'confirmed', score: .35, metadata: { title: 'Film' }, stale: i === 2,
        new_path: '/media/new-' + f.filename, new_name: 'new-' + f.filename }));
    Object.assign(matches[1], { unique: true, companion: files[0].path, is_subtitle: true });
    a.route(req => req.url === '/api/sessions/old' ? {
        files, matches, selected: files.map(f => f.path), held: 1, settings: {} }
        : req.url === '/api/plan' ? plan(req) : batch(files.slice(0, 2).map(f => result(f.path, true))));
    await a.R.resumeReview(0);
    assert.deepEqual([...a.state().selected], [0, 1]);
    assert.equal(a.companionsOf(files[0])[0].path, files[1].path);
    assert.equal(a.planRow(1).unique, true);
    await a.doRename();
    const ops = a.requests.find(r => r.url === '/api/rename').body.operations;
    assert.equal(ops.length, 2);
    assert.equal(ops[1].is_subtitle, true);
    assert.ok(!ops[1].replace_existing);
});

test('blank portable destination clears old root and keeps imported proposal through refresh', async () => {
    const a = app(); a.el('dest-path').value = '/old';
    a.prompt({ source: '/new', destination: '' });
    const original = '/new/split.mkv', proposal = '/new/Film Part 2.mkv';
    a.route(req => req.url === '/api/plan/import' ? {
        files: [{ path: original, filename: 'split.mkv', part: 2 }],
        matches: [{ matched: true, original, imported_path: proposal, new_path: proposal,
            new_name: 'Film Part 2.mkv', metadata: { title: 'Film' }, decision: 'review',
            reason_codes: ['imported_plan'] }], settings: { template: '{n}' }
    } : plan(req));
    await a.applyImportedPlan('{}');
    assert.equal(a.el('dest-path').value, '');
    assert.equal(a.el('scan-path').value, '/new');
    await a.refreshPlan();
    assert.equal(a.state().matches[0].new_path, proposal);
    assert.equal(a.planRow(0).selected, false);
    a.onPlanSettingsChanged();
    assert.equal(a.planRow(0).path, null);
    assert.equal(a.count('/api/rename'), 0);
});

test('history labels fallback records with the serving catalogue ID', () => {
    const a = app();
    const entry = { datasource: 'tmdb', metadata: { show: 'Show', datasource: 'tvmaze',
        show_id: '169', imdbid: 'tt12345' } };
    assert.match(a.historySummary(entry), /tvmaze 169/);
    delete entry.metadata.show_id;
    assert.doesNotMatch(a.historySummary(entry), /tt12345/);
});

test('history replay confirms both paths and reports a failed operation', async () => {
    const a = app();
    const naming = { version: 2, base: '/B', template: '{n}' };
    let prompt;
    a.consent(message => { prompt = message; return true; });
    a.route(req => req.url === '/api/history/reapply'
        ? { original: '/A/Old.mkv', new_path: '/B/New.mkv', action: 'copy', naming }
        : { results: [{ success: false, error: 'disk full', retained_path: '/B/stage' }] });
    await a.reapplyHistoryEntry({ id: '1', naming: { base: '/A' } });
    assert.ok(prompt.includes('/A/Old.mkv') && prompt.includes('/B/New.mkv'));
    const body = a.requests.find(r => r.url === '/api/rename').body;
    assert.equal(body.action, 'copy');
    assert.deepEqual(body.operations[0].naming, naming);
    assert.match(a.el('status-text').textContent, /disk full.*stage/);
});

test('final planning replaces stale naming even when the path did not change', async () => {
    const a = app();
    const { matches } = a.rows(['clip'], [0]);
    const naming = { version: 2, base: '/B', bindings: { vf: '1080p' }, template: '{vf}' };
    matches[0].naming = { base: '/A' };
    a.route(req => {
        if (req.url === '/api/plan') {
            const response = plan(req);
            response.rows[0].naming = naming;
            return response;
        }
        return batch([result('/media/clip.mkv', true)]);
    });
    await a.doRename();
    const op = a.requests.find(r => r.url === '/api/rename').body.operations[0];
    assert.deepEqual(op.naming, naming);
    assert.equal(op.template, naming.template);
});

for (const kind of ['match', 'scan', 'duplicates']) {
    test(kind + ' queues an early stop and ignores another tab and failed polls', async () => {
        const a = app(), reply = deferred();
        a.rows(['one', 'two'], [0, 1]); a.consent(true);
        let requestId, polls = 0;
        a.route(req => {
            if (req.url.endsWith('/estimate')) return { candidate_files: 2, bytes_to_read: 10 };
            if (req.url.endsWith('-progress')) {
                if (++polls === 2) throw Error('offline');
                return { active: true, request_id: polls === 1 ? 'another' : requestId,
                    job_id: polls === 1 ? 'stranger' : 'mine', seen: 3, media: 1 };
            }
            if (req.url.includes('-cancel')) return { ok: true };
            if (req.url === '/api/plan') return plan(req);
            requestId = req.headers['X-CineSort-Request'];
            return reply.promise;
        });
        const work = kind === 'scan' ? a.scanPaths(['/media']) :
            kind === 'match' ? a.doMatch() : a.findIdenticalFiles();
        await flush();
        assert.ok(requestId);
        await a.el('status-cancel').dispatch('click');
        const tick = [...a.intervals.values()].at(-1);
        await tick(); await tick(); await tick();
        assert.deepEqual(a.requests.filter(r => r.url.includes('-cancel')).map(r => r.url),
            [`/api/${kind}-cancel?job_id=mine`]);
        reply.resolve({ cancelled: true, results: [], files: [] });
        await work;
        assert.equal(a.el('status-cancel').classList.contains('hidden'), true);
    });
}

test('a rejected single-row lookup drops a queued stop and stale admission', async () => {
    const a = app(), work = deferred(), poll = deferred();
    a.rows();
    a.route(req => {
        if (req.url === '/api/match-store/forget') return {};
        if (req.url === '/api/match-progress') return poll.promise;
        return work.promise;
    });
    const lookup = a.lookUpAgain(0);
    await flush();
    const requestId = a.requests.find(r => r.url === '/api/match').headers['X-CineSort-Request'];
    const stop = a.el('status-cancel').dispatch('click');
    work.resolve({ refusal: { status: 409, body: { detail: 'busy' } } });
    await lookup;
    poll.resolve({ request_id: requestId, job_id: 'late', active: true });
    await stop;
    assert.ok(!a.requests.some(r => r.url.includes('-cancel')));
    assert.equal(a.el('status-cancel').classList.contains('hidden'), true);
});

test('conflict comparison is per group, expires on rescan and reports unknown files', async () => {
    const a = app(); a.rows(['a', 'b'], [0, 1]);
    const files = paths(a).map(path => ({ path }));
    const conflict = { type: 'duplicate_destination', files: paths(a), message: 'Same target' };
    const html = () => a.el('modal-body').innerHTML;
    let button;
    a.el('modal-body').querySelectorAll = selector => {
        if (selector !== '.dup-check') return [];
        button = new Element();
        button.dataset.ci = html().match(/dup-check" data-ci="(\d+)"/)[1];
        return [button];
    };
    a.showConflictsDialog([conflict]);
    assert.match(html(), /dup-check.*data-ci="0".*Compare contents/);
    a.route(() => ({ groups: [{ files, digest: 'same' }], failures: [] }));
    await button.dispatch('click');
    assert.match(html(), /byte-identical/);
    a.route(() => ({ cancelled: true }));
    await button.dispatch('click');
    assert.doesNotMatch(html(), /byte-identical/);
    assert.deepEqual(paths(a), conflict.files);
    a.rows(['a', 'b'], [0, 1]);
    a.showConflictsDialog([conflict]);
    assert.doesNotMatch(html(), /byte-identical/);
    const incomplete = { groups: [], failures: [{ path: files[0].path, error: 'gone <x>' }] };
    a.route(() => incomplete);
    await button.dispatch('click');
    for (let i = 0; i < 2; i++) {
        assert.match(html(), /unknown/i);
        assert.match(html(), /gone &lt;x&gt;/);
        assert.doesNotMatch(html(), /different contents|No byte-identical/);
        a.showDuplicateGroups(incomplete);
    }
});

test('capacity follows selected rows and warns once for shared space', async () => {
    const a = app(); a.rows(['one', 'two'], [0, 1]);
    const summary = a.el('capacity-summary'), bar = a.el('capacity-bar');
    a.route(req => ({ ...plan(req), capacity: { action: 'copy', bytes_needed: 140,
        destinations: [{ fits: true }, { fits: true }], devices: [{ fits: false, free: 100 }] } }));
    await a.refreshPlan();
    assert.match(summary.textContent, /not enough/);
    const tick = a.el('left-list').checkboxes[0];
    tick.checked = false;
    await tick.dispatch('change');
    assert.ok(bar.classList.contains('hidden'));
    a.route(req => ({ ...plan(req), capacity: { action: 'copy', bytes_needed: 0,
        destinations: [{ fits: null }], unknown_files: 1 } }));
    for (const timer of [...a.timeouts.values()]) timer();
    await flush();
    assert.match(summary.textContent, /unknown/i);
    assert.doesNotMatch(summary.textContent, /writes nothing/i);
    assert.equal(a.requests.at(-1).body.rows.filter(r => r.selected).length, 1);
    a.startOver();
    assert.equal(summary.textContent, '');
    assert.ok(bar.classList.contains('hidden'));
});

test('a stale capacity reply cannot repopulate a cleared or empty review', async () => {
    const a = app(), reply = deferred();
    const { matches } = a.rows();
    const label = new Element();
    a.el('btn-rename').querySelector = () => label;
    matches[0].stale = true;
    matches[1].plan_error = 'invalid';
    a.updateFooter();
    assert.equal(label.textContent, 'Rename');
    a.route(() => reply.promise);
    const pending = a.refreshPlan();
    a.startOver();
    reply.resolve({ rows: [], conflicts: [], capacity: { destinations: [{ fits: false }] } });
    await assert.rejects(pending);
    await a.refreshPlan();
    assert.equal(a.el('capacity-summary').textContent, '');
    assert.ok(a.el('capacity-bar').classList.contains('hidden'));
});

test('incomplete inventory does not announce a clean library', async () => {
    const a = app();
    a.route(() => ({ root: '/media', complete: false, note: 'Incomplete inventory',
        summary: { files: 2, media: 1 }, observations: [], files: [] }));
    await a.takeInventory('/media');
    assert.match(a.el('modal-body').innerHTML, /Incomplete inventory/);
    assert.doesNotMatch(a.el('modal-body').innerHTML, /Nothing looks wrong/);
});

test('a fresh template matches clicking Film', async () => {
    const html = fs.readFileSync(path.join(__dirname, '../../app/static/index.html'), 'utf8');
    const film = new Element();
    film.textContent = 'Film';
    film.initial = html.match(/id="template"[^>]*value="([^"]+)"/)[1];
    film.dataset.template = html.match(/data-template="([^"]+)"[^>]*>Film<\/button>/)[1];
    const a = app({ film });
    const fresh = a.el('template').value;
    a.el('template').value = '{n}';
    await film.dispatch('click');
    assert.equal(a.el('template').value, fresh);
    assert.match(fresh, /\{partN\}$/);
});

test('removing TMDb keeps OMDb film guidance in this session', async () => {
    const a = app();
    const remove = a.el('remove-tmdb');
    remove.dataset.removeKey = 'tmdb';
    a.el('modal-body').querySelectorAll = selector => selector === '.settings-remove' ? [remove] : [];
    let enabled = true;
    a.route(req => {
        if (req.url !== '/api/settings') return new Promise(() => {});
        if (req.body?.clear_tmdb) enabled = false;
        const state = { tmdb_enabled: enabled, tmdb_key_set: enabled, omdb_enabled: true };
        return { ...state, effective: state };
    });
    await a.showSettings();
    assert.ok(a.el('key-banner').classList.contains('hidden'));
    a.consent(true);
    await remove.dispatch('click');
    assert.ok(!a.el('key-banner').classList.contains('hidden'));
    assert.match(a.el('key-message').textContent, /OMDb is available for films/);
});

test('the update card needs an affirmative current check', async () => {
    const a = app();
    const slot = a.el('update-card-slot');
    for (const [state, label] of [['failed', /failed/i], ['disabled', /disabled/i],
                                  ['unknown', /unknown/i], ['current', /Up to date/]]) {
        const reply = deferred();
        a.route(() => reply.promise);
        const checking = a.updCheckNow();
        assert.match(slot.innerHTML, /Checking/);
        reply.resolve({ version: '1', update: null, check_state: state });
        await checking;
        assert.match(slot.innerHTML, label);
        if (state !== 'current') assert.doesNotMatch(slot.innerHTML, /Up to date|once per day/);
    }
});

test('restart survives dismissal and a fresh renderer with checks offline', async () => {
    let announce, restarts = 0;
    const info = { mode: 'relaunch', latest: '2.0', running: '1.0' };
    const electronAPI = { isElectron: true, onUpdateRestartPending: cb => { announce = cb; },
        pendingRestart: async () => null, restartApp: async () => { restarts++; return { ok: true }; } };
    const a = app({ electronAPI });
    a.el("update-card-slot");
    announce(info);
    await a.el('restart-later').dispatch('click');
    a.renderUpdateCard();
    assert.match(a.el('update-card-slot').innerHTML, /Restart CineSort/);
    const b = app({ electronAPI: { ...electronAPI, pendingRestart: async () => info } });
    b.el("update-card-slot");
    await flush();
    b.route(() => { throw Error('offline'); });
    await b.updCheckNow();
    assert.match(b.el('update-card-slot').innerHTML, /2\.0/);
    assert.doesNotMatch(b.el('update-card-slot').innerHTML, /Up to date/);
    await b.el('btn-upd-restart').onclick({ target: b.el('btn-upd-restart') });
    assert.equal(restarts, 1);
});

test('desktop help clicks are separate from CSV and unavailable assets link to releases', async () => {
    const help = [], csv = [];
    const a = app({ electronAPI: { isElectron: true,
        openHelp: async key => { help.push(key); return true; },
        openExternal: url => csv.push(url), downloadUpdate: () => assert.fail('no package'),
        supportsUpdate: async () => false } });
    let assets = [];
    a.route(req => req.url.startsWith('/api/version')
        ? { version: '1', update: { latest: '2.0.0', assets, unverified_assets: 1 } } : req.url === "/api/tokens" ? [] : {});
    await a.showSettings();
    await flush();
    const slot = a.el('update-card-slot');
    assert.doesNotMatch(slot.innerHTML, /Download update/);
    assert.match(slot.innerHTML, /verifiable/);
    let prevented = 0;
    for (const key of ['tmdb', 'omdb', 'acoustid', 'releases']) {
        const markup = key === 'releases' ? slot.innerHTML : a.el('modal-body').innerHTML;
        const attr = markup.match(new RegExp('data-on-click="(openHelp event ' + key + ')"'))[1];
        await a.document.dispatch('click', { type: 'click', target: declaring('data-on-click', attr),
            preventDefault() { prevented++; } });
    }
    assert.deepEqual(help, ['tmdb', 'omdb', 'acoustid', 'releases']);
    assert.equal(prevented, 4);
    a.R.exportHistoryCsv();
    assert.deepEqual(csv, ['http://127.0.0.1:8888/api/history/export.csv']);
    assets = [{ name: 'other.rpm' }];
    await a.updCheckNow();
    assert.doesNotMatch(slot.innerHTML, /Download update/);
    assert.match(slot.innerHTML, /platform/);
});

test('browser release link retains native navigation', async () => {
    const a = app();
    a.el("update-card-slot");
    a.route(() => ({ version: '1', update: { latest: '2.0.0', assets: [] } }));
    await a.updCheckNow();
    assert.match(a.el('update-card-slot').innerHTML, /href="https:\/\/github.com\/aiulian25\/cinesort\/releases"/);
    await a.document.dispatch('click', { type: 'click', target: declaring('data-on-click', 'openHelp event releases'),
        preventDefault() { assert.fail('native browser navigation was prevented'); } });
});

test('episode choice keeps the exact scan version and rejects an expired apply', async () => {
    const a = app();
    const files = corrected(a);
    const file = files[1];
    file.file_version = '1:2:10:1730000000000000123:1730000000000000124';
    const choice = a.correctionFor({ file, datasource: 'tmdb', show_id: '1396', chosen: new Set(['2:1']) });
    a.route(req => req.url === '/api/match' ? { conflicts: [], results: [
        { ...matchedAs(file, 1, 2), correction_outdated: true, stale: true },
    ] } : ordinary(req));
    assert.equal(await a.correctEpisode(file, choice), false);
    assert.equal(a.requests.find(req => req.url === '/api/match').body.files[0].correction.version, file.file_version);
    assert.equal(file.correction, undefined);
    assert.equal(a.state().matches[1].stale, true);
});

test('buffered scroll reuses the filter and equal-size filter changes update both panes', async () => {
    const { a, files, left, right } = largeReview(1000);
    let reads = 0;
    Object.defineProperty(files[999], 'filename', { get() { reads++; return 'f999.mkv'; } });
    a.filter('f9');
    reads = 0;
    await left.scrollTo(ROW_PX);
    assert.equal(reads, 0);
    a.filter('f8');
    assert.equal(left.mounted()[0], 8);
    assert.deepEqual(left.mounted(), right.mounted());
    a.moveRowFocus(1);
    a.moveRowFocus(1);
    assert.equal(a.state().focused, 80);
});

test('a plan changing filter membership in place updates both panes', async () => {
    const { a, matches, left, right } = largeReview(300);
    a.filter('film 1');
    a.route(req => {
        const plan = samePlan(matches)(req);
        if (req.url === '/api/plan') plan.rows[1].new_name = 'Moved.mkv';
        return plan;
    });
    await a.refreshPlan();
    assert.equal(left.mounted()[0], 10);
    assert.deepEqual(left.mounted(), right.mounted());
});

test('the review harness leaves absent markup absent', () => {
    const a = app();
    a.rows();
    assert.equal(a.document.getElementById('gutter'), null);
    assert.equal(a.document.getElementById('missing-control'), null);
});
