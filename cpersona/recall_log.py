"""The history of a store: its recalls, and the writes to its records.

One SQLite file beside the store (``<db>.recall-log.db``) with a table for each.

``recall_log`` (2.6.17) is off by default (``CPERSONA_RECALL_LOG``). When on, every
``recall`` and ``reconstruct`` call writes one row: when it ran, which tool, the scope,
the query, the arguments, the references it returned, how long it took, and its trace —
the same trace ``trace=true`` returns, compressed with zlib and otherwise unchanged.
The trace carries references, ranks, scores and reasons, never stored text
(recall_trace.py), so the query is the only text the log adds.

``write_log`` (2.7) is always kept: one row for each call that changed records, for each
agent whose records it changed, saying when, through which tool, which records (by
reference) and how many. It holds no text of any record, no name of an entity, a folder
or a file, and no hash of any of them, so a deleted record leaves nothing of itself
here: ``_kept`` lets through a closed list of flags and counts and nothing else.

A session that paused persistence writes neither. The file is created owner-only, and
nothing is added to the store's schema, its backups or its exports. Several servers may
share one store (one per agent session); SQLite's locking keeps their rows whole, and
each write trims its own table: the newest ``CPERSONA_RECALL_LOG_SIZE`` recalls, the
newest ``WRITES_KEPT`` writes. A failed write is logged and dropped: the call it
describes has already been answered and must not fail for it. So neither table is an
audit record, and a row that is missing is no proof that nothing happened.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import json
import logging
import os
import re
import sqlite3
import threading
import time
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from pathlib import Path

from cpersona import acl, config, session
from cpersona._vendored_mcp_common import fileperms

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS recall_log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    tool TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    deep INTEGER NOT NULL DEFAULT 0,
    query TEXT NOT NULL,
    args TEXT NOT NULL,
    returned TEXT NOT NULL,
    ms REAL NOT NULL,
    trace BLOB NOT NULL
)
"""

# A table of its own rather than rows of the one above: a 2.6 server reads every row of
# that one as a recall and trims it by row count, and the many recalls would push the
# writes out. AUTOINCREMENT, so the id of a purged row is never given to another.
_WRITES_SCHEMA = """
CREATE TABLE IF NOT EXISTS write_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    tool TEXT NOT NULL,
    via TEXT NOT NULL,
    actor TEXT NOT NULL,
    client_id TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL,
    other_agent_id TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    refs TEXT NOT NULL DEFAULT '[]',
    n INTEGER NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
)
"""

#: The newest write rows kept.
WRITES_KEPT = 5000

#: The most references one write row names; ``n`` counts every record it changed.
MAX_REFS = 100

#: How long a row waits for another process to let go of the file before it is dropped.
#: The call it describes is answered only after it.
LOCK_WAIT_SECONDS = 1.0

#: The agent of a write that belongs to no one agent. Only a viewer who reads every
#: agent sees such a row.
EVERY_AGENT = "*"


def path_for(db_path: str) -> str | None:
    """Where the log of the store at ``db_path`` lives, or None for an in-memory store.
    The dashboard reads the log of the store it opened, not of this server's."""
    if not db_path or db_path == ":memory:":
        return None
    return f"{db_path}.recall-log.db"


def log_path() -> str | None:
    """Where this server's log lives: beside its store."""
    return path_for(config.DB_PATH)


def enabled() -> bool:
    return bool(config.RECALL_LOG) and log_path() is not None


# One thread of this process writes at a time. Several opening a file that is being made
# collide on its journal mode, which SQLite answers with an error rather than a wait.
_writing = threading.Lock()


@contextlib.contextmanager
def _to_write(path: str) -> Iterator[sqlite3.Connection]:
    """A connection for one transaction, committed at the end, or an exception."""
    if not _writing.acquire(timeout=LOCK_WAIT_SECONDS):
        raise TimeoutError("another write to the history is waiting for the file")
    try:
        conn = _connect(path)
        try:
            with conn:
                yield conn
        finally:
            conn.close()
    finally:
        _writing.release()


def _connect(path: str) -> sqlite3.Connection:
    fileperms.create_private(path)  # owner-only before SQLite derives -wal / -shm from it
    conn = sqlite3.connect(path, timeout=LOCK_WAIT_SECONDS)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        # Both, whichever is written: a 2.6 server that finds the file reads recall_log.
        conn.execute(_SCHEMA)
        conn.execute(_WRITES_SCHEMA)
    except BaseException:
        conn.close()
        raise
    return conn


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write(
    *,
    tool: str,
    agent_id: str,
    project_id: str | None,
    channel: str,
    deep: bool,
    query: str,
    args: dict,
    returned: list[str],
    ms: float,
    trace: dict,
) -> bool:
    """Append one row and trim to the configured size. Returns whether it was written.

    It may wait for the file's lock, so a server runs it off its event loop."""
    path = log_path()
    if path is None:
        return False
    try:
        body = zlib.compress(json.dumps(trace, ensure_ascii=False, default=str).encode("utf-8"), 6)
        with _to_write(path) as conn:
            conn.execute(
                "INSERT INTO recall_log (at, tool, agent_id, project_id, channel, deep, query, args, returned, ms, trace)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _now(),
                    tool,
                    agent_id,
                    project_id or "",
                    channel or "",
                    1 if deep else 0,
                    query,
                    json.dumps(args, ensure_ascii=False, default=str),
                    json.dumps(returned, ensure_ascii=False),
                    round(ms, 2),
                    body,
                ),
            )
            conn.execute(
                "DELETE FROM recall_log WHERE id <= (SELECT max(id) FROM recall_log) - ?",
                (max(1, int(config.RECALL_LOG_SIZE)),),
            )
        return True
    except Exception as exc:  # noqa: BLE001 — the recall was answered; the log must not fail it
        logger.warning("recall log not written: %s", type(exc).__name__)
        return False


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


#: What a purge of an agent does to each table. An agent named only as the other side of
#: a merge leaves the row, which is the remaining agent's, without its name.
_PURGES = (
    ("recall_log", "DELETE FROM recall_log WHERE agent_id = ?"),
    ("write_log", "DELETE FROM write_log WHERE agent_id = ?"),
    ("write_log", "UPDATE write_log SET other_agent_id = '' WHERE other_agent_id = ?"),
)


async def purge_agent(agent_id: str) -> int:
    """Delete one agent's rows from both tables (bug-913). Returns how many it touched.

    delete_agent_data removes everything belonging to an agent, and the query text
    here is stored nowhere else. Runs whether or not recalls are logged now, since a log
    written earlier is still on disk; with no log file there is nothing to do and
    none is created. Each statement commits by itself, and a table the file does not
    have is passed over: a file an earlier version made has no write_log, and in one
    transaction that would undo the deletion of the queries. Off the event loop, as it
    can wait for the file.
    """
    return await asyncio.to_thread(_purge, agent_id)


def _purge(agent_id: str) -> int:
    path = log_path()
    if path is None or not os.path.exists(path):
        return 0
    gone = 0
    try:
        conn = sqlite3.connect(path, timeout=5)
        try:
            for table, sql in _PURGES:
                if _has_table(conn, table):
                    with conn:
                        gone += conn.execute(sql, (agent_id,)).rowcount
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — post-commit, as the other purges
        logger.warning("history rows of %s not purged: %s", agent_id, type(exc).__name__)
    return gone


def read_trace(blob: bytes) -> dict:
    """A stored trace, decompressed: what ``trace=true`` returned for that call."""
    return json.loads(zlib.decompress(blob).decode("utf-8"))


# ---- The writes ------------------------------------------------------------------------

#: The tools whose calls leave a row, when they changed something.
RECORDED = frozenset(
    {
        "store",
        "update_memory",
        "delete_memory",
        "lock_memory",
        "unlock_memory",
        "archive_episode",
        "delete_episode",
        "update_profile",
        "declare_associations",
        "organize_folders",
        "import_memories",
        "merge_memories",
        "delete_agent_data",
        "export_memories",
        "check_health",
        "deep_check",
    }
)

#: Every other tool that can demand write access, and why its calls leave no row.
EXCLUDED = {
    "calibrate_threshold": "it changes how recall is tuned, not a record",
    "set_recall_precision": "it changes how recall is tuned, not a record",
    "pause_persistence": "it changes no record",
    "resume_persistence": "it changes no record",
    "check_update": "it installs a release and changes no record",
}

# What `detail` may hold: a flag or a count under each key, one of the named words, or a
# group of counts. Every value is a number, a flag or a word of this list, so no text of
# a record can reach a row whatever a handler passes.
_FLAGS_AND_COUNTS = frozenset(
    {"lock", "duplicate", "filed", "truncated", "chars_before", "chars_after", "was_locked", "moved_out", "refs_dropped"}
)
_WORDS = {"result": frozenset({"stored", "skipped"}), "mode": frozenset({"copy", "move"})}
_GROUPS = {
    "associations": frozenset({"entities", "aliases", "mentions", "relations", "retracted"}),
    "counts": frozenset({"memories", "episodes", "profiles", "entities", "relations", "folders", "skipped"}),
    "ops": frozenset({"add", "update", "delete"}),
}


def _check_names() -> frozenset[str]:
    from cpersona import checks

    return frozenset(checks.HEALTH_CHECK_NAMES) | frozenset(checks.DEEP_CHECK_NAMES)


def _kept(detail: dict) -> dict:
    """``detail`` without what a row may not hold, and without the counts that are zero."""
    out: dict = {}
    for key, value in detail.items():
        if key in _FLAGS_AND_COUNTS:
            if isinstance(value, int):
                out[key] = value
        elif key in _WORDS:
            if value in _WORDS[key]:
                out[key] = value
        elif (key in _GROUPS or key == "checks") and isinstance(value, dict):
            names = _GROUPS[key] if key in _GROUPS else _check_names()
            out[key] = {name: count for name, count in value.items() if name in names and isinstance(count, int) and count}
    return out


class _Change:
    """What one call changed of one agent's records."""

    def __init__(self) -> None:
        self.refs: dict[str, None] = {}  # in the order they were named, each once
        self.n = 0
        self.other_agent_id = ""
        self.project_id = ""
        self.channel = ""
        self.detail: dict = {}


class _Call:
    """The call being answered: how it arrived, and what its handler says it changed."""

    def __init__(self, via: str, actor: dict | None = None) -> None:
        self.via = via
        self.actor = actor or {"type": "Agent", "id": "", "name": ""}
        self.changes: dict[str, _Change] = {}


class _Batch(_Call):
    """The write route's request, whose operations leave one row between them."""

    def __init__(self) -> None:
        super().__init__("batch")
        self.requested = 0
        self.done: list[tuple[str, _Call]] = []


# None where nobody is recording: a handler that a program calls as a library function
# names what it changed to no one.
_CALL: ContextVar[_Call | None] = ContextVar("cpersona_recorded_call", default=None)


def changed(
    agent_id: str,
    refs: Iterable[str] = (),
    *,
    n: int | None = None,
    other_agent_id: str = "",
    project_id: str | None = None,
    channel: str | None = None,
    **detail,
) -> None:
    """Say what the call being answered changed, once the change has committed.

    ``agent_id`` owns the records in ``refs``, and ``n`` is how many things changed where
    that is not the number of references. A call that says this more than once for an
    agent still leaves that agent one row. A preview changes nothing, so it says nothing.
    """
    call = _CALL.get()
    if call is None or session.PREVIEW.get():
        return
    change = call.changes.setdefault(agent_id or EVERY_AGENT, _Change())
    refs = list(refs)
    change.refs.update(dict.fromkeys(refs))
    change.n += len(refs) if n is None else n
    change.other_agent_id = other_agent_id or change.other_agent_id
    change.project_id = change.project_id if project_id is None else project_id
    change.channel = change.channel if channel is None else channel
    for key, value in detail.items():
        if isinstance(value, dict):
            change.detail.setdefault(key, Counter()).update(value)  # a Counter's update adds
        else:
            change.detail[key] = value


@contextlib.contextmanager
def arriving(via: str) -> Iterator[None]:
    """Calls made inside arrived through ``via`` rather than as a tool call of their own."""
    token = _CALL.set(_Call(via))
    try:
        yield
    finally:
        _CALL.reset(token)


@contextlib.asynccontextmanager
async def recording(tool: str, *, actor: dict, session_key: str = "", via: str = ""):
    """Keep what the handler run inside says it changed, as the rows of one ``tool`` call.

    The rows are written when the handler has finished, also when it raised: what it
    said by then had committed.
    """
    outer = _CALL.get()
    call = _Call(via or (outer.via if outer is not None else "mcp"), actor)
    token = _CALL.set(call)
    try:
        yield
    finally:
        _CALL.reset(token)
        if tool == "store":
            _settle_store(call)
        if isinstance(outer, _Batch):
            outer.done.append((tool, call))
        else:
            await _keep(tool, call, session_key)


def _settle_store(call: _Call) -> None:
    """A store is one change to one record, whatever its lock, association and folder
    riders did beside it. One answered by a record already there changed nothing unless
    a rider did."""
    for agent_id, change in list(call.changes.items()):
        detail = change.detail
        locked = detail.get("lock") and not detail.get("was_locked")
        if detail.get("duplicate") and not (locked or detail.get("associations")):
            del call.changes[agent_id]
        change.refs = dict.fromkeys(list(change.refs)[:1])
        change.n = 1


@contextlib.asynccontextmanager
async def batch():
    """One request of the write route: one row for each agent, not one for each operation.

    The caller sets ``requested`` on what this yields to the number of operations the
    request carried. A request of one leaves the row of the tool it ran.
    """
    request = _Batch()
    token = _CALL.set(request)
    try:
        yield request
    finally:
        _CALL.reset(token)
        if request.requested == 1:
            for tool, call in request.done:
                await _keep(tool, call)
        elif request.done:
            await _keep("batch", _together(request))


def _together(request: _Batch) -> _Call:
    from cpersona.batch import OPERATIONS

    names = {tool: name for name, (tool, _, _) in OPERATIONS.items()}
    whole = _Call(request.via, request.done[0][1].actor)
    buckets: dict[str, set[tuple[str, str]]] = {}
    for tool, call in request.done:
        for agent_id, change in call.changes.items():
            one = whole.changes.setdefault(agent_id, _Change())
            one.refs.update(change.refs)
            one.n += change.n
            one.detail.setdefault("ops", Counter())[names[tool]] += 1
            buckets.setdefault(agent_id, set()).add((change.project_id, change.channel))
    for agent_id, seen in buckets.items():
        if len(seen) == 1:  # an edit names its record by id, so one request can reach several buckets
            whole.changes[agent_id].project_id, whole.changes[agent_id].channel = seen.pop()
    return whole


# Rows of writes this process could not keep, for a reader to know that some are missing.
_dropped = 0


async def _keep(tool: str, call: _Call, session_key: str = "") -> None:
    global _dropped
    if not call.changes or log_path() is None:
        return
    if session.is_paused_for(session.resolve_session_key(session_key)[0]):
        return
    principal = acl.current_principal() if acl.is_active() else None
    if not await asyncio.to_thread(_write_changes, tool, call, principal.client_id if principal else ""):
        _dropped += len(call.changes)


def dropped() -> int:
    return _dropped


def reset_dropped_for_tests() -> None:
    """Forget the dropped rows. Test-only; there is no runtime caller."""
    global _dropped
    _dropped = 0


def _write_changes(tool: str, call: _Call, client_id: str) -> bool:
    """Append one row for each agent, and trim to the newest ``WRITES_KEPT``. Returns
    whether they were written."""
    try:
        rows = []
        for agent_id, change in call.changes.items():
            refs = list(change.refs)
            detail = _kept(change.detail)
            if len(refs) > MAX_REFS:
                detail["refs_dropped"] = len(refs) - MAX_REFS
            rows.append(
                (
                    _now(), tool, call.via, json.dumps(call.actor, ensure_ascii=False), client_id,
                    agent_id, change.other_agent_id, change.project_id, change.channel,
                    json.dumps(refs[:MAX_REFS]), change.n, json.dumps(detail),
                )
            )
        with _to_write(log_path()) as conn:
            conn.executemany(
                "INSERT INTO write_log (at, tool, via, actor, client_id, agent_id, other_agent_id, project_id,"
                " channel, refs, n, detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            conn.execute("DELETE FROM write_log WHERE id <= (SELECT max(id) FROM write_log) - ?", (WRITES_KEPT,))
        return True
    except Exception as exc:  # noqa: BLE001 — the write was made; its history must not fail it
        logger.warning("history of a write not kept: %s", type(exc).__name__)
        return False


def _recorded(name: str, handler):
    async def recorded(arguments: dict) -> dict:
        agent_id = arguments.get("agent_id")
        actor = {"type": "Agent", "id": agent_id if isinstance(agent_id, str) else "", "name": ""}
        async with recording(name, actor=actor, session_key=arguments.get("session_key") or ""):
            return await handler(arguments)

    recorded.__wrapped__ = handler
    return recorded


def install(registry) -> None:
    """Record what the write tools change, however they are reached.

    Every way in (a tool call, a gateway's operation, the write route) runs the handler
    the registry holds, so wrapping it here covers them all. It goes inside the access
    guard, so a refused call never reaches it.
    """
    for name in RECORDED & registry._handlers.keys():
        registry._handlers[name] = _recorded(name, registry._handlers[name])


# ---- Reading both ----------------------------------------------------------------------

KINDS = ("recall", "write", "all")
#: The most rows one page of the history holds.
PAGE_MAX = 200
#: The references of a write whose records a page describes.
_DESCRIBED = 3
#: A search for one record: the calls that name it, rather than a text.
RECALL_REF = re.compile(r"^(mem|ep):\d+$")

_RECALL_COLUMNS = "id, at, tool, agent_id, project_id, channel, deep, query, returned, ms"


def open_to_read(db_path: str) -> sqlite3.Connection | None:
    """The log of the store at ``db_path``, read-only, or None when there is no file."""
    path = path_for(str(Path(db_path).expanduser()))
    if not path or not os.path.isfile(path):
        return None
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def recalls_kept(db_path: str) -> bool:
    """Whether recalls of the store at ``db_path`` are being logged."""
    return bool(config.RECALL_LOG) and path_for(db_path) is not None


def _readable(scope, agent_id: str) -> bool:
    if agent_id == EVERY_AGENT:
        return scope is None or scope.everything
    return scope is None or scope.readable(agent_id)


def recall_rows(
    log: sqlite3.Connection, scope, query: str = "", agent: str = "", tools: Iterable[str] = (), before=None
) -> Iterator[dict]:
    """The logged recalls ``scope`` may read, newest first, narrowed by what is given.

    A reference (``mem:12``) as ``query`` keeps the calls whose trace names that record,
    any other text the calls whose query contains it."""
    by_ref = query if RECALL_REF.match(query) else ""
    where, args = _narrowed("recall", agent, "agent_id = ?", tools, before)
    columns = f"{_RECALL_COLUMNS}{', trace' if by_ref else ''}"
    for r in log.execute(f"SELECT {columns} FROM recall_log{where} ORDER BY at DESC, id DESC", args):
        if not _readable(scope, r["agent_id"]):
            continue
        if by_ref:
            if f'"{by_ref}"' not in json.dumps(read_trace(r["trace"])):
                continue
        elif query and query.lower() not in r["query"].lower():
            continue
        returned = json.loads(r["returned"])
        yield {
            "id": r["id"], "at": r["at"], "tool": r["tool"], "agent_id": r["agent_id"],
            "project_id": r["project_id"], "channel": r["channel"], "deep": bool(r["deep"]),
            "query": r["query"], "returned": len(returned), "ms": r["ms"],
            **({"returned_ref": by_ref in returned} if by_ref else {}),
        }


def _write_rows(log: sqlite3.Connection, scope, query: str, agent: str, tools: Iterable[str], before) -> Iterator[dict]:
    """The writes ``scope`` may read, newest first. They hold no text, so a ``query`` that
    is not a reference matches none."""
    if (query and not RECALL_REF.match(query)) or not _has_table(log, "write_log"):
        return
    where, args = _narrowed("write", agent, "? IN (agent_id, other_agent_id)", tools, before)
    if query:
        # With its quotes, so that mem:1 is not found in mem:12.
        where += f"{' AND' if where else ' WHERE'} instr(refs, ?) > 0"
        args.append(f'"{query}"')
    everything = scope is None or scope.everything
    for r in log.execute(f"SELECT * FROM write_log{where} ORDER BY at DESC, id DESC", args):
        other = r["other_agent_id"]
        if not _readable(scope, r["agent_id"]) or (other and not _readable(scope, other)):
            continue
        yield {
            "id": r["id"], "at": r["at"], "tool": r["tool"], "via": r["via"], "actor": json.loads(r["actor"]),
            **({"client_id": r["client_id"]} if everything and r["client_id"] else {}),
            "agent_id": r["agent_id"],
            **({"other_agent_id": other} if other else {}),
            "project_id": r["project_id"], "channel": r["channel"],
            "refs": json.loads(r["refs"]), "n": r["n"], "detail": json.loads(r["detail"]),
        }


def _narrowed(kind: str, agent: str, names_agent: str, tools: Iterable[str], before) -> tuple[str, list]:
    """The WHERE clause, and its arguments, that both tables share."""
    where, args = [], []
    if agent:
        where.append(names_agent)
        args.append(agent)
    tools = list(tools)
    if tools:
        where.append(f"tool IN ({','.join('?' * len(tools))})")
        args += tools
    if before is not None:
        # The rows after (at, kind, id) in the order the two tables are merged in.
        at, its_kind, its_id = before
        same_second = "1" if kind < its_kind else "id < ?" if kind == its_kind else "0"
        where.append(f"(at < ? OR (at = ? AND {same_second}))")
        args += [at, at, *([its_id] if kind == its_kind else [])]
    return f" WHERE {' AND '.join(where)}" if where else "", args


def _cursor(text: str) -> tuple[str, str, int] | None:
    if not text:
        return None
    at, kind, row_id = (text.split("|") + ["", ""])[:3]
    if kind not in KINDS[:2] or not row_id.isdigit():
        raise ValueError("before is the next of an earlier page")
    return at, kind, int(row_id)


def history(
    db_path: str,
    scope,
    describe: Callable[[str, int], dict],
    *,
    kind: str = "recall",
    agent: str = "",
    tools: Iterable[str] = (),
    query: str = "",
    before: str = "",
    limit: int = 50,
) -> dict:
    """One page of the recalls and the writes of the store at ``db_path``, newest first.

    ``scope`` is what the viewer may read (None for all of it): a write is shown only to
    one who reads both of the agents it names. ``describe`` gives a record's start, for
    the first references of a write.
    """
    query, tools, start = query.strip(), list(tools), _cursor(before)
    limit = max(1, min(int(limit), PAGE_MAX))
    rows: list[dict] = []
    log = open_to_read(db_path)
    if log is not None:
        try:
            found = []
            if kind != "write":
                found.append({"kind": "recall", **r} for r in recall_rows(log, scope, query, agent, tools, start))
            if kind != "recall":
                found.append({"kind": "write", **r} for r in _write_rows(log, scope, query, agent, tools, start))
            for row in heapq.merge(*found, key=lambda r: (r["at"], r["kind"], r["id"]), reverse=True):
                rows.append(row)
                if len(rows) > limit:
                    break
        finally:
            log.close()
    more = len(rows) > limit
    rows = rows[:limit]
    for row in rows:
        if row["kind"] == "write":
            row["records"] = {}
            for ref in row["refs"][:_DESCRIBED]:
                record_kind, _, record_id = ref.partition(":")
                row["records"][ref] = describe(record_kind, int(record_id))
    return {
        "rows": rows,
        "next": "{at}|{kind}|{id}".format(**rows[-1]) if more else None,
        "recording": {"recalls": recalls_kept(db_path), "writes": path_for(db_path) is not None},
        "dropped": dropped(),
    }
