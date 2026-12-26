"""Using a resident service that may not be running, without waiting for it.

A client of a resident service (``resident``: its record, its two locks) has to
find it, start it when none runs, and find it again after it stopped and another
took its place on another port with another token. Starting one can take most of a
minute, and a client often has an answer to give without it. So here the work is
split in two:

- :class:`Finder` looks for the service, and starts one when none runs, on a thread
  of its own. Nothing waits for it.
- :class:`ResidentTransport` is an httpx transport that sends a request to the
  service the finder found. When there is none to send it to, the request fails at
  once with ``httpx.ConnectError`` and the finder is asked to look.

One rule covers every way this can go wrong. A request goes to the service that the
record names now and the finder has accepted, on a proven connection
(``service_proof``). A request the service did not take (no service known, no
connection, no proof, or HTTP 503 from one that is stopping) makes the finder look.
After a failure no look begins until a wait has passed, longer after each failure in
a row. Until it has ended, the reason of the last one is what a user is told, also
while the service is looked for again (:meth:`Finder.state`). There are two kinds of
failure, and each ends when its opposite has happened:

- a look that finds no service it can use, until a look finds one;
- a service that was found and stopped taking requests before it had done any work
  (:meth:`Finder.worked`), until one has done some. Finding the next one does not end
  it: one that ends at its first request answers the look each time. Anything may have
  ended a single one, so it is replaced at once, and the second in a row is a failure.

A refusal (``refuse``) is neither: the service is not to be used, by the user's own
choice, say. While it lasts nothing is looked for and nothing counts as a failure, and it
ends the failures before it, so that the service is looked for at once when it is over.

What the finder does not do:

- It never starts a service while another holds the liveness lock, whatever is wrong
  with that one, and it never stops one. A service it cannot use is a reason to give.
- It never sends the token, or a request, to a port that has not proved it holds the
  token, and never to one the record does not name.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import httpx

from cpersona._vendored_mcp_common import resident, service_proof

logger = logging.getLogger(__name__)

#: How long a connection, its proof included, may take before the service counts as
#: not there. The service is on this machine and answers a proof without the work a
#: request asks for, so a longer wait only holds up a caller that has another answer.
CONNECT_SECS = 2.0
#: How long a look waits for a service that is starting, stopping or not answering.
START_SECS = 60.0
#: How often a look reads the record while it waits.
_POLL_SECS = 0.05


class Unavailable(Exception):
    """There is no service to use; the message says why, for a user to read."""


class _Refused(Unavailable):
    """The service must not be used now (``refuse``)."""


def without_home(text: str) -> str:
    """``text`` with the home directory written ``~``. A reason may be shown on another
    machine, and the directory's path has the user's name in it."""
    home = os.path.expanduser("~")
    if os.path.dirname(home) == home:  # "/", as in a container: part of every path
        return text
    # An OSError gives the path as repr() does, which doubles a Windows path's backslashes.
    return text.replace(repr(home)[1:-1], "~").replace(home, "~")


@dataclass(frozen=True)
class Endpoint:
    """Where a service that was found listens, and the token it takes."""

    port: int
    token: str = field(repr=False)


class Finder:
    """Finds one resident service, and starts it when none runs.

    ``directory`` and ``name`` say where its files are (``resident``). ``label`` is
    what it is called in a reason.

    ``start()`` starts one and returns an object with ``alive()``, whether the
    process is still there, and ``why()``, why it ended. ``accept(record)`` says
    whether the service the record names can be used: False when nothing there proves
    itself, and :class:`Unavailable` when a service does and is not one to use.
    ``refuse()`` gives a reason the service must be neither used nor started now, or
    None; it is asked before every request, so it has to be cheap. All of them raise
    :class:`Unavailable` with a reason.

    ``backoff`` holds the seconds to wait after a look that failed: each in turn, the
    last one repeated. ``on_found()`` is called, on the thread that looked, each time
    a look succeeds.
    """

    def __init__(
        self,
        directory: str,
        name: str,
        *,
        label: str,
        start: Callable[[], object],
        accept: Callable[[dict], bool],
        backoff: Sequence[float],
        refuse: Callable[[], str | None] = lambda: None,
        on_found: Callable[[], None] = lambda: None,
    ):
        self._record = os.path.join(directory, f"{name}.json")
        self._lock = os.path.join(directory, f"{name}.lock")
        self._alive = os.path.join(directory, f"{name}.alive")
        self._label = label
        self._start = start
        self._accept = accept
        self._backoff = tuple(backoff)
        self._refuse = refuse
        self._on_found = on_found
        self._guard = threading.Lock()
        self._found: Endpoint | None = None
        self._looking = False
        self._closed = False
        # Of the looks since the last one that succeeded: how many failed, and why the
        # last one did.
        self._failures = 0
        self._reason: str | None = None
        # The service that has done some work, and how many were lost since then that
        # had done none.
        self._worked: Endpoint | None = None
        self._fruitless = 0
        # When the next look may begin.
        self._retry_at = 0.0
        # The token of the last record a look has read.
        self._seen: str | None = None

    def refused(self) -> str | None:
        """Why the service must be neither used nor started now; None when it may be."""
        reason = self._refuse()
        if reason is not None:
            with self._guard:
                self._failures, self._reason = 0, None
                self._fruitless, self._retry_at = 0, 0.0
        return reason

    # what a request asks ------------------------------------------------------------

    def endpoint(self) -> Endpoint | None:
        """The service to send a request to now; None when none is known.

        The record is read each time: a service that took another's place has another
        port and token, and is not used before a look has accepted it.
        """
        found = self._found
        if found is None or self.refused() is not None:
            return None
        try:
            record = resident.load_record(self._record)
        except resident.UnusableRecord:
            return None
        if record is None or (record["port"], record["token"]) != (found.port, found.token):
            return None
        return found

    def lost(self, endpoint: Endpoint) -> None:
        """``endpoint`` did not take a request: it is not used again until a look
        finds it."""
        refused = self.refused() is not None
        with self._guard:
            if self._found != endpoint:
                return
            self._found = None
            if self._worked != endpoint and not refused:
                self._fruitless += 1
                if self._fruitless > 1:
                    self._wait(self._fruitless - 1)

    def worked(self, endpoint: Endpoint) -> None:
        """``endpoint`` did what a request asked of it."""
        with self._guard:
            self._worked, self._fruitless = endpoint, 0

    def seek(self) -> None:
        """Look for the service on a thread of its own, and start one if none runs.

        Returns at once. Does nothing while a look is under way, while the service is
        refused, or during the wait after a look that failed, unless another client has
        started one since (:meth:`unseen`): that one is looked at without waiting, and
        none is started beside it.
        """
        if self.refused() is not None:
            return
        unseen = self.unseen()
        with self._guard:
            waiting = time.monotonic() < self._retry_at
            if self._looking or self._closed or (waiting and not unseen):
                return
            self._looking = True
        # A daemon: a process that ends does not wait for a service to come up. A
        # service it was starting goes on starting, for whichever client is next.
        thread = threading.Thread(target=self._look, args=(not waiting,), name=f"find {self._label}", daemon=True)
        try:
            thread.start()
        except RuntimeError as e:  # the system has no thread to give
            self._ended(None, f"it could not be looked for: {e}")

    def find(self, start: bool = True) -> bool:
        """Look now, on this thread, and return whether the service was found; for a
        caller that has nothing to answer without it. ``start=False`` only looks."""
        with self._guard:
            self._looking = True
        return self._look(start)

    def unseen(self) -> bool:
        """Whether the record names a service no look of this process has read of: one
        that another client started since the last look."""
        try:
            record = resident.load_record(self._record)
        except resident.UnusableRecord:
            return False
        return record is not None and record["token"] != self._seen

    def looking(self) -> bool:
        """Whether a look is under way, whatever the ones before it came to."""
        return self._looking

    def close(self) -> None:
        """Begin no other look, and let one under way end without a result."""
        self._closed = True

    # what a user is told --------------------------------------------------------------

    def state(self) -> tuple[str, str | None]:
        """``(state, reason)``: ``refused`` with why the service must not be used,
        ``failed`` with the reason of the last failure until it has ended, whatever is
        under way meanwhile, ``starting`` while a look is under way, ``in_use`` when a
        request would go to the service, and ``idle`` when no service runs and the next
        request starts one."""
        refused = self.refused()
        if refused is not None:
            return "refused", refused
        with self._guard:  # a look that ends changes both
            looking, failure = self._looking, self._failure()
        if failure is not None:
            return "failed", failure
        if looking:
            return "starting", None
        return ("in_use" if self.endpoint() is not None else "idle"), None

    def why(self) -> str:
        """Why a request could not be sent, in a sentence."""
        state, reason = self.state()
        if reason is None:
            return f"{self._label} is starting"
        return f"{self._label} is not available: {reason}"

    def _failure(self) -> str | None:
        """The reason of the last failure that has not ended; None when there is none."""
        # A service is lost only after a look that found it, so a look that failed is
        # the later of the two.
        if self._reason is None and self._fruitless > 1:
            return f"the last {self._fruitless} that were found ended, or stopped answering, before they had done any work"
        return self._reason

    # looking ----------------------------------------------------------------------------

    def _look(self, start: bool) -> bool:
        # One during the wait after a failure starts none (seek). It can end that failure;
        # if it finds nothing to use, the failure and its wait stand.
        waiting = not start and time.monotonic() < self._retry_at
        endpoint, reason = None, None
        try:
            self._unless_refused()
            record = self._search(start)
            endpoint = Endpoint(record["port"], record["token"])
        except _Refused:
            pass
        except Unavailable as e:
            # One that ended, or could not be asked, because of a refusal did not fail.
            reason = str(e) if self.refused() is None else None
        except Exception as e:  # noqa: BLE001 - a look that ended has to say so, or none follows it
            reason = f"{type(e).__name__}: {e}"
        if endpoint is None and waiting:
            with self._guard:
                self._looking = False
        else:
            self._ended(endpoint, reason)
        return endpoint is not None

    def _unless_refused(self) -> None:
        reason = self.refused()
        if reason is not None:
            raise _Refused(reason)

    def _ended(self, endpoint: Endpoint | None, reason: str | None) -> None:
        """A look ended: with a service, with the reason there is none to use, or, when
        it was refused, with neither."""
        # Every reason of a look passes here, whatever raised it.
        reason = None if reason is None else without_home(reason)
        with self._guard:
            self._looking = False
            self._found, self._reason = endpoint, reason
            if endpoint is not None:
                self._failures, self._retry_at = 0, 0.0
            elif reason is not None:
                self._failures += 1
                wait = self._wait(self._failures)
        if endpoint is not None:
            self._on_found()  # first: until it returns, the owner shows the last failure
            logger.info("%s was found on port %d", self._label, endpoint.port)
        elif reason is not None and not self._closed:
            logger.warning("%s is not available: %s (tried again after %.0f s)", self._label, reason, wait)

    def _wait(self, failures: int) -> float:
        """Begin the wait after the last of ``failures`` in a row; how long it is."""
        wait = self._backoff[min(failures, len(self._backoff)) - 1]
        self._retry_at = time.monotonic() + wait
        return wait

    def _search(self, start: bool) -> dict:
        """The record of the service to use; :class:`Unavailable` when there is none."""
        # Without the start lock first: another client may hold it for as long as its
        # own look takes, and a service that proves itself needs none.
        record, _ = self._recorded()
        if record is not None and self._accept(record):
            return record
        with resident.start_lock(self._lock, 2 * START_SECS):
            child, ended = None, None
            give_up = time.monotonic() + START_SECS
            while True:
                if self._closed:
                    raise Unavailable("this process is stopping")
                record, unusable = self._recorded()
                # Asked only until this look starts one: a service takes the lock as it
                # starts, and would find it held by the question.
                if child is None and not resident.liveness_held(self._alive):
                    if not start:
                        raise Unavailable("it is not running")
                    self._unless_refused()  # it may have come while the lock was waited for
                    # The record of a service that has ended: its port may be anyone's.
                    ended = record and record["token"]
                    child = self._start()
                    continue
                if record is not None and record["token"] != ended and self._accept(record):
                    return record
                if child is not None and not child.alive():
                    raise Unavailable(child.why())
                if time.monotonic() >= give_up:
                    raise Unavailable(
                        f"one is running and did not answer within {START_SECS:.0f} seconds"
                        + (f" ({unusable})" if unusable else "")
                    )
                time.sleep(_POLL_SECS)

    def _recorded(self) -> tuple[dict | None, str | None]:
        """The record, or None and why it cannot be used if there is one."""
        try:
            record = resident.load_record(self._record)
        except resident.UnusableRecord as e:
            return None, str(e)
        if record is not None:
            self._seen = record["token"]
        return record, None


class ResidentTransport(httpx.AsyncBaseTransport):
    """An httpx transport to the service ``finder`` finds, whatever host a request
    names. The token goes with every request, on a connection that was proven.

    A GET asks something about the service, and a service may answer it and then end at
    the first request for work; so only another method answered with success is work it
    has done (:meth:`Finder.worked`)."""

    def __init__(self, finder: Finder):
        self.finder = finder
        self._to: Endpoint | None = None
        self._connections: service_proof.AsyncProvingTransport | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        to = self.finder.endpoint()
        if to is not None:
            connections = await self._connected(to)
            try:
                response = await connections.handle_async_request(_addressed(request, to))
            except (httpx.ConnectError, httpx.ConnectTimeout):
                pass  # nothing was sent but the question of the proof
            else:
                if response.status_code != 503:
                    if request.method != "GET" and response.is_success:
                        self.finder.worked(to)
                    return response
                await response.aclose()
            self.finder.lost(to)
        self.finder.seek()
        raise httpx.ConnectError(self.finder.why(), request=request)

    async def _connected(self, to: Endpoint) -> service_proof.AsyncProvingTransport:
        if self._to == to:
            return self._connections
        before, connections = self._connections, service_proof.AsyncProvingTransport(to.token)
        self._to, self._connections = to, connections
        if before is not None:
            await before.aclose()
        return connections  # not self._connections: another request may have changed it meanwhile

    async def aclose(self) -> None:
        self.finder.close()
        if self._connections is not None:
            await self._connections.aclose()


def _addressed(request: httpx.Request, to: Endpoint) -> httpx.Request:
    """``request`` as it is sent to ``to``."""
    headers = request.headers.copy()
    headers["Host"] = f"127.0.0.1:{to.port}"
    headers["Authorization"] = f"Bearer {to.token}"
    asked = request.extensions.get("timeout", {})
    connect = min(asked.get("connect") or CONNECT_SECS, CONNECT_SECS)
    return httpx.Request(
        request.method,
        request.url.copy_with(scheme="http", host="127.0.0.1", port=to.port),
        headers=headers,
        stream=request.stream,
        extensions={**request.extensions, "timeout": {**asked, "connect": connect}},
    )
