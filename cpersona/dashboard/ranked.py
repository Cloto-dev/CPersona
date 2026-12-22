"""A person's search, ranked as recall ranks it: ``GET /api/v1/search?sort=relevance``.

The read API's ``search`` is the dashboard's full-text search, newest first by
default. With ``sort=relevance`` it answers what an AI's ``recall`` would: the
records of one agent, or of every agent the caller reads, in the order recall
returns them. The ranking is recall's own code, which the server hands the app
(``recall``), never a copy of it. A service from before this sort refuses it as
an unknown sort (400), so a client is never shown a newest-first list as a ranking.

It is not a recall. A person searching is not an AI recalling, so nothing is
counted, logged or written: no recall count or last-recalled time is raised, no
row reaches the recall log and no notice an agent is owed is used up
(``count_as_recall`` in cpersona/memory_handlers.py).

The request: ``q``, the text as typed (the full-text search's operators are not
read); ``kind``, ``memories`` (the default) or ``episodes``; ``agent``, one agent's
exact id, else every agent the caller reads; ``limit``, 1 to 100 (default 50).
``offset`` other than 0 and ``case=1`` are refused: the ranking is one list, and
recall has no exact-case mode.

The answer: ``rows``, best first, each in the shape its list route gives
(``/memories`` or ``/episodes``); ``total``, how many rows there are; ``vector``,
whether the query was ranked with a vector (``used``; ``partial`` when some of the
agents' recalls had none; ``unavailable`` when none had, and recall ranked by its
keyword arms; ``off`` with no embedding client; null when no recall ran); and
``agents``, how many agents were searched (``searched``) of those the caller reads
that hold records of the kind (``readable``).

What order means:

- For one agent, its recall's answer at the same ``limit``, whole and in its
  order. ``limit`` is recall's own, which also sets how deep each of its arms
  looks, so the first ten rows at 50 may differ from a recall of 10. Recall shares
  it between memories and episodes, so fewer rows of one kind can come back, and
  may hold a few places beside it (the block arm's, the propagation seat), so a
  few more can.
- Across agents, recall ranks within one agent only: its thresholds, its gate
  calibration and its vector namespace are each agent's own, and its fused scores
  are not comparable between two lists. So each agent keeps its own order and the
  lists are interleaved by place: every agent's first row, then every agent's
  second, and so on. At one place a higher cosine to the query comes first and a
  row without one after; then the newer; then the lower id. An agent whose rows
  all fell below recall's quality gate (``gate_fallback``) comes after every row
  that passed it. The interleaved list is cut at ``limit`` rows, or at the length
  of the longest agent's answer when that is longer, so the answer holds as many
  rows as one recall returns.

What a caller sees: the agents are listed on a read-only connection narrowed to
the caller's scope (``Scope``), as every read is, and the rows recall returns are
read back through another such connection, so a record outside the scope is never
shown, counted or named. An agent the caller may not read and one that does not
exist get the same answer.

Load (``Turns``): each search runs one recall per agent on the server's own
connections, which an AI's recall reads through too. So one ranked search runs at
a time in an app, the turns go in the order the requests came, and one that finds
no turn within ``web.HEAVY_WAIT_SECONDS`` is refused (429). For each caller (one
client, and one person when a provider's token named who signed in with it;
``caller_of``) only the newest request counts: a client sends a search after each
pause in typing and cannot take one back, so a caller's older request still
waiting is answered at once as replaced (409), and one running starts no further
agent's recall and is answered the same way. No agent's recall
starts once ``BUDGET_SECONDS`` have passed since the first began, and
``agents.searched`` below ``agents.readable`` then says the answer is partial.
"""

import asyncio
import math
import sqlite3
from collections.abc import Awaitable, Callable

from cpersona import acl
from cpersona.dashboard import store, web
from cpersona.dashboard.scope import Scope
from cpersona.utils import _parse_timestamp_utc

#: The value of ``search``'s ``sort`` that asks for recall's order.
SORT = "relevance"
DEFAULT_LIMIT = 50
#: The recall tool's own ceiling, so every order given here is one the tool can give.
MAX_LIMIT = 100
#: No agent's recall starts this long after the first one began.
BUDGET_SECONDS = 15.0
#: What recall's answer puts before a record's id in its ``ref``, by the kind of record.
REF_PREFIX = {"memories": "mem:", "episodes": "ep:"}

REPLACED = "A newer search from this caller replaced this one."
BUSY = "Another search is being ranked; ask again in a moment."

#: One agent's recall, as the server runs it for this route: (agent_id, query,
#: limit) -> recall's answer, worst row first, with ``vector`` added.
Recall = Callable[[str, str, int], Awaitable[dict]]


def asked(route: str, q: dict) -> bool:
    """Whether a request to the read API asks for a ranked search."""
    return route == "search" and q.get("sort") == SORT


def _err(message: str) -> dict:
    return {"ok": False, "error": message}


def _request(q: dict) -> tuple[str, str, str, int]:
    """(text, kind, agent, limit) of a ranked search; ValueError says what is wrong."""
    text = q.get("q", "")
    if len(text) > store.SEARCH_MAX_CHARS:
        raise ValueError(f"a search is up to {store.SEARCH_MAX_CHARS} characters")
    kind = q.get("kind", "memories")
    if kind not in store.RANKED_KINDS:
        raise ValueError(f"kind is one of {', '.join(store.RANKED_KINDS)}")
    if int(q.get("offset", 0)) != 0:
        raise ValueError(f"sort={SORT} is one list and takes no offset; ask for up to {MAX_LIMIT} rows with limit")
    if q.get("case") == "1":
        raise ValueError(f"sort={SORT} ranks as recall does, which does not match case")
    limit = max(1, min(int(q.get("limit", DEFAULT_LIMIT)), MAX_LIMIT))
    return text, kind, q.get("agent", ""), limit


def caller_of(reach: Scope) -> tuple[str, str, str, str]:
    """Whose requests replace each other: the client the server resolved for this
    request (none without an access table, where the store has one owner), the
    person signed in with it when a provider's token named one (its issuer and
    subject, empty for a static token), and what it reads. Many people can sign in
    with one client, and one person's typing must not replace another's search."""
    principal = acl.current_principal()
    if principal is None:
        return ("", "", "", reach.key)
    return (principal.client_id, principal.issuer, principal.subject, reach.key)


class Turns:
    """Which ranked search an app computes now: one at a time, in the order the
    requests came, and for each caller only the newest. See the module's docstring
    for why."""

    def __init__(self) -> None:
        self._busy = False
        self._issued = 0
        # caller -> the ticket of its newest request still being answered. Tickets
        # are issued in the order requests come, and every request still waiting
        # for the turn is here, so the lowest ticket here is the next turn's.
        self._newest: dict[object, int] = {}
        self._waiting: list[asyncio.Future] = []

    def _wake(self) -> None:
        """Wake every request waiting for a turn, to look again whether it was
        replaced or the turn is now its own."""
        waiting, self._waiting = self._waiting, []
        for woken in waiting:
            if not woken.done():
                woken.set_result(None)

    async def run(
        self, caller, compute: Callable[[Callable[[], bool]], Awaitable[tuple[int, dict]]], wait: float
    ) -> tuple[int, dict]:
        """``compute(current)`` once this request has the turn, where ``current()``
        says whether it is still its caller's newest; else 409 or 429."""
        self._issued += 1
        ticket = self._issued
        self._newest[caller] = ticket
        # A request of this caller that waits for a turn learns at once that it was replaced.
        self._wake()

        def current() -> bool:
            return self._newest.get(caller) == ticket

        def mine() -> bool:
            # The turn is free and no request that came earlier still waits for it,
            # so a caller that keeps typing does not pass one that asked before.
            return not self._busy and min(self._newest.values()) == ticket

        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        try:
            while current() and not mine() and loop.time() < deadline:
                woken = loop.create_future()
                self._waiting.append(woken)
                # Woken by a change of turn, else when its time is up. Awaited directly:
                # before Python 3.12, wait_for returns rather than raising when the
                # request is given up on just after it was woken.
                timer = loop.call_at(deadline, lambda w=woken: w.done() or w.set_result(None))
                try:
                    await woken
                finally:
                    timer.cancel()
        except BaseException:
            if current():
                del self._newest[caller]
                # It may have been the next turn's: the others look again.
                self._wake()
            raise
        if not current():
            return 409, _err(REPLACED)
        if not mine():
            del self._newest[caller]
            return 429, _err(BUSY)
        self._busy = True
        try:
            return await compute(current)
        finally:
            self._busy = False
            if current():
                del self._newest[caller]
            self._wake()


def _read(db_path: str, reach: Scope, read: Callable[[sqlite3.Connection], object]):
    """``read`` on a read-only connection narrowed to ``reach``."""
    conn = store.open_store(db_path)
    try:
        reach.apply(conn)
        return read(conn)
    finally:
        conn.close()


def merge(answers: list[dict], kind: str, limit: int) -> list[int]:
    """The ids of the records of ``kind`` the agents' recalls returned, best first:
    interleaved by place (see the module's docstring), as many as one of those
    recalls returned at most.

    ``answers`` are the recalls' answers, each worst row first as recall gives them.
    A row that is not a record of ``kind`` (an episode in a search of memories, a
    profile) is not counted in its agent's places."""
    prefix = REF_PREFIX[kind]
    keyed: list[tuple] = []
    seen: set[int] = set()
    # `limit`, and the places recall holds beside its window when one agent's recall
    # held them: one agent's search then returns its recall's answer whole.
    most = limit
    for answer in answers:
        below_gate = bool(answer.get("gate_fallback"))
        place = 0
        for row in reversed(answer.get("messages") or []):
            ref = row.get("ref") if isinstance(row, dict) else None
            if not isinstance(ref, str) or not ref.startswith(prefix) or not ref[len(prefix):].isdigit():
                continue
            record_id = int(ref[len(prefix):])
            if record_id in seen:
                continue
            seen.add(record_id)
            cosine = (row.get("match_reason") or {}).get("cosine")
            if not isinstance(cosine, (int, float)):
                cosine = None
            stamp = row.get("timestamp")
            when = _parse_timestamp_utc(stamp) if isinstance(stamp, str) else None
            keyed.append(
                (
                    below_gate,
                    place,
                    # The highest cosine first, then the newest; a row without one last.
                    math.inf if cosine is None else -cosine,
                    math.inf if when is None else -when.timestamp(),
                    record_id,
                )
            )
            place += 1
        most = max(most, place)
    keyed.sort()
    return [key[-1] for key in keyed[:most]]


def _vector(states: list) -> str | None:
    """The agents' recalls' ``vector`` states, as one: the state they share, if they do."""
    distinct = set(states)
    if len(distinct) > 1:
        return "partial" if "used" in distinct else "unavailable"
    return next(iter(distinct), None)


async def answer(
    db_path: str, q: dict, reach: Scope, *, recall: Recall, turns: Turns, detail: bool
) -> tuple[int, dict]:
    """A ranked search: (status, JSON value).

    ``detail`` is True for the one caller who may be told where the store is and
    why a read failed: the local service's unnarrowed owner, as for every read."""
    try:
        text, kind, agent, limit = _request(q)
    except ValueError as e:
        return 400, _err(str(e))

    def agents(conn) -> list[str]:
        listed = store.agents_with_records(conn, kind)
        return [a for a in listed if a == agent] if agent else listed

    async def compute(current: Callable[[], bool]) -> tuple[int, dict]:
        listed = await asyncio.to_thread(_read, db_path, reach, agents)
        if not text.strip():
            # As the full-text search answers an empty one, and no recall is run for it.
            return 200, {"total": 0, "rows": [], "vector": None, "agents": {"searched": 0, "readable": len(listed)}}
        loop = asyncio.get_running_loop()
        answers: list[dict] = []
        started = None
        for agent_id in listed:
            if not current():
                return 409, _err(REPLACED)
            if started is None:
                started = loop.time()
            elif loop.time() - started >= BUDGET_SECONDS:
                break
            got = await recall(agent_id, text, limit)
            if got.get("error"):
                # Recall refused the query itself (half of a surrogate pair, say).
                return 400, _err(str(got["error"]))
            answers.append(got)
        ids = merge(answers, kind, limit)
        found = await asyncio.to_thread(_read, db_path, reach, lambda conn: store.rows_by_id(conn, kind, ids, text.strip()))
        # A record recall returned that this caller does not read, or that was
        # deleted since, is left out.
        rows = [found[i] for i in ids if i in found]
        return 200, {
            "total": len(rows),
            "rows": rows,
            "vector": _vector([a.get("vector") for a in answers]),
            "agents": {"searched": len(answers), "readable": len(listed)},
        }

    try:
        return await turns.run(caller_of(reach), compute, web.HEAVY_WAIT_SECONDS)
    except store.StoreError as e:
        return 409, _err(str(e) if detail else "The store cannot be read by this dashboard.")
    except sqlite3.Error as e:
        return 500, _err(f"The database could not be read: {e}" if detail else "The database could not be read.")
    except Exception as e:  # noqa: BLE001 - reported to the caller, not raised
        return 500, _err(f"The search could not be ranked: {e}" if detail else "The search could not be ranked.")
