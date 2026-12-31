"""Process isolation shared by collection and the two offline command runners."""
import atexit
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx

_stack = None
unexpected = []


def bootstrap():
    global _stack
    if _stack is not None:
        return
    _stack = ExitStack()
    atexit.register(_stack.close)
    root = Path(_stack.enter_context(tempfile.TemporaryDirectory(prefix="cinesort-offline-")))
    data = root / "data"
    data.mkdir()
    (data / "history.json").write_text("[]", encoding="utf-8")
    _stack.enter_context(patch.dict(os.environ))
    for name in list(os.environ):
        if name.startswith(("CINESORT_", "TMDB_", "OMDB_", "ACOUSTID_")) or name.lower().endswith("_proxy"):
            os.environ.pop(name)
    os.environ.update(HOME=str(root), XDG_CONFIG_HOME=str(root / "config"),
                      CINESORT_DATA_DIR=str(data), CINESORT_UPDATE_CHECK="0",
                      HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
                      NO_PROXY="localhost,127.0.0.1,::1")

    # MockTransport, ASGI and loopback test servers stay usable. Record
    # attempts even if a provider catches the transport error and falls back.
    def guard(original):
        def checked(transport, request):
            if request.url.host not in {"localhost", "127.0.0.1", "::1"}:
                unexpected.append(request.url.host)
                raise AssertionError("Unexpected external HTTP request")
            return original(transport, request)
        return checked

    for cls, method in ((httpx.HTTPTransport, "handle_request"),
                        (httpx.AsyncHTTPTransport, "handle_async_request")):
        _stack.enter_context(patch.object(cls, method, guard(getattr(cls, method))))


def check_offline():
    hosts = unexpected[:]
    unexpected.clear()
    if hosts:
        raise AssertionError(f"Unexpected external HTTP requests to {hosts}")
