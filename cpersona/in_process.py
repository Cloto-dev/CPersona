"""A command that serves its store itself, so that nothing is left running after it.

``cpersona <tool>`` asks the store's local service (cpersona/tool_cli.py). Where none
runs, starting one for a single command leaves a process behind for as long as an idle
service stays, and a machine that keeps no process between commands starts it again for
each. Without an embedding model there is little to keep warm, so there the command runs
the server inside its own process instead: for the one call, and gone with it. With a
model it does so when asked to (``--no-service``).

It is not a second way of serving. ``server.main`` runs here as it does in the service,
in the environment the service would have (``service.ensure``, ``run_here``), holding the
same lock on the store, and the command's messages go to the same app the service puts
behind its port. What differs is what the start leaves out (``main``'s ``serve``): work
in the background that would end with the command.

The server runs on a thread with an event loop of its own, since the command is written
to send a message and wait for the answer. :class:`InProcess` is the transport the
command's HTTP client sends through; closing the client ends the server and closes the store.

``cpersona.config`` reads the environment as it is imported, so this module puts the
store's settings in place first, and nothing that a command loads before may import it.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import os
import sys
import threading

import httpx

from cpersona import service

#: The port in the address the command sends to. Nothing listens on it: the local
#: service's app takes only messages addressed to the port it is told it has.
PORT = 1
URL = f"http://127.0.0.1:{PORT}/mcp/"

#: How long the server waits to find the local embedding service that answered just before.
MODEL_ANSWER_SECS = 5.0


#: The store's settings the configuration of this process was read with; None before.
_read_with: dict[str, str] | None = None


def _apply(environ: dict[str, str]) -> None:
    os.environ.clear()
    os.environ.update(environ)


def _read(environ: dict[str, str]) -> bool:
    """Read the configuration with ``environ``'s settings in place, and whether it is the
    one they give: False where something had read it before, with other settings."""
    global _read_with
    asked = service.settings_beside_store(environ) | {"CPERSONA_DB_PATH": service.store_path(environ)}
    if "cpersona.config" not in sys.modules:
        before = dict(os.environ)
        _apply(service.absolute_environ(environ))
        try:
            from cpersona import config  # noqa: F401 - reads the environment
        finally:
            _apply(before)
        _read_with = asked
    return _read_with == asked


def uses_model(environ: dict[str, str]) -> bool:
    """Whether a server with ``environ`` searches by meaning as well as by words.

    The configuration itself is asked, rather than the same settings read a second way.
    True as well where this process cannot tell, as a service then reads them itself.
    """
    if not _read(environ):
        return True
    from cpersona import config, embedding_service

    if config.EMBEDDING_CONFIGURED:
        # A server's URL with no mode is not used either: the mode is "none" then.
        return config.EMBEDDING_MODE != "none"
    return embedding_service.missing() is None


def wait_for_model(environ: dict[str, str]) -> str | None:
    """Find or start the local embedding service of a store with ``environ``, before the
    store is held: its other clients wait for that, and this may take a minute. Returns
    why there is none to search with; None too where the store does not use that service."""
    if not _read(environ):
        return None
    from cpersona import config, embedding_service

    if config.EMBEDDING_CONFIGURED or embedding_service.missing() is not None:
        return None
    return embedding_service.find()


class InProcess(httpx.BaseTransport):
    """The server of one store, in this process, until it is closed."""

    def __init__(self):
        self.token = ""
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._done: asyncio.Event | None = None
        self._app: httpx.ASGITransport | None = None
        self._task: asyncio.Task | None = None
        self._given_up = False

    @property
    def running(self) -> bool:
        return self._thread is not None

    def start(self, environ: dict[str, str]) -> None:
        """Serve the store ``environ`` names, and return once it answers. Raises
        :class:`service.ServiceError` when it does not start."""
        if not _read(environ):
            # It would open the store with other settings than its clients, or another store.
            raise service.ServiceError(
                f"CPersona did not open {environ['CPERSONA_DB_PATH']}: this process had read other settings before"
            )
        _apply(environ)
        self.token = environ["CPERSONA_SERVICE_TOKEN"]
        # A service writes these lines to its log. A terminal is shown what went wrong only.
        logging.basicConfig(level=logging.WARNING, format="cpersona: %(message)s")
        self._thread = threading.Thread(target=self._run, name="cpersona-in-process", daemon=True)
        self._thread.start()
        self._ready.wait()  # interrupted, the caller closes this, as after any error
        if self._app is None:
            self._thread.join()
            self._thread = None
            why = f": {self._error}" if isinstance(self._error, Exception) else "; the lines above say why"
            raise service.ServiceError(f"CPersona could not open {environ['CPERSONA_DB_PATH']}{why}")

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except BaseException as e:  # noqa: BLE001 - reported by the thread that waits
            self._error = e
        finally:
            self._ready.set()

    async def _main(self) -> None:
        self._loop, self._task = asyncio.get_running_loop(), asyncio.current_task()
        # The one import of the server in a command: it takes about a second.
        from cpersona import database, server

        if self._given_up:
            return
        try:
            await server.main(serve=self._serve)
        finally:
            await database.close_db()

    async def _serve(self, app) -> None:
        self._done = asyncio.Event()
        # What goes wrong in a handler is answered as a service answers it, with a 500.
        self._app = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        self._ready.set()
        await self._done.wait()

    def _wait(self, coroutine, timeout: float | None = None):
        """The result of ``coroutine``, run by the server's loop. One this stops waiting
        for ends with the server, which ends what it runs before it closes the store."""
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(timeout)

    def model_answers(self) -> None:
        """Wait until this server has found the local embedding service, which
        :func:`wait_for_model` found or started before: a moment."""
        from cpersona import embedding_service, vector

        client = vector._embedding_client
        if isinstance(client, embedding_service.LocalClient) and not embedding_service.held():
            with contextlib.suppress(concurrent.futures.TimeoutError):
                self._wait(client.answers(), MODEL_ANSWER_SECS)

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        response = await self._app.handle_async_request(request)
        body = b"".join([part async for part in response.stream])
        return httpx.Response(response.status_code, headers=response.headers, content=body)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.read()
        try:
            return self._wait(self._answer(request))
        except concurrent.futures.CancelledError:
            raise httpx.ReadError("the server ended", request=request) from None

    def close(self) -> None:
        """End the server: the store is closed when this returns."""
        if self._thread is None:
            return
        # Also while it still opens the store: what holds that open would keep this
        # process alive. Called again when a first call was itself interrupted.
        self._given_up = True
        ends = self._done.set if self._done is not None else self._task.cancel if self._task is not None else None
        if ends is not None:
            with contextlib.suppress(RuntimeError):  # its loop has closed: it has ended
                self._loop.call_soon_threadsafe(ends)
        self._thread.join()
        self._thread = None
        if self._error is not None and not isinstance(self._error, asyncio.CancelledError):
            logging.getLogger(__name__).warning("the store was not closed cleanly: %s", self._error)
