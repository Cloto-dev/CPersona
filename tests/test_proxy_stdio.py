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


#: What the stand-in resolver answers; any other name does not resolve.
_RESOLVES = {
    "localhost.localdomain": ["::1", "127.0.0.1"],
    "mybox.local": ["fe80::1%en0", "172.16.0.5", "127.0.0.1"],
    "memory.example.com": ["203.0.113.5"],
}


@pytest.fixture
def resolver(monkeypatch):
    import socket

    looked_up = []

    def getaddrinfo(host, port, *args, **kwargs):
        looked_up.append(host)
        if host not in _RESOLVES:
            raise socket.gaierror(socket.EAI_NONAME, "not known")
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in _RESOLVES[host]]

    monkeypatch.setattr(proxy_stdio.socket, "getaddrinfo", getaddrinfo)
    return looked_up


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost.localdomain:8402/mcp",
        "http://mybox.local:8402/mcp",
    ],
)
def test_a_plain_http_name_that_resolves_to_a_loopback_address_is_refused(url, resolver):
    # bug-1049: not only localhost; the client tries every address such a name
    # resolves to, ::1 among them.
    refused = proxy_stdio._refused_remote_url(url)
    assert refused is not None and "http://127.0.0.1:8402/mcp" in refused and resolver


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8402/mcp",
        "http://LOCALHOST:8402/mcp",
        "http://localhost.:8402/mcp",
        "http://x.localhost:8402/mcp",
        "http://localhost/mcp",
        "HTTP://user@localhost:1/mcp",
    ],
)
def test_a_plain_http_endpoint_named_localhost_is_refused(url, resolver):
    # bug-1049: the client looks the name up on ::1 first, where another local
    # account could listen while the server holds 127.0.0.1.
    refused = proxy_stdio._refused_remote_url(url)
    assert refused is not None and "http://127.0.0.1" in refused and "http://[::1]" in refused


@pytest.mark.parametrize(
    ("url", "looked_up"),
    [
        ("https://localhost:8402/mcp", False),
        ("http://127.0.0.1:8402/mcp", False),
        ("http://[::1]:8402/mcp", False),
        ("http://notlocalhost:8402/mcp", True),
        ("http://localhost.example.com/mcp", True),
        ("https://memory.example.com/mcp", False),
        ("http://memory.example.com/mcp", True),
        ("https://localhost.localdomain/mcp", False),
        ("https://xn--i-7iq.ws/mcp", False),
        ("http://xn--zz:8402/mcp", True),
    ],
)
def test_an_endpoint_written_as_an_address_or_over_https_is_used(url, looked_up, resolver):
    # An address is connected to as written and a name over https is proven by the
    # server, so neither is looked up. A name that resolves elsewhere or not at all,
    # or an IDNA label that does not decode, is left to the request.
    assert proxy_stdio._refused_remote_url(url) is None
    assert bool(resolver) == looked_up, resolver


def test_the_refusal_names_the_path_but_not_the_query(resolver):
    refused = proxy_stdio._refused_remote_url("http://alice:pw@localhost:1/mcp?key=q-secret")
    assert "http://127.0.0.1:1/mcp" in refused
    assert "q-secret" not in refused and "pw" not in refused


def test_a_refused_endpoint_is_given_no_address_and_no_token(monkeypatch, caplog):
    monkeypatch.setattr(proxy_stdio, "REMOTE_URL", "http://localhost:1/mcp")
    monkeypatch.setattr(proxy_stdio, "AUTH_TOKEN", "a-test-token")
    with caplog.at_level("ERROR", logger="cpersona-proxy"):
        target = proxy_stdio._default_target()
    assert (target.url, target.token) == ("", "") and target.recover is not None
    assert any("names localhost" in r.getMessage() for r in caplog.records)


def test_the_proxy_sends_nothing_to_localhost_and_says_what_to_write():
    # End to end: listening at both loopback addresses on the port, neither is
    # reached, and the client's message is answered with the address to write.
    import os
    import socket
    import subprocess
    import sys

    v4 = socket.socket(socket.AF_INET)
    v4.bind(("127.0.0.1", 0))
    v4.listen(8)
    port = v4.getsockname()[1]
    listeners = [v4]
    try:
        v6 = socket.socket(socket.AF_INET6)
        v6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        v6.bind(("::1", port))
        v6.listen(8)
        listeners.append(v6)
    except OSError:
        pass  # no ::1 here: 127.0.0.1 alone is watched
    try:
        env = {k: v for k, v in os.environ.items() if not k.upper().endswith("_PROXY")}
        env |= {"CPERSONA_REMOTE_URL": f"http://localhost:{port}/mcp", "CPERSONA_AUTH_TOKEN": "a-test-token"}
        message = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {}}) + "\n"
        out = subprocess.run(
            [sys.executable, "-m", "cpersona.proxy_stdio"],
            input=message, env=env, capture_output=True, text=True, timeout=20,
        ).stdout
        answer = json.loads(out.strip().splitlines()[0])
        assert answer["id"] == 7 and f"http://127.0.0.1:{port}/mcp" in answer["error"]["message"]
        for sock in listeners:
            sock.settimeout(0.2)
            with pytest.raises(socket.timeout):
                sock.accept()
    finally:
        for sock in listeners:
            sock.close()
