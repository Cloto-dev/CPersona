"""The dashboard opened from the command line: which store it opens, and how it
gets the store's service to open the page.

Each check is made against the wrong answer it guards: a store list read in the
order it was written, a note written with the notes turned off, a link taken from
an answer that is not one, a server's text printed to the terminal as it came, a
flag of the earlier fixed-port dashboard that a shortcut still passes refused.
"""

import base64
import hashlib
import hmac
import http.client
import http.server
import json
import os
import re
import socket
import sqlite3
import threading
import time

import httpx
import pytest
import pytest_asyncio

from cpersona import database, service
from cpersona._vendored_mcp_common import service_proof
from cpersona import known_stores as stores
from cpersona.dashboard import __main__ as dashboard_cli
from cpersona.dashboard import client, remote, web
from cpersona.dashboard.__main__ import main as dashboard_main


@pytest_asyncio.fixture(autouse=True)
async def _schema():
    # The suite's store, made with its schema: each test copies it.
    await database.get_db()


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(tmp_path / "stores.json"))
    monkeypatch.delenv("CPERSONA_DB_PATH", raising=False)
    remote.clear()
    yield
    remote.clear()


def _db(tmp_path, name="a.db"):
    path = tmp_path / name
    src = sqlite3.connect(database.DB_PATH)
    dst = sqlite3.connect(path)
    src.backup(dst)
    src.close()
    dst.close()
    return str(path)


# ---- the store list


def test_the_list_keeps_the_latest_store_first_and_leaves_out_one_that_is_gone(tmp_path):
    a, b = _db(tmp_path, "a.db"), _db(tmp_path, "b.db")
    stores.remember(a)
    time.sleep(1.1)  # the times are kept to the second
    stores.remember(b)
    assert [r["path"] for r in stores.known()] == [b, a]
    stores.remember(a)  # opened again: first, and not listed twice
    assert [r["path"] for r in stores.known()] == [a, b]
    os.remove(b)
    assert [r["path"] for r in stores.known()] == [a]
    # Owner-only, and paths and times only.
    file = stores.path()
    assert oct(os.stat(file).st_mode & 0o777) == "0o600"
    assert set(json.load(open(file))["stores"][0]) == {"path", "last_used"}


def test_a_note_that_cannot_be_written_never_stops_the_server(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(blocker / "stores.json"))
    stores.remember(_db(tmp_path))  # no exception
    assert stores.known() == []


def test_turned_off_no_note_is_written_but_the_list_is_still_read(tmp_path, monkeypatch):
    from cpersona import config

    first, second = _db(tmp_path, "a.db"), _db(tmp_path, "b.db")
    stores.remember(first)
    monkeypatch.setattr(config, "DASHBOARD_STORES", False)
    stores.remember(second)
    assert [r["path"] for r in stores.known()] == [first]
    monkeypatch.setattr(config, "DASHBOARD_STORES", True)
    stores.remember(second)
    assert [r["path"] for r in stores.known()] == [second, first]


def test_a_relative_path_is_noted_as_the_file_the_server_opens(tmp_path, monkeypatch):
    db = _db(tmp_path)
    monkeypatch.chdir(tmp_path)
    stores.remember("a.db")
    assert stores.known()[0]["path"] == db


# ---- the dashboard's own routes


# ---- the command line


def test_with_no_database_named_it_opens_the_one_a_server_opened_last(tmp_path, monkeypatch, capsys):
    assert dashboard_main(["--no-browser", "--list"]) == 0
    assert dashboard_main(["--no-browser"]) == 2  # nothing noted yet: which database?
    assert "Which database?" in capsys.readouterr().err
    db = _db(tmp_path)
    stores.remember(db)
    seen = {}
    # No settings are noted for it, so the dashboard serves the file itself.
    monkeypatch.setattr(web, "make_server", lambda path, *a, **kw: seen.setdefault("db", path) and (_ for _ in ()).throw(OSError("stop here")))
    assert dashboard_main(["--no-browser"]) == 2
    assert seen["db"] == db


class _Answer:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


LINK = f"http://{'a1' * 16}.localhost:51234/dashboard/#c=" + "C" * 32


@pytest.fixture
def through_a_service(tmp_path, monkeypatch):
    """A store whose service is found, and the requests the command line sends it."""
    db = _db(tmp_path)
    svc = service.Service("k", "http://127.0.0.1:51234/mcp/", "service-token", 1, False)
    monkeypatch.setattr(client, "reader_for", lambda path: client.ServiceReader({"CPERSONA_DB_PATH": path}))
    monkeypatch.setattr(client.ServiceReader, "connect", lambda self: svc)
    monkeypatch.setattr(web, "make_server", lambda *a, **kw: pytest.fail("the dashboard served the file itself"))
    sent, answers = [], []

    def request(method, url, token, **kw):
        sent.append((method, url, token))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(service_proof, "request", request)
    return db, sent, answers


def test_the_service_gives_the_link_on_a_proven_connection_and_it_is_opened(through_a_service, monkeypatch, capsys):
    db, sent, answers = through_a_service
    answers.append(_Answer(200, {"url": LINK, "expires_in_seconds": 120}))
    opened = []
    monkeypatch.setattr(dashboard_cli.webbrowser, "open", opened.append)
    assert dashboard_main(["--db", db]) == 0
    # Asked once, with the service's token, on a connection the proof covers.
    assert sent == [("POST", "http://127.0.0.1:51234/api/v1/dashboard/link", "service-token")]
    # bug-918: the browser is sent the link through a page only its owner reads.
    assert len(opened) == 1 and opened[0].startswith("file://") and LINK not in opened[0]
    # Not a terminal here (bug-1016): the code is not printed.
    out = capsys.readouterr().out
    assert LINK.partition("#")[0] in out and "#c=" not in out


def test_with_no_browser_the_link_is_printed_and_nothing_is_opened(through_a_service, monkeypatch, capsys):
    db, _sent, answers = through_a_service
    answers.append(_Answer(200, {"url": LINK}))
    monkeypatch.setattr(dashboard_cli.webbrowser, "open", lambda url: pytest.fail("opened a browser"))
    assert dashboard_main(["--db", db, "--no-browser"]) == 0
    assert LINK in capsys.readouterr().out


@pytest.mark.parametrize(
    "answer",
    [
        _Answer(200, {"url": "http://evil.example/dashboard/#c=" + "C" * 32}),
        _Answer(200, {"url": LINK.replace(".localhost", ".localhost.evil.example")}),
        _Answer(200, {"url": LINK + "\x1b]52;c;cm0gLXJmIH4=\x07"}),
        _Answer(200, {"url": 5}),
        _Answer(200, {}),
        _Answer(200, ValueError("not JSON")),
        _Answer(200, [LINK]),
        _Answer(500, {"url": LINK}),
        _Answer(503, {"url": LINK}),
    ],
)
def test_an_answer_that_is_not_a_link_is_neither_opened_nor_printed(through_a_service, monkeypatch, capsys, answer):
    db, _sent, answers = through_a_service
    answers.append(answer)
    monkeypatch.setattr(dashboard_cli.webbrowser, "open", lambda url: pytest.fail("opened a browser"))
    assert dashboard_main(["--db", db, "--no-browser"]) == 2
    out, err = capsys.readouterr()
    assert "did not give a link" in err and "evil" not in out + err and "\x1b" not in out + err


def test_the_reason_a_service_gives_no_link_is_printed_without_control_characters(through_a_service, capsys):
    db, _sent, answers = through_a_service
    answers.append(_Answer(503, {"error": "it could not hold its port on ::1\x1b[2J"}))
    assert dashboard_main(["--db", db, "--no-browser"]) == 2
    out, err = capsys.readouterr()
    assert "could not hold its port on ::1?[2J" in err and "\x1b" not in out + err


def test_a_service_of_an_earlier_version_is_named_as_such(through_a_service, capsys):
    db, _sent, answers = through_a_service
    answers.append(_Answer(404, {"ok": False, "error": "not found"}))
    assert dashboard_main(["--db", db, "--no-browser"]) == 2
    assert "earlier CPersona" in capsys.readouterr().err


def test_a_servers_text_reaches_the_terminal_without_its_control_characters(through_a_service, monkeypatch, capsys):
    # bug-998: a control sequence in what a server says could rewrite the screen or
    # the clipboard (OSC 52) of the terminal it is printed to.
    db, _sent, answers = through_a_service
    answers.append(httpx.ConnectError("refused \x1b]52;c;cm0gLXJmIH4=\x07 \x9b2J \u202e"))
    assert dashboard_main(["--db", db, "--no-browser"]) == 2
    err = capsys.readouterr().err
    assert "refused" in err
    assert not any(c in err for c in "\x1b\x07\x9b\u202e")
    monkeypatch.setattr(client.ServiceReader, "connect", lambda self: (_ for _ in ()).throw(service.ServiceError("gone \x1b[2J")))
    assert dashboard_main(["--db", db, "--no-browser"]) == 2
    err = capsys.readouterr().err
    assert "gone" in err and "\x1b" not in err


def test_printable_keeps_text_and_shows_each_control_character_as_a_mark():
    assert dashboard_cli._printable("a b\u00e9\u65e5") == "a b\u00e9\u65e5"
    assert dashboard_cli._printable("\x1b[2J\x00\x7f\x9b\u200b\u2028") == "?[2J?????"


def test_the_flags_of_the_fixed_port_dashboard_are_taken_and_ignored(through_a_service, monkeypatch, capsys):
    # A shortcut made before 2.7.0a2 may pass --port; a script may run --stop.
    db, sent, answers = through_a_service
    answers.append(_Answer(200, {"url": LINK}))
    monkeypatch.setattr(dashboard_cli.webbrowser, "open", lambda url: None)
    assert dashboard_main(["--db", db, "--port", "48700"]) == 0
    assert "--port is no longer used" in capsys.readouterr().err and len(sent) == 1
    monkeypatch.setattr(dashboard_cli, "EARLIER_PORT", _free_port())
    assert dashboard_main(["--db", db, "--stop"]) == 0
    assert "no dashboard process to stop" in capsys.readouterr().err and len(sent) == 1
    # Neither is offered any more.
    help_text = dashboard_cli._parser().format_help()
    assert "--port" not in help_text and "--stop" not in help_text


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _Earlier:
    """The dashboard process an earlier CPersona left running: it answers its
    instance check, and stops only for a proof made the way its version checks one
    (2.6.16 and 2.6.17 without the port, from 2.6.18 with it)."""

    def __init__(self, db, signs_port):
        self.db, self.signs_port, self.stopped, self.asked = db, signs_port, False, []
        earlier = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the stdlib's name
                if self.path == "/api/instance":
                    store = hashlib.sha256(os.path.abspath(earlier.db).encode()).hexdigest()[:16]
                    self._json(200, {"app": "cpersona-dashboard", "store": store})
                elif self.path == "/api/stop":
                    value = self.headers.get("X-Dashboard-Proof", "")
                    earlier.asked.append(value)
                    if earlier.proof_ok(value):
                        earlier.stopped = True
                        self._json(202, {"stopping": True})
                    else:
                        self._json(403, {"error": "not a proof \x1b[2J"})
                else:
                    self._json(404, {})

            def _json(self, status, value):
                body = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def proof_ok(self, value):
        stamp, _, mac = value.partition(".")
        key = remote._signing_key(self.db)
        if self.signs_port:
            parts = (b"cpersona-dashboard-local", b"stop", str(self.port).encode(), stamp.encode())
            age = time.time() - int(stamp) / 1000
        else:
            parts = (b"cpersona-dashboard-local", b"stop", stamp.encode())
            age = time.time() - int(stamp)
        raw = hmac.new(key, b"\0".join(parts), hashlib.sha256).digest()
        return 0 <= age <= 60 and hmac.compare_digest(mac, base64.urlsafe_b64encode(raw).decode().rstrip("="))

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.parametrize("signs_port", [True, False], ids=["2.6.18-to-2.7.0a1", "2.6.16-and-2.6.17"])
def test_stop_ends_a_dashboard_process_an_earlier_cpersona_left_running(tmp_path, monkeypatch, capsys, signs_port):
    # bug-952: it ran until stopped and kept its sessions in a cookie every program
    # on 127.0.0.1 is sent; an upgrade does not stop it.
    db = _db(tmp_path)
    earlier = _Earlier(db, signs_port)
    try:
        monkeypatch.setattr(dashboard_cli, "EARLIER_PORT", earlier.port)
        assert dashboard_main(["--db", db, "--stop"]) == 0
        assert earlier.stopped and "Stopped the dashboard" in capsys.readouterr().out
        # The newer form is sent first; a process of 2.6.16 or 2.6.17 refuses it and
        # takes the older one.
        assert len(earlier.asked) == (1 if signs_port else 2)
    finally:
        earlier.close()


def test_stop_asks_nothing_of_a_dashboard_of_another_store(tmp_path, capsys):
    db, other = _db(tmp_path), str(tmp_path / "other.db")
    earlier = _Earlier(other, True)
    try:
        assert dashboard_main(["--db", db, "--stop", "--port", str(earlier.port)]) == 0
        assert not earlier.asked and "no dashboard process to stop" in capsys.readouterr().err
    finally:
        earlier.close()


def test_a_refused_stop_is_reported_without_control_characters(tmp_path, capsys):
    db = _db(tmp_path)
    earlier = _Earlier(db, True)
    earlier.proof_ok = lambda value: False
    try:
        assert dashboard_main(["--db", db, "--stop", "--port", str(earlier.port)]) == 2
        err = capsys.readouterr().err
        assert "did not stop: not a proof ?[2J" in err and len(earlier.asked) == 2 and not earlier.stopped
    finally:
        earlier.close()


def test_without_a_service_it_serves_the_file_itself_with_a_token_address(tmp_path, monkeypatch, capsys):
    db = _db(tmp_path)
    served = {}

    class _Server:
        def serve_forever(self):
            served["ran"] = True
            raise KeyboardInterrupt

        def server_close(self):
            served["closed"] = True

    monkeypatch.setattr(web, "make_server", lambda path, *a, **kw: (_Server(), f"http://{'b2' * 16}.localhost:5/#t=tok"))
    monkeypatch.setattr(dashboard_cli.webbrowser, "open", lambda url: pytest.fail("opened a browser"))
    assert dashboard_main(["--db", db, "--no-browser"]) == 0
    assert served == {"ran": True, "closed": True}
    assert re.search(r"http://[0-9a-f]{32}\.localhost:5/#t=tok", capsys.readouterr().out)


# ---- open_dashboard: kept, and it says how to open the dashboard without an agent


@pytest.mark.asyncio
async def test_open_dashboard_says_how_to_open_the_dashboard_without_an_agent():
    from cpersona import server
    from cpersona.dashboard import embedded

    # 2.7 keeps the tool (a desktop app it will open replaces the web dashboard later),
    # so nothing it says calls it deprecated or removed.
    for description in (server._OPEN_DASHBOARD_DESCRIPTION, server._OPEN_REMOTE_DASHBOARD_DESCRIPTION):
        assert "eprecated" not in description and "removed in" not in description
    assert server._WITHOUT_AN_AGENT in server._OPEN_DASHBOARD_DESCRIPTION
    assert "`cpersona dashboard`" in server._WITHOUT_AN_AGENT
    try:
        out = await server.do_open_dashboard()
    finally:
        embedded.stop_all()
    assert out["ok"] and "deprecated" not in out
    assert out["hint"].endswith(server._WITHOUT_AN_AGENT)
    # Over HTTP the plain `cpersona dashboard` (this machine's store) would not reach
    # that server: the remote note points at `--remote` and the page's sign-in. The
    # tool's description names no command (bug-977, tests/test_270a2_shipped_docs.py),
    # so the command is named only in the answer's hint.
    assert "`cpersona dashboard --remote`" in server._REMOTE_WITHOUT_AN_AGENT
    assert "without an agent" in server._OPEN_REMOTE_DASHBOARD_DESCRIPTION
    for text in (server._REMOTE_WITHOUT_AN_AGENT, server._OPEN_REMOTE_DASHBOARD_DESCRIPTION):
        assert "sign in on the dashboard's page" in text or "signing in on the dashboard's page" in text
        assert "only way to sign in" not in text and "`cpersona dashboard`" not in text


#: What a program at the earlier port may send: the first bytes, then a piece sent
#: again and again, and the pause between.
_EARLIER_ANSWERS = {
    "body-drip": (b"HTTP/1.1 200 OK\r\nContent-Length: 100000000\r\n\r\n", b"{", 0.2),
    "header-drip": (b"HTTP/1.1 200 OK\r\n", b"X", 0.2),
    "continue": (b"", b"HTTP/1.1 100 Continue\r\n\r\n", 0.2),
    "trailer": (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n", b"X-T: 1\r\n", 0.2),
    "large": (b"HTTP/1.1 200 OK\r\nContent-Length: 100000000\r\n\r\n", b"{" * 65536, 0),
    # Part of an answer, then silence: a read that waits past the deadline is not
    # taken as the whole answer.
    "stall": (b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{", b"", 0.2),
    # A whole answer, read once the time is up: refused as too slow, not with an
    # error the command does not catch.
    "late": (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}", b"", 0.2),
}


@pytest.mark.parametrize("answer", sorted(_EARLIER_ANSWERS))
def test_a_program_at_the_earlier_port_does_not_hold_the_stop_command(monkeypatch, answer):
    # Any program may listen at the port an earlier version used. One that answers
    # a byte at a time, in its headers or its body, or without end, gets the
    # command's read for a bounded time, and one that sends too much for a bounded
    # size: the large answer is given 30 seconds, so only the size can end it.
    monkeypatch.setattr(dashboard_cli, "EARLIER_ANSWER_SECONDS", {"large": 30.0, "late": 0.0}.get(answer, 1.0))
    first, then, pause = _EARLIER_ANSWERS[answer]
    done = threading.Event()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        try:
            conn, _ = listener.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(first)
                while not done.is_set():
                    conn.sendall(then)
                    time.sleep(pause)
        except OSError:
            pass  # the command closed the connection, as it should

    threading.Thread(target=serve, daemon=True).start()
    out = {}

    def ask():
        try:
            out["answer"] = dashboard_cli._earlier_ask(listener.getsockname()[1], "/api/instance", {})
        except http.client.HTTPException as e:
            out["refused"] = str(e)

    asker = threading.Thread(target=ask, daemon=True)
    started = time.monotonic()
    asker.start()
    asker.join(timeout=10)
    done.set()
    listener.close()
    assert not asker.is_alive(), "the command is still reading"
    assert "refused" in out and time.monotonic() - started < 5, out


@pytest.mark.parametrize("after", [b"", b"X-Frame-Options: DENY\r\n"], ids=["last-header", "more-headers"])
def test_the_earlier_process_is_read_as_it_answers(after):
    # The earlier dashboard answered with a Content-Length and kept the connection
    # open or closed it; the command reads exactly that much, either way, wherever
    # the Content-Length line is among the headers.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    body = b'{"app": "cpersona-dashboard"}'

    def serve():
        conn, _ = listener.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n" % len(body) + after + b"\r\n" + body + b"trailing")
            time.sleep(3)

    threading.Thread(target=serve, daemon=True).start()
    started = time.monotonic()
    answer = dashboard_cli._earlier_ask(listener.getsockname()[1], "/api/instance", {})
    listener.close()
    assert answer == (200, {"app": "cpersona-dashboard"}) and time.monotonic() - started < 2


def test_an_answer_nested_too_deep_is_read_as_no_answer():
    # JSON nested deep enough makes the parser raise RecursionError, which the
    # command's callers do not catch; it is read as an answer with nothing in it.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        try:
            conn, _ = listener.accept()
            with conn:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + b"[" * 60000)
        except OSError:
            pass

    threading.Thread(target=serve, daemon=True).start()
    answer = dashboard_cli._earlier_ask(listener.getsockname()[1], "/api/instance", {})
    listener.close()
    assert answer == (200, {})
