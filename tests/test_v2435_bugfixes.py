"""Regression tests for the v2.4.35 patch batch (bug-003 .. bug-008).

Each test pins the corrected behaviour of one audit finding so the fix cannot
silently regress:

- bug-003: HTTP Bearer middleware rejects a missing/blank/wrong token.
- bug-005: a malformed task payload is discarded instead of wedging the queue.
- bug-007: check_health(fix=true) duplicate-content repair is agent-scoped and
           never deletes a locked row.
- bug-008: an in-place content edit keeps the memories_fts index in sync (no
           stale trigram left matching the old wording).

bug-004 (migration robustness) and bug-006 (empty-summary archive) are covered
by test_schema_v9_migration.py and test_task_queue.py respectively.
"""

import pytest
import pytest_asyncio

# The scratch database and embeddings-off are pinned by tests/conftest.py.
from cpersona import session
from cpersona import admin_handlers
from cpersona import maintenance_handlers
from cpersona import memory_handlers
from cpersona import server
from cpersona import tasks
from cpersona.database import get_db


def _msg(content: str, msg_id: str = "") -> dict:
    return {"id": msg_id, "content": content, "source": {"User": "u"}}


@pytest_asyncio.fixture(autouse=True)
async def setup_db(monkeypatch):
    session.reset_pauses_for_tests()
    db = await get_db()
    await db.execute("DELETE FROM memories")
    await db.execute("DELETE FROM episodes")
    await db.execute("DELETE FROM profiles")
    await db.execute("DELETE FROM pending_memory_tasks")
    await db.commit()
    # monkeypatch so the process-wide queue is put back after the test.
    monkeypatch.setattr(tasks, "_task_queue", None)
    yield
    session.reset_pauses_for_tests()


# --------------------------------------------------------------------------
# bug-003 — HTTP Bearer auth
# --------------------------------------------------------------------------

async def _call_auth_middleware(auth_token: str, header: str | None = None, method: str = "POST"):
    app_reached = False
    sent = []

    async def dummy_app(scope, receive, send):
        nonlocal app_reached
        app_reached = True

    headers = [] if header is None else [(b"authorization", header.encode())]
    scope = {"type": "http", "method": method, "path": "/mcp", "headers": headers}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    middleware = server.BearerTokenMiddleware(dummy_app, auth_token=auth_token)
    await middleware(scope, receive, send)
    return app_reached, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("header", [None, ""])
async def test_auth_missing_or_blank_header_is_rejected(header):
    app_reached, sent = await _call_auth_middleware("s3cret", header)

    assert app_reached is False  # bug-003: header-less request must NOT pass
    assert sent[0]["status"] == 401
    assert (b"www-authenticate", b"Bearer") in sent[0]["headers"]


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["Bearer wrong", "Basic s3cret", "s3cret"])
async def test_auth_wrong_or_malformed_token_is_rejected(header):
    app_reached, sent = await _call_auth_middleware("s3cret", header)

    assert app_reached is False
    assert sent[0]["status"] == 401


@pytest.mark.asyncio
async def test_auth_correct_token_is_accepted():
    app_reached, sent = await _call_auth_middleware("s3cret", "Bearer s3cret")

    assert app_reached is True
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("header", [None, "Bearer wrong"])
async def test_auth_options_without_the_token_is_rejected(header):
    # bug-1021: a browser preflight is answered by CORSMiddleware, outside this
    # middleware, so an OPTIONS that reaches it needs the token like any method.
    app_reached, sent = await _call_auth_middleware("s3cret", header, method="OPTIONS")

    assert app_reached is False
    assert sent[0]["status"] == 401


@pytest.mark.asyncio
async def test_auth_options_with_the_token_passes_through():
    app_reached, sent = await _call_auth_middleware("s3cret", "Bearer s3cret", method="OPTIONS")

    assert app_reached is True
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("header", [None, "Bearer anything", "Basic anything"])
async def test_auth_disabled_passes_through(header):
    app_reached, sent = await _call_auth_middleware("", header)

    assert app_reached is True
    assert sent == []


# --------------------------------------------------------------------------
# bug-005 — task-queue poison-pill
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_malformed_payload_is_discarded_not_wedged():
    """A row with unparseable JSON payload must be dropped so the queue advances."""
    db = await get_db()
    # Hand-write a poison row (invalid JSON) ahead of a valid one.
    await db.execute(
        "INSERT INTO pending_memory_tasks (task_type, agent_id, payload) VALUES (?, ?, ?)",
        ("archive_episode", "agent-x", "{not valid json"),
    )
    await db.commit()

    queue = tasks.MemoryTaskQueue()
    task = await queue._fetch_next()
    # The poison row is discarded; with nothing valid behind it, fetch returns None.
    assert task is None
    rows = await db.execute_fetchall("SELECT COUNT(*) FROM pending_memory_tasks")
    assert rows[0][0] == 0  # poison row removed, queue not stuck


@pytest.mark.asyncio
async def test_malformed_payload_does_not_block_following_task():
    db = await get_db()
    await db.execute(
        "INSERT INTO pending_memory_tasks (task_type, agent_id, payload) VALUES (?, ?, ?)",
        ("archive_episode", "agent-x", "}{ broken"),
    )
    await db.execute(
        "INSERT INTO pending_memory_tasks (task_type, agent_id, payload) VALUES (?, ?, ?)",
        ("archive_episode", "agent-y", '[{"content": "ok"}]'),
    )
    await db.commit()

    queue = tasks.MemoryTaskQueue()
    task = await queue._fetch_next()
    assert task is not None
    _id, task_type, agent_id, payload, _retries = task
    assert agent_id == "agent-y"  # skipped past the poison row to the valid one
    assert payload == [{"content": "ok"}]


# --------------------------------------------------------------------------
# bug-007 — check_health duplicate delete: agent-scoped + locked-safe
# --------------------------------------------------------------------------

_DUP_SEQ = 0


async def _insert_dup(db, agent_id: str, content: str) -> int:
    """Insert a raw duplicate row, bypassing do_store's content dedup — this is
    exactly the pre-existing duplicate condition check_health is meant to repair.

    The first copy of a (agent_id, content) pair goes to the shared channel ''
    and every later copy to its own named channel, so each insert passes the v12
    UNIQUE dedup index (agent_id, project_id, channel, content) while every
    later copy is a true duplicate: a reader of its channel still sees the
    content through the channel='' row. (Two named-channel copies with no shared
    row are two memories, not a duplicate — the repair leaves those alone.)"""
    global _DUP_SEQ
    shared = await db.execute_fetchall(
        "SELECT 1 FROM memories WHERE agent_id = ? AND content = ? AND channel = ''",
        (agent_id, content),
    )
    if shared:
        _DUP_SEQ += 1
        channel = f"ch{_DUP_SEQ}"
    else:
        channel = ""
    cur = await db.execute(
        "INSERT INTO memories (agent_id, content, channel, source, timestamp) VALUES (?, ?, ?, '{}', '2026-01-01T00:00:00Z')",
        (agent_id, content, channel),
    )
    await db.commit()
    return cur.lastrowid


@pytest.mark.asyncio
async def test_check_health_dedup_is_agent_scoped():
    """Repairing one agent must not delete another agent's duplicates."""
    db = await get_db()
    for _ in range(2):
        await _insert_dup(db, "agent-a", "dup")
        await _insert_dup(db, "agent-b", "dup")

    await maintenance_handlers.do_check_health(agent_id="agent-a", fix=True)

    a = (await db.execute_fetchall("SELECT COUNT(*) FROM memories WHERE agent_id='agent-a'"))[0][0]
    b = (await db.execute_fetchall("SELECT COUNT(*) FROM memories WHERE agent_id='agent-b'"))[0][0]
    assert a == 1  # agent-a deduped
    assert b == 2  # agent-b untouched (was globally deleted before the fix)


@pytest.mark.asyncio
async def test_check_health_dedup_never_deletes_locked():
    """A locked duplicate must survive the dedup delete."""
    db = await get_db()
    _first = await _insert_dup(db, "agent-a", "keepme")
    second = await _insert_dup(db, "agent-a", "keepme")
    # Lock the *second* copy (the one the MIN(id) survivor rule would delete).
    await admin_handlers.do_lock_memory(second, agent_id="agent-a")

    await maintenance_handlers.do_check_health(agent_id="agent-a", fix=True)

    survivors = await db.execute_fetchall("SELECT id FROM memories WHERE agent_id='agent-a'")
    survivor_ids = {r[0] for r in survivors}
    assert second in survivor_ids  # locked row was NOT deleted


# --------------------------------------------------------------------------
# bug-008 — memories_fts stays in sync on in-place content edits
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_update_memory_keeps_fts_in_sync():
    """After editing content, the old wording must no longer match in FTS."""
    await memory_handlers.do_store("agent-f", _msg("photosynthesis chloroplast"))
    db = await get_db()
    mem_id = (await db.execute_fetchall("SELECT id FROM memories WHERE agent_id='agent-f' LIMIT 1"))[0][0]

    before = await _search(db, "agent-f", "photosynthesis")
    assert mem_id in before  # sanity: original wording matches

    await admin_handlers.do_update_memory(mem_id, "quantum entanglement qubit", agent_id="agent-f")

    stale = await _search(db, "agent-f", "photosynthesis")
    assert mem_id not in stale  # bug-008: old trigram must be gone from the index
    fresh = await _search(db, "agent-f", "entanglement")
    assert mem_id in fresh  # new wording is searchable


async def _search(db, agent_id: str, query: str) -> set[int]:
    hits = await memory_handlers._search_memories_keyword(db, agent_id, query, limit=50)
    return {h["id"] for h in hits}
