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
 * This hook writes the manifest and says, at build time, when a package is
 * being made for an architecture the bundled runtime is not for. It does not
 * fail the build: shipping an x86_64 runtime inside an arm64 package is the
 * project's deliberate strategy (the app rebuilds a user-local runtime on
 * first launch, which the README documents), and the point here is that the
 * artifact declares it rather than hiding it. Build an arm64 package on arm64
 * hardware — or point `.venv` at an arm64 environment — and the warning goes
 * away along with the first-launch rebuild.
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
        console.warn(
            `[before-pack] The bundled Python runtime is ${detected}, but this is the `
            + `${target} package. It will be refused on ${target} machines and rebuilt `
            + `from requirements.txt on first launch (needs network). Build this target `
            + `on ${target} hardware to ship a native runtime.`);
    } else if (!detected) {
        console.warn("[before-pack] Could not read the bundled runtime's architecture "
                     + "from its compiled extensions; it is recorded as unknown.");
    } else {
        console.log(`[before-pack] Bundled runtime: ${detected}, Python `
                    + `${python ? `${python.major}.${python.minor}` : "?"}, `
                    + `requirements ${manifest.requirements || "?"}.`);
    }
};
