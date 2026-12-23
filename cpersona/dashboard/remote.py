"""The dashboard served by the HTTP transport, for a server people reach remotely.

Off unless ``CPERSONA_DASHBOARD_REMOTE`` is set. Who can read it:

- A browser carries no bearer token, so the first visit opens from a link the
  ``open_dashboard`` tool returns to an authenticated MCP caller. The link carries a
  code after the "#", which a browser never sends in a request line, so it is in no
  access log and no Referer. The page sends it once, in a header, and gets a session
  cookie for it (HttpOnly, Secure, SameSite=Strict, scoped to the dashboard's path).
  The code works once, within ``LINK_SECONDS``.
- The session is the cookie itself, signed by the server: it names the client the
  link was made for and when it ends. It lasts ``SESSION_SECONDS`` and is renewed
  while it is used, so a bookmark of the page keeps working, and it outlives a
  restart. Its signature also covers the client's current bearer token, so replacing
  that token ends every session it opened; removing the client from the ACL ends
  them too. bug-961: a client with no static token (one an identity provider
  asserts) gets no link session, since there would be nothing to bind it to.
- A person who signs in through an identity provider signs in on the page instead
  (``sign_in``, when the access table has a ``dashboard_sign_in`` section): the
  session is kept on the server and ends when the provider stops renewing it.
- Every request reads the client's grants as the ACL states them now, through a
  connection narrowed to the agents those grants let them read (``scope``).
- Only GET and HEAD are answered, except the POST that opens a session, and the
  page loads nothing from anywhere else.
- bug-994: a cookie is used only on an https address. Cookies are not kept apart
  by port (RFC 6265 section 8.5), so on a plain-http one such as
  ``http://127.0.0.1:<port>`` every program on the machine would be sent it. There
  the session is a token the page holds for its tab and sends in a header
  (:class:`HeaderDoor`), signed with a key made for this process, and lasting
  ``HEADER_SESSION_SECONDS``.

The same app serves the local service's dashboard (``loopback``), with that
service's own door.

The signing key is ``CPERSONA_DASHBOARD_SESSION_KEY`` when set, else a file beside
the store made on first use (owner-only). Deleting that file ends every session.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable
from urllib.parse import parse_qs

from cpersona import acl
from cpersona._vendored_mcp_common import fileperms
from cpersona.dashboard import api, sign_in, web
from cpersona.dashboard.scope import Scope

logger = logging.getLogger(__name__)

PREFIX = "/dashboard"
LINK_SECONDS = 600
SESSION_SECONDS = 30 * 86400
#: How long a session held in a tab lasts (a header token, on a plain-http address
#: or on the local service), renewed while it is used.
HEADER_SESSION_SECONDS = 8 * 3600
#: The response header that carries a renewed header token.
RENEWED_HEADER = "x-dashboard-session"
COOKIE = "cp_dash"
#: Codes held at most for one client; past it that client's oldest goes first.
#: Counted per client so that one client asking for links again and again pushes
#: out only its own, never another viewer's. The clients are the ones the operator
#: configured, so the whole is bounded too.
MAX_PER_OWNER = 20
_VERSION = "v1"
_DOMAIN = b"cpersona-dashboard-session"

_lock = threading.Lock()
# When a failed sign-in was last logged at warning: anyone can send the requests
# that fail, so the log is not theirs to fill.
_sign_in_warned = [0.0]


def _sign_in_failure(message: str, e: Exception) -> None:
    now = time.monotonic()
    if now - _sign_in_warned[0] >= 60:
        _sign_in_warned[0] = now
        logger.warning(message + " (further failures within a minute are logged at debug)", e)
    else:
        logger.debug(message, e)
# code -> (expiry, owner)
_links: dict[str, tuple[float, str]] = {}
_key: bytes | None = None
# The key file _key came from and its state then; None while _key is the setting's.
_key_file: tuple[str, tuple | None] | None = None


def _prune(now: float, owner: str) -> None:
    for k in [k for k, (until, _o) in _links.items() if until <= now]:
        del _links[k]
    mine = [k for k, (_u, o) in _links.items() if o == owner]
    for k in mine[: max(0, len(mine) - MAX_PER_OWNER + 1)]:
        del _links[k]


def issue_link(owner: str = "") -> str:
    """A code that opens one session for ``owner``, once, within LINK_SECONDS.

    ``owner`` names the client that asked for it (empty without an ACL).
    """
    code = secrets.token_urlsafe(24)
    now = time.time()
    with _lock:
        _prune(now, owner)
        _links[code] = (now + LINK_SECONDS, owner)
    return code


def clear() -> None:
    global _key, _key_file
    with _lock:
        _links.clear()
        _key = None
        _key_file = None


def key_path(db_path: str) -> str:
    """The file beside the store that holds the session and proof key."""
    stem = os.path.splitext(os.path.basename(db_path))[0] or "cpersona"
    # bug-981: "~" expanded, as the dashboard expands it to open the store.
    return os.path.join(os.path.dirname(os.path.abspath(os.path.expanduser(db_path))), f"{stem}-dashboard.key")


def _file_state(path: str) -> tuple | None:
    """What the key file is now, to tell whether it changed; None when it is absent."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_size, st.st_mtime_ns)


def _signing_key(db_path: str) -> bytes:
    """The key sessions are signed with: the setting, else the key file, made once.

    The file is looked at on every use, so deleting or replacing it ends every
    session while the server runs.
    """
    global _key, _key_file
    if _key is not None and _key_file is None:
        return _key
    from cpersona import config

    if config.DASHBOARD_SESSION_KEY:
        _key = hashlib.sha256(config.DASHBOARD_SESSION_KEY.encode()).digest()
        _key_file = None
        return _key
    path = key_path(db_path)
    with _lock:
        # bug-915: the key held is reused only while the file is the one it was
        # read from. Its state is taken before the read, so a change during the
        # read is seen on the next use.
        seen = _file_state(path)
        if _key is not None and _key_file == (path, seen):
            return _key
        try:
            # Made owner-only and never replaced: an existing key file is the one in use.
            if fileperms.create_private(path):
                with fileperms.open_private(path, "w") as f:
                    f.write(secrets.token_hex(32) + "\n")
            # bug-916: an existing file is the one in use only when it is this
            # user's own private regular file, not whatever the name leads to.
            text = fileperms.read_private(path).strip()
            if len(text) < 32:
                raise ValueError(f"{path} holds no key")
            _key = hashlib.sha256(text.encode()).digest()
        except (OSError, ValueError) as e:
            # Sessions still work, but end when the process does.
            logger.warning("dashboard sessions will not outlive this process: %s", e)
            _key = secrets.token_bytes(32)
        _key_file = (path, seen)
        return _key


def _credential(owner: str, bearer: str) -> bytes | None:
    """What a session of ``owner`` is bound to now, or None when ``owner`` may not
    open one: the client's static tokens under an ACL, the server's token without."""
    config = acl.active_config()
    if config is None:
        return bearer.encode() if owner == "" else None
    if owner not in config.grants_by_client or owner in config.per_subject_clients:
        return None
    tokens = sorted(t for t, c in config.token_entries if c == owner)
    if not tokens:
        # bug-961: a client with no static token is one an identity provider
        # asserts. A session bound to nothing but its name would outlive the
        # provider's refusal of the person, so such a client signs in on the page.
        return None
    return "\0".join(tokens).encode()


def link_opens(owner: str, bearer: str = "") -> bool:
    """Whether a link made for ``owner`` would open a session."""
    return _credential(owner, bearer) is not None


def _viewer(owner: str) -> Scope:
    config = acl.active_config()
    return Scope(None) if config is None else Scope(config.grants_by_client.get(owner, {}))


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(key: bytes, owner: str, until: int, credential: bytes) -> str:
    material = b"\0".join(
        (_DOMAIN, _VERSION.encode(), owner.encode(), str(until).encode(), hashlib.sha256(credential).digest())
    )
    return _b64(hmac.new(key, material, hashlib.sha256).digest())


def _sign(db_path: str, owner: str, until: int, bearer: str, key: bytes | None = None) -> str | None:
    credential = _credential(owner, bearer)
    if credential is None:
        return None
    key = key or _signing_key(db_path)
    return f"{_VERSION}.{_b64(owner.encode())}.{until}.{_mac(key, owner, until, credential)}"


def redeem(
    code: str, db_path: str, bearer: str = "", key: bytes | None = None, seconds: int = SESSION_SECONDS
) -> str | None:
    """The session value a code opens, or None for a code unknown, used or expired,
    or for a client that may no longer open one. ``key`` signs it instead of the
    store's key (a header token's sessions end with the process), and the session
    lasts ``seconds``."""
    now = time.time()
    with _lock:
        held = _links.pop(code, None)
    if held is None or held[0] <= now:
        return None
    return _sign(db_path, held[1], int(now) + seconds, bearer, key)


def session(
    value: str, db_path: str, bearer: str = "", key: bytes | None = None, seconds: int = SESSION_SECONDS
) -> tuple[Scope, str | None] | None:
    """The viewer a cookie stands for, and a renewed cookie value once half of it
    has passed (else None); None for a cookie that is forged, expired, or bound to a
    token or a client that is gone."""
    try:
        version, owner_b64, until_text, mac = value.split(".")
        if version != _VERSION:
            return None
        owner = _unb64(owner_b64).decode()
        # The owner as the server wrote it: the decoder drops padding and
        # characters outside its alphabet, giving one session several spellings.
        if _b64(owner.encode()) != owner_b64:
            return None
        # Digits only, without a leading zero, and few: int() would also take a
        # sign, "_", spaces and zeros, giving one session several spellings.
        if not (until_text.isascii() and until_text.isdigit()) or until_text.startswith("0") or len(until_text) > 12:
            return None
        until = int(until_text)
    except ValueError:
        return None
    credential = _credential(owner, bearer)
    if credential is None:
        return None
    if not hmac.compare_digest(mac.encode(), _mac(key or _signing_key(db_path), owner, until, credential).encode()):
        return None
    now = time.time()
    if until <= now:
        return None
    renewed = None
    if until - now < seconds / 2:
        renewed = _sign(db_path, owner, int(now) + seconds, bearer, key)
    return _viewer(owner), renewed


def _set_cookie(value: str, seconds: int) -> tuple[bytes, bytes]:
    return (
        b"set-cookie",
        f"{COOKIE}={value}; Path={PREFIX}/; Max-Age={seconds}; HttpOnly; Secure; SameSite=Strict".encode(),
    )


def _set_login_cookie(value: str, seconds: int) -> tuple[bytes, bytes]:
    # Lax, not Strict: the browser comes back from the provider's site, and a
    # Strict cookie is not sent on a navigation another site starts.
    return (
        b"set-cookie",
        f"{sign_in.LOGIN_COOKIE}={value}; Path={PREFIX}/callback; Max-Age={seconds}; HttpOnly; Secure; SameSite=Lax".encode(),
    )


def _cookie(headers: list, name: str = COOKIE) -> str:
    """The value of the cookie ``name``, or "" when there is none or more than one.

    Two cookies of this name mean one was set from elsewhere (a sibling host, a
    narrower path), and which of them the browser sent first is not ours to trust.
    """
    found = []
    for header, value in headers:
        if header == b"cookie":
            for part in value.decode("latin-1").split(";"):
                k, _, v = part.strip().partition("=")
                if k == name:
                    found.append(v)
    return found[0] if len(found) == 1 else ""


class HeaderDoor:
    """Sessions held in the tab and sent in a header, for a plain-http address.

    The code is redeemed as the cookie's is, so a session is bound to its client
    the same way, but the value goes back to the page in the answer instead of a
    cookie, and is signed with a key made for this process: it opens nothing once
    the server stops, and lasts ``HEADER_SESSION_SECONDS``.
    """

    seconds = HEADER_SESSION_SECONDS

    def __init__(self, db_path: str, bearer: str = ""):
        self.db_path = db_path
        self.bearer = bearer
        self.key = secrets.token_bytes(32)
        self.page = web.PageKey()

    def redeem(self, code: str) -> str | None:
        return redeem(code, self.db_path, self.bearer, key=self.key, seconds=self.seconds)

    def session(self, value: str) -> tuple[Scope, str | None] | None:
        return session(value, self.db_path, self.bearer, key=self.key, seconds=self.seconds)

    def holder(self, value: str) -> str:
        """Whose a valid session is: the client it was opened for. Each client's pages
        get a page key of their own, so one client cannot answer another's proofs."""
        return _unb64(value.split(".")[1]).decode()


def _header(headers: list, name: bytes) -> str:
    for k, v in headers:
        if k == name:
            return v.decode("latin-1")
    return ""


def _same_origin(headers: list, origins: frozenset[str]) -> bool:
    """Whether a request to open a session comes from this dashboard's page, or
    from no page.

    A browser says where a request comes from in Sec-Fetch-Site, worked out from
    the page's address and the request's (so a proxy that rewrites Host does not
    change it), and in Origin on a POST. A request a page on another site makes is
    refused. A client that is not a browser sends neither. ``origins`` are the
    addresses the page is served at, besides the one the request names as its Host."""
    site = _header(headers, b"sec-fetch-site")
    if site and site != "same-origin":
        return False
    origin = _header(headers, b"origin").lower()
    if not origin:
        return True
    host = _header(headers, b"host").lower()
    return origin in origins or origin in (f"http://{host}", f"https://{host}")


def _bearer(headers: list) -> str:
    scheme, _, value = _header(headers, b"authorization").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def make_app(
    db_path: str,
    health: Callable[[asyncio.AbstractEventLoop], Callable[[], dict]] | None = None,
    bearer: str = "",
    door=None,
    again: str = "Ask your agent to open the dashboard again.",
    origins: frozenset[str] = frozenset(),
    signing_in: "sign_in.SignIn | None" = None,
):
    """The ASGI app for ``PREFIX``; it checks its own session, not the bearer token.

    ``bearer`` is the server's token when it runs without an ACL: a session is bound
    to it as a client's is to the client's.

    ``door`` holds the sessions in a header instead of a cookie (``HeaderDoor``, or
    the local service's ``loopback.Door``): ``redeem(code)`` opens one and
    ``session(value)`` reads one. Without it the session is a cookie, which an
    https address keeps to itself; with it the page cannot be installed as an app,
    since its origin may be held by another program between two of its visits.
    ``again`` is what a request without a session is told. ``origins`` are the
    addresses the page is served at (the public address), for the check of where a
    request to open a session comes from.

    ``signing_in`` signs a person in on the page through an identity provider
    (``sign_in.SignIn``), on an https address only (a cookie session).

    ``health`` makes the store's health report for the server's running loop; the
    report waits on that loop, so it is called from a worker thread.
    """
    if door is not None:
        signing_in = None
    name = api.store_name(db_path)  # bug-861: cut at either separator
    checking = api.OneRun()  # bug-1032: one health check at a time
    static = web.static_files(installable=door is None)

    async def app(scope, receive, send):
        if scope["type"] != "http":
            # bug-1034: a websocket is refused, not left without an answer.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        head = scope.get("method") == "HEAD"
        headers = scope.get("headers", [])

        async def respond(send, code: int, body: bytes, ctype: str, extra: list | None = None) -> None:
            out = [(b"content-type", ctype.encode()), (b"content-length", str(len(body)).encode())]
            out += [(k.lower().encode(), v.encode()) for k, v in web._HEADERS.items()]
            out += extra or []
            await send({"type": "http.response.start", "status": code, "headers": out})
            # A HEAD answer states the length of the body it leaves out.
            await send({"type": "http.response.body", "body": b"" if head else body})

        async def as_json(send, code: int, value, extra: list | None = None) -> None:
            await respond(send, code, json.dumps(value).encode(), "application/json", extra)

        path = scope.get("path", "")
        # Whether the router strips the mount point or not, read the path below it.
        if path.startswith(PREFIX):
            path = path[len(PREFIX):]
        if path in ("/login", "/callback") and signing_in is not None:
            return await _sign_in_route(signing_in, path, scope, headers, send, respond, as_json)
        if path == "/api/session":
            # Opening a session uses the code up, so only a POST does it: a link or
            # an image elsewhere cannot, and a HEAD request does not.
            if scope.get("method") != "POST":
                return await as_json(send, 405, {"error": "Open a session with POST."}, [(b"allow", b"POST")])
            if not _same_origin(headers, origins):
                return await as_json(send, 403, {"error": "A session opens only from this dashboard's own page."})
            code = _header(headers, b"x-dashboard-code")
            value = redeem(code, db_path, bearer) if door is None else door.redeem(code)
            if value is None:
                return await as_json(send, 410, {"error": "This link has been used or has expired."})
            if door is None:
                return await respond(send, 204, b"", "text/plain", [_set_cookie(value, SESSION_SECONDS)])
            # bug-952: a token the page keeps for its tab, not a cookie, which a
            # browser sends to every program on the same host whatever its port.
            # What an earlier page at this address left in this browser's storage
            # is cleared as it signs in (it is not a defence: a service worker can
            # drop this header).
            return await as_json(
                send,
                200,
                {"token": value, "expires_in_seconds": door.seconds},
                [(b"clear-site-data", b'"cache", "storage"')],
            )
        if scope.get("method") not in ("GET", "HEAD"):
            return await as_json(send, 405, {"error": "This dashboard only reads."})
        if path == "/api/logout":
            # A link's session lives in the cookie or the tab, so signing out is the
            # browser dropping it; a sign-in's is also deleted here and revoked.
            if signing_in is not None and not head:
                await signing_in.end(_cookie(headers))
            return await respond(send, 204, b"", "text/plain", [_set_cookie("", 0)] if door is None else [])
        if path in static:
            file, ctype = static[path]
            return await respond(send, 200, web.static_body(file, installable=door is None), ctype)
        if not path.startswith("/api/"):
            return await as_json(send, 404, {"error": "not found"})
        q = {k: v[0] for k, v in parse_qs(scope.get("query_string", b"").decode("latin-1")).items()}
        if path == "/api/proof" and door is not None:
            # A page holding its session in the tab proves the server before it
            # sends it anything, the session included (a cookie session's https
            # address proves the server).
            return await as_json(send, *door.page.answer(q))
        if door is None:
            value = _cookie(headers)
            if signing_in is not None and value.startswith(sign_in.SESSION_PREFIX):
                try:
                    held = await signing_in.session(value)
                except sign_in.ProviderUnavailable as e:
                    logger.warning("a dashboard session could not be renewed: %s", e)
                    return await as_json(
                        send, 503, {"error": "The sign-in provider could not be reached. Try again in a moment."}
                    )
            else:
                held = session(value, db_path, bearer)
        else:
            value = _bearer(headers)
            held = door.session(value) if value else None
        if held is None:
            # The page offers to sign in where it can.
            refused = {"error": again, "sign_in": "login"} if signing_in is not None else {"error": again}
            return await as_json(send, 401, refused)
        viewer, renewed = held
        if not renewed:
            renew = []
        elif door is None:
            renew = [_set_cookie(renewed, SESSION_SECONDS)]
        else:
            renew = [(RENEWED_HEADER.encode(), renewed.encode())]
        if path == "/api/health":
            # The store's health counts records of every agent; only a viewer who
            # reads every agent sees it.
            if health is None or not viewer.everything:
                return await as_json(send, 404, {"error": "Store health is not shown here."}, renew)
            if checking.busy():
                return await as_json(send, 429, {"error": "A health check is running; ask again when it has finished."}, renew)
            try:
                out = await checking.run(api.checked(health))
            except Exception as e:  # noqa: BLE001 - reported to the page, not raised
                # bug-1032: the text may name the store's path; it goes to the server's log.
                logger.warning("the dashboard's health check did not finish: %s", e)
                return await as_json(send, 502, {"error": "The health check did not finish."}, renew)
            return await as_json(send, 200, out, renew)
        if path == "/api/key" and door is not None:
            return await as_json(send, 200, door.page.given(door.holder(value)), renew)
        code, out = await asyncio.to_thread(web.answer, db_path, path, q, name, viewer)
        return await as_json(send, code, out, renew)

    return app


async def _sign_in_route(signing_in, path, scope, headers, send, respond, as_json) -> None:
    """``/login`` sends the browser to the provider; ``/callback`` is where it comes back.

    Both are navigations, so a failure is answered by sending the browser to the
    page, which says the sign-in did not finish; the reason goes to the log only.
    """
    if scope.get("method") != "GET":
        return await as_json(send, 405, {"error": "Sign in with GET."}, [(b"allow", b"GET")])
    failed = f"{signing_in.home}#signin=failed".encode()
    if path == "/login":
        try:
            url, state = await signing_in.begin()
        except sign_in.ProviderUnavailable as e:
            _sign_in_failure("a dashboard sign-in could not start: %s", e)
            return await respond(send, 303, b"", "text/plain", [(b"location", failed)])
        return await respond(
            send, 302, b"", "text/plain", [(b"location", url.encode()), _set_login_cookie(state, sign_in.LOGIN_SECONDS)]
        )
    query = {k: v[0] for k, v in parse_qs(scope.get("query_string", b"").decode("latin-1")).items()}
    done = _set_login_cookie("", 0)
    try:
        value = await signing_in.finish(query, _cookie(headers, sign_in.LOGIN_COOKIE))
    except (sign_in.SignInFailed, sign_in.ProviderUnavailable) as e:
        _sign_in_failure("a dashboard sign-in did not finish: %s", e)
        return await respond(send, 303, b"", "text/plain", [(b"location", failed), done])
    return await respond(
        send,
        303,
        b"",
        "text/plain",
        [(b"location", signing_in.home.encode()), done, _set_cookie(value, sign_in.ABSOLUTE_SECONDS)],
    )
