/**
 * Declare what the bundled Python runtime actually is — FIX-016.
 *
 * electron-builder copies one `.venv` into every target, so the arm64 .deb
 * used to carry the build machine's x86_64 extensions with nothing recording
 * the fact: the interpreter symlink inside the package is perfectly valid and
 * the first `import pydantic_core` on an arm64 machine fails. The runtime now
 * reads this manifest (and, failing that, the extension suffixes on disk) and
 * rebuilds instead of trying to repair what cannot work — see
 * electron/runtime.js.
 *
 * This hook writes the manifest. When a package is being made for an
 * architecture the bundled runtime is not for, build/after-pack.js then
 * installs that architecture's wheels into the package's own copy and
 * rewrites its manifest — so an arm64 package built on x86_64 ships a native
 * arm64 runtime instead of one the app has to rebuild from the network on
 * first launch. Only if those wheels cannot be fetched does the package keep
 * the build machine's runtime, and after-pack says so.
 */

"use strict";

const fs = require("fs");
const path = require("path");

const runtime = require("../electron/runtime.js");

// electron-builder's Arch enum, by value. Kept local so this hook does not
// import builder internals that move between majors.
const ARCH_NAMES = { 0: "ia32", 1: "x64", 2: "armv7l", 3: "arm64", 4: "universal" };

const VENV_DIR = path.join(__dirname, "..", ".venv");
const REQUIREMENTS = path.join(__dirname, "..", "requirements.txt");

exports.default = async function beforePack(context) {
    if (!fs.existsSync(VENV_DIR)) {
        console.warn("[before-pack] No .venv to describe — skipping the runtime manifest.");
        return;
    }
    const target = ARCH_NAMES[context.arch] || String(context.arch);
    const detected = runtime.detectVenvArch(VENV_DIR);
    const python = runtime.readVenvPythonVersion(VENV_DIR);

    if (fs.existsSync(runtime.venvPython(VENV_DIR)) &&
        runtime.probeImports(runtime.venvPython(VENV_DIR), { requirementsFile: REQUIREMENTS }) !== true) {
        throw new Error("Rebuild .venv with Python 3.11+ and the pinned requirements before packaging.");
    }

    const manifest = runtime.writeRuntimeManifest(VENV_DIR, {
        // What the runtime IS, read off the compiled extensions — never what
        // this build wishes it were.
        arch: detected === runtime.archTag("arm64") ? "arm64"
            : detected === runtime.archTag("x64") ? "x64"
            : detected || "unknown",
        built: "bundled",
        builtFor: target,
        python,
        requirements: runtime.readRequirementsFingerprint(REQUIREMENTS),
        created: new Date().toISOString(),
    });

    const expected = runtime.archTag(target);
    if (expected && detected && detected !== expected) {
        console.log(
            `[before-pack] The bundled Python runtime is ${detected}; this is the `
            + `${target} package, so after-pack will install a native ${target} runtime `
            + `into it.`);
    } else if (!detected) {
        console.warn("[before-pack] Could not read the bundled runtime's architecture "
                     + "from its compiled extensions; it is recorded as unknown.");
    } else {
        console.log(`[before-pack] Bundled runtime: ${detected}, Python `
                    + `${python ? `${python.major}.${python.minor}` : "?"}, `
                    + `requirements ${manifest.requirements || "?"}.`);
    }
};
