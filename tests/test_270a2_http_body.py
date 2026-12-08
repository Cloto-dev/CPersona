"""bug-959: a request body over the budget is refused before the server holds it.

The streamable-HTTP transport buffers a request body whole before parsing it,
and it was handed a body limit of ``sys.maxsize``, so the only bound on that
buffer was RequestBodyBudgetMiddleware -- which, under the shipped ``warn``
mode, counts the body and delivers it in full. Any caller that passed the
credential check, an ACL client with no grants included, could therefore make
the one shared process hold a body of any size. So could anyone at all with an
OPTIONS request, which was forwarded to the MCP mounts without credentials until
bug-1021.

These tests drive the real transport and count the body bytes the server
pulls, which is the bound itself: a server that answers 413 after reading the
whole body has refused the request while paying its full cost.
"""

import asyncio
import json
import sys

import pytest
from transport_harness import run_with_real_transport, write_acl_config

from cpersona import config, server

BUDGET = 4096
CHUNK = 1024
# Sixteen times the budget: far enough past it that a bound and its absence
# cannot be confused, small enough to keep every test well under a second.
PAD = BUDGET * 16


def _acl_without_grants(tmp_path):
    """An ACL with one listed client whose only grant is `none`."""
    return write_acl_config(
        tmp_path,
        [{"client_id": "nobody", "token": "no-grants-token", "grants": {"beta": "none"}}],
    )


async def _send(app, method, *, token="", declare_length=False):
    """One request through the full ASGI stack with a body far past the budget.

    The body arrives in 1 KiB chunks, as a client streams it. Returns the
    status and the number of body bytes the server pulled from the client.
    """
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "no_such_tool", "arguments": {"pad": "x" * PAD}},
        }
    ).encode()
    chunks = [body[i : i + CHUNK] for i in range(0, len(body), CHUNK)]
    headers = [
        (b"content-type", b"application/json"),
        (b"accept", b"application/json, text/event-stream"),
    ]
    if token:
        headers.append((b"authorization", b"Bearer " + token.encode()))
    if declare_length:
        headers.append((b"content-length", str(len(body)).encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 51234),
        "server": ("127.0.0.1", 8402),
    }
    pulled = {"bytes": 0, "next": 0}

    async def receive():
        i = pulled["next"]
        if i >= len(chunks):
            # As in transport_harness: never signal a disconnect, the server
            # closes a served response itself.
            await asyncio.Event().wait()
        pulled["next"] = i + 1
        pulled["bytes"] += len(chunks[i])
        return {"type": "http.request", "body": chunks[i], "more_body": i + 1 < len(chunks)}

    messages = []

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)
    start = next((m for m in messages if m["type"] == "http.response.start"), None)
    assert len(body) > PAD, "the fixture must send a body far past the budget"
    return (start or {}).get("status"), pulled["bytes"]


def test_bug_959_the_shipped_mode_refuses_a_body_over_the_budget():
    """The default is the refusal, not the report."""
    assert config.HTTP_BODY_LIMIT_MODE == "reject"


@pytest.mark.parametrize("mode", ["warn", "reject", "strict", "off"])
def test_bug_959_the_transport_limit_is_the_budget_in_every_mode_but_off(monkeypatch, mode):
    """The transport's own buffer is bounded by the budget unless the operator turns it off.

    ``strict`` stands for a misspelt mode: it is not ``off``, so it must not lift
    the bound. ``off`` keeps what it always meant, no accounting and no limit.
    """
    monkeypatch.setattr(config, "HTTP_MAX_BODY_BYTES", BUDGET)
    monkeypatch.setattr(config, "HTTP_BODY_LIMIT_MODE", mode)
    limit = server._http_session_manager().max_request_body_size
    assert limit == (sys.maxsize if mode == "off" else BUDGET)


@pytest.mark.parametrize("budget", [0, -1])
def test_bug_959_a_budget_below_one_still_builds_the_transport(monkeypatch, budget):
    """The SDK refuses a limit below 1; a budget below 1 must not stop the server starting.

    The setting is parsed as any integer, so a negative budget reaches here too.
    """
    monkeypatch.setattr(config, "HTTP_MAX_BODY_BYTES", budget)
    monkeypatch.setattr(config, "HTTP_BODY_LIMIT_MODE", "reject")
    assert server._http_session_manager().max_request_body_size == 1


def test_bug_959_the_local_service_serves_through_the_factory(monkeypatch):
    """The local service a stdio launch relays to gets the same bounded transport.

    It builds its session manager separately from the HTTP server, so a
    construction of its own would keep every transport test green while it
    buffered a body of any size.
    """

    class Built(Exception):
        pass

    class BuiltElsewhere(Exception):
        pass

    def factory():
        raise Built

    def build_app(*_args, **_kwargs):
        # Reached only when the session manager came from somewhere else.
        raise BuiltElsewhere

    monkeypatch.setenv("CPERSONA_SERVICE_TOKEN", "service-token")
    monkeypatch.setattr(server, "_http_session_manager", factory)
    monkeypatch.setattr(server, "_build_local_service_app", build_app)
    with pytest.raises(Built):
        asyncio.run(server._run_local_service())


@pytest.mark.asyncio
@pytest.mark.parametrize("declare_length", [True, False], ids=["content-length", "no-length"])
async def test_bug_959_warn_mode_does_not_buffer_a_body_past_the_budget(
    monkeypatch, tmp_path, declare_length
):
    """A principal with no grants cannot make the server hold a body past the budget.

    Under ``warn`` the budget delivers the body, so the transport behind it is
    the bound: it refuses an honest Content-Length before reading a byte, and
    an undeclared body within one chunk of the budget.
    """
    monkeypatch.setattr(config, "HTTP_MAX_BODY_BYTES", BUDGET)
    monkeypatch.setattr(config, "HTTP_BODY_LIMIT_MODE", "warn")

    async def drive(app):
        return await _send(app, "POST", token="no-grants-token", declare_length=declare_length)

    status, pulled = await run_with_real_transport(_acl_without_grants(tmp_path), drive)
    assert pulled <= (0 if declare_length else BUDGET + CHUNK), (
        f"the server pulled {pulled} body bytes against a budget of {BUDGET}"
    )
    assert status == 413


@pytest.mark.asyncio
async def test_bug_959_the_shipped_mode_stops_reading_at_the_budget(monkeypatch, tmp_path):
    """With nothing but the budget configured, the oversized body is not read."""
    monkeypatch.setattr(config, "HTTP_MAX_BODY_BYTES", BUDGET)

    async def drive(app):
        return await _send(app, "POST", token="no-grants-token")

    status, pulled = await run_with_real_transport(_acl_without_grants(tmp_path), drive)
    assert pulled <= BUDGET + CHUNK, f"the server pulled {pulled} body bytes against a budget of {BUDGET}"
    assert status == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["warn", None], ids=["warn", "shipped-default"])
async def test_bug_959_an_unauthenticated_options_body_is_not_buffered_past_the_budget(
    monkeypatch, tmp_path, mode
):
    """An OPTIONS without credentials is refused before the transport (bug-1021); its body is bounded all the same."""
    monkeypatch.setattr(config, "HTTP_MAX_BODY_BYTES", BUDGET)
    if mode is not None:
        monkeypatch.setattr(config, "HTTP_BODY_LIMIT_MODE", mode)

    async def drive(app):
        return await _send(app, "OPTIONS")

    _, pulled = await run_with_real_transport(_acl_without_grants(tmp_path), drive)
    assert pulled <= BUDGET + CHUNK, (
        f"an unauthenticated OPTIONS made the server pull {pulled} body bytes against a budget of {BUDGET}"
    )
