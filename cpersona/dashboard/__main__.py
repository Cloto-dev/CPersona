"""``python -m cpersona.dashboard`` (also ``cpersona dashboard``): open the dashboard.

The database is the one ``--db`` names, else ``CPERSONA_DB_PATH``, else the one a
CPersona server opened last (``cpersona.known_stores``: each server notes its
database when it starts). There is no fallback to the server's relative default
(``data/cpersona.db``): from a terminal that resolves against whatever directory
the command runs in, and would open the wrong file or none.

The store's local service serves the dashboard (``loopback``). This command finds
that service, or starts it with the settings the store's last service ran with
(``client``), proves it is the service before it sends anything
(``service_proof``), asks it for a one-time link and opens the browser on it, then
exits. The page asks to be opened again when its session ends or the service
stops; run this again (or the desktop shortcut). The address changes whenever the
service starts.

With no settings noted for the store, and with the service turned off, it serves
the dashboard itself instead, reading the file read-only, until it is stopped
(Ctrl-C).

``--install-shortcut`` makes a desktop shortcut that runs this for one database
(``shortcut``), so the dashboard opens with a double-click.

``--remote`` opens the dashboard of the remote server this machine's stdio proxy
reaches instead: it asks the server, at ``CPERSONA_REMOTE_URL`` with
``CPERSONA_AUTH_TOKEN``, for a one-time link and opens the browser on it. It sends
the token only to an https address. When the token is one an identity provider
issued, the server answers with its page's sign-in instead, which the command opens.

Exit codes: 0 when the dashboard was opened or ran, or a shortcut was made or
removed; 2 when the database cannot be read, the store's service could not be
found, started or asked for a link, the remote server gave no link, or a shortcut
could not be made.
"""

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
import unicodedata
import webbrowser

import httpx

from cpersona import known_stores as stores
from cpersona import service
from cpersona._vendored_mcp_common import service_proof
from cpersona.dashboard import client, remote, store, web

#: What a link from the service looks like; anything else is not opened or printed.
#: Where the dashboard process of CPersona 2.6.16 to 2.7.0a1 listened unless told.
EARLIER_PORT = 48700
_EARLIER_DOMAIN = b"cpersona-dashboard-local"

_LINK = re.compile(r"http://[0-9a-f]{32}\.localhost:[0-9]{1,5}/dashboard/#c=[A-Za-z0-9_-]{16,64}")
#: What a remote server's link and sign-in page look like; anything else is not opened.
#: A host name or a bracketed IPv6 address, a port, and plain path segments: nothing
#: a terminal or a shell would read as more than an address.
_REMOTE_BASE = (
    r"https://(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~%-]+)*"
)
_REMOTE_LINK = re.compile(_REMOTE_BASE + r"/dashboard/#c=[A-Za-z0-9_-]{16,64}")
_REMOTE_SIGN_IN = re.compile(_REMOTE_BASE + r"/dashboard/login")
#: How long the command waits for a remote server's answer.
REMOTE_SECONDS = 15.0


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cpersona dashboard",
        description="Open a read-only dashboard of a CPersona database in the browser.",
    )
    p.add_argument(
        "--db",
        help="the database file (default: $CPERSONA_DB_PATH, else the one a CPersona server opened last)",
    )
    p.add_argument(
        "--no-browser",
        action="store_true",
        help="print the address without opening a browser",
    )
    p.add_argument("--list", action="store_true", help="list the databases CPersona servers have opened, and exit")
    p.add_argument(
        "--install-shortcut",
        action="store_true",
        help="make a desktop shortcut that opens this database's dashboard, and exit",
    )
    p.add_argument("--remove-shortcut", action="store_true", help="remove that shortcut, and exit")
    p.add_argument(
        "--remote",
        action="store_true",
        help="open the dashboard of the remote server at $CPERSONA_REMOTE_URL, signing in with $CPERSONA_AUTH_TOKEN",
    )
    # Before, the dashboard ran on a port of its own until it was stopped.
    # Taken and ignored, so a shortcut or a script made for that still works.
    p.add_argument("--port", type=int, help=argparse.SUPPRESS)
    p.add_argument("--stop", action="store_true", help=argparse.SUPPRESS)
    return p


def _database(args) -> str:
    if args.db or os.environ.get("CPERSONA_DB_PATH"):
        return args.db or os.environ["CPERSONA_DB_PATH"]
    seen = stores.known()
    return seen[0]["path"] if seen else ""


def _printable(text: object) -> str:
    """``text`` with its control characters shown as "?". bug-998: what a server
    answers is printed to the person's terminal, where a control sequence could
    rewrite the screen or the clipboard."""
    return "".join("?" if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") else c for c in str(text))


def _shown(no_browser: bool) -> bool:
    """Whether an address may be printed with its token or code: to a terminal, or
    with --no-browser, which asks for it. bug-1016: a shortcut starts this without a
    terminal, and its output may go to a system log other accounts can read."""
    return no_browser or (sys.stdout is not None and sys.stdout.isatty())


def _open(url: str, no_browser: bool) -> None:
    print(f"CPersona dashboard (read-only): {url if _shown(no_browser) else url.partition('#')[0]}", flush=True)
    if not no_browser:
        webbrowser.open(web.browser_address(url))  # bug-918: not the code itself


def _link(svc: service.Service) -> str:
    """A one-time link to the dashboard ``svc`` serves. Raises RuntimeError."""
    base = svc.url.rsplit("/mcp/", 1)[0]
    try:
        # bug-979: on a proven connection (cpersona/_vendored_mcp_common/service_proof.py), so the
        # service's token goes to the service and the link comes from it, not
        # from another program that took its port or answers to its name.
        response = service_proof.request("POST", f"{base}/api/v1/dashboard/link", svc.token, timeout=10.0)
    except httpx.HTTPError as e:
        raise RuntimeError(f"it did not answer: {e or type(e).__name__}") from None
    if response.status_code == 404:
        raise RuntimeError("it does not serve the dashboard (a service of an earlier CPersona; stop it with `cpersona service stop`)")
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    if response.status_code == 503 and isinstance(answer.get("error"), str):
        # Why the service gives no link (its port is not held on ::1, say).
        raise RuntimeError(answer["error"])
    url = answer.get("url", "") if response.status_code == 200 else ""
    # bug-963: only a link to the page host of the service's start is opened, not
    # an address another program chose.
    if not isinstance(url, str) or not _LINK.fullmatch(url):
        raise RuntimeError(f"it did not give a link (HTTP {response.status_code})")
    return url


def _remote_link(remote_url: str, token: str) -> str:
    """A one-time link to the dashboard of the server at ``remote_url`` (its MCP
    address, as the stdio proxy is given it), or its sign-in page. Raises RuntimeError.

    The token goes only to an https address, as the proxy sends it (bug-1050), and a
    redirect is not followed: it would send the token on to wherever it points.
    """
    url = remote_url.strip()
    try:
        parts = httpx.URL(url)
        host = parts.raw_host
    except (httpx.InvalidURL, TypeError, ValueError):
        parts, host = None, b""
    if parts is None or parts.scheme != "https" or not host:
        raise RuntimeError(
            "CPERSONA_REMOTE_URL is not the server's https address. The token is sent only over "
            "https: over plain http, whatever listens at the address would receive it."
        )
    if not token:
        raise RuntimeError("CPERSONA_AUTH_TOKEN is not set: the server gives a link only to a caller with its token.")
    path = parts.path.rstrip("/")
    if path.endswith("/mcp"):
        path = path[: -len("/mcp")]
    endpoint = parts.copy_with(path=f"{path}/api/v1/dashboard/link", query=None, fragment=None)
    try:
        with httpx.Client(timeout=REMOTE_SECONDS, follow_redirects=False) as http:
            response = http.post(endpoint, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError as e:
        raise RuntimeError(f"the server did not answer ({type(e).__name__})") from None
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    if response.status_code == 404:
        raise RuntimeError("the server does not serve the dashboard (CPERSONA_DASHBOARD_REMOTE), or is an earlier CPersona")
    if response.status_code != 200:
        why = answer.get("error")
        raise RuntimeError(why if isinstance(why, str) and why else f"HTTP {response.status_code}")
    link = answer.get("url", "")
    pattern = _REMOTE_SIGN_IN if answer.get("sign_in") else _REMOTE_LINK
    if not isinstance(link, str) or not pattern.fullmatch(link):
        raise RuntimeError(f"the server did not give a link (HTTP {response.status_code})")
    return link


def _open_remote(no_browser: bool) -> int:
    try:
        url = _remote_link(os.environ.get("CPERSONA_REMOTE_URL", ""), os.environ.get("CPERSONA_AUTH_TOKEN", ""))
    except RuntimeError as e:
        print(f"The remote server did not open the dashboard: {_printable(e)}", file=sys.stderr)
        return 2
    _open(url, no_browser)
    return 0


#: How much of an answer the command reads from the port an earlier version used,
#: and for how long: any program may listen there now.
EARLIER_ANSWER_BYTES = 65536
EARLIER_ANSWER_SECONDS = 5.0


def _earlier_ask(port: int, path: str, headers: dict) -> tuple[int, dict]:
    """GET ``path`` from the port an earlier version used: (status, JSON object).

    Asked on a bare socket, within a size and a time for the whole answer, headers
    included: any program may listen there now, and one that answers a byte at a
    time, or without end, does not hold the command. Too much or too slow raises
    HTTPException, as a malformed answer does."""
    deadline = time.monotonic() + EARLIER_ANSWER_SECONDS
    request = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    request = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n{request}\r\n"
    raw, length = b"", None
    with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
        sock.sendall(request.encode("latin-1"))
        while True:
            head, sep, body = raw.partition(b"\r\n\r\n")
            if sep and length is None:
                found = re.search(rb"(?im)^content-length:[ \t]*(\d{1,9})[ \t]*\r?$", head)
                length = int(found.group(1)) if found else -1
            if length is not None and 0 <= length <= len(body):
                break
            left = deadline - time.monotonic()
            if len(raw) > EARLIER_ANSWER_BYTES or left <= 0:
                raise http.client.HTTPException("its answer was too long or too slow")
            sock.settimeout(min(2.0, left))
            try:
                piece = sock.recv(4096)
            except TimeoutError:
                raise http.client.HTTPException("its answer was too long or too slow") from None
            if not piece:
                break
            raw += piece
    head, sep, body = raw.partition(b"\r\n\r\n")
    status = re.match(rb"HTTP/1\.[01] ([2-5]\d\d)(?: |\r|$)", head)
    if not sep or status is None:
        raise http.client.HTTPException("it did not answer in HTTP")
    if length is not None and length >= 0:
        body = body[:length]
    try:
        value = json.loads(body or b"{}")
    except (ValueError, RecursionError):  # nesting deep enough raises the latter
        value = {}
    return int(status.group(1)), value if isinstance(value, dict) else {}


def _earlier_proofs(db: str, port: int, now: float) -> list[str]:
    """What the earlier dashboard process of ``db`` takes as a request to stop: a
    stamp signed with the store's dashboard key, for stopping only. From 2.6.18 the
    port is signed too and the stamp counts milliseconds; 2.6.16 and 2.6.17 sign
    neither."""
    key = remote._signing_key(db)

    def signed(*parts: bytes) -> str:
        raw = hmac.new(key, b"\0".join((_EARLIER_DOMAIN, *parts)), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    millis, seconds = str(int(now * 1000)), str(int(now))
    return [
        f"{millis}.{signed(b'stop', str(port).encode(), millis.encode())}",
        f"{seconds}.{signed(b'stop', seconds.encode())}",
    ]


def _stop_earlier(db: str | None, port: int) -> int:
    """Stop the dashboard process that an earlier CPersona (2.6.16 to 2.7.0a1) left
    running for ``db`` on ``port``. It ran until it was stopped, and kept its
    sessions in a cookie that a browser sends to every program on 127.0.0.1
    (bug-952), so an upgrade leaves it running unless it is stopped here."""
    try:
        status, body = _earlier_ask(port, "/api/instance", {})
    except (OSError, http.client.HTTPException):
        status, body = None, {}
    ours = db is not None and body.get("store") == hashlib.sha256(os.path.abspath(db).encode()).hexdigest()[:16]
    if status != 200 or body.get("app") != "cpersona-dashboard" or not ours:
        print(
            "There is no dashboard process to stop: from CPersona 2.7 the store's service serves "
            "the dashboard. Close its tab; `cpersona service stop` stops the service.",
            file=sys.stderr,
        )
        return 0
    for proof in _earlier_proofs(db, port, time.time()):
        try:
            status, body = _earlier_ask(port, "/api/stop", {"X-Dashboard-Proof": proof})
        except (OSError, http.client.HTTPException) as e:
            status, body = None, {"error": str(e) or type(e).__name__}
        if status == 202:
            print(f"Stopped the dashboard an earlier CPersona left running on port {port}.")
            return 0
    print(f"The dashboard on port {port} did not stop: {_printable(body.get('error', status))}", file=sys.stderr)
    return 2


def _serve_file(db: str, no_browser: bool) -> int:
    """Serve the dashboard from this process, reading the file read-only, until Ctrl-C."""
    try:
        server, url = web.make_server(db)
    except OSError as e:
        print(f"Cannot listen on the loopback address: {e}.", file=sys.stderr)
        return 2
    _open(url, no_browser)
    print("It reads the file itself and runs until stopped (Ctrl-C here).", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.list:
        for row in stores.known():
            print(f"{row['path']}\t(last opened {row.get('last_used', '?')})")
        return 0
    if args.stop:
        db = _database(args)
        return _stop_earlier(
            os.path.abspath(os.path.expanduser(db)) if db else None,
            args.port if args.port is not None else EARLIER_PORT,
        )
    if args.port is not None:
        print("--port is no longer used: the store's service serves the dashboard on its own port.", file=sys.stderr)
    if args.remote:
        return _open_remote(args.no_browser)
    db = _database(args)
    if not db:
        print(
            "Which database? Pass --db <path>, or set CPERSONA_DB_PATH.\n"
            "A CPersona server notes the database it opens when it starts; once one has "
            "run, `cpersona dashboard` opens that one (`--list` shows them).",
            file=sys.stderr,
        )
        return 2
    # bug-981: one path for everything below. open_store expands "~"; the service,
    # the note and the shortcut must name the same file.
    db = os.path.abspath(os.path.expanduser(db))
    try:
        store.open_store(db).close()
    except store.StoreError as e:
        print(e, file=sys.stderr)
        return 2
    # Before the list is written again: a list this user does not keep private
    # would be replaced by a private one without the settings it notes, so the
    # dashboard would read the file itself and never say why.
    try:
        reader = client.reader_for(db)
    except stores.UnusableNote as e:
        print(f"The dashboard reads {db} through its CPersona service, whose settings are not known: {e}", file=sys.stderr)
        return 2
    stores.remember(db)  # named once with --db, it opens without it next time
    if args.install_shortcut or args.remove_shortcut:
        from cpersona.dashboard import shortcut

        try:
            paths = shortcut.install(db) if args.install_shortcut else shortcut.remove(db)
        except (OSError, ValueError, subprocess.CalledProcessError) as e:  # bug-990: a path a launcher cannot hold
            print(f"Could not {'make' if args.install_shortcut else 'remove'} the shortcut: {e}", file=sys.stderr)
            return 2
        verb = "Made" if args.install_shortcut else "Removed"
        print(f"{verb}:" if paths else "Nothing to remove.")
        for path in paths:
            print(f"  {path}")
        return 0
    if reader is None:
        return _serve_file(db, args.no_browser)
    try:
        url = _link(reader.connect())
    except service.ServiceError as e:
        print(f"The dashboard of {db} is served by its CPersona service, which could not be used: {_printable(e)}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(f"The CPersona service of {db} did not open the dashboard: {_printable(e)}", file=sys.stderr)
        return 2
    _open(url, args.no_browser)
    return 0


if __name__ == "__main__":
    sys.exit(main())
