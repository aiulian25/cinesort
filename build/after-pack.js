/**
 * Give each package a Python runtime for ITS architecture — L-3.
 *
 * electron-builder copies the build machine's one `.venv` into every target,
 * so the arm64 packages built on x86_64 carried x86_64 extensions. The
 * runtime refused them (electron/runtime.js) and rebuilt from the network on
 * first launch, which meant an arm64 machine installing offline got an app
 * that would not start.
 *
 * This runs after electron-builder has assembled a target's app directory and
 * before the deb, rpm and AppImage are made from it. For a target whose
 * bundled extensions are foreign, it installs that architecture's wheels of
 * the exact same versions (tools/cross_site_packages.py: pinned, hash-checked,
 * binary-only), swaps them into THIS target's copy only — the build `.venv`
 * is never touched — and rewrites that copy's manifest to say what it now is.
 *
 * Every compiled extension is judged by its ELF header afterwards, not by its
 * filename: an abi3 extension ("_rust_notify.abi3.so") names no architecture
 * at all. A runtime that still holds a foreign extension fails the build,
 * because a mixed runtime breaks at import time on the user's machine — worse
 * than the documented fallback. When the wheels cannot be fetched (no
 * network), the target keeps the build machine's runtime and says so, which
 * is exactly how every arm64 package shipped before this.
 */

"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const { spawnSync } = require("child_process");

const runtime = require("../electron/runtime.js");

// electron-builder's Arch enum, by value — see before-pack.js.
const ARCH_NAMES = { 0: "ia32", 1: "x64", 2: "armv7l", 3: "arm64", 4: "universal" };

const ROOT = path.join(__dirname, "..");
const BUILD_VENV = path.join(ROOT, ".venv");
const CROSS_TOOL = path.join(ROOT, "tools", "cross_site_packages.py");

// ELF e_machine values (System V ABI) for the architectures packages ship for.
const ELF_MACHINE = { x64: 62, arm64: 183 };
const ELF_MAGIC = Buffer.from([0x7f, 0x45, 0x4c, 0x46]);
const ELF_DATA_OFFSET = 5;        // e_ident[EI_DATA]
const ELF_BIG_ENDIAN = 2;
const ELF_MACHINE_OFFSET = 18;    // e_machine
const ELF_HEADER_BYTES = 20;

/** The ELF machine a shared object was built for, or null when it is not an ELF file. */
function elfMachine(file) {
    const header = Buffer.alloc(ELF_HEADER_BYTES);
    let descriptor;
    try {
        descriptor = fs.openSync(file, "r");
        if (fs.readSync(descriptor, header, 0, ELF_HEADER_BYTES, 0) < ELF_HEADER_BYTES) return null;
    } catch {
        return null;
    } finally {
        if (descriptor !== undefined) fs.closeSync(descriptor);
    }
    if (!header.subarray(0, ELF_MAGIC.length).equals(ELF_MAGIC)) return null;
    return header[ELF_DATA_OFFSET] === ELF_BIG_ENDIAN
        ? header.readUInt16BE(ELF_MACHINE_OFFSET)
        : header.readUInt16LE(ELF_MACHINE_OFFSET);
}

function sharedObjects(dir) {
    const found = [];
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) found.push(...sharedObjects(full));
        else if (entry.isFile() && /\.so(\.\d+)*$/.test(entry.name)) found.push(full);
    }
    return found;
}

/** Every compiled extension under `dir` that is NOT built for `arch`. */
function foreignExtensions(dir, arch) {
    return sharedObjects(dir).filter(file => elfMachine(file) !== ELF_MACHINE[arch]);
}

exports.default = async function afterPack(context) {
    const target = ARCH_NAMES[context.arch] || String(context.arch);
    const venv = path.join(context.appOutDir, "resources", "venv");
    if (!ELF_MACHINE[target] || !fs.existsSync(venv)) return;

    const python = runtime.readVenvPythonVersion(venv);
    if (!python) {
        console.warn("[after-pack] Cannot read the bundled runtime's Python version; "
                     + "leaving it as it is.");
        return;
    }
    const version = `${python.major}.${python.minor}`;
    const sitePackages = path.join(venv, "lib", `python${version}`, "site-packages");
    if (!foreignExtensions(sitePackages, target).length) return;   // already native

    const staging = fs.mkdtempSync(path.join(os.tmpdir(), "cinesort-cross-"));
    try {
        const installed = spawnSync(
            path.join(BUILD_VENV, "bin", "python3"),
            [CROSS_TOOL, BUILD_VENV, staging, "--arch", target, "--python-version", version],
            { stdio: "inherit" });
        if (installed.status !== 0) {
            console.warn(`[after-pack] Could not fetch ${target} wheels (no network?). This `
                         + `${target} package keeps the build machine's runtime and rebuilds `
                         + `it on first launch, as it always has.`);
            return;
        }

        for (const entry of fs.readdirSync(staging)) {
            fs.rmSync(path.join(sitePackages, entry), { recursive: true, force: true });
            fs.cpSync(path.join(staging, entry), path.join(sitePackages, entry), { recursive: true });
        }

        const leftover = foreignExtensions(sitePackages, target);
        if (leftover.length) {
            throw new Error(`[after-pack] The ${target} runtime still holds extensions for `
                            + `another architecture: ${leftover.map(f => path.relative(venv, f)).join(", ")}`);
        }

        const manifest = runtime.readRuntimeManifest(venv) || {};
        runtime.writeRuntimeManifest(venv, {
            ...manifest,
            arch: target,
            built: "cross-installed",
            builtFor: target,
            created: new Date().toISOString(),
        });
        console.log(`[after-pack] The ${target} package now carries a native ${target} `
                    + `runtime (Python ${version}, ${sharedObjects(sitePackages).length} `
                    + `extensions verified by ELF header).`);
    } finally {
        fs.rmSync(staging, { recursive: true, force: true });
    }
};

exports.elfMachine = elfMachine;
exports.foreignExtensions = foreignExtensions;
exports.ELF_MACHINE = ELF_MACHINE;
