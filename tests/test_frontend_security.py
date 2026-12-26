"""The frontend escaping policy, from the Python suite — FIX-005.

Two different kinds of check, deliberately not mixed up with each other:

* `node --test` actually RUNS tests/frontend/security.test.js, so the escaping
  and URL rules are verified rather than inspected;
* the rest are structural guards. They cannot prove the app is safe — only the
  browser can, and it did — but they fail if someone reintroduces the shape
  that was exploitable: an untrusted value interpolated into an inline event
  handler, where HTML escaping provably cannot help.
"""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
APP_JS = STATIC / "app.js"
ESCAPE_JS = STATIC / "escape.js"
JS_TESTS = Path(__file__).resolve().parent / "frontend" / "security.test.js"

# What may be interpolated into a declared handler (data-on-<event>): a loop
# counter. Each of these is produced by the renderer itself, never read from
# a file, a provider or a request.
LOOP_COUNTERS = frozenset({"i", "j", "ci", "mi", "idx", "hIdx"})

INDEX_HTML = STATIC / "index.html"
INLINE_HANDLER = re.compile(r'\son[a-z]+="([^"]*)"')
DECLARED_HANDLER = re.compile(r'\sdata-on-[a-z]+="([^"]*)"')
INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>")
COMMENT_LINE = re.compile(r"^\s*//")
INTERPOLATION = re.compile(r"\$\{([^}]*)\}")


def test_the_escaping_rules_actually_run():
    """The unit suite for escape.js, executed — not read."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; run `node --test` where it is")

    result = subprocess.run([node, "--test", str(JS_TESTS)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "# fail 0" in result.stdout


def test_no_untrusted_value_reaches_a_declared_handler():
    """A declared handler names a method and its arguments; a file's or a
    provider's text there would choose what runs. Only the renderer's own
    counters may be interpolated."""
    offenders = []
    for line_number, line in enumerate(APP_JS.read_text().splitlines(), 1):
        for handler in DECLARED_HANDLER.findall(line):
            for expression in INTERPOLATION.findall(handler):
                if expression.strip() not in LOOP_COUNTERS:
                    offenders.append(f"{line_number}: {expression.strip()}")

    assert offenders == [], (
        "interpolated into a declared handler; bind a listener and "
        "pass the value through dataset instead:\n  " + "\n  ".join(offenders))


def test_the_page_carries_no_inline_script():
    """The sink that escaping cannot close: inside onclick="f('…')" a value
    sits in a JavaScript string inside an attribute, and the HTML parser
    decodes the entity before the JS is parsed — handing the quote back. A
    provider-supplied show name did exactly that. There are no such
    attributes now, and no inline <script>, which is what lets the policy
    refuse inline script."""
    code = [line for line in APP_JS.read_text().splitlines() if not COMMENT_LINE.match(line)]
    document = INDEX_HTML.read_text()

    assert [line.strip() for line in code if INLINE_HANDLER.search(line)] == []
    assert INLINE_HANDLER.findall(document) == []
    assert INLINE_SCRIPT.findall(document) == []


def test_the_policy_refuses_inline_script():
    import app.main as main

    directives = dict(part.split(" ", 1) for part in main.CONTENT_SECURITY_POLICY.split("; "))

    assert directives["script-src"] == "'self'"


def test_the_escape_helper_has_one_definition():
    """Two of them is how one site keeps the version that leaves quotes."""
    assert "function esc(" in ESCAPE_JS.read_text()
    assert "function esc(" not in APP_JS.read_text()


def test_the_page_loads_the_escaping_policy_before_the_app():
    html = (STATIC / "index.html").read_text()
    assert (html.index('src="/static/escape.js"')
            < html.index('src="/static/app.js"'))


def test_the_document_declares_a_content_security_policy():
    import app.main as main

    policy = main.CONTENT_SECURITY_POLICY
    for directive in ("default-src 'self'", "object-src 'none'",
                      "base-uri 'none'", "form-action 'none'",
                      "frame-ancestors 'none'", "connect-src 'self'"):
        assert directive in policy
    assert main.DOCUMENT_HEADERS["Content-Security-Policy"] == policy
