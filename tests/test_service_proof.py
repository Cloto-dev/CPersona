"""Proving each connection to the local service (cpersona/_vendored_mcp_common/service_proof.py).

Each new TCP connection to the service is proven before anything else is sent on it,
so a program that holds the service's port -- most often one that took it after the
service stopped -- receives the proof question and nothing else: not the token, not a
message. The servers here are raw sockets, so that what a client sent is seen byte
for byte and every malformed answer can be given.
"""

import asyncio
import socket
import struct
import threading
import time
import types

import httpcore
import httpx
import pytest

from cpersona import proxy_stdio
from cpersona._vendored_mcp_common import service_proof

TOKEN = "the-service-token"


#: What a server's ``respond`` returns to reset the connection instead of answering.
_RESET = object()


class _Server:
    """A loopback port that answers each HTTP/1.1 request with ``respond(path, body,
    port)`` (the bytes to send, or None to send nothing) and keeps what it received,
    per connection.
    """

    def __init__(self, respond, port=0):
        self.respond = respond
        self.connections: list[bytearray] = []
        self.lines: list[bytes] = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self._open: list[socket.socket] = []
        self._done = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._done.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self._open.append(conn)
            received = bytearray()
            self.connections.append(received)
            threading.Thread(target=self._serve, args=(conn, received), daemon=True).start()

    def _serve(self, conn, received):
        buf = b""
        try:
            while True:
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    received += chunk
                    buf += chunk
                head, _, buf = buf.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n")[1:]:
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length":
                        length = int(value)
                while len(buf) < length:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    received += chunk
                    buf += chunk
                body, buf = buf[:length], buf[length:]
                self.lines.append(head.split(b"\r\n")[0])
                answer = self.respond(head.split(b" ")[1].decode(), body, self.port)
                if answer is None:
                    self._done.wait(10)
                    return
                if answer is _RESET:
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    conn.close()
                    return
                conn.sendall(answer)
        except OSError:
            return

    def requests(self) -> list[bytes]:
        """The request lines received, in order, over all connections."""
        return list(self.lines)

    def close(self):
        self._done.set()
        for conn in self._open:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        # On Linux a listening socket closed while another thread waits in accept()
        # keeps listening until that call returns, so the port could not be taken
        # again; shutting it down first ends the wait.
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def _http(body: bytes, status=b"200 OK", version=b"HTTP/1.1", extra=b"") -> bytes:
    return version + b" " + status + b"\r\nContent-Length: " + str(len(body)).encode() + b"\r\n" + extra + b"\r\n" + body


def _service(token=TOKEN):
    """The service as far as a client can tell: proves itself, then answers ok."""

    def respond(path, body, port):
        if path == service_proof.PATH:
            return _http(service_proof.answer(token, body, port).encode())
        return _http(b'{"ok": true}', extra=b"Content-Type: application/json\r\n")

    return respond


@pytest.fixture
def servers():
    made = []

    def make(respond, port=0):
        made.append(_Server(respond, port))
        return made[-1]

    yield make
    for server in made:
        server.close()


def _get(port, token=TOKEN, timeout=2.0):
    return service_proof.request("GET", f"http://127.0.0.1:{port}/api/v1/instance", token, timeout=timeout)


def _right_proof(path, body, port):
    return service_proof.answer(TOKEN, body, port).encode()


# Answers to the proof question that are not a proof this client can use, each with
# what makes it so. The ones that carry the right proof are refused for the form it
# comes in: an HTTP/1.0 answer or one closing the connection would leave nothing to
# send the request on, and bytes past the answer mean something else is speaking.
_UNUSABLE = {
    "wrong proof": lambda path, body, port: _http(service_proof.answer("another-token", body, port).encode()),
    "proof for another port": lambda path, body, port: _http(service_proof.answer(TOKEN, body, port + 1).encode()),
    "refused": lambda path, body, port: _http(_right_proof(path, body, port), status=b"401 Unauthorized"),
    "HTTP/1.0": lambda path, body, port: _http(_right_proof(path, body, port), version=b"HTTP/1.0"),
    "closes": lambda path, body, port: _http(_right_proof(path, body, port), extra=b"Connection: close\r\n"),
    "chunked": lambda path, body, port: b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n"
    + _right_proof(path, body, port)
    + b"\r\n0\r\n\r\n",
    "chunked with a length": lambda path, body, port: _http(
        _right_proof(path, body, port), extra=b"Transfer-Encoding: chunked\r\n"
    ),
    "bytes past the answer": lambda path, body, port: _http(_right_proof(path, body, port)) + b"HTTP/1.1 200 OK\r\n",
    "a long answer": lambda path, body, port: _http(b'{"service": "cpersona", "key": "' + b"0" * 64 + b'"}'),
    "no length": lambda path, body, port: b"HTTP/1.1 200 OK\r\n\r\n" + _right_proof(path, body, port),
    "an endless head": lambda path, body, port: b"HTTP/1.1 200 OK\r\n" + b"X: " + b"y" * 9000 + b"\r\n\r\n",
    "not HTTP": lambda path, body, port: b"SSH-2.0-OpenSSH\r\n\r\n",
}


@pytest.mark.parametrize("answer", sorted(_UNUSABLE))
def test_a_port_that_does_not_prove_itself_is_sent_the_question_and_nothing_else(servers, answer):
    respond = _UNUSABLE[answer]
    stranger = servers(lambda path, body, port: respond(path, body, port) if path == service_proof.PATH else _http(b"{}"))
    with pytest.raises(httpx.ConnectError):
        _get(stranger.port)
    assert stranger.requests() == [f"POST {service_proof.PATH} HTTP/1.1".encode()]
    received = b"".join(stranger.connections)
    assert TOKEN.encode() not in received and b"authorization" not in received.lower()


def test_a_connection_reset_while_it_is_proven_is_a_connection_that_failed(servers):
    # A read or write error would read as a request that may have run, and no caller
    # would send it to the next service.
    reset = servers(lambda path, body, port: _RESET)
    with pytest.raises(httpx.ConnectError):
        _get(reset.port)
    assert reset.requests() == [f"POST {service_proof.PATH} HTTP/1.1".encode()]


@pytest.mark.parametrize("what", ["resets", "never answers", "proves another token"])
def test_the_relay_recovers_from_a_port_that_does_not_prove_itself(servers, what):
    # After the service stopped, a program on its port resets the connection, says
    # nothing, or answers wrongly: each time nothing was sent but the question, so
    # the relay finds or starts the store's service and sends the message there.
    respond = {
        "resets": lambda path, body, port: _RESET,
        "never answers": lambda path, body, port: None,
        "proves another token": _UNUSABLE["wrong proof"],
    }[what]
    stranger = servers(respond)
    recovered = []

    async def recover(target, sent_with):
        recovered.append(sent_with)
        return "the store's service could not be started"

    target = proxy_stdio.Target(
        url=f"http://127.0.0.1:{stranger.port}/mcp/", token=TOKEN, recover=recover, trust_env=False, prove=True
    )
    out = asyncio.Queue()
    line = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"arguments":{"content":"a secret"}}}'

    async def relay():
        transport = service_proof.AsyncProvingTransport(lambda: target.token)
        async with httpx.AsyncClient(transport=transport, timeout=0.5, trust_env=False) as client:
            await proxy_stdio._forward(client, line, {}, out, None, target)

    asyncio.run(relay())
    assert recovered == [TOKEN]
    assert out.get_nowait().message == "the store's service could not be started"
    received = b"".join(stranger.connections)
    assert TOKEN.encode() not in received and b"a secret" not in received


def test_a_port_that_never_answers_the_question_is_not_sent_the_token(servers):
    silent = servers(lambda path, body, port: None)
    with pytest.raises(httpx.ConnectTimeout):
        _get(silent.port, timeout=0.3)
    assert TOKEN.encode() not in b"".join(silent.connections)


def test_each_step_of_a_proof_is_given_what_is_left_of_the_limit(monkeypatch):
    monkeypatch.setattr(service_proof, "time", types.SimpleNamespace(monotonic=lambda: 100.0))
    assert service_proof._deadline(3.0) == 103.0 and service_proof._left(103.0) == 3.0
    for past in (100.0, 99.5, 90.0):
        with pytest.raises(httpcore.ReadTimeout):
            service_proof._left(past)
    assert service_proof._deadline(None) is None and service_proof._left(None) is None


@pytest.mark.parametrize("client", ["one question", "a request", "the relay"])
def test_the_limit_is_for_the_whole_proof_and_not_for_each_read(client):
    # A program that took the port and sends a little again and again: each read ends
    # in time, and the question took as long as the program kept that up.
    done = threading.Event()

    def drip(sock):
        conn, _ = sock.accept()
        with conn:
            for _ in range(60):  # 3 s, then it closes
                if done.wait(0.05):
                    return
                try:
                    conn.sendall(b".")
                except OSError:
                    return

    async def relay(port):
        async with httpx.AsyncClient(transport=service_proof.AsyncProvingTransport(TOKEN), timeout=0.3) as http:
            await http.get(f"http://127.0.0.1:{port}/x")

    asks = {
        "one question": lambda port: service_proof.prove(port, TOKEN, 0.3),
        "a request": lambda port: _get(port, timeout=0.3),
        "the relay": lambda port: asyncio.run(relay(port)),
    }
    with socket.create_server(("127.0.0.1", 0)) as sock:
        thread = threading.Thread(target=drip, args=(sock,), daemon=True)
        thread.start()
        began = time.monotonic()
        try:
            with pytest.raises(httpx.TimeoutException):
                asks[client](sock.getsockname()[1])
            assert time.monotonic() - began < 2
        finally:
            done.set()
            thread.join(5)


def test_the_question_carries_a_fresh_nonce_and_not_the_token(servers):
    nonces = []

    def respond(path, body, port):
        if path == service_proof.PATH:
            nonces.append(body)
        return _service()(path, body, port)

    service = servers(respond)
    for _ in range(2):
        assert _get(service.port).json() == {"ok": True}
    assert [len(n) for n in nonces] == [service_proof.NONCE_BYTES] * 2 and nonces[0] != nonces[1]


def test_a_proven_connection_is_proven_once_and_carries_each_request(servers):
    service = servers(_service())
    with httpx.Client(transport=service_proof.ProvingTransport(TOKEN), trust_env=False) as client:
        for _ in range(3):
            response = client.get(f"http://127.0.0.1:{service.port}/api/v1/instance", headers={"Authorization": f"Bearer {TOKEN}"})
            assert response.json() == {"ok": True}
    assert len(service.connections) == 1
    assert service.requests() == [f"POST {service_proof.PATH} HTTP/1.1".encode()] + [b"GET /api/v1/instance HTTP/1.1"] * 3


def test_a_request_is_not_sent_through_a_proxy_named_in_the_environment(servers, monkeypatch):
    proxy = servers(lambda path, body, port: _http(b"{}"))
    for name in ("HTTP_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.port}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    service = servers(_service())
    assert _get(service.port).json() == {"ok": True}
    assert proxy.connections == []


def test_the_relay_sends_nothing_to_a_program_that_took_the_port_after_the_service_stopped(servers):
    # bug-960: the relay kept sending its client's messages and the token to the
    # recorded port after the service stopped, and passed on whatever answered 200.
    service = servers(_service())
    port = service.port
    target = proxy_stdio.Target(url=f"http://127.0.0.1:{port}/mcp/", token=TOKEN, trust_env=False, prove=True)
    message = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"store","arguments":{"content":"a secret"}}}'

    async def relay():
        async with proxy_stdio.http_client(target) as client:
            first = await client.post(target.url, content=message, headers={"Authorization": f"Bearer {TOKEN}"})
            service.close()
            impostor = servers(lambda path, body, port: _http(b'{"jsonrpc":"2.0","id":1,"result":{}}'), port=port)
            with pytest.raises(httpx.ConnectError):
                await client.post(target.url, content=message, headers={"Authorization": f"Bearer {TOKEN}"})
            return first, impostor

    first, impostor = asyncio.run(relay())
    assert first.json() == {"ok": True}
    assert impostor.requests() == [f"POST {service_proof.PATH} HTTP/1.1".encode()]
    received = b"".join(impostor.connections)
    assert TOKEN.encode() not in received and b"a secret" not in received


def test_each_new_connection_is_proven_against_the_token_current_then(servers):
    # The relay points its target at a new service, with a new token, when the old
    # one stops; the connections it opens from then on are proven against that one.
    old, new = servers(_service("old-token")), servers(_service("new-token"))
    target = proxy_stdio.Target(url="", token="old-token", trust_env=False, prove=True)

    async def relay():
        async with proxy_stdio.http_client(target) as client:
            answers = [(await client.get(f"http://127.0.0.1:{old.port}/x")).status_code]
            target.token = "new-token"
            answers.append((await client.get(f"http://127.0.0.1:{new.port}/x")).status_code)
            # A connection to the old port, opened now, is not proven by the old service.
            await client.aclose()
        async with proxy_stdio.http_client(target) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get(f"http://127.0.0.1:{old.port}/x")
        return answers

    assert asyncio.run(relay()) == [200, 200]


def test_a_remote_target_is_not_proven(servers):
    # A remote server is reached as it always was: it has no proof route.
    remote = servers(lambda path, body, port: _http(b"{}"))
    target = proxy_stdio.Target(url=f"http://127.0.0.1:{remote.port}/mcp", token="")

    async def post():
        async with proxy_stdio.http_client(target) as client:
            return await client.post(target.url, content=b"{}")

    assert asyncio.run(post()).status_code == 200
    assert remote.requests() == [b"POST /mcp HTTP/1.1"]


def test_only_plain_http_on_this_machine_is_reached():
    with pytest.raises(httpx.UnsupportedProtocol):
        service_proof.request("GET", "https://127.0.0.1:1/api/v1/instance", TOKEN, timeout=1)
