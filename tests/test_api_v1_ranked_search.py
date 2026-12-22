"""A person's search ranked as recall ranks it: ``GET /api/v1/search?sort=relevance``.

The search returns the records an AI's recall would, in recall's order, by calling
recall itself, and it is not a recall: nothing is counted, logged or written, and no
notice an agent is owed is used up. It obeys the scopes every read obeys, ranks
across agents by interleaving each agent's own order, and holds the load a person's
typing puts on the recall connections to one search at a time, the newest of each
caller's (cpersona/dashboard/ranked.py). The contracts run against the local service
and an HTTP server as the server builds each.
"""

import asyncio
import contextlib
import json
import os
import sqlite3
import types
from collections.abc import Awaitable, Callable

import pytest
import pytest_asyncio

from cpersona import (
    acl,
    coarse_notice,
    config,
    database,
    health,
    memory_handlers,
    recall_log,
    server,
    session,
    tool_surface,
    update_check,
    vector,
)
from cpersona.dashboard import api, graph, overall, ranked, remote, store, web
from cpersona.dashboard.scope import Scope
from cpersona.database import get_db
from tests.conftest import FakeEmbeddingClient
from tests.test_api_v1 import TOKEN, _apps, _clients, _get

AGENT = "agent.ranked"
OTHER = "agent.other"
QUERY = "harbor ledger"
WHERE = ["local", "remote"]

# Stored oldest first. The best matches are the oldest, so recall's order is not the
# newest-first order of the lists or of the full-text search.
CORPUS = [
    ("2026-01-01T00:00:00+00:00", "the harbor ledger names every ship that entered the harbor ledger room"),
    ("2026-02-01T00:00:00+00:00", "a harbor ledger of cargo"),
    ("2026-03-01T00:00:00+00:00", "the harbor at dusk"),
    ("2026-04-01T00:00:00+00:00", "a ledger of lunch orders"),
    ("2026-05-01T00:00:00+00:00", "noodles on tuesday and the weekly sync"),
    ("2026-06-01T00:00:00+00:00", "the old ledger and the harbor master"),
]
MEMORY_KEYS = {"id", "agent_id", "project_id", "channel", "timestamp", "snippet", "recall_count", "locked"}
EPISODE_KEYS = {"id", "agent_id", "project_id", "channel", "start_time", "end_time", "created_at", "resolved", "keywords", "snippet"}


@pytest_asyncio.fixture
async def db(monkeypatch):
    conn = await get_db()
    for table in (
        "memories", "episodes", "profiles", "entities", "entity_aliases", "entity_mentions", "relations",
        "record_nodes", "record_blocks", "pending_memory_tasks",
    ):
        await conn.execute(f"DELETE FROM {table}")
    # Both kinds numbered from 1 again, so a memory and an episode share an id.
    await conn.execute("DELETE FROM sqlite_sequence WHERE name IN ('memories', 'episodes')")
    await conn.commit()
    session.reset_pauses_for_tests()
    health._reset()
    remote.clear()
    graph.clear_cache()
    overall.clear_cache()
    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(config, "DASHBOARD", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", True)
    yield conn
    acl.activate(None)
    health._reset()
    remote.clear()
    graph.clear_cache()
    overall.clear_cache()


async def _store(agent: str, rows=CORPUS) -> list[int]:
    ids = []
    for stamp, text in rows:
        r = await server.do_store_boundary(agent, None, content=text, timestamp=stamp)
        assert r.get("result") == "stored", r
        ids.append(r["id"])
    return ids


async def _episode(agent: str, summary: str, keywords: str) -> int:
    r = await server.do_archive_episode_boundary(agent, [], summary=summary, keywords=keywords)
    assert r.get("ok"), r
    return r["episode_id"]


async def _tool_refs(agent: str, query: str = QUERY, limit: int = 10) -> list[str]:
    """The refs the recall tool's own handler returns, best first."""
    result = await server.do_recall_boundary(agent, query, limit, False, "", [], None, "")
    return [m["ref"] for m in reversed(result["messages"]) if m.get("ref")]


async def _ranked(app, token=TOKEN, **params):
    params = {"sort": "relevance", "q": QUERY, **{k: str(v) for k, v in params.items()}}
    return await _get(app, "/api/v1/search", token=token, params=params)


def _refs(body: dict, kind: str = "memories") -> list[str]:
    prefix = "mem" if kind == "memories" else "ep"
    return [f"{prefix}:{r['id']}" for r in body["rows"]]


def _of(refs: list[str], kind: str = "memories") -> list[str]:
    return [r for r in refs if r.startswith("mem:" if kind == "memories" else "ep:")]


def _answer(*best_first: dict, gate_fallback: bool = False, vector_state: str = "used") -> dict:
    """A recall answer as the server's callable gives it: worst row first."""
    out = {"messages": list(reversed(best_first)), "vector": vector_state}
    if gate_fallback:
        out["gate_fallback"] = True
    return out


def _row(ref: str, cosine: float | None = None, timestamp: str | None = None) -> dict:
    row: dict = {"content": "x", "ref": ref}
    if cosine is not None:
        row["match_reason"] = {"signal": "rrf", "score": 0.1, "cosine": cosine}
    if timestamp is not None:
        row["timestamp"] = timestamp
    return row


class Recalls:
    """A stand-in for the server's recall callable that records what it was asked.

    ``answers`` maps an agent to its answer; ``hold`` makes the first recall of the
    query given wait until ``release`` is set."""

    def __init__(self, answers: dict | None = None, hold: str | None = None):
        self.answers = answers or {}
        self.asked: list[tuple[str, str, int]] = []
        self.hold = hold
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        self.running = 0
        self.most_at_once = 0

    async def __call__(self, agent_id: str, query: str, limit: int) -> dict:
        self.asked.append((agent_id, query, limit))
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        try:
            if self.hold is not None and query == self.hold:
                self.hold = None
                self.held.set()
                await self.release.wait()
            await asyncio.sleep(0)
            return self.answers.get(agent_id, _answer())
        finally:
            self.running -= 1


def _stub(monkeypatch, recalls: Recalls) -> Recalls:
    monkeypatch.setattr(server, "_ranked_recall", recalls)
    return recalls


# ---- The same order as recall

@pytest.mark.asyncio
@pytest.mark.parametrize("where", WHERE)
async def test_one_agents_search_is_in_the_order_its_recall_gives(db, fake_embedding_client, where):
    ids = await _store(AGENT)
    episodes = [
        await _episode(AGENT, "the harbor ledger was audited", "harbor ledger audit"),
        await _episode(AGENT, "lunch at the harbor", "lunch harbor"),
    ]
    tool = await _tool_refs(AGENT, limit=10)
    apps, reached = _apps()
    for kind in ("memories", "episodes"):
        body = (await _ranked(apps[where], kind=kind, limit=10)).json()
        assert _refs(body, kind) == _of(tool, kind), kind
        assert body["total"] == len(body["rows"])
        assert body["agents"] == {"searched": 1, "readable": 1}
        assert body["vector"] == "used"
    # The corpus tells recall's order from the newest-first one, so a list that is
    # merely sorted by time does not pass the comparison above.
    memories = _of(tool)
    newest_first = [f"mem:{i}" for i in reversed(ids) if f"mem:{i}" in memories]
    assert len(memories) >= 3 and memories != newest_first
    assert len(_of(tool, "episodes")) == len(episodes)
    # One agent named gives the same order.
    named = (await _ranked(apps[where], agent=AGENT, limit=10)).json()
    assert _refs(named) == memories
    assert reached == []


@pytest.mark.asyncio
async def test_the_rows_have_the_shape_of_their_list_route(db, fake_embedding_client):
    await _store(AGENT)
    await _episode(AGENT, "the harbor ledger was audited", "harbor ledger audit")
    apps, _ = _apps()
    for kind, keys in (("memories", MEMORY_KEYS), ("episodes", EPISODE_KEYS)):
        body = (await _ranked(apps["local"], kind=kind)).json()
        listed = (await _get(apps["local"], f"/api/v1/{kind}")).json()["rows"]
        assert body["rows"] and set(listed[0]) == keys
        for row in body["rows"]:
            assert set(row) == keys, kind
            # The row its list gives, but for the snippet, which is cut around the query.
            same = next(r for r in listed if r["id"] == row["id"])
            assert {k: v for k, v in row.items() if k != "snippet"} == {k: v for k, v in same.items() if k != "snippet"}


@pytest.mark.asyncio
async def test_the_propagation_seat_the_tool_holds_is_held_here_too(db, fake_embedding_client, monkeypatch):
    await _store(AGENT)
    without = await _tool_refs(AGENT, limit=2)
    monkeypatch.setattr(config, "RECALL_PROPAGATION_SEAT", True)
    tool = await _tool_refs(AGENT, limit=2)
    # The seat holds a row past the window here, or this test says nothing.
    assert len(tool) == len(without) + 1
    apps, _ = _apps()
    body = (await _ranked(apps["local"], limit=2)).json()
    assert _refs(body) == _of(tool)


@pytest.mark.asyncio
async def test_a_memory_and_an_episode_with_one_id_are_not_confused(db, fake_embedding_client):
    ids = await _store(AGENT)
    episode = await _episode(AGENT, "the harbor ledger was audited", "harbor ledger audit")
    assert episode in ids, "the two kinds number their records apart; this test needs one id in both"
    apps, _ = _apps()
    episodes = (await _ranked(apps["local"], kind="episodes")).json()["rows"]
    memories = (await _ranked(apps["local"], kind="memories")).json()["rows"]
    as_episode = next(r for r in episodes if r["id"] == episode)
    as_memory = next(r for r in memories if r["id"] == episode)
    assert as_episode["snippet"] == "the harbor ledger was audited" and as_episode["keywords"] == "harbor ledger audit"
    assert as_memory["snippet"] == dict(CORPUS)[as_memory["timestamp"]]
    assert all(set(r) == EPISODE_KEYS for r in episodes) and all(set(r) == MEMORY_KEYS for r in memories)


# ---- Not a recall

def _bookkeeping() -> list[tuple]:
    conn = sqlite3.connect(database.DB_PATH)
    try:
        return conn.execute("SELECT id, recall_count, last_recalled_at FROM memories ORDER BY id").fetchall()
    finally:
        conn.close()


def _log_rows() -> int:
    path = recall_log.log_path()
    if not os.path.exists(path):
        return 0
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT count(*) FROM recall_log").fetchone()[0]
    finally:
        conn.close()


@pytest.fixture
def recorded(monkeypatch):
    """Everything an ordinary recall records, on: recall counts (read and raised only
    with confidence on), the recall log, and the tool list's notice, whose record is
    written beside the store when nobody chose a list."""
    monkeypatch.setattr(config, "CONFIDENCE_ENABLED", True)
    monkeypatch.setattr(memory_handlers, "CONFIDENCE_ENABLED", True)
    monkeypatch.setattr(config, "TOOL_SURFACE", "")
    paths = (tool_surface.record_path(), recall_log.log_path())
    for path in paths:
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)
    tool_surface._reset()
    yield
    tool_surface._reset()
    for path in paths:
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", WHERE)
async def test_a_search_is_not_a_recall_and_writes_nothing(db, fake_embedding_client, recorded, monkeypatch, where):
    await _store(AGENT)
    before = _bookkeeping()
    apps, _ = _apps()
    # The recall log off, as it is by default: the tool's own recall still counts.
    body = (await _ranked(apps[where], limit=10)).json()
    assert body["rows"]
    assert _bookkeeping() == before
    assert all(r["recall_count"] == 0 for r in body["rows"])
    assert not os.path.exists(tool_surface.record_path())
    # The control: the recall tool's own handler, with the same rows, counts them
    # and writes the tool list's record.
    await _tool_refs(AGENT)
    after = _bookkeeping()
    raised = {row[0] for row, was in zip(after, before) if row[1] == was[1] + 1 and row[2] is not None}
    assert {r["id"] for r in body["rows"]} <= raised
    assert os.path.exists(tool_surface.record_path())
    # With the log on, the tool's recall is logged and the search is not.
    monkeypatch.setattr(config, "RECALL_LOG", True)
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 200)
    marked = _bookkeeping()
    assert (await _ranked(apps[where], limit=10)).status_code == 200
    assert _log_rows() == 0 and _bookkeeping() == marked
    await _tool_refs(AGENT)
    assert _log_rows() == 1


@pytest.mark.asyncio
async def test_a_search_uses_up_no_notice_an_agent_is_owed(db, fake_embedding_client, monkeypatch):
    await _store(AGENT)
    asked: list[str] = []

    def spy(name, answer=None):
        def told(*_a, **_k):
            asked.append(name)
            return answer
        return told

    async def scope_notice(**_k):
        asked.append("coarse")
        return None

    monkeypatch.setattr(health, "maybe_advisory", spy("advisory"))
    monkeypatch.setattr(update_check, "notice", spy("update"))
    monkeypatch.setattr(coarse_notice, "scope_notice", scope_notice)
    monkeypatch.setattr(tool_surface, "notice", spy("tool_surface"))
    apps, _ = _apps()
    for where in WHERE:
        assert (await _ranked(apps[where])).json()["rows"]
    assert asked == []
    # The control: each is asked once by an ordinary recall, so the spies sit where recall asks.
    await _tool_refs(AGENT)
    assert sorted(asked) == ["advisory", "coarse", "tool_surface", "update"]


# ---- What a caller may see

@pytest.mark.asyncio
async def test_a_client_searches_only_the_agents_its_grants_let_it_read(db, fake_embedding_client, monkeypatch):
    await _store(AGENT)
    secret = await _store(OTHER, [("2026-07-01T00:00:00+00:00", "the harbor ledger secret of the other agent")])
    _clients(v={AGENT: acl.PERM_READ})
    apps, _ = _apps()
    body = (await _ranked(apps["remote"], token="tok-v", limit=50)).json()
    assert body["rows"] and {r["agent_id"] for r in body["rows"]} == {AGENT}
    assert body["agents"] == {"searched": 1, "readable": 1}
    assert "secret" not in json.dumps(body) and secret[0] not in {r["id"] for r in body["rows"]}
    # Recall is not even run for the other agent.
    recalls = _stub(monkeypatch, Recalls())
    apps, _ = _apps()
    await _ranked(apps["remote"], token="tok-v")
    assert [a for a, _q, _n in recalls.asked] == [AGENT]


@pytest.mark.asyncio
async def test_an_agent_out_of_reach_and_one_that_does_not_exist_answer_alike(db, fake_embedding_client, monkeypatch):
    await _store(AGENT)
    await _store(OTHER)
    _clients(v={AGENT: acl.PERM_READ})
    recalls = _stub(monkeypatch, Recalls())
    apps, _ = _apps()
    hidden = await _ranked(apps["remote"], token="tok-v", agent=OTHER)
    missing = await _ranked(apps["remote"], token="tok-v", agent="agent.nobody")
    assert hidden.status_code == missing.status_code == 200
    assert hidden.content == missing.content
    assert hidden.json() == {"total": 0, "rows": [], "vector": None, "agents": {"searched": 0, "readable": 0}}
    assert recalls.asked == []


@pytest.mark.asyncio
async def test_an_agent_named_is_searched_by_its_exact_id(db, monkeypatch):
    # Ids that hold the one named at their start and at their end are other agents,
    # and so are those that sort before it and after it.
    assert OTHER < AGENT < f"{AGENT}.two" < f"sub.{AGENT}"
    for agent in (AGENT, OTHER, f"{AGENT}.two", f"sub.{AGENT}"):
        await _store(agent, CORPUS[:1])
    recalls = _stub(monkeypatch, Recalls())
    apps, _ = _apps()
    body = (await _ranked(apps["local"], agent=AGENT)).json()
    assert [a for a, _q, _n in recalls.asked] == [AGENT]
    assert body["agents"] == {"searched": 1, "readable": 1}


@pytest.mark.asyncio
async def test_a_record_recall_returns_outside_the_scope_is_not_shown(db, monkeypatch):
    mine = await _store(AGENT, CORPUS[:1])
    theirs = await _store(OTHER, CORPUS[1:2])
    # A recall answer naming a record of an agent the caller does not read: the
    # second barrier, the read-back through the caller's scope, leaves it out.
    _stub(monkeypatch, Recalls({AGENT: _answer(_row(f"mem:{theirs[0]}"), _row(f"mem:{mine[0]}"))}))
    _clients(v={AGENT: acl.PERM_READ})
    apps, _ = _apps()
    body = (await _ranked(apps["remote"], token="tok-v")).json()
    assert [r["id"] for r in body["rows"]] == [mine[0]]
    assert body["total"] == 1 and OTHER not in json.dumps(body)


@pytest.mark.asyncio
async def test_a_caller_the_read_api_refuses_is_refused_before_anything_runs(db, monkeypatch):
    await _store(AGENT, CORPUS[:1])
    recalls = _stub(monkeypatch, Recalls())
    acl.activate(acl.AclConfig(
        grants_by_client={"p": {"*": acl.PERM_READ}},
        token_entries=(("tok-p", "p"), ("tok-q", "q")),
        per_subject_clients=frozenset({"p"}),
    ))
    apps, _ = _apps()
    assert (await _ranked(apps["remote"], token="tok-p")).status_code == 403
    assert (await _ranked(apps["remote"], token="tok-q")).status_code == 403
    assert recalls.asked == []


# ---- Across agents

@pytest.mark.asyncio
async def test_across_agents_each_keeps_its_own_order(db, fake_embedding_client):
    await _store(AGENT)
    await _store(OTHER, CORPUS[::-1])
    mine, theirs = await _tool_refs(AGENT), await _tool_refs(OTHER)
    apps, _ = _apps()
    body = (await _ranked(apps["local"], limit=10)).json()
    assert body["agents"] == {"searched": 2, "readable": 2}
    by_agent = {AGENT: [], OTHER: []}
    for row in body["rows"]:
        by_agent[row["agent_id"]].append(f"mem:{row['id']}")
    assert by_agent == {AGENT: _of(mine), OTHER: _of(theirs)}


@pytest.mark.asyncio
async def test_across_agents_rows_are_interleaved_by_place_and_a_place_by_cosine(db, monkeypatch):
    a = await _store(AGENT, CORPUS[:3])
    b = await _store(OTHER, CORPUS[3:])
    _stub(monkeypatch, Recalls({
        # a's first row has the lower cosine of the two first rows, and a's second
        # the highest of all: a merge by cosine would put it first.
        AGENT: _answer(_row(f"mem:{a[0]}", 0.30), _row(f"mem:{a[1]}", 0.95), _row(f"mem:{a[2]}", 0.10)),
        # b's second row has no cosine, so at the second place it comes after a's.
        OTHER: _answer(_row(f"mem:{b[0]}", 0.50), _row(f"mem:{b[1]}")),
    }))
    apps, _ = _apps()
    body = (await _ranked(apps["local"])).json()
    assert [r["id"] for r in body["rows"]] == [b[0], a[0], a[1], b[1], a[2]]


@pytest.mark.asyncio
async def test_at_one_place_without_a_cosine_the_newer_comes_first_and_a_row_without_a_time_last(db, monkeypatch):
    third = "agent.third"
    c = await _store(third, CORPUS[2:3])
    a = await _store(AGENT, CORPUS[:1])
    b = await _store(OTHER, CORPUS[1:2])
    _stub(monkeypatch, Recalls({
        # The row without a time has the lowest id, so only its missing time puts it last.
        third: _answer(_row(f"mem:{c[0]}")),
        AGENT: _answer(_row(f"mem:{a[0]}", timestamp="2026-01-01T00:00:00+00:00")),
        OTHER: _answer(_row(f"mem:{b[0]}", timestamp="2026-02-01T00:00:00+00:00")),
    }))
    apps, _ = _apps()
    assert c[0] < a[0] < b[0]
    assert [r["id"] for r in (await _ranked(apps["local"])).json()["rows"]] == [b[0], a[0], c[0]]


@pytest.mark.asyncio
async def test_an_agent_whose_rows_all_fell_below_the_gate_comes_after_every_row_that_passed(db, monkeypatch):
    a = await _store(AGENT, CORPUS[:2])
    b = await _store(OTHER, CORPUS[2:4])
    _stub(monkeypatch, Recalls({
        AGENT: _answer(_row(f"mem:{a[0]}", 0.9), _row(f"mem:{a[1]}", 0.8), gate_fallback=True),
        OTHER: _answer(_row(f"mem:{b[0]}", 0.2), _row(f"mem:{b[1]}", 0.1)),
    }))
    apps, _ = _apps()
    assert [r["id"] for r in (await _ranked(apps["local"])).json()["rows"]] == [b[0], b[1], a[0], a[1]]


@pytest.mark.asyncio
async def test_only_records_of_the_kind_asked_for_take_places(db, monkeypatch):
    a = await _store(AGENT, CORPUS[:2])
    episode = await _episode(AGENT, "the harbor ledger was audited", "harbor ledger audit")
    # One recall does not return, with the id of a memory it does.
    assert await _episode(AGENT, "lunch at the harbor", "lunch harbor") == a[1]
    _stub(monkeypatch, Recalls({
        AGENT: _answer(_row(f"ep:{episode}"), {"content": "a profile has no ref"}, _row(f"mem:{a[1]}"), _row(f"mem:{a[0]}")),
    }))
    apps, _ = _apps()
    memories = (await _ranked(apps["local"])).json()["rows"]
    assert [(r["id"], set(r) == MEMORY_KEYS) for r in memories] == [(a[1], True), (a[0], True)]
    episodes = (await _ranked(apps["local"], kind="episodes")).json()["rows"]
    assert [(r["id"], set(r) == EPISODE_KEYS) for r in episodes] == [(episode, True)]


@pytest.mark.asyncio
async def test_across_agents_a_row_of_another_kind_holds_no_place(db, monkeypatch):
    a = await _store(AGENT, CORPUS[:2])
    b = await _store(OTHER, CORPUS[2:4])
    episode = await _episode(AGENT, "the harbor ledger was audited", "harbor ledger audit")
    _stub(monkeypatch, Recalls({
        # An episode and a profile between a's two memories: a's second memory is
        # still at the second place, beside b's second, not after it.
        AGENT: _answer(_row(f"mem:{a[0]}", 0.9), _row(f"ep:{episode}"), {"content": "a profile has no ref"}, _row(f"mem:{a[1]}", 0.8)),
        OTHER: _answer(_row(f"mem:{b[0]}", 0.85), _row(f"mem:{b[1]}", 0.7)),
    }))
    apps, _ = _apps()
    assert [r["id"] for r in (await _ranked(apps["local"])).json()["rows"]] == [a[0], b[0], a[1], b[1]]


def test_only_a_ref_of_the_kind_asked_for_names_a_record_and_a_record_is_listed_once():
    # "ep:12" is no memory: cut as a memory's ref would be, it would name memory 2.
    answer = _answer(_row("mem:5"), _row("ep:12"), _row("mem:5"), _row("mem:7"))
    assert ranked.merge([answer], "memories", 50) == [5, 7]


def test_a_cosine_of_zero_is_a_cosine_and_ranks_between_the_positive_and_the_negative():
    answers = [_answer(_row("mem:1", -0.2)), _answer(_row("mem:2")), _answer(_row("mem:3", 0.0)), _answer(_row("mem:4", 0.4))]
    assert ranked.merge(answers, "memories", 50) == [4, 3, 1, 2]


def test_a_store_without_the_table_has_no_rows_to_read_by_id():
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        assert store.rows_by_id(conn, "episodes", [1]) == {}


# ---- When the query has no vector

@pytest.mark.asyncio
async def test_without_an_embedding_client_the_search_says_so_and_still_ranks(db, monkeypatch):
    await _store(AGENT)
    monkeypatch.setattr(vector, "_embedding_client", None)
    tool = await _tool_refs(AGENT)
    apps, _ = _apps()
    body = (await _ranked(apps["local"], limit=10)).json()
    assert body["vector"] == "off" and body["rows"]
    assert _refs(body) == _of(tool)


class FailingClient(FakeEmbeddingClient):
    """Embeds the first ``good`` texts it is given, then fails every embedding."""

    def __init__(self, good: int = 0):
        self.good = good

    async def embed(self, texts):
        if self.good <= 0:
            return []
        self.good -= 1
        return await super().embed(texts)


@pytest.mark.asyncio
async def test_when_the_embedding_fails_the_search_says_so_and_returns_recalls_keyword_rows(db, fake_embedding_client, monkeypatch):
    await _store(AGENT)
    monkeypatch.setattr(vector, "_embedding_client", FailingClient())
    tool = await _tool_refs(AGENT)
    apps, _ = _apps()
    body = (await _ranked(apps["local"], limit=10)).json()
    assert body["vector"] == "unavailable"
    assert body["rows"] and _refs(body) == _of(tool)


@pytest.mark.asyncio
async def test_when_one_agents_query_had_no_vector_the_search_says_partial(db, fake_embedding_client, monkeypatch):
    await _store(AGENT)
    await _store(OTHER)
    # The first agent's query is embedded, the second's is not.
    monkeypatch.setattr(vector, "_embedding_client", FailingClient(good=1))
    apps, _ = _apps()
    body = (await _ranked(apps["local"], limit=10)).json()
    assert body["agents"]["searched"] == 2
    assert body["vector"] == "partial"


@pytest.mark.asyncio
async def test_a_remote_vector_answer_counts_as_a_vector(db, fake_embedding_client, monkeypatch):
    await _store(AGENT)

    async def answered(*_a, **_k):
        return []  # the remote service answered: nothing near

    client = FailingClient()
    client._http_url = "http://vectors.invalid/embed"
    monkeypatch.setattr(vector, "_embedding_client", client)
    monkeypatch.setattr(vector, "VECTOR_SEARCH_MODE", "remote")
    monkeypatch.setattr(vector, "_search_vector_remote", answered)
    assert (await server._ranked_recall(AGENT, QUERY, 10))["vector"] == "used"
    # Unanswered, the local embedding fails and there is no vector.
    monkeypatch.setattr(vector, "_search_vector_remote", lambda *_a, **_k: asyncio.sleep(0))
    assert (await server._ranked_recall(AGENT, QUERY, 10))["vector"] == "unavailable"


# ---- The request

@pytest.mark.asyncio
async def test_the_limit_is_kept_between_1_and_100(db, monkeypatch):
    await _store(AGENT, CORPUS[:1])
    recalls = _stub(monkeypatch, Recalls())
    apps, _ = _apps()
    for given, used in ((None, 50), (0, 1), (-3, 1), (7, 7), (100, 100), (1000, 100)):
        params = {} if given is None else {"limit": given}
        assert (await _ranked(apps["local"], **params)).status_code == 200
        assert recalls.asked[-1][2] == used, given


@pytest.mark.asyncio
@pytest.mark.parametrize("where", WHERE)
async def test_what_this_sort_does_not_take_is_refused(db, monkeypatch, where):
    await _store(AGENT, CORPUS[:1])
    recalls = _stub(monkeypatch, Recalls())
    apps, _ = _apps()
    for params in ({"offset": 5}, {"offset": -1}, {"offset": "x"}, {"case": 1}, {"kind": "entities"},
                   {"limit": "many"}, {"q": "x" * 501}):
        response = await _ranked(apps[where], **params)
        assert response.status_code == 400 and response.json()["ok"] is False, params
    # The same request with its 1 percent-encoded, as a client may send it.
    encoded = await _get(apps[where], "/api/v1/search?sort=relevance&q=harbor&case=%31")
    assert encoded.status_code == 400 and encoded.json()["ok"] is False
    assert recalls.asked == []
    for params in ({"offset": 0}, {"case": 0}, {"q": "x" * 500}):
        assert (await _ranked(apps[where], **params)).status_code == 200, params


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["memories", "episodes"])
async def test_only_the_search_route_takes_this_sort(db, monkeypatch, route):
    await _store(AGENT, CORPUS[:1])
    await _episode(AGENT, "the harbor ledger was audited", "harbor ledger audit")
    recalls = _stub(monkeypatch, Recalls())
    apps, _ = _apps()
    # The list answers as it does without the sort, and no recall runs.
    plain = await _get(apps["local"], f"/api/v1/{route}", params={"q": QUERY})
    asked = await _get(apps["local"], f"/api/v1/{route}", params={"sort": "relevance", "q": QUERY})
    assert asked.status_code == plain.status_code == 200
    assert asked.json()["rows"] and asked.json() == plain.json()
    # So does a route that is no list.
    tree = await _get(apps["local"], "/api/v1/tree", params={"sort": "relevance", "q": QUERY})
    assert tree.status_code == 200 and tree.json() and tree.json() == (await _get(apps["local"], "/api/v1/tree")).json()
    assert recalls.asked == []


@pytest.mark.asyncio
async def test_the_other_sorts_of_a_search_run_no_recall(db, monkeypatch):
    await _store(AGENT, CORPUS[:1])
    recalls = _stub(monkeypatch, Recalls())
    apps, _ = _apps()
    # A sort there is, then unknown ones that sort before and after "relevance".
    for sort, status in (("new", 200), ("rel", 400), ("relevance2", 400), ("title", 400)):
        assert (await _ranked(apps["local"], sort=sort)).status_code == status, sort
    assert recalls.asked == []


@pytest.mark.asyncio
async def test_an_empty_query_runs_no_recall(db, monkeypatch):
    await _store(AGENT, CORPUS[:1])
    recalls = _stub(monkeypatch, Recalls())
    apps, _ = _apps()
    for q in ("", "   "):
        response = await _ranked(apps["local"], q=q)
        assert response.status_code == 200
        assert response.json() == {"total": 0, "rows": [], "vector": None, "agents": {"searched": 0, "readable": 1}}
    assert recalls.asked == []


@pytest.mark.asyncio
async def test_a_query_recall_refuses_is_a_bad_request(db, monkeypatch):
    await _store(AGENT, CORPUS[:1])
    _stub(monkeypatch, Recalls({AGENT: {"ok": False, "error": "the query cannot be read", "messages": []}}))
    apps, _ = _apps()
    response = await _ranked(apps["local"])
    assert response.status_code == 400 and response.json()["error"] == "the query cannot be read"


@pytest.mark.asyncio
async def test_a_failed_search_tells_only_the_owner_why(db, monkeypatch, tmp_path):
    await _store(AGENT, CORPUS[:1])

    async def broken(*_a):
        raise RuntimeError("cannot read /srv/secret/store.db")

    monkeypatch.setattr(server, "_ranked_recall", broken)
    apps, _ = _apps()
    remote_answer = await _ranked(apps["remote"])
    assert remote_answer.status_code == 500 and "/srv/secret" not in remote_answer.text
    local_answer = await _ranked(apps["local"])
    assert local_answer.status_code == 500 and "/srv/secret" in local_answer.text
    missing = str(tmp_path / "gone" / "store.db")
    monkeypatch.setattr(config, "DB_PATH", missing)
    apps, _ = _apps()
    remote_answer = await _ranked(apps["remote"])
    assert remote_answer.status_code == 409 and missing not in remote_answer.text
    local_answer = await _ranked(apps["local"])
    assert local_answer.status_code == 409 and missing in local_answer.text


@pytest.mark.asyncio
async def test_a_database_error_tells_only_the_owner_what_it_was(db, monkeypatch):
    await _store(AGENT, CORPUS[:1])

    async def broken(*_a):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(server, "_ranked_recall", broken)
    apps, _ = _apps()
    for where, said in (
        ("local", "The database could not be read: disk I/O error"),
        ("remote", "The database could not be read."),
    ):
        response = await _ranked(apps[where])
        assert (response.status_code, response.json()) == (500, {"ok": False, "error": said}), where


def test_whether_the_caller_may_be_told_more_is_given_by_name():
    """The last argument decides who is told where the store is, so it cannot be
    passed by position, where a value meant for another would be read as it."""
    with pytest.raises(TypeError):
        ranked.answer("store.db", {}, Scope(None), Recalls(), ranked.Turns(), True)


@pytest.mark.asyncio
async def test_without_recall_this_sort_is_refused_never_answered_in_another_order(db, fake_embedding_client):
    await _store(AGENT)
    # An app a server built without handing it recall, as a build before this sort
    # was: refused as an unknown sort.
    app = api.make_app(database.DB_PATH, api.caller_viewer)
    response = await _get(app, "/api/v1/search", params={"q": QUERY, "sort": "relevance"})
    assert response.status_code == 400 and "rows" not in response.json()
    # The dashboard's own search does not take it either.
    code, out = web.answer(database.DB_PATH, "/api/search", {"q": QUERY, "sort": "relevance"}, "store.db")
    assert code == 400 and "rows" not in out


# ---- Load: one search at a time, the newest of each caller's

def _turns(monkeypatch) -> list:
    made = []

    class Seen(ranked.Turns):
        def __init__(self):
            super().__init__()
            made.append(self)

    monkeypatch.setattr(ranked, "Turns", Seen)
    return made


async def _until(check, seconds: float = 10.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("not reached in time")


@pytest.mark.asyncio
async def test_a_newer_search_from_the_same_caller_replaces_the_older_ones(db, monkeypatch):
    await _store(AGENT, CORPUS[:1])
    await _store(OTHER, CORPUS[1:2])
    turns = _turns(monkeypatch)
    recalls = _stub(monkeypatch, Recalls(hold="first"))
    apps, _ = _apps()
    app, local_turns = apps["local"], turns[0]  # the local service's app is built first
    first = asyncio.create_task(_ranked(app, q="first"))
    await asyncio.wait_for(recalls.held.wait(), 10)
    second = asyncio.create_task(_ranked(app, q="second"))
    await _until(lambda: len(local_turns._waiting) == 1)
    third = asyncio.create_task(_ranked(app, q="third"))
    # The waiting one is answered at once, while the first still holds the turn.
    replaced = await asyncio.wait_for(second, 10)
    assert replaced.status_code == 409 and replaced.json()["error"] == ranked.REPLACED
    assert not first.done()
    recalls.release.set()
    # The running one starts no further agent's recall.
    older = await asyncio.wait_for(first, 10)
    assert older.status_code == 409
    newest = await asyncio.wait_for(third, 10)
    assert newest.status_code == 200 and newest.json()["agents"]["searched"] == 2
    assert [(q, a) for a, q, _n in recalls.asked] == [("first", OTHER), ("third", OTHER), ("third", AGENT)]


@pytest.mark.asyncio
async def test_one_search_runs_at_a_time_and_another_callers_waits_its_turn(db, monkeypatch):
    # Two agents, so the first search, once its first recall returns, asks whether
    # it was replaced before it runs the second.
    await _store(AGENT, CORPUS[:1])
    await _store(OTHER, CORPUS[1:2])
    _clients(v={"*": acl.PERM_READ}, w={"*": acl.PERM_READ})
    recalls = _stub(monkeypatch, Recalls(hold="first"))
    apps, _ = _apps()
    app = apps["remote"]
    first = asyncio.create_task(_ranked(app, token="tok-v", q="first"))
    await asyncio.wait_for(recalls.held.wait(), 10)
    # Two clients with the same grants are two callers: neither replaces the other.
    other = asyncio.create_task(_ranked(app, token="tok-w", q="other"))
    await asyncio.sleep(0.05)
    assert not other.done()
    recalls.release.set()
    done = await asyncio.wait_for(first, 10)
    assert done.status_code == 200 and done.json()["agents"]["searched"] == 2
    assert (await asyncio.wait_for(other, 10)).status_code == 200
    assert recalls.most_at_once == 1


class Provider:
    """A token verifier standing in for an identity provider's: each token it
    knows is one person, signed in with the client ``desktop``."""

    def __init__(self, people: dict[str, tuple[str, str]]):
        self.people = people  # token -> (issuer, subject)

    async def verify_token(self, token: str):
        if token not in self.people:
            return None
        issuer, subject = self.people[token]
        return types.SimpleNamespace(client_id="desktop", subject=subject, claims={"iss": issuer})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second, replaces",
    [
        (("https://idp.example", "bob"), False),
        # A subject is one person only at its issuer.
        (("https://other-idp.example", "alice"), False),
        (("https://idp.example", "alice"), True),
    ],
)
async def test_people_signed_in_with_one_client_are_each_their_own_caller(db, monkeypatch, second, replaces):
    await _store(AGENT, CORPUS[:1])
    await _store(OTHER, CORPUS[1:2])
    # A client row that is not per subject, such as the one the remote dashboard's
    # sign-in reads with: everyone signed in with it reads what it reads.
    acl.activate(acl.AclConfig(grants_by_client={"desktop": {"*": acl.PERM_READ}}, token_entries=()))
    provider = Provider({"jwt-first": ("https://idp.example", "alice"), "jwt-second": second})
    monkeypatch.setattr(server, "_oauth_verifier", lambda *_a: provider)
    turns = _turns(monkeypatch)
    recalls = _stub(monkeypatch, Recalls(hold="first"))
    apps, _ = _apps()
    app, remote_turns = apps["remote"], turns[1]
    first = asyncio.create_task(_ranked(app, token="jwt-first", q="first"))
    await asyncio.wait_for(recalls.held.wait(), 10)
    other = asyncio.create_task(_ranked(app, token="jwt-second", q="other"))
    await _until(lambda: len(remote_turns._waiting) == 1)
    recalls.release.set()
    done = await asyncio.wait_for(first, 10)
    assert (await asyncio.wait_for(other, 10)).status_code == 200
    if replaces:
        # The same person's newer search replaces the one running.
        assert done.status_code == 409 and done.json()["error"] == ranked.REPLACED
    else:
        assert done.status_code == 200 and done.json()["agents"]["searched"] == 2


@pytest.mark.asyncio
async def test_turns_go_in_the_order_the_requests_came(db, monkeypatch):
    # A caller that keeps typing does not take the turn of another caller who asked
    # before its newest request came.
    await _store(AGENT, CORPUS[:1])
    await _store(OTHER, CORPUS[1:2])
    _clients(x={"*": acl.PERM_READ}, y={"*": acl.PERM_READ})
    turns = _turns(monkeypatch)
    recalls = _stub(monkeypatch, Recalls(hold="x1"))
    apps, _ = _apps()
    app, remote_turns = apps["remote"], turns[1]
    x1 = asyncio.create_task(_ranked(app, token="tok-x", q="x1"))
    await asyncio.wait_for(recalls.held.wait(), 10)
    y = asyncio.create_task(_ranked(app, token="tok-y", q="y"))
    await _until(lambda: len(remote_turns._waiting) == 1)
    x2 = asyncio.create_task(_ranked(app, token="tok-x", q="x2"))
    await _until(lambda: len(remote_turns._waiting) == 2)
    recalls.release.set()
    assert (await asyncio.wait_for(x1, 10)).status_code == 409
    assert (await asyncio.wait_for(y, 10)).status_code == 200
    assert (await asyncio.wait_for(x2, 10)).status_code == 200
    assert [q for _a, q, _n in recalls.asked] == ["x1", "y", "y", "x2", "x2"]


@pytest.mark.asyncio
async def test_a_search_that_finds_no_turn_in_time_is_refused(db, monkeypatch):
    await _store(AGENT, CORPUS[:1])
    _clients(v={"*": acl.PERM_READ}, w={"*": acl.PERM_READ})
    monkeypatch.setattr(web, "HEAVY_WAIT_SECONDS", 0.05)
    recalls = _stub(monkeypatch, Recalls(hold="first"))
    apps, _ = _apps()
    app = apps["remote"]
    first = asyncio.create_task(_ranked(app, token="tok-v", q="first"))
    await asyncio.wait_for(recalls.held.wait(), 10)
    busy = await _ranked(app, token="tok-w", q="other")
    assert busy.status_code == 429 and busy.json()["error"] == ranked.BUSY
    recalls.release.set()
    assert (await asyncio.wait_for(first, 10)).status_code == 200
    # Once it has finished, the next one runs. Another caller asks first: the refused
    # request holds no place in the order, and its caller's next one would hide it if it did.
    assert (await _ranked(app, token="tok-v", q="third")).status_code == 200
    assert (await _ranked(app, token="tok-w", q="other")).status_code == 200
    assert [q for _a, q, _n in recalls.asked] == ["first", "third", "other"]


@pytest.mark.asyncio
async def test_no_agents_recall_starts_once_the_time_budget_has_passed(db, monkeypatch):
    await _store(AGENT, CORPUS[:2])
    await _store(OTHER, CORPUS[2:3])
    monkeypatch.setattr(ranked, "BUDGET_SECONDS", 0)
    recalls = _stub(monkeypatch, Recalls())
    apps, _ = _apps()
    body = (await _ranked(apps["local"])).json()
    # The agent with the most records first, and only it.
    assert [a for a, _q, _n in recalls.asked] == [AGENT]
    assert body["agents"] == {"searched": 1, "readable": 2}


class Clock(asyncio.SelectorEventLoop):
    """An event loop whose time moves only when a test sets ``now``, so that a test
    can stand exactly at the end of a wait."""

    now = 10.0

    def time(self) -> float:
        return self.now


def _on_a_clock(scenario: Callable[[], Awaitable]):
    with asyncio.Runner(loop_factory=Clock) as runner:
        return runner.run(scenario())


def test_the_time_budget_is_15_seconds_from_the_first_recall_and_ends_with_the_15th(db, monkeypatch):
    third = "agent.third"
    monkeypatch.setattr(store, "agents_with_records", lambda _conn, _kind: [AGENT, OTHER, third])
    asked: list[str] = []
    seconds = {AGENT: 14.5, OTHER: 0.5, third: 0.0}

    async def recall(agent_id: str, _query: str, _limit: int) -> dict:
        asked.append(agent_id)
        asyncio.get_running_loop().now += seconds[agent_id]
        return _answer()

    async def search():
        return await ranked.answer(
            database.DB_PATH, {"q": QUERY}, Scope(None), recall=recall, turns=ranked.Turns(), detail=True
        )

    status, body = _on_a_clock(search)
    # At 14.5 seconds the second starts; at 15 the third does not.
    assert status == 200 and asked == [AGENT, OTHER]
    assert body["agents"] == {"searched": 2, "readable": 3}


@pytest.mark.asyncio
async def test_the_answer_holds_as_many_rows_as_one_recall_returns(db, monkeypatch):
    a = await _store(AGENT, CORPUS[:3])
    b = await _store(OTHER, CORPUS[3:6])
    answers = {AGENT: _answer(*(_row(f"mem:{i}") for i in a[:2])), OTHER: _answer(*(_row(f"mem:{i}") for i in b[:2]))}
    _stub(monkeypatch, Recalls(answers))
    apps, _ = _apps()
    # Two rows of each agent at limit 2: cut at 2.
    assert [r["id"] for r in (await _ranked(apps["local"], limit=2)).json()["rows"]] == [a[0], b[0]]
    # One agent's recall held a place beside its window: as many as that answer holds.
    answers[AGENT] = _answer(*(_row(f"mem:{i}") for i in a))
    assert [r["id"] for r in (await _ranked(apps["local"], limit=2)).json()["rows"]] == [a[0], b[0], a[1]]


def test_the_agents_vector_states_make_one():
    assert ranked._vector([]) is None
    assert ranked._vector(["used", "used"]) == "used"
    assert ranked._vector(["used", "unavailable"]) == "partial"
    assert ranked._vector(["off", "off"]) == "off"
    assert ranked._vector(["unavailable"]) == "unavailable"
    # A client set or taken away between two agents' recalls: none of them had a vector.
    assert ranked._vector(["off", "unavailable"]) == "unavailable"


async def _turn_freed(turns: ranked.Turns, then: Callable[[], object]) -> asyncio.Task:
    """A request of caller x that holds the turn until it is let go and, the moment
    it has let the turn go, does ``then`` before any waiting request has run."""
    release = asyncio.Event()

    async def holding(_current):
        await release.wait()
        return 200, {}

    async def run_then():
        answered = await turns.run("x", holding, 10)
        then()
        return answered

    task = asyncio.create_task(run_then())
    await _until(lambda: turns._busy)
    task.release = release
    return task


async def _answered(_current):
    return 200, {"ran": True}


@pytest.mark.asyncio
async def test_a_request_given_up_on_as_its_turn_came_hands_the_turn_on():
    turns = ranked.Turns()
    waiting: dict[str, asyncio.Task] = {}
    x = await _turn_freed(turns, lambda: waiting["y"].cancel())
    waiting["y"] = asyncio.create_task(turns.run("y", _answered, 30))
    await _until(lambda: len(turns._waiting) == 1)
    # z's arrival wakes y, which waits again behind z: when the turn is freed z
    # looks first, and y, whose turn it is, is given up on before it looks.
    waiting["z"] = asyncio.create_task(turns.run("z", _answered, 30))
    await _until(lambda: len(turns._waiting) == 2)
    x.release.set()
    assert await asyncio.wait_for(x, 10) == (200, {})
    with contextlib.suppress(asyncio.CancelledError):
        await waiting["y"]
    assert waiting["y"].cancelled()
    # z takes the turn now, not when its 30 seconds are up.
    assert await asyncio.wait_for(waiting["z"], 5) == (200, {"ran": True})
    assert turns._newest == {} and not turns._busy


@pytest.mark.asyncio
async def test_a_request_that_came_later_does_not_take_a_free_turn_at_its_deadline():
    turns = ranked.Turns()
    late: list[tuple] = []

    def arrives_with_no_time_to_wait():
        # Run up to its answer at once, before y (which came earlier and was just
        # woken) has taken the free turn.
        request = turns.run("z", _answered, 0)
        try:
            request.send(None)
        except StopIteration as answered:
            late.append(answered.value)
        else:
            raise AssertionError("a request with no time to wait waited")

    x = await _turn_freed(turns, arrives_with_no_time_to_wait)
    y = asyncio.create_task(turns.run("y", _answered, 10))
    await _until(lambda: len(turns._waiting) == 1)
    x.release.set()
    await asyncio.wait_for(x, 10)
    assert late == [(429, {"ok": False, "error": ranked.BUSY})]
    assert await asyncio.wait_for(y, 10) == (200, {"ran": True})


def test_a_request_waits_for_the_turn_until_its_time_is_up_and_no_longer():
    async def settled():
        for _ in range(20):
            await asyncio.sleep(0)

    async def scenario():
        clock, turns, release = asyncio.get_running_loop(), ranked.Turns(), asyncio.Event()

        async def holding(_current):
            await release.wait()
            return 200, {}

        first = asyncio.create_task(turns.run("x", holding, 15))
        waiting = asyncio.create_task(turns.run("y", _answered, 15))
        await settled()
        clock.now += 14.5
        await settled()
        assert not waiting.done()
        clock.now += 0.5
        await settled()
        assert waiting.done(), "still waiting once its 15 seconds were up"
        assert waiting.result() == (429, {"ok": False, "error": ranked.BUSY})
        release.set()
        assert await first == (200, {})

    _on_a_clock(scenario)


@pytest.mark.asyncio
async def test_a_replaced_search_stays_replaced_when_the_newer_one_is_refused():
    turns = ranked.Turns()
    held, release = asyncio.Event(), asyncio.Event()

    async def older(current):
        held.set()
        await release.wait()
        return 200, {"current": current()}

    running = asyncio.create_task(turns.run("x", older, 10))
    await asyncio.wait_for(held.wait(), 10)
    assert (await turns.run("x", _answered, 0))[0] == 429
    release.set()
    assert await asyncio.wait_for(running, 10) == (200, {"current": False})


@pytest.mark.asyncio
async def test_a_search_given_up_on_while_it_waits_leaves_nothing_behind(db, monkeypatch):
    await _store(AGENT, CORPUS[:1])
    turns = _turns(monkeypatch)
    recalls = _stub(monkeypatch, Recalls(hold="first"))
    apps, _ = _apps()
    app, local_turns = apps["local"], turns[0]
    first = asyncio.create_task(_ranked(app, q="first"))
    await asyncio.wait_for(recalls.held.wait(), 10)
    waiting = asyncio.create_task(_ranked(app, q="second"))
    await _until(lambda: len(local_turns._waiting) == 1)
    waiting.cancel()  # the caller went away and the server cancelled its request
    with contextlib.suppress(asyncio.CancelledError):
        await waiting
    recalls.release.set()
    await asyncio.wait_for(first, 10)
    # The caller's newest request is gone, so nothing is kept for it.
    assert local_turns._newest == {} and not local_turns._busy
