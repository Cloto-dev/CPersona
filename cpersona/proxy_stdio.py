"""
CPersona stdio-to-HTTP proxy for Claude Code.

Bridges local MCP stdio transport to a remote CPersona Streamable HTTP server,
enabling Claude Code (which only supports stdio MCP) to use a remote DB.

Env vars:
  CPERSONA_REMOTE_URL          - The server's https MCP endpoint (required). Nothing is
                                 sent to any other address.
  CPERSONA_AUTH_TOKEN          - Bearer token for authentication (required)
  CPERSONA_PROXY_MAX_INFLIGHT  - Messages accepted from stdin but not yet answered
                                 (default: 8). Also the cap on concurrent POSTs.

``cpersona proxy --remote ID`` runs the same proxy for a server registered in the
desktop app CPersona+, which gives the address and the token (cpersona/remotes.py).
"""

import asyncio
import json
import logging
import os
import sys
import threading
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import NamedTuple

import httpx

logger = logging.getLogger("cpersona-proxy")

# bug-1050: https only, and no default. Over plain http the proxy cannot tell the
# server from whatever listens at the address (see _refused_remote_url).
# bug-1049, a name for a loopback address over plain http, is one case of it.
REMOTE_URL = os.environ.get("CPERSONA_REMOTE_URL", "")
AUTH_TOKEN = os.environ.get("CPERSONA_AUTH_TOKEN", "")

# bug-253: how many messages may be read from stdin without having been answered
# yet. It doubles as the concurrency cap, because a message is only read once a
# slot is free, so at most this many POSTs can be in flight. 8 keeps every
# concurrent forward on a pooled connection (httpx keeps 20 keep-alive
# connections by default, so nothing here forces a new handshake) while being
# far above what one MCP client has outstanding in practice (an initialize, a
# few tool calls, the odd notification).
DEFAULT_MAX_INFLIGHT = 8


@dataclass
class Target:
    """Where the bridge forwards to.

    The module-level ``REMOTE_URL`` / ``AUTH_TOKEN`` describe a remote server and
    are the default. The local service relay (cpersona/service.py) passes its own:
    the service's loopback address and token, the connection header, and
    ``recover``, awaited once when the service did not take a message -- nothing
    listens at ``url``, or what answers there refused it unread (401, 503) -- with
    the token the failed message was sent with. It points ``url`` / ``token`` at
    the service it finds and returns None when the message can go again there, or
    returns what the client is told instead (the message is then not sent). An
    empty ``url`` is a relay that has no service yet: ``recover`` is awaited with
    ``None`` before each message is sent, until it finds one.

    ``trust_env`` is whether the HTTP client takes a proxy from ``HTTP_PROXY`` /
    ``ALL_PROXY`` or the system settings. A remote server may well be reached
    through one; the local service is on this machine, and a proxy would receive
    its token and every message.

    ``prove`` is whether each new connection is proven before a message is sent on
    it (cpersona/_vendored_mcp_common/service_proof.py), against the token current when it is opened:
    for the local service, whose port another program may hold once it has stopped.
    A proof that fails is a connection that failed, which ``recover`` handles.

    ``expired`` is set for a remote server whose token ``recover`` fetches and renews
    (cpersona/remotes.py): what the client is told when the server refuses (401) a token
    that was just renewed. Such a server is not one to find again, so only a 401 awaits
    ``recover`` there: a 503 may come from anything in front of it, and a connection that
    fails needs no new token. What the client is told of the server is then told with the
    token struck out, should the server repeat it.

    ``stale`` is asked before each message whether ``url`` / ``token`` may no longer be
    the ones to use; ``recover`` is then awaited with ``None`` first.
    """

    url: str
    token: str
    headers: dict = field(default_factory=dict)
    recover: Callable[["Target", str], Awaitable[str | None]] | None = None
    trust_env: bool = True
    prove: bool = False
    expired: str | None = None
    stale: Callable[[], bool] = lambda: False


#: What a client is told to do when the proxy sends nothing.
_INSTEAD = (
    "For a server on this machine, run the cpersona command in place of this proxy, with the "
    "server's CPERSONA_DB_PATH: it relays to the local service for that store, which proves "
    "itself before the token is sent. For a server on another machine, or in a container or a "
    "virtual machine whose store this machine cannot open, serve it over https and write its "
    "https address."
)


def _refused_remote_url(url: str) -> str | None:
    """Why the proxy sends nothing to ``url``, or None.

    bug-1050: only an https address is used. Over plain http the proxy cannot tell
    the server from whatever listens at the address: another account on this machine
    that took the address and port while the server was stopped, or anything on the
    network path, would receive the bearer token and have its answers taken as the
    server's. Over https the server proves itself with its certificate. The URL is
    read as the HTTP client reads it, and is not repeated: it may carry a password or
    a key.
    """
    if not url.strip():
        return f"CPERSONA_REMOTE_URL is not set, so this proxy has no server to send to. {_INSTEAD}"
    try:
        parts = httpx.URL(url)
        readable = bool(parts.raw_host)  # as connected to: .host IDNA-decodes and may raise
    except (httpx.InvalidURL, TypeError, ValueError):
        parts, readable = None, False
    if parts is not None and parts.scheme != "https":
        return (
            "CPERSONA_REMOTE_URL is not an https address, so this proxy sends it nothing: over plain "
            "http, whatever listens at that address, such as another account on this machine that "
            f"took the port while the server was stopped, would receive the token. {_INSTEAD}"
        )
    if not readable:
        # Unparsable, or https with no host, which the client would take for a path.
        return f"CPERSONA_REMOTE_URL is not a URL this proxy can read, so it sends nothing. {_INSTEAD}"
    return None


def _shown(url: str) -> str:
    """``url`` as it may be logged: without its user, password and query."""
    try:
        return str(httpx.URL(url).copy_with(username=None, password=None, query=None))
    except (httpx.InvalidURL, TypeError, ValueError):
        return "(an unreadable URL)"


def _default_target() -> Target:
    from cpersona import service

    # Read as the request would use it: httpx takes " https://..." for a path.
    url = REMOTE_URL.strip()
    refused = _refused_remote_url(url)
    if refused is not None:
        logger.error("%s", refused)

        async def refuse(target: Target, token: str | None) -> str:
            return refused

        # No address: each message is answered with why, and nothing is sent.
        return Target(url="", token="", recover=refuse)
    return Target(url=url, token=AUTH_TOKEN, headers=service.tool_surface_headers())


#: What the local service answers a message it did not read with: 401, a token
#: that is not its own (the port now belongs to another service or program), and
#: 503, a service that is stopping. Nothing ran, so the message can go to the
#: service recovery finds.
UNREAD_STATUSES = frozenset({401, 503})

#: What a remote server whose token can be renewed (``Target.expired``) answers a
#: message it did not read with: the token was refused before anything ran.
REFUSED_TOKEN_STATUSES = frozenset({401})


def _max_inflight() -> int:
    """Resolve the in-flight cap from the environment, clamped to a usable value."""
    raw = os.environ.get("CPERSONA_PROXY_MAX_INFLIGHT", "").strip()
    if not raw:
        return DEFAULT_MAX_INFLIGHT
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "Ignoring non-integer CPERSONA_PROXY_MAX_INFLIGHT=%r; using %d", raw, DEFAULT_MAX_INFLIGHT
        )
        return DEFAULT_MAX_INFLIGHT
    if value < 1:
        logger.warning("CPERSONA_PROXY_MAX_INFLIGHT=%d is below 1; using 1", value)
        return 1
    return value


def _read_stdin_lines(queue: asyncio.Queue, loop: asyncio.AbstractEventLoop, slots=None):
    """Read lines from stdin in a background thread (Windows-compatible).

    bug-253: ``slots`` is the backpressure gate. A slot is taken BEFORE the next
    line is read and returned by the forwarder that answers it, so stdin is not
    drained faster than the remote answers and the hand-off queue cannot grow
    without bound. Reading first and gating afterwards would let one extra line
    through per cycle and, more importantly, would not be "stop reading".

    The EOF sentinel is pushed without a slot: once EOF has been READ, shutdown
    is never gated on work that is still in flight. The read itself is another
    matter — while the cap is saturated, NOTHING further is read, the next
    request, a notifications/cancelled and the EOF alike. That is the price of
    genuine backpressure: prompt cancel delivery is only guaranteed while fewer
    than max_inflight requests are outstanding; at saturation the head-of-line
    wait returns, bounded by the cap rather than by one request.
    """
    try:
        stream = sys.stdin.buffer
        while True:
            if slots is not None:
                slots.acquire()
            line = stream.readline()
            if not line:
                if slots is not None:
                    slots.release()
                break
            line = line.strip()
            if not line:
                # A blank line owes no answer, so nothing will release its slot.
                if slots is not None:
                    slots.release()
                continue
            loop.call_soon_threadsafe(queue.put_nowait, line)
    except (EOFError, OSError):
        pass
    finally:
        loop.call_soon_threadsafe(queue.put_nowait, None)


class _ErrorFor(NamedTuple):
    """An output item asking the writer to emit the error owed for a request line."""

    request_line: bytes | str
    message: str


async def _stdout_writer(out_queue: asyncio.Queue):
    """Drain the output queue; the only coroutine that ever touches stdout.

    bug-253: with forwards running concurrently the responses no longer arrive
    in request order, so emission is funnelled through one consumer. Items are
    whole responses (a JSON reply is one line, an SSE body can be several), which
    is what keeps the lines of one response contiguous instead of interleaved
    with another response that happened to finish in between.
    """
    while True:
        item = await out_queue.get()
        if item is None:
            return
        # Per-item guard: one poisoned response must not kill the only consumer.
        # An unguarded writer dies silently here (create_task holds the exception
        # until the final await), and the bridge then keeps reading stdin and
        # POSTing to the remote while emitting nothing — side effects execute,
        # answers never arrive, and nothing is logged for the whole session.
        # With the guard, that one request stays unanswered (its client times
        # out, same as a transport error) and every later response still flows.
        try:
            if isinstance(item, _ErrorFor):
                _write_error(item.request_line, item.message)
            else:
                for message in item:
                    _write_stdout(message)
        except Exception:
            logger.exception("Failed to emit a response; dropping it and continuing")


class _NotJsonRpc(ValueError):
    """A successful remote response whose body is not a JSON-RPC message."""


def _json_rpc_payload(text: str):
    """``text`` parsed as a JSON-RPC message (an object) or batch (an array), else None."""
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _struck(text: str, secret: str) -> str:
    """``text`` without ``secret``, also as JSON may write it: with ``\\/`` for ``/``."""
    if secret:
        text = text.replace(secret, "[token]").replace(secret.replace("/", "\\/"), "[token]")
    return text


def _quoted(text: str, secret: str = "") -> str:
    """The start of what a server answered, as an error or the log repeats it, with
    ``secret`` struck out of it: before the cut, which could leave a part of it."""
    return _struck(text, secret).strip()[:200]


def _response_messages(response: httpx.Response, secret: str = "") -> list[str]:
    """Extract the JSON-RPC messages carried by a successful remote response.

    Raises ``_NotJsonRpc`` when the body carries data but no JSON-RPC message.
    A 2xx status says nothing about the body: an SSO proxy's sign-in page, a
    web root's fallback page or a mistyped CPERSONA_REMOTE_URL all answer 200
    with HTML, and writing that to stdout is the stream corruption the status
    guard in _forward exists to prevent -- non-JSON lines for the client's
    reader, and no reply for the request that is waiting. ``secret`` is struck out
    of what is logged.
    """
    content_type = response.headers.get("content-type", "")
    messages: list[str] = []
    if "text/event-stream" in content_type:
        # SSE: extract data lines
        rejected: list[str] = []
        for sse_line in response.text.split("\n"):
            # bug-135: SSE permits data fields with or without a space.
            if sse_line.startswith("data:"):
                data = sse_line[len("data:") :].strip()
                if not data:
                    continue
                if _json_rpc_payload(data) is None:
                    rejected.append(data)
                else:
                    messages.append(data)
        if rejected:
            if not messages:
                raise _NotJsonRpc(rejected[0])
            # The messages that did arrive are still owed to the client; only
            # the lines its reader could not parse are held back.
            logger.warning(
                "Dropped %d SSE data line(s) that are not JSON-RPC messages: %r",
                len(rejected),
                _quoted(rejected[0], secret),
            )
    else:
        # JSON response
        text = response.text.strip()
        if text:
            parsed = _json_rpc_payload(text)
            if parsed is None:
                raise _NotJsonRpc(text)
            if "\n" in text or "\r" in text:
                # One message is one line on stdout. A line break in valid JSON
                # sits between tokens (inside a string it is escaped), so the
                # compact form carries the same message in a single frame.
                text = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
            messages.append(text)
    return messages


async def _forward(
    client: httpx.AsyncClient,
    line: bytes | str,
    session: dict,
    out_queue: asyncio.Queue,
    slots=None,
    target: Target | None = None,
):
    """Forward one stdin message to the remote and queue whatever it owes back.

    bug-253: this used to be the body of the read loop, which made the bridge a
    strictly serial pump — one round trip (up to the 300 s read timeout) blocked
    every other message on the connection, and a notifications/cancelled for the
    stuck request could not be delivered until that request finished, i.e. never.
    JSON-RPC allows several outstanding requests on one connection and the remote
    is stateless, so each message is now its own task.
    """
    if target is None:
        target = _default_target()
    # The token this message is sent with: another message's recovery may point the
    # target at a new service before this one's recovery runs.
    sent_with = ""

    def secret() -> str:
        return "" if target.expired is None else sent_with

    def owe_error(message: str) -> None:
        # The one way out for what is said of the server's answer: its status line, its
        # headers and an error made of them can repeat the token too.
        out_queue.put_nowait(_ErrorFor(line, _struck(message, secret())))

    try:

        def headers_now() -> dict:
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **target.headers,
            }
            if target.token:
                headers["Authorization"] = f"Bearer {target.token}"
            # Read at send time, not at loop time, so a session id established by
            # an earlier response is picked up by later requests.
            if session.get("id"):
                headers["Mcp-Session-Id"] = session["id"]
            return headers

        if target.recover is not None and (not target.url or target.stale()):
            # No service yet: the relay's first attempt found none. Each message
            # asks again, and one that still finds none is answered with why.
            refusal = await target.recover(target, None)
            if refusal is not None:
                owe_error(refusal)
                return
        try:
            sent_with = target.token
            unread_statuses = UNREAD_STATUSES if target.expired is None else REFUSED_TOKEN_STATUSES
            try:
                response = await client.post(target.url, content=line, headers=headers_now())
                unread = target.recover is not None and response.status_code in unread_statuses
            except (httpx.ConnectError, httpx.ConnectTimeout):
                # Nothing was sent: no connection, or one whose proof failed or
                # was not answered in time (cpersona/_vendored_mcp_common/service_proof.py).
                if target.recover is None or target.expired is not None:
                    raise
                unread = True
            if unread:
                # Nothing listens -- the local service stopped (idle, crashed, or the
                # machine slept through its idle period) -- or what answers refused
                # the message unread. Nothing ran, so the message can go again once
                # a service answers -- once, so a service that cannot start reports
                # instead of looping. Not when recovery says otherwise: a service
                # started anew holds none of the state the old one had for this
                # client, which the client is told first.
                refusal = await target.recover(target, sent_with)
                if refusal is not None:
                    owe_error(refusal)
                    return
                sent_with = target.token
                response = await client.post(target.url, content=line, headers=headers_now())
                if target.expired is not None and response.status_code in unread_statuses:
                    owe_error(target.expired)
                    return
        except (httpx.TransportError, httpx.HTTPError) as e:
            # bug-051: catch the whole transport/HTTP hierarchy, not just
            # ConnectError + ReadTimeout. ConnectTimeout/PoolTimeout/WriteTimeout
            # (TimeoutException) and RemoteProtocolError (ProtocolError) are
            # NEITHER of those, so before this any of them escaped the loop and
            # killed main() — a single transient network blip permanently took
            # down the whole stdio bridge for the session. Report a JSON-RPC
            # error for this one request and keep the bridge alive.
            owe_error(f"Remote request failed: {type(e).__name__}: {e}")
            return

        # Track session ID. The remote runs stateless and never issues one; if a
        # deployment ever does, the first response that carries it wins and the
        # rest of the session reuses it (assignment cannot interleave — the tasks
        # share one event loop thread).
        if "mcp-session-id" in response.headers:
            session["id"] = response.headers["mcp-session-id"]

        # bug-063: httpx does not raise for 4xx/5xx without raise_for_status(). Before
        # this a non-2xx body (a 502 gateway HTML page, a 401 auth JSON, a 500 stack
        # trace) with a non-SSE content-type fell through to _write_stdout and was
        # emitted verbatim as if it were a JSON-RPC message — desyncing the client's
        # line reader and leaving this request unanswered (it hangs until timeout).
        # Surface it as a proper id-keyed JSON-RPC error like the transport path and
        # keep the bridge alive, instead of corrupting the stream.
        # bug-082: the >= 400 guard left 3xx open. The client is built without
        # follow_redirects, so a reverse proxy's 301/302/307/308 (http->https or
        # trailing-slash canonicalization of /mcp) surfaced here with an HTML body
        # and fell through to _write_stdout — the same stream corruption, from the
        # redirect range. Only a 2xx can carry a JSON-RPC/SSE payload; reject
        # everything else.
        if not (200 <= response.status_code < 300):
            owe_error(f"Remote returned HTTP {response.status_code}: {_quoted(response.text, secret())}")
            return

        try:
            messages = _response_messages(response, secret())
        except _NotJsonRpc:
            content_type = response.headers.get("content-type", "") or "no content-type"
            owe_error(
                f"Remote returned HTTP {response.status_code} with a body that is not "
                f"a JSON-RPC message ({content_type}): {_quoted(response.text, secret())}"
            )
            return
        out_queue.put_nowait(messages)
    except Exception as e:  # noqa: BLE001 - a forward must never take the bridge down
        logger.error("Unhandled error while forwarding a message\n%s", _struck(traceback.format_exc(), secret()))
        owe_error(f"Proxy error: {type(e).__name__}: {e}")
    finally:
        # Answered (or given up on): let the reader take the next line.
        if slots is not None:
            slots.release()


def http_client(target: Target) -> httpx.AsyncClient:
    """The client the bridge forwards ``target``'s messages with."""
    timeout = httpx.Timeout(30.0, read=300.0)
    # bug-960: the local service is proven on each new connection, so a program
    # that took its port after it stopped gets neither the token nor a message,
    # and its answers are not passed on as the service's.
    if target.prove:
        from cpersona._vendored_mcp_common import service_proof

        return httpx.AsyncClient(
            transport=service_proof.AsyncProvingTransport(lambda: target.token),
            timeout=timeout,
            trust_env=False,
        )
    # bug-1050: a redirect is not followed, so an https server (or whatever ends its TLS)
    # cannot send the next message on to a plain-http address.
    return httpx.AsyncClient(timeout=timeout, trust_env=target.trust_env, follow_redirects=False)


async def main(target: Target | None = None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s: %(message)s", stream=sys.stderr)
    if target is None:
        target = _default_target()
    max_inflight = _max_inflight()
    logger.info("Proxy starting: %s (max in-flight: %d)", _shown(target.url), max_inflight)

    session: dict = {"id": None}
    queue: asyncio.Queue = asyncio.Queue()
    out_queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    # A plain Semaphore, not a BoundedSemaphore: an unmatched release must not
    # raise inside a forward and take the bridge down with it.
    slots = threading.Semaphore(max_inflight)

    # Start stdin reader thread
    reader_thread = threading.Thread(
        target=partial(_read_stdin_lines, slots=slots), args=(queue, loop), daemon=True
    )
    reader_thread.start()

    writer = asyncio.create_task(_stdout_writer(out_queue))
    in_flight: set[asyncio.Task] = set()

    try:
        async with http_client(target) as client:
            while True:
                line = await queue.get()
                if line is None:
                    break

                # The writer has a per-item guard, so it only dies on something
                # structural. If it does, stop accepting work: a bridge that
                # forwards requests it can never answer is worse than one that
                # exits loudly (the await in `finally` re-raises its exception).
                if writer.done():
                    logger.error("stdout writer terminated unexpectedly; shutting down the bridge")
                    break

                task = asyncio.create_task(_forward(client, line, session, out_queue, slots, target))
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)

            # stdin is closed, but requests already accepted still owe answers.
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)
    finally:
        out_queue.put_nowait(None)
        await writer


def _write_stdout(message: str):
    """Write a JSON-RPC message to stdout, as UTF-8.

    MCP's stdio transport is UTF-8, but sys.stdout encodes with the console's
    code page when it is a pipe on Windows (cp1252, cp932), which either raises on
    non-ASCII text or emits bytes the client cannot decode. Write the bytes
    directly, as the stdin side already reads them.
    """
    out = sys.stdout.buffer
    out.write((message + "\n").encode("utf-8"))
    out.flush()


def _write_error(request_line: bytes | str, error_msg: str):
    """Write a JSON-RPC error response to stdout — unless the line was a notification.

    bug-240: a notification is a well-formed object with no ``id``, and
    JSON-RPC 2.0 says a server MUST NOT reply to one. Answering it with the
    ``id: null`` error emitted a response the client is not tracking (an SDK
    either logs a protocol error or tears the session down) for a
    fire-and-forget message that needed no answer. The ``id: null`` reply
    belongs to a DIFFERENT case — bug-135's line whose id could not be PARSED,
    where the client IS waiting and has no other way to learn the request
    failed. Keep it there, and only there.
    """
    parsed = True
    try:
        req = json.loads(request_line)
    except ValueError:
        # ValueError, not JSONDecodeError: json.loads(b'\x80...') raises
        # UnicodeDecodeError BEFORE any JSON parsing happens, and both are
        # ValueError subclasses. Catching only the narrower one let a line that
        # is invalid UTF-8 (rather than invalid JSON) escape and kill the caller.
        parsed, req = False, None

    if parsed and isinstance(req, dict):
        if "id" not in req:
            logger.warning(
                "notification %r not forwarded (no JSON-RPC reply is owed): %s",
                req.get("method", "<unknown>"),
                error_msg,
            )
            return
        req_id = req["id"]
    else:
        # Unparseable, or a shape with no single id to answer under (a batch
        # array): the client is waiting on something it can only be released
        # from by a reply, so keep bug-135's id:null error.
        req_id = None

    error = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": error_msg},
        }
    )
    _write_stdout(error)


if __name__ == "__main__":
    asyncio.run(main())
