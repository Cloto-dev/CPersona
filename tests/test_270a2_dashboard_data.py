"""The dashboard's data requests do work bounded by what they show (2.7.0a2).

- bug-965: a search took any number of words and any length, and each word ran a
  Python function over every visible memory, twice per request. A search past the
  bounds is refused before a row is read.
- bug-968: the network drew every memory, comparing each with every other, so its
  cost grew with the square of the store. It now draws the newest ``MAX_NODES`` by
  default, and says how many it left out with the counts it already sent.
- bug-980: the entities lens paired every two entities mentioned by one memory,
  whether or not they were shown, so names stacked on one memory made its cost
  grow with their square. It now pairs only the entities it shows, and reads a
  bounded number of their co-mentions.
"""

import numpy as np
import pytest
import pytest_asyncio

from cpersona import database
from cpersona.dashboard import graph, overall, store, web
from cpersona.database import get_db

NOW = "2026-10-24T00:00:00+00:00"


@pytest_asyncio.fixture
async def db():
    conn = await get_db()
    for table in (
        "memories",
        "episodes",
        "record_nodes",
        "record_blocks",
        "pending_memory_tasks",
        "entities",
        "entity_aliases",
        "entity_mentions",
        "relations",
    ):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    graph.clear_cache()
    overall.clear_cache()
    yield conn
    graph.clear_cache()
    overall.clear_cache()


async def _add(conn, content, ts=NOW, embedding=None):
    cur = await conn.execute(
        "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES ('a', ?, ?, ?)",
        (content, ts, embedding),
    )
    await conn.commit()
    return cur.lastrowid


def _open():
    return store.open_store(database.DB_PATH)


# ---- bug-965: the search panel
def _counting_fold(monkeypatch) -> list:
    """Count the calls of the fold function a store connection runs per row."""
    calls: list = []
    real = store._fold

    def fold(text):
        calls.append(1)
        return real(text)

    monkeypatch.setattr(store, "_fold", fold)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    # Each under 400 characters: refused for how many it holds, not for its length.
    [
        " ".join(["zzq"] * 40),
        " ".join(["-zzq"] * 40),
        "line:(" + " ".join(["zzq"] * 40) + ")",
        " ".join(["line:zzq"] * 40),
        " ".join(["path:zzq"] * 40),
    ],
    ids=["words", "exclusions", "one-line-group", "line-groups", "operators"],
)
async def test_bug_965_a_search_of_too_many_words_reads_no_row(db, monkeypatch, text):
    assert len(text) < 400
    for i in range(3):
        await _add(db, f"memory {i} with some text")
    calls = _counting_fold(monkeypatch)
    conn = _open()
    try:
        with pytest.raises(ValueError, match="search"):
            store.search(conn, text)
    finally:
        conn.close()
    # Refused before the query: not one row was folded.
    assert calls == []


@pytest.mark.asyncio
async def test_bug_965_an_over_long_search_is_refused_with_a_400(db):
    await _add(db, "a" * 50)
    status, out = web.answer(database.DB_PATH, "/api/search", {"q": '"' + "a" * 5000 + '"'}, "store")
    assert status == 400 and out["ok"] is False and "search" in out["error"]
    # A search of ordinary length still answers.
    status, out = web.answer(database.DB_PATH, "/api/search", {"q": '"' + "a" * 20 + '"'}, "store")
    assert status == 200 and out["total"] == 1


@pytest.mark.asyncio
async def test_bug_965_a_search_at_the_bounds_is_answered_and_one_past_them_is_not(db):
    n = store.SEARCH_MAX_TERMS
    words = [f"w{i}x" for i in range(n + 1)]
    mem = await _add(db, " ".join(words))
    await _add(db, " ".join(words[1:]))
    conn = _open()
    try:
        # Every word counts toward the bound, each part of a line: group too.
        assert [r["id"] for r in store.search(conn, " ".join(words[:n]))["rows"]] == [mem]
        assert [r["id"] for r in store.search(conn, "line:(" + " ".join(words[:n]) + ")")["rows"]] == [mem]
        for text in (" ".join(words), "line:(" + " ".join(words) + ")", " ".join(words[:n]) + " [locked]"):
            with pytest.raises(ValueError, match="search"):
                store.search(conn, text)
        # The length counts the text as typed.
        longest = '"w0x' + " " * (store.SEARCH_MAX_CHARS - 5) + '"'
        assert len(longest) == store.SEARCH_MAX_CHARS
        assert store.search(conn, longest)["total"] == 0
        with pytest.raises(ValueError, match="search"):
            store.search(conn, longest + " ")
    finally:
        conn.close()


# ---- bug-968: the network
def _ring(n: int) -> list[bytes]:
    """n distinct unit vectors round a quarter circle, so no two are equal."""
    angles = np.linspace(0.0, np.pi / 2, n, dtype=np.float64)
    return [np.asarray([np.cos(a), np.sin(a), 0.0, 0.0], dtype=np.float32).tobytes() for a in angles]


async def _many(db, n: int) -> list[int]:
    """n memories with vectors, one second apart, the last the newest."""
    rows = [
        ("a", f"note {i}", f"2026-10-01T{i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d}+00:00", v)
        for i, v in enumerate(_ring(n))
    ]
    await db.executemany("INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?, ?, ?, ?)", rows)
    await db.commit()
    async with db.execute("SELECT id FROM memories ORDER BY id") as cur:
        return [r[0] async for r in cur]


def _compared(monkeypatch) -> list[int]:
    """Record how many vectors each neighbour search compares."""
    sizes: list[int] = []
    real = graph._nearest_within

    def nearest(ids, vecs):
        sizes.append(len(ids))
        return real(ids, vecs)

    monkeypatch.setattr(graph, "_nearest_within", nearest)
    return sizes


@pytest.mark.asyncio
async def test_bug_968_the_whole_store_network_draws_the_newest_by_default(db, monkeypatch):
    n = (graph.MAX_NODES or 5_000) + 25
    ids = await _many(db, n)
    sizes = _compared(monkeypatch)
    status, out = web.answer(database.DB_PATH, "/api/graph", {"path": "[]"}, "store")
    assert status == 200
    # The page reads shown < total as "the newest N of M memories".
    assert out["total"] == n and out["shown"] == graph.MAX_NODES
    assert out["max_nodes"] == graph.MAX_NODES
    drawn = {x["mem"] for x in out["nodes"] if x["kind"] == "memory"}
    assert drawn == set(ids[-graph.MAX_NODES :])
    assert sizes and max(sizes) <= graph.MAX_NODES


@pytest.mark.asyncio
async def test_bug_968_an_entitys_network_draws_the_newest_by_default(db, monkeypatch):
    n = (graph.MAX_NODES or 5_000) + 25
    ids = await _many(db, n)
    cur = await db.execute(
        "INSERT INTO entities (agent_id, name, normalized, declared_by, created_at) VALUES ('a', 'X', 'x', 'a', ?)",
        (NOW,),
    )
    entity = cur.lastrowid
    await db.executemany(
        "INSERT INTO entity_mentions (entity_id, ref, declared_by, created_at) VALUES (?, ?, 'a', ?)",
        [(entity, f"mem:{i}", NOW) for i in ids],
    )
    await db.commit()
    sizes = _compared(monkeypatch)
    status, out = web.answer(database.DB_PATH, "/api/graph", {"entity": str(entity)}, "store")
    assert status == 200
    assert out["total"] == n and out["shown"] == graph.MAX_NODES
    drawn = {x["mem"] for x in out["nodes"] if x["kind"] == "memory"}
    assert drawn == set(ids[-graph.MAX_NODES :])
    assert sizes and max(sizes) <= graph.MAX_NODES


# ---- bug-980: the entities lens
async def _entity(db, name: str) -> int:
    cur = await db.execute(
        "INSERT INTO entities (agent_id, name, normalized, declared_by, created_at) VALUES ('a', ?, ?, 'a', ?)",
        (name, name.lower(), NOW),
    )
    return cur.lastrowid


async def _mention(db, pairs) -> None:
    await db.executemany(
        "INSERT INTO entity_mentions (entity_id, ref, declared_by, created_at) VALUES (?, ?, 'a', ?)",
        [(e, ref, NOW) for e, ref in pairs],
    )
    await db.commit()


class _Counted:
    """A connection that counts the rows its queries hand to Python."""

    def __init__(self, conn):
        self._conn, self.rows = conn, 0

    def _each(self, cur):
        for row in cur:
            self.rows += 1
            yield row

    def execute(self, *args):
        cur = self._conn.execute(*args)
        counted = self

        class _Cursor:
            def __iter__(self):
                return counted._each(cur)

            def fetchall(self):
                return list(counted._each(cur))

            def fetchone(self):
                row = cur.fetchone()
                counted.rows += row is not None
                return row

        return _Cursor()


def _work(conn) -> tuple[int, int, dict]:
    """The entities lens, with the SQLite VM steps it took (in hundreds) and the
    rows its queries handed to Python."""
    steps = [0]

    def tick():
        steps[0] += 1
        return 0

    counted = _Counted(conn)
    conn.set_progress_handler(tick, 100)
    try:
        out = overall.entities(counted)
    finally:
        conn.set_progress_handler(None, 0)
    return steps[0], counted.rows, out


@pytest.mark.asyncio
async def test_bug_980_co_mentions_cost_what_is_shown_not_the_names_stacked_on_a_memory(db, monkeypatch):
    monkeypatch.setattr(overall, "ENTITY_MAX_NODES", 4)
    shared = await _add(db, "the memory everyone mentions")
    others = [await _add(db, f"memory {i}") for i in range(3)]
    # Four entities named by four memories each: the ones the lens shows.
    shown = [await _entity(db, f"shown{i}") for i in range(4)]
    await _mention(db, [(e, f"mem:{m}") for e in shown for m in (shared, *others)])

    async def stack(count: int, start: int) -> None:
        # Names mentioned once each, all on the shared memory: never shown.
        extra = [await _entity(db, f"stacked{start + i}") for i in range(count)]
        await _mention(db, [(e, f"mem:{shared}") for e in extra])

    await stack(200, 0)
    conn = _open()
    small, small_rows, out = _work(conn)
    conn.close()
    await stack(200, 200)
    conn = _open()
    large, large_rows, out = _work(conn)
    conn.close()
    # Only the shown are drawn, joined by the four memories they share.
    assert {n["entity"] for n in out["nodes"]} == set(shown)
    co = {(x["s"], x["t"]): x["w"] for x in out["links"] if x["kind"] == "co"}
    assert co == {(f"e:{a}", f"e:{b}"): 4 for i, a in enumerate(shown) for b in shown[i + 1 :]}
    # The rows handed to Python do not grow with names that are not drawn ...
    assert large_rows == small_rows, (small_rows, large_rows)
    # ... and twice the stacked names cost about twice the database's work, the
    # linear count of mentions; pairing every two of them would cost four times.
    assert large < 2.5 * small, (small, large)


@pytest.mark.asyncio
async def test_bug_980_the_co_mentions_read_are_capped(db, monkeypatch):
    monkeypatch.setattr(overall, "ENTITY_MAX_CO_MENTIONS", 5)
    mems = [await _add(db, f"memory {i}") for i in range(10)]
    names = [await _entity(db, n) for n in ("X", "Y", "Z")]
    await _mention(db, [(e, f"mem:{m}") for e in names for m in mems])
    conn = _open()
    out = overall.entities(conn)
    conn.close()
    # Three names on ten memories are thirty co-mentions; five are read.
    co = [x for x in out["links"] if x["kind"] == "co"]
    assert sum(x["w"] for x in co) == 5
    assert {(x["s"], x["t"]) for x in co} <= {(f"e:{a}", f"e:{b}") for i, a in enumerate(names) for b in names[i + 1 :]}
