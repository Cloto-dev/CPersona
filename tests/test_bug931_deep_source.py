"""bug-931: a stored source nested deeper than Python's recursion limit.

SQLite's json_valid() accepts nesting up to 1000 levels, and the store path
does not write a source that deep, but a row written by direct SQL or by
another writer can hold one. On Python 3.11 json.loads raises RecursionError on
it rather than JSONDecodeError, so every read that parsed the source with a
guard for decode errors alone failed outright on that row: a recall that
reached it, a listing of the agent's memories, and a store whose text matched
it. From Python 3.12 json.loads reads 1000 levels, so there the parse is made
to raise for this one value as 3.11's does, and the guards are exercised on
every interpreter the suite runs on.
"""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from cpersona import admin_handlers, memory_handlers, session
from cpersona.database import get_db

AGENT = "b931.agent"
DEPTH = 1000
DEEP = '{"a":' * DEPTH + "1" + "}" * DEPTH
CONTENT = "the kettle on the windowsill boils over every morning"


def _deep_is_unreadable(monkeypatch) -> None:
    """Make json.loads fail on DEEP the way Python 3.11's does, wherever it does not already."""
    try:
        json.loads(DEEP)
    except RecursionError:
        return
    real = json.loads

    def loads(s, *args, **kwargs):
        if s == DEEP:
            raise RecursionError("maximum recursion depth exceeded while decoding a JSON object from a unicode string")
        return real(s, *args, **kwargs)

    monkeypatch.setattr(json, "loads", loads)


@pytest_asyncio.fixture
async def deep_row(monkeypatch):
    session.reset_pauses_for_tests()
    db = await get_db()
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (AGENT,))
    await db.commit()
    # The row is only interesting if SQLite calls it valid and json.loads cannot read it.
    _deep_is_unreadable(monkeypatch)
    with pytest.raises(RecursionError):
        json.loads(DEEP)
    assert (await db.execute_fetchall("SELECT json_valid(?)", (DEEP,)))[0][0] == 1
    cur = await db.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp) VALUES (?, ?, ?, ?)",
        (AGENT, CONTENT, DEEP, "2026-12-01T00:00:00+00:00"),
    )
    await db.commit()
    yield db, cur.lastrowid
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (AGENT,))
    await db.commit()


@pytest.mark.asyncio
async def test_a_recall_that_reaches_the_row_answers_with_an_empty_source(deep_row):
    _, row_id = deep_row
    result = await memory_handlers.do_recall(AGENT, "kettle windowsill", 5)
    found = [m for m in result["messages"] if m.get("content") == CONTENT]
    # The row is returned like any other with a source nobody can read, rather
    # than the whole recall failing for every query that reaches it.
    assert found, result
    assert found[0]["source"] == {}, found[0]


@pytest.mark.asyncio
async def test_get_contents_returns_the_row_with_an_empty_source(deep_row):
    _, row_id = deep_row
    result = await memory_handlers.do_get_contents(AGENT, [f"mem:{row_id}"])
    items = result["items"]
    assert [i["content"] for i in items] == [CONTENT], result
    assert items[0]["source"] == {}, items[0]


@pytest.mark.asyncio
async def test_listing_the_agent_lists_the_row_with_an_empty_source(deep_row):
    _, row_id = deep_row
    result = await admin_handlers.do_list_memories(AGENT, 10)
    rows = [m for m in result["memories"] if m["id"] == row_id]
    assert rows and rows[0]["source"] == {}, result


@pytest.mark.asyncio
async def test_a_store_of_the_same_text_is_answered_as_for_an_unreadable_source(deep_row):
    db, row_id = deep_row
    # The control: the same text stored under another agent whose copy holds a
    # source that does not parse at all. Both copies declare no readable source
    # id, so both writes must get the same answer, and neither may raise.
    control = "b931.control"
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (control,))
    await db.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp) VALUES (?, ?, ?, ?)",
        (control, CONTENT, "{not json", "2026-12-01T00:00:00+00:00"),
    )
    await db.commit()
    try:
        expected = await memory_handlers.do_store(control, {"content": CONTENT})
        result = await memory_handlers.do_store(AGENT, {"content": CONTENT})
        assert (result.get("result"), result.get("reason")) == (
            expected.get("result"),
            expected.get("reason"),
        ), (result, expected)
        assert result.get("id") == row_id, result
        count = await db.execute_fetchall("SELECT COUNT(*) FROM memories WHERE agent_id = ?", (AGENT,))
        assert count[0][0] == 1
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (control,))
        await db.commit()
