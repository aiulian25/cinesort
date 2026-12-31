/* Shared-preference hydration against the production IIFE.
 *
 * The options card is deliberately usable before the startup GET /api/prefs
 * answers, so every test here is about ORDERING: what the user did in the
 * meantime must win, and a save that lost a race must not drop the other
 * browser's work. Nothing is copied or stubbed out of app.js — the sandbox
 * only supplies a DOM, a clock and the two endpoints involved. */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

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
    querySelector() { return new Element(); }
    querySelectorAll() { return []; }
    closest() { return new Element(); }
    children = [];
    append(...items) { this.children.push(...items); }
    appendChild(item) { this.children.push(item); }
    async dispatch(type) {
        for (const cb of this.listeners.get(type) || []) await cb({ target: this });
    }
    setAttribute() {}
    getAttribute() { return null; }
    focus() {}
    select() {}
    scrollIntoView() {}
    remove() {}
}

/* `stored` seeds localStorage the way a returning browser would have it, so
 * restorePrefs() fills the card before the GET resolves — which is the state
 * the race actually happens in. */
function app({ stored = {}, presets = [], initial } = {}) {
    const elements = new Map(), timeouts = new Map();
    const requests = [];
    let clockId = 0, handler = initial || (() => new Promise(() => {}));
    const storage = new Map(Object.entries({
        'cinesort.prefs.v1': JSON.stringify(stored),
        'cinesort.customPresets': JSON.stringify(presets),
    }));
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
        localStorage: {
            getItem: key => (storage.has(key) ? storage.get(key) : null),
            setItem: (key, value) => storage.set(key, value),
            removeItem: key => storage.delete(key),
        },
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        setTimeout: cb => { const id = ++clockId; timeouts.set(id, cb); return id; },
        clearTimeout: id => timeouts.delete(id),
        setInterval: () => ++clockId, clearInterval() {},
        requestAnimationFrame: cb => cb(), addEventListener() {},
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
    const staticDir = path.resolve(__dirname, '../../app/static');
    vm.runInContext(fs.readFileSync(path.join(staticDir, 'escape.js'), 'utf8'), context);
    const source = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8');
    const end = source.lastIndexOf('})();');
    vm.runInContext(source.slice(0, end) + `
        window.fixture = {
            syncPrefsFromServer, pushSharedPrefs, applyTheme, saveCustomPresets, loadCustomPresets, sharedPrefsPayload,
            adoptEffectiveSettings, renderWatchesCard, needsReview, reviewRevision,
            profiles(list) { _profiles = list; renderProfileSelect(); },
            planned(row) {
                scannedFiles = [{ path: "/a.mkv", filename: "a.mkv" }];
                matchResults = [row];
                selectedSet = new Set([0]);
                const selected = planRow(0).selected;
                scannedFiles = []; matchResults = []; selectedSet.clear();
                return selected;
            },
            revision() { return sharedRevision; },
        };
    ` + source.slice(end), context);
    for (const value of ['tmdb', 'tvmaze', 'omdb', 'musicbrainz']) {
        el('datasource').options.push({ value });
    }
    for (const value of ['rename', 'move', 'copy', 'test']) {
        el('action').options.push({ value });
    }
    return { ...context.fixture, el, requests,
        route: fn => { handler = fn; },
        /* Fire every pending timeout: pushSharedPrefs debounces, so without
         * this nothing is ever sent. */
        async tick() {
            for (const [id, cb] of [...timeouts]) { timeouts.delete(id); cb(); }
            await flush();
        },
        sent: url => requests.filter(r => r.url === url && r.method === 'PUT').map(r => r.body),
    };
}

const SERVER = {
    revision: 7, datasource: 'omdb', action: 'copy', template: '{n} - {s00e00}',
    destination: '/library', subfolders: true, include_extras: false, write_sidecars: false,
    custom_presets: [{ label: 'Server', template: '{n}' }],
};

test('a template typed while the first GET is in flight survives the reply', async () => {
    const a = app({ stored: { template: '{n}', action: 'move' } });
    let answer;
    a.route(() => new Promise(resolve => { answer = resolve; }));
    const hydrating = a.syncPrefsFromServer();   // production does not await it either

    a.el('template').value = '{n} ({y})/{n}';    // the user types while it hangs
    answer({ body: SERVER });
    await hydrating;
    await flush();

    assert.equal(a.el('template').value, '{n} ({y})/{n}');
    assert.equal(a.el('action').value, 'copy');     // untouched field still hydrates
});

test('a cleared shared destination clears the field a stale browser restored', async () => {
    const a = app({ stored: { destPath: '/old/library' } });
    a.route(() => ({ body: { ...SERVER, destination: '' } }));
    await a.syncPrefsFromServer();
    await flush();

    assert.equal(a.el('dest-path').value, '');
});

test('a preset added while the first GET is in flight is not dropped by the reply', async () => {
    const a = app({ presets: [{ label: 'Mine', template: '{n}/{t}' }] });
    a.route(() => ({ body: SERVER }));
    await a.syncPrefsFromServer();
    await flush();

    assert.deepEqual([...a.loadCustomPresets()].map(p => p.label), ['Server', 'Mine']);
});

test('a save that lost the race is retried on top of the other browser\'s preset', async () => {
    const a = app({ presets: [{ label: 'Mine', template: '{n}/{t}' }] });
    a.route(req => (req.method === 'GET'
        ? { body: { ...SERVER, custom_presets: [] } }
        : { status: 409, body: { detail: { message: 'changed elsewhere', current: SERVER } } }));
    await a.syncPrefsFromServer();
    await a.tick();                 // the debounced PUT, refused as stale
    await a.tick();                 // the retry

    const retry = a.sent('/api/prefs').at(-1);
    assert.equal(retry.revision, SERVER.revision);
    assert.deepEqual(retry.custom_presets.map(p => p.label), ['Server', 'Mine']);
});

test('two browsers editing one preset name is surfaced, not silently decided', async () => {
    const a = app({ presets: [{ label: 'Server', template: '{mine}' }] });
    a.route(req => (req.method === 'GET'
        ? { body: { ...SERVER, custom_presets: [] } }
        : { status: 409, body: { detail: { message: 'changed elsewhere', current: SERVER } } }));
    await a.syncPrefsFromServer();
    await a.tick();
    await a.tick();

    assert.deepEqual([...a.loadCustomPresets()].map(p => `${p.label}=${p.template}`), ['Server={n}']);
    assert.match(a.el('status-text').textContent, /Server/);
});

test('the revision the server reports is the one the next save carries', async () => {
    const a = app();
    a.route(req => (req.method === 'GET' ? { body: SERVER } : { body: { ...SERVER, revision: 8 } }));
    await a.syncPrefsFromServer();
    assert.equal(a.revision(), SERVER.revision);

    a.el("template").value = "{year}";
    a.pushSharedPrefs();
    await a.tick();
    assert.equal(a.sent('/api/prefs').at(-1).revision, SERVER.revision);
    assert.equal(a.revision(), 8);
});

test('interactive profile floor survives settings and stays separate from watches', async () => {
    let startup;
    const a = app({ initial: req => new Promise(resolve => {
        if (req.url === '/api/settings') startup = resolve;
    }) });
    const select = a.el('profile-select');
    const strict = { name: 'Strict', review_confidence: .9, effective_review_confidence: .9 };
    const row = { matched: true, decision: 'confirmed', score: .75 };
    a.profiles([strict]);
    select.value = strict.name;
    await select.dispatch('change');
    assert.equal(a.planned(row), false);
    assert.equal(a.planned({ ...row, approved: true }), true);
    a.adoptEffectiveSettings({ review_confidence: .6 });
    assert.equal(a.planned(row), false);
    a.route(() => ({ body: { watches: [{ folder: '/media' }] } }));
    await a.renderWatchesCard();
    const collect = el => [el, ...(el.children || []).flatMap(collect)];
    const card = collect(a.el('watches-card-slot'));
    assert.ok(card.some(el => /app-wide floor of 60%/.test(el.textContent)));
    assert.ok(card.some(el => /app-wide floor of 60%/.test(el.title)));
    const revision = a.reviewRevision();
    a.adoptEffectiveSettings({ review_confidence: .95 });
    startup({ body: { review_confidence: .6 } });
    await flush();
    assert.notEqual(a.reviewRevision(), revision);
    assert.equal(a.planned({ ...row, score: .92 }), false);
    a.adoptEffectiveSettings({ review_confidence: .6 });
    select.value = '';
    await select.dispatch('change');
    assert.equal(a.planned(row), true);
    select.value = strict.name;
    await select.dispatch('change');
    a.profiles([{ ...strict, review_confidence: .5 }]);
    assert.equal(a.planned(row), true);
    a.profiles([strict]);
    assert.equal(a.planned(row), false);
    a.profiles([]);
    assert.equal(a.planned(row), true);
});

test('unsafe shared file reports a refused sync without conflict retries', async () => {
    const a = app();
    a.route(() => ({ body: SERVER }));
    await a.syncPrefsFromServer();
    a.route(() => ({ status: 400, body: { detail: 'Restore prefs.json before saving.' } }));
    a.el('template').value = '{n}/{t}';
    a.pushSharedPrefs();
    await a.tick();
    await a.tick();
    assert.equal(a.sent('/api/prefs').length, 1);
    assert.match(a.el('status-text').textContent, /not synced.*Restore prefs.json/);
    assert.equal(a.el('template').value, '{n}/{t}');
});

test('startup waits for revision and coalesces only user edits across debounce', async () => {
    let read;
    const a = app({ initial: req => new Promise(resolve => {
        if (req.url === '/api/prefs' && req.method === 'GET') read = resolve;
    }) });
    await a.tick();
    assert.equal(a.sent('/api/prefs').length, 0);
    a.applyTheme('light');
    a.saveCustomPresets([{ label: 'Mine', template: '{y}' }]);
    a.el('action').value = 'move';
    await a.el('action').dispatch('change');
    await a.tick();
    assert.equal(a.sent('/api/prefs').length, 0);
    a.route(() => ({ body: { revision: 8 } }));
    read({ body: SERVER });
    await flush();
    await a.tick();
    assert.deepEqual(a.sent('/api/prefs'), [{ revision: 7, action: 'move',
        custom_presets: [...SERVER.custom_presets, { label: 'Mine', template: '{y}' }] }]);
    a.applyTheme('dark');
    await a.tick();
    assert.equal(a.sent('/api/prefs').length, 1);
});

test('deleting one preset through a conflict keeps an unrelated addition', async () => {
    const a = app();
    a.route(() => ({ body: SERVER }));
    await a.syncPrefsFromServer();
    a.saveCustomPresets([]);
    a.el('action').value = 'move';
    await a.el('action').dispatch('change');
    const other = { label: 'Other', template: '{t}' };
    a.route(() => ({ status: 409, body: { detail: { current: {
        ...SERVER, revision: 8, custom_presets: [...SERVER.custom_presets, other] } } } }));
    await a.tick();
    await a.tick();
    assert.deepEqual(a.sent('/api/prefs')[1], { revision: 8, custom_presets: [other], action: 'move' });
});

test('edits during a save wait for its revision and send only newer fields', async () => {
    const a = app();
    a.route(() => ({ body: SERVER }));
    await a.syncPrefsFromServer();
    let reply;
    a.route(() => new Promise(resolve => { reply = resolve; }));
    a.el('template').value = '{y}';
    a.pushSharedPrefs();
    await a.tick();
    a.el('template').value = '{t}';
    a.pushSharedPrefs();
    await a.tick();
    assert.deepEqual(a.sent('/api/prefs'), [{ revision: 7, template: '{y}' }]);
    reply({ body: { revision: 8 } });
    await flush();
    await a.tick();
    assert.deepEqual(a.sent('/api/prefs')[1], { revision: 8, template: '{t}' });
});

test('unreadable initial preferences stay local until a successful read', async () => {
    const a = app({ initial: req => req.url === '/api/prefs' ? { body: {} } : new Promise(() => {}) });
    await flush();
    assert.match(a.el('status-text').textContent, /prefs.json/);
    a.el('template').value = '{t}';
    a.pushSharedPrefs();
    await a.tick();
    assert.equal(a.sent('/api/prefs').length, 0);
    a.route(() => ({ body: SERVER }));
    a.el('action').value = 'move';
    a.pushSharedPrefs();
    await flush();
    await a.tick();
    assert.deepEqual(a.sent('/api/prefs'), [{ revision: 7, template: '{t}', action: 'move' }]);
});
