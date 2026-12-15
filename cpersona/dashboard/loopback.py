"""The dashboard the local service serves, and how a browser signs in to it.

From 2.7.0a2 the store's local service serves the dashboard itself, at
``http://<label>.localhost:<port>/dashboard/``: the port is the one the service
binds for itself, and the label is 128 random bits made when it starts, so the
page's origin is new at every start. A browser keeps storage and service workers
per origin, so nothing a program left in it at an address the service held
before (a service worker that would read the sign-in code, say) reaches the page.
The service answers the page only at that name (``LocalServiceMiddleware``).

Signing in: ``cpersona dashboard`` proves the service (``service_proof``) and asks
it, with the service's token, for a link (``POST /api/v1/dashboard/link``). The
link carries a one-time code after the "#", which a browser never sends in a
request line; the page sends it once, in a header of a POST, and gets a session
token for the dashboard, which it keeps for the tab (``sessionStorage``) and
sends as ``Authorization: Bearer``. No cookie: cookies are not kept apart by port
(RFC 6265 section 8.5), so every program on 127.0.0.1 would be sent one.

The session token is not the service's token: it opens only the dashboard, which
only reads, and it lasts ``SESSION_SECONDS``, renewed while it is used. It is
signed with a key made when the service starts, so it opens nothing once the
service stops. The viewer is the store's owner, narrowed as the read API narrows
the local service's caller when an access table is configured.
"""

import base64
import hashlib
import hmac
import secrets
import threading
import time
from collections.abc import Callable

from cpersona.dashboard import remote, web
from cpersona.dashboard.scope import Scope

#: How long a link opens a session. The command line opens the browser on it at once.
LINK_SECONDS = 120
#: How long a session lasts, renewed once half of it has passed while the page is used.
SESSION_SECONDS = remote.HEADER_SESSION_SECONDS
#: Links held at most; past it the oldest goes first.
MAX_LINKS = 20
#: What a page without a session is told.
AGAIN = "Open the dashboard again with `cpersona dashboard`."
_DOMAIN = b"cpersona-dashboard-loopback-v1"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class Door:
    """One local service's dashboard sessions: its links and the key they are signed with.

    ``viewer`` says what the page may read now: everything without an access
    table, else the grants of the local service's caller, or None when it has none
    (then no session opens, and one already open reads nothing more).
    """

    seconds = SESSION_SECONDS

    def __init__(self, viewer: Callable[[], Scope | None]):
        self._viewer = viewer
        self._key = secrets.token_bytes(32)
        self.page = web.PageKey()
        self._lock = threading.Lock()
        # code -> expiry
        self._links: dict[str, float] = {}

    def issue(self) -> str:
        """A code that opens one session, once, within LINK_SECONDS."""
        code = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            for k in [k for k, until in self._links.items() if until <= now]:
                del self._links[k]
            for k in list(self._links)[: max(0, len(self._links) - MAX_LINKS + 1)]:
                del self._links[k]
            self._links[code] = now + LINK_SECONDS
        return code

    def _mac(self, until: int) -> str:
        return _b64(hmac.new(self._key, b"\0".join((_DOMAIN, str(until).encode())), hashlib.sha256).digest())

    def _sign(self, now: float) -> str:
        until = int(now) + self.seconds
        return f"{until}.{self._mac(until)}"

    def redeem(self, code: str) -> str | None:
        """The session token a code opens, or None for one unknown, used or expired."""
        now = time.time()
        with self._lock:
            until = self._links.pop(code, None)
        if until is None or until <= now or self._viewer() is None:
            return None
        return self._sign(now)

    def holder(self, value: str) -> str:
        """Whose a session is: the local service has one caller, so every page shares
        its page key."""
        return ""

    def session(self, value: str) -> tuple[Scope, str | None] | None:
        """The viewer a session token stands for, and a renewed token once half of
        it has passed (else None); None for one forged or expired."""
        until_text, _, mac = value.partition(".")
        # Digits only, without a leading zero: int() would also take a sign, "_",
        # spaces and zeros, giving one token several spellings; and few, since int()
        # refuses thousands of them.
        if not (until_text.isascii() and until_text.isdigit()) or len(until_text) > 12:
            return None
        if until_text.startswith("0"):
            return None
        until = int(until_text)
        if not hmac.compare_digest(mac.encode(), self._mac(until).encode()):
            return None
        now = time.time()
        if until <= now:
            return None
        viewer = self._viewer()
        if viewer is None:
            return None
        return viewer, (self._sign(now) if until - now < self.seconds / 2 else None)
