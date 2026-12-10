"""What a call costs follows the data it is about, not what else the store holds.

  bug-1036  a neighbourhood read (traverse, the reconstruct walk) visited the entity
            relations of every agent when the call named no project, or a project and
            no channel. It now reads the relations of the entities it expands.
  bug-1037  record links read every relation the agent had declared to return the few
            between the candidate records. They are now read from those records.
  bug-1038  a carry (import, merge) resolved each entity by reading its whole scope:
            the square of the graph's size under the write lock. A carry now reads
            each scope's names once.
  bug-1039  the span's ends cost one statement for each distinct stamp SQLite reads
            and the server's parser does not. They are now read on a page at a time.
  bug-1027  delete_agent_data left bookkeeping behind for every agent_id it was given,
            whether or not that agent had ever stored anything.

Work is counted in SQLite's own steps (a progress handler) or in statements, so the
tests say "does not grow" without timing anything.
"""

import contextlib
import os

import pytest
import pytest_asyncio

from cpersona import admin_handlers, associations, scope_stats, session, vector
from cpersona.database import get_db, transaction

AGENT = "cost-own"
OTHER = "cost-other"
NOW = "2026-11-01T00:00:00+00:00"
_TABLES = ("memories", "episodes", "entities", "entity_aliases", "entity_mentions", "relations")


@pytest_asyncio.fixture
async def db():
    session.reset_pauses_for_tests()
    conn = await get_db()
    for table in _TABLES:
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    scope_stats.clear()
    yield conn
    for table in _TABLES:
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    scope_stats.clear()


@contextlib.asynccontextmanager
async def _steps(conn):
    """Count SQLite's virtual-machine steps on `conn`, in tens, for the block."""
    seen = [0]

    def tick():
        seen[0] += 1
        return 0

    await conn.set_progress_handler(tick, 10)
    try:
        yield seen
    finally:
        await conn.set_progress_handler(None, 10)


async def _entities(conn, agent, count, prefix, project="", channel=""):
    await conn.executemany(
        "INSERT INTO entities (agent_id, project_id, channel, name, normalized, declared_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'agent', ?)",
        [(agent, project, channel, f"{prefix}{i}", f"{prefix}{i}", NOW) for i in range(count)],
    )
    await conn.commit()
    rows = await conn.execute_fetchall(
        "SELECT id FROM entities WHERE agent_id = ? AND normalized LIKE ? ORDER BY id", (agent, prefix + "%")
    )
    return [r[0] for r in rows]


async def _chain(conn, agent, ids):
    await conn.executemany(
        "INSERT INTO relations (agent_id, subject_kind, subject_id, predicate, object_kind, object_id, "
        "declared_by, declared_at) VALUES (?, 'entity', ?, 'links', 'entity', ?, 'agent', ?)",
        [(agent, ids[i], ids[i + 1], NOW) for i in range(len(ids) - 1)],
    )
    await conn.commit()


# ---------------------------------------------------------------- bug-1036


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_id", "channel"),
    [(None, ""), ("", ""), ("p", "")],
    ids=["no_project_named", "the_shared_pool", "a_project_and_no_channel"],
)
async def test_another_agents_relations_do_not_add_to_a_neighbourhood_read(db, project_id, channel):
    own = await _entities(db, AGENT, 4, "own")
    await _chain(db, AGENT, own)

    async with _steps(db) as alone:
        before = await associations._neighbourhood(db, AGENT, [own[1]], 2, project_id, channel)

    theirs = await _entities(db, OTHER, 1500, "their")
    await _chain(db, OTHER, theirs)

    async with _steps(db) as beside:
        after = await associations._neighbourhood(db, AGENT, [own[1]], 2, project_id, channel)

    assert after == before and len(after[0]) == 3, after  # both directions, as before
    assert beside[0] <= alone[0] + 5, (
        f"the read took {beside[0]} tens of steps beside another agent's relations and {alone[0]} without them"
    )


# ---------------------------------------------------------------- bug-1037


@contextlib.contextmanager
def _steps_on_record_links(monkeypatch):
    """Count the steps record_links spends, on whichever connection it is given."""
    seen = [0]
    real = associations.connection

    @contextlib.asynccontextmanager
    async def counted():
        async with real() as conn:
            async with _steps(conn) as steps:
                yield conn
            seen[0] += steps[0]

    monkeypatch.setattr(associations, "connection", counted)
    yield seen
    monkeypatch.setattr(associations, "connection", real)


async def _record_relations(conn, rows):
    await conn.executemany(
        "INSERT INTO relations (agent_id, subject_kind, subject_id, predicate, object_kind, object_id, "
        "declared_by, declared_at) VALUES (?, ?, ?, ?, ?, ?, 'agent', ?)",
        [(*row, NOW) for row in rows],
    )
    await conn.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_id", "channel"),
    [(None, ""), ("", ""), ("p", "")],
    ids=["no_project_named", "the_shared_pool", "a_project_and_no_channel"],
)
async def test_record_links_are_read_from_the_pools_records_not_from_all_the_agent_declared(
    db, monkeypatch, project_id, channel
):
    await _record_relations(db, [(AGENT, "mem", 1, "explains", "mem", 2)])
    pool = ["mem:1", "mem:2"]

    with _steps_on_record_links(monkeypatch) as alone:
        before = await associations.record_links(AGENT, pool, project_id=project_id, channel=channel)

    # the same agent's relations between records that are not in the pool
    await _record_relations(db, [(AGENT, "mem", 1000 + i, "explains", "mem", 5000 + i) for i in range(1500)])

    with _steps_on_record_links(monkeypatch) as beside:
        after = await associations.record_links(AGENT, pool, project_id=project_id, channel=channel)

    assert before == after == [("mem:1", "explains", "mem:2")]
    assert beside[0] <= alone[0] + 5, (
        f"the read took {beside[0]} tens of steps with the agent's other relations and {alone[0]} without them"
    )


@pytest.mark.asyncio
async def test_record_links_keep_only_the_relations_whose_two_ends_are_in_the_pool(db):
    await _record_relations(
        db,
        [
            (AGENT, "mem", 1, "explains", "mem", 2),
            (AGENT, "mem", 1, "explains", "ep", 7),
            (AGENT, "ep", 7, "follows", "mem", 2),
            (AGENT, "mem", 1, "explains", "mem", 3),  # the other end is not in the pool
            (AGENT, "mem", 1, "explains", "ep", 2),  # an episode with a pooled memory's number
            (AGENT, "mem", 2, "repeats", "mem", 2),  # a record and itself
            (AGENT, "mem", 2, "names", "entity", 1),  # not a record at the other end
            (OTHER, "mem", 2, "explains", "mem", 1),  # another agent's
        ],
    )

    links = await associations.record_links(AGENT, ["mem:1", "mem:2", "ep:7"])

    assert links == [("ep:7", "follows", "mem:2"), ("mem:1", "explains", "ep:7"), ("mem:1", "explains", "mem:2")]


# ---------------------------------------------------------------- bug-1038


def _graph(agent, names):
    return associations.Graph(
        entities={
            number: {"name": name, "declared_by": "agent", "agent_id": agent, "project_id": project, "channel": "",
                     "created_at": NOW, "aliases": aliases}
            for number, (name, project, aliases) in enumerate(names, start=1)
        }
    )


@pytest.mark.asyncio
async def test_carrying_twice_as_many_entities_costs_about_twice_as_much(db):
    spent = []
    for count in (200, 400):
        agent = f"{AGENT}-{count}"
        graph = _graph(agent, [(f"thing {i}", "", []) for i in range(count)])
        async with transaction() as conn:
            async with _steps(conn) as steps:
                carried = await associations.carry(conn, graph, None, agent_id=agent)
        assert carried.entities == count
        spent.append(steps[0])

    assert spent[1] < spent[0] * 3, f"{spent[0]} tens of steps for 200 entities, {spent[1]} for 400"


@pytest.mark.asyncio
async def test_a_carry_resolves_each_name_as_the_store_would(db):
    shared = (await _entities(db, AGENT, 1, "shared"))[0]  # the agent's, in no project
    alpha, beta = await _entities(db, AGENT, 2, "known", project="p")
    await db.execute("UPDATE entities SET name = 'Alpha', normalized = 'alpha' WHERE id = ?", (alpha,))
    await db.execute("UPDATE entities SET name = 'Beta', normalized = 'beta' WHERE id = ?", (beta,))
    await db.execute("INSERT INTO entity_aliases (entity_id, alias, normalized) VALUES (?, 'Second', 'second')", (beta,))
    await db.commit()

    graph = _graph(
        AGENT,
        [
            ("ALPHA", "p", []),  # 1: the entity already there under that name
            ("second", "p", []),  # 2: the entity already there under that alias
            ("Gamma", "p", ["Gam"]),  # 3: new, with an alias
            ("gamma", "p", []),  # 4: the one this carry has just written
            ("Delta", "p", ["gam"]),  # 5: new; its alias names entity 3 already
            ("Epsilon", "p", ["shared0"]),  # 6: new; its alias is a name its reader sees in no project
            ("shared0", "p", []),  # 7: new in the project: a name is looked up in its own scope alone
        ],
    )
    async with transaction() as conn:
        carried = await associations.carry(conn, graph, None, agent_id=AGENT)

    here = carried.entity_map
    assert (here[1], here[2]) == (alpha, beta)
    assert here[4] == here[3] and here[3] not in (alpha, beta, shared)
    assert len({here[3], here[5], here[6], here[7], alpha, beta, shared}) == 7
    assert carried.aliases_dropped == 2 and carried.incomplete == {5, 6}, (carried.aliases_dropped, carried.incomplete)
    aliases = await db.execute_fetchall("SELECT entity_id, normalized FROM entity_aliases ORDER BY normalized")
    assert [tuple(row) for row in aliases] == [(here[3], "gam"), (beta, "second")]


@pytest.mark.asyncio
async def test_a_name_two_entities_answer_to_resolves_to_the_lower_id_as_the_store_does(db):
    first, second = await _entities(db, AGENT, 2, "pair", project="p")
    await db.executemany(
        "INSERT INTO entity_aliases (entity_id, alias, normalized) VALUES (?, 'Twin', 'twin')", [(second,), (first,)]
    )
    await db.commit()
    scope = associations._Scope(AGENT, "p", "")
    assert await associations._resolve_entity(db, scope, "twin", exact=True) == first  # what the store answers

    async with transaction() as conn:
        carried = await associations.carry(conn, _graph(AGENT, [("TWIN", "p", [])]), None, agent_id=AGENT)

    assert carried.entity_map[1] == first


# ---------------------------------------------------------------- bug-1039


class _Statements:
    """A connection that counts the statements sent through it."""

    def __init__(self, conn):
        self._conn, self.sent = conn, 0

    async def execute_fetchall(self, *args):
        self.sent += 1
        return await self._conn.execute_fetchall(*args)

    def execute(self, *args):
        self.sent += 1
        return self._conn.execute(*args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


async def _stamps(conn, stamps):
    await conn.executemany(
        "INSERT INTO memories (agent_id, content, timestamp) VALUES (?, ?, ?)",
        [(AGENT, f"note {i} at {stamp}", stamp) for i, stamp in enumerate(stamps)],
    )
    await conn.commit()
    scope_stats.clear()


def _thirtieth_of_february(year, count):
    """Distinct stamps SQLite's datetime() reads (the day rolls into March) and the parser declines."""
    return [f"{year}-02-30T{i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d}+00:00" for i in range(count)]


@pytest.mark.asyncio
async def test_many_unreadable_stamps_at_both_ends_are_passed_in_a_few_statements(db):
    readable = ["2026-11-03T10:00:00+00:00", "2026-11-20T10:00:00+00:00"]
    await _stamps(db, readable + _thirtieth_of_february(1000, 600) + _thirtieth_of_february(9999, 600))
    counting = _Statements(db)

    span = await scope_stats.get_span(counting, AGENT)

    assert span == (readable[0], readable[1])
    assert counting.sent <= 16, f"{counting.sent} statements for 600 unreadable stamps at each end"


@pytest.mark.asyncio
async def test_one_unreadable_stamp_stored_many_times_is_passed_in_one_step(db):
    readable = ["2026-11-03T10:00:00+00:00", "2026-11-20T10:00:00+00:00"]
    await _stamps(db, readable + ["now"] * 700 + _thirtieth_of_february(9999, 2))
    counting = _Statements(db)

    span = await scope_stats.get_span(counting, AGENT)

    assert span == (readable[0], readable[1])
    # 'now' sorts after every digit: one page past it, then one for the two stamps below it.
    assert counting.sent <= 9, counting.sent


# ---------------------------------------------------------------- bug-1027


def _bookkeeping():
    held = {
        "purges": dict(vector._calibration_purges),
        "measuring": dict(vector._calibrations_measuring),
    }
    for axis in vector._CALIBRATION_AGENT_AXES:
        held[f"pending {axis}"] = set(vector._calibration_pending[axis])
        held[f"owned {axis}"] = set(vector._calibration_authority[axis])
    return held


def _nothing():
    held = {"purges": {}, "measuring": {}}
    for axis in vector._CALIBRATION_AGENT_AXES:
        held[f"pending {axis}"] = set()
        held[f"owned {axis}"] = set()
    return held


@pytest.mark.asyncio
async def test_deleting_agents_that_hold_nothing_leaves_no_bookkeeping_behind(db):
    for number in range(20):
        answer = await admin_handlers.do_delete_agent_data(f"never-stored-{number}")
        assert answer["ok"] is True

    assert _bookkeeping() == _nothing()


def test_a_purge_is_counted_while_a_calibration_of_that_agent_runs_and_forgotten_after():
    vector._note_agent_calibration_purge("measured")
    assert vector._agent_calibration_purges("measured") == 0 and vector._calibration_purges == {}

    with vector.measuring_agent_calibration("measured"):
        at_start = vector._agent_calibration_purges("measured")
        with vector.measuring_agent_calibration("measured"):  # a second calibration of the same agent
            vector._note_agent_calibration_purge("measured")
            vector._note_agent_calibration_purge("another agent")
        # the first is still running, and must still see the purge
        assert vector._agent_calibration_purges("measured") == at_start + 1
        assert vector._calibration_purges == {"measured": 1}

    assert vector._calibration_purges == {} and vector._calibrations_measuring == {}


def test_a_removal_that_has_something_to_carry_stays_claimed(db):
    vector._agent_thresholds["calibrated"] = 0.5

    assert admin_handlers._purge_agent_calibration("calibrated") is True

    # No sidecar to rewrite, so the removal has not reached disk: it stays pending.
    for axis in vector._CALIBRATION_AGENT_AXES:
        assert "calibrated" in vector._calibration_pending[axis], axis
        assert "calibrated" in vector._calibration_authority[axis], axis


def test_a_claim_is_kept_when_the_sidecar_cannot_be_read(db):
    path = admin_handlers._calibration_sidecar_path()
    with open(path, "w") as handle:
        handle.write("{ not json")
    try:
        assert admin_handlers._purge_agent_calibration("unknown-to-this-process") is False
    finally:
        os.unlink(path)

    # What the file holds for this agent is not known, so the removal stays claimed.
    for axis in vector._CALIBRATION_AGENT_AXES:
        assert "unknown-to-this-process" in vector._calibration_pending[axis], axis


def test_a_claim_is_kept_when_the_sidecars_lock_cannot_be_taken(db, monkeypatch):
    @contextlib.contextmanager
    def not_taken():
        yield False

    monkeypatch.setattr(admin_handlers, "_calibration_sidecar_locked", not_taken)

    assert admin_handlers._purge_agent_calibration("unknown-to-this-process") is False

    # Without the lock the file was not read, so what it holds for this agent is not known.
    for axis in vector._CALIBRATION_AGENT_AXES:
        assert "unknown-to-this-process" in vector._calibration_pending[axis], axis


def test_an_axis_owned_before_a_purge_with_nothing_to_remove_stays_owned(db):
    vector._claim_agent_calibration("restored", "agent_thresholds")

    assert admin_handlers._purge_agent_calibration("restored") is False

    assert "restored" in vector._calibration_authority["agent_thresholds"]
    assert "restored" not in vector._calibration_authority["agent_fused_gates"]
    assert "restored" not in vector._calibration_authority["agent_betas"]
    for axis in vector._CALIBRATION_AGENT_AXES:
        assert "restored" not in vector._calibration_pending[axis], axis
