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
    monkeypatch.setattr(proxy_stdio, "REMOTE_URL", "https://memory.example.com/mcp")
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


def test_the_proxy_has_no_default_endpoint():
    # bug-1050: the old defaults (http://localhost:8402/mcp, then
    # http://127.0.0.1:8402/mcp) were plain http, where whatever listens at the
    # address receives the bearer token.
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "CPERSONA_REMOTE_URL"}
    url = subprocess.run(
        [sys.executable, "-c", "from cpersona import proxy_stdio; print(repr(proxy_stdio.REMOTE_URL))"],
        env=env, capture_output=True, text=True, check=True, timeout=60,
    ).stdout.strip()
    assert url == "''", url


@pytest.fixture
def lookups(monkeypatch):
    """The names looked up while the URL is judged: none should be."""
    import socket

    looked_up = []
    real = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        looked_up.append(host)
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return looked_up


@pytest.mark.parametrize(
    "url",
    [
        "https://memory.example.com/mcp",
        "HTTPS://memory.example.com/mcp",
        "https://127.0.0.1:8402/mcp",
        "https://localhost:8402/mcp",
        "https://xn--i-7iq.ws/mcp",
    ],
)
def test_an_https_endpoint_is_used(url, lookups):
    # The server proves itself with its certificate, whichever address answers.
    assert proxy_stdio._refused_remote_url(url) is None
    assert lookups == []


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8402/mcp",
        "http://[::1]:8402/mcp",
        "http://localhost:8402/mcp",
        "http://localhost.localdomain:8402/mcp",
        "http://memory.example.com/mcp",
        "http://172.16.0.5:8402/mcp",
        "HTTP://user@localhost:1/mcp",
        "ws://memory.example.com/mcp",
        "memory.example.com/mcp",
    ],
)
def test_any_other_endpoint_is_refused_with_what_to_use_instead(url, lookups):
    # bug-1050: over plain http the proxy cannot tell the server from another
    # program at the address, on this machine or on the network path.
    refused = proxy_stdio._refused_remote_url(url)
    assert refused is not None and refused.startswith("CPERSONA_REMOTE_URL is not an https address")
    assert "cpersona command" in refused and "https address" in refused
    assert lookups == []


@pytest.mark.parametrize("url", ["", "   "])
def test_an_unset_endpoint_is_refused_with_what_to_use_instead(url):
    refused = proxy_stdio._refused_remote_url(url)
    assert refused is not None and refused.startswith("CPERSONA_REMOTE_URL is not set")
    assert "cpersona command" in refused


@pytest.mark.parametrize("url", ["https://[::1/mcp", "https://", "https:///mcp", "https:host/mcp", "https:"])
def test_an_https_endpoint_that_cannot_be_read_is_refused(url):
    # With no host, httpx would take the URL for a path and the request would fail
    # without saying what to write.
    refused = proxy_stdio._refused_remote_url(url)
    assert refused is not None and refused.startswith("CPERSONA_REMOTE_URL is not a URL this proxy can read")
    assert "cpersona command" in refused


@pytest.mark.parametrize(
    "url",
    [
        "http://alice:p4ss@localhost:1/mcp?key=q-secret",
        "https://alice:p4ss@[::1/mcp?key=q-secret",
        "alice:p4ss@memory.example.com/mcp?key=q-secret",
    ],
)
def test_the_refusal_does_not_repeat_the_url(url):
    # It may carry a password or a key.
    refused = proxy_stdio._refused_remote_url(url)
    assert refused is not None
    assert "q-secret" not in refused and "p4ss" not in refused and "alice" not in refused


def test_the_endpoint_is_read_without_surrounding_spaces(monkeypatch):
    # httpx would take " https://..." for a path; the target and the check read the same value.
    monkeypatch.setattr(proxy_stdio, "REMOTE_URL", "  https://memory.example.com/mcp \n")
    target = proxy_stdio._default_target()
    assert target.url == "https://memory.example.com/mcp" and target.recover is None


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed_and_the_log_shows_no_secret(monkeypatch, caplog):
    # bug-1050: an https server (or whatever ends its TLS) answering 307 to a
    # plain-http address does not get the message sent there; and the start-up log
    # leaves out the URL's user, password and query.
    import httpx

    real = httpx.AsyncClient
    sent = []

    def handler(request):
        sent.append(str(request.url))
        return httpx.Response(307, headers={"location": "http://memory.example.com/mcp"})

    monkeypatch.setattr(proxy_stdio, "REMOTE_URL", "https://alice:p4ss@memory.example.com/mcp?key=q-secret")
    monkeypatch.setattr(proxy_stdio, "AUTH_TOKEN", "a-test-token")
    monkeypatch.setattr(proxy_stdio.httpx, "AsyncClient", lambda **kwargs: real(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr(proxy_stdio.threading, "Thread", _FakeThread)
    written = []
    monkeypatch.setattr(proxy_stdio, "_write_stdout", written.append)
    with caplog.at_level("INFO", logger="cpersona-proxy"):
        await proxy_stdio.main()
    assert len(sent) == 1 and sent[0].startswith("https://"), sent
    assert "HTTP 307" in json.loads(written[0])["error"]["message"]
    started = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Proxy starting")]
    assert started and "memory.example.com/mcp" in started[0], started
    assert "p4ss" not in started[0] and "q-secret" not in started[0] and "alice" not in started[0], started


def test_a_refused_endpoint_is_given_no_address_and_no_token(monkeypatch, caplog):
    monkeypatch.setattr(proxy_stdio, "REMOTE_URL", "http://127.0.0.1:1/mcp")
    monkeypatch.setattr(proxy_stdio, "AUTH_TOKEN", "a-test-token")
    with caplog.at_level("ERROR", logger="cpersona-proxy"):
        target = proxy_stdio._default_target()
    assert (target.url, target.token) == ("", "") and target.recover is not None
    assert any("is not an https address" in r.getMessage() for r in caplog.records)


def test_the_proxy_sends_nothing_over_plain_http_and_says_what_to_use():
    # bug-1050, end to end: the server at the configured loopback address has
    # stopped and something else listens there, as another account could. It
    # receives nothing, and the client's message is answered with what to use.
    import os
    import socket
    import subprocess
    import sys
    import threading

    listener = socket.socket(socket.AF_INET)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.2)
    port = listener.getsockname()[1]
    received, done = [], threading.Event()

    def stand_in():
        while not done.is_set():
            try:
                conn, _ = listener.accept()
            except (socket.timeout, OSError):
                continue
            with conn:
                conn.settimeout(2)
                try:
                    received.append(conn.recv(65536))
                except OSError:
                    received.append(b"")

    thread = threading.Thread(target=stand_in, daemon=True)
    thread.start()
    try:
        env = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY")}
        env |= {"CPERSONA_REMOTE_URL": f"http://127.0.0.1:{port}/mcp", "CPERSONA_AUTH_TOKEN": "a-test-token"}
        message = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {}}) + "\n"
        out = subprocess.run(
            [sys.executable, "-m", "cpersona.proxy_stdio"],
            input=message, env=env, capture_output=True, text=True, timeout=20,
        ).stdout
        done.set()
        thread.join(5)
        assert received == []
        answer = json.loads(out.strip().splitlines()[0])
        assert answer["id"] == 7 and "cpersona command" in answer["error"]["message"]
    finally:
        done.set()
        listener.close()
