#!/usr/bin/env node
/**
 * Sign release assets for the desktop updater.
 *
 *   node tools/sign_release.js <private-key.pem> <asset> [<asset> ...]
 *
 * Writes `<asset>.sig` beside each asset: a base64 Ed25519 signature over
 * updater.signedMessage(name, sha256) — the exact bytes the updater verifies,
 * built by the same function, so the two cannot disagree about the format.
 *
 * Two refusals, both about never shipping something the installed apps would
 * then reject:
 *
 *   - no key given while the app embeds RELEASE_PUBLIC_KEY: a build that only
 *     installs signed releases must never be followed by an unsigned one, or
 *     every desktop install stops updating;
 *   - a key whose signatures the embedded public key does not accept: signing
 *     with the wrong key is the same failure, discovered by users.
 *
 * With no key and no embedded public key, nothing is signed — the state every
 * release before this mechanism shipped in — and it says so and succeeds.
 *
 * The private key is read from the path given and never printed. Keep it off
 * GitHub entirely: the point of a signature is that publishing a release is
 * no longer enough to ship code that installs as root.
 */

"use strict";

const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

const updater = require(path.join(__dirname, "..", "electron", "updater.js"));

function sha256Of(file) {
    return crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex");
}

function main(argv, publicKey = updater.RELEASE_PUBLIC_KEY) {
    const [keyPath, ...assets] = argv;
    const keyGiven = Boolean(String(keyPath || "").trim());

    if (!keyGiven && updater.signatureRequired(publicKey)) {
        console.error("sign_release: this build embeds RELEASE_PUBLIC_KEY, so installed apps "
                      + "only accept signed releases. Set CINESORT_SIGNING_KEY to the private "
                      + "key's path — refusing to let an unsigned release go out.");
        return 1;
    }
    if (!keyGiven) {
        console.log("sign_release: no signing key configured and none embedded — "
                    + "release assets are not signed.");
        return 0;
    }
    if (!assets.length) {
        console.error("sign_release: name the release assets to sign.");
        return 1;
    }

    const privateKey = crypto.createPrivateKey(fs.readFileSync(keyPath));
    for (const asset of assets) {
        const digest = sha256Of(asset);
        const message = updater.signedMessage(path.basename(asset), digest);
        const signature = crypto.sign(null, message, privateKey).toString("base64");

        if (updater.signatureRequired(publicKey)
            && !updater.verifySignature(path.basename(asset), digest, signature, publicKey)) {
            console.error(`sign_release: the key at ${keyPath} is not the one this build `
                          + `trusts (RELEASE_PUBLIC_KEY) — refusing to sign with it.`);
            return 1;
        }
        fs.writeFileSync(`${asset}${updater.SIGNATURE_SUFFIX}`, `${signature}\n`);
        console.log(`signed ${path.basename(asset)}`);
    }
    return 0;
}

if (require.main === module) {
    process.exitCode = main(process.argv.slice(2));
}

module.exports = { main };
