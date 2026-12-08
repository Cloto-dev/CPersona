"""The command line's dashboard reads its store through the local service.

From 2.7 one process serves a store on this machine: its local service
(``cpersona/service.py``). The dashboard a terminal starts (``cpersona
dashboard``) asks that service's read API (``/api/v1``, ``api.py``) for every
answer instead of opening the database file itself, so the page shows what the
service holds and can show the service's own health check.

Which service: the one running for the store, whatever its settings, since a read
does not depend on them. When none runs, the dashboard starts it with the settings
the store's last service ran with (``known_stores.settings_of``): a terminal has
none of the settings an MCP client gives its server, and a service started without
them would refuse every client that comes after it. With none noted (no client has
used the store through a service yet), the dashboard starts it with its own.

With ``CPERSONA_LOCAL_SERVICE=off`` the dashboard reads the file itself, as the
clients then serve themselves (until 2.7.0b1 removes the setting).
"""

import os
import threading

import httpx

from cpersona import known_stores, service

#: How long one read may take: the pictures and groups of a large store are slow.
READ_TIMEOUT_SECS = 120.0


def wanted(environ: dict[str, str] | None = None) -> bool:
    """Whether the dashboard reads through the local service (it does unless the
    service is turned off)."""
    return service.enabled(os.environ if environ is None else environ)


def environ_for(db_path: str, environ: dict[str, str] | None = None) -> dict[str, str]:
    """The environment a service for ``db_path`` is found or started with: this
    process's own, with the store's settings replaced by the ones its last service
    ran with when they are noted."""
    env = dict(os.environ if environ is None else environ)
    noted = known_stores.settings_of(db_path)
    if noted is not None:
        env = {
            k: v
            for k, v in env.items()
            if not k.startswith(service.SETTING_PREFIXES) or k in service.CONNECTION_SETTINGS
        }
        env.update(noted)
    env["CPERSONA_DB_PATH"] = os.path.abspath(db_path)
    return env


class ServiceReader:
    """Answers the dashboard's data requests from the store's local service.

    ``answer`` and ``health`` take the places of ``web.answer`` and the health
    report the dashboard's handler is given.
    """

    def __init__(self, db_path: str, environ: dict[str, str] | None = None):
        self.environ = environ_for(db_path, environ)
        self._lock = threading.Lock()
        self._service: service.Service | None = None

    def connect(self) -> service.Service:
        """Find the store's service, or start it. Raises :class:`service.ServiceError`."""
        with self._lock:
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
        svc = self._service or self.connect()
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
        try:
            response = self._get(route.removeprefix("/api/"), q)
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
