"""The versioned API: ``/api/v1/<route>``. The reads, and where a server gives it one, a write route.

The local service and an HTTP server both serve it, through the same app, so a
client (the dashboard first, the command line and the desktop app later) reads a
store on this machine and one on a server in the same way. Each answer is the one
the dashboard's own routes give (``web.answer``), under the same names without the
dashboard's prefix: ``/api/v1/overview`` answers what ``/api/overview`` does. The
answers the dashboard does not give are those only the running server has: a search
ranked as recall ranks it (``search`` with ``sort=relevance``,
cpersona/dashboard/ranked.py), a sort the dashboard refuses, and what ``state`` says
under ``vectors``.

Who can read it is settled before a request reaches this app, by the server it is
mounted in: the local service's token and loopback Host check, or an HTTP server's
bearer token and access table. What a caller sees is then narrowed the way the
remote dashboard narrows it (``Scope``): to the agents their grants let them read,
and the store's health only to a caller who reads every agent. With an access
table, the local service's caller is the reserved ``local`` principal, narrowed to
its grants as its tools are.

The read routes answer GET and HEAD only. A path that names no route answers 404
here and never falls through to the MCP endpoint mounted beside it.

Four routes write: ``batch``, and on the local service ``repair``, ``tool-surface``
and ``recalls``. ``batch`` takes several adds, edits, deletes, locks and unlocks
in one POST, each run by the tool a client would have called
(``cpersona/batch.py``), so under the access check that call would meet. An HTTP
server has it wherever it has this app, behind its bearer check as its MCP endpoint
is: a caller with the credentials to write through the tools writes nothing here
they could not.

``repair`` runs ``check_health`` with ``fix`` for the checks a POST names, or without
it for a dry run, through the tool's own handler as ``batch`` does. Only the local
service has it: a repair can discard records, and a caller on another machine has the
tool, which a host asks the person about.

``tool-surface`` answers which tool list a client that connects next is shown and
what decided it (cpersona/tool_surface.py). On the local service its owner also
sets the store's own choice there with a POST, behind the checks ``batch`` is
behind; an HTTP server's list is its operator's setting, so there it only reads.

``recalls`` answers the history of recalls and writes (cpersona/recall_log.py) and
under ``recording`` whether recalls are being recorded. The owner sets the store's own
choice of that there, by the same POST and behind the same checks as the tool list, and
deletes the recalls kept so far, or those up to one of them, with a POST of ``{"clear": true}``.
"""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from typing import NamedTuple
from urllib.parse import parse_qs

from cpersona import acl, config, recall_log, tool_surface
from cpersona.dashboard import ranked, web
from cpersona.dashboard.scope import Scope

PREFIX = "/api/v1"

#: The routes that write records, where a server gives this app the means to.
BATCH = "batch"
REPAIR = "repair"

#: The routes where the local service's owner also makes a choice for the store: the tool
#: list a client is shown, and whether recalls are recorded.
TOOL_SURFACE = "tool-surface"
RECALLS = "recalls"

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
    """The current caller's reach, or None and why it has none.

    Without an access table the store has one owner (or, on an HTTP server, none
    who authenticates), who reads everything, as every tool lets them. With one,
    the principal the server put on the request is narrowed to its client's
    grants: the one the bearer check resolved, or the local service's ``local``.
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


class OneRun:
    """One run of a long job at a time: a store's health check, or its repair.

    A health check runs the whole of check_health and holds a worker thread while
    it waits, so callers sending many at once would take the threads every other
    read needs; a repair writes. The run is held here rather than by the request, so
    one whose caller went away goes on, and counts until it has finished.
    """

    def __init__(self):
        self.now = None  # the current run's future, once one has run

    def busy(self) -> bool:
        return self.now is not None and not self.now.done()

    async def run(self, job: Awaitable):
        self.now = asyncio.ensure_future(job)
        # Shielded: a caller that goes away cancels its wait, not the run.
        return await asyncio.shield(self.now)


def checked(health: Callable[[asyncio.AbstractEventLoop], Callable[[], dict]]) -> Awaitable[dict]:
    """The store's health report as a job: made in a worker thread, as the report waits
    on this loop."""
    return asyncio.to_thread(health(asyncio.get_running_loop()))


def store_name(db_path: str) -> str:
    """The file name of the store, whichever separator its path uses: the rest of
    the path is not a remote caller's to see."""
    return re.split(r"[\\/]", db_path)[-1]


async def _body(receive, limit: int) -> bytes | None:
    """The request's body, or None once it is longer than ``limit`` bytes (the rest
    is then not read) or the caller has gone."""
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
        if not message.get("more_body"):
            return b"".join(chunks)


class OwnersChoice(NamedTuple):
    """A choice the store's owner makes for it, by a POST of ``{"choice": ...}``, and what
    was kept because of it, deleted by one of ``{"clear": true}`` where there is a ``clear``,
    whole or up to the id ``through``."""

    allowed: tuple
    not_the_owner: str
    #: What to send instead of a body that says something else.
    send: str
    choose: Callable[[object], bool]
    #: Given the ``through`` of the request, or None. How many were deleted, or None when they
    #: could not be.
    clear: Callable[[int | None], Awaitable[int | None]] | None = None


#: The largest id SQLite has.
_LAST_ID = 2**63 - 1


def _clears(payload) -> bool:
    """Whether the request asks for a deletion and for nothing else. A ``through`` that is no
    id is refused, never read as none: that would delete everything."""
    if not isinstance(payload, dict) or payload.get("clear") is not True or not payload.keys() <= {"clear", "through"}:
        return False
    if "through" not in payload:
        return True
    through = payload["through"]
    return isinstance(through, int) and not isinstance(through, bool) and 0 <= through <= _LAST_ID


async def _make(choice: OwnersChoice, receive, reach: Scope) -> tuple[int, dict]:
    """Do what the request sends: keep the choice, or clear. The answer, whose status is 200
    once it is done and a refusal's otherwise."""
    if reach.grants is not None:
        return 403, {"ok": False, "error": choice.not_the_owner}
    raw = await _body(receive, config.HTTP_MAX_BODY_BYTES)
    if raw is None:
        return 413, {"ok": False, "error": f"The request is longer than {config.HTTP_MAX_BODY_BYTES} bytes."}
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        return 400, {"ok": False, "error": "The request body is not JSON; nothing was changed."}
    if choice.clear is not None and _clears(payload):
        cleared = await choice.clear(payload.get("through"))
        if cleared is None:
            return 500, {"ok": False, "error": "Nothing was deleted: the file could not be written; the server's log says why."}
        return 200, {"ok": True, "cleared": cleared}
    own = payload["choice"] if isinstance(payload, dict) and set(payload) == {"choice"} else ""
    if own is not None and not tool_surface.is_one_of(own, choice.allowed):
        return 400, {"ok": False, "error": f"{choice.send}; nothing was changed."}
    if not choice.choose(own):
        return 500, {"ok": False, "error": "The choice could not be written beside the store; the server's log says why."}
    return 200, {"ok": True}


def _request_headers(scope) -> dict[str, str]:
    """The request's headers by lower-case name (the last of a repeated one)."""
    return {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in scope.get("headers", [])}


def make_app(
    db_path: str,
    viewer: Callable[[], tuple[Scope | None, str]],
    health: Callable[[asyncio.AbstractEventLoop], Callable[[], dict]] | None = None,
    *,
    local: bool = False,
    beside: dict[str, tuple[str, ...]] | None = None,
    writes: Callable[[object], Awaitable[tuple[int, dict]]] | None = None,
    repair: Callable[[object], Awaitable[tuple[int, dict]]] | None = None,
    recall: ranked.Recall | None = None,
    vectors: Callable[[], Awaitable[dict]] | None = None,
):
    """The ASGI app for ``PREFIX``.

    ``viewer`` says what the current caller may read; it is called on the request's
    own task, where the server put the caller's principal. ``health`` makes the
    store's health report for the server's running loop; the report waits on that
    loop, so it runs in a worker thread.

    ``local`` is True on the local service, whose caller is the store's owner on
    this machine: an error may then say where the store is. Anywhere else, and on
    the local service when an access table narrows its caller, the caller's reach
    is passed on, which keeps the path out of what a remote caller is told, as the
    remote dashboard does.

    ``beside`` names the routes the server serves next to this app under the same
    prefix, with the methods each takes (the local service's ``instance`` and
    ``stop``). The router hands this app every path below the prefix that no route
    matched in full, so a request to one of those with another method lands here,
    and is answered 405 as that route's own refusal would have been. A request
    with a method the route takes lands here only on another spelling of its path
    (a trailing slash), which names no route here: 404.

    ``writes`` answers the ``batch`` route: it is given the request's JSON and
    returns the status and the answer. Without it this app has no such route. What
    a caller may write is decided by the tools ``writes`` runs, each under the
    same access check as a call to that tool, so ``viewer`` is not asked. ``repair``
    answers the ``repair`` route in the same way.

    ``recall`` runs one agent's recall for a search ranked as recall ranks it
    (``search`` with ``sort=relevance``, cpersona/dashboard/ranked.py); the recall
    waits on the server's running loop, so it runs there rather than in a worker
    thread. Without it that sort is answered as the dashboard answers it, refused
    as an unknown sort, never with rows in another order.

    ``vectors`` says whether vectors are in use and how far the fill of the missing
    ones has come. Only the running server knows, so the ``state`` route adds it to the
    dashboard's answer, under ``vectors``, for a caller who reads every agent: it
    describes the whole store.
    """
    name = store_name(db_path)
    checking = OneRun()
    turns = ranked.Turns()
    posts = {BATCH: writes, REPAIR: repair}
    choices = {
        TOOL_SURFACE: OwnersChoice(
            (tool_surface.DEFAULT, tool_surface.FULL),
            "Only the store's owner chooses its tool list.",
            'Send {"choice": "default"}, {"choice": "full"}, or {"choice": null} to leave the choice to the store\'s age',
            lambda own: tool_surface.choose(own),
        ),
        RECALLS: OwnersChoice(
            (True, False),
            "Only the store's owner chooses whether its recalls are recorded.",
            'Send {"choice": true}, {"choice": false}, {"choice": null} for no choice of the store\'s own, '
            'or {"clear": true} to delete the recalls kept, with "through": <id> only those up to that one',
            lambda own: recall_log.choose(own, db_path),
            lambda through: recall_log.clear_recalls(db_path, through),
        ),
    }

    async def app(scope, receive, send):
        if scope["type"] != "http":
            # bug-1034: a websocket is refused, not left without an answer.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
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
        # One spelling per route: "/memories", not "//memories" or "/memories/".
        route = path[1:] if path.startswith("/") else path
        if beside and route in beside:
            if scope.get("method") in beside[route]:
                return await as_json(404, {"ok": False, "error": "not found"})
            return await as_json(405, {"ok": False, "error": "Method not allowed."}, beside[route])
        if posts.get(route) is not None:
            if scope.get("method") != "POST":
                return await as_json(405, {"ok": False, "error": "Method not allowed."}, ("POST",))
            # The server's own budget for a request body, whatever its mode: this
            # route holds the whole body in memory before it reads it.
            raw = await _body(receive, config.HTTP_MAX_BODY_BYTES)
            if raw is None:
                return await as_json(
                    413,
                    {
                        "ok": False,
                        "error": f"The request is longer than {config.HTTP_MAX_BODY_BYTES} bytes"
                        + ("; send fewer operations at a time." if route == BATCH else "."),
                    },
                )
            try:
                payload = json.loads(raw)
            except (ValueError, RecursionError):
                return await as_json(400, {"ok": False, "error": "The request body is not JSON; nothing was run."})
            return await as_json(*await posts[route](payload))
        if route in choices:
            # Made where the write route is the owner's: the local service's.
            sets = local and writes is not None
            method = scope.get("method")
            if method not in ("GET", "HEAD") and not (sets and method == "POST"):
                return await as_json(
                    405, {"ok": False, "error": "Method not allowed."}, ("GET", "HEAD", "POST") if sets else ("GET", "HEAD")
                )
            reach, why = viewer()
            if reach is None:
                return await as_json(403, {"ok": False, "error": why})
            if method == "POST":
                code, made = await _make(choices[route], receive, reach)
                if code != 200:
                    return await as_json(code, made)
                if route == RECALLS:
                    return await as_json(200, {**made, "recording": await asyncio.to_thread(recall_log.described, db_path)})
        if route == TOOL_SURFACE:
            # The list a client that sends this request's header would be shown.
            asked = _request_headers(scope).get(tool_surface.HEADER.lower(), "").strip().lower()
            # An HTTP server's connections have no name, so it shows what it decided first.
            return await as_json(200, {"ok": True, **tool_surface.described(asked, named=local)})
        if route != "health" and route not in ROUTES:
            return await as_json(404, {"ok": False, "error": "not found"})
        if scope.get("method") not in ("GET", "HEAD"):
            return await as_json(405, {"ok": False, "error": "This part of the API only reads."})
        reach, why = viewer()
        if reach is None:
            return await as_json(403, {"ok": False, "error": why})
        if route == "health":
            # The store's health counts records of every agent; only a caller who
            # reads every agent sees it.
            if health is None or not reach.everything:
                return await as_json(404, {"ok": False, "error": "Store health is not shown here."})
            if checking.busy():
                return await as_json(429, {"ok": False, "error": "A health check is running; ask again when it has finished."})
            try:
                out = await checking.run(checked(health))
            except Exception as e:  # noqa: BLE001 - reported to the caller, not raised
                # The exception's text may name the store's path; only the owner's is told it.
                said = f": {e}" if local and reach.grants is None else "."
                return await as_json(502, {"ok": False, "error": f"The health check did not finish{said}"})
            return await as_json(200, out)
        q = {k: v[0] for k, v in parse_qs(scope.get("query_string", b"").decode("latin-1")).items()}
        if recall is not None and ranked.asked(route, q):
            return await as_json(
                *await ranked.answer(db_path, q, reach, recall=recall, turns=turns, detail=local and reach.grants is None)
            )
        passed = None if local and reach.grants is None else reach
        code, out = await asyncio.to_thread(web.answer, db_path, f"/api/{route}", q, name, passed)
        if route == "state" and code == 200 and vectors is not None and reach.everything:
            # A new answer: this one may be shared with another caller waiting for it.
            out = {**out, "vectors": await vectors()}
        return await as_json(code, out)

    return app
