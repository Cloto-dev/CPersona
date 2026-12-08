"""The read half of the versioned API: ``/api/v1/<route>``.

The local service and an HTTP server both serve it, through the same app, so a
client (the dashboard first, the command line and the desktop app later) reads a
store on this machine and one on a server in the same way. Each answer is the one
the dashboard's own routes give (``web.answer``), under the same names without the
dashboard's prefix: ``/api/v1/overview`` answers what ``/api/overview`` does.

Who can read it is settled before a request reaches this app, by the server it is
mounted in: the local service's token and loopback Host check, or an HTTP server's
bearer token and access table. What a caller sees is then narrowed the way the
remote dashboard narrows it (``Scope``): to the agents their grants let them read,
and the store's health only to a caller who reads every agent.

Only GET and HEAD are answered. A path that names no route answers 404 here and
never falls through to the MCP endpoint mounted beside it.
"""

import asyncio
import json
from collections.abc import Callable
from urllib.parse import parse_qs

from cpersona import acl
from cpersona.dashboard import web
from cpersona.dashboard.scope import Scope

PREFIX = "/api/v1"

#: The data routes, as ``web.answer`` names them without the ``/api/`` prefix.
ROUTES = frozenset(
    {
        "overview",
        "tree",
        "memories",
        "search",
        "memory",
        "episodes",
        "episode",
        "entities",
        "entity",
        "state",
        "profiles",
        "recalls",
        "recall",
        "graph",
        "map",
    }
)

#: Why a caller with credentials reads nothing: a per-subject connection is scoped
#: by the user behind it, which the agent-level narrowing here cannot express (the
#: remote dashboard refuses such a connection for the same reason).
PER_SUBJECT = "This connection is scoped per user, which the read API does not narrow to yet."
NO_GRANTS = "This client has no grants."


def caller_viewer() -> tuple[Scope | None, str]:
    """The current caller's reach on an HTTP server, or None and why it has none.

    Without an access table the server has one owner (or none who authenticates),
    who reads everything, as every tool lets them. With one, the principal the
    bearer check resolved is narrowed to its client's grants.
    """
    config = acl.active_config()
    if config is None:
        return Scope(None), ""
    principal = acl.current_principal()
    if principal is None:
        return None, NO_GRANTS
    if principal.client_id in config.per_subject_clients:
        return None, PER_SUBJECT
    grants = config.grants_by_client.get(principal.client_id)
    if grants is None:
        return None, NO_GRANTS
    return Scope(grants), ""


def owner_viewer() -> tuple[Scope | None, str]:
    """The local service's caller: the store's owner, who reads everything."""
    return Scope(None), ""


def make_app(
    db_path: str,
    viewer: Callable[[], tuple[Scope | None, str]],
    health: Callable[[asyncio.AbstractEventLoop], Callable[[], dict]] | None = None,
    *,
    local: bool = False,
    beside: dict[str, tuple[str, ...]] | None = None,
):
    """The ASGI app for ``PREFIX``.

    ``viewer`` says what the current caller may read; it is called on the request's
    own task, where the server put the caller's principal. ``health`` makes the
    store's health report for the server's running loop; the report waits on that
    loop, so it runs in a worker thread.

    ``local`` is True on the local service, whose caller is the store's owner on
    this machine: an error may then say where the store is. Anywhere else the
    caller's reach is passed on even when it is everything, which keeps the path
    out of what a remote caller is told, as the remote dashboard does.

    ``beside`` names the routes the server serves next to this app under the same
    prefix, with the methods each takes (the local service's ``instance`` and
    ``stop``). The router hands this app every path below the prefix that no route
    matched in full, so a request to one of those with another method lands here,
    and is answered 405 as that route's own refusal would have been.
    """
    name = db_path.rsplit("/", 1)[-1]

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        head = scope.get("method") == "HEAD"

        async def as_json(code: int, value, allow: tuple[str, ...] = ("GET", "HEAD")) -> None:
            body = json.dumps(value).encode()
            headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
            headers += [(k.lower().encode(), v.encode()) for k, v in web._HEADERS.items()]
            if code == 405:
                headers.append((b"allow", ", ".join(allow).encode()))
            await send({"type": "http.response.start", "status": code, "headers": headers})
            # A HEAD answer states the length of the body it leaves out.
            await send({"type": "http.response.body", "body": b"" if head else body})

        path = scope.get("path", "")
        # Whether the router strips the mount point or not, read the path below it.
        if path.startswith(PREFIX):
            path = path[len(PREFIX):]
        route = path.strip("/")
        if beside and route in beside:
            return await as_json(405, {"ok": False, "error": "Method not allowed."}, beside[route])
        if scope.get("method") not in ("GET", "HEAD"):
            return await as_json(405, {"ok": False, "error": "This part of the API only reads."})
        if route != "health" and route not in ROUTES:
            return await as_json(404, {"ok": False, "error": "not found"})
        reach, why = viewer()
        if reach is None:
            return await as_json(403, {"ok": False, "error": why})
        if route == "health":
            # The store's health counts records of every agent; only a caller who
            # reads every agent sees it.
            if health is None or not reach.everything:
                return await as_json(404, {"ok": False, "error": "Store health is not shown here."})
            try:
                report = health(asyncio.get_running_loop())
                return await as_json(200, await asyncio.to_thread(report))
            except Exception as e:  # noqa: BLE001 - reported to the caller, not raised
                return await as_json(502, {"ok": False, "error": f"The health check did not finish: {e}"})
        q = {k: v[0] for k, v in parse_qs(scope.get("query_string", b"").decode("latin-1")).items()}
        code, out = await asyncio.to_thread(web.answer, db_path, f"/api/{route}", q, name, None if local else reach)
        return await as_json(code, out)

    return app
