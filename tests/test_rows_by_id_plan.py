"""The reads that hydrate a recall's rows by id go through the primary key.

`reconstruct` and the excerpt reader fetch the rows they quote with
``WHERE agent_id = ? AND id IN (...)``. With no table statistics -- which is how
the server runs -- SQLite answers four or more ids of that shape by walking every
row of the agent through an index that leads with agent_id, and for the stored
text that index holds the text itself. The statement these reads share writes the
agent term with a unary plus, so the ids stay the access path.

Asserted on the plan because the rows are the same either way: the plus changes
which pages are read, not what is returned. The plan needs no particular corpus
to show, but the statements are planned here over more ids than the three at
which SQLite keeps the key without the plus.
"""

import re
from pathlib import Path

import numpy as np
import pytest
import pytest_asyncio

from cpersona import reconstruct, session
from cpersona.database import get_db

AGENT = "agent.rows-by-id"
OTHER = "agent.rows-by-id-other"
IDS = 20

#: (table, columns) of every call of the statement, as the callers spell them.
SHAPES = (
    ("memories", "id, content"),
    ("episodes", "id, summary"),
    ("memories", "id, project_id, channel"),
    ("episodes", "id, project_id, channel, start_time, end_time"),
)


@pytest_asyncio.fixture
async def corpus():
    """Sixty memories and thirty episodes of one agent, and a neighbour's rows among them."""
    session.reset_pauses_for_tests()
    db = await get_db()
    await db.execute("DELETE FROM memories")
    await db.execute("DELETE FROM episodes")
    vector = np.zeros(4, dtype=np.float32).tobytes()
    for n in range(60):
        await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp, created_at, embedding)"
            " VALUES (?, ?, '{}', '2026-03-01T00:00:00+00:00', '2026-03-01 00:00:00', ?)",
            (OTHER if n % 10 == 9 else AGENT, f"memory {n}", vector),
        )
    for n in range(30):
        await db.execute(
            "INSERT INTO episodes (agent_id, summary, embedding) VALUES (?, ?, ?)",
            (OTHER if n % 10 == 9 else AGENT, f"episode {n}", vector),
        )
    await db.commit()
    yield db
    await db.execute("DELETE FROM memories")
    await db.execute("DELETE FROM episodes")
    await db.commit()


async def _ids(db, table: str, agent: str) -> list[int]:
    return [r[0] for r in await db.execute_fetchall(f"SELECT id FROM {table} WHERE +agent_id = ? ORDER BY id", (agent,))]


@pytest.mark.asyncio
@pytest.mark.parametrize("table, columns", SHAPES)
async def test_the_rows_are_looked_up_by_key(corpus, table, columns):
    ids = (await _ids(corpus, table, AGENT))[:IDS]
    assert len(ids) == IDS
    sql = reconstruct._rows_by_id_statement(table, columns, ",".join("?" for _ in ids))
    plan = " ".join(r[-1] for r in await corpus.execute_fetchall("EXPLAIN QUERY PLAN " + sql, [AGENT, *ids]))
    assert f"SEARCH {table} USING INTEGER PRIMARY KEY (rowid=?)" in plan, plan
    assert "agent_id" not in plan, plan


@pytest.mark.asyncio
@pytest.mark.parametrize("table, columns", SHAPES[:2])
async def test_another_agents_ids_return_nothing(corpus, table, columns):
    """The plus moves the agent term out of the access path, not out of the filter."""
    mine = (await _ids(corpus, table, AGENT))[:IDS]
    theirs = await _ids(corpus, table, OTHER)
    assert theirs
    asked = mine + theirs
    sql = reconstruct._rows_by_id_statement(table, columns, ",".join("?" for _ in asked))
    rows = await corpus.execute_fetchall(sql, [AGENT, *asked])
    assert sorted(r[0] for r in rows) == sorted(mine)


def test_no_select_spells_the_agent_term_without_the_plus():
    """A by-id SELECT written out at a call site, without the plus, is the walk again."""
    package = Path(reconstruct.__file__).parent
    shape = re.compile(r"SELECT[^\n]*WHERE agent_id = \? AND id IN")
    found = [
        f"{path.name}:{number}"
        for path in sorted(package.rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if shape.search(line)
    ]
    assert found == [], found
