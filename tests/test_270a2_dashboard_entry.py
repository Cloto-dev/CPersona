"""The dashboard's entry points: the command line, the remote dashboard and the read API.

bug-981: ``cpersona dashboard --db ~/...`` read the store at the path with "~"
expanded, but took the key that signs its sign-in proofs from beside the path
without the expansion, a folder named "~" under the working directory. The remote
dashboard did the same with the server's path.

bug-1016: the command line printed the address that carries the dashboard's token,
and the one carrying its sign-in code, whatever stdout was; a shortcut started
without a terminal sends stdout to a log.

bug-1032: the remote dashboard's store-health route ran any number of checks at
once and answered a failed one with the exception's text.

bug-1034: the remote dashboard and the read API returned on a websocket scope
without refusing it.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
import webbrowser

import pytest
import pytest_asyncio

from cpersona import acl, config, database, server
from cpersona import known_stores as stores
from cpersona.dashboard import api, local, remote, web
from cpersona.dashboard.__main__ import main as dashboard_main
from cpersona.dashboard.scope import Scope

TOKEN = "bearer-for-tests"
PLANTED = "f" * 64


@pytest_asyncio.fixture(autouse=True)
async def _schema():
    # The suite's store, made with its schema: tests copy it.
    await database.get_db()


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(tmp_path / "stores.json"))
    monkeypatch.setenv("CPERSONA_LOCAL_SERVICE", "off")
    monkeypatch.setattr(config, "DASHBOARD_SESSION_KEY", "")
    remote.clear()
    yield
    remote.clear()
    acl.activate(None)


def _copy_store(path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(database.DB_PATH)
    dst = sqlite3.connect(path)
    src.backup(dst)
    src.close()
    dst.close()
    return str(path)


def _tilde_layout(tmp_path, monkeypatch):
    """A store at ~/s.db, run from a working folder holding a "~" folder with a key
    file in it (owner-only, so it passes the file check on any system)."""
    home = tmp_path / "home"
    work = tmp_path / "work"
    real = _copy_store(home / "s.db")
    planted_dir = work / "~"
    planted_dir.mkdir(parents=True)
    planted = planted_dir / "s-dashboard.key"
    fd = os.open(planted, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(PLANTED + "\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(work)
    # The literal path, whose key file is the planted one wherever it is resolved.
    return real, str(planted_dir / "s.db")


# --- bug-981 -------------------------------------------------------------------------


def test_bug_981_a_key_under_a_literal_tilde_does_not_sign_the_command_lines_proofs(tmp_path, monkeypatch):
    real, literal = _tilde_layout(tmp_path, monkeypatch)
    seen = {}

    def make_server(path, port, **kw):
        seen["db"], seen["sessions"] = path, kw["local"]
        raise OSError("stop here")

    monkeypatch.setattr(web, "make_server", make_server)
    assert dashboard_main(["--db", "~/s.db", "--port", "0", "--no-browser"]) == 2
    assert seen, "the dashboard did not open the store at ~/s.db"
    sessions = seen["sessions"]
    for action in ("code", "stop"):
        forged = local.proof(literal, action, 48700)
        assert not sessions.proof_ok(action, forged, 48700), f"a key under <cwd>/~ signs the {action} proof"
    # The owner's own command line, naming the store as it is, still passes.
    assert sessions.proof_ok("code", local.proof(real, "code", 48700), 48700)


def test_bug_981_the_command_line_names_the_store_by_its_resolved_path(tmp_path, monkeypatch):
    real, _literal = _tilde_layout(tmp_path, monkeypatch)
    seen = {}

    def make_server(path, port, **kw):
        seen["db"], seen["sessions"] = path, kw["local"]
        raise OSError("stop here")

    monkeypatch.setattr(web, "make_server", make_server)
    assert dashboard_main(["--db", "~/s.db", "--port", "0", "--no-browser"]) == 2
    assert seen.get("db") == real
    # A second run naming it by its full path (as the shortcut does) finds this one.
    assert seen["sessions"].store == local.store_id(real)
    # Noted as it is, so `cpersona dashboard` with no --db opens it next time.
    assert stores.known()[0]["path"] == real


def test_bug_981_the_remote_dashboard_takes_its_key_from_beside_the_store_it_reads(tmp_path, monkeypatch):
    real, literal = _tilde_layout(tmp_path, monkeypatch)
    assert remote.key_path("~/s.db") == os.path.join(os.path.dirname(real), "s-dashboard.key")
    # A session signed with the planted key opens nothing on the store named with "~".
    forged = remote._sign(literal, "", 2_000_000_000, TOKEN)
    assert forged is not None
    assert remote.session(forged, "~/s.db", TOKEN) is None, "a key under <cwd>/~ signs the remote dashboard's sessions"
    assert remote._signing_key("~/s.db") != hashlib.sha256(PLANTED.encode()).digest()


# --- bug-1016 ------------------------------------------------------------------------


def _first_start(monkeypatch, db):
    """Run the command line's first start without serving; return what it made."""
    seen = {"opened": []}
    real = web.make_server

    def make_server(*a, **kw):
        srv, url = real(*a, **kw)
        srv.serve_forever = lambda: None
        seen["url"] = url
        return srv, url

    monkeypatch.setattr(web, "make_server", make_server)
    monkeypatch.setattr(web, "browser_address", lambda url: seen["opened"].append(url) or "about:blank")
    monkeypatch.setattr(webbrowser, "open", lambda url: True)
    return seen


def _secrets(seen) -> tuple[str, str]:
    token = seen["url"].split("#t=", 1)[1]
    code = seen["opened"][-1].split("#c=", 1)[1] if seen["opened"] else None
    return token, code


def test_bug_1016_started_without_a_terminal_it_prints_neither_secret(tmp_path, monkeypatch, capsys):
    db = _copy_store(tmp_path / "a.db")
    seen = _first_start(monkeypatch, db)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert dashboard_main(["--db", db, "--port", "0"]) == 0
    out = capsys.readouterr().out
    token, code = _secrets(seen)
    assert token not in out, "the token is printed to a stdout that is not a terminal"
    assert code and code not in out, "the sign-in code is printed to a stdout that is not a terminal"
    # The browser still got the code, and the output still says where the dashboard is.
    port = seen["url"].split(":")[2].split("/")[0]
    assert f"(read-only): http://127.0.0.1:{port}/\n" in out


def test_bug_1016_a_second_run_without_a_terminal_does_not_print_the_code(tmp_path, monkeypatch, capsys):
    db = _copy_store(tmp_path / "a.db")
    opened = []
    monkeypatch.setattr(local, "probe", lambda port: {"app": local.APP, "store": local.store_id(db)})
    monkeypatch.setattr(local, "ask", lambda port, action, path: (200, {"code": "one-time-code-1016"}))
    monkeypatch.setattr(web, "browser_address", lambda url: opened.append(url) or "about:blank")
    monkeypatch.setattr(webbrowser, "open", lambda url: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert dashboard_main(["--db", db, "--port", "48799"]) == 0
    assert opened == ["http://127.0.0.1:48799/#c=one-time-code-1016"]
    assert "one-time-code-1016" not in capsys.readouterr().out


def test_bug_1016_with_no_browser_both_are_printed_for_scripts(tmp_path, monkeypatch, capsys):
    db = _copy_store(tmp_path / "a.db")
    seen = _first_start(monkeypatch, db)
    printed = []
    monkeypatch.setattr(web, "browser_address", lambda url: pytest.fail("a browser was opened"))
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(local.Sessions, "issue", lambda self: printed.append("code-for-scripts") or "code-for-scripts")
    assert dashboard_main(["--db", db, "--port", "0", "--no-browser"]) == 0
    out = capsys.readouterr().out
    assert f"Token address (for scripts): {seen['url']}\n" in out
    assert "/#c=code-for-scripts\n" in out and printed


def test_bug_1016_in_a_terminal_both_are_printed(tmp_path, monkeypatch, capsys):
    db = _copy_store(tmp_path / "a.db")
    seen = _first_start(monkeypatch, db)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert dashboard_main(["--db", db, "--port", "0"]) == 0
    out = capsys.readouterr().out
    token, code = _secrets(seen)
    assert f"#t={token}\n" in out and f"#c={code}\n" in out


def test_bug_1016_without_any_stdout_it_still_starts(tmp_path, monkeypatch):
    # pythonw (the Windows shortcut) runs with sys.stdout set to None.
    db = _copy_store(tmp_path / "a.db")
    seen = _first_start(monkeypatch, db)
    monkeypatch.setattr(sys, "stdout", None)
    assert dashboard_main(["--db", db, "--port", "0"]) == 0
    assert seen["opened"]


# --- bug-1032 ------------------------------------------------------------------------


@pytest.fixture
def remote_app(monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(config, "DASHBOARD_SESSION_KEY", "key-for-tests")
    monkeypatch.setattr(config, "DASHBOARD", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", True)

    def build(token=TOKEN):
        async def endpoint(scope, receive, send):
            raise AssertionError("the MCP endpoint was reached")

        @contextlib.asynccontextmanager
        async def lifespan(_app):
            yield

        return server._build_http_app(token, endpoint, lifespan)

    return build


async def _get(app, path, headers=()):
    messages = []
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "https",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8402),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        messages.append(m)

    await app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], {k.decode(): v.decode() for k, v in start.get("headers", [])}, body


async def _login(app) -> str:
    code = remote.issue_link("")
    status, headers, _ = await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)])
    assert status == 204
    return headers["set-cookie"].split(";")[0]


def _slow_health(monkeypatch):
    running, started, release = [0], threading.Event(), threading.Event()

    def slow(loop):
        def report():
            running[0] += 1
            started.set()
            release.wait(10)
            return {"status": "healthy"}
        return report

    monkeypatch.setattr(server, "_dashboard_health", slow)
    return running, started, release


async def _settle(task, running, limit=1):
    """Wait until ``task`` is answered or a check past ``limit`` starts."""
    for _ in range(200):
        if task.done() or running[0] > limit:
            return
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_bug_1032_the_remote_dashboard_runs_one_health_check_at_a_time(remote_app, monkeypatch):
    running, started, release = _slow_health(monkeypatch)
    app = remote_app()
    cookie = [("cookie", await _login(app))]
    first = asyncio.create_task(_get(app, "/dashboard/api/health", headers=cookie))
    second = None
    try:
        assert await asyncio.to_thread(started.wait, 10)
        second = asyncio.create_task(_get(app, "/dashboard/api/health", headers=cookie))
        await _settle(second, running)
        assert running[0] == 1, "two health checks ran at once"
        assert second.done() and (await second)[0] == 429
    finally:
        release.set()
    assert (await first)[0] == 200
    # Once it has finished, the next one runs.
    assert (await _get(app, "/dashboard/api/health", headers=cookie))[0] == 200
    assert running[0] == 2


@pytest.mark.asyncio
async def test_bug_1032_a_remote_health_check_whose_caller_went_away_still_counts(remote_app, monkeypatch):
    running, started, release = _slow_health(monkeypatch)
    app = remote_app()
    cookie = [("cookie", await _login(app))]
    gone = asyncio.create_task(_get(app, "/dashboard/api/health", headers=cookie))
    try:
        assert await asyncio.to_thread(started.wait, 10)
        gone.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await gone
        again = asyncio.create_task(_get(app, "/dashboard/api/health", headers=cookie))
        await _settle(again, running)
        assert running[0] == 1, "a check whose caller went away no longer counted"
        assert again.done() and (await again)[0] == 429
    finally:
        release.set()


@pytest.mark.asyncio
async def test_bug_1032_a_failed_remote_health_check_does_not_say_why_but_logs_it(remote_app, monkeypatch, caplog):
    def broken(loop):
        def report():
            raise RuntimeError("cannot read /srv/secret/store.db")
        return report

    monkeypatch.setattr(server, "_dashboard_health", broken)
    app = remote_app()
    cookie = [("cookie", await _login(app))]
    with caplog.at_level(logging.WARNING, logger="cpersona.dashboard.remote"):
        status, _, body = await _get(app, "/dashboard/api/health", headers=cookie)
    assert status == 502
    assert "/srv/secret" not in body.decode(), "the exception's text reached the page"
    assert json.loads(body) == {"error": "The health check did not finish."}
    assert "/srv/secret" in caplog.text


# --- bug-1034 ------------------------------------------------------------------------


async def _websocket(app, path) -> list:
    sent = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(m):
        sent.append(m)

    scope = {
        "type": "websocket", "asgi": {"version": "3.0"}, "scheme": "ws", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": b"", "headers": [(b"host", b"127.0.0.1:8402")],
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8402), "subprotocols": [],
    }
    await app(scope, receive, send)
    return sent


@pytest.mark.asyncio
async def test_bug_1034_each_app_refuses_a_websocket(tmp_path):
    db = _copy_store(tmp_path / "a.db")
    close = [{"type": "websocket.close", "code": 1008}]
    assert await _websocket(remote.make_app(db), "/dashboard/api/overview") == close
    assert await _websocket(api.make_app(db, lambda: (Scope(None), "")), "/api/v1/overview") == close


@pytest.mark.asyncio
async def test_bug_1034_an_unauthenticated_http_server_refuses_a_websocket_to_either(remote_app):
    close = {"type": "websocket.close", "code": 1008}
    for token in ("", TOKEN):  # without a token the request reaches the apps themselves
        app = remote_app(token)
        for path in ("/dashboard/api/overview", "/api/v1/overview"):
            assert await _websocket(app, path) == [close], (token, path)
