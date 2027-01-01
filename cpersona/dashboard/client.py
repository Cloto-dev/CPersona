"""The store's local service, as the command line's dashboard and importer reach it,
and a remote server's API, as they reach it with ``--remote``.

From 2.7 one process serves a store on this machine: its local service
(``cpersona/service.py``), which from 2.7.0a2 also serves the dashboard's page
(``cpersona/dashboard/loopback.py``). ``cpersona dashboard`` asks it for a link to
the page, and ``cpersona import --write`` sends it what it brings in.

Which service: the one running for the store, whatever its settings, since what
these commands ask does not depend on them. When none runs, it is started with the
settings the store's last service ran with (``known_stores.settings_of``): a
terminal has none of the settings an MCP client gives its server, and a service
started without them would refuse every client that comes after it. When the list
that would hold them cannot be trusted, the command stops and says so rather than
guess.

No service is used when no settings are noted for the store, and the dashboard
then serves the page itself, reading the file read-only. No client has used the
store through a service yet (as right after an upgrade), and a service started
here would have only the terminal's settings: the clients that come after it
would be refused, and the service would run its start-up work on those settings.

A remote server is named as the stdio proxy is given it (``CPERSONA_REMOTE_URL``,
its MCP address), and its token goes only to an https address: over plain http,
whatever listens at the address would receive it. ``remote_api`` makes that
check once for every command that sends the token.
"""

import os
import threading

import httpx

from cpersona import known_stores, service


def _remote_base(remote_url: str) -> httpx.URL:
    """The server whose MCP address is ``remote_url``, as an https address with no
    credentials, query or fragment: what its API's routes are found below. Raises
    RuntimeError when it is not such an address."""
    url = remote_url.strip()
    try:
        parts = httpx.URL(url)
        host = parts.raw_host
    except (httpx.InvalidURL, TypeError, ValueError):
        parts, host = None, b""
    if parts is None or parts.scheme != "https" or not host:
        raise RuntimeError(
            "CPERSONA_REMOTE_URL is not the server's https address. The token is sent only over "
            "https: over plain http, whatever listens at the address would receive it."
        )
    path = parts.path.rstrip("/")
    if path.endswith("/mcp"):
        path = path[: -len("/mcp")]
    return httpx.URL(scheme="https", host=parts.host, port=parts.port, path=path or "/")


def remote_api(remote_url: str, route: str) -> httpx.URL:
    """The address of ``route`` of the versioned API (``/api/v1/<route>``) of the
    server whose MCP address is ``remote_url``. Raises RuntimeError when that is not
    an https address."""
    base = _remote_base(remote_url)
    return base.copy_with(path=f"{base.path.rstrip('/')}/api/v1/{route}")


def remote_name(remote_url: str) -> str:
    """The remote server as a records file names it: its address without the
    credentials, query or fragment a URL may carry, so the file holds none of
    them, and spelled one way however the variable spells it. Raises RuntimeError
    as :func:`remote_api` does."""
    return str(_remote_base(remote_url)).rstrip("/")


def reader_for(db_path: str, environ: dict[str, str] | None = None) -> "ServiceReader | None":
    """The reader of ``db_path``'s service, or None when no service is used (the
    dashboard then serves the file itself): no settings are noted for the store.

    Raises ``known_stores.UnusableNote`` when the list that would note them cannot
    be trusted.
    """
    env = os.environ if environ is None else environ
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
    """The store's local service, found or started with the store's settings."""

    def __init__(self, environ: dict[str, str], renote=None):
        self.environ = environ
        self._renote = renote
        self._lock = threading.Lock()
        self._service: service.Service | None = None

    def connect(self, run_here=None, start: bool = True) -> service.Service | None:
        """Find the store's service, or start it. Raises :class:`service.ServiceError`.

        ``run_here`` and ``start`` are :func:`service.ensure`'s: None is returned only where
        the first took the place of a start, or the second ruled one out."""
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
            self._service = service.ensure(self.environ, any_settings=True, run_here=run_here, start=start)
            return self._service
