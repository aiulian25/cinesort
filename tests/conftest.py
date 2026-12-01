"""Shared test setup.

The only thing here is the base URL every TestClient needs. Starlette's
TestClient defaults to `http://testserver`, which sends `Host: testserver` —
and the trust boundary refuses a foreign Host, correctly: a request arriving
under someone else's name is how DNS rebinding reaches a service bound to
localhost. Tests therefore talk to the app the way its own UI does.
"""

# Host: 127.0.0.1, no Origin — a same-origin request from CineSort's own page.
LOOPBACK_BASE_URL = "http://127.0.0.1"

# ...and from this machine. The trust boundary judges the socket peer as well
# as the Host header, because a header is the client's to choose. Starlette's
# TestClient otherwise reports its peer as "testclient", which is not an
# address and so, correctly, not loopback.
LOOPBACK_CLIENT = ("127.0.0.1", 50000)
