"""2.7.0b1: a declaration resolves its names before it takes the write lock.

bug-989: declare_associations resolved every name and alias it carries inside its
write transaction, each by reading every entity of the scope, so a call carrying
many aliases held the lock every writer of every agent waits on for a time that
grew with the scope (about 3 s at 10,000 entities for 64 entities of 32 aliases).
The scopes are now read on the read connection first, and under the lock only the
rows committed since are read. These tests pin both halves: no scope-wide read
runs under the lock, and nothing that changed between the read and the lock is
missed.
"""

import pytest
import pytest_asyncio

from cpersona import associations, config, database

AGENT, PROJECT, CHANNEL = "agent.b1.declare", "p", "c"
# The shapes of a scope-wide read: the per-name resolution, and a scope's names and
# aliases read whole. The trace receives each statement with its values in place,
# so the shapes stop short of them.
SCOPE_READS = (
    "AND (e.normalized = ",
    "FROM entities e WHERE e.agent_id = ",
    "FROM entities e JOIN entity_aliases a ON a.entity_id = e.id WHERE e.agent_id = ",
)


@pytest_asyncio.fixture
async def db():
    conn = await database.get_db()
    await conn.execute("DELETE FROM entities WHERE agent_id = ?", (AGENT,))
    await conn.commit()
    yield conn
    await conn.execute("DELETE FROM entities WHERE agent_id = ?", (AGENT,))
    await conn.commit()


async def _seed(db, *names):
    ids = []
    for name in names:
        cur = await db.execute(
            "INSERT INTO entities (agent_id, project_id, channel, name, normalized, declared_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'agent', '2026-12-19T00:00:00+00:00')",
            (AGENT, PROJECT, CHANNEL, name, associations.normalize(name)),
        )
        ids.append(cur.lastrowid)
    await db.commit()
    return ids


async def _declare(payload):
    return await associations.declare(AGENT, payload, project_id=PROJECT, channel=CHANNEL)


@pytest.fixture
def between_read_and_lock(monkeypatch):
    """Run a committed write after the declaration's read and before its lock."""
    writes = []
    real = associations._ReadAhead.read.__func__

    async def read_then_write(cls, scope):
        ahead = await real(cls, scope)
        assert ahead is not None, "the read-ahead did not run, so nothing here tests it"
        for write in writes:
            async with database.transaction() as conn:
                await write(conn)
        return ahead

    monkeypatch.setattr(associations._ReadAhead, "read", classmethod(read_then_write))
    return writes


@pytest.mark.asyncio
async def test_bug_989_no_scope_wide_read_runs_under_the_write_lock(db):
    await _seed(db, *(f"Seed {i}" for i in range(50)))
    statements = []
    await db.set_trace_callback(statements.append)
    try:
        report = await _declare({
            "entities": [{"name": f"New {i}", "aliases": [f"New {i} {j}" for j in range(4)]} for i in range(8)]
            + [{"name": "Seed 3"}],
            "relations": [{"subject": "New 1", "predicate": "knows", "object": "Seed 7"}],
        })
    finally:
        await db.set_trace_callback(None)
    assert not report["dropped"], report["dropped"]
    assert [e["created"] for e in report["entities"]] == [True] * 8 + [False]
    assert statements, "the writer ran nothing, so the trace saw nothing"
    assert [s for s in statements if any(shape in s for shape in SCOPE_READS)] == []


@pytest.mark.asyncio
async def test_bug_989_an_entity_registered_after_the_read_is_reused(db, between_read_and_lock):
    async def register(conn):
        await conn.execute(
            "INSERT INTO entities (agent_id, project_id, channel, name, normalized, declared_by, created_at) "
            "VALUES (?, ?, ?, 'Late', 'late', 'agent', '2026-12-19T00:00:00+00:00')",
            (AGENT, PROJECT, CHANNEL),
        )

    between_read_and_lock.append(register)
    report = await _declare({"entities": [{"name": "Late"}]})
    rows = await db.execute_fetchall("SELECT id FROM entities WHERE agent_id = ? AND normalized = 'late'", (AGENT,))
    assert [(e["id"], e["created"]) for e in report["entities"]] == [(rows[0][0], False)]


@pytest.mark.asyncio
async def test_bug_989_an_alias_added_after_the_read_still_names_its_entity(db, between_read_and_lock):
    (owner,) = await _seed(db, "Owner")

    async def alias(conn):
        await conn.execute("INSERT INTO entity_aliases (entity_id, alias, normalized) VALUES (?, 'Taken', 'taken')", (owner,))

    between_read_and_lock.append(alias)
    report = await _declare({"entities": [{"name": "Other", "aliases": ["Taken"]}]})
    assert [d["item"] for d in report["dropped"]] == ["entities[0].aliases[0]"]
    assert "another entity" in report["dropped"][0]["reason"]


@pytest.mark.asyncio
async def test_bug_989_an_entity_removed_after_the_read_is_not_used(db, between_read_and_lock):
    (gone,) = await _seed(db, "Gone")

    async def remove(conn):
        await conn.execute("DELETE FROM entities WHERE id = ?", (gone,))

    between_read_and_lock.append(remove)
    report = await _declare({"relations": [{"subject": "Gone", "predicate": "was", "object": "Here"}]})
    assert not report["dropped"], report["dropped"]
    (relation,) = await db.execute_fetchall(
        "SELECT subject_id FROM relations WHERE id = ?", (report["relations"][0],)
    )
    assert relation[0] != gone
    assert await db.execute_fetchall("SELECT 1 FROM entities WHERE id = ?", (relation[0],))


@pytest.mark.asyncio
async def test_bug_989_a_reused_alias_rowid_sends_the_declaration_back_to_the_store(db, between_read_and_lock):
    """The alias table's rowid is reused once its last row goes, so a row added after
    the read can carry a rowid at or below the mark."""
    keeper, last = await _seed(db, "Keeper", "Last")
    await db.execute("INSERT INTO entity_aliases (entity_id, alias, normalized) VALUES (?, 'Old', 'old')", (last,))
    await db.commit()

    async def reuse(conn):
        await conn.execute("DELETE FROM entities WHERE id = ?", (last,))  # its alias goes with it
        await conn.execute("INSERT INTO entity_aliases (entity_id, alias, normalized) VALUES (?, 'Reused', 'reused')", (keeper,))

    between_read_and_lock.append(reuse)
    report = await _declare({"entities": [{"name": "Newcomer", "aliases": ["Reused"]}]})
    assert [d["item"] for d in report["dropped"]] == ["entities[0].aliases[0]"]


# The tests below run on a store of their own, so entity ids and alias rowids start
# from 1 and each test can place the read's marks where the catch-up must look past
# them: the shared store holds whatever earlier tests left in the alias table.


@pytest_asyncio.fixture
async def store(tmp_path):
    saved = (database._db, database.DB_PATH, config.DB_PATH)
    database._db = None
    database.DB_PATH = config.DB_PATH = str(tmp_path / "declare.db")
    try:
        yield await database.get_db()
    finally:
        await database.close_db()
        database._db, database.DB_PATH, config.DB_PATH = saved


async def _alias(db, entity_id, alias):
    await db.execute(
        "INSERT INTO entity_aliases (entity_id, alias, normalized) VALUES (?, ?, ?)",
        (entity_id, alias, associations.normalize(alias)),
    )


@pytest.mark.asyncio
async def test_bug_989_an_unchanged_last_alias_lets_the_catch_up_stand(store):
    """The read's last alias row is still in place, so the lock reads only what came after.

    The row's entity id (2) differs from its rowid (1), so looking the row up by the
    wrong field of the mark finds nothing."""
    _, holder = await _seed(store, "First", "Holder")
    await _alias(store, holder, "Held")
    await store.commit()
    statements = []
    await store.set_trace_callback(statements.append)
    try:
        report = await _declare({
            "entities": [{"name": "New", "aliases": ["New One"]}, {"name": "Holder"}],
            "relations": [{"subject": "New", "predicate": "knows", "object": "First"}],
        })
    finally:
        await store.set_trace_callback(None)
    assert not report["dropped"], report["dropped"]
    assert [(e["id"], e["created"]) for e in report["entities"]] == [(3, True), (holder, False)]
    assert statements, "the writer ran nothing, so the trace saw nothing"
    assert [s for s in statements if any(shape in s for shape in SCOPE_READS)] == []


@pytest.mark.asyncio
async def test_bug_989_a_reused_alias_rowid_on_a_later_entity_sends_the_declaration_back(store, between_read_and_lock):
    """The row that took the rowid back sorts after the read's last row, not before it."""
    last, keeper = await _seed(store, "Last", "Keeper")
    await _alias(store, last, "Old")
    await store.commit()

    async def reuse(conn):
        await conn.execute("DELETE FROM entities WHERE id = ?", (last,))  # its alias goes with it
        await _alias(conn, keeper, "Reused")

    between_read_and_lock.append(reuse)
    report = await _declare({"entities": [{"name": "Newcomer", "aliases": ["Reused"]}]})
    (rowid,) = await store.execute_fetchall(
        "SELECT rowid FROM entity_aliases WHERE entity_id = ? AND normalized = 'reused'", (keeper,)
    )
    assert rowid[0] == 1, "the alias did not take the rowid back, so nothing here tests the reuse"
    assert [d["item"] for d in report["dropped"]] == ["entities[0].aliases[0]"]
    assert "another entity" in report["dropped"][0]["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier_alias", [False, True], ids=["no-alias-before", "alias-before"])
async def test_bug_989_an_alias_added_after_the_read_is_caught_up_past_the_mark(
    store, between_read_and_lock, earlier_alias
):
    """The catch-up reads every alias row past the read's last one, and every row when
    the read saw none. With an earlier alias, that row's entity id (3) is above the new
    row's rowid (2), so a bound taken from the wrong field skips the new row."""
    owner, _, last = await _seed(store, "Owner", "Middle", "Last")
    if earlier_alias:
        await _alias(store, last, "Before")
        await store.commit()

    async def alias(conn):
        await _alias(conn, owner, "Taken")

    between_read_and_lock.append(alias)
    report = await _declare({"entities": [{"name": "Other", "aliases": ["Taken"]}]})
    (rowid,) = await store.execute_fetchall(
        "SELECT rowid FROM entity_aliases WHERE entity_id = ? AND normalized = 'taken'", (owner,)
    )
    assert rowid[0] == (2 if earlier_alias else 1)
    assert [d["item"] for d in report["dropped"]] == ["entities[0].aliases[0]"]
    assert "another entity" in report["dropped"][0]["reason"]


def test_bug_989_exact_and_names_are_keyword_only():
    """A flag passed by position is refused, not read as the next parameter."""
    scope = associations._Scope(AGENT, PROJECT, CHANNEL)
    ahead = associations._ReadAhead(0, None)
    with pytest.raises(TypeError):
        ahead.resolve(None, scope, "name", True)
    with pytest.raises(TypeError):
        associations._register_entity(None, scope, "Name", "agent", "2026-12-19T00:00:00+00:00", True)
