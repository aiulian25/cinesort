/* Keyboard and screen-reader semantics, against the production IIFE.
 *
 * The overlays looked modal and were not: Tab walked out of them into the
 * page behind, where the Rename button is, and the document shortcuts still
 * acted on the rows underneath. Focus never came back on close. The status
 * line was not announced at all, and remapping a match was drag-and-drop with
 * no keyboard equivalent. The contrast block reads the real token file, so a
 * token edited back below the threshold fails here rather than in somebody's
 * eyes. */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
const STATIC_DIR = path.resolve(__dirname, '../../app/static');

class Element {
    constructor(tagName = 'DIV') {
        this.tagName = tagName;
        this.value = ''; this.textContent = ''; this._html = '';
        this.disabled = false; this.checked = false; this.dataset = {};
        this.style = {}; this.options = []; this.listeners = new Map();
        this.children = []; this.parent = null; this.attributes = {};
        this.focused = false;
        const classes = new Set(['hidden']);
        this._classes = classes;
        this.classList = {
            add: (...names) => names.forEach(n => classes.add(n)),
            remove: (...names) => names.forEach(n => classes.delete(n)),
            contains: name => classes.has(name),
            toggle: (name, on = !classes.has(name)) => on ? classes.add(name) : classes.delete(name),
        };
    }
    get innerHTML() { return this._html; }
    /* Only what these tests need from parsing: the focusable controls a
     * dialog body declares, in document order, with their ids. */
    set innerHTML(html) {
        this._html = html;
        this.children = [...html.matchAll(/<(button|input|select|textarea)\b([^>]*)>/g)]
            .map(([, tag, attrs]) => {
                const el = new Element(tag.toUpperCase());
                const id = attrs.match(/id="([^"]+)"/);
                if (id) { el.id = id[1]; this.ownerIds?.set(id[1], el); }
                const cls = attrs.match(/class="([^"]+)"/);
                if (cls) cls[1].split(/\s+/).forEach(name => el.classList.add(name));
                el.classList.remove('hidden');
                if (/\bdisabled\b/.test(attrs)) el.disabled = true;
                el.parent = this;
                el.ownerDocument = this.ownerDocument;   // focus() needs it
                el.ownerIds = this.ownerIds;
                return el;
            });
    }
    addEventListener(type, cb) {
        this.listeners.set(type, [...(this.listeners.get(type) || []), cb]);
    }
    removeEventListener(type, cb) {
        this.listeners.set(type, (this.listeners.get(type) || []).filter(fn => fn !== cb));
    }
    dispatch(type, props = {}) {
        return Promise.all((this.listeners.get(type) || []).map(cb => cb({
            target: this, preventDefault() {}, stopPropagation() {}, ...props,
        })));
    }
    setAttribute(name, value) { this.attributes[name] = value; }
    getAttribute(name) { return this.attributes[name] ?? null; }
    querySelector(selector) {
        if (selector.startsWith('.glass-panel')) return this.panel || null;
        return this.children.find(c => c.classList.contains(selector.replace(/^\./, ''))) || null;
    }
    querySelectorAll() { return this.children; }
    contains(el) { return el === this || this.children.includes(el); }
    closest() { return null; }
    append(...kids) { kids.forEach(kid => this.appendChild(kid)); }
    appendChild(kid) {
        kid.parent = this;
        kid.ownerDocument = kid.ownerDocument || this.ownerDocument;
        kid.ownerIds = kid.ownerIds || this.ownerIds;
        this.children.push(kid);
        return kid;
    }
    focus() { if (this.ownerDocument) this.ownerDocument.activeElement = this; }
    select() {}
    scrollIntoView() {}
    remove() {}
}

const markup = fs.readFileSync(path.join(__dirname, '../../app/static/index.html'), 'utf8');
const staticIds = new Set([...markup.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]));

function app() {
    const elements = new Map(), timeouts = new Map();
    const requests = [];
    let clockId = 0, handler = () => new Promise(() => {});
    const ids = new Map();
    const el = id => {
        if (!elements.has(id)) {
            const made = new Element();
            made.id = id;
            elements.set(id, made);
            ids.set(id, made);
        }
        return elements.get(id);
    };
    const document = Object.assign(new Element(), {
        body: new Element(), documentElement: new Element(),
        getElementById: id => ids.get(id) || (staticIds.has(id) ? el(id) : null),
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: tag => new Element(tag.toUpperCase()),
        activeElement: null,
    });
    const link = node => { node.ownerDocument = document; node.ownerIds = ids; return node; };
    link(document); link(document.body); link(document.documentElement);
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
            return { ok: status < 400, status, statusText: `status ${status}`, json: async () => body };
        },
    };
    sandbox.window = sandbox;
    // Every element the app reaches has to answer document/ids for focus().
    const makeElement = Element;
    const context = vm.createContext(sandbox);
    vm.runInContext(fs.readFileSync(path.join(STATIC_DIR, 'escape.js'), 'utf8'), context);
    const source = fs.readFileSync(path.join(STATIC_DIR, 'app.js'), 'utf8');
    const end = source.lastIndexOf('})();');
    vm.runInContext(source.slice(0, end) + `
        window.fixture = {
            openModal, closeModal, openDialog, closeDialog, dialogIsOpen,
            announce, status, statusDone, statusHide, confirmDialog,
            moveRowFocus, keyboardRemap, remapRows, focusRow,
            leftRowHtml, rightRowHtml, drawRows, renderWatchesCard,
            dialogs() { return openDialogs; },
            focusedRow() { return focusedIdx; },
            remapSource() { return remapSource; },
            setRows(files, matches, selected) {
                scannedFiles = files; matchResults = matches;
                selectedSet = new Set(selected); renderLeft(); renderRight(); updateFooter();
            },
            removedCount() { return scannedFiles.length; },
            matches() { return matchResults; },
        };
    ` + source.slice(end), context);
    // Patch up the elements the harness created lazily so focus() works.
    for (const node of ids.values()) link(node);
    const original = document.createElement;
    document.createElement = tag => link(original(tag));

    return { ...context.fixture, el, ids, document, timeouts, requests,
        route: fn => { handler = fn; },
        key(key, props = {}) {
            const event = { key, preventDefault() {}, stopPropagation() {}, target: document.body, ...props };
            return Promise.all((document.listeners.get('keydown') || []).map(cb => cb(event)));
        },
        async tick() {
            for (const [id, cb] of [...timeouts]) { timeouts.delete(id); cb(); }
            await flush();
        },
        rows(names = ['a', 'b', 'c']) {
            const files = names.map(n => ({ path: `/media/${n}.mkv`, filename: `${n}.mkv`, media_type: 'series', episode: 1 }));
            const matches = files.map((f, i) => ({ original: f.path, matched: true, score: 1,
                metadata: { title: `T${i}`, media_type: 'series' }, season: 1, episode: i + 1,
                new_path: `/media/new-${f.filename}`, new_name: `new-${f.filename}` }));
            context.fixture.setRows(files, matches, [0, 1, 2]);
            return { files, matches };
        },
    };
}

/* A dialog body the way the app writes one: two focusable controls. */
const DIALOG_BODY = `<button class="glass-btn" id="first">First</button>
                     <button class="glass-btn" id="second">Second</button>`;

function openedModal(a) {
    const overlay = a.el('modal-overlay');
    const panel = new Element();
    panel.ownerDocument = a.document;
    panel.ownerIds = a.ids;
    panel.innerHTML = DIALOG_BODY;
    panel.classList.remove('hidden');
    overlay.panel = panel;
    a.openModal();
    return { overlay, panel };
}

// ── modal semantics ──────────────────────────────────────────────────────

test('an opened dialog names itself and says it is modal', () => {
    const a = app();
    const { panel } = openedModal(a);

    assert.equal(panel.getAttribute('role'), 'dialog');
    assert.equal(panel.getAttribute('aria-modal'), 'true');
    assert.equal(panel.getAttribute('aria-labelledby'), 'modal-title');
});

test('opening moves focus into the dialog and closing gives it back', () => {
    const a = app();
    const opener = a.el('btn-history');
    opener.focus();
    assert.equal(a.document.activeElement, opener);

    const { panel } = openedModal(a);
    assert.equal(a.document.activeElement, panel.children[0]);

    a.closeModal();
    assert.equal(a.document.activeElement, opener);
    assert.equal(a.dialogIsOpen(), false);
});

test('re-rendering a dialog body does not steal the way back', () => {
    const a = app();
    const opener = a.el('btn-settings');
    opener.focus();
    const { overlay, panel } = openedModal(a);
    panel.children[1].focus();

    a.openModal();              // the browse dialog redraws itself this way

    assert.equal(a.dialogs().length, 1);
    a.closeModal();
    assert.equal(a.document.activeElement, opener, 'focus returned to the opener, not into the dialog');
    assert.equal(overlay.classList.contains('hidden'), true);
});

test('Tab cycles inside the dialog instead of reaching the page behind', async () => {
    const a = app();
    const { panel } = openedModal(a);
    const [first, second] = panel.children;

    second.focus();
    await a.key('Tab');
    assert.equal(a.document.activeElement, first, 'Tab wrapped from the last control to the first');

    await a.key('Tab', { shiftKey: true });
    assert.equal(a.document.activeElement, second, 'Shift+Tab wrapped backwards');
});

test('a dialog owns the keyboard: Delete and F2 do not reach the rows behind it', async () => {
    const a = app();
    a.rows();
    a.focusRow(0);
    openedModal(a);

    await a.key('Delete');
    await a.key('F2');

    assert.equal(a.removedCount(), 3, 'no row was removed while the dialog was open');
});

test('typing Delete in a text field does not remove the selected files', async () => {
    const a = app();
    a.rows();
    a.el('template').tagName = 'INPUT';
    a.el('template').focus();

    await a.key('Delete');

    assert.equal(a.removedCount(), 3);
});

// ── announcements ────────────────────────────────────────────────────────

test('a status message is announced once, not once per progress tick', () => {
    const a = app();
    const live = a.el('status-live');

    a.status('Scanning… 120 items · 30 media files');
    assert.match(live.textContent, /Scanning/);

    live.textContent = '';
    a.status('Scanning… 1,240 items · 312 media files');
    assert.equal(live.textContent, '', 'the same wording with new numbers is not re-announced');

    a.status('Matching 312 files…');
    assert.match(live.textContent, /Matching/, 'different wording is announced');
});

test('a repeated message is announced again after the status bar clears', () => {
    const a = app();
    const live = a.el('status-live');

    a.status('Scan complete');
    a.statusHide();
    assert.equal(live.textContent, '');

    a.status('Scan complete');
    assert.equal(live.textContent, 'Scan complete');
});

// ── keyboard remap ───────────────────────────────────────────────────────

test('arrows move the row focus with nothing focused to begin with', async () => {
    const a = app();
    a.rows();

    await a.key('ArrowDown');
    assert.equal(a.focusedRow(), 0);

    await a.key('ArrowDown');
    assert.equal(a.focusedRow(), 1);

    await a.key('ArrowUp');
    assert.equal(a.focusedRow(), 0);
});

test('M on two rows swaps their matches, like dragging one onto the other', async () => {
    const a = app();
    a.rows();
    a.route(req => (req.url === '/api/plan'
        ? { body: { template: '{n}', conflicts: [], rows: [] } }
        : { body: {} }));

    const before = a.matches().map(m => m.metadata.title);

    await a.key('ArrowDown');            // row 0
    await a.key('m');
    assert.equal(a.remapSource(), 0);

    await a.key('ArrowDown');            // row 1
    await a.key('m');
    await flush();

    const after = a.matches().map(m => m.metadata.title);
    assert.equal(a.remapSource(), null);
    assert.deepEqual([after[0], after[1]], [before[1], before[0]]);
});

test('Escape cancels a pending remap before it closes anything', async () => {
    const a = app();
    a.rows();

    await a.key('ArrowDown');
    await a.key('m');
    assert.equal(a.remapSource(), 0);

    await a.key('Escape');
    assert.equal(a.remapSource(), null);
});

// ── contrast, from the real token file ───────────────────────────────────

const MINIMUM_CONTRAST = 4.5;

const channel = value => {
    const c = value / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
};
const luminance = hex => {
    const [r, g, b] = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
};
const contrast = (fg, bg) => {
    const [hi, lo] = [luminance(fg), luminance(bg)].sort((x, y) => y - x);
    return (hi + 0.05) / (lo + 0.05);
};

function themes() {
    const css = fs.readFileSync(path.join(STATIC_DIR, 'tokens.css'), 'utf8');
    const [dark, light] = css.split(':root[data-theme="light"]');
    const read = block => Object.fromEntries(
        [...block.matchAll(/(--[\w-]+):\s*(#[0-9a-fA-F]{6})/g)].map(([, name, value]) => [name, value]));
    return { dark: read(dark), light: read(light) };
}

/* Each readable text token against every surface it is actually drawn on. */
const READABLE = [
    ['--txt', ['--surface-1', '--surface-2', '--canvas']],
    ['--txt2', ['--surface-1', '--surface-2', '--canvas']],
    ['--txt3', ['--surface-1', '--surface-2', '--surface-3', '--canvas']],
    ['--row-dim', ['--surface-1', '--surface-2', '--canvas']],
    ['--canvas', ['--red']],
    ['--green', ['--surface-1']],
    ['--amber', ['--surface-1']],
    ['--red', ['--surface-1']],
    ['--info', ['--surface-1']],
    ['--accent-text', ['--surface-1', '--surface-2', '--surface-3', '--canvas']],
    ['--on-accent', ['--accent', '--accent-hover', '--accent-active']],
];

for (const [name, theme] of Object.entries(themes())) {
    for (const [token, backgrounds] of READABLE) {
        test(`${name}: ${token} is readable on ${backgrounds.join(', ')}`, () => {
            for (const background of backgrounds) {
                const ratio = contrast(theme[token], theme[background]);
                assert.ok(ratio >= MINIMUM_CONTRAST,
                    `${token} ${theme[token]} on ${background} ${theme[background]} is ${ratio.toFixed(2)}:1`);
            }
        });
    }
}

test('an unchecked row stays readable rather than reading as disabled', () => {
    const { dark, light } = themes();
    for (const theme of [dark, light]) {
        const dim = contrast(theme['--row-dim'], theme['--surface-1']);
        const normal = contrast(theme['--txt'], theme['--surface-1']);
        assert.ok(dim >= MINIMUM_CONTRAST, `row-dim is ${dim.toFixed(2)}:1`);
        assert.ok(dim < normal, 'a dimmed row is still visibly dimmer than a selected one');
    }
});

/* ─── Rows that are redrawn one at a time — CS-025 ───────────────────────
 * A row replaced on its own is a new element. What a screen reader was told
 * about it, and where the keyboard was, have to survive that. */

function rowsFor(a) {
    const files = ['one', 'two', 'three'].map(name => ({ path: `/m/${name}.mkv`, filename: `${name}.mkv` }));
    const matches = files.map(file => ({ original: file.path, matched: true, score: 1,
        decision: 'confirmed', reason_codes: [], metadata: { title: 'T' },
        new_path: `/m/out/${file.filename}`, new_name: file.filename, preview: file.filename }));
    a.setRows(files, matches, [0, 2]);
    return { files, matches };
}

test('a redrawn row says the same things about itself as a row drawn with the rest', () => {
    const a = app();
    rowsFor(a);

    const selected = a.leftRowHtml(0), unselected = a.leftRowHtml(1);

    assert.match(selected, /role="option"/);
    assert.match(selected, /tabindex="-1"/);
    assert.match(selected, /aria-selected="true"/);
    assert.match(selected, /aria-label="one\.mkv"/);
    assert.match(selected, /aria-label="Select one\.mkv"/);       // its checkbox
    assert.match(unselected, /aria-selected="false"/);
    assert.match(a.rightRowHtml(0), /aria-label="High confidence"/);
});

test('the keyboard stays on a row that is replaced under it, and is not moved otherwise', () => {
    const a = app();
    const names = ['one', 'two', 'three', 'four', 'five', 'six'];
    a.setRows(names.map(name => ({ path: `/m/${name}.mkv`, filename: `${name}.mkv` })),
              names.map(() => null), []);
    const focused = [];
    const row = (index, hasFocus) => ({
        index, classList: { contains: name => name === 'row-item' },
        contains: () => hasFocus, set outerHTML(html) { this.html = html; },
        focus() { focused.push(this.index); } });
    const list = { children: names.map((_, index) => row(index, index === 1)) };
    // What the pane remembers having drawn: every row of a six-row list.
    const pane = { rows: names.map(() => 'as drawn'), key: 'all:6', indexes: names.map((_, index) => index) };
    const changed = new Set([1, 4]);

    a.drawRows(list, pane, index => (changed.has(index) ? `new ${index}` : 'as drawn'),
               () => {}, () => {});

    assert.deepEqual(list.children.map(child => child.html),
                     [undefined, 'new 1', undefined, undefined, 'new 4', undefined]);
    assert.deepEqual(focused, [1]);                          // the one that had it, and only that one
});

/* ─── A large review mounts only the rows in view — CS-026 ───────────────
 * With a window of rows on the page, the number of row elements says
 * nothing about the list. Each row says where it stands and how many there
 * are, and the keyboard can still walk the whole list. */

function largeList(a, count = 600) {
    const files = Array.from({ length: count }, (_, n) => ({ path: `/m/f${n}.mkv`, filename: `f${n}.mkv` }));
    a.setRows(files, files.map(() => null), []);
    return files;
}

const mountedIn = (a, id) => [...a.el(id).innerHTML.matchAll(/class="row-item[^"]*" data-idx="(\d+)"/g)]
    .map(found => Number(found[1]));

test('a mounted row tells a screen reader its position and the size of the whole list', () => {
    const a = app();
    largeList(a, 600);

    const first = a.leftRowHtml(0), far = a.leftRowHtml(41);

    assert.match(first, /aria-posinset="1" aria-setsize="600"/);
    assert.match(far, /aria-posinset="42" aria-setsize="600"/);
    assert.ok(mountedIn(a, 'left-list').length < 100);               // though far fewer are on the page
});

test('a small list says the same, with every row mounted', () => {
    const a = app();
    largeList(a, 5);

    assert.match(a.leftRowHtml(4), /aria-posinset="5" aria-setsize="5"/);
    assert.equal(mountedIn(a, 'left-list').length, 5);
});

test('the list keeps its role, name and multi-select state around a window of rows', () => {
    const html = fs.readFileSync(path.join(STATIC_DIR, 'index.html'), 'utf8');
    const a = app();
    largeList(a, 600);

    assert.match(html, /id="left-list" role="listbox" aria-multiselectable="true" aria-label="Original files"/);
    assert.match(a.el('left-list').innerHTML, /class="row-spacer"[^>]*aria-hidden="true"/);
});

test('arrow keys reach a row far outside the window, which is then on the page and focused', () => {
    const a = app();
    largeList(a, 600);
    assert.ok(!mountedIn(a, 'left-list').includes(150));

    for (let step = 0; step <= 150; step++) a.moveRowFocus(1);

    assert.equal(a.focusedRow(), 150);
    assert.ok(mountedIn(a, 'left-list').includes(150));
    assert.ok(mountedIn(a, 'right-list').includes(150) || a.el('right-list').innerHTML.includes('empty-right'));
    assert.ok(!mountedIn(a, 'left-list').includes(0));
    assert.ok(a.el('left-list').scrollTop > 0);
});

test('walking back up returns to the first row', () => {
    const a = app();
    largeList(a, 600);
    for (let step = 0; step <= 150; step++) a.moveRowFocus(1);

    for (let step = 0; step < 200; step++) a.moveRowFocus(-1);

    assert.equal(a.focusedRow(), 0);
    assert.equal(a.el('left-list').scrollTop, 0);
    assert.equal(mountedIn(a, 'left-list')[0], 0);
});

test('keyboard remap works between a row on the page and one that was scrolled away', async () => {
    const a = app();
    const files = largeList(a, 600);
    a.setRows(files, files.map((file, n) => ({ original: file.path, matched: true, score: 1,
        decision: 'confirmed', reason_codes: [], metadata: { title: `T${n}` },
        new_path: `/m/out/${n}.mkv`, new_name: `${n}.mkv`, preview: `${n}.mkv` })), []);
    a.route(req => ({ body: { rows: req.body.rows.map(row => ({ original: row.original,
        new_path: `/m/planned-${row.metadata.title}.mkv`, new_name: `planned-${row.metadata.title}.mkv`,
        preview: `planned-${row.metadata.title}.mkv` })), conflicts: [], template: '{n}' } }));

    a.moveRowFocus(1);                    // row 0
    a.keyboardRemap();                    // mark it
    for (let step = 0; step < 300; step++) a.moveRowFocus(1);    // row 300, far below
    a.keyboardRemap();                    // swap with the marked row
    await flush();

    assert.equal(a.matches()[0].metadata.title, 'T300');
    assert.equal(a.matches()[300].metadata.title, 'T0');
});

test('Enter and Space activate only the focused confirmation button over a modal', async () => {
    for (const key of ['Enter', ' ']) {
        for (const cancel of [true, false]) {
            const a = app();
            openedModal(a);
            const opener = a.document.activeElement;
            const overlay = a.el('confirm-overlay');
            overlay.ownerDocument = a.document;
            overlay.ownerIds = a.ids;
            const query = overlay.querySelector.bind(overlay);
            overlay.querySelector = selector => selector === '.confirm-msg' ? new Element() : query(selector);
            const answer = a.confirmDialog('Confirm?', { danger: true });
            if (cancel) await a.key('Tab');
            const target = a.document.activeElement;
            assert.equal(target.id, cancel ? 'confirm-cancel' : 'confirm-ok');
            let prevented = false;
            await a.key(key, { target, preventDefault() { prevented = true; } });
            // The browser dispatches click only if native activation was allowed.
            assert.equal(prevented, false);
            await target.dispatch('click');
            assert.equal(await answer, !cancel);
            assert.equal(a.document.activeElement, opener);
            assert.equal(a.dialogs().length, 1);
        }
    }
});

test('clearing every media type explains the problem without saving a wider rule', async () => {
    const a = app();
    a.route(req => ({ body: req.url === '/api/watches' ? { watches: [{ folder: '/media' }] } : {} }));
    a.el('watches-card-slot');  // normally supplied by the Settings dialog
    await a.renderWatchesCard();
    const walk = el => [el, ...el.children.flatMap(walk)];
    const controls = walk(a.el('watches-card-slot'));
    const boxes = controls.filter(el => el.dataset.mediaType);
    assert.equal(boxes.length, 3);
    boxes.forEach(el => { el.checked = false; });
    await controls.find(el => el.textContent === 'Save watches').dispatch('click');
    assert.ok(controls.some(el => /at least one media type/.test(el.textContent)));
    assert.ok(!a.requests.some(req => req.url === '/api/watches' && req.method === 'POST'));
});

test('keyboard actions stay on the selected file and Escape returns to its row', async () => {
    const a = app();
    a.rows();
    a.focusRow(1);
    const option = new Element();
    option.ownerDocument = a.document;
    option.scrollIntoView = () => {};
    a.el('left-list').querySelector = () => option;
    await a.key('F10', { shiftKey: true });
    const menu = a.document.body.children.find(el => el.className?.includes('context-menu'));
    assert.ok(menu);
    for (const act of ['episode', 'inspect', 'copy']) assert.match(menu.innerHTML, new RegExp('<button[^>]+data-act="' + act + '"'));
    assert.equal(a.document.activeElement, menu.children[0]);
    await a.key('ArrowDown');
    assert.equal(a.document.activeElement, menu.children[1]);
    await a.key("Delete");
    assert.equal(a.removedCount(), 3);
    await a.key("Tab", { shiftKey: true });
    assert.equal(a.document.activeElement, menu.children[0]);
    await a.key('Escape');
    assert.equal(a.document.activeElement, option);
    assert.equal(a.focusedRow(), 1);
    await a.key('ContextMenu');
    a.rows(['new', 'replacement']);
    const item = menu.children[0];
    item.dataset.act = 'remove';
    item.closest = () => item;
    await menu.dispatch('click', { target: item });
    assert.equal(a.removedCount(), 2);
});

test('music menu exposes release and inspection while keeping desktop reveal disabled', async () => {
    const a = app();
    a.setRows([{ path: '/track.mp3', filename: 'track.mp3', media_type: 'music' }], [], [0]);
    a.focusRow(0);
    await a.key('ContextMenu');
    const menu = a.document.body.children.find(el => el.className?.includes('context-menu'));
    for (const act of ['release', 'identify', 'inspect']) {
        assert.match(menu.innerHTML, new RegExp('<button[^>]+data-act="' + act + '"'));
    }
    assert.match(menu.innerHTML, /<button[^>]+disabled[^>]*>📁 Show in folder/);
});
