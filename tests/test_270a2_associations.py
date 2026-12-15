"""Regression tests: what one association call may cost (2.7.0a2).

  bug-973  declare built one `dropped` entry for every entity, alias and relation
           past its bound, so a small request produced a response that grew with
           its length while the write lock was held. The excess of a list is now
           counted in one entry, from its length, without walking it.
  bug-974  retract built one report for every id past the bound, before the lock
           but without a bound of its own. The excess is now counted in one entry.
  bug-975  the neighbourhood read every relation touching an expanded entity, so
           traverse and the reconstruct walk grew with a hub's relation count. The
           relation rows one neighbourhood reads are now bounded, the most recently
           declared kept, and a cut is reported as an unfollowed relation is.
"""

import contextlib
from pathlib import Path

import pytest
import pytest_asyncio

from cpersona import associations, server, session
from cpersona import memory_handlers as M
from cpersona import reconstruct as R
from cpersona.database import get_db

AGENT = "a2-assoc"
_SPOKES = 12


@pytest_asyncio.fixture
async def db():
    session.reset_pauses_for_tests()
    conn = await get_db()
    for table in ("memories", "episodes", "entities", "entity_aliases", "entity_mentions", "relations"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    yield conn
    for table in ("memories", "episodes", "entities", "entity_aliases", "entity_mentions", "relations"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    session.reset_pauses_for_tests()


# ---------------------------------------------------------------------------------
# bug-973 -- declare counts the excess of a list in one entry
# ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_973_entities_past_the_bound_are_counted_in_one_entry(db):
    bound = associations.MAX_ITEMS
    exact = await associations.declare(AGENT, {"entities": [{"name": f"E{i}"} for i in range(bound)]})
    assert len(exact["entities"]) == bound and exact["dropped"] == [], exact["dropped"]

    extra = 500
    out = await associations.declare(AGENT, {"entities": [{"name": f"F{i}"} for i in range(bound + extra)]})
    assert len(out["entities"]) == bound, len(out["entities"])
    assert out["dropped"] == [{"item": "entities", "reason": f"{extra} beyond the {bound}-item bound"}], (
        f"{len(out['dropped'])} dropped entries for {extra} entities past the bound"
    )
    names = [r[0] for r in await db.execute_fetchall(
        "SELECT name FROM entities WHERE agent_id = ? AND name LIKE 'F%'", (AGENT,))]
    assert len(names) == bound, len(names)

    # One past the bound is cut and counted as well.
    one = await associations.declare(AGENT, {"entities": [{"name": f"G{i}"} for i in range(bound + 1)]})
    assert len(one["entities"]) == bound, len(one["entities"])
    assert one["dropped"] == [{"item": "entities", "reason": f"1 beyond the {bound}-item bound"}], one["dropped"]


@pytest.mark.asyncio
async def test_bug_973_aliases_past_the_bound_are_counted_in_one_entry(db):
    bound = associations.MAX_ALIASES
    exact = await associations.declare(
        AGENT, {"entities": [{"name": "Exact", "aliases": [f"x{i}" for i in range(bound)]}]}
    )
    assert exact["dropped"] == [], exact["dropped"]

    extra = 300
    # Empty strings past the bound: each would be its own malformed item if it were read.
    aliases = [f"a{i}" for i in range(bound)] + [""] * extra
    out = await associations.declare(AGENT, {"entities": [{"name": "Hub", "aliases": aliases}]})
    assert out["dropped"] == [
        {"item": "entities[0].aliases", "reason": f"{extra} beyond the {bound}-alias bound"}
    ], f"{len(out['dropped'])} dropped entries for {extra} aliases past the bound"
    hub = out["entities"][0]["id"]
    stored = await db.execute_fetchall("SELECT COUNT(*) FROM entity_aliases WHERE entity_id = ?", (hub,))
    assert stored[0][0] == bound, stored

    one = await associations.declare(
        AGENT, {"entities": [{"name": "One", "aliases": [f"o{i}" for i in range(bound + 1)]}]}
    )
    assert one["dropped"] == [
        {"item": "entities[0].aliases", "reason": f"1 beyond the {bound}-alias bound"}
    ], one["dropped"]


@pytest.mark.asyncio
async def test_bug_973_relations_past_the_bound_are_counted_in_one_entry(db):
    bound = associations.MAX_ITEMS

    def rels_of(prefix, n):
        return [{"subject": "S", "predicate": f"{prefix}{i}", "object": "O"} for i in range(n)]

    exact = await associations.declare(AGENT, {"relations": rels_of("e", bound)})
    assert len(exact["relations"]) == bound and exact["dropped"] == [], exact["dropped"]

    extra = 200
    rels = rels_of("p", bound + extra)
    out = await associations.declare(AGENT, {"relations": rels})
    assert len(out["relations"]) == bound, len(out["relations"])
    assert out["dropped"] == [{"item": "relations", "reason": f"{extra} beyond the {bound}-item bound"}], (
        f"{len(out['dropped'])} dropped entries for {extra} relations past the bound"
    )

    one = await associations.declare(AGENT, {"relations": rels_of("g", bound + 1)})
    assert len(one["relations"]) == bound, len(one["relations"])
    assert one["dropped"] == [{"item": "relations", "reason": f"1 beyond the {bound}-item bound"}], one["dropped"]


@pytest.mark.asyncio
async def test_bug_973_the_store_rider_reports_the_excess_once(db):
    """store carries the same declaration, through the same writer."""
    bound = associations.MAX_ALIASES
    aliases = [f"r{i}" for i in range(bound + 40)]
    out = await server.do_store_boundary(
        AGENT, {"content": "a record with a long alias list"},
        associations={"entities": [{"name": "Rider", "aliases": aliases}]},
    )
    assert out["result"] == "stored", out
    assert out["associations"]["dropped"] == [
        {"item": "entities[0].aliases", "reason": f"40 beyond the {bound}-alias bound"}
    ], out["associations"]["dropped"]


class _NotWalkedPastTheBound(list):
    """A list declare may slice and measure but not iterate: what lies past the bound is
    never read. Slicing a list subclass gives a plain list, which iterates as usual."""

    def __iter__(self):
        raise AssertionError(f"declare walked all {len(self)} items of a list, past its bound")


@pytest.mark.asyncio
async def test_bug_973_declare_does_not_walk_past_the_bound(db):
    """Counting the excess needs its length, not a pass over it under the write lock."""
    aliases = _NotWalkedPastTheBound([f"w{i}" for i in range(associations.MAX_ALIASES + 5)])
    entities = _NotWalkedPastTheBound(
        [{"name": "Walk0", "aliases": aliases}] + [{"name": f"Walk{i}"} for i in range(1, associations.MAX_ITEMS + 5)]
    )
    relations = _NotWalkedPastTheBound(
        [{"subject": "Walk0", "predicate": f"w{i}", "object": "Walk1"} for i in range(associations.MAX_ITEMS + 5)]
    )
    out = await associations.declare(AGENT, {"entities": entities, "relations": relations})
    assert out["dropped"] == [
        {"item": "entities[0].aliases", "reason": f"5 beyond the {associations.MAX_ALIASES}-alias bound"},
        {"item": "entities", "reason": f"5 beyond the {associations.MAX_ITEMS}-item bound"},
        {"item": "relations", "reason": f"5 beyond the {associations.MAX_ITEMS}-item bound"},
    ], out["dropped"]
    assert len(out["entities"]) == len(out["relations"]) == associations.MAX_ITEMS


# ---------------------------------------------------------------------------------
# bug-974 -- retract counts the excess of a list in one entry
# ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_974_retract_ids_past_the_bound_are_counted_in_one_entry(db):
    bound = associations.MAX_ITEMS

    def lists(n):
        return list(range(1, n + 1)), [{"entity": i, "ref": "mem:1"} for i in range(1, n + 1)]

    relations, mentions = lists(bound)
    exact = await associations.retract(AGENT, relations=relations, mentions=mentions)
    assert exact["dropped"] == [], exact["dropped"]

    extra = 2000
    relations, mentions = lists(bound + extra)
    out = await associations.retract(AGENT, relations=relations, mentions=mentions)
    assert out["dropped"] == [
        {"item": "retract.relations", "reason": f"{extra} beyond the {bound}-item bound"},
        {"item": "retract.mentions", "reason": f"{extra} beyond the {bound}-item bound"},
    ], f"{len(out['dropped'])} dropped entries for {2 * extra} ids past the bound"

    relations, mentions = lists(bound + 1)
    one = await associations.retract(AGENT, relations=relations, mentions=mentions)
    assert one["dropped"] == [
        {"item": "retract.relations", "reason": f"1 beyond the {bound}-item bound"},
        {"item": "retract.mentions", "reason": f"1 beyond the {bound}-item bound"},
    ], one["dropped"]


@pytest.mark.asyncio
async def test_bug_974_the_tool_reports_the_retract_excess_once(db):
    bound = associations.MAX_ITEMS
    out = await server.do_declare_associations_boundary(
        AGENT, retract={"relations": list(range(1, bound + 31))}
    )
    assert out["retracted"] == {"relations": 0, "mentions": 0}, out
    assert out["dropped"] == [
        {"item": "retract.relations", "reason": f"30 beyond the {bound}-item bound"}
    ], out["dropped"]


# ---------------------------------------------------------------------------------
# bug-975 -- the neighbourhood reads a bounded number of relation rows
# ---------------------------------------------------------------------------------


def _rising(i: int) -> str:
    return f"2026-01-{i + 1:02d}T00:00:00+00:00"


async def _hub(n: int = _SPOKES, stamp=_rising) -> dict:
    """A seed record mentions Alpha; Alpha relates to Spoke0..Spoke<n-1>, declared in that
    order, and the relation to Spoke<i> is stamped `stamp(i)` -- by default the last is the
    most recently declared; each spoke is mentioned by one record of its own."""
    async def mem(content):
        out = await M.do_store(AGENT, {"content": content})
        assert out["result"] == "stored", out
        return f"mem:{out['id']}"

    seed = await mem("the hub record")
    rep = await associations.declare(AGENT, {"entities": [{"name": "Alpha"}]}, anchor_ref=seed)
    ids = {"Alpha": rep["entities"][0]["id"]}
    refs = {}
    for i in range(n):
        name = f"Spoke{i}"
        refs[name] = await mem(f"spoke {i} evidence note")
        rep = await associations.declare(AGENT, {"entities": [{"name": name}]}, anchor_ref=refs[name])
        ids[name] = rep["entities"][0]["id"]
        rep = await associations.declare(
            AGENT, {"relations": [{"subject": "Alpha", "predicate": "relates_to", "object": name}]}
        )
        conn = await get_db()
        await conn.execute(
            "UPDATE relations SET declared_at = ? WHERE id = ?",
            (stamp(i), rep["relations"][0]),
        )
        await conn.commit()
    return {"seed": seed, "ids": ids, "refs": refs}


def _count_relation_rows(monkeypatch) -> dict:
    """Count the relation rows the neighbourhood query hands back, on every read."""
    seen = {"rows": 0}
    real = associations.connection

    class _Counting:
        def __init__(self, conn):
            self._conn = conn

        async def execute_fetchall(self, sql, *args):
            rows = await self._conn.execute_fetchall(sql, *args)
            if "CROSS JOIN relations r ON r.id = touching.id" in sql:
                seen["rows"] += len(rows)
            return rows

        def __getattr__(self, name):
            return getattr(self._conn, name)

    @contextlib.asynccontextmanager
    async def _wrapped():
        async with real() as conn:
            yield _Counting(conn)

    monkeypatch.setattr(associations, "connection", _wrapped)
    return seen


@pytest.mark.asyncio
async def test_bug_975_traverse_reads_no_more_relations_than_the_bound(db, monkeypatch):
    hub = await _hub()
    bound = 4
    monkeypatch.setattr(associations, "NEIGHBOURHOOD_MAX_RELATIONS", bound, raising=False)
    seen = _count_relation_rows(monkeypatch)

    out = await associations.traverse(AGENT, "Alpha", max_hops=2, limit=100)

    assert seen["rows"] <= bound + 1, f"traverse read {seen['rows']} relation rows under a bound of {bound}"
    assert len(out["relations"]) <= bound, len(out["relations"])
    newest = [hub["ids"][f"Spoke{i}"] for i in range(_SPOKES - 1, _SPOKES - 1 - bound, -1)]
    assert [r["object"] for r in out["relations"]] == newest, out["relations"]
    assert "max_hops" in out.get("bounds", {}).get("omitted", []), out.get("bounds")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stamp",
    [
        # The lowest id the most recently declared: recency, not id order, decides.
        lambda i: f"2026-01-{_SPOKES - i:02d}T00:00:00+00:00",
        # One stamp for all, as relations declared in one call or carried keep: among
        # ties the lower id is kept, the order `recency` writes.
        lambda i: "2026-01-01T00:00:00+00:00",
    ],
    ids=["declared_at_against_id", "declared_at_tied"],
)
async def test_bug_975_the_bound_keeps_the_most_recent_then_the_lowest_ids(db, monkeypatch, stamp):
    hub = await _hub(stamp=stamp)
    bound = 3
    monkeypatch.setattr(associations, "NEIGHBOURHOOD_MAX_RELATIONS", bound, raising=False)
    kept = [hub["ids"][f"Spoke{i}"] for i in range(bound)]

    out = await associations.traverse(AGENT, "Alpha", max_hops=1, limit=100)
    assert [r["object"] for r in out["relations"]] == kept, (
        f"the bound kept {[r['object'] for r in out['relations']]}, not the most recent then lowest ids {kept}"
    )

    seed = hub["seed"]
    graph = await associations.walk_graph(AGENT, [seed], [seed], max_hops=1, per_entity=40)
    followed = sorted(other for _, _, other, _ in graph.adjacency.get(hub["ids"]["Alpha"], ()))
    assert followed == kept, f"the walk followed {followed}, not {kept}"


@pytest.mark.asyncio
async def test_bug_975_the_walk_is_unchanged_at_the_bound_and_says_so_past_it(db, monkeypatch):
    hub = await _hub()
    seed = hub["seed"]
    candidates = [R._Candidate({"ref": seed, "content": "x"}, rank=0)]
    seen = _count_relation_rows(monkeypatch)
    full = await associations.walk_graph(AGENT, [seed], [seed], max_hops=1, per_entity=40)
    rows = seen["rows"]
    walked_full, cuts_full = R.walk([[0]], candidates, full, 1)
    assert cuts_full == [set()], cuts_full
    assert len(walked_full[0]) == _SPOKES, walked_full

    # A bound the read exactly fits changes nothing.
    monkeypatch.setattr(associations, "NEIGHBOURHOOD_MAX_RELATIONS", rows, raising=False)
    at = await associations.walk_graph(AGENT, [seed], [seed], max_hops=1, per_entity=40)
    assert (at.adjacency, at.records, at.unexpanded) == (full.adjacency, full.records, full.unexpanded)
    assert R.walk([[0]], candidates, at, 1) == (walked_full, cuts_full)

    # One row fewer and the item says a relation was left unfollowed.
    monkeypatch.setattr(associations, "NEIGHBOURHOOD_MAX_RELATIONS", rows - 1, raising=False)
    seen["rows"] = 0
    past = await associations.walk_graph(AGENT, [seed], [seed], max_hops=1, per_entity=40)
    assert seen["rows"] <= rows, (seen["rows"], rows)
    _, cuts = R.walk([[0]], candidates, past, 1)
    assert R.BOUND_HOPS in cuts[0], f"a walk cut by the relation bound ({rows - 1} of {rows} rows) says nothing"


@pytest.mark.asyncio
async def test_bug_975_a_hop_the_spent_bound_skips_is_reported(db, monkeypatch):
    """The bound spent exactly by one hop: the next hop's relations go unread, and that is a cut."""
    hub = await _hub()
    rep = await associations.declare(
        AGENT, {"relations": [{"subject": "Spoke0", "predicate": "leads_to", "object": "Tail"}]}
    )
    assert rep["relations"] and not rep["dropped"], rep
    full = await associations.traverse(AGENT, "Alpha", max_hops=1, limit=100)
    assert full.get("bounds", {}).get("omitted") == ["max_hops"], full.get("bounds")  # Tail lies past the hop bound

    # Alpha's own relations fill the bound exactly at hop 0; the spokes' are never read.
    monkeypatch.setattr(associations, "NEIGHBOURHOOD_MAX_RELATIONS", _SPOKES, raising=False)
    seen = _count_relation_rows(monkeypatch)
    out = await associations.traverse(AGENT, "Alpha", max_hops=1, limit=100)
    assert seen["rows"] == _SPOKES, f"traverse read {seen['rows']} relation rows under a bound of {_SPOKES}"
    assert "max_hops" in out.get("bounds", {}).get("omitted", []), (
        f"traverse whose hop 1 the spent bound skipped says nothing: {out.get('bounds')}"
    )

    seed = hub["seed"]
    graph = await associations.walk_graph(AGENT, [seed], [seed], max_hops=1, per_entity=40)
    spokes = {hub["ids"][f"Spoke{i}"] for i in range(_SPOKES)}
    assert spokes <= graph.unexpanded, f"{len(spokes - graph.unexpanded)} skipped spokes not marked unexpanded"
    _, cuts = R.walk([[0]], [R._Candidate({"ref": seed, "content": "x"}, rank=0)], graph, 1)
    assert R.BOUND_HOPS in cuts[0], cuts


@pytest.mark.asyncio
async def test_bug_975_a_batch_the_spent_bound_skips_is_reported(db, monkeypatch):
    """Past 250 entities a hop is read in batches. A batch after the one that spent the
    bound is not read at all, and a walk that starts there says so."""
    async def mem(content):
        out = await M.do_store(AGENT, {"content": content})
        assert out["result"] == "stored", out
        return f"mem:{out['id']}"

    batch = 250  # how many entities one neighbourhood query takes
    many = await mem("the record of many entities")
    for start in range(0, batch, associations.MAX_ITEMS):
        rep = await associations.declare(
            AGENT, {"entities": [{"name": f"Many{i}"} for i in range(start, min(start + associations.MAX_ITEMS, batch))]},
            anchor_ref=many,
        )
        assert not rep["dropped"], rep["dropped"]
    last = await mem("the record of the last entity")
    await associations.declare(AGENT, {"entities": [{"name": "Last"}]}, anchor_ref=last)
    beyond = await mem("the record one relation from the last entity")
    await associations.declare(AGENT, {"entities": [{"name": "Beyond"}]}, anchor_ref=beyond)
    rep = await associations.declare(AGENT, {"relations": [
        {"subject": "Many0", "predicate": "p", "object": "X1"},
        {"subject": "Many0", "predicate": "q", "object": "X2"},
        {"subject": "Last", "predicate": "leads_to", "object": "Beyond"},
    ]})
    assert len(rep["relations"]) == 3 and not rep["dropped"], rep

    candidates = [R._Candidate({"ref": many, "content": "x"}, rank=0), R._Candidate({"ref": last, "content": "y"}, rank=1)]
    full = await associations.walk_graph(AGENT, [many, last], [many, last], max_hops=1, per_entity=40)
    assert len({e for ids in full.mentions.values() for e in ids}) == batch + 1
    walked, cuts = R.walk([[0], [1]], candidates, full, 1)
    assert [ref for ref, *_ in walked[1]] == [beyond] and cuts[1] == set(), (walked, cuts)

    # The first batch (Many*) is cut by the bound; the second (Last) is skipped unread.
    monkeypatch.setattr(associations, "NEIGHBOURHOOD_MAX_RELATIONS", 1, raising=False)
    past = await associations.walk_graph(AGENT, [many, last], [many, last], max_hops=1, per_entity=40)
    walked, cuts = R.walk([[0], [1]], candidates, past, 1)
    assert walked[1] == [], f"a bound of 1 relation row still let the walk from Last reach {walked[1]}"
    assert R.BOUND_HOPS in cuts[1], f"a walk from an entity the spent bound skipped lost {beyond} and says nothing"


def test_bug_975_the_design_doc_states_the_read_bound():
    """Both language versions of the design say how many relation rows one read keeps."""
    root = Path(__file__).resolve().parent.parent / "docs"
    assert hasattr(associations, "NEIGHBOURHOOD_MAX_RELATIONS"), "the neighbourhood has no relation read bound"
    bound = f"{associations.NEIGHBOURHOOD_MAX_RELATIONS:,}"
    phrases = {
        "ASSOCIATIVE_MEMORY_DESIGN.md": f"keeps at most {bound} relation rows",
        "ASSOCIATIVE_MEMORY_DESIGN.ja.md": f"保持する関係行は最大 {bound} 行",
    }
    for page, phrase in phrases.items():
        text = (root / page).read_text(encoding="utf-8")
        assert phrase in text, f"{page} does not state the relation read bound: {phrase!r}"
