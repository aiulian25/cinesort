#!/usr/bin/env node
/* Measure the real page with a large review, in a headless browser.
 *
 *     node tests/benchmarks/browser.js [--width 1500] [--capacity] [--rows 2000] [--repeat 5] [--out report.json]
 *
 * Serves the application's own index.html, style sheets and app.js from this
 * checkout on a loopback port, answers its API calls with canned JSON, and
 * opens it in headless Chrome at 1500 x 940 with a profile created for the
 * run and deleted after it. The page generates `--rows` matched rows and
 * times, separately:
 *
 *   ready           navigation start to the app's scripts having run
 *   script          rendering both panes including app measurements
 *   layout          forcing the remaining layout after rendering
 *   right_pane      re-rendering the right pane, unchanged, with its layout
 *   one_row_edit    re-rendering after one row's name changed, with its layout
 *   snapshots       four review-revision snapshots
 *   plan_unchanged  identical planned fields
 *   plan_changed    plan restores the one edited row
 *   scroll_to_end   scrolling to the last row, with the rows mounted there
 *   scroll_to_start and back to the first
 *
 * It also reports how many rows each pane holds at either end, and whether
 * every left row has its right row beside it.
 *
 * One warmup, then --repeat measured runs (five at least); medians are
 * reported, and a p95 only from twenty observations up.
 *
 * Needs a Chrome or Chromium already on this machine (CHROME=/path to choose
 * one). It downloads nothing, is not part of `npm test`, and exits 2 with a
 * message when there is no browser to use. Timings describe this machine.
 */
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { execFileSync, spawn } = require('node:child_process');

const REPOSITORY = path.resolve(__dirname, '../..');
const STATIC_DIR = path.join(REPOSITORY, 'app', 'static');
const BASELINE = JSON.parse(fs.readFileSync(path.join(__dirname, 'baseline.json'), 'utf8'));
const VIEWPORT = { width: Number(option('width', 1500)), height: 940 };
const MIN_REPETITIONS = 5;
const MIN_OBSERVATIONS_FOR_P95 = 20;
const TIMEOUT_MS = 180000;
const NO_BROWSER_EXIT = 2;
const BROWSER_NAMES = ['google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser'];
const CONTENT_TYPES = { '.css': 'text/css', '.js': 'text/javascript', '.png': 'image/png',
                        '.html': 'text/html' };

function option(name, fallback) {
    const index = process.argv.indexOf(`--${name}`);
    return index > 0 ? process.argv[index + 1] : fallback;
}

// Retry the whole directory with a single deadline. Recursive per-file
// retries can multiply the shutdown delay when helpers are still writing.
async function removeProfile(profile) {
    for (let attempt = 0; ; attempt++) {
        try {
            fs.rmSync(profile, { recursive: true, force: true });
            return;
        } catch (err) {
            if (attempt >= 20) throw err;
            await new Promise(resolve => setTimeout(resolve, 100));
        }
    }
}

function findBrowser() {
    const candidates = process.env.CHROME ? [process.env.CHROME] : BROWSER_NAMES;
    for (const candidate of candidates) {
        try {
            return { command: candidate,
                     version: execFileSync(candidate, ['--version'], { encoding: 'utf8', timeout: 5000, killSignal: 'SIGKILL' }).trim() };
        } catch { /* not this one */ }
    }
    return null;
}

/* The production script with its closure opened just enough to drive it —
   the same seam tests/frontend/lifecycle.test.js uses. Nothing is replaced. */
function instrumentedApp() {
    const source = fs.readFileSync(path.join(STATIC_DIR, 'app.js'), 'utf8');
    const end = source.lastIndexOf('})();');
    return source.slice(0, end) + `
        window.fixture = {
            renderRight, refreshPlan, reviewRevision,
            // An empty review, so the next setRows is a first render and
            // not a comparison with the one before it.
            clear() { clearCapacity(); selectedSet.clear(); scannedFiles = []; matchResults = []; renderLeft(); renderRight(); },
            drawn() { return { ...drawStats }; },
            setRows(files, matches, selected) {
                scannedFiles = files; matchResults = matches;
                selectedSet = new Set(selected); renderLeft(); renderRight(); updateFooter();
            },
        };
    ` + source.slice(end);
}

function planned(original, i) {
    const season = 1 + Math.floor(i / 20), episode = 1 + i % 20;
    const code = `S${String(season).padStart(2, '0')}E${String(episode).padStart(2, '0')}`;
    const new_name = `Orbit - ${code}.mkv`;
    const preview = `Orbit/Season ${season}/${new_name}`;
    return { original, new_name, preview, new_path: `/library/${preview}` };
}

/* Runs in the page. */
function measureInPage(rows, repetitions) {
    const elapsed = action => { const started = performance.now(); action(); return performance.now() - started; };
    const forceLayout = () => document.body.offsetHeight;
    const initialFiles = [], initialMatches = [], selected = [];
    for (let i = 0; i < rows; i++) {
        const season = 1 + Math.floor(i / 20), episode = 1 + i % 20;
        const code = `S${String(season).padStart(2, '0')}E${String(episode).padStart(2, '0')}`;
        const original = `/media/tv/Orbit.${code}.mkv`;
        initialFiles.push({ path: original, filename: `Orbit.${code}.mkv`, size: 1048576,
                     media_type: 'series', clean_name: 'Orbit', season, episode });
        initialMatches.push({ ...planned(original, i), filename: initialFiles[i].filename, matched: true, score: 1,
                       decision: 'confirmed', reason_codes: [],
                       metadata: { show: 'Orbit', season, episode, title: `Part ${i}`, datasource: 'tmdb' } });
        selected.push(i);
    }
    const samples = [];
    let drawn = null, atEnd = null, atStart = null;
    const left = document.getElementById('left-list'), right = document.getElementById('right-list');
    const mounted = pane => [...pane.querySelectorAll('.row-item')];
    /* What is on the page right now: how many rows each pane holds, which
       ones, and whether each left row has its right row beside it. */
    const paneState = () => {
        const leftRows = mounted(left), rightRows = mounted(right);
        // Both data-idx values refer to the same source in this fixture.
        const partners = new Map(rightRows.map(row => [row.dataset.idx, row]));
        const beside = leftRows.length === rightRows.length && leftRows.every(row => {
            const partner = partners.get(row.dataset.idx);
            if (!partner) return false;
            const a = row.getBoundingClientRect(), b = partner.getBoundingClientRect();
            return Math.abs(a.top - b.top) <= 1 && Math.abs(a.bottom - b.bottom) <= 1;
        });
        const lastVisible = [left, right].every(pane => {
            const last = pane.querySelector(`.row-item[data-idx="${rows - 1}"]`);
            return last && last.getBoundingClientRect().bottom <= pane.getBoundingClientRect().bottom + 1
                && last.getBoundingClientRect().top >= pane.getBoundingClientRect().top - 1;
        });
        return { mounted_left: leftRows.length, mounted_right: rightRows.length, aligned: beside, last_visible: lastVisible,
                 header_height: document.querySelector(".pane-right .pane-header").offsetHeight,
                 capacity: document.getElementById("capacity-bar").offsetHeight > 0,
                 first_row: Number(leftRows[0].dataset.idx),
                 last_row: Number(leftRows[leftRows.length - 1].dataset.idx),
                 pane_offset: right.getBoundingClientRect().top - left.getBoundingClientRect().top,
                 scroll_height: left.scrollHeight, pane_height: left.clientHeight,
                 row_height: leftRows[0].offsetHeight };
    };
    const ready = performance.now();
    return (async () => {
        await document.fonts.ready;
        for (let run = 0; run <= repetitions; run++) {
            const sample = {};
            const files = structuredClone(initialFiles), matches = structuredClone(initialMatches);
            window.fixture.clear();
            sample.script = elapsed(() => window.fixture.setRows(files, matches, selected));
            sample.layout = elapsed(forceLayout);
            let before = window.fixture.drawn();
            drawn = {};
            const check = (stage, expected) => {
                const after = window.fixture.drawn();
                const delta = { rebuilds: after.full - before.full, rows_replaced: after.rows - before.rows };
                if (delta.rebuilds || delta.rows_replaced !== expected) {
                    throw new Error(`${stage} run ${run}: unexpected draws ${JSON.stringify(delta)}`);
                }
                drawn[stage] = delta;
                before = after;
            };
            sample.right_pane = elapsed(() => { window.fixture.renderRight(); forceLayout(); });
            check('right_pane', 0);
            sample.snapshots = elapsed(() => { for (let n = 0; n < 4; n++) window.fixture.reviewRevision(); });
            const refresh = async (stage, expected) => {
                const started = performance.now();
                await window.fixture.refreshPlan();
                forceLayout();
                sample[stage] = performance.now() - started;
                check(stage, expected);
            };
            await refresh('plan_unchanged', 0);
            sample.one_row_edit = elapsed(() => {
                matches[7].preview = matches[7].new_name = 'Orbit - edited.mkv';
                window.fixture.renderRight();
                forceLayout();
            });
            check('one_row_edit', 1);
            await refresh('plan_changed', 1);
            // To the last row and back, as a scrollbar drag would: the app's
            // own scroll handler mounts the rows for where the pane now is.
            const scrollTo = top => { left.scrollTop = top; left.dispatchEvent(new Event('scroll')); forceLayout(); };
            sample.scroll_to_end = elapsed(() => scrollTo(left.scrollHeight));
            atEnd = paneState();
            sample.scroll_to_start = elapsed(() => scrollTo(0));
            atStart = paneState();
            if (run > 0) samples.push(sample);          // the first run is the warmup
        }
        return { ready, samples, drawn, at_end: atEnd, at_start: atStart, user_agent: navigator.userAgent,
                 viewport: [window.innerWidth, window.innerHeight],
                 mounted_rows: document.querySelectorAll('#right-list .row-item').length };
    })();
}

function plan(body) {
    const capacity = process.argv.includes('--capacity') ? {
        action: body.action, bytes_needed: 1000, destinations: [{ free: 2000, fits: true }],
    } : null;
    return { template: body.template, conflicts: [], action: body.action, capacity, rows: body.rows.map(
        (row, i) => ({ ...planned(row.original, i), error: null })) };
}

function serve(rows, repetitions, onResult) {
    const page = fs.readFileSync(path.join(STATIC_DIR, 'index.html'), 'utf8')
        .replace('</body>', '<script src="/bench.js"></script></body>');
    const bench = `${planned}
        (${measureInPage})(${rows}, ${repetitions}).catch(err => ({ error: err.message })).then(result =>
        fetch('/result', { method: 'POST', body: JSON.stringify(result) }));`;
    const app = instrumentedApp();
    return http.createServer((request, response) => {
        const send = (type, body) => { response.writeHead(200, { 'Content-Type': type }); response.end(body); };
        let received = '';
        request.on('data', chunk => { received += chunk; });
        request.on('end', () => {
            const url = request.url.split('?')[0];
            if (url === '/') return send('text/html', page);
            if (url === '/bench.js') return send('text/javascript', bench);
            if (url === '/static/app.js') return send('text/javascript', app);
            if (url === '/result') { send('application/json', '{}'); return onResult(JSON.parse(received)); }
            if (url === '/api/plan') return send('application/json', JSON.stringify(plan(JSON.parse(received))));
            if (url === '/api/prefs') return send('application/json', '{"revision":0}');
            if (url.startsWith('/api/')) return send('application/json', '{}');
            const file = url === '/CineSort.png' ? path.join(REPOSITORY, 'app', 'CineSort.png')
                : path.join(STATIC_DIR, path.normalize(url.replace(/^\/static\//, '')));
            if (!file.startsWith(REPOSITORY) || !fs.existsSync(file)) { response.writeHead(404); return response.end(); }
            send(CONTENT_TYPES[path.extname(file)] || 'application/octet-stream', fs.readFileSync(file));
        });
    });
}

function summarise(values) {
    const ordered = [...values].sort((a, b) => a - b);
    const middle = Math.floor(ordered.length / 2);
    const median = ordered.length % 2 ? ordered[middle] : (ordered[middle - 1] + ordered[middle]) / 2;
    const round = value => Math.round(value * 10) / 10;
    const summary = { median_ms: round(median), min_ms: round(ordered[0]),
                      max_ms: round(ordered[ordered.length - 1]), observations: ordered.length };
    if (ordered.length >= MIN_OBSERVATIONS_FOR_P95) {
        summary.p95_ms = round(ordered[Math.floor(0.95 * (ordered.length - 1))]);
    }
    return summary;
}

function revision() {
    try {
        return execFileSync('git', ['rev-parse', '--short', 'HEAD'], { cwd: REPOSITORY, encoding: 'utf8' }).trim();
    } catch { return ''; }
}

async function main() {
    const rows = Number(option('rows', 2000));
    const repetitions = Number(option('repeat', MIN_REPETITIONS));
    const timeoutMs = Number(option('timeout-ms', TIMEOUT_MS));
    if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1 || timeoutMs > 2147483647) {
        throw new Error('--timeout-ms must be a positive 32-bit integer');
    }
    if (!Number.isSafeInteger(rows) || rows < 8) throw new Error('--rows must be an integer of at least 8');
    if (!Number.isSafeInteger(repetitions) || repetitions < MIN_REPETITIONS) {
        console.error(`--repeat must be at least ${MIN_REPETITIONS}`);
        return 1;
    }
    if (!Number.isSafeInteger(VIEWPORT.width) || VIEWPORT.width < 1) throw new Error('--width must be positive');
    const browser = findBrowser();
    if (!browser) {
        console.error('No Chrome or Chromium found (tried: ' + BROWSER_NAMES.join(', ')
            + '). Set CHROME=/path/to/browser. Nothing was measured.');
        return NO_BROWSER_EXIT;
    }

    const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'cinesort-bench-profile-'));
    let server, chrome, exited, timer, result;
    try {
        fs.mkdirSync(path.join(profile, "tmp"));
        let finish;
        const measured = new Promise(resolve => { finish = resolve; });
        server = serve(rows, repetitions, finish);
        await new Promise((resolve, reject) => {
            server.once('error', reject);
            server.listen(0, '127.0.0.1', resolve);
        });
        chrome = spawn(browser.command, [
            '--headless=new', `--user-data-dir=${profile}`, '--no-first-run', '--disable-extensions',
            '--disable-gpu', `--window-size=${VIEWPORT.width},${VIEWPORT.height}`,
            `http://127.0.0.1:${server.address().port}/`], { stdio: "ignore", env: { ...process.env, TMPDIR: path.join(profile, "tmp") } });
        exited = new Promise(resolve => {
            chrome.once('error', resolve);
            chrome.once('exit', (code, signal) => resolve(new Error(`browser exited: ${signal || code}`)));
        });
        const timeout = new Promise((_, reject) => {
            timer = setTimeout(() => reject(new Error(`the page did not report within ${timeoutMs} ms`)), timeoutMs);
        });
        result = await Promise.race([measured, exited, timeout]);
        if (result instanceof Error) throw result;
        if (result.error) throw new Error(result.error);
    } finally {
        clearTimeout(timer);
        server?.close();
        server?.closeAllConnections();
        try {
            if (chrome?.pid && chrome.exitCode === null && chrome.signalCode === null) {
                chrome.kill();
                const force = setTimeout(() => chrome.kill('SIGKILL'), 2000);
                await exited;
                clearTimeout(force);
            }
        } finally {
            await removeProfile(profile);
        }
    }

    const stages = {};
    for (const stage of Object.keys(result.samples[0])) {
        stages[stage] = summarise(result.samples.map(sample => sample[stage]));
    }
    const report = {
        environment: { browser: browser.version, user_agent: result.user_agent, os: `${os.type()} ${os.release()}`,
                       node: process.version, revision: revision(), viewport: result.viewport,
                       isolated_profile: true, warmups: 1, repetitions },
        rows, mounted_rows: result.mounted_rows,
        series: 'fresh-review-v2',
        draws_by_stage: result.drawn,
        // What each pane held after scrolling to the last row, and back.
        scrolled_to_end: result.at_end, scrolled_to_start: result.at_start,
        ready_ms: Math.round(result.ready * 10) / 10,
        stages,
        historical: BASELINE.workloads.browser.historical,
        since: BASELINE.workloads.browser.since,
    };
    const out = option('out');
    if (out) fs.writeFileSync(out, JSON.stringify(report, null, 2) + '\n');

    console.log(`CineSort browser benchmark — ${report.environment.revision}, ${browser.version}, `
        + `${report.environment.os}, viewport ${result.viewport.join(' x ')}`);
    console.log(`${rows} rows (${result.mounted_rows} mounted), 1 warmup + ${repetitions} measured runs`);
    console.log(`    ready: ${report.ready_ms} ms after navigation start`);
    for (const [stage, numbers] of Object.entries(stages)) {
        const p95 = numbers.p95_ms === undefined ? '' : `, p95 ${numbers.p95_ms} ms`;
        console.log(`    ${stage}: median ${numbers.median_ms} ms (${numbers.min_ms}–${numbers.max_ms}, `
            + `n=${numbers.observations}${p95})`);
    }
    console.log(`    ${report.series} draws: ${JSON.stringify(result.drawn)}`);
    for (const [where, pane] of [['last', result.at_end], ['first', result.at_start]]) {
        console.log(`    scrolled to the ${where} row: ${pane.mounted_left} left / ${pane.mounted_right} right `
            + `rows mounted (rows ${pane.first_row}–${pane.last_row} of ${rows}), `
            + `${pane.aligned ? 'panes aligned' : 'PANES NOT ALIGNED'}; `
            + `pane ${pane.pane_height} px, row ${pane.row_height} px, scrollable ${pane.scroll_height} px`);
    }
    console.log(`    historical: ${report.historical}`);
    console.log(`    since then: ${report.since}`);
    const expected = process.argv.includes('--capacity');
    return result.at_end.last_visible && result.at_start.first_row === 0 &&
        [result.at_start, result.at_end].every(p => p.aligned && p.capacity === expected) ? 0 : 1;
}

main().then(code => process.exit(code), error => { console.error(error.message); process.exit(1); });
