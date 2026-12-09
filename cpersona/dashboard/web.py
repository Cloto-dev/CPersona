"""Serve the dashboard on the loopback interface.

Who can read it:

- It listens on 127.0.0.1 only, so another machine cannot connect.
- The data is behind a token made for each start. The page is opened at
  ``http://127.0.0.1:<port>/#t=<token>``: the part after ``#`` is never sent to a
  server, so the token is not in a request line, a log or a Referer. The page keeps
  it for the tab and sends it as ``Authorization: Bearer``; without it the JSON
  endpoints answer 401. Another program or user on the same machine can reach the
  port, but not the data. Nor is the address on a command line, which other
  accounts can read: a browser started for it is given a page only its owner can
  read, which sends it on (``browser_address``).
- The Host header must name the loopback address and this port. A web page cannot
  then read the data by pointing its own host name at 127.0.0.1 (DNS rebinding).
- Only GET is answered, and the page loads nothing from anywhere else (the CSP).
- Started from the command line (``local``), it also signs a browser in the way the
  remote dashboard does: a one-time code after the "#", sent once in a header, for
  a session cookie, so the page opens again from a bookmark or a shortcut while
  the dashboard runs (the cookie ends when it stops, see ``local``). Asking
  the running dashboard for a code, or to stop, takes a proof made with the store's
  key file, which only its owner can read.

The page, its script and its style carry no data, so they are served without the token.
"""

import contextlib
import hmac
import html
import json
import os
import secrets
import sqlite3
import tempfile
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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


def _static(name: str) -> bytes:
    return resources.files("cpersona.dashboard").joinpath("static", name).read_bytes()


def _err(code: int, message: str) -> tuple[int, dict]:
    """A refused data request: its status and the error the page shows."""
    return code, {"ok": False, "error": message}


def answer(db_path: str, route: str, q: dict, name: str, scope=None) -> tuple[int, object]:
    """One data request: (status, JSON value). Shared by the loopback server and
    the remote one, so both answer every route the same way.

    ``scope`` narrows the connection to one viewer's agents (remote only), and keys
    the caches of computed pictures so they are never shared across viewers.
    """
    key = db_path if scope is None else f"{db_path}#scope={scope.key}"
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
                out = store.episode(conn, int(q.get("id", 0)))
                if out is None:
                    return _err(404, "No episode with that id.")
            elif route == "/api/entities":
                out = store.entities(conn, q.get("q", ""), int(q.get("limit", 50)), int(q.get("offset", 0)))
            elif route == "/api/entity":
                out = store.entity(conn, int(q.get("id", 0)))
                if out is None:
                    return _err(404, "No entity with that id.")
            elif route == "/api/state":
                out = store.state(conn, db_path, scope)
            elif route == "/api/profiles":
                out = store.profiles(conn, q.get("agent", ""))
            elif route == "/api/recalls":
                out = store.recalls(db_path, scope, q.get("q", ""), int(q.get("limit", 50)), int(q.get("offset", 0)))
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
    local=None,
    read: Callable[[str, str, dict, str], tuple[int, object]] | None = None,
) -> type[BaseHTTPRequestHandler]:
    """A request handler bound to one database and one token.

    ``port_ref`` holds the listening port, filled in once the socket is bound
    (the port may be chosen by the OS), so the Host check knows it.

    ``health`` reports the store's health. Only the running server can judge it
    (whether a long record should have nodes depends on the embedding server's
    token counts, and whether a missing vector is wrong depends on its settings):
    the command line's dashboard asks the local service for it, and a dashboard
    with none says so on ``/api/health``.

    ``read`` answers a data request in the place of :func:`answer`, which opens the
    file: the command line's dashboard asks the local service's read API instead
    (``client.ServiceReader``).

    ``local`` (``local.Sessions``) is given when the command line started it: a
    session cookie then stands in for the token, and the routes the command line
    and the sign-in use are answered.
    """
    name = Path(db_path).name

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
            for k, v in getattr(self, "_extra", ()):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, value) -> None:
            self._send(code, json.dumps(value).encode(), "application/json")

        def _host_ok(self) -> bool:
            port = port_ref[0]
            return self.headers.get("Host", "") in (
                f"{HOST}:{port}",
                f"localhost:{port}",
            )

        def _token_ok(self) -> bool:
            given = self.headers.get("Authorization", "")
            return hmac.compare_digest(given.encode(), f"Bearer {token}".encode())

        def _local(self, path: str) -> bool:
            """Answer a route of the command line's dashboard; whether it was one."""
            if path == "/api/instance":
                # What a second command line needs to tell this dashboard from
                # another program, and which store it shows: a digest, not the path.
                # bug-1022: nothing more, since any local process can ask before sign-in.
                self._json(200, {"app": local.app, "store": local.store})
                return True
            if path in ("/api/code", "/api/stop"):
                action = path.rsplit("/", 1)[1]
                if not local.proof_ok(action, self.headers.get("X-Dashboard-Proof", ""), port_ref[0]):
                    self._json(403, {"error": "Only the command line of this store's owner can ask this."})
                    return True
                if action == "code":
                    self._json(200, {"code": local.issue()})
                else:
                    self._json(202, {"stopping": True})
                    # Shut down from another thread: serve_forever waits for this one.
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                return True
            if path == "/api/session":
                cookie = local.redeem(self.headers.get("X-Dashboard-Code", ""))
                if cookie is None:
                    self._json(410, {"error": "This link has been used or has expired."})
                    return True
                self._extra.append(("Set-Cookie", cookie))
                self._send(204, b"", "text/plain")
                return True
            if path == "/api/logout":
                self._extra.append(("Set-Cookie", local.logout()))
                self._send(204, b"", "text/plain")
                return True
            return False

        def _signed_in(self) -> bool:
            if self._token_ok():
                return True
            if local is None:
                return False
            ok, renewed = local.check(self.headers.get("Cookie", ""))
            if renewed:
                self._extra.append(("Set-Cookie", renewed))
            return ok

        def do_GET(self):  # noqa: N802 - the stdlib's name
            self._extra = []
            if not self._host_ok():
                return self._json(
                    421,
                    {
                        "error": "This dashboard answers only on its own loopback address."
                    },
                )
            url = urlparse(self.path)
            if url.path in _STATIC:
                file, ctype = _STATIC[url.path]
                return self._send(200, _static(file), ctype)
            if not url.path.startswith("/api/"):
                return self._json(404, {"error": "not found"})
            if local is not None and self._local(url.path):
                return
            if not self._signed_in():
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
            code, out = (read or answer)(db_path, url.path, q, name)
            return self._json(code, out)

        def _refuse(self):
            self._json(405, {"error": "This dashboard only reads."})

        do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

    return Handler


def _remove(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def browser_address(url: str) -> str:
    """What to give a browser so it opens ``url``.

    bug-918: on Linux the browser, and xdg-open before it, is started with what it
    opens as an argument, and other accounts can read a process's arguments, so the
    token or code in ``url`` must not be one. It is given instead the address of a
    page only its owner can read, which sends it on to ``url``; the page is removed
    after FORWARD_SECONDS. When the page cannot be written, the browser gets the
    address without its secret, and the person opens the one printed or returned."""
    target = html.escape(url, quote=True)
    try:
        fd, page = tempfile.mkstemp(prefix="cpersona-dashboard-", suffix=".html")  # owner-only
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
    port: int = 0,
    token: str | None = None,
    health: Callable[[], dict] | None = None,
    local=None,
    read: Callable[[str, str, dict, str], tuple[int, object]] | None = None,
) -> tuple[ThreadingHTTPServer, str]:
    """Bind the dashboard; returns the server and the address to open (with its token)."""
    token = token or secrets.token_urlsafe(32)
    port_ref = [port]
    server = ThreadingHTTPServer(
        (HOST, port), make_handler(db_path, token, port_ref, health, local, read)
    )
    server.daemon_threads = True
    port_ref[0] = server.server_address[1]
    return server, f"http://{HOST}:{port_ref[0]}/#t={token}"
