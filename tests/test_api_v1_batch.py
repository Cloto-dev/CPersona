"""The write route of the versioned API (``POST /api/v1/batch``), on the local service and an HTTP server.

Each operation is the tool a client would have called, so what these tests pin
is the route's own part: which server has it, that a malformed request runs
nothing, that operations are answered in their places and do not stop each
other, and that a dry run writes nothing while answering from the write's own
checks.
"""

import contextlib
import json
import logging

import httpx
import pytest
import pytest_asyncio

from cpersona import acl, batch, config, database, server, session, vector
from cpersona.dashboard import graph, overall, remote
from cpersona.database import get_db

TOKEN = "bearer-for-tests"
PORT = 48778
LOCAL_HOST = f"127.0.0.1:{PORT}"
AGENT = "importer-agent"


@pytest_asyncio.fixture
async def db(monkeypatch):
    conn = await get_db()
    for table in ("memories", "episodes"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    remote.clear()
    graph.clear_cache()
    overall.clear_cache()
    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(config, "DASHBOARD", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", True)
    # bug-1026: served only where people can reach it.
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://memory.example.com")
    monkeypatch.setattr(config, "HTTP_WRITE_ROUTE", True)
    session.reset_pauses_for_tests()
    yield conn
    acl.activate(None)
    session.reset_pauses_for_tests()
    remote.clear()


def _apps(stopping=lambda: False):
    async def endpoint(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"mcp"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    local = server._build_local_service_app(TOKEN, PORT, endpoint, lifespan, server._Activity(), lambda: None, stopping)
    http = server._build_http_app(TOKEN, endpoint, lifespan, acl_config=acl.active_config())
    return {"local": local, "remote": http}


async def _send(app, body, *, token=TOKEN, method="POST", raw=None, more=None):
    headers = {"host": LOCAL_HOST, "content-type": "application/json", **(more or {})}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    content = raw if raw is not None else json.dumps(body).encode()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{LOCAL_HOST}") as client:
        return await client.request(method, "/api/v1/batch", headers=headers, content=content)


async def _rows(conn, agent=AGENT):
    rows = await conn.execute_fetchall(
        "SELECT id, msg_id, content, timestamp, metadata, project_id, channel, locked FROM memories"
        " WHERE agent_id = ? ORDER BY id",
        (agent,),
    )
    return [dict(zip(("id", "msg_id", "content", "timestamp", "metadata", "project_id", "channel", "locked"), row)) for row in rows]


async def _seed(conn, content, msg_id="", agent=AGENT, locked=0):
    # Under the source a store by this agent declares, so a second copy of the
    # text is this agent's duplicate and not another producer's row.
    cur = await conn.execute(
        "INSERT INTO memories (agent_id, msg_id, content, timestamp, locked, source)"
        " VALUES (?, ?, ?, '2026-10-01T00:00:00+00:00', ?, ?)",
        (agent, msg_id, content, locked, json.dumps({"type": "Agent", "id": agent})),
    )
    await conn.commit()
    return cur.lastrowid


def _request(*ops, **more):
    return {"agent_id": AGENT, "ops": list(ops), **more}


# ---- What a batch writes


@pytest.mark.asyncio
async def test_an_add_is_stored_as_the_store_tool_stores_it(db):
    response = await _send(
        _apps()["local"],
        _request(
            {
                "op": "add",
                "id": "note:one",
                "content": "(imported from a notebook, 2026-12-09)\nthe first note",
                "timestamp": "2025-03-04T05:06:07+00:00",
                "metadata": {"imported_from": {"batch": "b-1", "time_source": "recorded"}},
            },
            project_id="proj",
            channel="notes",
        ),
    )
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["ok"] is True and out["dry_run"] is False
    (result,) = out["results"]
    assert result["result"] == "stored"
    (row,) = await _rows(db)
    assert row["id"] == result["id"]
    assert row["msg_id"] == "note:one"
    assert row["content"] == "(imported from a notebook, 2026-12-09)\nthe first note"
    assert row["timestamp"] == "2025-03-04T05:06:07+00:00"
    assert json.loads(row["metadata"]) == {"imported_from": {"batch": "b-1", "time_source": "recorded"}}
    assert (row["project_id"], row["channel"]) == ("proj", "notes")


@pytest.mark.asyncio
async def test_an_add_without_a_time_is_dated_when_it_was_written(db):
    response = await _send(_apps()["local"], _request({"op": "add", "id": "n", "content": "undated"}))
    assert response.json()["results"][0]["result"] == "stored"
    (row,) = await _rows(db)
    # The store's own clock, not an empty stamp: the column takes no empty value
    # and a row without a time is outside every time cue.
    assert row["timestamp"].startswith("20") and "T" in row["timestamp"]
    assert (row["project_id"], row["channel"]) == ("", "")


@pytest.mark.asyncio
async def test_an_add_with_a_time_the_server_cannot_read_is_refused_in_its_place(db):
    # bug-1065: the route runs the store tool, so it refuses what store refuses,
    # and the refusal does not stop the operation beside it.
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "add", "id": "a", "content": "said at 'now'", "timestamp": "now"},
            {"op": "add", "id": "b", "content": "said at a time", "timestamp": "2025-03-04T05:06:07+00:00"},
        ),
    )
    refused, stored = response.json()["results"]
    assert refused["result"] == "rejected" and "this server can read" in refused["reason"], refused
    assert stored["result"] == "stored", stored
    assert [row["msg_id"] for row in await _rows(db)] == ["b"]


@pytest.mark.asyncio
async def test_operations_are_answered_in_their_places_and_do_not_stop_each_other(db):
    kept = await _seed(db, "kept as it is", "k")
    edited = await _seed(db, "before the edit", "e")
    gone = await _seed(db, "to be deleted", "g")
    locked = await _seed(db, "locked text", "l", locked=1)
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "add", "id": "k", "content": "a second text under the first's id"},
            {"op": "update", "memory_id": locked, "content": "must not land"},
            {"op": "update", "memory_id": edited, "content": "after the edit"},
            {"op": "delete", "memory_id": locked},
            {"op": "delete", "memory_id": 999_999},
            {"op": "delete", "memory_id": gone},
            {"op": "add", "id": "new", "content": "a new record"},
        ),
    )
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert len(results) == 7
    assert (results[0]["result"], results[0]["id"]) == ("skipped", kept)
    assert results[1]["ok"] is False and "updated_id" not in results[1]
    assert results[2] == {"ok": True, "updated_id": edited}
    assert results[3]["ok"] is False
    assert results[4]["ok"] is False
    assert results[5] == {"ok": True, "deleted_id": gone}
    assert results[6]["result"] == "stored"
    rows = {row["id"]: row for row in await _rows(db)}
    assert rows[kept]["content"] == "kept as it is"
    assert rows[edited]["content"] == "after the edit"
    assert rows[locked]["content"] == "locked text"
    assert gone not in rows
    assert rows[results[6]["id"]]["content"] == "a new record"
    assert len(rows) == 4


@pytest.mark.asyncio
async def test_an_edit_or_delete_reaches_only_the_requests_agent(db):
    theirs = await _seed(db, "another agent's memory", agent="someone-else")
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "update", "memory_id": theirs, "content": "overwritten"},
            {"op": "delete", "memory_id": theirs},
        ),
    )
    assert [result["ok"] for result in response.json()["results"]] == [False, False]
    (row,) = await _rows(db, "someone-else")
    assert row["content"] == "another agent's memory"


async def _source(conn, row_id):
    ((source,),) = await conn.execute_fetchall("SELECT source FROM memories WHERE id = ?", (row_id,))
    return json.loads(source)


@pytest.mark.asyncio
async def test_an_add_is_stored_under_the_source_it_names(db):
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "add", "content": "typed by a person", "source": {"type": "User", "id": "desktop", "name": "Ada"}},
            # The store folds a legacy spelling, as it does for the tool.
            {"op": "add", "content": "an older spelling", "source": {"type": "user", "id": "desktop"}},
            # Empty says the producer is unknown, which is not the same as leaving it out.
            {"op": "add", "content": "from nobody known", "source": {}},
        ),
    )
    results = response.json()["results"]
    assert [result["result"] for result in results] == ["stored"] * 3, results
    assert [await _source(db, result["id"]) for result in results] == [
        {"type": "User", "id": "desktop", "name": "Ada"},
        {"type": "User", "id": "desktop"},
        {},
    ]


@pytest.mark.asyncio
async def test_an_add_without_a_source_is_stored_under_the_one_the_tool_gives(db):
    called = await server.registry._handlers["store"]({"agent_id": AGENT, "content": "through the tool"})
    response = await _send(_apps()["local"], _request({"op": "add", "content": "through the route"}))
    (sent,) = response.json()["results"]
    assert await _source(db, sent["id"]) == {"type": "Agent", "id": AGENT, "name": ""}
    assert await _source(db, sent["id"]) == await _source(db, called["id"])


@pytest.mark.asyncio
async def test_a_dry_run_reads_the_source_an_add_names(db):
    held = await _seed(db, "said once")
    ops = (
        {"op": "add", "content": "said once"},
        {"op": "add", "content": "said once", "source": {"type": "User", "id": "desktop"}},
    )
    for dry_run in (True, False):
        response = await _send(_apps()["local"], _request(*ops, dry_run=dry_run))
        own, other = response.json()["results"]
        assert (own["result"], own["id"]) == ("skipped", held), dry_run
        # One copy of a text is kept in a bucket, and this one is another producer's.
        assert other["result"] == "rejected" and "different source id" in other["reason"], dry_run
        assert other["existing_id"] == held and "id" not in other, dry_run


@pytest.mark.asyncio
async def test_a_dry_run_names_the_copy_in_the_place_it_would_write_to(db):
    # The shared copy is seen from every project and is in the way of none of them.
    await _seed(db, "said twice")
    place = {"project_id": "a-project", "channel": "a-channel"}
    said = {"op": "add", "content": "said twice"}
    bob, ada = ({**said, "source": {"type": "User", "id": who}} for who in ("bob", "ada"))
    (there,) = (await _send(_apps()["local"], _request(bob, **place))).json()["results"]
    for where, expected in ((place, "rejected"), ({**place, "channel": "another"}, "would_store")):
        (tried,) = (await _send(_apps()["local"], _request(ada, **where, dry_run=True))).json()["results"]
        assert (tried["result"], tried.get("existing_id")) == (
            expected, there["id"] if expected == "rejected" else None,
        ), where


@pytest.mark.asyncio
async def test_an_add_can_be_locked_in_the_same_operation(db):
    held = await _seed(db, "already here")
    theirs = await _seed(db, "another producer's")
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "add", "content": "to keep", "lock": True},
            {"op": "add", "content": "to leave open", "lock": False},
            {"op": "add", "content": "said nothing of a lock"},
            # As store does it: the row already there is the one asked for, and is locked.
            {"op": "add", "content": "already here", "lock": True},
            # Refused: no row is this add's, so none is locked.
            {"op": "add", "content": "another producer's", "source": {"type": "User", "id": "ada"}, "lock": True},
            {"op": "add", "content": "   ", "lock": True},
        ),
    )
    results = response.json()["results"]
    assert [(result["result"], result.get("locked")) for result in results] == [
        ("stored", True), ("stored", None), ("stored", None), ("skipped", True), ("rejected", False), ("rejected", False),
    ]
    assert (results[3]["id"], results[4]["existing_id"]) == (held, theirs)
    assert {row["content"]: row["locked"] for row in await _rows(db)} == {
        "already here": 1, "another producer's": 0, "to keep": 1, "to leave open": 0, "said nothing of a lock": 0,
    }


@pytest.mark.asyncio
async def test_a_lock_and_an_unlock_change_the_row_they_name(db):
    one, two = await _seed(db, "one"), await _seed(db, "two", locked=1)
    beside = await _seed(db, "beside them")
    app = _apps()["local"]
    response = await _send(app, _request({"op": "lock", "memory_id": one}, {"op": "unlock", "memory_id": two}))
    assert response.status_code == 200, response.text
    assert response.json()["results"] == [{"ok": True, "locked_id": one}, {"ok": True, "unlocked_id": two}]
    assert {row["id"]: row["locked"] for row in await _rows(db)} == {one: 1, two: 0, beside: 0}
    # Asked again they are answered alike, and the rows stay as they are.
    again = await _send(app, _request({"op": "lock", "memory_id": one}, {"op": "unlock", "memory_id": two}))
    assert again.json()["results"] == response.json()["results"]
    assert {row["id"]: row["locked"] for row in await _rows(db)} == {one: 1, two: 0, beside: 0}


@pytest.mark.asyncio
async def test_a_lock_holds_for_the_operations_after_it_until_an_unlock(db):
    kept, gone = await _seed(db, "kept"), await _seed(db, "gone")
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "lock", "memory_id": kept},
            {"op": "delete", "memory_id": kept},
            {"op": "update", "memory_id": kept, "content": "must not land"},
            {"op": "lock", "memory_id": gone},
            {"op": "delete", "memory_id": gone},
            {"op": "unlock", "memory_id": gone},
            {"op": "delete", "memory_id": gone},
        ),
    )
    results = response.json()["results"]
    assert [result["ok"] for result in results] == [True, False, False, True, False, True, True], results
    assert "locked" in results[1]["error"] and "locked" in results[4]["error"]
    assert results[6] == {"ok": True, "deleted_id": gone}
    assert [(row["id"], row["content"], row["locked"]) for row in await _rows(db)] == [(kept, "kept", 1)]


@pytest.mark.asyncio
async def test_a_lock_or_unlock_that_finds_no_row_of_the_agent_is_refused_in_its_place(db):
    open_row = await _seed(db, "another agent's", agent="someone-else")
    locked_row = await _seed(db, "another agent's, locked", agent="someone-else", locked=1)
    mine = await _seed(db, "mine")
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "lock", "memory_id": open_row},
            {"op": "unlock", "memory_id": locked_row},
            {"op": "lock", "memory_id": 999_999},
            {"op": "unlock", "memory_id": 999_999},
            {"op": "lock", "memory_id": mine},
        ),
    )
    *refused, done = response.json()["results"]
    # One message for a row that is not there and one that is another agent's.
    assert refused == [
        {"ok": False, "error": f"Memory {row} not found, not owned by agent, or locked"}
        for row in (open_row, locked_row, 999_999, 999_999)
    ]
    assert done == {"ok": True, "locked_id": mine}
    assert [row["locked"] for row in await _rows(db, "someone-else")] == [0, 1]
    assert [row["locked"] for row in await _rows(db)] == [1]


@pytest.mark.asyncio
async def test_a_failing_tool_is_answered_in_its_place(db, monkeypatch):
    real = server.registry._handlers["store"]

    async def store(arguments):
        if arguments["content"] == "boom":
            raise RuntimeError("the handler broke")
        return await real(arguments)

    monkeypatch.setitem(server.registry._handlers, "store", store)
    response = await _send(
        _apps()["local"],
        _request({"op": "add", "content": "boom"}, {"op": "add", "content": "after the failure"}),
    )
    first, second = response.json()["results"]
    assert first == {"ok": False, "error": "the handler broke"}
    assert second["result"] == "stored"
    assert [row["content"] for row in await _rows(db)] == ["after the failure"]


# ---- A dry run


class _NoEmbedding:
    """An embedding client that must not be asked."""

    _http_url = None

    def __init__(self):
        self.asked = 0

    async def embed(self, texts):
        self.asked += 1
        raise AssertionError("a dry run computed an embedding")


@pytest.mark.asyncio
async def test_a_dry_run_answers_from_the_writes_own_checks_and_writes_nothing(db, monkeypatch):
    held = await _seed(db, "already here", "dup")
    edited = await _seed(db, "before the edit", "e")
    locked = await _seed(db, "locked text", "l", locked=1)
    before = await _rows(db)
    client = _NoEmbedding()
    monkeypatch.setattr(vector, "_embedding_client", client)
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "add", "id": "fresh", "content": "a record the store does not hold"},
            {"op": "add", "id": "dup", "content": "another text under a held id"},
            {"op": "add", "content": "already here"},
            {"op": "add", "content": "[Memory from 2026-01-01]"},
            {"op": "update", "memory_id": edited, "content": "after the edit"},
            {"op": "update", "memory_id": edited, "content": "locked text"},
            {"op": "update", "memory_id": locked, "content": "must not land"},
            {"op": "delete", "memory_id": edited},
            {"op": "delete", "memory_id": locked},
            {"op": "delete", "memory_id": 999_999},
            dry_run=True,
        ),
    )
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["dry_run"] is True
    results = out["results"]
    assert results[0] == {"ok": True, "result": "would_store", "dry_run": True}
    assert (results[1]["result"], results[1]["id"]) == ("skipped", held)
    assert (results[2]["result"], results[2]["id"]) == ("skipped", held)
    assert results[3]["result"] == "rejected"
    assert results[4] == {"ok": True, "dry_run": True, "would_update_id": edited}
    # Another row of the bucket holds that text, which the edit's own check refuses.
    assert results[5]["ok"] is False and str(locked) in results[5]["error"]
    assert results[6]["ok"] is False
    assert results[7] == {"ok": True, "dry_run": True, "would_delete_id": edited}
    assert results[8]["ok"] is False
    assert results[9]["ok"] is False
    assert await _rows(db) == before
    assert client.asked == 0


@pytest.mark.asyncio
async def test_a_dry_run_of_a_lock_and_an_unlock_changes_neither_row(db):
    free, held = await _seed(db, "free"), await _seed(db, "held", locked=1)
    theirs = await _seed(db, "another agent's", agent="someone-else")
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "lock", "memory_id": free},
            {"op": "unlock", "memory_id": held},
            {"op": "lock", "memory_id": 999_999},
            {"op": "unlock", "memory_id": 999_999},
            {"op": "lock", "memory_id": theirs},
            {"op": "unlock", "memory_id": theirs},
            dry_run=True,
        ),
    )
    assert response.json()["results"] == [
        {"ok": True, "dry_run": True, "would_lock_id": free},
        {"ok": True, "dry_run": True, "would_unlock_id": held},
        *(
            {"ok": False, "error": f"Memory {row} not found, not owned by agent, or locked"}
            for row in (999_999, 999_999, theirs, theirs)
        ),
    ]
    assert {row["id"]: row["locked"] for row in await _rows(db)} == {free: 0, held: 1}


@pytest.mark.asyncio
async def test_a_dry_run_of_an_add_with_a_lock_neither_adds_nor_locks(db):
    held = await _seed(db, "already here")
    before = await _rows(db)
    response = await _send(
        _apps()["local"],
        _request(
            {"op": "add", "content": "a new one", "lock": True},
            {"op": "add", "content": "already here", "lock": True},
            dry_run=True,
        ),
    )
    new, there = response.json()["results"]
    assert new == {"ok": True, "result": "would_store", "dry_run": True, "locked": False}
    assert (there["result"], there["id"], there["locked"]) == ("skipped", held, False)
    assert await _rows(db) == before


@pytest.mark.asyncio
async def test_a_dry_run_answers_from_the_store_as_it_is(db):
    # Nothing is written, so an operation does not meet what those before it would do.
    held = await _seed(db, "held", locked=1)
    ops = ({"op": "unlock", "memory_id": held}, {"op": "delete", "memory_id": held})
    tried = (await _send(_apps()["local"], _request(*ops, dry_run=True))).json()["results"]
    assert [result["ok"] for result in tried] == [True, False]
    done = (await _send(_apps()["local"], _request(*ops))).json()["results"]
    assert [result["ok"] for result in done] == [True, True]
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_dry_run_says_when_the_text_would_be_cut(db, monkeypatch):
    row = await _seed(db, "short")
    long = "x" * (config.MAX_CONTENT_LENGTH + 10)
    response = await _send(
        _apps()["local"],
        _request({"op": "add", "content": long}, {"op": "update", "memory_id": row, "content": long + "y"}, dry_run=True),
    )
    add, update = response.json()["results"]
    assert add == {"ok": True, "result": "would_store", "dry_run": True, "truncated": True}
    assert update == {"ok": True, "dry_run": True, "would_update_id": row, "truncated": True}


@pytest.mark.asyncio
async def test_a_dry_run_does_not_outlast_its_request(db, monkeypatch):
    app = _apps()["local"]
    real = server.registry._handlers["delete_memory"]

    async def delete(arguments):
        raise RuntimeError("broke during a dry run")

    monkeypatch.setitem(server.registry._handlers, "delete_memory", delete)
    dry = await _send(app, _request({"op": "add", "content": "first"}, {"op": "delete", "memory_id": 1}, dry_run=True))
    assert [result["ok"] for result in dry.json()["results"]] == [True, False]
    assert session.PREVIEW.get() is False
    monkeypatch.setitem(server.registry._handlers, "delete_memory", real)
    assert await _rows(db) == []
    wet = await _send(app, _request({"op": "add", "content": "first"}))
    assert wet.json()["results"][0]["result"] == "stored"
    assert [row["content"] for row in await _rows(db)] == ["first"]


@pytest.mark.asyncio
async def test_a_tool_called_by_its_name_is_never_a_dry_run(db):
    # No argument of the tool reaches the flag the route sets.
    out = await server.registry._handlers["store"]({"agent_id": AGENT, "content": "written", "dry_run": True})
    assert out["result"] == "stored"
    ((row_id, content),) = [(row["id"], row["content"]) for row in await _rows(db)]
    assert content == "written"
    for tool, answer, locked in (("lock_memory", "locked_id", 1), ("unlock_memory", "unlocked_id", 0)):
        out = await server.registry._handlers[tool]({"agent_id": AGENT, "memory_id": row_id, "dry_run": True})
        assert out == {"ok": True, answer: row_id}
        assert [row["locked"] for row in await _rows(db)] == [locked]


# ---- Which server has the route, and who may use it


@pytest.mark.asyncio
async def test_an_http_server_writes_as_the_local_service_does(db):
    apps = _apps()
    for name in ("local", "remote"):
        response = await _send(apps[name], _request({"op": "add", "id": f"notes:{name}", "content": f"sent to {name}"}))
        assert response.status_code == 200, (name, response.text)
        assert response.json()["results"][0]["result"] == "stored", name
    assert [(row["msg_id"], row["content"]) for row in await _rows(db)] == [
        ("notes:local", "sent to local"),
        ("notes:remote", "sent to remote"),
    ]


@pytest.mark.asyncio
async def test_an_http_server_without_the_api_has_no_write_route(db, monkeypatch):
    # Without the dashboard and the write route there is no API: the path is the MCP endpoint's.
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", False)
    monkeypatch.setattr(config, "HTTP_WRITE_ROUTE", False)
    response = await _send(_apps()["remote"], _request({"op": "add", "content": "sent to a server"}))
    assert response.text == "mcp"
    assert await _rows(db) == []


async def _read(app, row_id):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{LOCAL_HOST}") as client:
        return await client.get(
            "/api/v1/memory", params={"id": row_id}, headers={"host": LOCAL_HOST, "Authorization": f"Bearer {TOKEN}"}
        )


@pytest.mark.asyncio
async def test_a_server_with_the_remote_dashboard_opens_no_write_route_unless_asked(db, monkeypatch):
    # The read API the dashboard brings is served; the write route is its own setting, off unless set.
    row = await _seed(db, "already there")
    monkeypatch.setattr(config, "HTTP_WRITE_ROUTE", False)
    app = _apps()["remote"]
    response = await _send(app, _request({"op": "add", "content": "sent to a server"}))
    assert response.status_code == 404 and response.json()["ok"] is False
    assert (await _read(app, row)).json()["content"] == "already there"
    assert [r["content"] for r in await _rows(db)] == ["already there"]


def test_the_write_route_is_off_unless_set():
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "CPERSONA_HTTP_WRITE_ROUTE"}
    read = [sys.executable, "-c", "from cpersona import config; print(config.HTTP_WRITE_ROUTE)"]
    assert subprocess.run(read, env=env, capture_output=True, text=True, check=True).stdout.strip() == "False"
    env["CPERSONA_HTTP_WRITE_ROUTE"] = "true"
    assert subprocess.run(read, env=env, capture_output=True, text=True, check=True).stdout.strip() == "True"


@pytest.mark.asyncio
async def test_the_write_route_brings_the_read_api_without_the_dashboard(db, monkeypatch):
    # An import reads back the rows it wrote, so the read API comes with the route;
    # the dashboard does not.
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", False)
    app = _apps()["remote"]
    response = await _send(app, _request({"op": "add", "content": "sent to a server"}))
    assert response.status_code == 200
    (written,) = response.json()["results"]
    assert (await _read(app, written["id"])).json()["content"] == "sent to a server"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{LOCAL_HOST}") as client:
        # No dashboard: its path is the MCP endpoint's, behind the bearer check.
        assert (await client.get("/dashboard/", headers={"host": LOCAL_HOST})).status_code == 401
        page = await client.get("/dashboard/", headers={"host": LOCAL_HOST, "Authorization": f"Bearer {TOKEN}"})
        assert page.text == "mcp"
        link = await client.post("/api/v1/dashboard/link", headers={"host": LOCAL_HOST, "Authorization": f"Bearer {TOKEN}"})
    assert link.status_code == 404


@pytest.mark.asyncio
async def test_without_the_token_nothing_is_written(db):
    for name, app in _apps().items():
        for token in (None, "wrong"):
            response = await _send(app, _request({"op": "add", "content": "x"}), token=token)
            assert response.status_code == 401, (name, token)
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_dashboard_session_does_not_write_on_an_http_server(db):
    # The remote dashboard's cookie is let past the bearer check below its own
    # prefix only. A page a browser has open elsewhere cannot write with it.
    cookie = remote.redeem(remote.issue_link(), config.DB_PATH, bearer=TOKEN)
    assert cookie
    headers = {"cookie": f"{remote.COOKIE}={cookie}"}
    app = _apps()["remote"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://server.example") as client:
        # The session is good: the dashboard serves it without a token.
        assert (await client.get("/dashboard/api/overview", headers=headers)).status_code == 200
        response = await client.post("/api/v1/batch", headers=headers, json=_request({"op": "add", "content": "x"}))
    assert response.status_code == 401
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_dashboard_session_held_in_the_tab_does_not_write_on_an_http_server(db, monkeypatch):
    # On a plain-http address the dashboard's session is a token the page holds and
    # sends as a bearer. It is the dashboard's own, not one the bearer check takes.
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "http://127.0.0.1:8402")
    app = _apps()["remote"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8402") as client:
        opened = await client.post("/dashboard/api/session", headers={"x-dashboard-code": remote.issue_link()})
        assert opened.status_code == 200 and "set-cookie" not in opened.headers
        held = {"authorization": f"Bearer {opened.json()['token']}"}
        # The session is good: the dashboard serves it.
        assert (await client.get("/dashboard/api/overview", headers=held)).status_code == 200
        response = await client.post("/api/v1/batch", headers=held, json=_request({"op": "add", "content": "x"}))
    assert response.status_code == 401
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_request_from_another_site_writes_nothing_on_an_http_server(db):
    body = _request({"op": "add", "content": "sent from a page"})
    response = await _send(_apps()["remote"], body, more={"origin": "https://elsewhere.example"})
    assert response.status_code == 403
    # The Origin a sandboxed frame or a redirect across sites sends is not one to serve either.
    assert (await _send(_apps()["remote"], body, more={"origin": "null"})).status_code == 403
    assert await _rows(db) == []
    # Without the Origin a page would send, the same request writes.
    assert (await _send(_apps()["remote"], body)).status_code == 200


@pytest.mark.asyncio
async def test_each_request_leaves_one_line_in_the_servers_log_and_no_text(db, caplog):
    caplog.set_level(logging.INFO, logger="cpersona.server")
    body = _request({"op": "add", "content": "a secret line"}, {"op": "add", "content": "another"}, {"op": "delete", "memory_id": 999999})
    assert (await _send(_apps()["remote"], body)).status_code == 200
    assert (await _send(_apps()["remote"], {**body, "dry_run": True})).status_code == 200
    assert (await _send(_apps()["remote"], {"agent_id": AGENT, "ops": []})).status_code == 400
    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("write route: ")]
    assert lines == [
        f"write route: the server's token: agent {AGENT}, 3 operations (add 2, delete 1); 2 answered ok, 1 not",
        f"write route: the server's token: agent {AGENT}, 3 operations (add 2, delete 1) as a dry run; 2 answered ok, 1 not",
        "write route: the server's token: refused with 400; nothing was run",
    ]
    assert not any("secret" in record.getMessage() for record in caplog.records)


def test_the_log_line_counts_the_locks_and_the_unlocks():
    ops = [{"op": op, "memory_id": 1} for op in ("lock", "unlock", "lock", "delete")]
    answer = {"ok": True, "dry_run": False, "results": [{"ok": True}] * 3 + [{"ok": False}]}
    assert batch.summary({"agent_id": AGENT, "ops": ops}, 200, answer) == (
        f"the server's token: agent {AGENT}, 4 operations (delete 1, lock 2, unlock 1); 3 answered ok, 1 not"
    )


def test_the_log_line_counts_only_a_true_ok_and_takes_any_answer():
    # The line is written after the writes are committed, so no answer may make it
    # raise; an operation is answered ok only when its tool said exactly that.
    answer = {"ok": True, "dry_run": False, "results": [{"ok": True}, {"ok": 1}, {"error": "no ok at all"}]}
    payload = {"agent_id": AGENT, "ops": [{"op": "delete", "memory_id": n} for n in (1, 2, 3)]}
    assert batch.summary(payload, 200, answer).endswith("3 operations (delete 3); 1 answered ok, 2 not")


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("x\n2026-12-18 10:00:00 cpersona.acl WARNING: ACL denial", "x\\n2026-12-18 10:00:00 cpersona.acl WARNING: ACL denial"),
        ("x\r\x1b[31m", "x\\r\\x1b[31m"),
        ("a\u2028b\u2029c", "a\\u2028b\\u2029c"),
        ("a\u202eb", "a\\u202eb"),
        ("記憶の係", "記憶の係"),
    ],
)
def test_the_log_line_cannot_be_forged_through_a_name(name, shown):
    # The agent comes from the request, and the client from the access table: a
    # control, format or line-separator character in either is written as its
    # escape, and the line stays one line. Other characters are kept.
    answer = {"ok": True, "dry_run": False, "results": [{"ok": False, "error": "refused"}]}
    line = batch.summary({"agent_id": name, "ops": [{"op": "delete", "memory_id": 1}]}, 200, answer, name)
    assert line == f"client {shown}: agent {shown}, 1 operations (delete 1); 0 answered ok, 1 not"
    assert len(line.splitlines()) == 1


@pytest.mark.asyncio
async def test_a_request_cannot_add_a_line_to_the_servers_log(db, caplog):
    caplog.set_level(logging.INFO, logger="cpersona.server")
    forged = "x\n2026-12-18 10:00:00,000 cpersona.acl WARNING: ACL denial: client=admin"
    body = {"agent_id": forged, "ops": [{"op": "delete", "memory_id": 999999}]}
    assert (await _send(_apps()["remote"], body)).status_code == 200
    (line,) = [record.getMessage() for record in caplog.records if record.getMessage().startswith("write route: ")]
    assert len(line.splitlines()) == 1 and "agent x\\n2026-12-18" in line


def test_the_log_line_names_the_client_that_sent_the_request():
    answer = {"ok": True, "dry_run": False, "results": [{"ok": True}, {"ok": False, "error": "locked"}]}
    payload = {"agent_id": AGENT, "ops": [{"op": "update", "memory_id": 1, "content": "x"}, {"op": "delete", "memory_id": 2}]}
    assert batch.summary(payload, 200, answer, "importer") == (
        f"client importer: agent {AGENT}, 2 operations (update 1, delete 1); 1 answered ok, 1 not"
    )


@pytest.mark.asyncio
async def test_the_route_takes_post_only(db):
    for name, app in _apps().items():
        for method in ("GET", "HEAD", "PUT", "DELETE", "PATCH"):
            response = await _send(app, _request({"op": "add", "content": "x"}), method=method)
            assert response.status_code == 405, (name, method)
            assert response.headers["allow"] == "POST"
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_stopping_service_writes_nothing(db):
    response = await _send(_apps(stopping=lambda: True)["local"], _request({"op": "add", "content": "x"}))
    assert response.status_code == 503
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_with_an_access_table_each_operation_is_the_local_callers_tool_call(db):
    mine = await _seed(db, "readable only", agent="read-only")
    acl.activate(
        acl.AclConfig(
            grants_by_client={"local": {AGENT: acl.PERM_WRITE, "read-only": acl.PERM_READ}}, token_entries=()
        )
    )
    app = _apps()["local"]
    allowed = await _send(app, _request({"op": "add", "content": "granted"}))
    assert allowed.json()["results"][0]["result"] == "stored"
    for agent in ("read-only", "no-grant"):
        refused = await _send(
            app,
            {
                "agent_id": agent,
                "ops": [
                    {"op": "add", "content": "not granted"},
                    {"op": "update", "memory_id": mine, "content": "not granted"},
                    {"op": "delete", "memory_id": mine},
                ],
            },
        )
        assert refused.status_code == 200
        assert [result.get("ok") for result in refused.json()["results"]] == [False, False, False], agent
    assert [row["content"] for row in await _rows(db)] == ["granted"]
    assert [row["content"] for row in await _rows(db, "read-only")] == ["readable only"]
    assert await _rows(db, "no-grant") == []


@pytest.mark.asyncio
async def test_with_an_access_table_a_lock_needs_what_the_lock_tools_need(db, monkeypatch):
    mine = await _seed(db, "written by the client")
    free = await _seed(db, "readable only", agent="read-only")
    held = await _seed(db, "readable only, locked", agent="read-only", locked=1)
    acl.activate(
        acl.AclConfig(
            grants_by_client={"local": {AGENT: acl.PERM_WRITE, "read-only": acl.PERM_READ}}, token_entries=()
        )
    )
    app = _apps()["local"]
    body = {"agent_id": "read-only", "ops": [{"op": "lock", "memory_id": free}, {"op": "unlock", "memory_id": held}]}
    for dry_run in (False, True):
        refused = (await _send(app, {**body, "dry_run": dry_run})).json()["results"]
        assert [(result["ok"], result["tool"], result["required"]) for result in refused] == [
            (False, "lock_memory", "read-write"),
            (False, "unlock_memory", "read-write"),
        ]
    assert [row["locked"] for row in await _rows(db, "read-only")] == [0, 1]
    allowed = await _send(app, _request({"op": "lock", "memory_id": mine}))
    assert allowed.json()["results"] == [{"ok": True, "locked_id": mine}]
    # The table's row for each lock tool decides, not the one for store: a client that
    # may store and not lock or unlock is let do the first alone.
    for tool in ("lock_memory", "unlock_memory"):
        monkeypatch.setitem(acl.ACL_CLASSIFICATION, tool, lambda args: [(acl.WILDCARD, acl.PERM_WRITE)])
    response = await _send(
        app,
        _request({"op": "add", "content": "granted"}, {"op": "lock", "memory_id": mine}, {"op": "unlock", "memory_id": mine}),
    )
    assert [result["ok"] for result in response.json()["results"]] == [True, False, False]
    assert [(row["content"], row["locked"]) for row in await _rows(db)] == [("written by the client", 1), ("granted", 0)]


@pytest.mark.asyncio
async def test_a_refused_add_names_only_a_row_its_caller_can_read(db):
    # The same text under another source, held by the agent, by one the client only
    # reads, and by one it has no grant for.
    text = "said by several"
    held = {agent: await _seed(db, text, agent=agent) for agent in (AGENT, "read-only", "no-grant")}
    add = {"op": "add", "content": text, "source": {"type": "User", "id": "ada"}}
    acl.activate(
        acl.AclConfig(
            grants_by_client={"writer": {AGENT: acl.PERM_WRITE, "empty": acl.PERM_WRITE, "read-only": acl.PERM_READ}},
            token_entries=(("writer-token", "writer"),),
        )
    )
    app = _apps()["remote"]

    async def answer(agent):
        response = await _send(app, {"agent_id": agent, "ops": [add]}, token="writer-token")
        return response.json()["results"][0]

    mine = await answer(AGENT)
    assert (mine["result"], mine["existing_id"]) == ("rejected", held[AGENT])
    # The caller that was given the id reads the row with it.
    token = acl.set_principal(acl.Principal(client_id="writer"))
    try:
        read = await server.registry._handlers["get_contents"]({"agent_id": AGENT, "refs": [f"mem:{held[AGENT]}"]})
    finally:
        acl.reset_principal(token)
    assert text in json.dumps(read), read
    for agent in ("read-only", "no-grant"):
        refused = await answer(agent)
        assert refused["error"] == "permission_denied" and "existing_id" not in refused, refused
    # Copies of agents beside it do not answer an agent that has none.
    assert (await answer("empty"))["result"] == "stored"


@pytest.mark.asyncio
async def test_on_an_http_server_each_operation_is_the_token_holders_tool_call(db, caplog):
    caplog.set_level(logging.INFO, logger="cpersona.server")
    mine = await _seed(db, "readable only", agent="read-only")
    acl.activate(
        acl.AclConfig(
            grants_by_client={"writer": {AGENT: acl.PERM_WRITE, "read-only": acl.PERM_READ}},
            token_entries=(("writer-token", "writer"),),
        )
    )
    app = _apps()["remote"]
    allowed = await _send(app, _request({"op": "add", "content": "granted"}), token="writer-token")
    assert allowed.json()["results"][0]["result"] == "stored"
    for agent in ("read-only", "no-grant"):
        refused = await _send(
            app,
            {
                "agent_id": agent,
                "ops": [
                    {"op": "add", "content": "not granted"},
                    {"op": "update", "memory_id": mine, "content": "not granted"},
                    {"op": "delete", "memory_id": mine},
                ],
            },
            token="writer-token",
        )
        assert refused.status_code == 200
        assert [result.get("ok") for result in refused.json()["results"]] == [False, False, False], agent
    # With a table, the server's own token is not one of its clients'.
    assert (await _send(app, _request({"op": "add", "content": "x"}))).status_code == 401
    assert [row["content"] for row in await _rows(db)] == ["granted"]
    assert [row["content"] for row in await _rows(db, "read-only")] == ["readable only"]
    assert await _rows(db, "no-grant") == []
    # The log names the client a request came from, as the access table knows it.
    logged = [record.getMessage() for record in caplog.records if record.getMessage().startswith("write route: ")]
    assert logged[0] == f"write route: client writer: agent {AGENT}, 1 operations (add 1); 1 answered ok, 0 not"
    assert logged[1] == "write route: client writer: agent read-only, 3 operations (add 1, update 1, delete 1); 0 answered ok, 3 not"


@pytest.mark.asyncio
async def test_a_client_scoped_per_user_writes_its_own_users_records_only(db, tmp_path):
    # Such a client signs in through an identity provider, and the server's bearer
    # check puts the person on the request as it does for the MCP endpoint.
    from cpersona import aliases

    issuer = "https://auth.example.com"
    client = f"oauth:{issuer}:people"
    acl.activate(
        acl.AclConfig(
            grants_by_client={client: {"*": acl.PERM_WRITE}}, token_entries=(), per_subject_clients=frozenset({client})
        )
    )
    acl.activate_ledger(aliases.AliasLedger(str(tmp_path / "alias_ledger.json")))

    async def as_person(subject, body):
        token = acl.set_principal(acl.Principal(client_id=client, issuer=issuer, subject=subject))
        try:
            status, out = await server._batch_writes(body)
        finally:
            acl.reset_principal(token)
        assert status == 200, out
        return out["results"]

    try:
        (theirs,) = await as_person("user-2", {"agent_id": "@me", "ops": [{"op": "add", "content": "user two's"}]})
        assert theirs["result"] == "stored", theirs
        their_alias, their_row = theirs["resolved_agent_id"], theirs["id"]
        (mine,) = await as_person("user-1", {"agent_id": "@me", "ops": [{"op": "add", "content": "user one's"}]})
        assert mine["result"] == "stored" and mine["resolved_agent_id"] != their_alias
        across = await as_person(
            "user-1",
            {
                "agent_id": "@me",
                "ops": [{"op": "update", "memory_id": their_row, "content": "changed"}, {"op": "delete", "memory_id": their_row}],
            },
        )
        named = await as_person("user-1", {"agent_id": their_alias, "ops": [{"op": "delete", "memory_id": their_row}]})
        assert [result.get("ok") for result in across + named] == [False, False, False], across + named
        assert [row["content"] for row in await _rows(db, their_alias)] == ["user two's"]
        assert [row["content"] for row in await _rows(db, mine["resolved_agent_id"])] == ["user one's"]
        # A text the other person holds is no duplicate here; one's own is named when it is refused.
        add = {"op": "add", "content": "user two's", "source": {"type": "User", "id": "ada"}}
        (stored,) = await as_person("user-1", {"agent_id": "@me", "ops": [add]})
        assert stored["result"] == "stored" and "existing_id" not in stored, stored
        (refused,) = await as_person("user-1", {"agent_id": "@me", "ops": [{**add, "source": {"type": "User", "id": "bob"}}]})
        assert (refused["result"], refused["existing_id"]) == ("rejected", stored["id"])
    finally:
        acl.activate_ledger(None)


@pytest.mark.asyncio
async def test_a_paused_session_is_answered_as_its_tools_answer(db):
    await server.do_pause_persistence(ttl_seconds=60)
    response = await _send(_apps()["local"], _request({"op": "add", "content": "while paused"}))
    (result,) = response.json()["results"]
    assert result["persisted"] is False
    assert await _rows(db) == []


# ---- A request that is not well formed runs nothing


def _good():
    return {"op": "add", "content": "well formed"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        ["not", "an", "object"],
        {"ops": [_good()]},
        {"agent_id": "", "ops": [_good()]},
        {"agent_id": 7, "ops": [_good()]},
        {"agent_id": AGENT},
        {"agent_id": AGENT, "ops": []},
        {"agent_id": AGENT, "ops": "add"},
        {"agent_id": AGENT, "ops": [_good()], "session_key": "s"},
        {"agent_id": AGENT, "ops": [_good()], "dry_run": "yes"},
        {"agent_id": AGENT, "ops": [_good()], "project_id": 3},
        {"agent_id": AGENT, "ops": [_good()], "channel": None},
        {"agent_id": AGENT, "ops": [_good(), "add"]},
        {"agent_id": AGENT, "ops": [_good(), {"content": "no op"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "merge", "content": "x"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": ["add"], "content": "x"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "agent_id": "other"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "associations": {}}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "lock": "yes"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "update", "memory_id": 1, "content": "x", "lock": True}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "project_id": "p"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": 5}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "timestamp": None}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "metadata": "m"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "id": "i" * (config.MAX_KEY_FIELD_LENGTH + 1)}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "update", "memory_id": 1}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "update", "content": "x"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "update", "memory_id": "1", "content": "x"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "update", "memory_id": 1, "content": "x", "id": "i"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "delete"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "delete", "memory_id": 1.5}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "delete", "memory_id": 1, "content": "x"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "source": "user"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "source": None}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "add", "content": "x", "source": {"type": 1}}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "update", "memory_id": 1, "content": "x", "source": {}}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "lock"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "lock", "memory_id": "1"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "lock", "memory_id": 1, "agent_id": "other"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "unlock"}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "unlock", "memory_id": 1.5}]},
        {"agent_id": AGENT, "ops": [_good(), {"op": "unlock", "memory_id": 1, "session_key": "s"}]},
        {"agent_id": AGENT, "ops": [_good()] * (batch.MAX_OPS + 1)},
    ],
)
async def test_a_malformed_request_runs_none_of_its_operations(db, body):
    response = await _send(_apps()["local"], body)
    assert response.status_code == 400, response.text
    out = response.json()
    assert out["ok"] is False and "nothing was run" in out["error"]
    assert await _rows(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["lock", "unlock"])
async def test_a_lock_that_names_no_row_is_told_what_it_needs(db, op):
    response = await _send(_apps()["local"], _request(_good(), {"op": op}))
    assert (response.status_code, response.json()["error"]) == (400, f"ops[1] ({op}) needs memory_id; nothing was run")
    response = await _send(_apps()["local"], _request(_good(), {"op": op, "memory_id": 1, "content": "x"}))
    assert (response.status_code, response.json()["error"]) == (400, f"ops[1] ({op}) does not take content; nothing was run")
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_request_of_the_most_operations_runs(db):
    ops = [{"op": "add", "content": f"record {n}"} for n in range(batch.MAX_OPS)]
    response = await _send(_apps()["local"], _request(*ops))
    assert response.status_code == 200
    assert len(await _rows(db)) == batch.MAX_OPS


@pytest.mark.asyncio
async def test_a_body_that_is_not_json_runs_nothing(db):
    response = await _send(_apps()["local"], None, raw=b'{"agent_id": "a", "ops": [')
    assert response.status_code == 400
    assert "nothing was run" in response.json()["error"]


@pytest.mark.asyncio
async def test_a_body_past_the_servers_budget_is_refused_whatever_the_budgets_mode(db, monkeypatch):
    # In this mode the server's own middleware lets a long body through, so the
    # refusal seen here is the route's.
    monkeypatch.setattr(config, "HTTP_BODY_LIMIT_MODE", "off")
    monkeypatch.setattr(config, "HTTP_MAX_BODY_BYTES", 400)
    for name, app in _apps().items():
        fits = _request({"op": "add", "content": f"{name} " + "x" * 100})
        assert len(json.dumps(fits)) <= 400
        assert (await _send(app, fits)).status_code == 200, name
        response = await _send(app, _request({"op": "add", "content": "y" * 400}))
        assert response.status_code == 413, name
        assert response.json()["error"] == "The request is longer than 400 bytes; send fewer operations at a time."
    assert [row["content"] for row in await _rows(db)] == [f"{name} " + "x" * 100 for name in ("local", "remote")]
