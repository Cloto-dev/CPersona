"""A page of a list reads a page of text (2.7.0b2).

bug-1085: the memory list, the search and the episode list sorted whole rows, so each
page carried the text of every record through the sort. The network view reads the
memory list 200 rows at a time, up to 25 pages, and drew nothing until the last one.
"""

import pytest
import pytest_asyncio

from cpersona import database
from cpersona.dashboard import store

ROWS = 30


@pytest_asyncio.fixture
async def lists():
    """The three lists over ROWS records, each with the name of the text it shows, and a
    count of the texts read. The order by time is neither that of the ids nor its
    reverse, and two records share each time."""
    db = await database.get_db()
    for table in ("memories", "episodes"):
        await db.execute(f"DELETE FROM {table}")
    for i in range(ROWS):
        when = f"2026-11-{1 + (i * 7 % ROWS) // 2:02d}T00:00:00+00:00"
        await db.execute(
            "INSERT INTO memories (agent_id, content, timestamp, recall_count) VALUES (?, ?, ?, ?)",
            ("claude", f"garden {i}", when, i % 4),
        )
        await db.execute(
            "INSERT INTO episodes (agent_id, summary, keywords, start_time) VALUES ('claude', ?, 'k', ?)",
            (f"garden {i}", when),
        )
    await db.commit()
    conn = store.open_store(database.DB_PATH)
    read = []

    def shown(text):
        read.append(text)
        return text

    conn.create_function("shown", 1, shown)
    for table, text in (("memories", "content"), ("episodes", "summary")):
        cols = [r["name"] for r in conn.execute(f"PRAGMA main.table_info({table})")]
        cols = ", ".join(f"shown({c}) AS {c}" if c == text else c for c in cols)
        conn.execute(f"CREATE TEMP VIEW {table} AS SELECT {cols} FROM main.{table}")
    yield {
        "memories": lambda **page: store.memories(conn, **page),
        "search": lambda **page: store.search(conn, "[recalled]", sort="recalled", **page),
        "episodes": lambda **page: store.episodes(conn, **page),
    }, read
    conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["memories", "episodes"])
async def test_a_page_reads_only_its_own_texts(lists, name):
    which, read = lists
    out = which[name](limit=4, offset=9)
    assert (out["total"], len(out["rows"])) == (ROWS, 4)
    # SQLite may ask the view for a text more than once, but never for another row's.
    assert set(read) == {r["snippet"] for r in out["rows"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["memories", "episodes"])
async def test_the_pages_make_up_the_whole_list_in_order(lists, name):
    which, _ = lists
    whole = [r["snippet"] for r in which[name](limit=ROWS)["rows"]]
    when = {f"garden {i}": ((i * 7 % ROWS) // 2, i) for i in range(ROWS)}
    assert whole == sorted(when, key=when.get, reverse=True)
    pages = [r["snippet"] for at in range(0, ROWS + 7, 7) for r in which[name](limit=7, offset=at)["rows"]]
    assert pages == whole


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["memories", "search", "episodes"])
async def test_a_page_asked_for_one_row_or_none_holds_the_first_row(lists, name):
    """A page is never empty where the list is not, and SQLite takes a limit below 0
    for no limit at all."""
    which, _ = lists
    first = which[name](limit=ROWS)["rows"][:1]
    assert len(first) == 1
    for limit in (1, 0, -1):
        assert which[name](limit=limit)["rows"] == first, limit


@pytest.mark.asyncio
async def test_a_search_reads_only_its_own_texts_and_keeps_its_order(lists):
    which, read = lists
    found = [i for i in range(ROWS) if i % 4]
    found.sort(key=lambda i: (i % 4, (i * 7 % ROWS) // 2, i), reverse=True)
    out = which["search"](limit=5, offset=6)
    assert out["total"] == len(found)
    assert [r["lines"] for r in out["rows"]] == [[f"garden {i}"] for i in found[6:11]]
    assert set(read) == {f"garden {i}" for i in found[6:11]}
