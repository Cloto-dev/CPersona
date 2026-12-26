"""Serve the dashboard on the loopback interface.

Who can read it:

- It listens on the loopback addresses only, 127.0.0.1 and ::1 at the same port
  (``listen.loopback``), so another machine cannot connect, and no other program
  takes the ::1 side, where a browser looks the page's name up first. On Windows
  each socket takes the port for itself (bug-985): a socket that allows another
  to share its address and port is shared there, even with another account.
- The data is behind a token made for each start. The page is opened at
  ``http://<label>.localhost:<port>/#t=<token>``: the part after ``#`` is never
  sent to a server, so the token is not in a request line, a log or a Referer. The
  page keeps it for the tab and sends it as ``Authorization: Bearer``; without it
  the JSON endpoints answer 401. Another program or user on the same machine can
  reach the port, but not the data. Nor is the address on a command line, which
  other accounts can read: a browser started for it is given a page only its owner
  can read, which sends it on (``browser_address``).
- The page is served only at a host name made for each start (``<label>``, 128
  random bits, under ``localhost``, which browsers send to the loopback address).
  A browser keeps a page's storage and service workers per origin, so nothing a
  program left at an address before this start (a service worker that reads the
  token, say) reaches this page. Scripts may also send the token to
  ``127.0.0.1:<port>``, which answers the data but not the page.
- The Host header must name one of those and this port. A web page cannot then
  read the data by pointing its own host name at 127.0.0.1 (DNS rebinding).
- Only GET is answered, and the page loads nothing from anywhere else (the CSP).
  It cannot be installed as an app, and sets no cookie: cookies are not kept apart
  by port (RFC 6265 section 8.5), so every program on the machine would be sent one.

- Before each request the page asks this server to prove the key it gave the
  page (``PageKey``), so a tab left open after it stops sends nothing to a
  program that took the port since.

The page, its script and its style carry no data, so they are served without the token.
"""

import base64
import contextlib
import hashlib
import hmac
import html
import json
import os
import secrets
import socket
import sqlite3
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from cpersona import recall_log
from cpersona._vendored_mcp_common import listen
from cpersona.dashboard import graph, overall, store

HOST = "127.0.0.1"
#: How long the page that sends a browser on to the dashboard is kept.
FORWARD_SECONDS = 60

_STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/tokens.css": ("tokens.css", "text/css; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    # What installing the page as an app needs: the manifest, a service worker that
    # keeps nothing, and the icons. They carry no data, so they need no token.
    # Only an https address offers the first two (static_files).
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/icons/icon.svg": ("icons/icon.svg", "image/svg+xml"),
    "/icons/icon-192.png": ("icons/icon-192.png", "image/png"),
    "/icons/icon-512.png": ("icons/icon-512.png", "image/png"),
    "/icons/icon-maskable-512.png": ("icons/icon-maskable-512.png", "image/png"),
    "/icons/apple-touch-icon.png": ("icons/apple-touch-icon.png", "image/png"),
}

_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; manifest-src 'self'; worker-src 'self'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
}


#: What only an installable page serves. bug-986: a page whose address another
#: program may hold between two of its visits would leave that program's service
#: worker in charge of it, and an installed page reopens that address.
_INSTALLING = ("/manifest.webmanifest", "/sw.js")
#: The page's link to its manifest, which also tells the script to register the worker.
_MANIFEST_LINK = b'<link rel="manifest" href="manifest.webmanifest">\n'


def _static(name: str) -> bytes:
    return resources.files("cpersona.dashboard").joinpath("static", name).read_bytes()


def static_files(installable: bool) -> dict[str, tuple[str, str]]:
    """The files a dashboard serves without a session: with what installing the page
    needs only when ``installable`` (an https address)."""
    return _STATIC if installable else {k: v for k, v in _STATIC.items() if k not in _INSTALLING}


def static_body(name: str, installable: bool) -> bytes:
    """A static file's bytes: the page without its manifest link unless ``installable``."""
    body = _static(name)
    if name == "index.html" and not installable:
        body = body.replace(_MANIFEST_LINK, b"")
    return body


class PageKey:
    """A key a server gives the pages it signs in with a session held in the tab,
    made for each start, so a page can tell that server from a program that took
    its address after it stopped.

    The page asks for its key once per load, with its session (``/api/key``), and
    keeps it in memory only. Each holder of sessions (a client of the server) has a
    key of its own, named by an id that tells nothing about it (``kid``), so one
    client cannot answer another's proofs. Before each request the page sends the
    id and a nonce to ``/api/proof``, without the session, and sends nothing more
    unless the answer is ``proof(kid, nonce)``; it also seals what it keeps in the
    tab's storage with a key derived from its own, so a page another program serves
    at the address cannot read it. A proof needs no session: it tells nothing about
    the key, and only a page that has the key can check it.
    """

    #: Labels the proof's input, so no proof is the seal key the page derives.
    DOMAIN = b"cpersona-dashboard-proof-v1"
    #: The longest nonce, or key id, a page sends.
    NONCE_MAX = 64

    def __init__(self) -> None:
        self._master = secrets.token_bytes(32)

    def _mac(self, label: bytes, value: str) -> bytes:
        return hmac.new(self._master, label + b"\0" + value.encode(), hashlib.sha256).digest()

    def _key(self, kid: str) -> bytes:
        return self._mac(b"cpersona-dashboard-page-v1", kid)

    def given(self, holder: str = "") -> dict:
        """``/api/key``: the key id and the key of ``holder``'s pages, the same for
        each of its sessions while this server runs (a reload opens what it sealed)."""
        kid = _b64(self._mac(b"cpersona-dashboard-kid-v1", holder))[:22]
        return {"kid": kid, "key": _b64(self._key(kid))}

    def proof(self, kid: str, nonce: str) -> str | None:
        """The answer to a page's nonce, or None for an empty, long or non-ASCII one."""
        if not all(v and len(v) <= self.NONCE_MAX and v.isascii() for v in (kid, nonce)):
            return None
        return _b64(hmac.new(self._key(kid), self.DOMAIN + b"\0" + nonce.encode(), hashlib.sha256).digest())

    def answer(self, q: dict) -> tuple[int, dict]:
        """``/api/proof``: the proof of the nonce in ``n`` under the key named ``k``, or 400."""
        proof = self.proof(q.get("k", ""), q.get("n", ""))
        if proof is None:
            return _err(400, "Send a key id as k and a nonce as n, each of 1 to 64 ASCII characters.")
        return 200, {"proof": proof}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _err(code: int, message: str) -> tuple[int, dict]:
    """A refused data request: its status and the error the page shows."""
    return code, {"ok": False, "error": message}


#: The data requests that read or draw the whole of what a viewer sees.
HEAVY_ROUTES = frozenset({"/api/overview", "/api/state", "/api/search", "/api/graph", "/api/map"})
#: Heavy requests this process computes at once; the others wait for a turn.
HEAVY_AT_ONCE = 2
#: How long a heavy request waits for a turn before it is refused with 429.
HEAVY_WAIT_SECONDS = 15.0

_heavy_turns = threading.BoundedSemaphore(HEAVY_AT_ONCE)
_flights_lock = threading.Lock()
# (viewer, route, query) -> the request being answered for it
_flights: dict[tuple, "_Flight"] = {}


class _Flight:
    """A heavy request being answered, whose answer identical requests share."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: tuple[int, object] | None = None
        self.error: BaseException | None = None


def answer(db_path: str, route: str, q: dict, name: str, scope=None) -> tuple[int, object]:
    """One data request: (status, JSON value). Shared by the loopback server and
    the remote one, so both answer every route the same way.

    ``scope`` narrows the connection to one viewer's agents (remote only), and keys
    the caches of computed pictures so they are never shared across viewers.

    bug-1070: a heavy request (``HEAVY_ROUTES``) was computed as often as it was
    asked, all at once, so a viewer could keep every core of the server busy by
    asking. Now at most ``HEAVY_AT_ONCE`` are computed at a time in this process, a
    request that finds no turn within ``HEAVY_WAIT_SECONDS`` is refused, and a
    request asked again while it is being answered, by the same viewer with the same
    query, waits for that answer instead of computing its own.
    """
    if route not in HEAVY_ROUTES:
        return _answer(db_path, route, q, name, scope)
    at = (_viewer(db_path, scope), route, tuple(sorted(q.items())))
    with _flights_lock:
        flight = _flights.get(at)
        leads = flight is None
        if leads:
            flight = _flights[at] = _Flight()
    if not leads:
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        return flight.result
    try:
        if not _heavy_turns.acquire(timeout=HEAVY_WAIT_SECONDS):
            flight.result = _err(429, "The dashboard is busy with other large requests; ask again in a moment.")
        else:
            try:
                flight.result = _answer(db_path, route, q, name, scope)
            finally:
                _heavy_turns.release()
    except BaseException as e:
        flight.error = e
        raise
    finally:
        with _flights_lock:
            _flights.pop(at, None)
        flight.done.set()
    return flight.result


def _viewer(db_path: str, scope) -> str:
    """What names a viewer's view of the store, in the caches and among the requests
    being answered: the store, and the viewer's scope when it is narrowed."""
    return db_path if scope is None else f"{db_path}#scope={scope.key}"


def _recalls(conn: sqlite3.Connection, db_path: str, scope, q: dict) -> dict:
    """The logged recalls; with ``kind``, a page of them and the writes by time.

    A request that names no kind, or recalls from the first, is answered as it was
    before writes were kept: the dashboard's own page asks that way.
    """
    kind = q.get("kind", "recall")
    if kind not in recall_log.KINDS:
        raise ValueError(f"kind is one of {', '.join(recall_log.KINDS)}")
    limit, agent = int(q.get("limit", 50)), q.get("agent", "")
    tools = tuple(tool for tool in q.get("tool", "").split(",") if tool)
    if kind == "recall" and not q.get("before"):
        return store.recalls(db_path, scope, q.get("q", ""), limit, int(q.get("offset", 0)), agent, tools)
    return recall_log.history(
        db_path, scope, lambda of, record_id: store._describe(conn, of, record_id),
        kind=kind, agent=agent, tools=tools, query=q.get("q", ""), before=q.get("before", ""), limit=limit,
    )


def _answer(db_path: str, route: str, q: dict, name: str, scope=None) -> tuple[int, object]:
    """``answer``, computed."""
    key = _viewer(db_path, scope)
    try:
        path = json.loads(q.get("path") or "[]")
        if not isinstance(path, list):
            raise ValueError("path is a list")
        conn = store.open_store(db_path)
    except store.StoreError as e:
        # A remote viewer is told what happened, not where the file is on the server.
        return _err(409, str(e) if scope is None else "The store cannot be read by this dashboard.")
    except ValueError as e:
        return _err(400, str(e))
    try:
        if scope is not None:
            scope.apply(conn)
        with conn:
            if route == "/api/overview":
                out = store.overview(conn, name)
                graph.warm(db_path, key, scope)
            elif route == "/api/tree":
                out = store.tree(conn, path)
            elif route == "/api/memories":
                out = store.memories(
                    conn, q.get("q", ""), path, q.get("month", ""), int(q.get("limit", 50)), int(q.get("offset", 0))
                )
            elif route == "/api/search":
                out = store.search(
                    conn, q.get("q", ""), q.get("case") == "1", q.get("sort", "new"),
                    int(q.get("limit", 50)), int(q.get("offset", 0)),
                )
            elif route == "/api/memory":
                out = store.memory(conn, int(q.get("id", 0)))
                if out is None:
                    return _err(404, "No memory with that id.")
            elif route == "/api/episodes":
                out = store.episodes(conn, q.get("q", ""), int(q.get("limit", 50)), int(q.get("offset", 0)))
            elif route == "/api/episode":
                out = store.episode(conn, int(q.get("id", 0)), q.get("part", ""), int(q.get("offset", 0)))
                if out is None:
                    return _err(404, "No episode with that id.")
            elif route == "/api/entities":
                out = store.entities(conn, q.get("q", ""), int(q.get("limit", 50)), int(q.get("offset", 0)))
            elif route == "/api/entity":
                out = store.entity(conn, int(q.get("id", 0)), q.get("part", ""), int(q.get("offset", 0)))
                if out is None:
                    return _err(404, "No entity with that id.")
            elif route == "/api/state":
                out = store.state(conn, db_path, scope)
            elif route == "/api/profiles":
                out = store.profiles(conn, q.get("agent", ""))
            elif route == "/api/recalls":
                out = _recalls(conn, db_path, scope, q)
            elif route == "/api/recall":
                out = store.recall(conn, db_path, scope, int(q.get("id", 0)))
                if out is None:
                    return _err(404, "No logged recall with that id.")
            elif route == "/api/graph" and q.get("around"):
                out = graph.around(conn, key, int(q["around"]), int(q.get("hops", graph.DEFAULT_HOPS)))
                if out is None:
                    return _err(404, "No memory with that id.")
            elif route == "/api/graph" and q.get("cluster_of"):
                out = overall.cluster_of(conn, key, int(q["cluster_of"]))
                if out is None:
                    return _err(404, "That memory is in no group.")
            elif route == "/api/graph" and q.get("entity"):
                out = graph.mentioning(conn, int(q["entity"]))
                if out is None:
                    return _err(404, "No entity with that id.")
            elif route == "/api/graph":
                out = graph.folder_picture(conn, db_path, key, scope, path, q.get("month", ""))
            elif route == "/api/map":
                lens = q.get("lens", "tree")
                if lens == "tree":
                    out = overall.tree(conn)
                elif lens == "entities":
                    out = overall.entities(conn)
                elif lens == "clusters":
                    out = overall.clusters(conn, key)
                else:
                    raise ValueError(f"lens is one of {', '.join(overall.LENSES)}")
            else:
                return _err(404, "not found")
    except (ValueError, OverflowError) as e:
        # OverflowError: a number too large for SQLite, given as an id or an offset.
        return _err(400, str(e))
    except sqlite3.Error as e:
        return _err(500, f"The database could not be read: {e}" if scope is None else "The database could not be read.")
    finally:
        conn.close()
    return 200, out


def make_handler(
    db_path: str,
    token: str,
    port_ref: list[int],
    health: Callable[[], dict] | None = None,
    label: str = "",
) -> type[BaseHTTPRequestHandler]:
    """A request handler bound to one database and one token.

    ``port_ref`` holds the listening port, filled in once the socket is bound
    (the port may be chosen by the OS), so the Host check knows it. ``label`` is the
    host name made for this start (``<label>.localhost``), the only one the page is
    served at; the data is also answered at the loopback address.

    ``health`` reports the store's health. Only the running server can judge it
    (whether a long record should have nodes depends on the embedding server's
    token counts, and whether a missing vector is wrong depends on its settings):
    a dashboard with none says so on ``/api/health``.
    """
    name = Path(db_path).name
    static = static_files(installable=False)
    page = PageKey()

    class Handler(BaseHTTPRequestHandler):
        server_version = "cpersona-dashboard"
        sys_version = ""

        def log_message(self, format, *args):  # noqa: A002 - the stdlib's name
            pass  # a request log would print the paths people looked at

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in _HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, value) -> None:
            self._send(code, json.dumps(value).encode(), "application/json")

        def _host(self) -> str:
            """Which of its names the request is sent to: "page" (the name made for
            this start), "loopback", or "" for any other."""
            port = port_ref[0]
            host = self.headers.get("Host", "").lower()
            if label and host == f"{label}.localhost:{port}":
                return "page"
            return "loopback" if host in (f"{HOST}:{port}", f"localhost:{port}", f"[::1]:{port}") else ""

        def _token_ok(self) -> bool:
            given = self.headers.get("Authorization", "")
            return hmac.compare_digest(given.encode(), f"Bearer {token}".encode())

        def do_GET(self):  # noqa: N802 - the stdlib's name
            host = self._host()
            if not host:
                return self._json(
                    421,
                    {
                        "error": "This dashboard answers only on its own loopback address."
                    },
                )
            url = urlparse(self.path)
            if url.path in static:
                if host != "page":
                    # bug-967: at the loopback address, a service worker left by a
                    # program that held the port before would run this page.
                    return self._json(421, {"error": "Open the dashboard at the address it printed."})
                file, ctype = static[url.path]
                return self._send(200, static_body(file, installable=False), ctype)
            if not url.path.startswith("/api/"):
                return self._json(404, {"error": "not found"})
            if url.path == "/api/proof":
                return self._json(*page.answer({k: v[0] for k, v in parse_qs(url.query).items()}))
            if not self._token_ok():
                return self._json(
                    401, {"error": "Open the dashboard from the address it printed."}
                )
            if url.path == "/api/health":
                if health is None:
                    return self._json(
                        404,
                        {
                            "error": "Store health is shown when an agent opens the dashboard."
                        },
                    )
                try:
                    return self._json(200, health())
                except Exception as e:  # noqa: BLE001 - reported to the page, not raised
                    return self._json(
                        502, {"error": f"The health check did not finish: {e}"}
                    )
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            code, out = (200, page.given()) if url.path == "/api/key" else answer(db_path, url.path, q, name)
            return self._json(code, out)

        def _refuse(self):
            self._json(405, {"error": "This dashboard only reads."})

        do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    return Handler


def page_label() -> str:
    """A host label made for one start of a dashboard: 128 random bits, in hex.
    bug-967: the page's origin is new with each start, so a service worker or a
    cached file another program left at an earlier address never runs the page."""
    return secrets.token_hex(16)


class _Server(ThreadingHTTPServer):
    """The dashboard's server, on a socket ``cpersona._vendored_mcp_common.listen`` bound: on Windows
    that socket takes its port for itself (bug-985). Its partner serves the same
    port on ::1, which a browser tries first for the page's name."""

    daemon_threads = True

    def __init__(self, sock: socket.socket, handler, partner: "_Server | None" = None):
        self.address_family = sock.family
        super().__init__(sock.getsockname()[:2], handler, bind_and_activate=False)
        self.socket.close()
        self.socket = sock
        self.server_address = sock.getsockname()
        self.server_port = self.server_address[1]
        self.partner = partner
        self._partner_thread: threading.Thread | None = None

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        if self.partner is not None:
            self._partner_thread = threading.Thread(
                target=self.partner.serve_forever, args=(poll_interval,), name="cpersona-dashboard-v6", daemon=True
            )
            self._partner_thread.start()
        super().serve_forever(poll_interval)

    def shutdown(self) -> None:
        # This server's loop first: once it has ended, it has started its partner's,
        # whose own shutdown would otherwise wait for a loop that never runs.
        super().shutdown()
        if self._partner_thread is not None:
            self.partner.shutdown()

    def server_close(self) -> None:
        if self.partner is not None:
            self.partner.server_close()
        super().server_close()


def _remove(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


_FORWARD_PREFIX = "cpersona-dashboard-"


def _sweep(now: float | None = None) -> None:
    """Remove the forwarding pages that earlier commands left. A command that exits
    once the browser is open cannot wait FORWARD_SECONDS to remove its own; only
    this user's own files, older than that, are removed."""
    now = time.time() if now is None else now
    uid = os.getuid() if hasattr(os, "getuid") else None
    with contextlib.suppress(OSError), os.scandir(tempfile.gettempdir()) as entries:
        for entry in entries:
            if not (entry.name.startswith(_FORWARD_PREFIX) and entry.name.endswith(".html")):
                continue
            with contextlib.suppress(OSError):
                info = entry.stat(follow_symlinks=False)
                mine = uid is None or info.st_uid == uid
                if stat.S_ISREG(info.st_mode) and mine and now - info.st_mtime > FORWARD_SECONDS:
                    os.remove(entry.path)


def browser_address(url: str) -> str:
    """What to give a browser so it opens ``url``.

    bug-918: on Linux the browser, and xdg-open before it, is started with what it
    opens as an argument, and other accounts can read a process's arguments, so the
    token or code in ``url`` must not be one. It is given instead the address of a
    page only its owner can read, which sends it on to ``url``; the page is removed
    after FORWARD_SECONDS. When the page cannot be written, the browser gets the
    address without its secret, and the person opens the one printed or returned."""
    target = html.escape(url, quote=True)
    _sweep()
    try:
        fd, page = tempfile.mkstemp(prefix=_FORWARD_PREFIX, suffix=".html")  # owner-only
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(
                '<!doctype html><meta charset="utf-8">'
                f'<meta http-equiv="refresh" content="0;url={target}">'
                f'<title>CPersona dashboard</title><a href="{target}">Open the dashboard</a>\n'
            )
    except OSError:
        return url.partition("#")[0]
    timer = threading.Timer(FORWARD_SECONDS, _remove, (page,))
    timer.daemon = True
    timer.start()
    return Path(page).as_uri()


def make_server(
    db_path: str,
    token: str | None = None,
    health: Callable[[], dict] | None = None,
) -> tuple[ThreadingHTTPServer, str]:
    """Bind the dashboard; returns the server and the address to open (with its token).

    It listens on a port the system picks, on 127.0.0.1 and on ::1 (cpersona/_vendored_mcp_common/listen.py):
    the page's name, ``<label>.localhost``, is looked up on ::1 first. Raises OSError
    when that port cannot be held on ::1."""
    token = token or secrets.token_urlsafe(32)
    label = page_label()
    socks, serves_page = listen.loopback()
    if not serves_page:
        for sock in socks:
            sock.close()
        raise OSError("no port could be held on both 127.0.0.1 and ::1")
    port_ref = [socks[0].getsockname()[1]]
    handler = make_handler(db_path, token, port_ref, health, label)
    partner = _Server(socks[1], handler) if len(socks) > 1 else None
    server = _Server(socks[0], handler, partner)
    return server, f"http://{label}.localhost:{port_ref[0]}/#t={token}"
