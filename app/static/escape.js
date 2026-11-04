/* ═══════════════════════════════════════════════════════════════
   Escaping and URL policy for everything the UI renders.

   Filenames and provider metadata are untrusted input. They are not written
   by an attacker in the usual sense — they arrive in a torrent, a NAS share,
   or a TMDb record anyone can edit — and this page has filesystem authority,
   so one of them breaking out of an attribute is a real exploit, not a
   cosmetic bug.

   Its own file, loaded before app.js, for two reasons: the policy is one
   concern rather than a detail of a 4000-line view layer, and it can then be
   unit-tested outside a browser (tests/frontend/security.test.js) instead of
   only being eyeballed.
   ═══════════════════════════════════════════════════════════════ */

(function (root) {
    "use strict";

    // Order matters: & first, or the ampersands of the later entities get
    // escaped a second time.
    const HTML_ESCAPES = [
        [/&/g, "&amp;"],
        [/</g, "&lt;"],
        [/>/g, "&gt;"],
        [/"/g, "&quot;"],
        [/'/g, "&#39;"],
    ];

    /**
     * Make `value` safe to interpolate into HTML text OR a quoted attribute.
     *
     * Both quote characters are escaped, which is the whole point: the previous
     * implementation round-tripped through textContent/innerHTML, and that
     * escapes the text delimiters (& < >) but leaves quotes alone. A filename
     * containing a double quote therefore closed the attribute it was sitting
     * in — `aria-label="Show" onmouseover="…"` — and the browser parsed what
     * followed as a real event handler.
     *
     * Entities decode back to the original characters in both contexts, so a
     * name with a quote in it still *reads* correctly on screen.
     *
     * NOT sufficient for a JavaScript string inside an attribute
     * (onclick="f('…')"): the HTML parser decodes the entity before the JS is
     * parsed, so &#39; becomes a real quote again and closes the string. Those
     * sites bind a listener and pass data through dataset instead — there is
     * no "escape for inline handler" helper here on purpose.
     */
    function esc(value) {
        let out = value === null || value === undefined ? "" : String(value);
        for (const [pattern, replacement] of HTML_ESCAPES) {
            out = out.replace(pattern, replacement);
        }
        return out;
    }

    /**
     * `value` if it is a URL this app is willing to put in href/src, else "".
     *
     * Poster URLs and release links arrive from a metadata provider and from
     * the update check, i.e. from the network. `javascript:` in an href runs
     * on click; `data:` can carry a document. Only http(s) — including a
     * protocol-relative "//host/…", which resolves to one — and same-origin
     * relative paths are allowed through, and the caller decides what to do
     * with "" (omit the link, show a placeholder).
     *
     * This is a scheme check, not an allow-list of hosts: the UI has always
     * shown posters from whatever host the provider named. Which hosts
     * CineSort will DOWNLOAD from is a separate, stricter decision, made
     * server-side in app/core/sidecar.py.
     */
    function safeUrl(value) {
        const raw = (value === null || value === undefined ? "" : String(value)).trim();
        if (!raw) return "";
        // Relative to this origin: no scheme to abuse.
        if (raw.startsWith("/") && !raw.startsWith("//")) return raw;
        let parsed;
        try {
            parsed = new URL(raw, "http://localhost");
        } catch (err) {
            return "";
        }
        return parsed.protocol === "http:" || parsed.protocol === "https:" ? raw : "";
    }

    root.esc = esc;
    root.safeUrl = safeUrl;
    // Under `node --test` there is no window; the test requires this file.
    if (typeof module !== "undefined" && module.exports) {
        module.exports = { esc, safeUrl };
    }
})(typeof window !== "undefined" ? window : globalThis);
