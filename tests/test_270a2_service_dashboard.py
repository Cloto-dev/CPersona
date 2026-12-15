"""The dashboard the local service serves (cpersona/dashboard/loopback.py).

What has to hold, each against the wrong answer it guards:

- The page only at the host name made for the service's start, and that name only
  for the page: at the loopback address a service worker left by a program that
  held the port before would run the page (bug-967, bug-986), and the other names
  are where the service's token is used.
- A link only for the service's token, a session only from a link, once, and only
  by a POST from the page itself; the session is a token the tab holds, never a
  cookie, which every program on 127.0.0.1 would be sent (bug-952).
- The session opens only the dashboard and reads what the read API lets the
  local service's caller read; it ends with the service.
- The page's use keeps the service running; a stopping service serves no page.
"""

import asyncio
import contextlib
import signal
import socket
import time

import httpx
import pytest
import pytest_asyncio

from cpersona import acl, config, database, server
from cpersona.dashboard import loopback, remote
from cpersona.dashboard.scope import Scope
from cpersona.database import get_db
from tests.conftest import page_proof

TOKEN = "service-token-for-tests"
PORT = 48778
LABEL = "0123456789abcdef0123456789abcdef"
PAGE = f"{LABEL}.localhost:{PORT}"
LOOPBACK = f"127.0.0.1:{PORT}"


@pytest_asyncio.fixture
async def db(monkeypatch):
    conn = await get_db()
    for table in ("memories", "episodes"):
        await conn.execute(f"DELETE FROM {table}")
    for agent, text in (("a", "alpha note"), ("b", "bravo secret")):
        await conn.execute(
            "INSERT INTO memories (agent_id, content, timestamp) VALUES (?, ?, '2026-10-01T00:00:00+00:00')", (agent, text)
        )
    await conn.commit()
    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    yield conn
    acl.activate(None)
    server._local_dashboard.clear()


def _app(stopping=lambda: False, activity=None, serves_page=True):
    reached = []

    async def endpoint(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"mcp"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    app = server._build_local_service_app(
        TOKEN,
        PORT,
        endpoint,
        lifespan,
        activity or server._Activity(),
        lambda: None,
        stopping,
        LABEL,
        serves_page=serves_page,
    )
    return app, reached


async def _ask(app, method, path, host=PAGE, headers=None):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as client:
        return await client.request(method, path, headers={"host": host, **(headers or {})})


async def _link(app) -> str:
    response = await _ask(app, "POST", "/api/v1/dashboard/link", host=LOOPBACK, headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200, response.text
    assert response.json()["expires_in_seconds"] == loopback.LINK_SECONDS
    return response.json()["url"]


async def _session(app, code: str, headers=None):
    return await _ask(app, "POST", "/dashboard/api/session", headers={"x-dashboard-code": code, **(headers or {})})


async def _signed_in(app) -> str:
    code = (await _link(app)).split("#c=", 1)[1]
    response = await _session(app, code, {"sec-fetch-site": "same-origin", "origin": f"http://{PAGE}"})
    assert response.status_code == 200, response.text
    return response.json()["token"]


# ---- where the page is served


@pytest.mark.asyncio
async def test_the_page_is_served_only_at_the_name_made_for_this_start(db):
    app, reached = _app()
    page = await _ask(app, "GET", "/dashboard/")
    assert page.status_code == 200 and '<script src="app.js">' in page.text
    for host in (LOOPBACK, f"localhost:{PORT}", f"[::1]:{PORT}", f"{'f' * 32}.localhost:{PORT}", f"{LABEL}.localhost:1"):
        refused = await _ask(app, "GET", "/dashboard/", host=host, headers={"Authorization": f"Bearer {TOKEN}"})
        assert refused.status_code == 421, host
    assert reached == []


@pytest.mark.asyncio
async def test_the_pages_name_serves_nothing_but_the_page(db):
    app, reached = _app()
    auth = {"Authorization": f"Bearer {TOKEN}"}
    for method, path in (("POST", "/mcp/"), ("GET", "/api/v1/overview"), ("POST", "/api/v1/dashboard/link"), ("POST", "/api/v1/proof")):
        assert (await _ask(app, method, path, headers=auth)).status_code == 421, path
    assert reached == []
    # At the loopback address those still answer with the token.
    assert (await _ask(app, "GET", "/api/v1/overview", host=LOOPBACK, headers=auth)).status_code == 200
    assert (await _ask(app, "POST", "/mcp/", host=LOOPBACK, headers=auth)).status_code == 200


@pytest.mark.asyncio
async def test_the_page_cannot_be_installed_or_left_with_a_worker(db):
    app, _ = _app()
    for path in ("/dashboard/manifest.webmanifest", "/dashboard/sw.js"):
        assert (await _ask(app, "GET", path)).status_code == 404, path
    assert 'rel="manifest"' not in (await _ask(app, "GET", "/dashboard/")).text


@pytest.mark.asyncio
async def test_a_page_on_another_site_is_refused(db):
    app, _ = _app()
    token = await _signed_in(app)
    response = await _ask(
        app, "GET", "/dashboard/api/overview", headers={"Authorization": f"Bearer {token}", "origin": "https://attacker.example"}
    )
    assert response.status_code == 403 and "alpha" not in response.text


# ---- the link and the session


@pytest.mark.asyncio
async def test_a_link_is_given_only_for_the_services_token(db):
    app, _ = _app()
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        assert (await _ask(app, "POST", "/api/v1/dashboard/link", host=LOOPBACK, headers=headers)).status_code == 401
    assert (await _ask(app, "GET", "/api/v1/dashboard/link", host=LOOPBACK, headers={"Authorization": f"Bearer {TOKEN}"})).status_code == 405
    url = await _link(app)
    code = url.split("#c=", 1)[1]
    assert url == f"http://{PAGE}/dashboard/#c={code}" and len(code) >= 32


@pytest.mark.asyncio
async def test_a_link_opens_one_session_held_in_a_header_not_a_cookie(db):
    app, _ = _app()
    code = (await _link(app)).split("#c=", 1)[1]
    opened = await _session(app, code)
    assert opened.status_code == 200 and "set-cookie" not in opened.headers
    assert opened.headers["clear-site-data"] == '"cache", "storage"'
    token = opened.json()["token"]
    assert opened.json()["expires_in_seconds"] == loopback.SESSION_SECONDS
    assert token not in (TOKEN, code)
    data = await _ask(app, "GET", "/dashboard/api/overview", headers={"Authorization": f"Bearer {token}"})
    assert data.status_code == 200 and data.json()["counts"]["memories"] == 2
    # The code opens nothing a second time; nothing opens without one.
    assert (await _session(app, code)).status_code == 410
    assert (await _session(app, "")).status_code == 410
    assert (await _ask(app, "GET", "/dashboard/api/overview")).status_code == 401
    assert (await _ask(app, "GET", "/dashboard/api/overview", headers={"Authorization": "Bearer 1.forged"})).status_code == 401


@pytest.mark.asyncio
async def test_a_session_opens_only_by_a_post_from_the_page_itself(db):
    app, _ = _app()
    for method in ("GET", "HEAD"):
        code = (await _link(app)).split("#c=", 1)[1]
        response = await _ask(app, method, "/dashboard/api/session", headers={"x-dashboard-code": code})
        assert response.status_code == 405, method
        assert (await _session(app, code)).status_code == 200  # still unused
    for other in ({"sec-fetch-site": "cross-site"}, {"sec-fetch-site": "same-site"}, {"origin": "http://evil.localhost:9"}):
        code = (await _link(app)).split("#c=", 1)[1]
        assert (await _session(app, code, other)).status_code == 403, other
        assert (await _session(app, code)).status_code == 200


@pytest.mark.asyncio
async def test_the_session_opens_only_the_dashboard(db):
    app, reached = _app()
    token = await _signed_in(app)
    auth = {"Authorization": f"Bearer {token}"}
    for method, path in (("POST", "/mcp/"), ("GET", "/api/v1/overview"), ("POST", "/api/v1/dashboard/link"), ("POST", "/api/v1/stop")):
        assert (await _ask(app, method, path, host=LOOPBACK, headers=auth)).status_code == 401, path
    assert reached == []
    # Nor does the service's token open the dashboard's data.
    assert (await _ask(app, "GET", "/dashboard/api/overview", headers={"Authorization": f"Bearer {TOKEN}"})).status_code == 401


@pytest.mark.asyncio
async def test_a_session_ends_with_the_service_that_opened_it(db):
    first, _ = _app()
    token = await _signed_in(first)
    second, _ = _app()  # the next start of the service
    assert (await _ask(second, "GET", "/dashboard/api/overview", headers={"Authorization": f"Bearer {token}"})).status_code == 401


@pytest.mark.asyncio
async def test_the_dashboard_reads_what_the_local_services_caller_may_read(db):
    acl.activate(acl.AclConfig(grants_by_client={acl.LOCAL_CLIENT_ID: {"a": acl.PERM_READ}}, token_entries=()))
    app, _ = _app()
    token = await _signed_in(app)
    response = await _ask(app, "GET", "/dashboard/api/memories", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200 and "alpha" in response.text and "bravo" not in response.text
    # The store's health counts every agent: not shown to a narrowed caller.
    assert (await _ask(app, "GET", "/dashboard/api/health", headers={"Authorization": f"Bearer {token}"})).status_code == 404
    # Without grants for the local caller, no session opens and none reads on.
    acl.activate(acl.AclConfig(grants_by_client={"someone": {"a": acl.PERM_READ}}, token_entries=()))
    assert (await _ask(app, "GET", "/dashboard/api/memories", headers={"Authorization": f"Bearer {token}"})).status_code == 401
    code = (await _link(app)).split("#c=", 1)[1]
    assert (await _session(app, code)).status_code == 410


# ---- the service's life


@pytest.mark.asyncio
async def test_the_pages_use_keeps_the_service_running(db):
    activity = server._Activity()
    app, _ = _app(activity=activity)
    activity.last = time.monotonic() - 3600
    token = await _signed_in(app)
    activity.last = time.monotonic() - 3600
    await _ask(app, "GET", "/dashboard/api/overview", headers={"Authorization": f"Bearer {token}"})
    assert activity.idle_for() < 5 and activity.in_flight == 0
    # Loading the page counts too: someone opened it.
    activity.last = time.monotonic() - 3600
    await _ask(app, "GET", "/dashboard/app.js")
    assert activity.idle_for() < 5


@pytest.mark.asyncio
async def test_a_stopping_service_serves_no_page(db):
    stopping = []
    app, _ = _app(stopping=lambda: bool(stopping))
    token = await _signed_in(app)
    stopping.append(True)
    response = await _ask(app, "GET", "/dashboard/api/overview", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 503 and response.json()["stopping"] is True


@pytest.mark.asyncio
async def test_open_dashboard_in_the_service_gives_a_link_to_its_page(db, monkeypatch):
    monkeypatch.setenv("CPERSONA_TRANSPORT", config.LOCAL_SERVICE_TRANSPORT)
    app, _ = _app()
    monkeypatch.setattr(server.webbrowser, "open", lambda url: pytest.fail("opened a browser unasked"))
    out = await server.do_open_dashboard()
    assert out["ok"] and out["url"].startswith(f"http://{PAGE}/dashboard/#c=")
    code = out["url"].split("#c=", 1)[1]
    assert (await _session(app, code)).status_code == 200


@pytest.mark.asyncio
async def test_each_service_app_links_to_its_own_page(db):
    # A link comes from the door of the app asked, not from the last one built.
    first, _ = _app()
    second, _ = _app()
    code = (await _link(first)).split("#c=", 1)[1]
    assert (await _session(first, code)).status_code == 200
    code = (await _link(second)).split("#c=", 1)[1]
    assert (await _session(second, code)).status_code == 200


@pytest.mark.asyncio
async def test_a_service_that_could_not_hold_its_port_on_v6_gives_no_link(db, monkeypatch):
    # A browser looks the page's name up on ::1 first. Where the service could not
    # hold its port there, another program could, and would be sent the sign-in.
    app, _ = _app(serves_page=False)
    response = await _ask(app, "POST", "/api/v1/dashboard/link", host=LOOPBACK, headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 503 and "::1" in response.json()["error"] and "url" not in response.json()
    monkeypatch.setenv("CPERSONA_TRANSPORT", config.LOCAL_SERVICE_TRANSPORT)
    monkeypatch.setattr(server.webbrowser, "open", lambda url: pytest.fail("opened a browser"))
    out = await server.do_open_dashboard(open_browser=True)
    assert out["ok"] is False and "::1" in out["error"] and "url" not in out


@pytest.mark.parametrize("held", [True, False], ids=["held-on-v6", "not-held-on-v6"])
def test_the_service_serves_its_page_only_when_it_holds_its_port_on_v6(monkeypatch, held):
    class Built(Exception):
        pass

    seen = {}

    def build(*_args, **kwargs):
        seen.update(kwargs)
        raise Built

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    monkeypatch.setenv("CPERSONA_SERVICE_TOKEN", TOKEN)
    monkeypatch.setattr(server.listen, "loopback", lambda: ([sock], held))
    monkeypatch.setattr(server, "_http_session_manager", lambda: object())
    monkeypatch.setattr(server, "_build_local_service_app", build)
    try:
        with pytest.raises(Built):
            asyncio.run(server._run_local_service())
    finally:
        sock.close()
    assert seen["serves_page"] is held


# ---- the door


def test_a_link_expires_and_the_oldest_go_first():
    door = loopback.Door(lambda: Scope(None))
    old = door.issue()
    for _ in range(loopback.MAX_LINKS):
        door.issue()
    assert door.redeem(old) is None  # pushed out by the newer ones
    code = door.issue()
    later = time.time() + loopback.LINK_SECONDS + 1
    real = loopback.time.time
    try:
        loopback.time.time = lambda: later
        assert door.redeem(code) is None
    finally:
        loopback.time.time = real


def test_a_session_is_renewed_once_half_has_passed_and_then_ends(monkeypatch):
    door = loopback.Door(lambda: Scope(None))
    token = door.redeem(door.issue())
    held = door.session(token)
    assert held is not None and held[1] is None
    now = time.time()
    monkeypatch.setattr(loopback.time, "time", lambda: now + loopback.SESSION_SECONDS * 0.6)
    viewer, renewed = door.session(token)
    assert viewer.everything and renewed and renewed != token
    monkeypatch.setattr(loopback.time, "time", lambda: now + loopback.SESSION_SECONDS + 1)
    assert door.session(token) is None
    for forged in ("", "x", f"{int(now) + 10**6}.{token.split('.', 1)[1]}", token[:-1], f"{token}x"):
        assert door.session(forged) is None, forged


def test_a_session_token_has_one_spelling():
    # The time it ends is digits only: a sign, "_" or spaces around the same
    # number are not the same token.
    door = loopback.Door(lambda: Scope(None))
    until, _, mac = door.redeem(door.issue()).partition(".")
    assert door.session(f"{until}.{mac}") is not None
    for spelled in (f"+{until}", f" {until}", f"{until} ", f"{until[:3]}_{until[3:]}", f"0{until}", f"00{until}"):
        assert door.session(f"{spelled}.{mac}") is None, spelled
    # Thousands of digits, which int() refuses, are a token that opens nothing,
    # not an error.
    assert door.session(f"{'9' * 5000}.{mac}") is None



@pytest.mark.asyncio
async def test_the_page_can_tell_its_service_by_a_key_made_for_this_start(db):
    # A tab left open after the service stopped must be able to tell it from a
    # program that took its port since: the page asks for a proof of the key the
    # service gave it, and the program never had that key.
    # The key needs the session; a proof needs none, so the page sends nothing
    # before it has one.
    app, _ = _app()
    auth = {"Authorization": f"Bearer {await _signed_in(app)}"}
    assert (await _ask(app, "GET", "/dashboard/api/key")).status_code == 401
    given = (await _ask(app, "GET", "/dashboard/api/key", headers=auth)).json()
    key, kid = given["key"], given["kid"]
    proof = (await _ask(app, "GET", f"/dashboard/api/proof?k={kid}&n=a-nonce")).json()["proof"]
    assert proof == page_proof(key, "a-nonce") != page_proof(key, "a-noncf")
    # Only at the page's own name, as everything under /dashboard.
    assert (await _ask(app, "GET", f"/dashboard/api/proof?k={kid}&n=a-nonce", host=LOOPBACK)).status_code == 421
    # Another start of the service has a key of its own.
    other, _ = _app()
    other_auth = {"Authorization": f"Bearer {await _signed_in(other)}"}
    assert (await _ask(other, "GET", "/dashboard/api/key", headers=other_auth)).json()["key"] != key
    # A nonce of 1 to 64 ASCII characters, and no other.
    assert (await _ask(app, "GET", f"/dashboard/api/proof?k={kid}&n={'x' * 64}")).status_code == 200
    for bad in ("", "x" * 65, "%C3%A9"):
        assert (await _ask(app, "GET", f"/dashboard/api/proof?k={kid}&n={bad}")).status_code == 400, bad
        assert (await _ask(app, "GET", f"/dashboard/api/proof?k={bad}&n=a-nonce")).status_code == 400, bad


def test_sessions_of_one_door_open_nothing_at_another():
    one, other = loopback.Door(lambda: Scope(None)), loopback.Door(lambda: Scope(None))
    assert other.session(one.redeem(one.issue())) is None
    assert other.redeem(one.issue()) is None


def test_the_remote_cookie_and_the_loopback_token_are_not_each_other():
    remote.clear()
    door = loopback.Door(lambda: Scope(None))
    assert door.redeem(remote.issue_link()) is None
    assert remote.redeem(door.issue(), database.DB_PATH) is None


def test_a_signal_stops_the_service_as_a_stop_request_does():
    # A signal marks the service stopping before the listeners close, so the page
    # is answered 503, and given no proof, in the moment before another program
    # could take the port.
    called = []

    class Server:
        def handle_exit(self, sig, frame):
            called.append(sig)

    holder: dict = {}
    srv = Server()
    server._stop_on_signal(srv, holder)
    srv.handle_exit(15, None)
    assert holder.get("stopping") is True and called == [15]


def test_the_service_is_built_so_a_signal_marks_it_stopping(monkeypatch):
    # uvicorn installs the server's own handle_exit for SIGTERM while it serves; the
    # service's server is built with the handler that marks it stopping. Called
    # outside capture_signals, so uvicorn raises no signal afterwards. Building a
    # uvicorn Config applies its logging setup, which closes every log handler of
    # the process; the service does that once at its start, the test must not.
    # uvicorn's handle_exit, as sse_starlette replaces it, also sets a flag for the
    # whole process that ends every event stream; the test puts it back.
    import sse_starlette.sse
    import uvicorn.config

    monkeypatch.setattr(uvicorn.config.Config, "configure_logging", lambda self: None)
    monkeypatch.setattr(sse_starlette.sse.AppStatus, "should_exit", False)
    holder: dict = {}
    srv = server._service_server(lambda scope, receive, send: None, holder)
    with srv.capture_signals():
        handler = signal.getsignal(signal.SIGTERM)
    # A method of the server, so sse_starlette can find the server from it.
    assert getattr(handler, "__self__", None) is srv
    handler(signal.SIGTERM, None)
    assert holder.get("stopping") is True and srv.should_exit
