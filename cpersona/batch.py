"""Several writes in one request: the write route of the versioned API.

A program that brings many records into a store (``cpersona import`` first)
sends them a batch at a time instead of one tool call each. A batch is a list of
operations, and each one runs the tool a client would have called for it:

- ``add`` runs ``store``,
- ``update`` runs ``update_memory``,
- ``delete`` runs ``delete_memory``,
- ``lock`` runs ``lock_memory``,
- ``unlock`` runs ``unlock_memory``.

Each call goes through the tool's own handler as the server holds it, so the
access table, a paused session, the content rules and the duplicate checks apply
to a batch exactly as they apply to the tools. There is no second way to write.
An ``add`` may say who wrote its text (``source``) and ask for the record to be
locked with it (``lock``); ``store`` reads both, and settles who wrote the text
when that is left out.

A request that is not well formed runs nothing: every operation is read, and
checked against its tool's argument schema, before the first one runs. After
that each operation is committed by itself, in order, and answered in its place
with what its tool answered. One the store refuses (a duplicate, a locked or
missing row) does not stop the ones after it, as it would not have between tool
calls.

With ``dry_run`` nothing is written. Each operation runs its tool up to the point
where the write would start (``session.PREVIEW``), so the answer is the one the
write's own checks give: whether an added record is new, a duplicate or refused,
whether an updated or deleted row is there, the caller's and unlocked, and whether
a row to lock or unlock is there and the caller's. The answers describe the store
as it is, not as the operations before would have left it. No embedding is computed.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Awaitable, Callable

from cpersona import session

#: The most operations one request carries. Each computes an embedding when it
#: writes, so a request stays short enough to answer in one HTTP exchange; a
#: sender with more sends another request.
MAX_OPS = 100

#: Operation -> (the tool it runs, the keys it takes besides ``op``, the ones it must carry).
OPERATIONS: dict[str, tuple[str, frozenset[str], frozenset[str]]] = {
    "add": ("store", frozenset({"id", "content", "source", "timestamp", "metadata", "lock"}), frozenset({"content"})),
    "update": ("update_memory", frozenset({"memory_id", "content"}), frozenset({"memory_id", "content"})),
    "delete": ("delete_memory", frozenset({"memory_id"}), frozenset({"memory_id"})),
    "lock": ("lock_memory", frozenset({"memory_id"}), frozenset({"memory_id"})),
    "unlock": ("unlock_memory", frozenset({"memory_id"}), frozenset({"memory_id"})),
}

_REQUEST_KEYS = frozenset({"agent_id", "project_id", "channel", "dry_run", "ops"})


def _refused(why: str) -> tuple[int, dict]:
    return 400, {"ok": False, "error": f"{why}; nothing was run"}


def _calls(payload) -> tuple[list[tuple[str, dict]] | None, str]:
    """The tool calls a request asks for, or None and what is wrong with it."""
    if not isinstance(payload, dict):
        return None, "the request body must be a JSON object"
    strangers = sorted(set(payload) - _REQUEST_KEYS)
    if strangers:
        return None, f"the request does not take {', '.join(strangers)}"
    agent_id = payload.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id:
        return None, "agent_id must name the agent the records belong to"
    scope = {}
    for key in ("project_id", "channel"):
        value = payload.get(key, "")
        if not isinstance(value, str):
            return None, f"{key} must be text"
        scope[key] = value
    if not isinstance(payload.get("dry_run", False), bool):
        return None, "dry_run must be true or false"
    ops = payload.get("ops")
    if not isinstance(ops, list) or not ops:
        return None, "ops must be a list of at least one operation"
    if len(ops) > MAX_OPS:
        return None, f"ops holds {len(ops)} operations and one request carries at most {MAX_OPS}"
    calls = []
    for index, op in enumerate(ops):
        name = op.get("op") if isinstance(op, dict) else None
        if not isinstance(name, str) or name not in OPERATIONS:
            return None, f"ops[{index}] must be an object whose op is one of {', '.join(OPERATIONS)}"
        tool, takes, needs = OPERATIONS[name]
        given = set(op) - {"op"}
        if given - takes:
            return None, f"ops[{index}] ({name}) does not take {', '.join(sorted(given - takes))}"
        if needs - given:
            return None, f"ops[{index}] ({name}) needs {', '.join(sorted(needs - given))}"
        arguments = {key: op[key] for key in given}
        # The agent is the request's, never an operation's: one batch writes one
        # agent's records. The bucket is where a store lands; every other operation
        # names its row by id, and its tool takes no bucket.
        arguments["agent_id"] = agent_id
        if name == "add":
            arguments.update(scope)
        calls.append((tool, arguments))
    return calls, ""


async def run(
    payload,
    *,
    refusal: Callable[[str, dict], str | None],
    call: Callable[[str, dict], Awaitable[dict]],
) -> tuple[int, dict]:
    """Answer one request: an HTTP status and the JSON body.

    ``refusal(tool, arguments)`` says why the tool's argument schema refuses the
    arguments, or None; ``call(tool, arguments)`` runs the tool's handler as the
    server holds it. Both are the server's, so this module decides nothing about
    a write that a tool call would not.
    """
    calls, wrong = _calls(payload)
    if calls is None:
        return _refused(wrong)
    for index, (tool, arguments) in enumerate(calls):
        why = refusal(tool, arguments)
        if why is not None:
            return _refused(f"ops[{index}] is not what {tool} takes: {why}")
    dry_run = payload.get("dry_run", False)
    results = []
    previewing = session.PREVIEW.set(True) if dry_run else None
    try:
        for tool, arguments in calls:
            try:
                results.append(await call(tool, arguments))
            except Exception as error:  # noqa: BLE001 - answered in the operation's place, as a tool call's is
                results.append({"ok": False, "error": str(error)})
    finally:
        if previewing is not None:
            session.PREVIEW.reset(previewing)
    return 200, {"ok": True, "dry_run": dry_run, "results": results}


def _shown(text: str) -> str:
    """A caller's text as a log line may hold it: a control, format or line-separator
    character is written as its escape, so the text cannot start a line of its own
    or move a terminal's cursor. Every other character is kept as it is.
    """
    return "".join(
        char.encode("unicode_escape").decode("ascii")
        if unicodedata.category(char)[0] == "C" or unicodedata.category(char) in ("Zl", "Zp")
        else char
        for char in text
    )


def summary(payload, status: int, answer: dict, client: str = "") -> str:
    """One line for the server's log about a request: who sent how many operations of
    which kind, and how they were answered. No text of any record is in it, and the
    agent and client names are written so that they cannot forge another line.

    A tool call is logged by the MCP server without its name; a request here carries
    up to MAX_OPS writes, so its line says what they were.
    """
    who = f"client {_shown(client)}" if client else "the server's token"
    if status != 200:
        return f"{who}: refused with {status}; nothing was run"
    ops = payload["ops"]
    kinds = ", ".join(f"{name} {sum(op['op'] == name for op in ops)}" for name in OPERATIONS if any(op["op"] == name for op in ops))
    results = answer["results"]
    done = sum(result.get("ok") is True for result in results)
    trial = " as a dry run" if answer.get("dry_run") else ""
    return f"{who}: agent {_shown(payload['agent_id'])}, {len(ops)} operations ({kinds}){trial}; {done} answered ok, {len(results) - done} not"
