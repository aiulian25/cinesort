"""Shared test setup.

The only thing here is the base URL every TestClient needs. Starlette's
TestClient defaults to `http://testserver`, which sends `Host: testserver` —
and the trust boundary refuses a foreign Host, correctly: a request arriving
under someone else's name is how DNS rebinding reaches a service bound to
localhost. Tests therefore talk to the app the way its own UI does.
"""

# Host: 127.0.0.1, no Origin — a same-origin request from CineSort's own page.
LOOPBACK_BASE_URL = "http://127.0.0.1"
