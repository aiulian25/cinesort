"""The trust boundary in front of the filesystem API.

Every endpoint in this app is an authority over somebody's files: browse
enumerates directories, scan reads them, rename moves them, settings holds API
keys, history can undo work. Until now the only thing between that authority
and the network was the hope that the network was friendly — no identity, no
Origin check, no Host check. A page on any site the user happened to be
visiting could POST a rename to 127.0.0.1, and a published Docker port handed
the whole thing to the LAN.

Three rules, checked in this order:

1. **A cross-site request is refused**, whatever else it carries. That is the
   browser attack: the victim's own browser has the access, and the attacker
   only has to make it click. Same-origin requests from CineSort's own page
   are unaffected, which is every legitimate browser request there is.
2. **A configured token must match.** The desktop app generates one per launch
   and injects it for its own window, so desktop users never see it. A server
   deployment sets CINESORT_TOKEN.
3. **Without a token, loopback is served and everyone else signs in** with
   CineSort's password (app/core/login.py), which answers with a session
   token carried the same way. Loopback means the CONNECTION came from this
   machine, not that the request says so. Both are checked: the socket peer
   address (which a client cannot choose) and the Host header (which a
   browser cannot forge, so it is the DNS-rebinding defence). Deciding on
   Host alone let any non-browser client send `Host: 127.0.0.1` from anywhere
   and be treated as local.

CineSort is a single-user tool, so both tokens are capabilities — whoever
holds one is the user — and the refusals below are worded to tell that user
how to get in, not to interrogate them.
"""

import hashlib
import hmac
import ipaddress
import os
import re
from typing import Callable, Optional
from urllib.parse import urlparse

# The header the UI and the desktop shell send. A query parameter is accepted
# too, because a browser download and a curl one-liner cannot set headers —
# see token_from_request.
TOKEN_HEADER = "x-cinesort-token"
TOKEN_QUERY = "token"

# What a token reads as wherever a request line is written down.
REDACTED = "REDACTED"
# The parameter by name, after ? or &, so "tokens=" and "mytoken=" are left
# alone. Case-insensitive: "Token=" does not authenticate, but it may well be
# the secret typed with a capital, and the log is no place for that either.
_TOKEN_IN_QUERY = re.compile(rf"([?&]{TOKEN_QUERY}=)[^&#\s\"]*", re.IGNORECASE)

# Served to anyone: the app shell and its assets carry no data, and the page
# has to load before it can authenticate anything.
PUBLIC_PREFIXES = ("/static/",)
# The logo is the page's icon and the face of its sign-in screen.
PUBLIC_PATHS = frozenset({"/", "/favicon.ico", "/CineSort.png"})

# Served without a token, but only to loopback: the container's own health
# check, which must not need a secret to say "the process is up".
LOOPBACK_ONLY_PATHS = frozenset({"/api/health"})

# Where a password is exchanged for the session token. It has to answer a
# client that holds nothing yet.
SIGN_IN_PATH = "/api/login"

LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

# Set by the deployment that is authenticating in front of CineSort (a reverse
# proxy with its own auth). It lifts rule 3 only — never rule 1, and never a
# token that IS configured: with both set, the token used to be silently
# ignored, so an operator who added one "for safety" was open regardless.
ALLOW_UNAUTHENTICATED = "CINESORT_ALLOW_UNAUTHENTICATED"

# The page shows its sign-in screen on exactly this refusal (see the
# middleware in app/main.py), so it is public by name.
SIGN_IN_REQUIRED = (401, "Sign in with the CineSort password to continue.")

_BAD_TOKEN = (
    "This request carried no valid CineSort token. Open the app with "
    "#token=<your CINESORT_TOKEN>, or send it as the X-CineSort-Token header."
)

_CROSS_SITE = (
    "Refused: this request came from another site. CineSort only accepts "
    "requests from its own page."
)

_HEALTH_OFF_LOOPBACK = (
    "The health check is served to this machine only. Use the app itself to "
    "check whether CineSort is reachable."
)


# Domain separation for the readiness digest below: it proves "this process
# holds the launch token" and must never collide with the token used anywhere
# else. electron/security.js computes the same value.
INSTANCE_PREFIX = "cinesort-instance:"
INSTANCE_LENGTH = 32


def instance_id() -> str:
    """A value only a process holding this launch's token can produce.

    The desktop shell picks a free port, closes the socket, then starts the
    backend on it — so anything local can take that port in between. "Something
    answered on the port" was therefore enough to be treated as CineSort, and
    the window would have loaded a stranger's page as the application origin.
    This is what the shell checks instead. One-way, so echoing it to a loopback
    caller gives nothing away.
    """
    token = configured_token()
    if not token:
        return ""
    digest = hashlib.sha256((INSTANCE_PREFIX + token).encode("utf-8")).hexdigest()
    return digest[:INSTANCE_LENGTH]


def configured_token() -> Optional[str]:
    """The secret this instance requires, or None when none is set."""
    return (os.environ.get("CINESORT_TOKEN") or "").strip() or None


def allow_unauthenticated() -> bool:
    return os.environ.get(ALLOW_UNAUTHENTICATED, "") == "1"


def sign_in_enabled() -> bool:
    """Is the password how a remote client gets in? Not when the deployment
    manages access itself: a token (the desktop shell, an operator's own) or
    a proxy that authenticates in front."""
    return configured_token() is None and not allow_unauthenticated()


def allowed_origins() -> frozenset:
    """Extra origins to accept, for a deployment behind a reverse proxy.

    A proxy commonly rewrites Host to the backend's name while the browser
    sends the public one, which would otherwise read as cross-origin.
    """
    raw = os.environ.get("CINESORT_ALLOWED_ORIGINS", "")
    return frozenset(o.strip().rstrip("/") for o in raw.split(",") if o.strip())


def host_name(host_header: str) -> str:
    """The hostname from a Host header, without its port.

    Bracketed IPv6 keeps its brackets, so it matches LOOPBACK_NAMES as a
    browser would send it.
    """
    host = (host_header or "").strip()
    if host.startswith("["):
        closing = host.find("]")
        return host[:closing + 1].lower() if closing > 0 else host.lower()
    if host.count(":") > 1:
        # Unbracketed IPv6 ("::1"): it cannot carry a port, so splitting on the
        # colon would throw the address away and read as a foreign host.
        return host.lower()
    return host.split(":")[0].lower()


def is_loopback(host_header: str) -> bool:
    return host_name(host_header) in LOOPBACK_NAMES


def is_loopback_peer(address: Optional[str]) -> bool:
    """Did the connection itself come from this machine?

    An IPv4 client on a dual-stack socket arrives as "::ffff:127.0.0.1", which
    ipaddress does not call loopback on its own, so the embedded address is
    what is judged. Anything that is not an address at all is not loopback.
    """
    try:
        peer = ipaddress.ip_address((address or "").strip())
    except ValueError:
        return False
    mapped = getattr(peer, "ipv4_mapped", None)
    return (mapped or peer).is_loopback


def is_local(client_host: Optional[str], host_header: str) -> bool:
    """Loopback by connection AND by name. The peer address is the security
    property; the name is what keeps a rebinding page out, because its
    browser connects from 127.0.0.1 but sends the attacker's domain."""
    return is_loopback_peer(client_host) and is_loopback(host_header)


def _is_cross_site(host_header: str, origin: Optional[str],
                   sec_fetch_site: Optional[str]) -> bool:
    """Did this request come from a page that is not CineSort's own?

    Origin is the reliable signal and is sent on every cross-origin request and
    every same-origin mutation. Sec-Fetch-Site catches the form POST that
    carries no Origin at all.
    """
    if (sec_fetch_site or "").lower() == "cross-site":
        return True
    if not origin or origin == "null":
        # Absent Origin is normal for a same-origin GET and for a non-browser
        # client (curl, the desktop shell). Rules 2 and 3 cover those.
        return False
    if origin.rstrip("/") in allowed_origins():
        return False
    return urlparse(origin).netloc.lower() != (host_header or "").strip().lower()


def token_from_request(authorization: Optional[str], token_header: Optional[str],
                       token_param: Optional[str]) -> Optional[str]:
    """The token a request presented, from any of its three carriers.

    The query parameter exists because a browser download and a curl one-liner
    cannot set a header. The UI itself takes the token from the URL *fragment*,
    which is never sent to the server and so never reaches an access log.
    """
    if token_header:
        return token_header.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    if token_param:
        return token_param.strip()
    return None


def redact_token(text: str) -> str:
    """`text` with the value of any `token` query parameter replaced.

    The query carrier has to exist — the desktop shell opens the history CSV
    in the OS browser, which cannot send a header — but the access log
    records every request target verbatim, and the token is the whole of the
    access control. Measured before this: `?token=SUPERSECRET123` appeared in
    the server log as written.
    """
    return _TOKEN_IN_QUERY.sub(rf"\g<1>{REDACTED}", text)


def _same_secret(presented: Optional[str], expected: Optional[str]) -> bool:
    """compare_digest, not ==: a plain comparison returns as soon as two bytes
    differ, which leaks the prefix to anyone who can time it. As bytes,
    because compare_digest refuses a non-ASCII str and a header can carry one."""
    if not presented or not expected:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def check_request(path: str, host: str, origin: Optional[str] = None,
                  sec_fetch_site: Optional[str] = None,
                  authorization: Optional[str] = None,
                  token_header: Optional[str] = None,
                  token_param: Optional[str] = None,
                  client_host: Optional[str] = None,
                  session: Callable[[], Optional[str]] = lambda: None):
    """None when the request may proceed, else (status_code, explanation).

    `client_host` is the socket peer address. Absent, nothing is local.
    `session` yields the token a signed-in page holds; it is only called for
    a request that has no other way in.
    """
    if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
        return None

    if _is_cross_site(host, origin, sec_fetch_site):
        return 403, _CROSS_SITE

    if path in LOOPBACK_ONLY_PATHS:
        return None if is_local(client_host, host) else (403, _HEALTH_OFF_LOOPBACK)

    presented = token_from_request(authorization, token_header, token_param)
    required = configured_token()
    if required is not None:
        return None if _same_secret(presented, required) else (401, _BAD_TOKEN)

    if allow_unauthenticated():
        return None

    if is_local(client_host, host):
        return None

    if _same_secret(presented, session()):
        return None
    if path == SIGN_IN_PATH:
        return None
    return SIGN_IN_REQUIRED
