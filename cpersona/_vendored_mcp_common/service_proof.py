"""Telling the local service from whatever else answers on its port.

A relay, the dashboard and the importer reach the local service (cpersona/service.py)
on a loopback port, with a token they read from the service's record. A port is not
an identity: after the service stops, any program on the machine may take the port
it had, and a client that sends first would hand that program the token and the
message, and take its answer as the service's.

So every new TCP connection to the service is proven before anything else is sent
on it. The client sends a random nonce to ``POST /api/v1/proof``, without the token,
and the service answers with an HMAC that only a holder of the token can compute.
It covers the port the service bound, so a program that took the recorded port
cannot pass the question on to the real service on another port and return its
answer. Only once the answer matches does the client send its request, with the
token, on that connection; requests that reuse the connection are not proven again.
A service that stops takes its connections with it, so the next request opens a new
connection and is proven there.

The key is derived from the token rather than the token itself, and each use has its
own label, so the proof route never answers with a value that means anything
elsewhere.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator

import httpcore
import httpx

#: The route the service answers proofs on.
PATH = "/api/v1/proof"
#: The version of the proof below, which a service that answers it writes in its
#: record (cpersona/service.py).
VERSION = 1
#: The length of the nonce a client sends, and the only length the service accepts.
NONCE_BYTES = 32

#: How long the service waits for the nonce once the question's head has come. A
#: client sends both at once; the question is answered without the token, so what
#: sends a head and holds back its body must not keep the service waiting, or
#: keep it from stopping.
BODY_WAIT_SECS = 2.0

_KEY_LABEL = b"cpersona-proof-key-v1"
_PROOF_LABEL = b"cpersona-service-proof-v1"
# An answer is a hex SHA-256 HMAC; a response head longer than this is not one.
_MAX_HEAD_BYTES = 8192
_ANSWER_BYTES = 64


def _framed(*parts: bytes) -> bytes:
    # Each part is preceded by its length, so no two sequences of parts frame alike.
    return b"".join(len(part).to_bytes(4, "big") + part for part in parts)


def answer(token: str, nonce: bytes, port: int) -> str:
    """The proof the service holding ``token`` gives for ``nonce`` on ``port`` (hex)."""
    key = hmac.new(token.encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest()
    return hmac.new(key, _framed(_PROOF_LABEL, nonce, str(port).encode("ascii")), hashlib.sha256).hexdigest()



class Refused(Exception):
    """A proof question the service does not answer: it answers ``status`` with
    ``message`` instead."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


async def read_nonce(content_length: str | None, read_body: Callable[[], Awaitable[bytes]]) -> bytes:
    """The nonce of a proof question, read through ``read_body``.

    The service's side of the proof, whatever server it runs on: it passes the
    request's Content-Length header and a call that reads the request's body, and
    answers the nonce with :func:`answer`, or a :class:`Refused` with its status
    and message. The question is asked without the token, so the body is read only
    when its declared length is the nonce's, and so no more than that is ever read,
    and only for ``BODY_WAIT_SECS``: what sends the head and holds back the body
    cannot hold the service, which waits for the requests it runs before it stops.
    """
    refused = Refused(400, f"the body is a nonce of {NONCE_BYTES} bytes")
    if content_length != str(NONCE_BYTES):
        raise refused
    try:
        nonce = await asyncio.wait_for(read_body(), BODY_WAIT_SECS)
    except asyncio.TimeoutError:
        raise Refused(408, "the nonce did not come in time") from None
    if len(nonce) != NONCE_BYTES:
        raise refused
    return nonce


class ProofFailed(httpcore.ConnectError):
    """What answered on the port did not prove it holds the token. Nothing was sent
    on the connection but the proof request, which does not carry the token."""


def _question(host: str, port: int, nonce: bytes) -> bytes:
    return (
        f"POST {PATH} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        f"Content-Type: application/octet-stream\r\nContent-Length: {len(nonce)}\r\n\r\n"
    ).encode("ascii") + nonce


class _Reply:
    """The proof response, read from the connection a byte count at a time.

    Read exactly to the end of the response: anything after it would be read off the
    connection that is then handed on, and the service sends nothing before the next
    request, so more bytes mean something other than the service is answering.
    """

    def __init__(self) -> None:
        self.buf = b""
        self.length: int | None = None
        self.status = 0

    def feed(self, chunk: bytes) -> bool:
        """Take ``chunk``; True once the whole response is in."""
        if not chunk:
            raise ProofFailed("the connection closed before the proof was answered")
        self.buf += chunk
        if self.length is None:
            head, sep, _ = self.buf.partition(b"\r\n\r\n")
            if not sep:
                if len(self.buf) > _MAX_HEAD_BYTES:
                    raise ProofFailed("the answer to the proof is not an HTTP response")
                return False
            self._head(head)
            self.buf = self.buf[len(head) + 4 :]
        if len(self.buf) > self.length:
            raise ProofFailed("more was sent than the answer to the proof")
        return len(self.buf) == self.length

    def _head(self, head: bytes) -> None:
        lines = head.split(b"\r\n")
        version, _, rest = lines[0].partition(b" ")
        try:
            self.status = int(rest.split()[0])
        except (IndexError, ValueError):
            raise ProofFailed("the answer to the proof is not an HTTP response") from None
        if version != b"HTTP/1.1":
            # An HTTP/1.0 answer ends its connection, which cannot then carry the request.
            raise ProofFailed("the answer to the proof cannot be used on this connection")
        length = None
        for line in lines[1:]:
            name, _, value = line.partition(b":")
            name, value = name.strip().lower(), value.strip().lower()
            if name == b"content-length":
                try:
                    length = int(value)
                except ValueError:
                    raise ProofFailed("the answer to the proof has no usable length") from None
            elif name == b"transfer-encoding" or (name == b"connection" and value == b"close"):
                # Chunked bodies are not read here, and a connection about to close
                # cannot carry the request the proof is for.
                raise ProofFailed("the answer to the proof cannot be used on this connection")
        if length is None or not 0 <= length <= _ANSWER_BYTES:
            raise ProofFailed("the answer to the proof has no usable length")
        self.length = length

    def check(self, token: str, nonce: bytes, port: int) -> None:
        if self.status != 200:
            raise ProofFailed(f"the proof was answered with HTTP {self.status}")
        if not hmac.compare_digest(self.buf, answer(token, nonce, port).encode("ascii")):
            raise ProofFailed("the answer to the proof does not match the token")


def _unproven(error: Exception) -> ProofFailed:
    """A connection reset or broken while it was being proven: a connection that
    failed, like one that was refused, since nothing but the question was sent on
    it. Its own class (a read or write error) would read as a request that may have
    run, and a caller would not send it to the next service."""
    if isinstance(error, ProofFailed):
        return error
    return ProofFailed(f"the connection failed while it was being proven: {type(error).__name__}: {error}")


def _deadline(timeout: float | None) -> float | None:
    return None if timeout is None else time.monotonic() + timeout


def _left(deadline: float | None) -> float | None:
    """What is left until ``deadline``. The timeout is for the whole proof: given to
    each read anew, it never ran out on a program that took the service's port and
    keeps sending a little."""
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise httpcore.ReadTimeout("the answer did not end in time")
    return left


def _token_getter(token: str | Callable[[], str]) -> Callable[[], str]:
    return token if callable(token) else (lambda: token)


class _Backend(httpcore.NetworkBackend):
    """Opens TCP connections as usual and proves each before handing it on."""

    def __init__(self, token: Callable[[], str]):
        self._token = token
        self._inner = httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        deadline = _deadline(timeout)
        stream = self._inner.connect_tcp(
            host, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )
        try:
            token, nonce, reply = self._token(), os.urandom(NONCE_BYTES), _Reply()
            stream.write(_question(host, port, nonce), timeout=_left(deadline))
            while not reply.feed(stream.read(_MAX_HEAD_BYTES, timeout=_left(deadline))):
                pass
            reply.check(token, nonce, port)
        except httpcore.TimeoutException as e:
            stream.close()
            raise httpcore.ConnectTimeout(f"the proof was not answered in time: {e}") from None
        except (httpcore.NetworkError, OSError) as e:
            stream.close()
            raise _unproven(e) from None
        except BaseException:
            stream.close()
            raise
        return stream

    def connect_unix_socket(self, *args, **kwargs):
        raise httpcore.UnsupportedProtocol("the local service is reached over TCP")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class _AsyncBackend(httpcore.AsyncNetworkBackend):
    """The asynchronous :class:`_Backend`, for the relay."""

    def __init__(self, token: Callable[[], str]):
        self._token = token
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        deadline = _deadline(timeout)
        stream = await self._inner.connect_tcp(
            host, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )
        try:
            token, nonce, reply = self._token(), os.urandom(NONCE_BYTES), _Reply()
            await stream.write(_question(host, port, nonce), timeout=_left(deadline))
            while not reply.feed(await stream.read(_MAX_HEAD_BYTES, timeout=_left(deadline))):
                pass
            reply.check(token, nonce, port)
        except httpcore.TimeoutException as e:
            await stream.aclose()
            raise httpcore.ConnectTimeout(f"the proof was not answered in time: {e}") from None
        except (httpcore.NetworkError, OSError) as e:
            await stream.aclose()
            raise _unproven(e) from None
        except BaseException:
            await stream.aclose()
            raise
        return stream

    async def connect_unix_socket(self, *args, **kwargs):
        raise httpcore.UnsupportedProtocol("the local service is reached over TCP")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


# httpcore's exceptions and the httpx ones its callers catch, as httpx's own
# transport maps them: each to the most specific httpx class that matches.
_EXCEPTIONS: tuple[tuple[type[Exception], type[httpx.HTTPError]], ...] = (
    (httpcore.TimeoutException, httpx.TimeoutException),
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
    (httpcore.ProtocolError, httpx.ProtocolError),
    (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
)


def _mapped(exc: Exception) -> httpx.HTTPError | None:
    found = None
    for theirs, ours in _EXCEPTIONS:
        if isinstance(exc, theirs) and (found is None or issubclass(ours, found)):
            found = ours
    return None if found is None else found(str(exc))


def _core_request(request: httpx.Request) -> httpcore.Request:
    if request.url.scheme != "http":
        raise httpx.UnsupportedProtocol("the local service is reached over plain HTTP on loopback")
    return httpcore.Request(
        method=request.method,
        url=httpcore.URL(
            scheme=request.url.raw_scheme,
            host=request.url.raw_host,
            port=request.url.port,
            target=request.url.raw_path,
        ),
        headers=request.headers.raw,
        content=request.stream,
        extensions=request.extensions,
    )


# httpx's defaults (httpx.Limits): the relay's clients never come near them.
_POOL = {"max_connections": 100, "max_keepalive_connections": 20, "keepalive_expiry": 5.0, "retries": 0}


class _Stream(httpx.SyncByteStream):
    def __init__(self, inner: Iterable[bytes]):
        self._inner = inner

    def __iter__(self) -> Iterator[bytes]:
        try:
            yield from self._inner
        except Exception as e:
            mapped = _mapped(e)
            if mapped is None:
                raise
            raise mapped from e

    def close(self) -> None:
        if hasattr(self._inner, "close"):
            self._inner.close()


class _AsyncStream(httpx.AsyncByteStream):
    def __init__(self, inner):
        self._inner = inner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for part in self._inner:
                yield part
        except Exception as e:
            mapped = _mapped(e)
            if mapped is None:
                raise
            raise mapped from e

    async def aclose(self) -> None:
        if hasattr(self._inner, "aclose"):
            await self._inner.aclose()


class ProvingTransport(httpx.BaseTransport):
    """An httpx transport whose every new connection is proven (see the module).

    ``token`` is the token, or a function returning the one to prove against now.
    """

    def __init__(self, token: str | Callable[[], str]):
        self._connections = httpcore.ConnectionPool(network_backend=_Backend(_token_getter(token)), **_POOL)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            response = self._connections.handle_request(_core_request(request))
        except Exception as e:
            mapped = _mapped(e)
            if mapped is None:
                raise
            raise mapped from e
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_Stream(response.stream),
            extensions=response.extensions,
        )

    def close(self) -> None:
        self._connections.close()


class AsyncProvingTransport(httpx.AsyncBaseTransport):
    """The asynchronous :class:`ProvingTransport`, for the relay."""

    def __init__(self, token: str | Callable[[], str]):
        self._connections = httpcore.AsyncConnectionPool(
            network_backend=_AsyncBackend(_token_getter(token)), **_POOL
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            response = await self._connections.handle_async_request(_core_request(request))
        except Exception as e:
            mapped = _mapped(e)
            if mapped is None:
                raise
            raise mapped from e
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_AsyncStream(response.stream),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._connections.aclose()


def prove(port: int, token: str, timeout: float) -> None:
    """Return when the service on ``port`` proves it holds ``token``; raise otherwise:
    ``httpx.TimeoutException`` when it did not answer in ``timeout`` seconds, another
    ``httpx.HTTPError`` when nothing listens there or what does is not that service.

    Nothing but the question is sent, so the token stays here, and the service does
    not count the question as use (it stops when idle all the same).
    """
    try:
        _Backend(lambda: token).connect_tcp("127.0.0.1", port, timeout=timeout).close()
    except Exception as e:
        mapped = _mapped(e)
        if mapped is None:
            raise
        raise mapped from None


def request(method: str, url: str, token: str, *, headers: dict | None = None, **kwargs) -> httpx.Response:
    """One request to the local service at ``url``, with ``token``, on a proven connection.

    ``trust_env=False``: the request goes to this machine, never through a proxy
    named in the environment, which would otherwise receive the token.
    """
    with httpx.Client(transport=ProvingTransport(token), trust_env=False) as client:
        return client.request(method, url, headers={**(headers or {}), "Authorization": f"Bearer {token}"}, **kwargs)
