/**
 * Python runtime resolution — FIX-016.
 *
 * Three failures sat behind this, and all three are about trusting a runtime
 * nobody checked: the same build-machine venv ships to every architecture, a
 * repair whose `pip install` died was accepted forever because the
 * interpreter symlink still resolved, and the CLI took the packaged venv even
 * on the machines where a user-local rebuild was the only working one.
 *
 * No Electron and no network: the module is plain Node, every spawn goes
 * through an injected runner, and the venvs here are directory trees this
 * file builds. Two cases need a real interpreter and say so.
 */

"use strict";

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const runtime = require("../../electron/runtime.js");

const APP_VERSION = "1.6.1";
const REQUIREMENTS = "f0f705a8c74381f8";

function tmpdir() {
    return fs.mkdtempSync(path.join(os.tmpdir(), "cinesort-runtime-"));
}

/** A venv-shaped directory: an interpreter, a lib/pythonX.Y tree, and the
 *  compiled extension whose suffix names the architecture. */
function fakeVenv(dir, {
    python = "3.14", arch = "x86_64", interpreter = true, extension = true,
    manifest = null,
} = {}) {
    const binDir = path.join(dir, "bin");
    fs.mkdirSync(binDir, { recursive: true });
    if (interpreter) {
        fs.writeFileSync(path.join(binDir, "python3"), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
    }
    const packages = path.join(dir, "lib", `python${python}`, "site-packages", "pydantic_core");
    fs.mkdirSync(packages, { recursive: true });
    if (extension) {
        const tag = python.replace(".", "");
        fs.writeFileSync(
            path.join(packages, `_pydantic_core.cpython-${tag}-${arch}-linux-gnu.so`), "");
    }
    fs.writeFileSync(path.join(dir, "pyvenv.cfg"), "home = /usr/bin\n");
    if (manifest) runtime.writeRuntimeManifest(dir, manifest);
    return dir;
}

/** A probe runner that succeeds, and one that fails like a missing package. */
const imports = {
    ok: () => {},
    missing: () => { throw new Error("ModuleNotFoundError: No module named 'pydantic_core'"); },
};

const context = { appVersion: APP_VERSION, requirements: REQUIREMENTS };

// ── the artifact says what it is ─────────────────────────────────────────

test("a venv's architecture is read from its compiled extensions", () => {
    const dir = tmpdir();
    assert.strictEqual(runtime.detectVenvArch(fakeVenv(path.join(dir, "x64"))), "x86_64");
    assert.strictEqual(
        runtime.detectVenvArch(fakeVenv(path.join(dir, "arm"), { arch: "aarch64" })), "aarch64");
    // Nothing compiled to judge: not an answer, not a guess.
    assert.strictEqual(
        runtime.detectVenvArch(fakeVenv(path.join(dir, "pure"), { extension: false })), null);
    assert.strictEqual(runtime.detectVenvArch(path.join(dir, "absent")), null);
});

test("an x86_64 runtime inside an arm64 install is refused before anything runs", () => {
    const dir = fakeVenv(tmpdir(), { arch: "x86_64" });
    let spawned = false;

    const health = runtime.runtimeHealth(dir, {
        ...context, arch: "arm64", run: () => { spawned = true; },
    });

    assert.strictEqual(health.ok, false);
    assert.match(health.reason, /wrong architecture/);
    assert.match(health.reason, /x86_64/);
    assert.strictEqual(spawned, false);   // no interpreter was executed
});

test("the manifest is believed even when nothing is compiled", () => {
    const dir = fakeVenv(tmpdir(), { extension: false, manifest: { arch: "x64" } });

    const health = runtime.runtimeHealth(dir, { ...context, arch: "arm64", run: imports.ok });

    assert.strictEqual(health.ok, false);
    assert.match(health.reason, /built for x64/);
});

test("a runtime for this machine passes the architecture gate", () => {
    const dir = fakeVenv(tmpdir(), { arch: "aarch64", manifest: { arch: "arm64" } });

    assert.strictEqual(runtime.architectureProblem(dir, "arm64"), "");
    assert.strictEqual(runtime.runtimeHealth(dir, { ...context, arch: "arm64", run: imports.ok }).ok,
                       true);
});

// ── a runtime is healthy only when it can import the app ─────────────────

test("a venv whose pip install died is not healthy", () => {
    // The reported condition exactly: `python -m venv` succeeded, the
    // interpreter resolves, and nothing is installed.
    const dir = fakeVenv(tmpdir());

    const health = runtime.runtimeHealth(dir, { ...context, arch: "x64", run: imports.missing });

    assert.strictEqual(health.ok, false);
    assert.match(health.reason, /missing dependencies/);
    assert.match(health.reason, /pydantic_core/);
});

test("a missing interpreter is a reason, not a crash", () => {
    const dir = fakeVenv(tmpdir(), { interpreter: false });
    assert.strictEqual(runtime.runtimeHealth(dir, { ...context, arch: "x64" }).ok, false);
    assert.strictEqual(runtime.runtimeHealth(path.join(tmpdir(), "nope"), context).ok, false);
});

test("every import the backend needs is checked in one statement", () => {
    assert.deepStrictEqual(runtime.REQUIRED_IMPORTS,
                           ["pydantic_core", "uvicorn", "httpx", "fastapi"]);
    const asked = [];
    runtime.probeImports("/usr/bin/python3", { run: (_py, args) => asked.push(args) });
    assert.deepStrictEqual(asked, [["-c", "import pydantic_core, uvicorn, httpx, fastapi"]]);
});

// ── the cached answer expires when it should ─────────────────────────────

test("a verified runtime is not re-probed on the next launch", () => {
    const dir = fakeVenv(tmpdir());
    const stateDir = tmpdir();
    let probes = 0;
    const run = () => { probes++; };

    assert.strictEqual(runtime.runtimeHealth(dir, { ...context, arch: "x64", stateDir, run }).ok, true);
    const second = runtime.runtimeHealth(dir, { ...context, arch: "x64", stateDir, run });

    assert.strictEqual(second.ok, true);
    assert.strictEqual(second.cached, true);
    assert.strictEqual(probes, 1);
});

test("an app upgrade or a dependency change re-proves the runtime", () => {
    const dir = fakeVenv(tmpdir());
    const stateDir = tmpdir();
    let probes = 0;
    const run = () => { probes++; };

    runtime.runtimeHealth(dir, { ...context, arch: "x64", stateDir, run });
    runtime.runtimeHealth(dir, { appVersion: "1.7.0", requirements: REQUIREMENTS,
                                 arch: "x64", stateDir, run });
    runtime.runtimeHealth(dir, { appVersion: "1.7.0", requirements: "deadbeefdeadbeef",
                                 arch: "x64", stateDir, run });

    assert.strictEqual(probes, 3);
});

test("a failed probe is never remembered as a verdict", () => {
    const dir = fakeVenv(tmpdir());
    const stateDir = tmpdir();

    assert.strictEqual(
        runtime.runtimeHealth(dir, { ...context, arch: "x64", stateDir, run: imports.missing }).ok,
        false);
    // The next launch tries again — a repair that failed once is not hopeless.
    const later = runtime.runtimeHealth(dir, { ...context, arch: "x64", stateDir, run: imports.ok });
    assert.strictEqual(later.ok, true);
    assert.strictEqual(later.cached, false);
});

test("the requirements fingerprint ignores comments and order", () => {
    const a = runtime.requirementsFingerprint("fastapi==1.0\nhttpx==2.0\n");
    const b = runtime.requirementsFingerprint("# a comment\nhttpx==2.0\n\nfastapi==1.0\n");
    assert.strictEqual(a, b);
    assert.notStrictEqual(a, runtime.requirementsFingerprint("fastapi==1.1\nhttpx==2.0\n"));
    assert.strictEqual(runtime.readRequirementsFingerprint("/nope/requirements.txt"), "");
});

// ── one ordered answer for the window and the CLI ────────────────────────

test("a user-local rebuild wins over an unusable bundled runtime", () => {
    const home = tmpdir();
    const resources = tmpdir();
    fakeVenv(path.join(resources, "venv"), { arch: "x86_64" });          // wrong arch here
    fakeVenv(runtime.userVenvDir(home), { arch: "aarch64", manifest: { arch: "arm64" } });

    const resolved = runtime.resolveExistingRuntime({
        resourcesPath: resources, homeDir: home, arch: "arm64", ...context, run: imports.ok,
    });

    assert.strictEqual(resolved.source, "user");
    assert.strictEqual(resolved.python, runtime.venvPython(runtime.userVenvDir(home)));
});

test("the bundled runtime is used when it works", () => {
    const home = tmpdir();
    const resources = tmpdir();
    fakeVenv(path.join(resources, "venv"));

    const resolved = runtime.resolveExistingRuntime({
        resourcesPath: resources, homeDir: home, arch: "x64", ...context, run: imports.ok,
    });

    assert.strictEqual(resolved.source, "bundled");
});

test("every candidate's reason is reported when none can be used", () => {
    const home = tmpdir();
    const resources = tmpdir();
    fakeVenv(path.join(resources, "venv"), { arch: "x86_64" });
    // Right architecture, no dependencies: the two candidates fail for
    // different reasons, and both reasons have to reach the caller.
    fakeVenv(runtime.userVenvDir(home), { arch: "aarch64" });

    const resolved = runtime.resolveExistingRuntime({
        resourcesPath: resources, homeDir: home, arch: "arm64",
        ...context, run: imports.missing,
    });

    assert.strictEqual(resolved.python, null);
    assert.strictEqual(resolved.problems.length, 2);
    assert.match(resolved.problems.join(" "), /user: missing dependencies/);
    assert.match(resolved.problems.join(" "), /bundled: wrong architecture/);
});

test("nothing installed anywhere is distinguishable from nothing usable", () => {
    const resolved = runtime.resolveExistingRuntime({
        resourcesPath: tmpdir(), homeDir: tmpdir(), arch: "x64", ...context,
    });
    assert.strictEqual(resolved, null);
});

// ── a repair is built beside the target and promoted after a probe ───────

function fakeBuilder({ failAt = null } = {}) {
    /** Stands in for `python -m venv` and `pip install`, building the tree
     *  those two commands would leave. */
    const calls = [];
    return {
        calls,
        async exec(cmd, args) {
            calls.push([path.basename(cmd), ...args]);
            if (failAt && calls.length >= failAt) {
                throw new Error("pip exited 1: Could not find a version");
            }
            if (args[0] === "-m" && args[1] === "venv") fakeVenv(args[2]);
        },
    };
}

test("a successful repair ends up at the target path", async () => {
    const home = tmpdir();
    const target = runtime.userVenvDir(home);
    const requirementsFile = path.join(tmpdir(), "requirements.txt");
    fs.writeFileSync(requirementsFile, "fastapi==0.141.1\n");
    const builder = fakeBuilder();

    const python = await runtime.buildRuntime({
        systemPython: "/usr/bin/python3", targetDir: target, requirementsFile,
        arch: "x64", exec: builder.exec, probe: imports.ok,
    });

    assert.strictEqual(python, runtime.venvPython(target));
    assert.strictEqual(fs.existsSync(python), true);
    // Built from the bundled requirements FILE, never bare package names.
    assert.ok(builder.calls.some(c => c.includes("-r") && c.includes(requirementsFile)));
    // And it describes itself, so the next launch can judge it.
    assert.strictEqual(runtime.readRuntimeManifest(target).arch, "x64");
    assert.strictEqual(runtime.readRuntimeManifest(target).built, "user");
});

test("a repair is built somewhere else and leaves nothing behind when it fails", async () => {
    const home = tmpdir();
    const target = runtime.userVenvDir(home);
    const requirementsFile = path.join(tmpdir(), "requirements.txt");
    fs.writeFileSync(requirementsFile, "fastapi==0.141.1\n");

    await assert.rejects(runtime.buildRuntime({
        systemPython: "/usr/bin/python3", targetDir: target, requirementsFile,
        exec: fakeBuilder({ failAt: 2 }).exec, probe: imports.ok,
    }), /pip exited 1/);

    assert.strictEqual(fs.existsSync(target), false);
    assert.deepStrictEqual(fs.readdirSync(path.dirname(target)), []);
});

test("a working runtime survives a failed rebuild", async () => {
    // The old code ran `venv --clear` straight over the directory, so a pip
    // failure left the user with neither the environment they had nor a new one.
    const home = tmpdir();
    const target = runtime.userVenvDir(home);
    fakeVenv(target);
    fs.writeFileSync(path.join(target, "MARKER"), "the one that works");
    const requirementsFile = path.join(tmpdir(), "requirements.txt");
    fs.writeFileSync(requirementsFile, "fastapi==0.141.1\n");

    await assert.rejects(runtime.buildRuntime({
        systemPython: "/usr/bin/python3", targetDir: target, requirementsFile,
        exec: fakeBuilder({ failAt: 2 }).exec, probe: imports.ok,
    }), /pip exited 1/);

    assert.strictEqual(fs.readFileSync(path.join(target, "MARKER"), "utf8"),
                       "the one that works");
});

test("a rebuild that cannot import the app is not promoted either", async () => {
    const home = tmpdir();
    const target = runtime.userVenvDir(home);
    fakeVenv(target);
    fs.writeFileSync(path.join(target, "MARKER"), "the one that works");
    const requirementsFile = path.join(tmpdir(), "requirements.txt");
    fs.writeFileSync(requirementsFile, "fastapi==0.141.1\n");

    // ensurepip is present (so the build runs); the app's imports are not.
    const appImportsMissing = (_py, args) => {
        if (args[1] !== "import ensurepip") imports.missing();
    };
    await assert.rejects(runtime.buildRuntime({
        systemPython: "/usr/bin/python3", targetDir: target, requirementsFile,
        exec: fakeBuilder().exec, probe: appImportsMissing,
    }), /still cannot import/);

    assert.strictEqual(fs.readFileSync(path.join(target, "MARKER"), "utf8"),
                       "the one that works");
});

test("a missing ensurepip is named as the package to install", async () => {
    const requirementsFile = path.join(tmpdir(), "requirements.txt");
    fs.writeFileSync(requirementsFile, "fastapi==0.141.1\n");

    await assert.rejects(runtime.buildRuntime({
        systemPython: "/usr/bin/python3", targetDir: path.join(tmpdir(), "venv"),
        requirementsFile, exec: fakeBuilder().exec,
        probe: (_py, args) => {
            if (args[1] === "import ensurepip") throw new Error("No module named 'ensurepip'");
        },
    }), /ensurepip/);

    assert.match(runtime.venvPackageHint({ exists: p => p === "/usr/bin/apt-get" }),
                 /python3-venv/);
    assert.match(runtime.venvPackageHint({ exists: () => false }), /python3-venv/);
});

test("a missing requirements file is refused before any command runs", async () => {
    const builder = fakeBuilder();
    await assert.rejects(runtime.buildRuntime({
        systemPython: "/usr/bin/python3", targetDir: path.join(tmpdir(), "venv"),
        requirementsFile: "/nope/requirements.txt", exec: builder.exec, probe: imports.ok,
    }), /requirements.txt is missing/);
    assert.deepStrictEqual(builder.calls, []);
});

// ── the helpers around the repair ────────────────────────────────────────

test("a command that cannot start rejects instead of hanging", async () => {
    // The old runCmd listened for "exit" only, so a missing binary left the
    // promise pending and startup waited for a process that never existed.
    await assert.rejects(runtime.runCmd("/nonexistent/python3", ["-V"]),
                         /could not start/);
});

test("a command that never finishes is killed", async () => {
    await assert.rejects(runtime.runCmd("/bin/sh", ["-c", "sleep 30"], { timeout: 150 }),
                         /timed out/);
});

test("a command that fails carries its stderr", async () => {
    await assert.rejects(runtime.runCmd("/bin/sh", ["-c", "echo nope >&2; exit 3"]),
                         /exited 3: nope/);
});

test("a command that works returns its stdout", async () => {
    assert.strictEqual((await runtime.runCmd("/bin/sh", ["-c", "echo hi"])).trim(), "hi");
});

test("the system interpreter search prefers the version the venv was built for", () => {
    const present = new Set(["/usr/bin/python3.11", "/usr/bin/python3.14"]);
    const exists = p => present.has(p);

    assert.deepStrictEqual(runtime.probeSystemPython(11, { exists }),
                           { path: "/usr/bin/python3.11", major: 3, minor: 11 });
    // No preference: the newest compatible one.
    assert.strictEqual(runtime.probeSystemPython(null, { exists }).minor, 14);
    // A preference that is not installed falls back rather than failing.
    assert.strictEqual(runtime.probeSystemPython(12, { exists }).minor, 14);
    assert.strictEqual(runtime.probeSystemPython(null, { exists: () => false }), null);
});

test("a venv below the supported floor is not offered", () => {
    const exists = p => p === "/usr/bin/python3.8";
    assert.strictEqual(runtime.probeSystemPython(null, { exists }), null);
    assert.strictEqual(runtime.PYTHON_MIN_MINOR, 9);
});

test("the symlink repair points the venv at the given interpreter", () => {
    const dir = fakeVenv(tmpdir(), { python: "3.14" });
    const target = "/usr/bin/python3.14";

    assert.strictEqual(runtime.fixVenvSymlinks(dir, { major: 3, minor: 14 }, target), true);

    assert.strictEqual(fs.readlinkSync(path.join(dir, "bin", "python3")), target);
    assert.strictEqual(fs.readlinkSync(path.join(dir, "bin", "python3.14")), target);
    assert.match(fs.readFileSync(path.join(dir, "pyvenv.cfg"), "utf8"), /^home = \/usr\/bin$/m);
    assert.deepStrictEqual(fs.readdirSync(path.join(dir, "bin")).filter(n => n.endsWith(".tmp")), []);
});

test("the symlink repair reports failure instead of throwing", () => {
    assert.strictEqual(
        runtime.fixVenvSymlinks(path.join(tmpdir(), "absent"), { major: 3, minor: 14 }, "/usr/bin/python3"),
        false);
});

// ── against this machine's real interpreter ──────────────────────────────

test("a real empty venv is judged unusable, and a real working one usable", (t) => {
    let python3;
    try { python3 = execFileSync("sh", ["-c", "command -v python3"]).toString().trim(); }
    catch { return t.skip("no python3 on PATH"); }
    if (!python3) return t.skip("no python3 on PATH");

    const dir = path.join(tmpdir(), "venv");
    try {
        execFileSync(python3, ["-m", "venv", "--without-pip", dir], { stdio: "ignore" });
    } catch {
        return t.skip("this python3 cannot create venvs (no ensurepip)");
    }

    // The exact reported condition, with a real interpreter: the symlink
    // resolves and the dependencies are absent.
    assert.strictEqual(fs.existsSync(runtime.venvPython(dir)), true);
    assert.strictEqual(runtime.runtimeHealth(dir, { ...context, arch: process.arch }).ok, false);

    // The repository's own .venv is the working contrast, when it is there.
    const projectVenv = path.join(__dirname, "..", "..", ".venv");
    if (!fs.existsSync(runtime.venvPython(projectVenv))) return;
    const health = runtime.runtimeHealth(projectVenv, { ...context, arch: process.arch });
    assert.strictEqual(health.ok, true, health.reason);
});

test("a development checkout uses its own .venv, not a leftover rebuild", () => {
    // Found while driving `--cli` on a dev machine: a user-local runtime left
    // behind by an INSTALLED copy of the app was preferred over the project's
    // own environment, which is the one a developer installed into.
    const home = tmpdir();
    const project = tmpdir();
    fakeVenv(path.join(project, ".venv"));
    fakeVenv(runtime.userVenvDir(home));

    const resolved = runtime.resolveExistingRuntime({
        projectRoot: project, homeDir: home, arch: "x64", ...context, run: imports.ok,
    });

    assert.strictEqual(resolved.source, "development");
    assert.strictEqual(resolved.python, runtime.venvPython(path.join(project, ".venv")));
});

test("an install still prefers the rebuild over the bundled runtime", () => {
    const home = tmpdir();
    const resources = tmpdir();
    const project = tmpdir();
    fakeVenv(path.join(resources, "venv"), { arch: "x86_64" });
    fakeVenv(path.join(project, ".venv"));
    fakeVenv(runtime.userVenvDir(home), { arch: "aarch64", manifest: { arch: "arm64" } });

    const resolved = runtime.resolveExistingRuntime({
        resourcesPath: resources, projectRoot: project, homeDir: home,
        arch: "arm64", ...context, run: imports.ok,
    });

    assert.strictEqual(resolved.source, "user");
});

// ── L-3: each package carries a runtime for its own architecture ─────────
//
// build/after-pack.js swaps a foreign runtime's extensions for the target's
// and refuses to ship a mixed one. Extensions are judged by ELF header, not
// filename, because an abi3 extension names no architecture. The headers here
// are crafted, so these run without any real arm64 binary.

const afterPack = require("../../build/after-pack.js");

function elfFile(dir, name, machine, { bigEndian = false } = {}) {
    const header = Buffer.alloc(64);
    Buffer.from([0x7f, 0x45, 0x4c, 0x46]).copy(header, 0);
    header[4] = 2;                         // ELFCLASS64
    header[5] = bigEndian ? 2 : 1;         // EI_DATA
    if (bigEndian) header.writeUInt16BE(machine, 18);
    else header.writeUInt16LE(machine, 18);
    const file = path.join(dir, name);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, header);
    return file;
}

function scratch() {
    return fs.mkdtempSync(path.join(os.tmpdir(), "cinesort-afterpack-"));
}

test("the ELF machine is read from the header, in either byte order", () => {
    const dir = scratch();
    assert.strictEqual(afterPack.elfMachine(elfFile(dir, "a.so", afterPack.ELF_MACHINE.x64)), 62);
    assert.strictEqual(afterPack.elfMachine(elfFile(dir, "b.so", afterPack.ELF_MACHINE.arm64)), 183);
    assert.strictEqual(afterPack.elfMachine(elfFile(dir, "c.so", 183, { bigEndian: true })), 183);
});

test("a file that is not ELF, or is too short to be, has no machine", () => {
    const dir = scratch();
    fs.writeFileSync(path.join(dir, "text.so"), "not an elf file at all, honestly");
    fs.writeFileSync(path.join(dir, "short.so"), Buffer.from([0x7f, 0x45]));

    assert.strictEqual(afterPack.elfMachine(path.join(dir, "text.so")), null);
    assert.strictEqual(afterPack.elfMachine(path.join(dir, "short.so")), null);
    assert.strictEqual(afterPack.elfMachine(path.join(dir, "absent.so")), null);
});

test("an abi3 extension built for the wrong machine is caught despite naming none", () => {
    // watchfiles ships "_rust_notify.abi3.so": a check by filename suffix
    // would pass an x86_64 copy of it straight into the arm64 package.
    const dir = scratch();
    const foreign = elfFile(dir, "watchfiles/_rust_notify.abi3.so", afterPack.ELF_MACHINE.x64);
    elfFile(dir, "pydantic_core/_pydantic_core.cpython-314-aarch64-linux-gnu.so",
            afterPack.ELF_MACHINE.arm64);

    assert.deepStrictEqual(afterPack.foreignExtensions(dir, "arm64"), [foreign]);
});

test("a runtime that is all one machine has nothing foreign", () => {
    const dir = scratch();
    elfFile(dir, "uvloop/loop.cpython-314-aarch64-linux-gnu.so", afterPack.ELF_MACHINE.arm64);
    elfFile(dir, "watchfiles/_rust_notify.abi3.so", afterPack.ELF_MACHINE.arm64);

    assert.deepStrictEqual(afterPack.foreignExtensions(dir, "arm64"), []);
    assert.strictEqual(afterPack.foreignExtensions(dir, "x64").length, 2);
});

test("an unreadable extension counts as foreign, never as native", () => {
    // Unknown is not "fine": a mixed runtime fails at import time on the
    // user's machine, so anything that cannot be judged blocks the build.
    const dir = scratch();
    fs.mkdirSync(path.join(dir, "pkg"));
    fs.writeFileSync(path.join(dir, "pkg", "broken.so"), "garbage");

    assert.strictEqual(afterPack.foreignExtensions(dir, "arm64").length, 1);
});

test("the build runs the hook for every target", () => {
    const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "../../package.json"), "utf8"));
    assert.strictEqual(manifest.build.afterPack, "build/after-pack.js");
});
