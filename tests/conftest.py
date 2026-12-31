"""Shared test setup.

Bootstrap before test collection imports any application code. Starlette's
TestClient defaults to `http://testserver`, which sends `Host: testserver` —
and the trust boundary refuses a foreign Host, correctly: a request arriving
under someone else's name is how DNS rebinding reaches a service bound to
localhost. Tests therefore talk to the app the way its own UI does.
"""

import os
import sys
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._isolation import bootstrap, check_offline  # noqa: E402

bootstrap()


@pytest.fixture(autouse=True)
def restore_process_state():
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ))
        main = sys.modules.get("app.main")
        if main:
            stack.enter_context(patch.object(main.retry, "_deadlines", {}))
            for name in ("_watch_state", "_watch_status", "_update_cache", "match_progress",
                         "rename_progress", "scan_progress", "inventory_progress", "duplicate_progress"):
                stack.enter_context(patch.dict(getattr(main, name)))
            stack.enter_context(patch.object(main, "_watch_log", []))
            stack.enter_context(patch.object(main, "_watch_paused", False))
            config = main.user_config
            stack.enter_context(patch.object(config, "_env_supplied", config.env_supplied()))
            stack.enter_context(patch.object(config, "load_problems", []))
            stack.enter_context(patch.object(main.provider_cache, "ttl", main.provider_cache.ttl))
            stack.callback(main.provider_cache.clear)
        yield
    check_offline()


# Host: 127.0.0.1, no Origin — a same-origin request from CineSort's own page.
LOOPBACK_BASE_URL = "http://127.0.0.1"

# ...and from this machine. The trust boundary judges the socket peer as well
# as the Host header, because a header is the client's to choose. Starlette's
# TestClient otherwise reports its peer as "testclient", which is not an
# address and so, correctly, not loopback.
LOOPBACK_CLIENT = ("127.0.0.1", 50000)
