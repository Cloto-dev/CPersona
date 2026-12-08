"""The command line's dashboard reads its store through the local service.

From 2.7 one process serves a store on this machine: its local service
(``cpersona/service.py``). The dashboard a terminal starts (``cpersona
dashboard``) asks that service's read API (``/api/v1``, ``api.py``) for every
answer instead of opening the database file itself, so the page shows what the
service holds and can show the service's own health check.

Which service: the one running for the store, whatever its settings, since a read
does not depend on them. It is asked again for every read, so a page left open
past the service's idle stop never sends a read to whatever took the port since.
When none runs, the dashboard starts it with the settings the store's last service
ran with (``known_stores.settings_of``): a terminal has none of the settings an MCP
client gives its server, and a service started without them would refuse every
client that comes after it. When the list that would hold them cannot be trusted,
the dashboard stops and says so rather than guess.

The dashboard reads the file itself, read-only as up to 2.6, in two cases. With
none noted (no client has used the store through a service yet, as right after an
upgrade), a service it started would have only the terminal's settings: the
clients that come after it would be refused, and the service would run its
start-up work on those settings. And with ``CPERSONA_LOCAL_SERVICE=off``, as the
clients then serve themselves (until 2.7.0b1 removes the setting).
"""

import os
import threading

import httpx

from cpersona import known_stores, service
from cpersona.dashboard import api

#: How long one read may take: the pictures and groups of a large store are slow.
READ_TIMEOUT_SECS = 120.0


def reader_for(db_path: str, environ: dict[str, str] | None = None) -> "ServiceReader | None":
    """The reader of ``db_path``'s service, or None when the dashboard reads the file
    itself: the service is turned off, or no settings are noted for the store.

    Raises ``known_stores.UnusableNote`` when the list that would note them cannot
    be trusted.
    """
    env = os.environ if environ is None else environ
    if not service.enabled(env):
        return None
    noted = known_stores.settings_of(db_path)
    if noted is None:
        return None
    return ServiceReader(environ_for(db_path, noted, env), renote=lambda: _noted_environ(db_path, env))


def _noted_environ(db_path: str, environ) -> dict[str, str] | None:
    noted = known_stores.settings_of(db_path)
    return None if noted is None else environ_for(db_path, noted, environ)


def _store_setting(name: str) -> bool:
    return name.startswith(service.SETTING_PREFIXES) and name not in service.CONNECTION_SETTINGS


def environ_for(db_path: str, noted: dict[str, str], environ: dict[str, str] | None = None) -> dict[str, str]:
    """The environment a service for ``db_path`` is found or started with: this
    process's own, with the store's settings replaced by ``noted``, the ones its last
    service ran with (the store then named as its clients name it)."""
    env = {k: v for k, v in (os.environ if environ is None else environ).items() if not _store_setting(k)}
    # Only a store's settings: the list holds no other names, and a name that
    # reached it otherwise would choose what the service runs (PYTHONPATH, say).
    env.update({k: v for k, v in noted.items() if _store_setting(k)})
    env.setdefault("CPERSONA_DB_PATH", os.path.abspath(db_path))
    return env


class ServiceReader:
    """Answers the dashboard's data requests from the store's local service.

    ``answer`` and ``health`` take the places of ``web.answer`` and the health
    report the dashboard's handler is given.
    """

    def __init__(self, environ: dict[str, str], renote=None):
        self.environ = environ
        self._renote = renote
        self._lock = threading.Lock()
        self._service: service.Service | None = None

    def connect(self) -> service.Service:
        """Find the store's service, or start it. Raises :class:`service.ServiceError`."""
        with self._lock:
            if self._renote is not None:
                # Read again each time: a page stays open for days, and a service it
                # starts gets the settings the store's clients use now, not the ones
                # they used when the page opened (which those clients would refuse).
                try:
                    fresh = self._renote()
                except known_stores.UnusableNote as e:
                    raise service.ServiceError(str(e)) from None
                if fresh is not None:
                    self.environ = fresh
            self._service = service.ensure(self.environ, any_settings=True)
            return self._service

    def _send(self, svc: service.Service, route: str, query: dict) -> httpx.Response:
        base = svc.url.rsplit("/mcp/", 1)[0]
        # trust_env=False: the request goes to this machine, and a proxy named in
        # the environment would otherwise receive the service's token.
        return httpx.get(
            f"{base}/api/v1/{route}",
            params=query,
            headers={"Authorization": f"Bearer {svc.token}"},
            timeout=READ_TIMEOUT_SECS,
            trust_env=False,
        )

    def _get(self, route: str, query: dict) -> httpx.Response:
        # Found again for every read: the service may have stopped and the port
        # been taken by another program, which the service's record and its
        # answer to /api/v1/instance tell apart.
        svc = self.connect()
        try:
            response = self._send(svc, route, query)
        except (httpx.ConnectError, httpx.RemoteProtocolError):
            response = None
        if response is not None and response.status_code != 503:
            return response
        # The service stopped (it stops once idle), is stopping, or was replaced.
        # A read can be sent again whatever happened to the first one, so find or
        # start the service again and send it once more.
        return self._send(self.connect(), route, query)

    def answer(self, db_path: str, route: str, q: dict, name: str) -> tuple[int, object]:
        """One data request, ``route`` as the dashboard names it (``/api/<route>``)."""
        name = route.removeprefix("/api/")
        # Only a route of the read API; anything else (the service's own instance or
        # stop, a dot segment, a slash) would reach another path of the service with
        # the service's token.
        if name != "health" and name not in api.ROUTES:
            return 404, {"ok": False, "error": "not found"}
        try:
            response = self._get(name, q)
        except service.ServiceError as e:
            return 503, {"ok": False, "error": f"The CPersona service for this store could not be used: {e}"}
        except httpx.HTTPError as e:
            return 502, {"ok": False, "error": f"The CPersona service did not answer: {e or type(e).__name__}"}
        try:
            return response.status_code, response.json()
        except ValueError:
            return 502, {"ok": False, "error": "The CPersona service's answer was not JSON."}

    def health(self) -> dict:
        """The service's health check, as the page shows it. Raises when there is none."""
        status, out = self.answer("", "/api/health", {}, "")
        if status != 200 or not isinstance(out, dict):
            raise RuntimeError(out.get("error", status) if isinstance(out, dict) else status)
        return out
