"""The read API (``/api/v1``): one contract, served by the local service and by an HTTP server.

Every test that states the contract runs against both apps as the server builds
them (``_build_local_service_app`` and ``_build_http_app``), so a route that one of
them answers differently, or a mount that lets a path through to the MCP endpoint,
fails here and not only in a class tested alone. What a caller may read on an HTTP
server is pinned on two agents, as the remote dashboard's tests pin it.
"""

import contextlib
import json
import os

import httpx
import numpy as np
import pytest
import pytest_asyncio

from cpersona import acl, config, database, server
from cpersona.dashboard import api, graph, overall, remote, web
from cpersona.dashboard.scope import Scope
from cpersona.database import get_db

TOKEN = "bearer-for-tests"
PORT = 48777
LOCAL_HOST = f"127.0.0.1:{PORT}"


@pytest_asyncio.fixture
async def db(monkeypatch):
    conn = await get_db()
    for table in ("memories", "episodes", "entities", "entity_aliases", "entity_mentions", "relations", "record_nodes", "record_blocks"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    remote.clear()
    graph.clear_cache()
    overall.clear_cache()
    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(config, "DASHBOARD", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", True)
    yield conn
    acl.activate(None)
    remote.clear()
    graph.clear_cache()
    overall.clear_cache()


def _vec(*xs) -> bytes:
    return np.asarray(xs, dtype=np.float32).tobytes()


async def _two_agents(conn) -> dict:
    """a's memory and b's memory, an episode each, and an entity of a mentioning both."""
    ids = {}
    for agent, text, vec in (("a", "alpha note", _vec(1, 0, 0, 0)), ("b", "bravo secret", _vec(0.99, 0.1, 0, 0))):
        cur = await conn.execute(
            "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?, ?, '2026-10-01T00:00:00+00:00', ?)",
            (agent, text, vec),
        )
        ids[agent] = cur.lastrowid
        cur = await conn.execute("INSERT INTO episodes (agent_id, summary) VALUES (?, ?)", (agent, f"{agent} day"))
        ids[f"ep_{agent}"] = cur.lastrowid
    cur = await conn.execute(
        "INSERT INTO entities (agent_id, name, normalized, declared_by, created_at) VALUES ('a', 'Thing', 'thing', 'a', 'x')"
    )
    ids["entity"] = cur.lastrowid
    for ref in (f"mem:{ids['a']}", f"mem:{ids['b']}"):
        await conn.execute(
            "INSERT INTO entity_mentions (entity_id, ref, declared_by, created_at) VALUES (?, ?, 'a', 'x')", (ids["entity"], ref)
        )
    await conn.commit()
    return ids


def _clients(**grants):
    """An ACL whose client ``name`` holds token ``tok-<name>`` and the grants given."""
    acl.activate(acl.AclConfig(
        grants_by_client=dict(grants),
        token_entries=tuple((f"tok-{name}", name) for name in grants),
    ))


def _apps():
    """Both apps, and the MCP paths each one's endpoint was reached with."""
    reached = []

    async def endpoint(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"mcp"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    local = server._build_local_service_app(TOKEN, PORT, endpoint, lifespan, server._Activity(), lambda: None, lambda: False)
    # As _run_http_server builds it: the access table active now, if any.
    http = server._build_http_app(TOKEN, endpoint, lifespan, acl_config=acl.active_config())
    return {"local": local, "remote": http}, reached


async def _get(app, path, token=TOKEN, method="GET", params=None):
    transport = httpx.ASGITransport(app=app)
    headers = {"host": LOCAL_HOST}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{LOCAL_HOST}") as client:
        return await client.request(method, path, headers=headers, params=params)


def _queries(ids: dict) -> list[tuple[str, dict]]:
    return [
        ("overview", {}),
        ("tree", {}),
        ("memories", {}),
        ("search", {"q": "alpha"}),
        ("memory", {"id": ids["a"]}),
        ("memory", {"id": 999_999}),
        ("episodes", {}),
        ("episode", {"id": ids["ep_a"]}),
        ("entities", {}),
        ("entity", {"id": ids["entity"]}),
        ("state", {}),
        ("profiles", {}),
        ("recalls", {}),
        ("recalls", {"kind": "all", "limit": 1}),
        ("recalls", {"kind": "nonsense"}),
        ("recall", {"id": 1}),
        ("graph", {}),
        ("graph", {"around": ids["a"]}),
        ("graph", {"entity": ids["entity"]}),
        ("map", {"lens": "tree"}),
        ("map", {"lens": "entities"}),
        ("map", {"lens": "nonsense"}),
    ]


@pytest.mark.asyncio
async def test_a_write_is_in_the_history_the_caller_may_read(db):
    _clients(alice={"a": acl.PERM_WRITE}, bob={"b": acl.PERM_WRITE}, owner={"*": acl.PERM_READ})
    for name, agent in (("alice", "a"), ("bob", "b")):
        token = acl.set_principal(acl.Principal(client_id=name))
        try:
            await server.registry._handlers["store"]({"agent_id": agent, "content": f"a note of {name}"})
        finally:
            acl.reset_principal(token)
    app = _apps()[0]["remote"]
    ask = {"kind": "write", "tool": "store", "limit": 2}
    whole = (await _get(app, "/api/v1/recalls", "tok-owner", params=ask)).json()
    assert [(r["agent_id"], r["client_id"]) for r in whole["rows"]] == [("b", "bob"), ("a", "alice")]
    for name, agent in (("alice", "a"), ("bob", "b")):
        rows = (await _get(app, "/api/v1/recalls", f"tok-{name}", params=ask)).json()["rows"]
        assert {r["agent_id"] for r in rows} == {agent} and not any("client_id" in r for r in rows)
        assert rows[0]["records"][rows[0]["refs"][0]]["text"] == f"a note of {name}"


# ---- The contract: each route answers what the dashboard's route answers

@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["local", "remote"])
async def test_every_route_answers_what_the_dashboard_answers(db, where):
    ids = await _two_agents(db)
    apps, reached = _apps()
    name = database.DB_PATH.rsplit("/", 1)[-1]
    # The local service's caller is the owner; a remote caller without an ACL reads
    # everything too, through a reach that keeps the store's path out of errors.
    scope = None if where == "local" else Scope(None)
    routes_seen = set()
    for route, q in _queries(ids):
        params = {k: str(v) for k, v in q.items()}
        response = await _get(apps[where], f"/api/v1/{route}", params=params)
        code, expected = web.answer(database.DB_PATH, f"/api/{route}", params, name, scope)
        assert response.status_code == code, (route, q, response.text)
        answer = response.json()
        if route == "state":
            # The one thing only the running server knows (test_embedding_service.py).
            assert set(answer.pop("vectors")) == {
                "mode",
                "state",
                "reason",
                "model",
                "remote",
                "repair_busy",
                "backfill",
            }
        assert answer == json.loads(json.dumps(expected)), (route, q)
        assert response.headers["cache-control"] == "no-store"
        routes_seen.add(route)
    assert routes_seen == set(api.ROUTES), "a route of the API is not in the contract test"
    assert reached == []


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["local", "remote"])
async def test_without_the_token_nothing_is_read(db, where):
    await _two_agents(db)
    apps, reached = _apps()
    for token in (None, "wrong"):
        response = await _get(apps[where], "/api/v1/memories", token=token)
        assert response.status_code == 401, (where, token)
        assert "alpha" not in response.text and "bravo" not in response.text
    assert reached == []


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["local", "remote"])
async def test_a_path_that_names_no_route_never_reaches_the_mcp_endpoint(db, where):
    apps, reached = _apps()
    for path in ("/api/v1/nope", "/api/v1/", "/api/v1/instance/x", "/api/v1/memories/extra"):
        response = await _get(apps[where], path)
        assert response.status_code == 404, (where, path)
    assert reached == []


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["local", "remote"])
async def test_a_route_has_one_spelling(db, where):
    apps, reached = _apps()
    assert (await _get(apps[where], "/api/v1/memories")).status_code == 200
    # Other spellings of it name no route, so a rule kept for the one spelling (in
    # front of the server, say) is not walked around.
    for path in ("/api/v1/memories/", "/api/v1//memories", "/api/v1/%2Fmemories", "/api/v1/memories//"):
        assert (await _get(apps[where], path)).status_code == 404, (where, path)
    assert reached == []


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["local", "remote"])
async def test_only_reads_are_answered(db, where):
    apps, reached = _apps()
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        response = await _get(apps[where], "/api/v1/memories", method=method)
        assert response.status_code == 405, (where, method)
    head = await _get(apps[where], "/api/v1/overview", method="HEAD")
    assert head.status_code == 200 and head.content == b"" and int(head.headers["content-length"]) > 0
    assert reached == []


@pytest.mark.asyncio
async def test_every_reader_of_the_history_is_told_what_is_recorded_and_why(db, monkeypatch):
    from cpersona import tool_surface

    monkeypatch.setattr(config, "RECALL_LOG", None)
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 9)
    apps, _ = _apps()
    said = {"recalls": False, "writes": True, "decided_by": "default", "store_choice": None, "recalls_kept": 9, "recalls_held": 0, "newest_recall": 0}

    async def told():
        out = [(await _get(app, "/api/v1/recalls", params={"kind": "all", "limit": 1})).json()["recording"] for app in apps.values()]
        assert out[0] == out[1]
        return out[0]

    record = tool_surface.record_path()
    before = open(record).read() if os.path.exists(record) else None
    try:
        assert await told() == said
        transport = httpx.ASGITransport(app=apps["local"])
        async with httpx.AsyncClient(transport=transport, base_url=f"http://{LOCAL_HOST}") as client:
            chosen = await client.post("/api/v1/recalls", headers={"Authorization": f"Bearer {TOKEN}"}, json={"choice": True})
        assert chosen.status_code == 200
        assert await told() == chosen.json()["recording"] == {**said, "recalls": True, "decided_by": "store_choice", "store_choice": True}
        monkeypatch.setattr(config, "RECALL_LOG", False)
        assert await told() == {**said, "decided_by": "server", "store_choice": True}
    finally:
        if before is None:
            os.remove(record)
        else:
            with open(record, "w") as handle:
                handle.write(before)
        tool_surface._reset()


@pytest.mark.asyncio
async def test_the_local_services_own_routes_still_answer_ahead_of_the_api(db):
    apps, _ = _apps()
    response = await _get(apps["local"], "/api/v1/instance")
    assert response.status_code == 200 and response.json()["service"] == "cpersona"
    # The API's mount is handed every path below the prefix that no route matched
    # in full, these routes with another method among them: refused as they would be.
    refusal = {"ok": False, "error": "Method not allowed."}
    refused = await _get(apps["local"], "/api/v1/stop")
    assert refused.status_code == 405 and refused.headers["allow"] == "POST"
    assert refused.json() == refusal
    refused = await _get(apps["local"], "/api/v1/instance", method="POST")
    assert refused.status_code == 405 and refused.json() == refusal
    # Another spelling of their paths names nothing here, and stops nothing.
    for path, method in (("/api/v1/instance/", "GET"), ("/api/v1/stop/", "POST")):
        missing = await _get(apps["local"], path, method=method)
        assert missing.status_code == 404 and missing.json() == {"ok": False, "error": "not found"}, path


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["local", "remote"])
async def test_a_number_too_large_for_the_store_is_a_bad_request(db, where):
    await _two_agents(db)
    apps, _ = _apps()
    for route, params in (("memory", {"id": "9" * 30}), ("memories", {"offset": "9" * 30}), ("graph", {"around": "9" * 30})):
        response = await _get(apps[where], f"/api/v1/{route}", params=params)
        assert response.status_code == 400 and response.json()["ok"] is False, (where, route)


@pytest.mark.asyncio
async def test_a_failed_health_check_tells_only_the_owner_why(db, monkeypatch):
    def broken(loop):
        def report():
            raise RuntimeError("cannot read /srv/secret/store.db")
        return report

    monkeypatch.setattr(server, "_dashboard_health", broken)
    apps, _ = _apps()
    remote = await _get(apps["remote"], "/api/v1/health")
    assert remote.status_code == 502 and "/srv/secret" not in remote.text
    local = await _get(apps["local"], "/api/v1/health")
    assert local.status_code == 502 and "/srv/secret" in local.text


def test_the_store_is_named_by_its_file_whichever_separator_its_path_uses():
    assert api.store_name("/srv/data/store.db") == "store.db"
    assert api.store_name("C:\\Users\\me\\store.db") == "store.db"
    assert api.store_name("store.db") == "store.db"


@pytest.mark.asyncio
async def test_a_service_on_its_way_out_sends_a_reader_to_the_next_one(db):
    async def endpoint(scope, receive, send):
        raise AssertionError("not reached")

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    app = server._build_local_service_app(TOKEN, PORT, endpoint, lifespan, server._Activity(), lambda: None, lambda: True)
    response = await _get(app, "/api/v1/overview")
    assert response.status_code == 503 and response.json()["stopping"] is True


@pytest.mark.asyncio
async def test_the_local_service_refuses_a_page_that_rebinds_its_name(db):
    await _two_agents(db)
    apps, _ = _apps()
    transport = httpx.ASGITransport(app=apps["local"])
    async with httpx.AsyncClient(transport=transport, base_url="http://attacker.example") as client:
        response = await client.get(
            "/api/v1/memories", headers={"host": f"attacker.example:{PORT}", "Authorization": f"Bearer {TOKEN}"}
        )
    # Refused for its Host before the token is looked at.
    assert response.status_code == 421 and "alpha" not in response.text


# ---- What a caller on an HTTP server may read

@pytest.mark.asyncio
async def test_a_client_reads_only_the_agents_its_grants_let_it_read(db):
    ids = await _two_agents(db)
    _clients(v={"a": acl.PERM_READ})
    apps, reached = _apps()
    app = apps["remote"]
    listed = (await _get(app, "/api/v1/memories", token="tok-v")).json()
    assert "alpha note" in json.dumps(listed) and "bravo" not in json.dumps(listed)
    assert (await _get(app, "/api/v1/memory", token="tok-v", params={"id": str(ids["b"])})).status_code == 404
    assert (await _get(app, "/api/v1/memory", token="tok-v", params={"id": str(ids["a"])})).status_code == 200
    assert (await _get(app, "/api/v1/episode", token="tok-v", params={"id": str(ids["ep_b"])})).status_code == 404
    found = (await _get(app, "/api/v1/search", token="tok-v", params={"q": "bravo"})).json()
    assert "bravo" not in json.dumps(found)
    # The entity of a mentions b's memory; the hidden end leaves no id behind.
    entity = (await _get(app, "/api/v1/entity", token="tok-v", params={"id": str(ids["entity"])})).json()
    assert f"mem:{ids['b']}" not in json.dumps(entity)
    assert reached == []


@pytest.mark.asyncio
async def test_a_client_that_reads_every_agent_sees_both(db):
    await _two_agents(db)
    _clients(v={"*": acl.PERM_READ})
    apps, _ = _apps()
    listed = json.dumps((await _get(apps["remote"], "/api/v1/memories", token="tok-v")).json())
    assert "alpha note" in listed and "bravo secret" in listed


@pytest.mark.asyncio
async def test_the_state_tells_a_client_of_some_agents_nothing_that_describes_every_agent(db):
    # The index files and the store's files hold every agent's rows, so their sizes,
    # rows and states are the whole store's activity: only a reader of every agent
    # gets them, on the HTTP server and on the local service alike.
    await _two_agents(db)
    await db.execute("UPDATE memories SET embedding_model = agent_id")
    await db.commit()
    _clients(v={"a": acl.PERM_READ}, w={"*": acl.PERM_READ})
    apps, _ = _apps()
    some = (await _get(apps["remote"], "/api/v1/state", token="tok-v")).json()
    assert "files" not in some and "indexes" not in some and "vectors" not in some
    assert some["by_model"]["memories"] == [{"label": "a", "count": 1, "status": "unknown"}]
    every = (await _get(apps["remote"], "/api/v1/state", token="tok-w")).json()
    assert "files" in every and "vectors" in every and len(every["indexes"]) == 4
    assert [r["label"] for r in every["by_model"]["memories"]] == ["a", "b"]
    acl.activate(acl.AclConfig(grants_by_client={"local": {"a": acl.PERM_READ}}, token_entries=()))
    apps, _ = _apps()
    local = (await _get(apps["local"], "/api/v1/state")).json()
    assert "files" not in local and "indexes" not in local and "vectors" not in local
    assert local["by_model"] == some["by_model"]


@pytest.mark.asyncio
async def test_with_an_acl_the_local_service_reads_what_the_local_principal_may(db):
    # Every request to the local service is the reserved "local" principal, as the
    # stdio process was: the read API shows it no more than its tools would.
    ids = await _two_agents(db)
    acl.activate(acl.AclConfig(grants_by_client={"local": {"a": acl.PERM_READ}}, token_entries=()))
    apps, _ = _apps()
    app = apps["local"]
    listed = json.dumps((await _get(app, "/api/v1/memories")).json())
    assert "alpha note" in listed and "bravo" not in listed
    assert (await _get(app, "/api/v1/memory", params={"id": str(ids["b"])})).status_code == 404
    assert (await _get(app, "/api/v1/health")).status_code == 404
    # A table with no row for the local principal grants it nothing.
    acl.activate(acl.AclConfig(grants_by_client={"v": {"*": acl.PERM_READ}}, token_entries=(("tok-v", "v"),)))
    apps, _ = _apps()
    assert (await _get(apps["local"], "/api/v1/memories")).status_code == 403


@pytest.mark.asyncio
async def test_a_per_subject_connection_reads_nothing(db):
    await _two_agents(db)
    acl.activate(acl.AclConfig(
        grants_by_client={"p": {"*": acl.PERM_READ}},
        token_entries=(("tok-p", "p"),),
        per_subject_clients=frozenset({"p"}),
    ))
    apps, _ = _apps()
    response = await _get(apps["remote"], "/api/v1/memories", token="tok-p")
    assert response.status_code == 403 and response.json()["error"] == api.PER_SUBJECT
    assert "alpha" not in response.text


def test_a_principal_whose_client_has_no_grants_reads_nothing():
    acl.activate(acl.AclConfig(grants_by_client={"v": {"*": acl.PERM_READ}}, token_entries=()))
    try:
        for principal in (None, acl.Principal(client_id="stranger")):
            token = acl.set_principal(principal)
            try:
                assert api.caller_viewer() == (None, api.NO_GRANTS)
            finally:
                acl.reset_principal(token)
        token = acl.set_principal(acl.Principal(client_id="v"))
        try:
            reach, _ = api.caller_viewer()
            assert reach is not None and reach.everything
        finally:
            acl.reset_principal(token)
    finally:
        acl.activate(None)


@pytest.mark.asyncio
async def test_a_remote_caller_is_not_told_where_the_store_is(db, monkeypatch, tmp_path):
    missing = str(tmp_path / "gone" / "store.db")
    monkeypatch.setattr(config, "DB_PATH", missing)
    apps, _ = _apps()
    remote_answer = await _get(apps["remote"], "/api/v1/overview")
    assert remote_answer.status_code == 409 and missing not in remote_answer.text
    # The local service's caller owns the file, and is told which one it is.
    local_answer = await _get(apps["local"], "/api/v1/overview")
    assert local_answer.status_code == 409 and missing in local_answer.text


@pytest.mark.asyncio
async def test_store_health_is_shown_only_to_a_caller_who_reads_every_agent(db, monkeypatch):
    await _two_agents(db)
    monkeypatch.setattr(server, "_dashboard_health", lambda loop: lambda: {"status": "healthy"})
    apps, _ = _apps()
    local = await _get(apps["local"], "/api/v1/health")
    assert local.status_code == 200 and local.json()["status"] == "healthy"
    assert (await _get(apps["remote"], "/api/v1/health")).status_code == 200
    _clients(every={"*": acl.PERM_READ}, some={"a": acl.PERM_READ}, most={"*": acl.PERM_READ, "b": acl.PERM_NONE})
    apps, _ = _apps()
    assert (await _get(apps["remote"], "/api/v1/health", token="tok-every")).status_code == 200
    assert (await _get(apps["remote"], "/api/v1/health", token="tok-some")).status_code == 404
    assert (await _get(apps["remote"], "/api/v1/health", token="tok-most")).status_code == 404


@pytest.mark.asyncio
async def test_one_health_check_runs_at_a_time(db, monkeypatch):
    import asyncio
    import threading

    started, release = threading.Event(), threading.Event()

    def slow(loop):
        def report():
            started.set()
            release.wait(10)
            return {"status": "healthy"}
        return report

    monkeypatch.setattr(server, "_dashboard_health", slow)
    apps, _ = _apps()
    first = asyncio.create_task(_get(apps["local"], "/api/v1/health"))
    assert await asyncio.to_thread(started.wait, 10)
    second = await _get(apps["local"], "/api/v1/health")
    assert second.status_code == 429
    release.set()
    assert (await first).status_code == 200
    # Once it has finished, the next one runs.
    assert (await _get(apps["local"], "/api/v1/health")).status_code == 200


@pytest.mark.asyncio
async def test_a_health_check_whose_caller_went_away_counts_until_it_has_finished(db, monkeypatch):
    import asyncio
    import threading

    started, release = threading.Event(), threading.Event()

    def slow(loop):
        def report():
            started.set()
            release.wait(10)
            return {"status": "healthy"}
        return report

    monkeypatch.setattr(server, "_dashboard_health", slow)
    apps, _ = _apps()
    gone = asyncio.create_task(_get(apps["local"], "/api/v1/health"))
    assert await asyncio.to_thread(started.wait, 10)
    gone.cancel()  # the caller closed its connection; its check runs on in its thread
    with contextlib.suppress(asyncio.CancelledError):
        await gone
    assert (await _get(apps["local"], "/api/v1/health")).status_code == 429
    release.set()
    for _ in range(200):
        answer = await _get(apps["local"], "/api/v1/health")
        if answer.status_code != 429:
            break
        await asyncio.sleep(0.01)
    assert answer.status_code == 200


@pytest.mark.asyncio
async def test_a_dashboard_health_check_given_up_on_stops(monkeypatch):
    import asyncio

    stopped = asyncio.Event()

    async def slow():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.set()
            raise

    monkeypatch.setattr(server, "do_check_health", slow)
    monkeypatch.setattr(server, "DASHBOARD_HEALTH_TIMEOUT_SECS", 0.05)
    report = server._dashboard_health(asyncio.get_running_loop())
    with pytest.raises(TimeoutError):
        await asyncio.to_thread(report)
    # Not left running beside the next check.
    await asyncio.wait_for(stopped.wait(), 5)


@pytest.mark.asyncio
async def test_with_the_remote_dashboard_off_an_http_server_has_no_read_api(db, monkeypatch):
    await _two_agents(db)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", False)
    apps, reached = _apps()
    response = await _get(apps["remote"], "/api/v1/memories")
    # Not the API: the path goes where every other authenticated path goes.
    assert response.text == "mcp" and reached == ["/api/v1/memories"]
