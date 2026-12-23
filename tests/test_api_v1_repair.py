"""The repair route of the versioned API (``POST /api/v1/repair``), on the local service only.

The repair itself is ``check_health`` with ``fix``, whose own tests pin what each check
writes. Under test here is what the route adds: who has it, that a body it does not take
runs nothing, that nothing is repaired that the body did not name, that it is the
tool's own handler that runs, that one repair runs at a time and the state says so, and
what is told and left when a repair fails or is cut short: by its own check, by its
caller, by a service that stops, or by an embedding backend that fails on the way.
"""

import asyncio
import contextlib
import json
import logging
import sqlite3
import time

import httpx
import pytest
import uvicorn

from cpersona import (
    acl,
    block_index,
    checks,
    config,
    database,
    maintenance_handlers,
    server,
    service,
    session,
    vector,
    vector_backfill,
)
from cpersona._vendored_mcp_common import listen
from tests.test_vector_backfill import _install, _quick, _seed, _settle, _Store, _texts, _vector  # noqa: F401 - _quick is a fixture

TOKEN = "bearer-for-repairs"
PORT = 48782
HOST = f"127.0.0.1:{PORT}"
BOTH = ["null_embedding", "null_episode_embedding"]


@pytest.fixture(autouse=True)
def _as_a_service(monkeypatch):
    # On the HTTP server these mount the API's app and its other write route.
    monkeypatch.setattr(config, "DASHBOARD", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", True)
    monkeypatch.setattr(config, "HTTP_WRITE_ROUTE", True)
    yield
    acl.activate(None)


@contextlib.asynccontextmanager
async def _lifespan(_app):
    yield


async def _mcp(scope, receive, send):
    raise AssertionError("a request for the API reached the MCP endpoint")


def _local(activity=None, stopping=lambda: False, port=PORT, stop=lambda: None):
    config.DB_PATH = database.DB_PATH  # put back by _store
    return server._build_local_service_app(TOKEN, port, _mcp, _lifespan, activity or server._Activity(), stop, stopping)


@contextlib.asynccontextmanager
async def _store():
    """A store whose queue nobody drains, and that the app's reads open too."""
    named = config.DB_PATH
    try:
        async with _Store() as store:
            yield store
    finally:
        config.DB_PATH = named


async def _ask(app, body=None, *, path="/api/v1/repair", method="POST", raw=None, token=TOKEN, host=HOST, more=None):
    headers = {"host": host, "content-type": "application/json", **(more or {})}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    content = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{HOST}") as client:
        return await client.request(method, path, headers=headers, content=content)


async def _vectors(app) -> dict:
    return (await _ask(app, path="/api/v1/state", method="GET")).json()["vectors"]


def _handler(monkeypatch, run):
    """Put ``run`` in the place of check_health's handler, and return the calls it gets."""
    calls = []

    async def handler(arguments):
        calls.append(arguments)
        return await run(arguments)

    monkeypatch.setitem(server.registry._handlers, "check_health", handler)
    return calls


async def _healthy(_arguments):
    return {"status": "healthy", "issues": []}


async def _until(holds):
    """Wait for ``holds``, five seconds at most: a repair that never began fails its test."""
    async with asyncio.timeout(5):
        while not holds():
            await asyncio.sleep(0.01)


def _written() -> str:
    """Every row of every table, as another process reads the committed file."""
    with contextlib.closing(sqlite3.connect(f"file:{database.DB_PATH}?mode=ro", uri=True)) as conn:
        return "\n".join(conn.iterdump())


def _by_check(answer: dict) -> dict:
    return {issue["check"]: issue for issue in answer["issues"]}


def _logged(caplog) -> list[tuple[str, str]]:
    """The level and the text of each line the route wrote to the log."""
    lines = [(r.levelname, r.getMessage()) for r in caplog.records if r.getMessage().startswith("repair route: ")]
    return [(level, text.removeprefix("repair route: ")) for level, text in lines]


async def _insert(content: str, **columns):
    """A record written past the store's own rules, as an older release may have left it."""
    row = {"agent_id": "a", "content": content, "timestamp": "2026-10-01T00:00:00+00:00", **columns}
    async with database.transaction() as db:
        await db.execute(
            f"INSERT INTO memories ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
        )


def _pause() -> dict:
    """Pause one connection's session, and return the header its requests carry."""
    token = session.CONNECTION.set("0123abcd0123abcd")
    key, declared = session.resolve_session_key("")
    session.CONNECTION.reset(token)
    session.pause_for(key, declared, 60)
    return {service.CONNECTION_HEADER: "0123abcd0123abcd"}


# ---- Who has the route, and what it takes


@pytest.mark.asyncio
async def test_only_the_local_service_has_the_route(monkeypatch):
    calls = _handler(monkeypatch, _healthy)
    async with _store():
        local = _local()
        remote = server._build_http_app(TOKEN, _mcp, _lifespan, acl_config=None)
        for method in ("POST", "GET", "PUT"):
            missing = await _ask(remote, {"checks": BOTH}, method=method)
            assert missing.status_code == 404 and missing.json() == {"ok": False, "error": "not found"}, method
        # The routes beside it are there: it is this one the server does not have.
        assert (await _ask(remote, {}, path="/api/v1/batch")).status_code == 400
        for method in ("GET", "HEAD", "PUT", "DELETE"):
            refused = await _ask(local, method=method)
            assert refused.status_code == 405 and refused.headers["allow"] == "POST", method
        assert (await _ask(local, {"checks": BOTH}, path="/api/v1/repair/")).status_code == 404
        assert calls == []
        assert (await _ask(local, {"checks": BOTH})).status_code == 200
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_the_route_is_behind_the_services_door(monkeypatch):
    calls = _handler(monkeypatch, _healthy)
    async with _store():
        body = {"checks": BOTH}
        for token in (None, "wrong"):
            assert (await _ask(_local(), body, token=token)).status_code == 401
        assert (await _ask(_local(), body, host=f"attacker.example:{PORT}")).status_code == 421
        for origin in ("https://elsewhere.example", "null"):
            assert (await _ask(_local(), body, more={"origin": origin})).status_code == 403
        assert (await _ask(_local(stopping=lambda: True), body)).status_code == 503
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "why"),
    [
        (b'{"checks": ', "not JSON"),
        (b"[]", "a JSON object"),
        (b'"null_embedding"', "a JSON object"),
        # Nothing named: every repair there is, those that shorten and delete among them.
        (b"{}", "checks must name what to repair"),
        (b'{"checks": null}', "checks must name what to repair"),
        (b'{"checks": null, "dry_run": false}', "checks must name what to repair"),
        (b'{"checks": []}', "at least one check"),
        (b'{"checks": [], "dry_run": true}', "at least one check"),
        (b'{"checks": "null_embedding"}', "at least one check"),
        (b'{"checks": {"null_embedding": 1}}', "at least one check"),
        (b'{"checks": [1]}', "no check 1"),
        (b'{"checks": [["null_embedding"]]}', "no check ['null_embedding']"),
        (b'{"checks": ["null_embedding", "null_embeding"]}', "no check 'null_embeding'"),
        (b'{"checks": ["null_embedding", "sqlite_integrity"]}', "sqlite_integrity only reports"),
        (b'{"checks": ["schema_version"], "dry_run": true}', "schema_version only reports"),
        (b'{"checks": ["null_embedding"], "agent_id": "a", "fix": true}', "does not take agent_id, fix"),
        (b'{"checks": ["null_embedding"], "dry_run": 1}', "dry_run must be true or false"),
        (b'{"checks": ["null_embedding"], "dry_run": null}', "dry_run must be true or false"),
        (b'{"checks": ["null_embedding"], "dry_run": "true"}', "dry_run must be true or false"),
        (b'{"checks": ["null_embedding"], "continue_backfill": 0}', "continue_backfill must be true or false"),
    ],
)
async def test_a_body_the_route_does_not_take_runs_nothing(monkeypatch, raw, why):
    calls = _handler(monkeypatch, _healthy)
    async with _store():
        refused = await _ask(_local(), raw=raw)
        assert refused.status_code == 400, refused.text
        assert refused.json()["ok"] is False
        assert why in refused.json()["error"] and "nothing was run" in refused.json()["error"]
    assert calls == []


@pytest.mark.asyncio
async def test_a_body_past_the_servers_budget_is_not_read(monkeypatch):
    calls = _handler(monkeypatch, _healthy)
    monkeypatch.setattr(config, "HTTP_BODY_LIMIT_MODE", "off")  # the route's own bound, not the middleware's
    monkeypatch.setattr(config, "HTTP_MAX_BODY_BYTES", 40)
    async with _store():
        body = json.dumps({"checks": ["null_embedding"]}).encode()
        assert len(body) <= 40
        too_long = await _ask(_local(), raw=body + b" " * 40)
        assert too_long.status_code == 413
        assert too_long.json() == {"ok": False, "error": "The request is longer than 40 bytes."}
        assert calls == []
        assert (await _ask(_local(), raw=body)).status_code == 200


# ---- What a repair writes, and what it does not


@pytest.mark.asyncio
async def test_a_repair_fills_what_one_run_may_and_the_background_fill_has_the_rest(monkeypatch):
    monkeypatch.setattr(checks, "REEMBED_ROW_CAP", 3)
    async with _store() as store:
        ids = await _seed("mem", _texts(5))
        episodes = await _seed("ep", _texts(4, "episode"))
        _install(monkeypatch)
        app = _local()
        answer = await _ask(app, {"checks": BOTH})
        assert answer.status_code == 200, answer.text
        answer = answer.json()
        assert (answer["ok"], answer["dry_run"], answer["fixed"], answer["checks_run"]) == (True, False, True, BOTH)
        found = _by_check(answer)
        assert [(found[c]["count"], found[c]["re_embedded"], found[c]["remaining"]) for c in BOTH] == [(5, 3, 2), (4, 3, 1)]
        assert answer["status"] == "degraded" and answer["backfill_queued"] is True
        assert store.queued_by == ["repair"]
        state = await _vectors(app)
        assert (state["repair_busy"], state["backfill"]["state"], state["backfill"]["remaining"]) == (False, "queued", 3)
        await store.drain()
        assert all([await _vector("memories", i) for i in ids] + [await _vector("episodes", i) for i in episodes])
        state = await _vectors(app)
        assert (state["backfill"]["state"], state["backfill"]["remaining"], state["backfill"]["done"]) == ("idle", 0, 3)
        # Nothing is left, so nothing is queued and nothing is said to be.
        again = (await _ask(app, {"checks": BOTH})).json()
        assert (again["issues"], again["backfill_queued"]) == ([], False)
        assert await store.sweeps() == []


@pytest.mark.asyncio
async def test_a_repair_told_not_to_continue_queues_no_fill_and_stops_none(monkeypatch):
    monkeypatch.setattr(checks, "REEMBED_ROW_CAP", 1)
    async with _store() as store:
        await _seed("mem", _texts(4))
        _install(monkeypatch)
        app = _local()
        alone = {"checks": ["null_embedding"], "continue_backfill": False}
        answer = (await _ask(app, alone)).json()
        assert (_by_check(answer)["null_embedding"]["remaining"], answer["backfill_queued"]) == (3, False)
        assert await store.sweeps() == []
        # What one call asked for does not outlive it.
        assert vector_backfill.REPAIR_CONTINUES.get() is True
        answer = (await _ask(app, {"checks": ["null_embedding"]})).json()
        assert (_by_check(answer)["null_embedding"]["remaining"], answer["backfill_queued"]) == (2, True)
        # A fill that is on goes on: the repair only does not begin one.
        answer = (await _ask(app, alone)).json()
        assert (_by_check(answer)["null_embedding"]["remaining"], answer["backfill_queued"]) == (1, True)
        assert len(await store.sweeps()) == 1


@pytest.mark.asyncio
async def test_without_an_embedding_client_a_repair_fills_nothing_and_no_fill_is_said_to_be_on():
    async with _store() as store:
        (row,) = await _seed("mem", _texts(1))
        app = _local()
        assert vector._embedding_client is None
        answer = await _ask(app, {"checks": ["null_embedding"]})
        assert answer.status_code == 200, answer.text
        finding = _by_check(answer.json())["null_embedding"]
        assert (finding["count"], finding["repairable"]) == (1, 0)
        assert "re_embedded" not in finding and "remaining" not in finding, "nothing was tried"
        assert answer.json()["backfill_queued"] is False, "a client would wait for a fill that cannot run"
        assert (await _vectors(app))["backfill"]["state"] == "disabled"
        assert await _vector("memories", row) is None and await store.sweeps() == []


@pytest.mark.asyncio
async def test_a_repair_touches_nothing_the_body_did_not_name(monkeypatch):
    monkeypatch.setattr(checks, "MAX_CONTENT_LENGTH", 50)
    async with _store():
        (kept,) = await _seed("mem", ["a record without a vector"])
        async with database.transaction() as db:
            for text in ("x" * 80, ""):
                await db.execute(
                    "INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', ?, '2026-10-01T00:00:00+00:00')", (text,)
                )
        _install(monkeypatch)

        async def texts():
            db = await database.get_db()
            return [row[0] for row in await db.execute_fetchall("SELECT content FROM memories ORDER BY id")]

        before = await texts()
        assert (await _ask(_local(), {"checks": ["null_embedding"]})).json()["checks_run"] == ["null_embedding"]
        assert await _vector("memories", kept) is not None
        assert await texts() == before, "a repair of vectors shortened or deleted a record"
        # Named, the repairs that discard run, as they do over MCP.
        answer = (await _ask(_local(), {"checks": ["oversized_content", "empty_content"]})).json()
        assert {i["check"] for i in answer["issues"]} == {"oversized_content", "empty_content"}
        assert await texts() == ["a record without a vector", "x" * 50]


@pytest.mark.asyncio
async def test_a_dry_run_says_what_would_be_repaired_and_writes_nothing(monkeypatch):
    monkeypatch.setattr(checks, "REEMBED_ROW_CAP", 2)
    async with _store() as store:
        texts = _texts(3)
        await _seed("mem", texts)
        async with database.transaction() as db:
            await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', '', '2026-10-01T00:00:00+00:00')")
        client = _install(monkeypatch)
        app = _local()
        before = _written()
        answer = (await _ask(app, {"checks": ["null_embedding", "empty_content"], "dry_run": True})).json()
        assert (answer["ok"], answer["dry_run"], answer["fixed"], answer["backfill_queued"]) == (True, True, False, False)
        found = _by_check(answer)
        assert (found["null_embedding"]["count"], found["null_embedding"]["repairable"]) == (4, 2)
        assert "remaining" not in found["null_embedding"], "remaining is a repair's outcome"
        assert found["empty_content"]["repairable"] == 1
        # Unnamed, a dry run looks at every check that has a repair, and at no other.
        for body in ({"dry_run": True}, {"dry_run": True, "checks": None}):
            every = (await _ask(app, body)).json()
            assert every["checks_run"] == [c.name for c in checks.HEALTH_CHECKS if c.fix_capable]
        assert client.sent(texts) == []
        assert await store.sweeps() == []
        assert _written() == before


# ---- A repair that fails


async def _no_record_can_be_deleted():
    async with database.transaction() as db:
        await db.execute("CREATE TRIGGER no_delete BEFORE DELETE ON memories BEGIN SELECT RAISE(ABORT, 'refused'); END")


@pytest.mark.asyncio
async def test_a_repair_whose_check_raises_is_a_failure_that_names_it_and_keeps_the_others(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=server.logger.name)
    async with _store():
        (row,) = await _seed("mem", _texts(1))
        await _insert("")
        await _no_record_can_be_deleted()
        _install(monkeypatch)
        app = _local()
        failed = await _ask(app, {"checks": ["null_embedding", "empty_content"]})
        assert failed.status_code == 502, failed.text
        answer = failed.json()
        assert (answer["ok"], answer["error"]) == (False, "The repair of empty_content failed.")
        # The findings are there to say why, with what the other repair did.
        assert (answer["dry_run"], answer["fixed"], answer["checks_run"]) == (False, True, ["null_embedding", "empty_content"])
        found = _by_check(answer)
        assert (found["empty_content"]["type"], found["empty_content"]["detail"]) == ("check_crashed", "refused")
        assert found["null_embedding"]["re_embedded"] >= 1
        assert await _vector("memories", row) is not None, "the repair beside the failed one was undone"
        # Looked at, the check does not fail: its delete is what does.
        assert (await _ask(app, {"checks": ["empty_content"], "dry_run": True})).json()["ok"] is True
        db = await database.get_db()
        await db.execute("DROP TRIGGER no_delete")
        await db.commit()
        again = await _ask(app, {"checks": ["empty_content"]})
        assert (again.status_code, again.json()["ok"], "error" in again.json()) == (200, True, False)
    assert _logged(caplog) == [
        ("WARNING", "null_embedding, empty_content: the repair of empty_content failed"),
        ("INFO", "dry run of empty_content: status degraded, 1 findings"),
        ("INFO", "empty_content: status healthy, 1 findings"),
    ]


@pytest.mark.asyncio
async def test_a_repair_that_did_not_take_is_a_failure_though_its_check_ran():
    async with _store():
        async with database.transaction() as db:
            await db.execute("DROP INDEX idx_memories_dedup_msg_id")
        # Two locked records with one msg_id: neither may be changed, so the index cannot be made.
        for text in ("one", "two"):
            await _insert(text, msg_id="same", locked=1)
        app = _local()
        failed = await _ask(app, {"checks": ["schema_objects", "dedup_msg_id_index"]})
        assert failed.status_code == 502, failed.text
        # Each check that failed, in the order they ran.
        assert failed.json()["error"] == "The repair of dedup_msg_id_index, schema_objects failed."
        finding = _by_check(failed.json())["dedup_msg_id_index"]
        assert finding["fixed"] is False and "UNIQUE" in finding["fix_error"]


@pytest.mark.asyncio
async def test_an_index_file_that_was_not_built_is_a_failed_repair(monkeypatch):
    monkeypatch.setattr(vector, "MAX_MEMORIES", 1)
    monkeypatch.setattr(vector, "VECTOR_REACH", 0)
    monkeypatch.setattr(config, "FAR_SEATS_ENABLED", True)
    async with _store():
        for n in range(3):
            await _insert(f"record {n}", embedding=b"\x00\x00\x80\x3f" * 8)
        app = _local()
        async with database.transaction() as db:
            (made,) = await db.execute_fetchall("SELECT sql FROM sqlite_master WHERE name = 'memories_vector_log_ad'")
            await db.execute("DROP TRIGGER memories_vector_log_ad")  # a build without the change log declines
        failed = await _ask(app, {"checks": ["coarse_index"]})
        assert failed.status_code == 502, failed.text
        assert failed.json()["error"] == "The repair of coarse_index failed."
        assert _by_check(failed.json())["coarse_index"]["rebuilt"] is False
        async with database.transaction() as db:
            await db.execute(made[0])
        built = await _ask(app, {"checks": ["coarse_index"]})
        assert built.status_code == 200, built.text
        assert _by_check(built.json())["coarse_index"]["rebuilt"] is True


@pytest.mark.asyncio
async def test_a_repair_that_ran_is_not_a_failure_whatever_it_found(monkeypatch):
    monkeypatch.setattr(config, "BLOCK_INDEX_ENABLED", False)
    async with _store():
        await _insert("", locked=1)
        await block_index.start_logging()
        ran = await _ask(_local(), {"checks": ["empty_content", "block_index"]})
        assert ran.status_code == 200, ran.text
        assert (ran.json()["ok"], "error" in ran.json()) == (True, False)
        found = _by_check(ran.json())
        assert found["empty_content"]["repairable"] == 0, "a locked record is not a repair's to delete"
        assert (found["block_index"]["type"], found["block_index"]["fixed"]) == ("block_log_without_index", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", [False, True])
async def test_a_run_that_repairs_nothing_has_no_repair_that_failed(monkeypatch, paused):
    monkeypatch.setattr(checks, "MAX_CONTENT_LENGTH", 0)  # the check raises before it reads
    async with _store():
        app = _local()
        body = {"checks": ["oversized_content"]}
        assert (await _ask(app, body)).status_code == 502
        looked = await _ask(app, body, more=_pause()) if paused else await _ask(app, {**body, "dry_run": True})
        assert looked.status_code == 200, looked.text
        assert (looked.json()["ok"], looked.json()["fixed"]) == (True, False)
        assert _by_check(looked.json())["oversized_content"]["type"] == "check_crashed"


# ---- One at a time, whoever asked


@pytest.mark.asyncio
async def test_one_repair_runs_at_a_time_and_the_state_says_when(monkeypatch):
    async with _store():
        texts = _texts(2)
        await _seed("mem", texts)
        client = _install(monkeypatch)
        client.gated = set(texts)
        app = _local()
        assert (await _vectors(app))["repair_busy"] is False
        first = asyncio.create_task(_ask(app, {"checks": ["null_embedding"]}))
        await _until(lambda: client.sent(texts))  # the first request is the probe of the vectors' width
        assert (await _vectors(app))["repair_busy"] is True
        for body in ({"checks": ["fts_integrity"]}, {"checks": BOTH, "dry_run": True}):
            second = await _ask(app, body)
            assert second.status_code == 429, body
            assert second.json()["ok"] is False
        client.gate.set()
        assert (await asyncio.wait_for(first, 5)).status_code == 200
        assert (await _vectors(app))["repair_busy"] is False
        assert (await _ask(app, {"checks": ["fts_integrity"]})).status_code == 200


@pytest.mark.asyncio
async def test_two_requests_at_once_start_one_repair(monkeypatch):
    release = asyncio.Event()

    async def held(_arguments):
        await release.wait()
        return await _healthy(None)

    calls = _handler(monkeypatch, held)
    async with _store():
        app = _local()
        asked = [asyncio.create_task(_ask(app, {"checks": BOTH})) for _ in range(3)]
        done, _ = await asyncio.wait(asked, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        release.set()
        answers = sorted([(await asyncio.wait_for(a, 5)).status_code for a in asked])
    assert answers == [200, 429, 429]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_dry_run_holds_the_turn_and_is_not_called_a_repair(monkeypatch):
    release = asyncio.Event()

    async def held(_arguments):
        await release.wait()
        return await _healthy(None)

    calls = _handler(monkeypatch, held)
    async with _store():
        app = _local()
        first = asyncio.create_task(_ask(app, {"checks": BOTH, "dry_run": True}))
        await _until(lambda: calls)
        assert (await _ask(app, {"checks": BOTH})).status_code == 429
        assert (await _vectors(app))["repair_busy"] is False
        release.set()
        assert (await asyncio.wait_for(first, 5)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(("fix", "named", "counted"), [(True, ["fts_integrity"], True), (True, None, True), (False, None, False)])
async def test_a_repair_asked_for_with_the_tool_counts_as_one(monkeypatch, fix, named, counted):
    async with _store():
        app = _local()
        seen = []

        async def body(*_arguments):
            seen.append(((await _vectors(app))["repair_busy"], (await _ask(app, {"checks": BOTH})).status_code))
            return {}

        monkeypatch.setattr(maintenance_handlers, "_check_health", body)
        _handler(monkeypatch, _healthy)
        await maintenance_handlers.do_check_health(fix=fix, checks=named)
        assert seen == [(counted, 429 if counted else 200)]
        assert vector_backfill.repair_busy() is False


# ---- A repair cut short


@pytest.mark.asyncio
async def test_a_repair_goes_on_when_its_caller_goes_and_keeps_the_service(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=server.logger.name)
    async with _store():
        texts = _texts(2)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.gated = set(texts)
        activity = server._Activity()
        app = _local(activity)
        gone = asyncio.create_task(_ask(app, {"checks": ["null_embedding"]}))
        await _until(lambda: client.sent(texts))
        gone.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await gone
        assert (await _vectors(app))["repair_busy"] is True
        assert (await _ask(app, {"checks": ["null_embedding"]})).status_code == 429
        # Nobody has asked for anything for an hour, and the repair is still at it.
        activity.last -= 3600
        assert (activity.in_flight, activity.idle_for()) == (0, 0.0)
        stopped = []
        watch = asyncio.create_task(server._idle_watch(activity, lambda: stopped.append(1), 5, interval=0.01))
        await asyncio.sleep(0.05)
        assert stopped == [], "the service stopped in the middle of a repair"
        client.gate.set()
        await asyncio.wait_for(watch, 5)
        assert stopped == [1]
        assert all([await _vector("memories", i) for i in ids])
        await _until(lambda: not server._repairing.busy())
    assert _logged(caplog) == [("INFO", "null_embedding: status healthy, 1 findings")]


@contextlib.asynccontextmanager
async def _serving():
    """The local service's app on a real port, under the server the service runs."""
    socks, _ = listen.loopback()
    port = socks[0].getsockname()[1]
    holder = {}

    def stop():
        holder["stopping"] = True
        holder["server"].should_exit = True

    app = _local(stopping=lambda: holder.get("stopping", False), port=port, stop=stop)
    holder["server"] = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="warning"))
    serving = asyncio.create_task(holder["server"].serve(sockets=socks))
    try:
        await _until(lambda: holder["server"].started)
        yield port, serving
    finally:
        holder["server"].should_exit = holder["server"].force_exit = True
        await asyncio.wait({serving}, timeout=5)
        for sock in socks:
            sock.close()


async def _post_over_tcp(port: int, path: str, body: bytes = b""):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {TOKEN}\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
    )
    await writer.drain()
    return reader, writer


@pytest.mark.asyncio
async def test_a_service_asked_to_stop_finishes_the_repair_and_answers_it_first(monkeypatch):
    async with _store():
        texts = _texts(2)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.gated = set(texts)
        async with _serving() as (port, serving):
            reader, writer = await _post_over_tcp(port, "/api/v1/repair", b'{"checks": ["null_embedding"]}')
            await _until(lambda: client.sent(texts))
            stopping, other = await _post_over_tcp(port, "/api/v1/stop")
            assert b'{"stopping":true}' in await asyncio.wait_for(stopping.read(), 5)
            other.close()
            await asyncio.sleep(0.3)
            assert not serving.done(), "the service stopped in the middle of the repair"
            client.gate.set()
            answer = await asyncio.wait_for(reader.read(), 5)
            assert answer.startswith(b"HTTP/1.1 200") and b'"re_embedded": 2' in answer
            writer.close()
            await asyncio.wait_for(asyncio.shield(serving), 5)
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_caller_that_hangs_up_leaves_a_repair_that_ends_before_the_service(monkeypatch):
    async with _store():
        texts = _texts(2)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.gated = set(texts)
        async with _serving() as (port, serving):
            _reader, writer = await _post_over_tcp(port, "/api/v1/repair", b'{"checks": ["null_embedding"]}')
            await _until(lambda: client.sent(texts))
            writer.transport.abort()
            await asyncio.sleep(0.2)
            assert vector_backfill.repair_busy() is True
            # A service asked to stop waits for it all the same.
            _stopping, other = await _post_over_tcp(port, "/api/v1/stop")
            await asyncio.sleep(0.3)
            other.close()
            assert not serving.done() and vector_backfill.repair_busy() is True
            client.gate.set()
            await asyncio.wait_for(asyncio.shield(serving), 5)
            assert vector_backfill.repair_busy() is False
            assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_backend_that_fails_on_the_way_leaves_the_rest_to_the_background_fill(monkeypatch):
    monkeypatch.setattr(checks, "EMBED_BATCH_SIZE", 2)
    async with _store() as store:
        texts = _texts(5)
        ids = await _seed("mem", texts)
        client = _install(monkeypatch)
        client.takes_down = lambda sent: texts[2] in sent  # the second request, and every one after it
        app = _local()
        answer = await _ask(app, {"checks": ["null_embedding"]})
        assert answer.status_code == 200
        finding = _by_check(answer.json())["null_embedding"]
        assert (finding["re_embedded"], finding["remaining"]) == (2, 3)
        assert answer.json()["backfill_queued"] is True
        assert [bool(await _vector("memories", i)) for i in ids] == [True, True, False, False, False]
        await store.drain()
        state = (await _vectors(app))["backfill"]
        assert (state["state"], state["remaining"]) == ("paused_backend", 3)
        # Repaired while the fill waits for the backend: it writes nothing, and the fill is still on.
        again = (await _ask(app, {"checks": ["null_embedding"]})).json()
        finding = _by_check(again)["null_embedding"]
        assert (again["ok"], finding["re_embedded"], finding["remaining"], again["backfill_queued"]) == (True, 0, 3, True)
        assert (await _vectors(app))["backfill"]["state"] == "paused_backend"
        client.down, client.takes_down = False, lambda _sent: False
        vector_backfill.wake_after_recovery()
        await _settle()
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_repair_that_raises_says_so_and_what_it_committed_is_counted_from_the_store(monkeypatch, caplog):
    async with _store():
        ids = await _seed("mem", _texts(3))
        _install(monkeypatch)
        monkeypatch.setattr(checks, "REEMBED_ROW_CAP", 2)

        async def fails(*_):
            raise OSError(f"no space left for {database.DB_PATH}")

        app = _local()
        # After the repairs of rows were committed, before anything was reported of them.
        with monkeypatch.context() as broken:
            broken.setattr(maintenance_handlers, "_after_repairs_commit", fails)
            answer = await _ask(app, {"checks": ["null_embedding"]})
            assert answer.status_code == 502
            assert answer.json() == {
                "ok": False,
                "error": f"The repair did not finish: no space left for {database.DB_PATH}",
            }
            assert [bool(await _vector("memories", i)) for i in ids] == [True, True, False]
            state = await _vectors(app)
            assert (state["repair_busy"], state["backfill"]["remaining"]) == (False, 1)
            # With an access table the caller is not the store's owner, and is not told its path.
            acl.activate(acl.AclConfig(grants_by_client={"local": {"*": acl.PERM_WRITE}}, token_entries=()))
            narrowed = await _ask(app, {"checks": ["null_embedding"]})
            assert (narrowed.status_code, narrowed.json()["error"]) == (502, "The repair did not finish.")
            acl.activate(None)
        assert sum("did not finish: OSError" in r.getMessage() for r in caplog.records) == 2
        assert (await _ask(app, {"checks": ["null_embedding"]})).status_code == 200


@pytest.mark.asyncio
async def test_vectors_cleared_before_a_run_raised_are_left_to_the_background_fill(monkeypatch):
    async def fails(*_):
        raise OSError("disk full")

    async with _store() as store:
        ids = await _seed("mem", _texts(3))
        _install(monkeypatch)
        app = _local()
        body = {"checks": ["embedding_dimension"]}

        async def another_width():
            async with database.transaction() as db:
                await db.execute("UPDATE memories SET embedding = X'0000803f'")

        with monkeypatch.context() as broken:
            broken.setattr(maintenance_handlers, "_after_repairs_commit", fails)
            await another_width()
            assert (await _ask(app, {**body, "continue_backfill": False})).status_code == 502
            assert [await _vector("memories", i) for i in ids] == [None] * 3, "the step before was undone"
            assert await store.sweeps() == []
            await another_width()
            assert (await _ask(app, body)).status_code == 502
            assert store.queued_by == ["repair"]
        assert (await _vectors(app))["backfill"]["state"] == "queued"
        await store.drain()
        assert all([await _vector("memories", i) for i in ids])


@pytest.mark.asyncio
async def test_a_paused_connections_run_that_raises_queues_no_fill(monkeypatch):
    async def fails(*_):
        raise OSError("disk full")

    async with _store() as store:
        await _seed("mem", _texts(1))
        _install(monkeypatch)
        monkeypatch.setattr(checks, "axis_distribution", fails)
        app = _local()
        assert (await _ask(app, {"checks": ["embedding_dimension"]}, more=_pause())).status_code == 502
        assert await store.sweeps() == [], "a paused connection had the store written to"
        assert (await _ask(app, {"checks": ["embedding_dimension"]})).status_code == 502
        assert store.queued_by == ["repair"]


# ---- The rules of the tool hold


@pytest.mark.asyncio
async def test_a_caller_repairs_what_its_grants_let_the_tool_repair(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=server.logger.name)
    async with _store() as store:
        (row,) = await _seed("mem", _texts(1))
        _install(monkeypatch)
        app = _local()
        body = {"checks": ["null_embedding"]}
        for grants in ({"*": acl.PERM_READ}, {"agent.vectors": acl.PERM_WRITE}, None):
            table = {"local": grants} if grants else {"someone": {"*": acl.PERM_WRITE}}
            acl.activate(acl.AclConfig(grants_by_client=table, token_entries=()))
            refused = await _ask(app, body)
            assert refused.status_code == 403, grants
            assert (refused.json()["ok"], refused.json()["error"]) == (False, "permission_denied")
            assert "backfill_queued" not in refused.json()
            assert _logged(caplog)[-1] == ("INFO", "null_embedding was refused: permission_denied")
            looked = await _ask(app, {**body, "dry_run": True})
            assert looked.status_code == (200 if grants == {"*": acl.PERM_READ} else 403), grants
        assert await _vector("memories", row) is None and await store.sweeps() == []
        acl.activate(acl.AclConfig(grants_by_client={"local": {"*": acl.PERM_WRITE}}, token_entries=()))
        assert (await _ask(app, body)).status_code == 200
        assert await _vector("memories", row) is not None


@pytest.mark.asyncio
async def test_a_paused_connection_repairs_nothing_and_queues_nothing(monkeypatch):
    async with _store() as store:
        (row,) = await _seed("mem", _texts(1))
        _install(monkeypatch)
        app = _local()
        answer = await _ask(app, {"checks": ["null_embedding"]}, more=_pause())
        assert answer.status_code == 200
        assert answer.json()["dry_run"] is False, "the caller did not ask for a dry run"
        assert (answer.json()["fixed"], answer.json()["repairs_skipped"], answer.json()["backfill_queued"]) == (False, True, False)
        assert await _vector("memories", row) is None and await store.sweeps() == []
        # Another connection of the same service is not paused.
        assert (await _ask(app, {"checks": ["null_embedding"]})).json()["fixed"] is True
        assert await _vector("memories", row) is not None


def test_a_service_nobody_uses_is_idle_unless_a_repair_runs():
    activity = server._Activity()
    activity.last = time.monotonic() - 100
    assert 100 <= activity.idle_for() < 105
    with vector_backfill.repair_running(), vector_backfill.repair_running():
        assert activity.idle_for() == 0.0
    assert activity.idle_for() >= 100
    activity.in_flight = 1
    assert activity.idle_for() == 0.0
    # Since the last use, however long ago that is.
    activity.in_flight, activity.last = 0, -1000.5
    assert activity.idle_for() > 1000
