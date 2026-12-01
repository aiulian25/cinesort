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
    focus() {}
    select() {}
    scrollIntoView() {}
    remove() {}
}

function app() {
    const elements = new Map(), intervals = new Map(), timeouts = new Map();
    const requests = [];
    let clockId = 0, handler = () => new Promise(() => {});
    const el = id => {
        if (!elements.has(id)) elements.set(id, new Element());
        return elements.get(id);
    };
    const document = Object.assign(new Element(), {
        body: new Element(), documentElement: new Element(),
        getElementById: el, querySelector: () => null,
        querySelectorAll: () => [], createElement: () => new Element(),
    });
    const sandbox = {
        document, console, URLSearchParams, structuredClone,
        location: { hash: '', search: '', pathname: '/' },
        history: { replaceState() {} }, navigator: {},
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        setTimeout: cb => { const id = ++clockId; timeouts.set(id, cb); return id; },
        clearTimeout: id => timeouts.delete(id),
        setInterval: cb => { const id = ++clockId; intervals.set(id, cb); return id; },
        clearInterval: id => intervals.delete(id), requestAnimationFrame: cb => cb(),
        addEventListener() {},
        fetch: async (url, options = {}) => {
            const req = { url, body: options.body ? JSON.parse(options.body) : null };
            requests.push(req);
            // Naming is infrastructure now, not a per-test endpoint: a manual
            // edit asks the backend where the name lands (FIX-021), and every
            // test here is about ordering rather than about naming rules.
            // Answered centrally so each test keeps routing only what it
            // exercises, with the shape app/main.py returns.
            const body = url === '/api/name' ? name(req) : await handler(req);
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
    vm.runInContext(fs.readFileSync(path.join(staticDir, 'escape.js'), 'utf8'), context);
    const source = fs.readFileSync(process.env.CINESORT_LIFECYCLE_SOURCE || path.join(staticDir, 'app.js'), 'utf8');
    const end = source.lastIndexOf('})();');
    // Expose closure state to fixtures; all handlers remain production code.
    vm.runInContext(source.slice(0, end) + `
        window.fixture = {
            doScan, scanPaths, handleDroppedPaths, doMatch, doRename,
            startOver, refreshPlan, remapRows, updateFooter, updateTemplatePreview,
            status, statusDone, removeSingleFile,
            pending(files) { window._pendingMatchFiles = files; },
            setRows(files, matches, selected) {
                scannedFiles = files; matchResults = matches;
                selectedSet = new Set(selected); renderLeft(); renderRight(); updateFooter();
            },
            state() { return { files: scannedFiles, matches: matchResults,
                selected: [...selectedSet], focused: focusedIdx }; },
        };
    ` + source.slice(end), context);
    el('action').value = 'move'; el('template').value = '{n}'; el('scan-path').value = '/media';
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
