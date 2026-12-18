"""2.7.0b1: the dashboard reads a record's lists, and a picture's declared lines, in bounded parts.

bug-1072: an entity's mentions and relations, the entities an episode mentions, and
the declared lines of a network picture were read whole, so a record declared to
mention many entities, or an entity with many relations, made a page or a picture of
any size. Each list now gives its newest rows with how many there are in all, and
the page asks for the rest a part at a time; a picture draws at most graph.MAX_LINES
declared lines and says how many there are.
"""

import pytest
import pytest_asyncio

from cpersona import database
from cpersona.dashboard import graph, overall, store, web

AGENT = "a"


@pytest_asyncio.fixture
async def db():
    conn = await database.get_db()
    for table in ("memories", "episodes", "entities", "entity_aliases", "entity_mentions", "relations"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    graph.clear_cache()
    overall.clear_cache()
    yield conn
    graph.clear_cache()
    overall.clear_cache()


async def _entity(conn, name):
    cur = await conn.execute(
        "INSERT INTO entities (agent_id, name, normalized, declared_by, created_at) VALUES (?, ?, ?, ?, ?)",
        (AGENT, name, name.lower(), AGENT, "2026-12-01T00:00:00+00:00"),
    )
    return cur.lastrowid


async def _memory(conn, i):
    cur = await conn.execute(
        "INSERT INTO memories (agent_id, content, timestamp) VALUES (?, ?, ?)",
        (AGENT, f"memory {i}", f"2026-11-{i + 1:02d}T00:00:00+00:00"),
    )
    return cur.lastrowid


async def _mention(conn, entity_id, ref, day):
    await conn.execute(
        "INSERT INTO entity_mentions (entity_id, ref, declared_by, created_at) VALUES (?, ?, ?, ?)",
        (entity_id, ref, AGENT, f"2026-12-{day:02d}T00:00:00+00:00"),
    )


async def _relate(conn, subject, predicate, obj, day):
    await conn.execute(
        "INSERT INTO relations (agent_id, subject_kind, subject_id, predicate, object_kind, object_id, declared_by, declared_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (AGENT, *subject, predicate, *obj, AGENT, f"2026-12-{day:02d}T00:00:00+00:00"),
    )


def _ask(route, **q):
    return web.answer(database.DB_PATH, route, {k: str(v) for k, v in q.items()}, "t.db")


# --- the lists of a record ---------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_1072_an_entitys_lists_come_newest_first_a_part_at_a_time(db, monkeypatch):
    monkeypatch.setattr(store, "DETAIL_ROWS", 3)
    hub = await _entity(db, "Hub")
    mems = [await _memory(db, i) for i in range(8)]
    for day, m in enumerate(mems, 1):
        await _mention(db, hub, f"mem:{m}", day)
    others = [await _entity(db, f"Other {i}") for i in range(5)]
    for day, o in enumerate(others, 1):
        await _relate(db, ("entity", hub), f"knows-{day}", ("entity", o), day)
    await db.commit()

    code, e = _ask("/api/entity", id=hub)
    assert code == 200
    assert e["mentions_total"] == 8 and [m["id"] for m in e["mentions"]] == mems[::-1][:3]
    assert e["relations_total"] == 5 and [r["predicate"] for r in e["relations"]] == ["knows-5", "knows-4", "knows-3"]

    code, more = _ask("/api/entity", id=hub, part="mentions", offset=3)
    assert code == 200 and set(more) == {"mentions", "mentions_total", "offset"}
    assert [m["id"] for m in more["mentions"]] == mems[::-1][3:6] and more["mentions_total"] == 8
    code, last = _ask("/api/entity", id=hub, part="relations", offset=3)
    assert [r["predicate"] for r in last["relations"]] == ["knows-2", "knows-1"] and last["relations_total"] == 5


@pytest.mark.asyncio
async def test_bug_1072_an_episodes_entities_come_a_part_at_a_time(db, monkeypatch):
    monkeypatch.setattr(store, "DETAIL_ROWS", 3)
    cur = await db.execute(
        "INSERT INTO episodes (agent_id, summary, keywords, start_time, end_time) VALUES (?, 's', '', '', '')", (AGENT,)
    )
    episode = cur.lastrowid
    for i in range(5):
        await _mention(db, await _entity(db, f"Name {i}"), f"ep:{episode}", 1)
    await db.commit()

    code, ep = _ask("/api/episode", id=episode)
    assert code == 200 and ep["entities_total"] == 5
    assert [x["name"] for x in ep["entities"]] == ["Name 0", "Name 1", "Name 2"]
    code, more = _ask("/api/episode", id=episode, part="entities", offset=3)
    assert [x["name"] for x in more["entities"]] == ["Name 3", "Name 4"]


@pytest.mark.asyncio
async def test_bug_1072_a_part_is_one_the_record_has(db):
    hub = await _entity(db, "Hub")
    await db.commit()
    assert _ask("/api/entity", id=hub, part="aliases")[0] == 400
    assert _ask("/api/entity", id=hub + 1, part="mentions")[0] == 404
    assert _ask("/api/episode", id=1, part="mentions")[0] == 400


# --- the lines of a picture --------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_1072_a_picture_draws_at_most_max_lines_declared_lines_and_counts_them_all(db, monkeypatch):
    mems = [await _memory(db, i) for i in range(3)]
    names = [await _entity(db, f"Name {i}") for i in range(4)]
    for day, (m, e) in enumerate([(m, e) for m in mems for e in names], 1):
        await _mention(db, e, f"mem:{m}", 1 + day % 28)  # 12 mentions
    await _relate(db, ("entity", names[0]), "is near", ("entity", names[1]), 1)
    await _relate(db, ("mem", mems[0]), "follows", ("mem", mems[1]), 2)
    await db.commit()

    def declared(out):
        return [x for x in out["links"] if x["kind"] == "declared"]

    code, whole = _ask("/api/graph", path="[]")
    assert code == 200 and len(declared(whole)) == 14
    assert whole["lines"] == {"shown": 14, "total": 14, "max": graph.MAX_LINES}

    graph.clear_cache()
    monkeypatch.setattr(graph, "MAX_LINES", 5)
    code, capped = _ask("/api/graph", path="[]")
    assert len(declared(capped)) == 5
    assert capped["lines"] == {"shown": 5, "total": 14, "max": 5}
    # The mentions of the newest memory come first.
    assert {x["t"] for x in declared(capped)[:4]} == {f"m:{mems[-1]}"}
    # The relations fill what room the mentions leave, the newest first.
    graph.clear_cache()
    monkeypatch.setattr(graph, "MAX_LINES", 13)
    code, roomy = _ask("/api/graph", path="[]")
    assert roomy["lines"] == {"shown": 13, "total": 14, "max": 13}
    assert [x["label"] for x in declared(roomy)][-1] == "follows"


@pytest.mark.asyncio
async def test_bug_1072_the_entities_map_draws_at_most_max_lines(db, monkeypatch):
    names = [await _entity(db, f"Name {i}") for i in range(4)]
    for day in range(1, 4):
        await _relate(db, ("entity", names[0]), f"rel-{day}", ("entity", names[day]), day)
    mem = await _memory(db, 0)
    for e in names[1:]:
        await _mention(db, e, f"mem:{mem}", 1)  # three pairs mentioned together
    await db.commit()

    out = overall.entities(store.open_store(database.DB_PATH))
    assert out["lines"] == {"shown": 6, "total": 6, "max": graph.MAX_LINES}
    monkeypatch.setattr(graph, "MAX_LINES", 2)
    out = overall.entities(store.open_store(database.DB_PATH))
    assert out["lines"] == {"shown": 2, "total": 6, "max": 2}
    assert [x["label"] for x in out["links"]] == ["rel-2", "rel-3"]  # the newest relations
