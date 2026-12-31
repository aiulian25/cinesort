/**
 * Python runtime resolution for the desktop shell — FIX-016.
 *
 * Plain Node — no Electron imports — so the same decisions are made by the
 * GUI, by `--cli`, and by the unit tests, instead of three hand-written
 * copies that drifted. main.js owns the Electron wiring (dialogs, userData
 * paths, app version); this module owns the questions:
 *
 *   - Is this venv even for this machine? A package built on x86_64 carries
 *     x86_64 `.so` files; copying it into an arm64 .deb produces an install
 *     whose interpreter symlink is perfectly valid and whose first import
 *     fails. The architecture is read from the artifact itself, so a wrong
 *     runtime is refused before anything is spawned.
 *   - Can it actually run the app? Every import the server needs, not a
 *     sample — a venv whose `pip install` died halfway has a working
 *     interpreter and no dependencies.
 *   - Is it still the right one? The health answer is cached against the
 *     interpreter, the app version AND the requirements fingerprint, so an
 *     app upgrade or a dependency change re-proves it instead of trusting a
 *     stale marker.
 *   - Where does a repair go? Into a new directory, promoted only after it
 *     passes the same probe. A working environment is never cleared first.
 */

"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const crypto = require("crypto");
const { spawn, execFileSync } = require("child_process");

// Everything the backend imports at startup. Checked as one statement: a
// partial list is how a venv missing only `fastapi` was called healthy.
const PROBE = path.join(__dirname, "..", "app", "runtime_probe.py");
const DEFAULT_PINS = path.join(__dirname, "..", "requirements.txt");
const PYTHON_MIN_MINOR = 11;
const PYTHON_MAX_MINOR = 20;         // upper bound of the versioned-name search
const PYTHON_SEARCH_PREFIXES = ["/usr/bin", "/usr/local/bin", "/opt/homebrew/bin"];

// Written into the venv at package time (build/before-pack.js) and read back
// at launch. The name sits beside pyvenv.cfg, inside the runtime it describes.
const MANIFEST_NAME = "cinesort-runtime.json";
const HEALTH_NAME = "runtime-health.json";
// Where a user-local rebuild lives, relative to the home directory.
const USER_VENV_PARTS = [".local", "share", "cinesort", "venv"];

const PROBE_TIMEOUT_MS = 15000;
const VENV_BUILD_TIMEOUT_MS = 10 * 60_000;
const ENSUREPIP_TIMEOUT_MS = 10000;

/** The CPython extension-suffix architecture tag for a Node `process.arch`. */
function archTag(arch) {
    return { x64: "x86_64", arm64: "aarch64", arm: "arm", ia32: "i686" }[arch] || null;
}

function userVenvDir(homeDir = os.homedir()) {
    return path.join(homeDir, ...USER_VENV_PARTS);
}

function venvPython(venvDir) {
    return path.join(venvDir, "bin", "python3");
}

/** A stable fingerprint of the dependency set, ignoring comments and order.
 *  Two installs with the same fingerprint have the same requested packages,
 *  which is what makes a cached health answer meaningful. */
function requirementsFingerprint(text) {
    const lines = String(text || "")
        .split("\n")
        .map(l => l.replace(/#.*$/, "").trim())
        .filter(Boolean)
        .sort();
    return crypto.createHash("sha256").update(lines.join("\n")).digest("hex").slice(0, 16);
}

function readRequirementsFingerprint(reqFile) {
    try { return requirementsFingerprint(fs.readFileSync(reqFile, "utf8")); }
    catch { return ""; }
}

/** Read the Python version a venv was built for, from lib/pythonX.Y.
 *  Returns { major, minor } or null. */
function readVenvPythonVersion(venvDir) {
    try {
        for (const entry of fs.readdirSync(path.join(venvDir, "lib"))) {
            const m = entry.match(/^python(\d+)\.(\d+)$/);
            if (m) return { major: parseInt(m[1], 10), minor: parseInt(m[2], 10) };
        }
    } catch {}
    return null;
}

function manifestPath(venvDir) {
    return path.join(venvDir, MANIFEST_NAME);
}

function readRuntimeManifest(venvDir) {
    try {
        const data = JSON.parse(fs.readFileSync(manifestPath(venvDir), "utf8"));
        return data && typeof data === "object" ? data : null;
    } catch {
        return null;
    }
}

function writeRuntimeManifest(venvDir, data) {
    fs.writeFileSync(manifestPath(venvDir), JSON.stringify(data, null, 2) + "\n");
    return data;
}

/** The architecture a venv's compiled extensions are actually for, read from
 *  the extension suffixes on disk ("…cpython-314-x86_64-linux-gnu.so").
 *
 *  This is the artifact test the packaging never had: it answers "is this
 *  runtime for this machine?" without executing anything in it, and it is
 *  true of a venv built before manifests existed too. Returns a tag such as
 *  "x86_64", or null when there is nothing compiled to judge.
 */
function detectVenvArch(venvDir) {
    const libDir = path.join(venvDir, "lib");
    let pythonDirs;
    try { pythonDirs = fs.readdirSync(libDir).filter(n => /^python\d+\.\d+$/.test(n)); }
    catch { return null; }
    for (const pythonDir of pythonDirs) {
        const packages = path.join(libDir, pythonDir, "site-packages");
        let entries;
        try { entries = fs.readdirSync(packages, { withFileTypes: true }); }
        catch { continue; }
        for (const entry of entries) {
            const inner = entry.isDirectory()
                ? path.join(packages, entry.name)
                : packages;
            let names;
            try { names = fs.readdirSync(inner); } catch { continue; }
            for (const name of names) {
                const m = name.match(/\.cpython-\d+-([a-z0-9_]+)-linux-[a-z0-9]+\.so$/);
                if (m) return m[1];
            }
        }
    }
    return null;
}

/** Why this venv cannot be used on this machine, or "" when it can.
 *  Cheap: filesystem reads only, no spawning. */
function architectureProblem(venvDir, arch) {
    const want = archTag(arch);
    if (!want) return "";
    const manifest = readRuntimeManifest(venvDir);
    const declared = manifest && typeof manifest.arch === "string" ? archTag(manifest.arch) : null;
    if (declared && declared !== want) {
        return `built for ${manifest.arch}, this machine is ${arch}`;
    }
    const detected = detectVenvArch(venvDir);
    if (detected && detected !== want) {
        return `compiled extensions are ${detected}, this machine needs ${want}`;
    }
    return "";
}

/** Verify installed versions and imports with the same script as the native CLI. */
function probeImports(pythonPath, { run = defaultProbeRunner, requirementsFile = DEFAULT_PINS, arch = process.arch } = {}) {
    try {
        run(pythonPath, ["-I", "-B", PROBE, requirementsFile, archTag(arch) || arch]);
        return true;
    } catch (err) {
        return { error: err.message };
    }
}

function defaultProbeRunner(pythonPath, args) {
    execFileSync(pythonPath, args, { stdio: "ignore", timeout: PROBE_TIMEOUT_MS });
}

/** The identity a cached health answer is valid for. */
function packageIdentity(venv) {
    const python = readVenvPythonVersion(venv);
    if (!python) return "";
    const site = path.join(venv, "lib", `python${python.major}.${python.minor}`, "site-packages");
    if (!fs.existsSync(site)) return "";
    const metadata = fs.readdirSync(site).filter(name => name.endsWith(".dist-info")).sort()
        .map(name => path.join(site, name, "METADATA"));
    return JSON.stringify([site, ...metadata].map(file => {
        const stat = fs.statSync(file);
        return [file, stat.ino, stat.ctimeMs];
    }));
}

function healthIdentity(pythonPath, { appVersion, requirements, arch, requirementsFile }) {
    const real = fs.realpathSync(pythonPath);
    return {
        schema: 2, arch, pins: readRequirementsFingerprint(requirementsFile),
        packages: packageIdentity(path.dirname(path.dirname(pythonPath))),
        real,
        mtimeMs: fs.statSync(real).mtimeMs,
        venv: fs.realpathSync(path.dirname(path.dirname(pythonPath))),
        appVersion: String(appVersion || ""),
        requirements: String(requirements || ""),
    };
}

function sameIdentity(a, b) {
    return !!a && !!b && ["schema", "arch", "pins", "packages", "real", "mtimeMs", "venv", "appVersion", "requirements"]
        .every(key => a[key] === b[key]);
}

/**
 * Can this venv run the app, right now?
 *
 * Returns { ok, reason, cached }. A cached "yes" is only reused for the same
 * interpreter, app version and requirements fingerprint — an app upgrade or a
 * dependency change re-proves it. A "no" is never cached: a failed repair has
 * to be retried on the next launch, not remembered as hopeless.
 */
function runtimeHealth(venvDir, {
    arch = process.arch, appVersion = "", requirements = "", stateDir = null, requirementsFile = DEFAULT_PINS,
    run = defaultProbeRunner,
} = {}) {
    const python = venvPython(venvDir);
    if (!fs.existsSync(python)) return { ok: false, reason: "no interpreter in this runtime" };

    const archProblem = architectureProblem(venvDir, arch);
    if (archProblem) return { ok: false, reason: `wrong architecture: ${archProblem}` };

    let identity;
    try { identity = healthIdentity(python, { appVersion, requirements, arch, requirementsFile }); }
    catch (err) { return { ok: false, reason: `interpreter is unusable: ${err.message}` }; }

    const marker = stateDir ? path.join(stateDir, HEALTH_NAME) : null;
    if (marker) {
        try {
            if (sameIdentity(JSON.parse(fs.readFileSync(marker, "utf8")), identity)) {
                return { ok: true, reason: "verified earlier", cached: true };
            }
        } catch {}
    }

    const probe = probeImports(python, { run, arch, requirementsFile });
    if (probe !== true) {
        return { ok: false, reason: `missing dependencies (${probe.error})` };
    }
    if (marker) {
        try {
            fs.mkdirSync(stateDir, { recursive: true });
            fs.writeFileSync(marker, JSON.stringify(identity));
        } catch {}
    }
    return { ok: true, reason: "verified", cached: false };
}

/** Find a system Python binary. Returns { path, major, minor } or null. */
function probeSystemPython(preferMinor = null, {
    prefixes = PYTHON_SEARCH_PREFIXES, exists = fs.existsSync, run = defaultProbeRunner,
} = {}) {
    function compatible(file, minor) {
        if (!exists(file)) return false;
        try {
            run(file, ["-I", "-c", `import sys; sys.exit(sys.version_info[:2] != (3, ${minor}))`]);
            return true;
        } catch { return false; }
    }
    if (Number.isInteger(preferMinor) && preferMinor >= PYTHON_MIN_MINOR) {
        for (const pre of prefixes) {
            const p = path.join(pre, `python3.${preferMinor}`);
            if (compatible(p, preferMinor)) return { path: p, major: 3, minor: preferMinor };
        }
    }
    for (let minor = PYTHON_MAX_MINOR; minor >= PYTHON_MIN_MINOR; minor--) {
        for (const pre of prefixes) {
            const p = path.join(pre, `python3.${minor}`);
            if (compatible(p, minor)) return { path: p, major: 3, minor };
        }
    }
    return null;
}

/**
 * Repair the symlinks inside a bundled venv and rewrite pyvenv.cfg to point at
 * `sysPyPath`. Only meaningful when the system Python's minor version matches
 * what the venv was built for — and only ever a repair of the symlinks: it
 * cannot fix extensions compiled for another architecture, which is why
 * callers re-probe afterwards.
 */
function fixVenvSymlinks(venvDir, venvVer, sysPyPath) {
    const binDir = path.join(venvDir, "bin");
    const links = [path.join(binDir, "python3"),
                   path.join(binDir, `python${venvVer.major}.${venvVer.minor}`)];
    try {
        for (const link of links) {
            const tmp = `${link}.tmp`;
            fs.rmSync(tmp, { force: true });
            fs.symlinkSync(sysPyPath, tmp);
            fs.renameSync(tmp, link);          // atomic replace
        }
        const cfgPath = path.join(venvDir, "pyvenv.cfg");
        if (fs.existsSync(cfgPath)) {
            const cfg = fs.readFileSync(cfgPath, "utf8")
                .replace(/^home\s*=.*$/m, `home = ${path.dirname(sysPyPath)}`);
            fs.writeFileSync(cfgPath, cfg);
        }
        return true;
    } catch {
        return false;
    }
}

/**
 * Run a command to completion. Rejects on a non-zero exit, on a spawn error
 * (the old version listened for "exit" only, so a missing binary left the
 * promise pending and startup waited forever), and on a timeout.
 */
function runCmd(cmd, args, { timeout = VENV_BUILD_TIMEOUT_MS } = {}) {
    return new Promise((resolve, reject) => {
        let child;
        try { child = spawn(cmd, args, { stdio: ["ignore", "pipe", "pipe"] }); }
        catch (err) { return reject(new Error(`${path.basename(cmd)} could not start: ${err.message}`)); }

        const out = [];
        const err = [];
        let settled = false;
        const finish = (fn, value) => {
            if (settled) return;
            settled = true;
            clearTimeout(timer);
            fn(value);
        };
        const timer = setTimeout(() => {
            child.kill("SIGKILL");
            // Killing the child does not close pipes a grandchild inherited
            // (sh -c "pip …" leaves pip holding them), and those handles keep
            // this process waiting on a command we have already given up on.
            child.stdout.destroy();
            child.stderr.destroy();
            finish(reject, new Error(`${path.basename(cmd)} timed out after ${timeout} ms`));
        }, timeout);

        child.stdout.on("data", d => out.push(d));
        child.stderr.on("data", d => err.push(d));
        child.on("error", e => finish(reject, new Error(`${path.basename(cmd)} could not start: ${e.message}`)));
        // "close", not "exit": exit fires when the process ends, which can be
        // BEFORE its stdio has been drained — so the captured output was
        // sometimes empty, and on the failure path that is the error message
        // the dialog shows. close fires once both pipes are done.
        child.on("close", code => {
            if (code === 0) finish(resolve, Buffer.concat(out).toString());
            else finish(reject, new Error(
                `${path.basename(cmd)} exited ${code}: ${Buffer.concat(err).toString().trim()}`));
        });
    });
}

/** Debian and friends ship `ensurepip` separately (python3-venv), so
 *  `python3 -m venv` there produces a venv with no pip and the install step
 *  fails with something that reads like a network problem. */
function pythonHasEnsurepip(pyPath, { run = defaultProbeRunner } = {}) {
    try {
        run(pyPath, ["-c", "import ensurepip"], { timeout: ENSUREPIP_TIMEOUT_MS });
        return true;
    } catch {
        return false;
    }
}

/**
 * Build a runtime for `targetDir` and promote it only once it works.
 *
 * The old code ran `python -m venv --clear` straight over the existing
 * directory, so a failed pip left the user with neither the environment they
 * had nor a working one — and the next launch accepted the wreck, because the
 * interpreter symlink still resolved. This builds beside the target, probes
 * the result, and only then swaps it in; the previous directory is kept until
 * the swap succeeds, and the scratch directory is removed on every failure.
 *
 * Returns the interpreter path. Throws with an actionable message.
 */
async function buildRuntime({
    systemPython, targetDir, requirementsFile, arch = process.arch,
    exec = runCmd, probe = defaultProbeRunner, onProgress = () => {},
}) {
    if (!fs.existsSync(requirementsFile)) {
        throw new Error(`The bundled requirements.txt is missing (${requirementsFile}), `
                        + `so the Python environment cannot be rebuilt.`);
    }
    if (!pythonHasEnsurepip(systemPython, { run: probe })) {
        throw new Error(`${systemPython} cannot create virtual environments: the `
                        + `"ensurepip" module is missing, which on Debian, Ubuntu and `
                        + `derivatives means the python3-venv package is not installed.`);
    }
    const scratch = `${targetDir}.incoming-${crypto.randomBytes(6).toString("hex")}`;
    const previous = `${targetDir}.previous`;
    try {
        onProgress("creating");
        fs.mkdirSync(path.dirname(targetDir), { recursive: true });
        await exec(systemPython, ["-m", "venv", scratch]);
        onProgress("installing");
        // From the bundled requirements file, never bare package names:
        // unpinned, pip can resolve pydantic 1.x beside a FastAPI that needs
        // pydantic 2 ("cannot import name 'TypeAdapter'").
        await exec(path.join(scratch, "bin", "pip"),
                   ["install", "--quiet", "--require-virtualenv", "-r", requirementsFile]);
        writeRuntimeManifest(scratch, {
            arch,
            built: "user",
            python: readVenvPythonVersion(scratch),
            requirements: readRequirementsFingerprint(requirementsFile),
            created: new Date().toISOString(),
        });
        onProgress("verifying");
        // The same check the launch path makes, before this replaces anything.
        if (probeImports(venvPython(scratch), { run: probe, arch, requirementsFile }) !== true) {
            throw new Error("the new environment still cannot import the app's dependencies");
        }
    } catch (err) {
        fs.rmSync(scratch, { recursive: true, force: true });
        throw err;
    }
    // Promote: the old directory steps aside first, so at no point is there
    // nothing at targetDir, and it is only deleted once the new one is in.
    fs.rmSync(previous, { recursive: true, force: true });
    const had = fs.existsSync(targetDir);
    if (had) fs.renameSync(targetDir, previous);
    try {
        fs.renameSync(scratch, targetDir);
    } catch (err) {
        if (had) fs.renameSync(previous, targetDir);     // put it back
        fs.rmSync(scratch, { recursive: true, force: true });
        throw err;
    }
    fs.rmSync(previous, { recursive: true, force: true });
    return venvPython(targetDir);
}

/**
 * The runtime to use, without building anything. One ordered answer for the
 * GUI, `--cli` and the packaged CLI shim.
 *
 * In an INSTALL a user-local rebuild wins, because it only exists when the
 * bundled runtime could not be used. In a DEVELOPMENT checkout — no packaged
 * resources — the project's own `.venv` wins instead: it is the environment
 * the developer installed into, and a user-local rebuild left behind by an
 * installed copy of the app is not it.
 *
 * Returns { python, venvDir, source, health } or null.
 */
function resolveExistingRuntime({
    resourcesPath = "", projectRoot = "", homeDir = os.homedir(),
    arch = process.arch, appVersion = "", requirements = "", stateDir = null, requirementsFile = DEFAULT_PINS,
    run = defaultProbeRunner,
} = {}) {
    const bundled = resourcesPath ? path.join(resourcesPath, "venv") : "";
    const development = projectRoot ? path.join(projectRoot, ".venv") : "";
    const installed = bundled && fs.existsSync(bundled);
    const candidates = installed
        ? [{ source: "user", venvDir: userVenvDir(homeDir) },
           { source: "bundled", venvDir: bundled },
           { source: "development", venvDir: development }]
        : [{ source: "development", venvDir: development },
           { source: "user", venvDir: userVenvDir(homeDir) }];
    const problems = [];
    for (const candidate of candidates) {
        if (!candidate.venvDir || !fs.existsSync(venvPython(candidate.venvDir))) continue;
        const health = runtimeHealth(candidate.venvDir,
                                    { arch, appVersion, requirements, requirementsFile, stateDir, run });
        if (health.ok) return { ...candidate, python: venvPython(candidate.venvDir), health };
        problems.push(`${candidate.source}: ${health.reason}`);
    }
    return problems.length ? { python: null, problems } : null;
}

/** The package to install, named for whatever package manager this host has. */
function venvPackageHint({ exists = fs.existsSync } = {}) {
    const managers = [
        ["/usr/bin/apt-get", "sudo apt install python3-venv"],
        ["/usr/bin/dnf", "sudo dnf install python3-pip"],
        ["/usr/bin/zypper", "sudo zypper install python3-pip"],
        ["/usr/bin/pacman", "sudo pacman -S python-pip"],
    ];
    const found = managers.find(([bin]) => exists(bin));
    return found ? found[1] : "install your distribution's python3-venv (or python3-pip) package";
}

module.exports = {
    MANIFEST_NAME, HEALTH_NAME,
    PYTHON_MIN_MINOR, PYTHON_MAX_MINOR, PYTHON_SEARCH_PREFIXES,
    archTag, userVenvDir, venvPython,
    requirementsFingerprint, readRequirementsFingerprint,
    readVenvPythonVersion, manifestPath, readRuntimeManifest, writeRuntimeManifest,
    detectVenvArch, architectureProblem, probeImports, runtimeHealth,
    probeSystemPython, fixVenvSymlinks, runCmd, pythonHasEnsurepip,
    buildRuntime, resolveExistingRuntime, venvPackageHint,
};
