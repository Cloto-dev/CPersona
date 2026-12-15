"""Execution tests for the remote stdio transport proxy."""

import json

import pytest

from cpersona import proxy_stdio


class _FakeResponse:
    status_code = 200
    headers = {"content-type": "text/event-stream"}
    text = 'data: {"id":1}\n\ndata:{"id":2}\n'


class _FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def post(self, url, content, headers):
        return _FakeResponse()


class _FakeThread:
    def __init__(self, target, args, daemon):
        self.queue, self.loop = args

    def start(self):
        self.loop.call_soon(self.queue.put_nowait, b'{"id":1}')
        self.loop.call_soon(self.queue.put_nowait, None)


@pytest.mark.asyncio
async def test_sse_data_lines_allow_optional_space(monkeypatch):
    written = []
    monkeypatch.setattr(proxy_stdio.httpx, "AsyncClient", lambda **kwargs: _FakeClient())
    monkeypatch.setattr(proxy_stdio.threading, "Thread", _FakeThread)
    monkeypatch.setattr(proxy_stdio, "_write_stdout", written.append)

    await proxy_stdio.main()

    assert written == ['{"id":1}', '{"id":2}']


@pytest.mark.parametrize(
    ("request_line", "expected_id"),
    [('{"jsonrpc":"2.0","id":42}', 42), ("{malformed", None)],
)
def test_write_error_always_emits_response(monkeypatch, request_line, expected_id):
    written = []
    monkeypatch.setattr(proxy_stdio, "_write_stdout", written.append)

    proxy_stdio._write_error(request_line, "remote failed")

    assert len(written) == 1
    error = json.loads(written[0])
    assert error == {
        "jsonrpc": "2.0",
        "id": expected_id,
        "error": {"code": -32000, "message": "remote failed"},
    }


def test_the_default_endpoint_is_the_address_and_port_the_server_listens_on():
    # bug-1049: not the name localhost, which the HTTP client looks up on ::1 before
    # 127.0.0.1, where the server listens by default: another local account
    # listening at [::1] on the port would receive the bearer token.
    import os
    import subprocess
    import sys
    from urllib.parse import urlsplit

    from cpersona import server

    env = {k: v for k, v in os.environ.items() if k not in ("CPERSONA_REMOTE_URL", "CPERSONA_HTTP_PORT")}
    url = subprocess.run(
        [sys.executable, "-c", "from cpersona import proxy_stdio; print(proxy_stdio.REMOTE_URL)"],
        env=env, capture_output=True, text=True, check=True, timeout=60,
    ).stdout.strip()
    parts = urlsplit(url)
    assert (parts.scheme, parts.hostname, parts.path) == ("http", "127.0.0.1", "/mcp"), url
    old = os.environ.pop("CPERSONA_HTTP_PORT", None)
    try:
        assert parts.port == server._resolve_http_port(), url
    finally:
        if old is not None:
            os.environ["CPERSONA_HTTP_PORT"] = old
