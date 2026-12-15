"""Two answers that were given before any credential was checked.

bug-1021: the HTTP transport's BearerTokenMiddleware forwarded every OPTIONS
request ahead of its Origin, ACL and token checks, and every path is mounted on
the MCP endpoint, so an OPTIONS with no credential had the session manager run
for it. A browser preflight never needed that: CORSMiddleware sits outside the
middleware and answers it whole. The tests below build the production app and
watch the endpoint, so "reached the tool surface" is observed, not inferred.

bug-1022: the command-line dashboard's /api/instance, which any process on the
machine can ask before signing in, carried the package version. The route went
with that dashboard; what the local service's dashboard answers before sign-in
carries no version either.
"""

import contextlib

import pytest
from transport_harness import run_with_real_transport, write_acl_config

from cpersona import __version__, config, database, server

TOKEN = "s3cret"


def _make_app(auth_token, acl_config=None):
    """The production app with a sentinel in place of the MCP endpoint."""
    reached = []

    async def endpoint(scope, receive, send):
        reached.append((scope["method"], scope["path"]))
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"mcp"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    return server._build_http_app(auth_token, endpoint, lifespan, acl_config=acl_config), reached


async def _request(app, *, method="OPTIONS", path="/mcp", headers=()):
    """One ASGI request through the whole assembled stack: (status, body)."""
    status, body, _ = await _request_with_headers(app, method=method, path=path, headers=headers)
    return status, body


async def _request_with_headers(app, *, method="OPTIONS", path="/mcp", headers=()):
    """The same request: (status, body, response headers)."""
    messages = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 51234),
        "server": ("127.0.0.1", 8402),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], body, dict(start.get("headers", []))


def _acl(tmp_path):
    return write_acl_config(tmp_path, [{"client_id": "alpha", "token": "alpha-token", "grants": {"*": "read"}}])


def _set_oauth(monkeypatch, on):
    """OAuth discovery configured (as tests/test_oauth_discovery.py does it) or unset."""
    monkeypatch.setattr(config, "OAUTH_RESOURCE", "https://memory.example.com/mcp" if on else "")
    monkeypatch.setattr(config, "OAUTH_AUTHORIZATION_SERVERS", "https://auth.example.com" if on else "")
    monkeypatch.setattr(config, "OAUTH_SCOPES", "")


# ---- bug-1021


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp", "/"])
@pytest.mark.parametrize(
    "headers",
    [
        (),
        (("authorization", "Bearer wrong"),),
        # Shaped like a preflight but with no Origin, so CORS passes it on.
        (("access-control-request-method", "POST"),),
        # From an allowed origin but no preflight, which CORS also passes on.
        (("origin", "https://claude.ai"),),
    ],
    ids=["no-credential", "wrong-token", "preflight-shape-without-origin", "allowed-origin"],
)
async def test_bug_1021_an_options_without_the_token_never_reaches_the_mcp_endpoint(headers, path):
    app, reached = _make_app(TOKEN)
    status, body = await _request(app, path=path, headers=headers)
    assert reached == [], f"an OPTIONS without the token reached the MCP endpoint: {reached}"
    assert status == 401 and b"unauthorized" in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        (),
        (("authorization", "Bearer wrong"),),
        # Shaped like a preflight but with no Origin, so CORS passes it on.
        (("access-control-request-method", "POST"),),
        # From an allowed origin but no preflight, which CORS also passes on.
        (("origin", "https://claude.ai"),),
    ],
    ids=["no-credential", "wrong-token", "preflight-shape-without-origin", "allowed-origin"],
)
async def test_bug_1021_an_options_without_an_acl_credential_never_reaches_the_mcp_endpoint(tmp_path, headers):
    app, reached = _make_app("", acl_config=_acl(tmp_path))
    status, _ = await _request(app, headers=headers)
    assert reached == [], f"an OPTIONS with no ACL credential reached the MCP endpoint: {reached}"
    assert status == 401


@pytest.mark.asyncio
async def test_bug_1021_the_session_manager_is_not_run_for_an_options_without_a_credential(tmp_path, monkeypatch):
    """The real transport, counted where it starts work for a request."""
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    calls = []
    original = StreamableHTTPSessionManager.handle_request

    async def counted(self, scope, receive, send):
        calls.append(scope["method"])
        return await original(self, scope, receive, send)

    monkeypatch.setattr(StreamableHTTPSessionManager, "handle_request", counted)

    async def drive(app):
        return await _request(app)

    status, _ = await run_with_real_transport(_acl(tmp_path), drive)
    assert calls == [], f"the session manager handled {len(calls)} OPTIONS request(s) with no credential"
    assert status == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp", "/"])
@pytest.mark.parametrize("credential", ["token", "acl"])
async def test_bug_1021_an_options_without_a_credential_is_refused_while_oauth_is_configured(
    tmp_path, monkeypatch, credential, path
):
    """OAuth discovery exempts one path from the checks; every other OPTIONS keeps them.

    No Authorization header at all: in ACL mode a presented token would go on to
    the provider's verifier, and nothing here should leave the process.
    """
    _set_oauth(monkeypatch, True)
    app, reached = _make_app(TOKEN) if credential == "token" else _make_app("", acl_config=_acl(tmp_path))
    status, _body, headers = await _request_with_headers(app, path=path)
    assert reached == [], f"an OPTIONS without a credential reached the MCP endpoint with OAuth on: {reached}"
    assert status == 401
    # The 401 is the discovery one, so the request really met the OAuth-mode middleware.
    assert b"resource_metadata=" in headers.get(b"www-authenticate", b"")


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", ["token", "acl"])
async def test_bug_1021_an_authenticated_options_from_a_foreign_origin_is_refused(tmp_path, credential):
    """Not a preflight (no Access-Control-Request-Method), so CORS forwards it."""
    if credential == "token":
        app, reached = _make_app(TOKEN)
        auth = f"Bearer {TOKEN}"
    else:
        app, reached = _make_app("", acl_config=_acl(tmp_path))
        auth = "Bearer alpha-token"
    status, _ = await _request(app, headers=[("authorization", auth), ("origin", "https://elsewhere.example")])
    assert reached == [], f"an OPTIONS from another site reached the MCP endpoint: {reached}"
    assert status == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True], ids=["oauth-off", "oauth-on"])
async def test_bug_1021_without_authentication_an_options_for_a_foreign_host_is_refused(monkeypatch, oauth):
    _set_oauth(monkeypatch, oauth)
    app, reached = _make_app("")
    status, _ = await _request(app, headers=[("host", "rebound.example:8402")])
    assert reached == [], f"an unauthenticated OPTIONS for a foreign Host reached the MCP endpoint: {reached}"
    assert status == 421


@pytest.mark.asyncio
async def test_bug_1021_without_authentication_an_options_from_outside_is_reported(caplog):
    app, reached = _make_app("")
    with caplog.at_level("WARNING"):
        status, _ = await _request(app, headers=[("x-forwarded-for", "203.0.113.7")])
    assert status == 200 and reached == [("OPTIONS", "/mcp")]
    assert "UNAUTHENTICATED" in caplog.text and "x-forwarded-for" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp", "/"])
async def test_bug_1021_an_options_with_the_token_still_reaches_the_endpoint(path):
    """The check is a credential check, not a refusal of the method."""
    app, reached = _make_app(TOKEN)
    status, body = await _request(app, path=path, headers=[("authorization", f"Bearer {TOKEN}")])
    assert status == 200 and body == b"mcp"
    assert reached == [("OPTIONS", path)]


@pytest.mark.asyncio
async def test_bug_1021_a_browser_preflight_is_still_answered_by_cors_without_credentials():
    app, reached = _make_app(TOKEN)
    status, _ = await _request(
        app,
        headers=[
            ("origin", "https://claude.ai"),
            ("access-control-request-method", "POST"),
            ("access-control-request-headers", "authorization,content-type"),
        ],
    )
    assert status == 200
    assert reached == []


# ---- bug-1022


async def _ask(app, path, method="GET"):
    messages = []
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"", "headers": [],
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8402),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        messages.append(m)

    await app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], start.get("headers", []), body


@pytest.mark.asyncio
async def test_bug_1022_what_the_dashboard_answers_before_sign_in_does_not_carry_the_package_version():
    # The command line's dashboard answered /api/instance to any process before
    # sign-in; from 2.7.0a2 the local service serves the dashboard and that route
    # is gone. What it still answers without a session carries no version either.
    from cpersona.dashboard import loopback, remote
    from cpersona.dashboard.scope import Scope

    await database.get_db()
    app = remote.make_app(database.DB_PATH, door=loopback.Door(lambda: Scope(None)), again=loopback.AGAIN)
    answers = [
        await _ask(app, "/dashboard/"),
        await _ask(app, "/dashboard/app.js"),
        await _ask(app, "/dashboard/api/overview"),
        await _ask(app, "/dashboard/api/instance"),
        await _ask(app, "/dashboard/api/session"),
        await _ask(app, "/dashboard/api/session", method="POST"),
    ]
    assert [status for status, _h, _b in answers] == [200, 200, 401, 401, 405, 410]
    for status, headers, body in answers:
        assert __version__.encode() not in body, (status, body[:200])
        assert not any(__version__.encode() in value for _name, value in headers), headers
