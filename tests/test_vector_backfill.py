"""The background fill of missing record vectors (cpersona/vector_backfill.py).

Under test is the sweep around the write: that one run is bounded by its four
caps and queues exactly one continuation, that the continuation starts after the
last record it finished and never sends a record twice, that the write leaves a
record alone when it changed, was filled or was deleted while its vector was being
computed, that the sweep gives way to recalls and to a repair, that it waits for an
absent backend instead of failing its queue task, and that each path that leaves a
record without a vector gets it filled (docs/architecture.md, "Background task
queue").

The queue is a real ``MemoryTaskQueue`` that is never started. A run is called the
way the drain calls it -- its row stays on the queue while it runs and is deleted
after -- or the queue is drained by hand.
"""

import asyncio
import dataclasses
import importlib.util
import json
import math
import os
import sys
import tempfile
import time

import httpx
import pytest

from cpersona import (
    admin_handlers,
    blocks,
    checks,
    config,
    database,
    health,
    maintenance_handlers,
    memory_handlers,
    nodes,
    session,
    tasks,
    vector,
    vector_backfill,
)
from cpersona._vendored_mcp_common.embedding_client import EmbeddingClient, EmbedOutcome
from tests.conftest import FakeEmbeddingClient, fake_embed_one

AGENT = "agent.vectors"
SOURCE = "agent.vectors.source"
#: What the sweep asks after a failed request, before it sends another record.
QUESTION = list(vector_backfill._PROBE)
#: The limits the module ships with, some of which `_quick` replaces.
SHIPPED = {
    name: getattr(vector_backfill, name)
    for name in (
        "RECORD_CAP", "CHAR_CAP", "REQUEST_CAP", "SECONDS", "PAGE", "EMBED_BATCH", "CHUNK_CHARS",
        "QUIET_SECS", "YIELD_SECS", "RECALL_WAIT_SECS", "MAX_ATTEMPTS", "BACKOFF_SECS",
    )
}


class _Client(FakeEmbeddingClient):
    """The deterministic client, with a record of the requests the sweep sends.

    ``down`` fails every request; a text in ``fail_once`` fails the request that
    carries it, once. A request ``takes_down`` is true for fails and leaves the
    backend ``down``, and is counted in ``outages``; one ``holds_up`` is true for
    fails together with the request after it. A request carrying a text in ``gated``
    waits for ``gate`` and says it arrived through ``reached``.

    ``unasked`` takes every record the sweep sent although its last request had failed
    and the backend had answered nothing since; :class:`_Store` finds it empty in every
    test. The lock tells the sweep's requests from those of a store or a recall.
    """

    def __init__(self):
        self.requests: list[list[str]] = []
        self.times: list[float] = []
        self.recalls_in_flight: list[int] = []
        self.down = False
        self.fail_once: set[str] = set()
        self.always_fail: set[str] = set()
        self.takes_down = self.holds_up = lambda _texts: False
        self.outages = 0
        self.held_up = False
        self.gated: set[str] = set()
        self.gate = asyncio.Event()
        self.reached = asyncio.Event()
        self.delay = 0.0
        self.unanswered = False
        self.unasked: list[list[str]] = []

    async def embed(self, texts):
        texts = list(texts)
        if self.down or self.always_fail.intersection(texts) or self.fail_once.intersection(texts):
            self.fail_once.difference_update(texts)
            return None
        if self.takes_down(texts):
            self.down = True
            self.outages += 1
            return None
        behind, self.held_up = self.held_up, not self.held_up and self.holds_up(texts)
        if behind or self.held_up:
            return None
        return [fake_embed_one(t) for t in texts]

    async def embed_with_outcome(self, texts):
        texts = list(texts)
        self.requests.append(texts)
        self.times.append(time.monotonic())
        self.recalls_in_flight.append(vector._active_recalls)
        from_sweep = vector_backfill.reembed_lock.locked() and not vector_backfill._repairs
        if from_sweep and self.unanswered and texts != QUESTION:
            self.unasked.append(texts)
        self.reached.set()
        if self.gated.intersection(texts):
            await self.gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        result = await self.embed(texts)
        if from_sweep:
            self.unanswered = not result
        elif result and vector._active_recalls:
            self.unanswered = False
        return result, EmbedOutcome(
            attempted=True, ok=bool(result), error=None if result else "the test backend is down"
        )

    def sent(self, texts) -> list[str]:
        """Every text of ``texts`` the requests carried, as many times as they carried it."""
        wanted = set(texts)
        return [t for request in self.requests for t in request if t in wanted]


class _Store:
    """A store with a queue nobody drains; ``queued_by`` names what queued each new sweep."""

    async def __aenter__(self):
        session.reset_pauses_for_tests()
        self._dir = tempfile.mkdtemp()
        self._saved = (database._db, database.DB_PATH, tasks._task_queue)
        database._db = None
        database.DB_PATH = os.path.join(self._dir, "vector_backfill.db")
        self.queue = tasks.MemoryTaskQueue()
        self.queue._running = True
        tasks._task_queue = self.queue
        self.queued_by: list[str] = []
        self._queue_a_sweep = vector_backfill.queue_vector_backfill
        vector_backfill.queue_vector_backfill = self._queue_and_note
        await database.get_db()
        return self

    async def _queue_and_note(self, trigger):
        queued = await self._queue_a_sweep(trigger)
        if queued:
            self.queued_by.append(trigger)
        return queued

    async def __aexit__(self, failure, *_rest):
        vector_backfill.queue_vector_backfill = self._queue_a_sweep
        vector_backfill.stop()
        await asyncio.sleep(0)
        await database.close_db()
        database._db, database.DB_PATH, tasks._task_queue = self._saved
        session.reset_pauses_for_tests()
        if failure is None:
            assert getattr(vector._embedding_client, "unasked", []) == [], "a record was sent behind a failure"

    async def drain(self):
        await asyncio.wait_for(self.queue._drain(admin_handlers, memory_handlers, nodes), 10)

    async def rows(self, task_type=vector_backfill.TASK_TYPE):
        db = await database.get_db()
        return await db.execute_fetchall(
            "SELECT id, agent_id, payload, created_at FROM pending_memory_tasks WHERE task_type = ? ORDER BY id",
            (task_type,),
        )

    async def sweeps(self) -> list[dict]:
        return [json.loads(row[2]) for row in await self.rows()]

    async def run_next(self) -> str:
        """One run, as the drain makes it: the row is there while it runs, deleted after."""
        task_id, _agent, payload, _created = (await self.rows())[0]
        outcome = await vector_backfill.backfill(json.loads(payload))
        await self.queue._delete_task(task_id)
        return outcome


async def _vector(table: str, row_id: int):
    db = await database.get_db()
    rows = await db.execute_fetchall(f"SELECT embedding FROM {table} WHERE id = ?", (row_id,))
    return rows[0][0] if rows else None


async def _exists(table: str, row_id: int) -> bool:
    db = await database.get_db()
    return bool(await db.execute_fetchall(f"SELECT 1 FROM {table} WHERE id = ?", (row_id,)))


async def _seed(kind: str, texts, agent: str = AGENT) -> list[int]:
    """Records stored while no embedding client was installed, so without a vector."""
    assert vector._embedding_client is None, "seed before installing the client"
    ids = []
    for text in texts:
        if kind == "mem":
            ids.append((await memory_handlers.do_store(agent, {"content": text}))["id"])
        else:
            ids.append((await memory_handlers.do_archive_episode(agent, [], summary=text))["episode_id"])
    assert len(set(ids)) == len(texts), "a seed record was deduplicated"
    for row_id in ids:
        assert await _vector("memories" if kind == "mem" else "episodes", row_id) is None
    return ids


def _install(monkeypatch) -> _Client:
    client = _Client()
    monkeypatch.setattr(vector, "_embedding_client", client)
    return client


async def _settle():
    """Let a resume the sweep scheduled for itself run to its end: its queue row is a
    write, which a fixed number of turns of the loop may not see finished. A second
    at most, so a resume that is a long back-off is left waiting."""
    task = vector_backfill._resume_task
    if task is not None:
        await asyncio.wait({task}, timeout=1)
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    """No pauses between requests and no back-off a test did not ask for, and no
    block builds on the queue beside the sweep."""
    monkeypatch.setattr(vector_backfill, "QUIET_SECS", 0.0)
    monkeypatch.setattr(vector_backfill, "YIELD_SECS", 0.0)
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (3600.0,))
    monkeypatch.setattr(config, "BLOCK_BUILD_ENABLED", False)
    monkeypatch.setattr(vector, "_embedding_client", None)


def _texts(n: int, stem: str = "record number") -> list[str]:
    return [f"{stem} {i:03d}" for i in range(n)]


# --------------------------------------------------------------------------------------
# one run: its bounds, its cursor, its chunks
# --------------------------------------------------------------------------------------


def test_the_limits_are_the_ones_the_sweep_is_meant_to_ship_with():
    """Each is a cost somebody pays: the background work that waits for a run, a recall
    behind a request, a backend asked too often. No setting moves them, so this does."""
    assert SHIPPED == {
        "RECORD_CAP": 500, "CHAR_CAP": 500_000, "REQUEST_CAP": 125, "SECONDS": 60.0, "PAGE": 500,
        "EMBED_BATCH": 4, "CHUNK_CHARS": 8_000,
        "QUIET_SECS": 0.2, "YIELD_SECS": 0.02, "RECALL_WAIT_SECS": 5.0,
        "MAX_ATTEMPTS": 3, "BACKOFF_SECS": (30.0, 60.0, 120.0, 300.0),
    }


@pytest.mark.asyncio
async def test_a_run_stops_at_the_record_cap_exactly_and_its_continuation_sends_nothing_twice(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 10)
    async with _Store() as store:
        texts = _texts(13)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        assert await vector_backfill.queue_vector_backfill("startup") is True

        outcome = await store.run_next()
        assert outcome.startswith(f"stopped at the record cap after mem:{ids[9]}; ")
        assert [len(r) for r in client.requests] == [4, 4, 2]
        assert [(p["kind"], p["after_id"]) for p in await store.sweeps()] == [("mem", ids[9])]
        assert vector_backfill.progress.done_written == 10

        await store.run_next()
        assert sorted(client.sent(texts)) == sorted(texts), "a record was sent twice or never"
        assert await store.sweeps() == []
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_the_last_request_of_a_run_carries_what_the_record_cap_leaves(monkeypatch):
    monkeypatch.setattr(vector_backfill, "EMBED_BATCH", 3)
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 5)
    async with _Store() as store:
        ids = await _seed("mem", _texts(9))
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        assert [len(r) for r in client.requests] == [3, 2]
        assert [(p["kind"], p["after_id"]) for p in await store.sweeps()] == [("mem", ids[4])]


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [30, 25])
async def test_a_run_stops_once_the_characters_reach_the_cap(monkeypatch, cap):
    monkeypatch.setattr(vector_backfill, "EMBED_BATCH", 1)
    monkeypatch.setattr(vector_backfill, "CHAR_CAP", cap)
    async with _Store() as store:
        texts = _texts(5, "record")  # ten characters each
        assert {len(t) for t in texts} == {10}
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        assert len(client.requests) == 3, f"30 characters reach a cap of {cap}"
        assert [(p["kind"], p["after_id"]) for p in await store.sweeps()] == [("mem", ids[2])]


@pytest.mark.asyncio
async def test_a_run_stops_at_the_request_cap(monkeypatch):
    monkeypatch.setattr(vector_backfill, "REQUEST_CAP", 2)
    async with _Store() as store:
        ids = await _seed("mem", _texts(13))
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        assert [len(r) for r in client.requests] == [4, 4]
        assert [(p["kind"], p["after_id"]) for p in await store.sweeps()] == [("mem", ids[7])]


@pytest.mark.asyncio
async def test_a_run_past_its_clock_still_sends_the_chunk_in_front_of_it(monkeypatch):
    """A run that sent nothing sends the first chunk whatever the bounds say: otherwise a
    slow backend or a long record would stop every run at the same place."""
    monkeypatch.setattr(vector_backfill, "SECONDS", 0.0)
    async with _Store() as store:
        ids = await _seed("mem", _texts(9))
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        assert [len(r) for r in client.requests] == [4]
        assert [(p["kind"], p["after_id"]) for p in await store.sweeps()] == [("mem", ids[3])]


class _Clock:
    """The clock the module reads; only a test moves it."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(vector_backfill, "time", self)
        monkeypatch.setattr(vector, "_last_recall_ended", 0.0)

    def monotonic(self):
        return self.now


@pytest.mark.parametrize(
    "bound, over, reached",
    [
        ("RECORD_CAP", 0, "the record cap"),
        ("RECORD_CAP", 1, "the record cap"),
        ("CHAR_CAP", 0, "the character cap"),
        ("CHAR_CAP", 1, "the character cap"),
        ("REQUEST_CAP", 0, "the embedding-request cap"),
        ("REQUEST_CAP", 1, "the embedding-request cap"),
        ("SECONDS", 0, "the time limit"),
        ("SECONDS", 1, "the time limit"),
    ],
)
def test_a_bound_is_reached_at_its_value_and_not_before(monkeypatch, bound, over, reached):
    clock = _Clock(monkeypatch)

    def ask(value):
        spent = {"RECORD_CAP": 0, "CHAR_CAP": 0, "REQUEST_CAP": 0, bound: value}
        clock.now = 1000.0 + spent.pop("SECONDS", 0)
        return vector_backfill._bound_reached(*spent.values(), 1000.0 + vector_backfill.SECONDS)

    value = getattr(vector_backfill, bound)
    assert ask(value + over) == reached
    assert ask(value - 1) is None


@pytest.mark.asyncio
async def test_a_run_goes_on_until_its_clock_is_used_up(monkeypatch):
    clock = _Clock(monkeypatch)
    async with _Store() as store:
        ids = await _seed("mem", _texts(20))
        client = _install(monkeypatch)
        embed = client.embed

        async def slow(request):
            clock.now += vector_backfill.SECONDS * 0.4
            return await embed(request)

        monkeypatch.setattr(client, "embed", slow)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        assert [len(request) for request in client.requests] == [4, 4, 4]
        assert [(p["kind"], p["after_id"]) for p in await store.sweeps()] == [("mem", ids[11])]


@pytest.mark.asyncio
async def test_the_question_counts_towards_the_requests_of_a_run(monkeypatch):
    monkeypatch.setattr(vector_backfill, "REQUEST_CAP", 2)
    async with _Store() as store:
        texts = _texts(12)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.fail_once.add(texts[4])
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        assert client.requests == [texts[:4], texts[4:8], QUESTION]
        assert [(p["kind"], p["after_id"]) for p in await store.sweeps()] == [("mem", ids[3])]


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [0.0, -1.0])
async def test_a_run_past_its_clock_stops_among_records_without_text_too(monkeypatch, seconds):
    """It sends nothing for them, so no bound stops it in front of a request."""
    _Clock(monkeypatch)
    monkeypatch.setattr(vector_backfill, "SECONDS", seconds)
    monkeypatch.setattr(vector_backfill, "PAGE", 2)
    async with _Store() as store:
        ids = await _seed("mem", _texts(5))
        async with database.transaction() as db:
            # A store holds one record without text to a channel.
            await db.execute("UPDATE memories SET content = '', channel = id")
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        assert "the time limit" in await store.run_next()
        assert client.requests == []
        assert await store.sweeps() == [
            {"kind": "mem", "after_id": ids[1], "scope": "null", "done_written": 0, "failed": 2}
        ]


@pytest.mark.asyncio
async def test_a_run_reports_what_it_did_itself_and_not_what_the_sweep_did_before_it(monkeypatch):
    async with _Store() as store:
        ids = await _seed("mem", _texts(6))
        async with database.transaction() as db:
            await db.execute("UPDATE memories SET content = '', channel = id WHERE id > ?", (ids[2],))
        _install(monkeypatch)
        await vector_backfill._enqueue(
            {"kind": "mem", "after_id": 0, "scope": "null", "done_written": 3, "failed": 3}
        )
        outcome = await store.run_next()
        assert "filled 3 of 3 records in 1 embedding requests, 3 passed over" in outcome
        state = (await vector_backfill.state())["backfill"]
        assert (state["done"], state["failed"]) == (6, 6)


@pytest.mark.asyncio
async def test_a_request_holds_a_few_texts_and_a_bounded_number_of_characters(monkeypatch):
    monkeypatch.setattr(vector_backfill, "CHUNK_CHARS", 80)
    async with _Store() as store:
        texts = ["a" * 30, "b" * 30, "c" * 30, "d" * 90, "e" * 5, "f" * 5, "g" * 5, "h" * 5, "i" * 5]
        await _seed("mem", texts)
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        assert client.requests == [
            ["a" * 30, "b" * 30],
            ["c" * 30],
            ["d" * 90],  # longer than the limit, so alone
            ["e" * 5, "f" * 5, "g" * 5, "h" * 5],  # at most four texts
            ["i" * 5],
        ]


@pytest.mark.asyncio
async def test_a_record_without_text_ends_the_request_before_it_and_is_passed_over(monkeypatch):
    async with _Store() as store:
        texts = ["first record", "second record", "third record", "fourth record"]
        ids = await _seed("mem", texts)
        async with database.transaction() as db:
            await db.execute("UPDATE memories SET content = '' WHERE id = ?", (ids[1],))
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        # A request never reaches past a record it cannot send, so the cursor that
        # follows each request never passes a record it did not send or pass over.
        assert client.requests == [["first record"], ["third record", "fourth record"]]
        state = (await vector_backfill.state())["backfill"]
        assert (state["done"], state["failed"], state["remaining"]) == (3, 1, 1)


@pytest.mark.asyncio
async def test_a_request_takes_texts_up_to_the_character_bound_and_not_one_past_it(monkeypatch):
    monkeypatch.setattr(vector_backfill, "CHUNK_CHARS", 80)
    async with _Store() as store:
        texts = ["a" * 40, "b" * 40, "c" * 2, "d" * 37, "e" * 42]
        await _seed("mem", texts)
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        # 80 characters go together; 81 do not.
        assert client.requests == [["a" * 40, "b" * 40], ["c" * 2, "d" * 37], ["e" * 42]]


@pytest.mark.asyncio
async def test_memories_are_swept_before_episodes_and_an_episode_cursor_skips_the_memories(monkeypatch):
    async with _Store() as store:
        mems = _texts(2, "memory text")
        eps = _texts(2, "episode text")
        await _seed("mem", mems)
        await _seed("ep", eps)
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        assert client.requests == [mems, eps]

    monkeypatch.setattr(vector, "_embedding_client", None)
    async with _Store() as store:
        await _seed("mem", mems)
        await _seed("ep", eps)
        client = _install(monkeypatch)
        await vector_backfill._enqueue({"kind": "ep", "after_id": 0, "scope": "null"})
        await store.run_next()
        assert client.requests == [eps]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"kind": "bad", "after_id": 0, "scope": "null"},
        {"kind": "mem", "after_id": True, "scope": "null"},
        {"kind": "mem", "after_id": -1, "scope": "null"},
        {"kind": "mem", "after_id": "3", "scope": "null"},
        {"kind": "mem", "after_id": 0, "scope": "unknown"},
        {"kind": "mem", "after_id": 0},
        ["mem", 0],
    ],
)
async def test_a_cursor_this_module_did_not_write_is_discarded_not_restarted(monkeypatch, payload):
    async with _Store() as store:
        await _seed("mem", _texts(3))
        client = _install(monkeypatch)
        outcome = await vector_backfill.backfill(payload)
        assert outcome == "malformed payload, discarded"
        assert client.requests == []
        assert await store.sweeps() == []


# --------------------------------------------------------------------------------------
# the write
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_write_leaves_a_record_that_changed_was_filled_or_was_deleted_meanwhile(monkeypatch):
    async with _Store() as store:
        texts = ["alpha text", "bravo text", "charlie text", "delta text"]
        alpha, bravo, charlie, delta = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.gated = set(texts)
        await vector_backfill.queue_vector_backfill("startup")
        run = asyncio.create_task(store.run_next())
        await asyncio.wait_for(client.reached.wait(), 5)

        # The request is out and holds no write lock: another write commits meanwhile.
        stored = await asyncio.wait_for(memory_handlers.do_store(AGENT, {"content": "echo text"}), 5)
        assert stored["embedded"] is True
        # alpha's text changes and its new vector fails: no vector, other text.
        client.fail_once.add("alpha edited")
        assert (await admin_handlers.do_update_memory(alpha, "alpha edited", AGENT))["ok"]
        # bravo is filled by another path.
        marker = vector.pack_for_storage([0.5] * 64)
        async with database.transaction() as db:
            await db.execute("UPDATE memories SET embedding = ? WHERE id = ?", (marker, bravo))
        # charlie is deleted.
        assert (await admin_handlers.do_delete_memory(charlie, AGENT))["ok"]

        client.gate.set()
        await asyncio.wait_for(run, 5)
        assert await _vector("memories", alpha) is None, "the old text's vector was written to the new text"
        assert await _vector("memories", bravo) == marker, "a vector another path wrote was replaced"
        assert not await _exists("memories", charlie), "a deleted record came back"
        assert await _vector("memories", delta) == vector.pack_for_storage(fake_embed_one("delta text"))
        assert vector_backfill.progress.done_written == 1, "a refused write was counted as filled"


@pytest.mark.asyncio
async def test_a_vector_that_cannot_be_stored_leaves_its_record_and_takes_no_other_with_it(monkeypatch):
    """The backend answered, so the record is left at once rather than sent again."""
    async with _Store() as store:
        texts = _texts(4)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        embed = client.embed

        async def one_is_not_a_number(request):
            return [[math.nan] if text == texts[1] else v for text, v in zip(request, await embed(request))]

        monkeypatch.setattr(client, "embed", one_is_not_a_number)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.requests == [texts]
        assert [await _vector("memories", i) is not None for i in ids] == [True, False, True, True]
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["done"], state["failed"], state["remaining"]) == ("idle", 3, 1, 1)


@pytest.mark.asyncio
async def test_a_filled_record_takes_the_change_log_entry_the_index_files_read(monkeypatch):
    async with _Store() as store:
        (mem_id,) = await _seed("mem", ["logged record"])
        (ep_id,) = await _seed("ep", ["logged episode"])
        async with database.transaction() as db:
            await db.execute("UPDATE vector_log_clock SET logging = 1 WHERE id = 0")
        _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        db = await database.get_db()
        logged = await db.execute_fetchall("SELECT kind, record_id FROM record_vector_changes ORDER BY seq")
        assert set(logged) == {("mem", mem_id), ("ep", ep_id)}


# --------------------------------------------------------------------------------------
# giving way to recalls
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_request_waits_for_a_recall_and_the_quiet_after_it(monkeypatch):
    monkeypatch.setattr(vector_backfill, "QUIET_SECS", 0.1)
    monkeypatch.setattr(vector_backfill, "YIELD_SECS", 0.005)
    async with _Store() as store:
        await _seed("mem", ["first record", "second record"])
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        with vector.recall_priority_scope():
            run = asyncio.create_task(store.run_next())
            await asyncio.sleep(0.15)
            assert client.requests == [], "the sweep sent a request while a recall was waiting"
        ended = vector._last_recall_ended
        await asyncio.wait_for(run, 5)
        assert len(client.requests) == 1
        assert client.times[0] - ended >= 0.1 - 0.005, "the sweep did not leave the quiet after a recall"


@pytest.mark.asyncio
async def test_a_recall_that_holds_the_backend_too_long_ends_the_run_with_its_continuation(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECALL_WAIT_SECS", 0.05)
    monkeypatch.setattr(vector_backfill, "YIELD_SECS", 0.005)
    async with _Store() as store:
        await _seed("mem", ["first record", "second record"])
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        with vector.recall_priority_scope():
            outcome = await asyncio.wait_for(store.run_next(), 5)
        assert "a recall" in outcome
        assert client.requests == []
        assert await store.sweeps() == [
            {"kind": "mem", "after_id": 0, "scope": "null", "done_written": 0, "failed": 0}
        ]


@pytest.mark.asyncio
async def test_a_recall_marks_its_request_to_the_backend_while_it_waits(monkeypatch):
    async with _Store():
        client = _install(monkeypatch)
        before = vector._last_recall_ended
        async with database.connection() as db:
            await vector._search_vector(db, AGENT, "what is there", 5)
        assert client.recalls_in_flight == [1]
        assert vector._active_recalls == 0
        assert vector._last_recall_ended > before


@pytest.mark.asyncio
async def test_recalls_that_keep_coming_end_the_wait_though_no_poll_sees_one(monkeypatch):
    """Recalls each over before a poll looks hold the backend as one long recall does."""
    monkeypatch.setattr(vector_backfill, "QUIET_SECS", 0.2)
    monkeypatch.setattr(vector_backfill, "YIELD_SECS", 0.01)
    monkeypatch.setattr(vector_backfill, "RECALL_WAIT_SECS", 0.1)
    stop = asyncio.Event()

    async def short_recalls():
        while not stop.is_set():
            with vector.recall_priority_scope():
                pass
            await asyncio.sleep(0.05)

    stream = asyncio.create_task(short_recalls())
    wait = asyncio.create_task(vector_backfill.wait_for_recall_quiet(time.monotonic() + 60))
    try:
        done, _ = await asyncio.wait({wait}, timeout=3)
        assert wait in done, "the sweep waited for as long as the recalls kept coming"
        assert wait.result() is False
    finally:
        stop.set()
        wait.cancel()
        await stream


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "waiting, ended_ago, quiet",
    [
        pytest.param(1, 60.0, False, id="a recall still waiting"),
        pytest.param(0, 0.0, False, id="one that ended just now"),
        pytest.param(0, 1.0, True, id="one that ended QUIET_SECS ago"),
    ],
)
async def test_the_wait_for_recalls_ends_at_the_moment_it_says(monkeypatch, waiting, ended_ago, quiet):
    clock = _Clock(monkeypatch)
    monkeypatch.setattr(vector_backfill, "QUIET_SECS", 1.0)
    monkeypatch.setattr(vector, "_active_recalls", waiting)
    monkeypatch.setattr(vector, "_last_recall_ended", clock.now - ended_ago)
    wait = asyncio.create_task(vector_backfill.wait_for_recall_quiet(clock.now))
    done, _ = await asyncio.wait({wait}, timeout=0.5)
    wait.cancel()
    assert wait in done, "it waited on past its deadline"
    assert wait.result() is quiet


@pytest.mark.asyncio
async def test_a_recall_shorter_than_the_wait_is_waited_out(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECALL_WAIT_SECS", 0.9)
    with vector.recall_priority_scope():
        wait = asyncio.create_task(vector_backfill.wait_for_recall_quiet(math.inf))
        await asyncio.sleep(0.05)
        assert not wait.done()
    assert await asyncio.wait_for(wait, 5) is True


def _watch_the_wait(monkeypatch) -> asyncio.Event:
    """An event set once the sweep is waiting for recalls to leave the backend."""
    waiting = asyncio.Event()
    wait = vector_backfill.wait_for_recall_quiet

    async def watched(deadline):
        waiting.set()
        return await wait(deadline)

    monkeypatch.setattr(vector_backfill, "wait_for_recall_quiet", watched)
    return waiting


@pytest.mark.asyncio
async def test_a_remote_search_holds_the_sweep_off_while_it_waits(monkeypatch):
    monkeypatch.setattr(config, "VECTOR_SEARCH_MODE", "remote")
    monkeypatch.setattr(config, "STORE_BLOB", True)
    async with _Store() as store:
        await _seed("mem", ["a record to fill"])
        client = _install(monkeypatch)
        gate, asked = asyncio.Event(), asyncio.Event()

        async def remote_search(*_args, **_kwargs):
            asked.set()
            await gate.wait()
            return []

        monkeypatch.setattr(vector, "_search_vector_remote", remote_search)
        waiting = _watch_the_wait(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        db = await database.get_db()
        recall = asyncio.create_task(vector._search_vector(db, AGENT, "a query the remote index answers", 5))
        await asyncio.wait_for(asked.wait(), 5)
        run = asyncio.create_task(store.run_next())
        await asyncio.wait_for(waiting.wait(), 5)
        await asyncio.sleep(0.1)
        assert client.requests == [], "the sweep sent a request while a remote search was waiting"
        gate.set()
        assert await asyncio.wait_for(recall, 5) == []
        await asyncio.wait_for(run, 5)
        assert client.requests == [["a record to fill"]]


@pytest.mark.asyncio
async def test_a_remote_search_that_answers_wakes_a_parked_sweep(monkeypatch):
    monkeypatch.setattr(config, "VECTOR_SEARCH_MODE", "remote")
    monkeypatch.setattr(config, "STORE_BLOB", True)
    async with _Store() as store:
        (row,) = await _seed("mem", ["a record to fill"])
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert (await vector_backfill.state())["backfill"]["state"] == "paused_backend"
        client.down = False

        async def remote_search(*_args, **_kwargs):
            return []

        monkeypatch.setattr(vector, "_search_vector_remote", remote_search)
        db = await database.get_db()
        assert await vector._search_vector(db, AGENT, "a query the remote index answers", 5) == []
        client.unanswered = False  # by the remote index, which this client does not see
        await _settle()
        assert len(await store.sweeps()) == 1
        await store.drain()
        assert await _vector("memories", row) is not None


# --------------------------------------------------------------------------------------
# giving way to a repair, and what a repair reports and leaves
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_run_stops_for_a_repair_and_carries_on_after_it(monkeypatch):
    async with _Store() as store:
        ids = await _seed("mem", _texts(3))
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        async with vector_backfill.repairing():
            assert (await vector_backfill.state())["repair_busy"] is True
            outcome = await asyncio.wait_for(store.run_next(), 2)
            assert "after mem:0, carries on after it" in outcome
            assert client.requests == []
            assert await store.sweeps() == [], "a run that waits for a repair holds no queue row"
            assert vector_backfill._resume_task is None, "the end of the repair is what ends the wait"
            assert (await vector_backfill.state())["backfill"]["state"] == "queued"
        assert (await vector_backfill.state())["repair_busy"] is False
        await _settle()
        assert [(p["kind"], p["after_id"]) for p in await store.sweeps()] == [("mem", 0)]
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])
        async with vector_backfill.repairing():
            assert (await vector_backfill.state())["repair_busy"] is True, "the second repair was not counted"


@pytest.mark.asyncio
async def test_a_repair_and_the_sweep_never_embed_the_same_record_twice(monkeypatch):
    async with _Store() as store:
        texts = _texts(12, "overlapping record")
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.delay = 0.02
        await vector_backfill.queue_vector_backfill("startup")
        run = asyncio.create_task(store.run_next())
        await asyncio.wait_for(client.reached.wait(), 5)
        report = await maintenance_handlers.do_check_health(fix=True, checks=["null_embedding"])
        await asyncio.wait_for(run, 5)
        await _settle()
        await store.drain()
        assert sorted(client.sent(texts)) == sorted(texts), "a record was embedded by both, or by neither"
        assert all([await _vector("memories", i) for i in ids])
        finding = next(i for i in report["issues"] if i["check"] == "null_embedding")
        assert finding["remaining"] == 0


@pytest.mark.asyncio
async def test_a_capped_repair_reports_what_it_left_and_queues_the_fill_for_it(monkeypatch):
    monkeypatch.setattr(checks, "REEMBED_ROW_CAP", 3)
    async with _Store() as store:
        await _seed("mem", _texts(5))
        await _seed("ep", _texts(2, "episode"))
        _install(monkeypatch)
        report = await maintenance_handlers.do_check_health(
            fix=True, checks=["null_embedding", "null_episode_embedding"]
        )
        by_check = {i["check"]: i for i in report["issues"]}
        assert (by_check["null_embedding"]["re_embedded"], by_check["null_embedding"]["remaining"]) == (3, 2)
        assert (
            by_check["null_episode_embedding"]["re_embedded"],
            by_check["null_episode_embedding"]["remaining"],
        ) == (2, 0)
        assert (store.queued_by, len(await store.sweeps())) == (["repair"], 1)


@pytest.mark.asyncio
async def test_remaining_counts_the_rows_the_second_pass_filled(monkeypatch):
    """A vector of the wrong width is cleared inside the locked run, after the rows
    were embedded; the second pass fills it, and `remaining` says so."""
    async with _Store():
        (empty,) = await _seed("mem", ["record without a vector"])
        (wrong,) = await _seed("mem", ["record with a narrow vector"])
        async with database.transaction() as db:
            await db.execute(
                "UPDATE memories SET embedding = ? WHERE id = ?", (vector.pack_for_storage([0.1] * 8), wrong)
            )
        _install(monkeypatch)
        report = await maintenance_handlers.do_check_health(
            fix=True, checks=["embedding_dimension", "null_embedding"]
        )
        finding = next(i for i in report["issues"] if i["check"] == "null_embedding")
        assert finding["re_embedded"] == 2
        assert finding["remaining"] == 0
        assert await _vector("memories", wrong) is not None and await _vector("memories", empty) is not None


@pytest.mark.asyncio
async def test_a_report_only_health_check_fills_nothing_and_queues_nothing(monkeypatch):
    async with _Store() as store:
        ids = await _seed("mem", _texts(3))
        client = _install(monkeypatch)
        report = await maintenance_handlers.do_check_health(fix=False)
        finding = next(i for i in report["issues"] if i["check"] == "null_embedding")
        assert "remaining" not in finding and "re_embedded" not in finding
        assert await store.sweeps() == []
        assert client.sent(_texts(3)) == []
        assert [await _vector("memories", i) for i in ids] == [None, None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fix", "checks", "held"),
    [(True, None, True), (True, ["null_embedding"], True), (True, ["fts_integrity"], False), (False, None, False)],
)
async def test_a_health_check_holds_the_sweep_off_only_while_it_fills_vectors(monkeypatch, fix, checks, held):
    holds, repairing = [], vector_backfill.repairing

    def noted():
        holds.append(1)
        return repairing()

    monkeypatch.setattr(vector_backfill, "repairing", noted)
    async with _Store():
        _install(monkeypatch)
        assert (await memory_handlers.do_store(AGENT, {"content": "a record with its vector"}))["embedded"] is True
        report = await maintenance_handlers.do_check_health(fix=fix, checks=checks)
        assert "null_embedding" not in {i["check"] for i in report["issues"]}, "nothing lacks a vector here"
    assert bool(holds) is held


@pytest.mark.asyncio
async def test_a_sweep_the_stale_queue_repair_deleted_is_queued_again(monkeypatch):
    async with _Store() as store:
        await _seed("mem", _texts(2))
        _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        async with database.transaction() as db:
            await db.execute(
                "UPDATE pending_memory_tasks SET created_at = datetime('now', '-2 hours') WHERE task_type = ?",
                (vector_backfill.TASK_TYPE,),
            )
        (old_id, *_rest), = await store.rows()
        await maintenance_handlers.do_check_health(fix=True, checks=["stale_pending_tasks"])
        rows = await store.rows()
        assert len(rows) == 1 and rows[0][0] != old_id
        assert store.queued_by == ["startup", "repair"]


# --------------------------------------------------------------------------------------
# an absent backend
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_absent_backend_parks_the_sweep_and_a_recall_that_reaches_it_resumes_it(monkeypatch):
    monkeypatch.setattr(tasks, "TASK_RETRY_DELAY", 0)
    async with _Store() as store:
        texts = _texts(10)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        await store.queue.enqueue("update_profile", AGENT, "the profile written behind the sweep")
        await store.drain()

        # The request of several texts, and the question whether the backend is up.
        assert client.requests == [texts[:4], QUESTION]
        assert await store.sweeps() == [], "the sweep's task was kept or retried"
        assert (await admin_handlers.do_get_profile(AGENT))["profile"] == "the profile written behind the sweep"
        state = (await vector_backfill.state())["backfill"]
        assert state["state"] == "paused_backend"
        assert state["failed"] == 0, "records of the failed requests were passed over"
        assert "down" in state["last_error"]

        # A write that falls back meanwhile does not queue a second sweep beside it.
        assert await vector_backfill.queue_vector_backfill("store_fallback") is False
        assert await store.sweeps() == []

        client.down = False
        async with database.connection() as db:
            await vector._search_vector(db, AGENT, "a query that reaches the backend", 5)
        await _settle()
        assert [(p["kind"], p["after_id"]) for p in await store.sweeps()] == [("mem", 0)]
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])
        # The recall was the answer, so no question; what was in the failed request goes alone.
        assert client.requests[3:] == [*([text] for text in texts[:4]), texts[4:8], texts[8:]]
        assert vector_backfill.progress.done_written == 10
        assert (await vector_backfill.state())["backfill"]["state"] == "idle"


@pytest.mark.asyncio
async def test_a_backend_that_stops_answering_mid_run_parks_the_sweep_where_the_failures_began(monkeypatch):
    async with _Store() as store:
        texts = _texts(20)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        original = client.embed_with_outcome

        async def answer_once_then_go_away(request):
            outcome = await original(request)
            client.down = True
            return outcome

        monkeypatch.setattr(client, "embed_with_outcome", answer_once_then_go_away)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.requests == [texts[:4], texts[4:8], QUESTION]
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["done"], state["failed"]) == ("paused_backend", 4, 0)
        assert state["cursor"] == {"kind": "mem", "after_id": ids[3]}


@pytest.mark.asyncio
async def test_the_back_off_asks_the_backend_again_without_a_recall(monkeypatch):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01,))
    async with _Store() as store:
        ids = await _seed("mem", _texts(3))
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert await store.sweeps() == []
        client.down = False
        await _settle()  # the back-off
        assert len(await store.sweeps()) == 1
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_latched_fault_makes_a_run_ask_before_it_sends_a_record(monkeypatch):
    """Only a recall clears that state, so a sweep that waited for it would wait for as
    long as nobody recalls."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01,))
    async with _Store() as store:
        texts = _texts(6)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.down = True
        health.observe_failure("a recall found the backend away")
        health.observe_failure("a recall found the backend away")
        assert health.is_faulted()
        await vector_backfill.queue_vector_backfill("store_fallback")
        await store.drain()
        assert client.requests == [QUESTION], "a record went to a backend a recall had found away"
        assert (await vector_backfill.state())["backfill"]["state"] == "paused_backend"

        client.down = False
        await _settle()  # the back-off; no recall clears the fault meanwhile
        assert health.is_faulted()
        await store.drain()
        assert client.requests[1:] == [QUESTION, texts[:4], texts[4:]], "asked other than once, in front"
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_record_whose_request_failed_is_sent_again_before_the_sweep_goes_on(monkeypatch):
    monkeypatch.setattr(vector_backfill, "EMBED_BATCH", 1)
    async with _Store() as store:
        texts = _texts(10)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.fail_once.add(texts[0])  # the first request fails, once
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])
        assert client.requests == [texts[:1], QUESTION, *([text] for text in texts)]


@pytest.mark.asyncio
async def test_a_record_that_never_fills_is_left_after_three_requests_and_the_sweep_ends(monkeypatch):
    monkeypatch.setattr(vector_backfill, "EMBED_BATCH", 1)
    async with _Store() as store:
        texts = _texts(3)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.add(texts[1])
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.requests == [texts[:1], *[texts[1:2], QUESTION] * 3, texts[2:]]
        assert await store.sweeps() == []
        assert await _vector("memories", ids[1]) is None
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["remaining"], state["failed"]) == ("idle", 1, 1)

        await _recall()
        await store.drain()
        assert len(client.sent([texts[1]])) == 3, "a recall set off the sweep that had ended"


@pytest.mark.asyncio
@pytest.mark.parametrize("failures, filled", [(2, True), (3, False)])
async def test_a_record_is_passed_over_at_its_third_failure_and_not_before(monkeypatch, failures, filled):
    async with _Store() as store:
        texts = ["a record that fails for a while"]
        (row,) = await _seed("mem", texts)
        client = _install(monkeypatch)
        embed = client.embed

        async def fails_for_a_while(request):
            return None if client.requests.count(texts) <= failures and request == texts else await embed(request)

        monkeypatch.setattr(client, "embed", fails_for_a_while)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.sent(texts) == texts * 3
        assert (await _vector("memories", row) is not None) is filled
        assert (await vector_backfill.state())["backfill"]["failed"] == (0 if filled else 1)


@pytest.mark.asyncio
async def test_a_record_the_backend_refuses_takes_no_other_record_of_its_request_with_it(monkeypatch):
    async with _Store() as store:
        texts = _texts(4)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.add(texts[1])
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        # The four together; then each on its own, and the refused one three times.
        assert client.requests == [
            texts, QUESTION, texts[:1], *[texts[1:2], QUESTION] * 3, texts[2:3], texts[3:]
        ]
        assert [await _vector("memories", i) is not None for i in ids] == [True, False, True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refused",
    [
        pytest.param({0, 1}, id="side by side, first"),
        pytest.param({5, 6}, id="side by side, inside a request"),
        pytest.param({3, 4}, id="across two requests"),
        pytest.param({3, 4, 5, 6, 7}, id="five in a row"),
        pytest.param({0, 1, 2, 3, 4, 5, 6, 7, 8}, id="nine in a row, first"),
    ],
)
async def test_records_the_backend_refuses_side_by_side_hold_back_no_other(monkeypatch, refused):
    async with _Store() as store:
        texts = _texts(14)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.update(texts[i] for i in refused)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        filled = {n for n, i in enumerate(ids) if await _vector("memories", i) is not None}
        assert filled == set(range(14)) - refused, "a record the backend answers for was left without its vector"
        assert vector_backfill.progress.done_written == 14 - len(refused)
        assert await store.sweeps() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("goes_away", [False, True])
async def test_refused_records_and_an_outage_after_them_are_told_apart(monkeypatch, goes_away):
    async with _Store() as store:
        texts = _texts(40 if goes_away else 12)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.update(texts[:2])
        client.takes_down = lambda request: goes_away and texts[8] in request
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        refused = [[texts[0]], QUESTION] * 3 + [[texts[1]], QUESTION] * 3
        assert client.requests == [
            texts[:4], QUESTION, *refused, texts[2:3], texts[3:4], texts[4:8], texts[8:12]
        ] + [QUESTION] * goes_away
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["failed"]) == ("paused_backend" if goes_away else "idle", 2)
        assert state["cursor"] == ({"kind": "mem", "after_id": ids[7]} if goes_away else None)


@pytest.mark.asyncio
async def test_what_tells_a_refused_record_from_an_absent_backend_is_asked_of_the_backend(monkeypatch):
    """With the real client, which answers a repeated request of one text from its
    cache: an answer it kept from before the backend went away says nothing."""
    async with _Store() as store:
        texts = _texts(14)
        ids = await _seed("mem", texts)
        refused = set(texts[:4])
        away = False

        def service(request):
            nonlocal away
            if request.method != "POST":
                return httpx.Response(404)
            asked = json.loads(request.content)["texts"]
            if away or refused.intersection(asked):
                return httpx.Response(400)
            away = texts[4] in asked  # fills the records after the refused ones, then goes away
            return httpx.Response(200, json={"embeddings": [fake_embed_one(text) for text in asked]})

        client = EmbeddingClient(mode="http", http_url="http://embedding.invalid/embed")
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(service))
        monkeypatch.setattr(vector, "_embedding_client", client)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert [await _vector("memories", i) is not None for i in ids] == [False] * 4 + [True] * 4 + [False] * 6
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["cursor"]) == ("paused_backend", {"kind": "mem", "after_id": ids[7]})
        assert state["failed"] == 4, "the records behind the absent backend were passed over as refused"
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("off_by", [-1, 1])
async def test_a_request_answered_with_another_number_of_vectors_writes_none_of_them(monkeypatch, off_by):
    async with _Store() as store:
        texts = _texts(4)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        embed = client.embed

        async def miscounted(request):
            vectors = await embed(request)
            return vectors if len(request) == 1 or request == QUESTION else (vectors + vectors)[: len(request) + off_by]

        monkeypatch.setattr(client, "embed", miscounted)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.requests == [texts, QUESTION, *([text] for text in texts)], "the miscounted vectors were used"
        for text, row in zip(texts, ids):
            assert await _vector("memories", row) == vector.pack_for_storage(fake_embed_one(text))


@pytest.mark.asyncio
async def test_a_client_that_raises_is_a_request_that_failed(monkeypatch):
    async with _Store() as store:
        await _seed("mem", _texts(4))
        client = _install(monkeypatch)

        async def broken(_request):
            raise RuntimeError("the client broke")

        monkeypatch.setattr(client, "embed_with_outcome", broken)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["last_error"]) == (
            "paused_backend",
            "the embedding request raised RuntimeError",
        )


@pytest.mark.asyncio
async def test_a_run_that_a_bound_stops_after_one_failed_request_waits_for_the_backend(monkeypatch):
    """A slow failure can use up a run's clock before its texts go again one by one: a
    continuation from the same place would send the same request at once, and again."""
    monkeypatch.setattr(vector_backfill, "REQUEST_CAP", 1)
    async with _Store() as store:
        await _seed("mem", _texts(4))
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        outcome = await store.run_next()
        # The request of several texts, and the one that asks whether the backend is up.
        assert [len(request) for request in client.requests] == [4, len(QUESTION)]
        assert "in 2 embedding requests" in outcome
        assert await store.sweeps() == []
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["cursor"]) == ("paused_backend", {"kind": "mem", "after_id": 0})


@pytest.mark.asyncio
@pytest.mark.parametrize("bound, value", [("REQUEST_CAP", 2), ("SECONDS", 0.0)])
async def test_a_refused_record_a_bound_stops_behind_does_not_hold_up_the_records_after_it(monkeypatch, bound, value):
    """A refusal as slow as a timeout uses up the run's clock at every request."""
    monkeypatch.setattr(vector_backfill, bound, value)
    async with _Store() as store:
        texts = _texts(12)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.add(texts[0])
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert [await _vector("memories", i) is not None for i in ids] == [False] + [True] * 11
        assert (await vector_backfill.state())["backfill"]["state"] == "idle"
        # Its request of several went out once: the runs after it knew what had failed.
        assert [len(request) for request in client.requests if texts[0] in request] == [4, 1, 1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "counts, carried",
    [
        pytest.param({"done_written": 5, "failed": 2}, (5, 2), id="counts"),
        pytest.param({"done_written": "5", "failed": -2}, (0, 0), id="values this module did not write"),
        pytest.param({}, (0, 0), id="none"),
    ],
)
async def test_a_run_goes_on_from_the_counts_its_payload_carries(monkeypatch, counts, carried):
    async with _Store() as store:
        await _seed("mem", _texts(3))
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill._enqueue({"kind": "mem", "after_id": 0, "scope": "null", **counts})
        await store.run_next()
        state = (await vector_backfill.state())["backfill"]
        assert (state["done"], state["failed"]) == carried


@pytest.mark.asyncio
async def test_the_records_passed_over_are_counted_over_the_runs_of_a_round(monkeypatch):
    monkeypatch.setattr(vector_backfill, "EMBED_BATCH", 1)
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 1)
    async with _Store() as store:
        texts = _texts(3)
        await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.update((texts[0], texts[2]))
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["done"], state["failed"], state["remaining"]) == ("idle", 1, 2, 2)


@pytest.mark.asyncio
async def test_the_question_that_ends_a_run_waits_out_a_recall_though_the_clock_is_used_up(monkeypatch):
    monkeypatch.setattr(vector_backfill, "SECONDS", 0.0)
    monkeypatch.setattr(vector_backfill, "QUIET_SECS", 0.05)
    async with _Store() as store:
        texts = _texts(2)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.add(texts[0])
        embed = client.embed

        async def a_recall_ends_beside_it(request):
            with vector.recall_priority_scope():
                return await embed(request)

        monkeypatch.setattr(client, "embed", a_recall_ends_beside_it)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert [await _vector("memories", i) is not None for i in ids] == [False, True]


@pytest.mark.asyncio
async def test_a_record_the_backend_refuses_leaves_nothing_waiting(monkeypatch):
    """Sent three times, then left: nothing goes on asking for it, which would keep an
    embedding server that stops when idle from stopping."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 0.01))
    async with _Store() as store:
        texts = ["a record the backend refuses"]
        (row,) = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.add(texts[0])
        await vector_backfill.queue_vector_backfill("startup")
        for _ in range(6):
            await store.drain()
            await _settle()  # the back-off, were there one
        assert client.requests == [texts, QUESTION] * 3
        assert await store.sweeps() == []
        assert await _vector("memories", row) is None
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["remaining"], state["failed"]) == ("idle", 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [1, 2, 3])
async def test_a_store_that_falls_back_after_a_refused_record_is_filled_without_a_recall(monkeypatch, refused):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 0.01))
    async with _Store() as store:
        texts = _texts(refused, "refused record")
        await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.update(texts)
        await vector_backfill.queue_vector_backfill("startup")
        for _ in range(len(vector_backfill.BACKOFF_SECS) + 2):
            await store.drain()
            await _settle()

        client.down = True
        stored = await memory_handlers.do_store(AGENT, {"content": "stored in a short outage"})
        assert stored["embedded"] is False
        client.down = False
        for _ in range(3):  # nobody recalls
            await _settle()
            await store.drain()
        assert await _vector("memories", stored["id"]) is not None
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["remaining"]) == ("idle", refused)


@pytest.mark.asyncio
async def test_a_lone_record_whose_request_failed_as_the_backend_came_up_is_asked_for_again(monkeypatch):
    """The first request can time out while the backend loads its model, and the question
    after it be answered: that reads as a refusal, and no other record says otherwise."""
    async with _Store() as store:
        texts = ["stored before the backend was up"]
        (row,) = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.fail_once.add(texts[0])
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.requests == [texts, QUESTION, texts]
        assert await _vector("memories", row) is not None


@pytest.mark.asyncio
async def test_a_record_that_fails_again_in_the_round_asked_for_it_is_filled_by_that_round(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 2)
    async with _Store() as store:
        ids = await _seed("mem", ["one record", "two record", "three record"])
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        client.fail_once.add("one record edited")
        assert (await admin_handlers.do_update_memory(ids[0], "one record edited", AGENT))["ok"]
        client.fail_once.add("one record edited")  # and again in the round asked for
        await store.drain()
        assert client.fail_once == set()
        assert all([await _vector("memories", i) for i in ids])
        assert store.queued_by == ["startup"]


@pytest.mark.asyncio
async def test_a_round_that_was_asked_for_sends_several_texts_to_a_request(monkeypatch):
    async with _Store() as store:
        texts = _texts(4)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        await vector_backfill._enqueue({"kind": "mem", "after_id": ids[-1], "scope": "null"})
        assert await vector_backfill.queue_vector_backfill("store_fallback") is False
        await store.drain()
        assert client.requests == [texts]


@pytest.mark.asyncio
async def test_a_backend_that_goes_away_again_after_a_recall_is_waited_for_again(monkeypatch):
    async with _Store() as store:
        ids = await _seed("mem", _texts(12))
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        client.down = False
        await _recall()
        assert len(await store.sweeps()) == 1
        client.down = True  # away again before the run the recall woke
        await store.drain()
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["failed"]) == ("paused_backend", 0), "its records were passed over as refused"
        assert state["cursor"] == {"kind": "mem", "after_id": 0}

        client.down = False
        await _recall("another query that reaches the backend")
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [1, 2])
async def test_a_backend_lost_at_the_last_records_is_waited_for(monkeypatch, lost):
    monkeypatch.setattr(vector_backfill, "EMBED_BATCH", 1)
    async with _Store() as store:
        texts = _texts(4)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        embed = client.embed

        async def lost_near_the_end(request):
            client.down = client.down or texts[-lost] in request
            return await embed(request)

        monkeypatch.setattr(client, "embed", lost_near_the_end)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["done"], state["failed"]) == ("paused_backend", 4 - lost, 0)
        assert state["cursor"] == {"kind": "mem", "after_id": ids[-lost - 1]}

        monkeypatch.setattr(client, "embed", embed)
        client.down = False
        await _recall()
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_an_answer_from_the_clients_cache_does_not_say_the_backend_is_up(monkeypatch):
    """With the real client: a text it embedded before is answered with the backend away.
    That fills the record, and neither answers a failure nor starts the back-off again."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 3600.0))
    async with _Store() as store:
        texts = ["a record embedded before", "a record too large for the machine"]
        ids = await _seed("mem", texts)
        away = False

        def service(request):
            nonlocal away
            if request.method != "POST":
                return httpx.Response(404)
            asked = json.loads(request.content)["texts"]
            away = away or texts[1] in asked
            if away:
                return httpx.Response(503)
            return httpx.Response(200, json={"embeddings": [fake_embed_one(text) for text in asked]})

        client = EmbeddingClient(mode="http", http_url="http://embedding.invalid/embed")
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(service))
        monkeypatch.setattr(vector, "_embedding_client", client)
        await client.embed_with_outcome([texts[0]])
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert away and vector_backfill._unanswered
        assert await vector_backfill._embed([texts[0]]) == ([fake_embed_one(texts[0])], None, False)
        assert vector_backfill._unanswered, "the cache answered for the backend"

        away = False
        await _settle()  # the first wait
        await store.drain()  # the first record from the cache, and the second takes the backend down again
        assert [await _vector("memories", i) is not None for i in ids] == [True, False]
        resume = vector_backfill._resume_task
        await asyncio.wait({resume}, timeout=0.1)
        assert not resume.done(), "the answer from the cache started the back-off again"
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("records", [1, 3])
async def test_a_repair_that_begins_before_the_backend_answered_leaves_no_record_behind(monkeypatch, records):
    """The repair begins behind a failed request: with records left to ask for, and
    with nothing left but the question whether the backend is up."""
    monkeypatch.setattr(vector_backfill, "EMBED_BATCH", 1)
    async with _Store() as store:
        texts = _texts(records)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.fail_once.add(texts[0])
        release, repairs = asyncio.Event(), []

        async def repair():
            async with vector_backfill.repairing():
                await release.wait()

        embed = client.embed

        async def a_repair_begins_beside_it(request):
            if not repairs:
                repairs.append(asyncio.create_task(repair()))
            return await embed(request)

        monkeypatch.setattr(client, "embed", a_repair_begins_beside_it)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.requests == [[texts[0]]], "the sweep sent a request beside the repair"
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["failed"]) == ("queued", 0)
        release.set()
        await asyncio.wait_for(repairs[0], 5)
        await _settle()
        await store.drain()
        assert client.requests[1] == QUESTION, "the failure from before the repair was forgotten"
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_failure_behind_a_recall_that_holds_the_backend_waits_for_that_recall(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECALL_WAIT_SECS", 0.05)
    monkeypatch.setattr(vector_backfill, "YIELD_SECS", 0.005)
    async with _Store() as store:
        texts = ["a record to fill"]
        (row,) = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.fail_once.add(texts[0])
        embed, recall = client.embed, vector.recall_priority_scope()

        async def a_recall_begins_beside_it(request):
            if not vector._active_recalls:
                recall.__enter__()
            return await embed(request)

        monkeypatch.setattr(client, "embed", a_recall_begins_beside_it)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        monkeypatch.setattr(client, "embed", embed)
        assert client.requests == [texts], "the sweep asked the backend in front of a recall"
        assert (await vector_backfill.state())["backfill"]["state"] == "paused_backend"
        recall.__exit__(None, None, None)
        await _recall()
        await store.drain()
        assert await _vector("memories", row) is not None


async def _an_outage_uses_up_the_back_off(store, client, trigger="startup"):
    """Park the sweep behind a backend that is away until its waits have all passed."""
    client.down = True
    await vector_backfill.queue_vector_backfill(trigger)
    # Its last wait repeats and is short here, so on a slow machine a resume can come
    # between the end of the queue and the look: the look is taken again then.
    for _ in range(50):
        await store.drain()
        parked = (await vector_backfill.state())["backfill"]["state"] == "paused_backend"
        if parked and vector_backfill._backoff_step > len(vector_backfill.BACKOFF_SECS):
            return
        await _settle()
    raise AssertionError("the sweep did not use its waits up")


async def _recall(text="a query that reaches the backend"):
    async with database.connection() as db:
        await vector._search_vector(db, AGENT, text, 5)
    await _settle()


@pytest.mark.asyncio
async def test_each_wait_is_longer_than_the_last_up_to_five_minutes(monkeypatch):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", SHIPPED["BACKOFF_SECS"])
    async with _Store() as store:
        await _seed("mem", ["a record to fill"])
        client = _install(monkeypatch)
        client.down = True
        waits = []
        monkeypatch.setattr(vector_backfill, "_schedule_resume", waits.append)
        await vector_backfill.queue_vector_backfill("startup")
        for _ in range(6):
            await store.drain()
            await vector_backfill._resume_after(0)
        assert waits == [30.0, 60.0, 120.0, 300.0, 300.0, 300.0]


@pytest.mark.asyncio
async def test_a_new_sweep_starts_the_back_off_from_its_first_wait(monkeypatch):
    """The waits one sweep used up are not taken from the next one: a store that falls
    back in a short outage is asked about again without a recall."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 0.01))
    async with _Store() as store:
        (gone,) = await _seed("mem", ["a record deleted during the outage"])
        client = _install(monkeypatch)
        await _an_outage_uses_up_the_back_off(store, client)
        assert (await admin_handlers.do_delete_memory(gone, AGENT))["ok"]
        await _settle()
        await store.drain()
        # Nothing was left to ask for, so nothing was answered either.
        assert (await vector_backfill.state())["backfill"]["state"] == "idle"

        monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 3600.0))
        client.down = True
        stored = await memory_handlers.do_store(AGENT, {"content": "stored in a short outage"})
        assert stored["embedded"] is False
        await store.drain()
        client.down = False
        await _settle()  # the back-off; nobody recalls
        await store.drain()
        assert await _vector("memories", stored["id"]) is not None


@pytest.mark.asyncio
async def test_another_round_goes_on_with_the_back_off_where_it_is(monkeypatch):
    """Stores that fall back all through an outage ask for round after round; the backend
    is not asked more often for it."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 0.01))
    async with _Store() as store:
        (gone,) = await _seed("ep", ["an episode deleted during the outage"])
        client = _install(monkeypatch)
        await _an_outage_uses_up_the_back_off(store, client)
        # Memories come before episodes, so this one lies behind the parked cursor.
        stored = await memory_handlers.do_store(AGENT, {"content": "stored in a short outage"})
        assert stored["embedded"] is False
        assert (await admin_handlers.do_delete_episode(gone, AGENT))["ok"]

        monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 3600.0))
        sent = len(client.requests)
        await _settle()  # the last wait of the parked sweep, still a short one
        await store.drain()  # finds no episode, goes round again and finds the backend away
        assert client.requests[sent:] == [QUESTION]
        resume = vector_backfill._resume_task
        await asyncio.wait({resume}, timeout=0.1)
        assert not resume.done(), "the round started the back-off again"
        client.down = False
        await _recall()
        await store.drain()
        assert await _vector("memories", stored["id"]) is not None


@pytest.mark.asyncio
async def test_an_outage_after_a_record_was_answered_starts_the_back_off_from_its_first_wait(monkeypatch):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 3600.0))
    async with _Store() as store:
        texts = _texts(2)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.takes_down = lambda request: texts[1] in request and client.outages < 2
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        client.down = False
        await _settle()  # the first wait
        await store.drain()  # the first record is filled, and the second takes the backend down again
        assert (client.outages, client.down) == (2, True)
        client.down = False
        await _settle()  # the first wait again; nobody recalls
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_an_outage_after_a_recall_was_answered_starts_the_back_off_from_its_first_wait(monkeypatch):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 0.01))
    async with _Store() as store:
        (row,) = await _seed("mem", ["a record to fill"])
        client = _install(monkeypatch)
        await _an_outage_uses_up_the_back_off(store, client)

        monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 3600.0))
        client.down = False
        await _recall()
        client.down = True  # away again before the run the recall woke
        await store.drain()
        assert await _vector("memories", row) is None
        client.down = False
        await _settle()  # the back-off; nobody recalls
        await store.drain()
        assert await _vector("memories", row) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("records", [10, 1])
async def test_a_backend_that_fails_request_after_request_is_asked_again_after_every_wait(monkeypatch, records):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01,))
    async with _Store() as store:
        texts = _texts(records)
        await _seed("mem", texts)
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        for _ in range(3):
            await store.drain()
            await _settle()  # the back-off
        # A run after a wait asks whether the backend is back, and sends no record while it is not.
        assert client.requests == [texts[:4], QUESTION, QUESTION, QUESTION]
        assert len(await store.sweeps()) == 1


# --------------------------------------------------------------------------------------
# a request that takes the backend away with it
# --------------------------------------------------------------------------------------

QUERY = "a query that reaches the backend"


async def _through_the_outages(store, client, ended_by="the back-off", waits=1) -> list[list[str]]:
    """Run the sweep until it is done, the backend back after ``waits`` waits each time it
    went away. Returns the sweep's requests, and stops at one outage too many."""
    for _ in range(30):
        away_before = client.down
        await store.drain()
        if (await vector_backfill.state())["backfill"]["state"] == "idle":
            return [request for request in client.requests if request != [QUERY]]
        assert client.down, "the sweep waits for a backend that is up"
        client.down = waits > 1 and not away_before
        if ended_by == "a recall":
            await _recall(QUERY)
        else:
            await _settle()
    raise AssertionError(f"the sweep still waits after {client.outages} outages")


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["the back-off", "a recall"])
async def test_a_request_of_several_that_takes_the_backend_down_is_sent_one_by_one_after_the_wait(
    monkeypatch, ended_by
):
    """Too much for the machine together, and not one by one: every record is filled."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01 if ended_by == "the back-off" else 3600.0,))
    async with _Store() as store:
        texts = _texts(12)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.takes_down = lambda request: len(request) > 1 and request != QUESTION
        await vector_backfill.queue_vector_backfill("startup")
        requests = await _through_the_outages(store, client, ended_by)
        assert all([await _vector("memories", i) for i in ids])
        assert (await vector_backfill.state())["backfill"]["failed"] == 0
        # After a wait the question comes first, unless a recall was the answer.
        after_the_wait = ([QUESTION] if ended_by == "the back-off" else []) + [None] * 4
        expected = ([texts[:4], QUESTION] + after_the_wait) + ([texts[4:8], QUESTION] + after_the_wait)
        expected += [texts[8:], QUESTION] + after_the_wait
        alone = iter(texts)
        assert requests == [[next(alone)] if request is None else request for request in expected]


@pytest.mark.asyncio
@pytest.mark.parametrize("ended_by", ["the back-off", "a recall"])
@pytest.mark.parametrize(
    "culprits, outages",
    [
        # One for the request of several, and three for each record on its own.
        pytest.param({0}, 1 + 3, id="the first record"),
        pytest.param({5}, 1 + 3, id="inside a request"),
        pytest.param({11}, 1 + 3, id="the last record"),
        pytest.param({5, 6}, 1 + 3 + 3, id="side by side"),
    ],
)
async def test_a_record_that_takes_the_backend_down_holds_back_no_other(monkeypatch, culprits, outages, ended_by):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01 if ended_by == "the back-off" else 3600.0,))
    async with _Store() as store:
        texts = _texts(12)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.takes_down = {texts[i] for i in culprits}.intersection
        await vector_backfill.queue_vector_backfill("startup")
        await _through_the_outages(store, client, ended_by)
        filled = {n for n, i in enumerate(ids) if await _vector("memories", i) is not None}
        assert filled == set(range(12)) - culprits
        state = (await vector_backfill.state())["backfill"]
        assert (state["remaining"], state["failed"]) == (len(culprits), len(culprits))
        assert client.outages == outages

        client.down = False
        await _recall("a query after the sweep")
        await store.drain()
        assert client.outages == outages, "a recall sent the record again"


@pytest.mark.asyncio
async def test_a_wait_that_ends_too_early_takes_one_question_and_forgets_no_failure(monkeypatch):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01,))
    async with _Store() as store:
        texts = _texts(12)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.takes_down = {texts[5]}.intersection
        await vector_backfill.queue_vector_backfill("startup")
        requests = await _through_the_outages(store, client, waits=2)
        assert [await _vector("memories", i) is None for i in ids] == [n == 5 for n in range(12)]
        too_early, culprit = [QUESTION], [[texts[5]], QUESTION]
        assert requests == (
            [texts[:4], texts[4:8], QUESTION] + too_early
            + [QUESTION, [texts[4]], *culprit] + too_early
            + [QUESTION, *culprit] + too_early
            + [QUESTION, *culprit] + too_early
            + [QUESTION, [texts[6]], [texts[7]], texts[8:]]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other, agent",
    [pytest.param("ep", AGENT, id="an episode of the same id"), pytest.param("mem", SOURCE, id="another memory")],
)
async def test_the_failures_of_a_memory_do_not_count_against_another_record_of_its_text(monkeypatch, other, agent):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01,))
    monkeypatch.setattr(vector_backfill, "EMBED_BATCH", 1)
    async with _Store() as store:
        text = "a text two records have"
        (first,) = await _seed("mem", [text])
        (second,) = await _seed(other, [text], agent)
        assert (first == second) is (other == "ep")
        client = _install(monkeypatch)
        client.takes_down = lambda request: text in request and client.requests.count([text]) <= 3
        await vector_backfill.queue_vector_backfill("startup")
        await _through_the_outages(store, client)
        assert await _vector("memories", first) is None
        assert await _vector("episodes" if other == "ep" else "memories", second) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "falls_back",
    [
        pytest.param(lambda _outage: True, id="in every outage"),
        pytest.param(lambda outage: outage == 3, id="late in the last one"),
    ],
)
async def test_stores_that_fall_back_while_a_record_takes_the_backend_down_do_not_send_it_again(
    monkeypatch, falls_back
):
    """Each asks for a round from the start. The backend stays away past the first wait,
    so that a sweep with nothing left to send would be over before the store."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01,))
    async with _Store() as store:
        text = "a record too large for the machine"
        (row,) = await _seed("mem", [text])
        client = _install(monkeypatch)
        client.takes_down = lambda request: text in request
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        stored = []
        while client.down:
            assert client.outages <= 3, "the record was sent again"
            await _settle()  # the wait ends too early
            await store.drain()
            if falls_back(client.outages):
                late = await memory_handlers.do_store(AGENT, {"content": f"stored in outage {client.outages}"})
                assert late["embedded"] is False
                stored.append(late["id"])
            client.down = False
            await store.drain()
            await _settle()
            await store.drain()
        assert client.outages == 3
        assert stored and all([await _vector("memories", i) for i in stored])
        assert await _vector("memories", row) is None
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["remaining"], state["failed"]) == ("idle", 1, 1)
        assert store.queued_by == ["startup"]


@pytest.mark.asyncio
@pytest.mark.parametrize("requests_a_run", [2, 125])
async def test_a_record_that_failed_behind_anothers_request_is_not_taken_for_refused(monkeypatch, requests_a_run):
    """A request that times out can keep the backend busy into the next one, which then
    times out as well. That next one is the question, never another record."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.0,))
    monkeypatch.setattr(vector_backfill, "REQUEST_CAP", requests_a_run)
    async with _Store() as store:
        texts = _texts(7)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.holds_up = {texts[1], texts[5]}.intersection
        await vector_backfill.queue_vector_backfill("startup")
        for _ in range(12):
            await store.drain()
            await _settle()  # the wait, where the question was the request held up
        assert (await vector_backfill.state())["backfill"]["state"] == "idle"
        filled = {n for n, i in enumerate(ids) if await _vector("memories", i) is not None}
        assert filled == set(range(7)) - {1, 5}


@pytest.mark.asyncio
async def test_a_repair_that_begins_during_the_wait_keeps_what_the_sweep_knows_of_its_records(monkeypatch):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01,))
    async with _Store() as store:
        texts = _texts(4)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.takes_down = {texts[1]}.intersection
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        client.down = False
        await _settle()  # the wait, after which its row is back on the queue
        async with vector_backfill.repairing():
            await store.drain()
            assert await store.sweeps() == []
        await _settle()
        assert client.requests == [texts, QUESTION]
        assert await _through_the_outages(store, client) == [
            texts, QUESTION, QUESTION, texts[:1], *[texts[1:2], QUESTION, QUESTION] * 3, texts[2:3], texts[3:]
        ]
        assert [await _vector("memories", i) is not None for i in ids] == [True, False, True, True]


@pytest.mark.asyncio
async def test_the_question_that_ends_a_wait_does_not_start_the_back_off_again(monkeypatch):
    """A machine that can answer the question and no record is asked ever more rarely."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 3600.0))
    async with _Store() as store:
        texts = ["a record too large for the machine"]
        await _seed("mem", texts)
        client = _install(monkeypatch)
        client.takes_down = lambda request: request == texts
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        client.down = False
        await _settle()  # the first wait
        await store.drain()
        assert client.outages == 2
        resume = vector_backfill._resume_task
        await asyncio.wait({resume}, timeout=0.1)
        assert not resume.done(), "the second wait was as short as the first"


@pytest.mark.asyncio
async def test_a_recall_in_front_of_the_question_leaves_the_error_the_sweep_waits_for(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECALL_WAIT_SECS", 0.01)
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 3600.0))
    async with _Store() as store:
        await _seed("mem", ["a record to fill"])
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        sent = len(client.requests)
        with vector.recall_priority_scope():
            await _settle()  # the first wait
            await store.drain()
        assert len(client.requests) == sent, "the question went out in front of a recall"
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["last_error"]) == ("paused_backend", "the test backend is down")


@pytest.mark.asyncio
async def test_a_wait_ends_when_its_time_is_over(monkeypatch):
    async with _Store() as store:
        monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.4,))
        await _seed("mem", ["a record to fill"])
        _install(monkeypatch).down = True
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        began = time.monotonic()
        await vector_backfill._resume_task
        assert 0.3 < time.monotonic() - began < 1.2
        assert len(await store.sweeps()) == 1


@pytest.mark.asyncio
async def test_one_resume_waits_at_a_time_and_the_newest_wins(monkeypatch):
    async with _Store() as store:
        await _seed("mem", ["a record to fill"])
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        back_off = vector_backfill._resume_task
        assert back_off is not None and not back_off.done()
        client.down = False
        await _recall()
        assert back_off.cancelled(), "the back-off still waits beside the resume that replaced it"
        assert len(await store.sweeps()) == 1


# --------------------------------------------------------------------------------------
# how long the sweep remembers what failed
# --------------------------------------------------------------------------------------


async def _a_record_given_up_in_a_sweep_that_goes_on(store, monkeypatch) -> tuple[_Client, list[str], list[int]]:
    """Two records in a run, the first of them refused; the sweep has a third to go to."""
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 4)
    texts = ["a refused record", "another record", "a third record"]
    ids = await _seed("mem", texts)
    client = _install(monkeypatch)
    client.always_fail.add(texts[0])
    monkeypatch.setattr(vector_backfill, "EMBED_BATCH", 1)
    await vector_backfill.queue_vector_backfill("startup")
    await store.run_next()
    assert client.requests == [*[texts[:1], QUESTION] * 3, texts[1:2]]
    assert (await vector_backfill.state())["backfill"]["cursor"] == {"kind": "mem", "after_id": ids[1]}
    return client, texts, ids


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["startup", "store_fallback", "import", "merge", "repair"])
async def test_a_record_given_up_is_skipped_by_a_round_that_was_asked_for_and_sent_by_a_new_sweep(
    monkeypatch, trigger
):
    async with _Store() as store:
        client, texts, ids = await _a_record_given_up_in_a_sweep_that_goes_on(store, monkeypatch)
        assert await vector_backfill.queue_vector_backfill("store_fallback") is False
        await store.run_next()
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["cursor"]) == ("queued", {"kind": "mem", "after_id": 0})
        assert (state["done"], state["failed"]) == (2, 0), "the round counts the records it passes over itself"
        await store.drain()
        assert client.sent(texts[:1]) == texts[:1] * 3, "the round sent the record again"
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["done"], state["failed"], state["remaining"]) == ("idle", 2, 1, 1)

        client.always_fail.clear()
        assert await vector_backfill.queue_vector_backfill(trigger) is True
        await store.drain()
        assert await _vector("memories", ids[0]) is not None, "a new sweep left the record as well"


@pytest.mark.asyncio
async def test_a_record_given_up_joins_no_request_of_the_records_in_front_of_it(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 8)
    async with _Store() as store:
        texts = _texts(5)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.add(texts[1])
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        client.fail_once.add("the first record, edited")
        assert (await admin_handlers.do_update_memory(ids[0], "the first record, edited", AGENT))["ok"]
        sent = len(client.requests)
        await store.drain()
        assert client.requests[sent:] == [*([text] for text in texts[2:4]), texts[4:], ["the first record, edited"]]
        assert [await _vector("memories", i) is not None for i in ids] == [True, False, True, True, True]


@pytest.mark.asyncio
async def test_a_record_edited_after_it_was_given_up_is_sent_again(monkeypatch):
    async with _Store() as store:
        client, _texts_, ids = await _a_record_given_up_in_a_sweep_that_goes_on(store, monkeypatch)
        client.fail_once.add("the record, edited")
        assert (await admin_handlers.do_update_memory(ids[0], "the record, edited", AGENT))["ok"]
        assert await _vector("memories", ids[0]) is None
        await store.drain()
        assert await _vector("memories", ids[0]) is not None
        assert store.queued_by == ["startup"]


@pytest.mark.asyncio
async def test_a_sweep_asked_for_as_the_last_run_ended_does_not_send_a_record_given_up(monkeypatch):
    """It carries the ended sweep on, for the record of the store that fell back."""
    async with _Store() as store:
        client, texts, _ids = await _a_record_given_up_in_a_sweep_that_goes_on(store, monkeypatch)
        run, late = vector_backfill.backfill, []

        async def a_store_falls_back_as_the_run_returns(payload):
            outcome = await run(payload)
            if not late:
                client.down = True
                late.append((await memory_handlers.do_store(AGENT, {"content": "stored as the run ended"}))["id"])
                client.down = False
            return outcome

        monkeypatch.setattr(vector_backfill, "backfill", a_store_falls_back_as_the_run_returns)
        await store.drain()
        assert store.queued_by == ["startup", "requeue"]
        assert await _vector("memories", late[0]) is not None
        assert client.sent(texts[:1]) == texts[:1] * 3


@pytest.mark.asyncio
async def test_a_stop_forgets_what_failed(monkeypatch):
    """The sweep's row stays for the next start, which asks it for a round."""
    async with _Store() as store:
        client, texts, ids = await _a_record_given_up_in_a_sweep_that_goes_on(store, monkeypatch)
        client.always_fail.clear()
        vector_backfill.stop()  # the server's shutdown, then the next start in this process
        assert await vector_backfill.queue_vector_backfill("startup") is False
        await store.drain()
        assert await _vector("memories", ids[0]) is not None
        assert client.sent(texts[:1]) == texts[:1] * 4


@pytest.mark.asyncio
async def test_a_record_that_took_its_vector_is_not_remembered_as_failed(monkeypatch):
    async with _Store() as store:
        texts = _texts(8)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.fail_once.add(texts[0])
        embed = client.embed

        async def a_repair_clears_the_first_vectors(request):
            if request == texts[4:]:
                async with database.transaction() as db:
                    await db.execute("UPDATE memories SET embedding = NULL WHERE id <= ?", (ids[3],))
                assert await vector_backfill.queue_vector_backfill("repair") is False
            return await embed(request)

        monkeypatch.setattr(client, "embed", a_repair_clears_the_first_vectors)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.requests == [texts[:4], QUESTION, *([text] for text in texts[:4]), texts[4:], texts[:4]]
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [False, True])
async def test_a_record_edited_or_deleted_while_its_request_failed_is_not_sent_as_it_was(monkeypatch, deleted):
    async with _Store() as store:
        texts = ["a refused record", "another record"]
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.always_fail.add(texts[0])
        embed = client.embed

        async def changed_meanwhile(request):
            if request == texts[:1]:
                if deleted:
                    assert (await admin_handlers.do_delete_memory(ids[0], AGENT))["ok"]
                else:
                    assert (await admin_handlers.do_update_memory(ids[0], "the record, edited", AGENT))["ok"]
            return await embed(request)

        monkeypatch.setattr(client, "embed", changed_meanwhile)
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.requests.count(texts[:1]) == 1
        assert await _vector("memories", ids[1]) is not None
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["remaining"], state["failed"]) == ("idle", 0, 0)


@pytest.mark.asyncio
async def test_a_run_that_fails_unexpectedly_says_so_and_leaves_its_row_to_the_retry(monkeypatch):
    async with _Store() as store:
        await _seed("mem", ["a record to fill"])
        _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")

        async def unreadable(*_args):
            raise RuntimeError("the page could not be read")

        monkeypatch.setattr(vector_backfill, "_page", unreadable)
        _task_id, _agent, payload, _created = (await store.rows())[0]
        with pytest.raises(RuntimeError):
            await vector_backfill.backfill(json.loads(payload))
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["last_error"]) == ("queued", "RuntimeError: the page could not be read")


# --------------------------------------------------------------------------------------
# configurations that keep no local memory vector
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_remote_search_without_local_blobs_fills_episodes_only(monkeypatch):
    monkeypatch.setattr(config, "VECTOR_SEARCH_MODE", "remote")
    monkeypatch.setattr(config, "STORE_BLOB", False)
    async with _Store() as store:
        mem_ids = await _seed("mem", _texts(2, "memory"))
        ep_ids = await _seed("ep", _texts(2, "episode"))
        client = _install(monkeypatch)
        state = (await vector_backfill.state())["backfill"]
        assert state["remaining"] == 2, "a memory's resting NULL was counted as owed"
        assert await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert client.sent(_texts(2, "memory")) == []
        assert [await _vector("memories", i) for i in mem_ids] == [None, None]
        assert all([await _vector("episodes", i) for i in ep_ids])


@pytest.mark.asyncio
async def test_a_sweep_queued_before_memories_stopped_keeping_a_vector_goes_on_to_the_episodes(monkeypatch):
    async with _Store() as store:
        await _seed("mem", _texts(2, "memory"))
        episodes = _texts(2, "episode")
        ep_ids = await _seed("ep", episodes)
        client = _install(monkeypatch)
        assert await vector_backfill.queue_vector_backfill("startup")
        monkeypatch.setattr(config, "VECTOR_SEARCH_MODE", "remote")
        monkeypatch.setattr(config, "STORE_BLOB", False)
        await store.drain()
        assert client.requests == [episodes]
        assert all([await _vector("episodes", i) for i in ep_ids])


@pytest.mark.asyncio
async def test_remote_search_with_local_blobs_fills_the_local_rows_and_pushes_nothing(monkeypatch):
    monkeypatch.setattr(config, "VECTOR_SEARCH_MODE", "remote")
    monkeypatch.setattr(config, "STORE_BLOB", True)

    class _Http:
        posts = []

        async def post(self, url, **kwargs):
            self.posts.append(url)
            raise AssertionError("the sweep reached the remote index")

    async with _Store() as store:
        ids = await _seed("mem", _texts(2))
        client = _install(monkeypatch)
        client._http_url = "http://127.0.0.1:9/embed"
        client._client = _Http()
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])
        assert _Http.posts == []


# --------------------------------------------------------------------------------------
# the paths that leave a record without a vector
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_store_or_an_archive_that_fell_back_queues_one_sweep(monkeypatch):
    async with _Store() as store:
        client = _install(monkeypatch)
        assert (await memory_handlers.do_store(AGENT, {"content": "stored while up"}))["embedded"] is True
        assert await store.sweeps() == []
        client.down = True
        assert (await memory_handlers.do_store(AGENT, {"content": "stored while down"}))["embedded"] is False
        assert (store.queued_by, len(await store.sweeps())) == (["store_fallback"], 1)
        await memory_handlers.do_store(AGENT, {"content": "also stored while down"})
        assert len(await store.sweeps()) == 1, "a second sweep was queued beside the first"

    async with _Store() as store:
        client = _install(monkeypatch)
        client.down = True
        assert (await memory_handlers.do_archive_episode(AGENT, [], summary="archived while down"))["ok"]
        assert (store.queued_by, len(await store.sweeps())) == (["store_fallback"], 1)


@pytest.mark.asyncio
async def test_a_write_that_got_its_vector_queues_nothing_for_the_records_that_have_none(monkeypatch):
    """A write asks for a sweep on its own record's account only. Records without a
    vector are there throughout, so a write that asked anyway would queue one."""
    async with _Store() as store:
        await _seed("mem", ["a memory without a vector"])
        await _seed("ep", ["an episode without a vector"])
        _install(monkeypatch)
        stored = await memory_handlers.do_store(AGENT, {"content": "stored while up"})
        assert stored["embedded"] is True
        assert store.queued_by == []
        assert (await memory_handlers.do_archive_episode(AGENT, [], summary="archived while up"))["ok"]
        assert store.queued_by == []
        assert (await admin_handlers.do_update_memory(stored["id"], "edited while up", AGENT))["ok"]
        assert store.queued_by == []


@pytest.mark.asyncio
async def test_an_edit_that_fell_back_behind_the_cursor_is_filled_by_another_round(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 2)
    async with _Store() as store:
        ids = await _seed("mem", ["one record", "two record", "three record"])
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        assert await _vector("memories", ids[0]) is not None
        client.fail_once.add("one record edited")
        assert (await admin_handlers.do_update_memory(ids[0], "one record edited", AGENT))["ok"]
        assert await _vector("memories", ids[0]) is None
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_delete_lowers_what_is_left_and_never_what_was_done(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 1)
    async with _Store() as store:
        ids = await _seed("mem", _texts(3))
        _install(monkeypatch)
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["done"], state["remaining"], state["total"]) == ("idle", 0, 3, 3)
        assert (await admin_handlers.do_delete_memory(ids[2], AGENT))["ok"]
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["done"], state["remaining"], state["total"]) == ("queued", 1, 1, 2)
        assert state["cursor"] == {"kind": "mem", "after_id": ids[0]}


@pytest.mark.asyncio
async def test_a_short_record_deep_check_deletes_is_no_longer_owed(monkeypatch):
    async with _Store() as store:
        ids = await _seed("mem", ["ok", "a record long enough to keep"])
        _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        result = await maintenance_handlers.do_deep_check(AGENT, fix=True, checks=["short_content"])
        assert result["results"]["short_content"]["fixed"] == 1
        assert (await vector_backfill.state())["backfill"]["remaining"] == 1
        await store.drain()
        assert not await _exists("memories", ids[0])
        assert await _vector("memories", ids[1]) is not None


@pytest.mark.asyncio
async def test_a_merge_queues_the_fill_and_its_preview_does_not(monkeypatch):
    async with _Store() as store:
        await _seed("mem", ["a record to merge"], agent=SOURCE)
        _install(monkeypatch)
        assert (await admin_handlers.do_merge_memories(SOURCE, AGENT, dry_run=True))["ok"]
        assert await store.sweeps() == []
        merged = await admin_handlers.do_merge_memories(SOURCE, AGENT)
        assert merged["merged_memories"] == 1
        assert (store.queued_by, len(await store.sweeps())) == (["merge"], 1)


@pytest.mark.asyncio
async def test_an_import_queues_the_fill_and_its_preview_does_not(monkeypatch, tmp_path):
    async with _Store() as store:
        # A record already owed a vector, so the preview is refused by being a
        # preview and not by there being nothing to fill.
        await _seed("mem", ["a record stored before the import"])
        _install(monkeypatch)
        path = tmp_path / "records.jsonl"
        path.write_text(
            json.dumps({"_type": "memory", "agent_id": AGENT, "content": "an imported record"}) + "\n"
        )
        preview = await admin_handlers.do_import_memories(str(path), target_agent_id=AGENT, dry_run=True)
        assert preview["ok"] and preview["imported_memories"] == 1
        assert await store.sweeps() == []
        imported = await admin_handlers.do_import_memories(str(path), target_agent_id=AGENT)
        assert imported["ok"] and imported["imported_memories"] == 1
        assert (store.queued_by, len(await store.sweeps())) == (["import"], 1)


@pytest.mark.asyncio
async def test_a_move_an_agent_wipe_and_an_export_leave_the_sweep_queued(monkeypatch, tmp_path):
    async with _Store() as store:
        await _seed("mem", ["the source's record"], agent=SOURCE)
        await _seed("mem", ["the target's record"])
        _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        (row,) = await store.rows()
        assert row[1] == "", "the sweep belongs to an agent, and that agent's deletion takes it"

        moved = await admin_handlers.do_merge_memories(SOURCE, AGENT, mode="move")
        assert moved["source_deleted"]["deleted_pending_tasks"] == 0
        out = tmp_path / "export.jsonl"
        assert (await admin_handlers.do_export_memories(AGENT, str(out)))["ok"]
        assert vector_backfill.TASK_TYPE not in out.read_text()
        assert (await admin_handlers.do_delete_agent_data(AGENT))["ok"]
        assert [r[0] for r in await store.rows()] == [row[0]]


# --------------------------------------------------------------------------------------
# the queue, the state the route reports, the server's start and stop
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_sweep_at_a_time_and_nothing_when_every_record_has_its_vector(monkeypatch):
    async with _Store() as store:
        _install(monkeypatch)
        assert await vector_backfill.queue_vector_backfill("startup") is False, "queued with nothing to fill"
        monkeypatch.setattr(vector, "_embedding_client", None)
        await _seed("mem", _texts(2))
        assert await vector_backfill.queue_vector_backfill("startup") is False, "queued without a client"
        _install(monkeypatch)
        queued = await asyncio.gather(
            vector_backfill.queue_vector_backfill("startup"), vector_backfill.queue_vector_backfill("merge")
        )
        assert sorted(queued) == [False, True], "two callers at once queued two sweeps"
        generation = database.write_generation()
        assert await vector_backfill.queue_vector_backfill("import") is False
        assert database.write_generation() == generation, "a look at the queue threw the recall's counts away"
        assert await store.sweeps() == [
            {"kind": "mem", "after_id": 0, "scope": "null", "done_written": 0, "failed": 0}
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["client", "queue"])
async def test_nothing_is_asked_of_the_store_without_a_client_or_a_queue(monkeypatch, missing):
    """A store of such a server would otherwise take the write lock a second time."""
    async with _Store() as store:
        await _seed("mem", _texts(2))
        _install(monkeypatch)
        if missing == "client":
            monkeypatch.setattr(vector, "_embedding_client", None)
        else:
            tasks._task_queue = None
        asked = []

        def look(**_kwargs):
            asked.append(1)
            return database.transaction()

        monkeypatch.setattr(vector_backfill, "transaction", look)
        assert await vector_backfill.queue_vector_backfill("startup") is False
        assert asked == []
        assert await store.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["the queue refuses it", "the queue has gone"])
async def test_a_sweep_that_cannot_be_queued_is_not_reported_as_queued(monkeypatch, why):
    async with _Store() as store:
        await _seed("mem", _texts(2))
        _install(monkeypatch)
        count = vector_backfill._missing

        async def refuse(*_args):
            raise RuntimeError("the queue is full")

        async def count_as_the_queue_goes(db, kinds):
            tasks._task_queue = None
            return await count(db, kinds)

        if why == "the queue refuses it":
            monkeypatch.setattr(store.queue, "enqueue", refuse)
        else:
            monkeypatch.setattr(vector_backfill, "_missing", count_as_the_queue_goes)
        assert await vector_backfill.queue_vector_backfill("startup") is False


@pytest.mark.asyncio
async def test_a_continuation_that_cannot_be_queued_does_not_fail_the_run(monkeypatch):
    """What the run filled stays filled, and the next write that falls back starts a sweep."""
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 2)
    async with _Store() as store:
        ids = await _seed("mem", _texts(3))
        _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")

        async def refuse(*_args):
            raise RuntimeError("the queue is full")

        monkeypatch.setattr(store.queue, "enqueue", refuse)
        assert "stopped at the record cap" in await store.run_next()
        assert [await _vector("memories", i) is not None for i in ids] == [True, True, False]
        assert (await vector_backfill.state())["backfill"]["state"] == "idle"


@pytest.mark.asyncio
async def test_a_write_that_falls_back_while_the_last_run_ends_is_still_filled(monkeypatch):
    """Between the run's return and the queue deleting its row, a store falls back."""
    async with _Store() as store:
        await _seed("mem", ["a record stored before the start"])
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        run = vector_backfill.backfill
        late = []

        async def a_store_falls_back_as_the_run_returns(payload):
            outcome = await run(payload)
            if not late:
                client.down = True
                stored = await memory_handlers.do_store(AGENT, {"content": "stored as the run ended"})
                client.down = False
                assert stored["embedded"] is False
                late.append(stored["id"])
            return outcome

        monkeypatch.setattr(vector_backfill, "backfill", a_store_falls_back_as_the_run_returns)
        await store.drain()
        assert await _vector("memories", late[0]) is not None, "the record stored as the run ended was not filled"
        assert await store.sweeps() == []
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["remaining"]) == ("idle", 0)


@pytest.mark.asyncio
async def test_a_write_that_sees_the_row_as_the_queue_deletes_it_is_still_filled(monkeypatch):
    """The store has read that the sweep's row is there; the queue deletes the row before
    the store acts on what it read."""
    async with _Store() as store:
        await _seed("mem", ["a record stored before the start"])
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        ((task_id, _agent, payload, _created),) = await store.rows()
        assert "swept" in await vector_backfill.backfill(json.loads(payload))

        look, seen, go_on = vector_backfill._pending, asyncio.Event(), asyncio.Event()

        async def look_and_wait(db):
            found = await look(db)
            seen.set()
            await go_on.wait()
            return found

        monkeypatch.setattr(vector_backfill, "_pending", look_and_wait)
        client.down = True
        late = asyncio.create_task(memory_handlers.do_store(AGENT, {"content": "stored as the row went"}))
        await asyncio.wait_for(seen.wait(), 5)

        async def the_queue_ends_the_run():
            await store.queue._delete_task(task_id)
            await vector_backfill.after_run()

        ending = asyncio.create_task(the_queue_ends_the_run())
        await asyncio.wait({ending}, timeout=0.3)
        go_on.set()
        stored = await asyncio.wait_for(late, 5)
        await asyncio.wait_for(ending, 5)
        assert stored["embedded"] is False
        client.down = False
        await store.drain()
        assert await _vector("memories", stored["id"]) is not None, "no sweep came for the record"
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["remaining"]) == ("idle", 0)


@pytest.mark.asyncio
async def test_a_write_that_falls_back_while_the_run_counts_what_is_left_is_still_filled(monkeypatch):
    async with _Store() as store:
        await _seed("mem", ["a record stored before the start"])
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        count = vector_backfill._missing
        late = []

        async def a_store_falls_back_during_the_count(db, kinds):
            left = await count(db, kinds)
            if vector_backfill.progress.running and not late:
                client.down = True
                stored = await memory_handlers.do_store(AGENT, {"content": "stored during the count"})
                client.down = False
                assert stored["embedded"] is False and left == 0
                late.append(stored["id"])
            return left

        monkeypatch.setattr(vector_backfill, "_missing", a_store_falls_back_during_the_count)
        await store.drain()
        assert await _vector("memories", late[0]) is not None, "no sweep came for the record"
        assert await store.sweeps() == []
        assert client.requests == [["a record stored before the start"], ["stored during the count"]]


@pytest.mark.asyncio
async def test_a_write_that_falls_back_while_another_caller_finds_nothing_missing_is_still_filled(monkeypatch):
    async with _Store() as store:
        client = _install(monkeypatch)
        count, counted, go_on = vector_backfill._missing, asyncio.Event(), asyncio.Event()

        async def count_and_wait(db, kinds):
            left = await count(db, kinds)
            counted.set()
            await go_on.wait()
            return left

        monkeypatch.setattr(vector_backfill, "_missing", count_and_wait)
        other = asyncio.create_task(vector_backfill.queue_vector_backfill("import"))
        await asyncio.wait_for(counted.wait(), 5)
        client.down = True
        late = asyncio.create_task(memory_handlers.do_store(AGENT, {"content": "stored meanwhile"}))
        await asyncio.wait({late}, timeout=0.3)
        go_on.set()
        assert await asyncio.wait_for(other, 5) is False
        assert (await asyncio.wait_for(late, 5))["embedded"] is False
        assert (store.queued_by, len(await store.sweeps())) == (["store_fallback"], 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("on_its_way_back", [False, True])
async def test_a_write_that_falls_back_while_the_sweep_parks_queues_no_second_sweep(monkeypatch, on_its_way_back):
    """The run parks and its row goes while the caller waits for the write lock: no row
    is left to see, and the sweep is still there, or waits behind the caller to queue
    its row again."""
    async with _Store() as store:
        texts = _texts(3)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        ((task_id, _agent, payload, _created),) = await store.rows()
        repair = vector_backfill.repairing()
        async with database.transaction() as db:
            caller = asyncio.create_task(vector_backfill.queue_vector_backfill("store_fallback"))
            await asyncio.sleep(0.05)
            assert not caller.done(), "the caller did not wait for the write lock"
            await repair.__aenter__()
            assert "carries on" in await vector_backfill.backfill(json.loads(payload))
            await db.execute("DELETE FROM pending_memory_tasks WHERE id = ?", (task_id,))
            if on_its_way_back:
                await repair.__aexit__(None, None, None)
                await asyncio.sleep(0.05)
        assert await asyncio.wait_for(caller, 5) is False
        if not on_its_way_back:
            assert await store.sweeps() == []
            await repair.__aexit__(None, None, None)
        await _settle()
        assert (store.queued_by, len(await store.sweeps())) == (["startup"], 1), "a second sweep beside the parked one"
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])
        assert client.requests == [texts]


@pytest.mark.asyncio
async def test_a_write_whose_look_at_the_queue_fails_still_gets_its_round(monkeypatch):
    monkeypatch.setattr(vector_backfill, "RECORD_CAP", 2)
    async with _Store() as store:
        ids = await _seed("mem", ["one record", "two record", "three record"])
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        await store.run_next()
        look = vector_backfill._pending

        async def locked(_db):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(vector_backfill, "_pending", locked)
        assert await vector_backfill.queue_vector_backfill("repair") is False
        client.fail_once.add("one record edited")
        assert (await admin_handlers.do_update_memory(ids[0], "one record edited", AGENT))["ok"]
        monkeypatch.setattr(vector_backfill, "_pending", look)
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_write_that_falls_back_before_the_queue_gives_the_sweep_up_is_still_filled(monkeypatch):
    monkeypatch.setattr(tasks, "TASK_RETRY_DELAY", 0)
    async with _Store() as store:
        await _seed("mem", ["a record stored before the start"])
        client = _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        page, failures, late = vector_backfill._page, [], []

        async def unreadable_until_given_up(*args):
            if len(failures) == tasks.TASK_MAX_RETRIES:
                return await page(*args)
            failures.append(1)
            if not late:
                client.down = True
                late.append((await memory_handlers.do_store(AGENT, {"content": "stored between retries"}))["id"])
                client.down = False
            raise RuntimeError("the page could not be read")

        monkeypatch.setattr(vector_backfill, "_page", unreadable_until_given_up)
        await store.drain()
        assert len(failures) == tasks.TASK_MAX_RETRIES
        assert await _vector("memories", late[0]) is not None, "the request went with the discarded row"


@pytest.mark.asyncio
async def test_another_task_the_queue_gives_up_on_queues_no_sweep(monkeypatch):
    """The round a caller asked for is the sweep's to make once its own row is gone."""
    monkeypatch.setattr(tasks, "TASK_RETRY_DELAY", 0)
    failures = []

    async def fails(_payload):
        failures.append(1)
        raise RuntimeError("the blocks could not be built")

    monkeypatch.setattr(blocks, "build_blocks", fails)
    async with _Store() as store:
        await _seed("mem", ["a record without a vector"])
        _install(monkeypatch)
        monkeypatch.setattr(vector_backfill, "_rescan_wanted", True)
        await store.queue.enqueue(blocks.TASK_TYPE, "", {})
        await store.drain()
        assert len(failures) == tasks.TASK_MAX_RETRIES
        assert store.queued_by == []


@pytest.mark.asyncio
async def test_a_pause_does_not_drop_the_sweep(monkeypatch):
    async with _Store() as store:
        ids = await _seed("mem", _texts(2))
        _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        session.pause_for(session.TRANSPORT_KEY, False, 600)
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_task_no_version_here_knows_is_discarded_and_not_run_as_a_sweep(monkeypatch):
    async with _Store() as store:
        ids = await _seed("mem", _texts(2))
        _install(monkeypatch)
        for unknown in ("a later version's task", "one more, of another version"):
            await store.queue.enqueue(unknown, "", vector_backfill._payload("mem", 0))
        await store.drain()
        assert [await _vector("memories", i) for i in ids] == [None, None]


@pytest.mark.asyncio
async def test_a_queue_that_does_not_know_the_task_discards_it(monkeypatch):
    """What a version without this task does with a row this one left: drops it."""
    async with _Store() as store:
        await _seed("mem", _texts(2))
        _install(monkeypatch)
        await vector_backfill.queue_vector_backfill("startup")
        monkeypatch.setattr(vector_backfill, "TASK_TYPE", "a task this version does not know")
        await store.drain()
        assert await store.rows("backfill_vectors") == []


@pytest.mark.asyncio
async def test_the_state_says_disabled_without_a_client_or_a_queue(monkeypatch):
    async with _Store() as store:
        await _seed("mem", _texts(2))
        state = await vector_backfill.state()
        assert (state["backfill"]["state"], state["backfill"]["cursor"]) == ("disabled", None)
        assert state["backfill"]["remaining"] == 0, "rows a configuration never fills were counted as owed"
        _install(monkeypatch)
        assert (await vector_backfill.state())["backfill"]["state"] == "idle"
        assert await vector_backfill.queue_vector_backfill("startup")
        tasks._task_queue = None
        try:
            state = (await vector_backfill.state())["backfill"]
            assert (state["state"], state["cursor"]) == ("disabled", {"kind": "mem", "after_id": 0})
        finally:
            tasks._task_queue = store.queue


@pytest.mark.asyncio
async def test_the_state_says_running_while_a_run_fills(monkeypatch):
    async with _Store() as store:
        texts = _texts(2)
        await _seed("mem", texts)
        client = _install(monkeypatch)
        client.gated = set(texts)
        await vector_backfill.queue_vector_backfill("startup")
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["cursor"]) == ("queued", {"kind": "mem", "after_id": 0})
        assert (state["done"], state["failed"], state["total"]) == (0, 0, 2)
        run = asyncio.create_task(store.run_next())
        await asyncio.wait_for(client.reached.wait(), 5)
        state = await vector_backfill.state()
        assert state["backfill"]["state"] == "running"
        # The sweep holds the lock it shares with a repair while it writes a chunk;
        # that is not a repair.
        assert state["repair_busy"] is False
        entered, leave = asyncio.Event(), asyncio.Event()

        async def repair():
            async with vector_backfill.repairing():
                entered.set()
                await leave.wait()

        waiting = asyncio.create_task(repair())
        await asyncio.sleep(0)
        assert not entered.is_set(), "the repair did not wait for the chunk"
        assert (await vector_backfill.state())["repair_busy"] is True, "a repair waiting for the chunk is running"
        client.gate.set()
        await asyncio.wait_for(entered.wait(), 5)
        leave.set()
        await asyncio.wait_for(waiting, 5)
        assert (await vector_backfill.state())["repair_busy"] is False
        await asyncio.wait_for(run, 5)
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["done"], state["remaining"], state["cursor"]) == ("idle", 2, 0, None)


class _MainClient:
    async def initialize(self):
        pass

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_the_server_queues_the_sweep_at_startup_and_lets_a_parked_one_go_at_shutdown(monkeypatch):
    from cpersona import block_index, known_stores, server, vector_index

    monkeypatch.setenv("CPERSONA_TRANSPORT", "streamable-http")
    monkeypatch.setenv("CPERSONA_AUTH_TOKEN", "t")
    monkeypatch.setattr(config, "BLOCK_RETRIEVAL_ENABLED", False)
    order = []

    async def queue_spy(trigger):
        order.append(("queue", trigger, tasks._task_queue is not None))
        return False

    def stop_spy():
        order.append(("stop",))

    async def serving():
        order.append(("serving",))

    async def nothing(*_a, **_k):
        return None

    async def queue_stop(self):
        order.append(("queue stopped",))

    monkeypatch.setattr(vector_backfill, "queue_vector_backfill", queue_spy)
    monkeypatch.setattr(vector_backfill, "stop", stop_spy)
    monkeypatch.setattr(server, "_run_http_server", serving)
    monkeypatch.setattr(server, "init_db", nothing)
    monkeypatch.setattr(server, "close_db", nothing)
    monkeypatch.setattr(server, "install_mgp_validation_filter", lambda: None)
    monkeypatch.setattr(server, "_log_vector_fallback_trade", lambda: None)
    monkeypatch.setattr(server, "_schedule_startup_calibration", lambda: None)
    monkeypatch.setattr(tasks.MemoryTaskQueue, "start", nothing)
    monkeypatch.setattr(tasks.MemoryTaskQueue, "stop", queue_stop)
    monkeypatch.setattr(server.blocks, "queue_backfill", nothing)
    monkeypatch.setattr(block_index, "on_startup", nothing)
    monkeypatch.setattr(vector_index, "on_startup", nothing)
    monkeypatch.setattr(known_stores, "remember", lambda *_a, **_k: None)
    monkeypatch.setattr(vector, "build_embedding_client", lambda: _MainClient())
    monkeypatch.setattr(server.generation, "refresh", nothing)
    monkeypatch.setattr(tasks, "_task_queue", tasks._task_queue)
    monkeypatch.setattr(vector, "_embedding_client", vector._embedding_client)

    await server.main()
    # Let go after the queue stops: a run the queue finishes while it stops may park.
    assert order == [("queue", "startup", True), ("serving",), ("queue stopped",), ("stop",)]


@pytest.mark.asyncio
async def test_the_shutdown_leaves_nothing_the_next_start_reads(monkeypatch):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (3600.0, 7200.0))
    async with _Store() as store:
        texts = _texts(3)
        await _seed("mem", texts)
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        assert (await vector_backfill.state())["backfill"]["state"] == "paused_backend"

        client.unanswered = False
        vector_backfill.stop()  # the server's shutdown, then the next start in this process
        state = (await vector_backfill.state())["backfill"]
        assert (state["state"], state["last_error"]) == ("idle", None)
        delays = []
        monkeypatch.setattr(vector_backfill, "_schedule_resume", delays.append)
        assert await vector_backfill.queue_vector_backfill("startup") is True, "the next start found the last sweep"
        await store.drain()
        assert delays == [3600.0], "the next start carried on the last one's back-off"
        assert client.requests == [texts, QUESTION] * 2, "the next start carried on the last one's failure"


@pytest.mark.asyncio
async def test_a_sweep_the_next_start_carries_on_starts_the_back_off_from_its_first_wait(monkeypatch):
    """Stopped with the sweep's row on the queue: the next start in this process queues no
    new sweep, and carries this one on."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.01, 7200.0))
    async with _Store() as store:
        await _seed("mem", _texts(3))
        client = _install(monkeypatch)
        client.down = True
        await vector_backfill.queue_vector_backfill("startup")
        await store.drain()
        await _settle()  # the first wait, after which the row is back on the queue
        assert len(await store.sweeps()) == 1

        client.unanswered = False
        vector_backfill.stop()  # the server's shutdown, then the next start in this process
        delays = []
        monkeypatch.setattr(vector_backfill, "_schedule_resume", delays.append)
        assert await vector_backfill.queue_vector_backfill("startup") is False
        await store.drain()
        assert delays == [0.01], "the next start carried on the last one's back-off"


def test_a_new_process_starts_from_what_the_reset_between_tests_leaves():
    """The suite resets this module before each test, so a wrong starting value would
    show in no other test."""
    spec = importlib.util.spec_from_file_location("a_new_process", vector_backfill.__file__)
    fresh = importlib.util.module_from_spec(spec)
    sys.modules["a_new_process"] = fresh  # where its dataclasses look themselves up
    try:
        spec.loader.exec_module(fresh)
        vector_backfill._reset()
        for name in (
            "_claimed", "_repairs", "_backoff_step", "_rescan_wanted", "_parked", "_parked_for", "_resume_task",
            "_failed", "_unanswered", "_after_hold",
        ):
            assert getattr(fresh, name) == getattr(vector_backfill, name), name
        assert dataclasses.asdict(fresh.progress) == dataclasses.asdict(vector_backfill.progress) == {
            "running": False, "scope": "null", "cursor_kind": None, "cursor_after_id": 0,
            "done_written": 0, "failed": 0, "last_error": None, "updated_at": None,
        }
    finally:
        del sys.modules["a_new_process"]


def test_a_repair_meets_the_sweep_on_a_second_event_loop_as_on_the_first():
    """A host that runs the server on one event loop after another, in one process."""

    async def contend():
        holding, release = asyncio.Event(), asyncio.Event()

        async def first():
            async with vector_backfill.repairing():
                holding.set()
                await release.wait()

        async def second():
            async with vector_backfill.repairing():
                pass

        held = asyncio.create_task(first())
        await holding.wait()
        waiting = asyncio.create_task(second())
        await asyncio.sleep(0)  # waits on the lock, which binds it to this loop
        release.set()
        await asyncio.wait_for(asyncio.gather(held, waiting), 5)

    asyncio.run(contend())
    asyncio.run(contend())
