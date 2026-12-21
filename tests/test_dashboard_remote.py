"""The dashboard over HTTP (2.6.15): one-time links, signed sessions, and each viewer's reach.

Pinned on real requests through the server's own app (``_build_http_app``), so the
mount, the bearer pass-through and the dashboard's own session check are tested as
they are wired, not as classes alone. A viewer's reach is pinned on two agents whose
records name each other, so a view that leaked one row, or one id in a line, fails.
"""

import contextlib
import json
import time

import numpy as np
import pytest
import pytest_asyncio

from cpersona import acl, config, database, server
from cpersona.dashboard import graph, overall, remote, store, web
from cpersona.dashboard.scope import Scope
from cpersona.database import get_db
from tests.conftest import page_proof

TOKEN = "bearer-for-tests"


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
    monkeypatch.setattr(config, "DASHBOARD_SESSION_KEY", "key-for-tests")
    yield conn
    acl.activate(None)
    remote.clear()
    graph.clear_cache()
    overall.clear_cache()


def _vec(*xs) -> bytes:
    return np.asarray(xs, dtype=np.float32).tobytes()


async def _two_agents(conn):
    """a's memory, b's memory, near each other; an entity of a mentioning both; a
    relation of a joining both memories."""
    ids = {}
    for agent, text, vec in (("a", "alpha note", _vec(1, 0, 0, 0)), ("b", "bravo secret", _vec(0.99, 0.1, 0, 0))):
        cur = await conn.execute(
            "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?, ?, '2026-10-01T00:00:00+00:00', ?)",
            (agent, text, vec),
        )
        ids[agent] = cur.lastrowid
    cur = await conn.execute(
        "INSERT INTO entities (agent_id, name, normalized, declared_by, created_at) VALUES ('a', 'Thing', 'thing', 'a', 'x')"
    )
    ent = cur.lastrowid
    for ref in (f"mem:{ids['a']}", f"mem:{ids['b']}"):
        await conn.execute("INSERT INTO entity_mentions (entity_id, ref, declared_by, created_at) VALUES (?, ?, 'a', 'x')", (ent, ref))
    await conn.execute(
        "INSERT INTO relations (agent_id, subject_kind, subject_id, predicate, object_kind, object_id, declared_by, declared_at) "
        "VALUES ('a', 'mem', ?, 'cites', 'mem', ?, 'a', 'x')",
        (ids["a"], ids["b"]),
    )
    await conn.commit()
    return ids, ent


def _answer(route, scope, **q):
    return web.answer(database.DB_PATH, route, {k: str(v) for k, v in q.items()}, "t.db", scope)


# ---- Reach

@pytest.mark.asyncio
async def test_a_viewer_sees_only_the_agents_they_read(db):
    ids, _ = await _two_agents(db)
    only_a = Scope({"a": acl.PERM_READ})
    code, ov = _answer("/api/overview", only_a)
    assert code == 200 and ov["counts"]["memories"] == 1
    assert [r["id"] for r in _answer("/api/memories", only_a)[1]["rows"]] == [ids["a"]]
    assert _answer("/api/search", only_a, q="secret")[1]["total"] == 0
    assert _answer("/api/memory", only_a, id=ids["b"])[0] == 404
    assert [k["key"] for k in _answer("/api/tree", only_a)[1]] == ["a"]
    # Everyone else (no ACL) still sees both.
    assert _answer("/api/overview", Scope(None))[1]["counts"]["memories"] == 2


@pytest.mark.asyncio
async def test_a_hidden_record_leaves_no_id_in_mentions_relations_or_neighbours(db):
    ids, ent = await _two_agents(db)
    only_a = Scope({"a": acl.PERM_READ})
    hidden = f"m:{ids['b']}"
    for route, q in (("/api/graph", {}), ("/api/graph", {"around": ids["a"]}), ("/api/graph", {"entity": ent})):
        code, out = _answer(route, only_a, **q)
        assert code == 200, (route, q, out)
        text = json.dumps(out)
        assert hidden not in text and "bravo" not in text, (route, q)
    # With both readable, the same pictures do carry b: the checks above can fail.
    both = Scope({"*": acl.PERM_READ})
    assert hidden in json.dumps(_answer("/api/graph", both, around=ids["a"])[1])
    assert hidden in json.dumps(_answer("/api/graph", both, entity=ent)[1])


@pytest.mark.asyncio
async def test_a_named_exception_hides_that_agent_from_a_wildcard(db):
    ids, _ = await _two_agents(db)
    code, out = _answer("/api/memories", Scope({"*": acl.PERM_READ, "b": acl.PERM_NONE}))
    assert [r["id"] for r in out["rows"]] == [ids["a"]]


@pytest.mark.asyncio
async def test_computed_pictures_are_not_shared_across_viewers(db):
    ids, _ = await _two_agents(db)
    wide = _answer("/api/map", Scope({"*": acl.PERM_READ}), lens="clusters")[1]
    narrow = _answer("/api/map", Scope({"a": acl.PERM_READ}), lens="clusters")[1]
    assert wide["total"] == 2 and narrow["total"] == 1
    assert "bravo" not in json.dumps(narrow)


# ---- Links and sessions

def _clients(**grants):
    """An ACL whose client ``name`` holds token ``tok-<name>`` and the grants given."""
    acl.activate(acl.AclConfig(
        grants_by_client=dict(grants),
        token_entries=tuple((f"tok-{name}", name) for name in grants),
    ))


def _clock(monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(remote.time, "time", lambda: now[0])
    return now


def test_a_link_opens_once(db):
    code = remote.issue_link()
    assert remote.redeem(code, database.DB_PATH) is not None
    assert remote.redeem(code, database.DB_PATH) is None
    assert remote.redeem("never-issued", database.DB_PATH) is None


def test_a_link_lasts_ten_minutes(db, monkeypatch):
    now = _clock(monkeypatch)
    code = remote.issue_link()
    now[0] += remote.LINK_SECONDS - 1
    assert remote.redeem(code, database.DB_PATH) is not None
    code = remote.issue_link()
    now[0] += remote.LINK_SECONDS + 1
    assert remote.redeem(code, database.DB_PATH) is None
    assert remote.LINK_SECONDS == 600


def test_a_session_lasts_thirty_days_and_is_renewed_while_used(db, monkeypatch):
    now = _clock(monkeypatch)
    value = remote.redeem(remote.issue_link(), database.DB_PATH)
    viewer, renewed = remote.session(value, database.DB_PATH)
    assert viewer.grants is None and renewed is None  # fresh: nothing to renew
    now[0] += remote.SESSION_SECONDS / 2 + 1
    _, renewed = remote.session(value, database.DB_PATH)
    assert renewed is not None and renewed != value
    now[0] += remote.SESSION_SECONDS / 2  # past the first cookie's end
    assert remote.session(value, database.DB_PATH) is None
    assert remote.session(renewed, database.DB_PATH) is not None
    assert remote.SESSION_SECONDS == 30 * 86400


def test_a_session_outlives_a_restart_through_the_key_file(db, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DASHBOARD_SESSION_KEY", "")
    store_path = str(tmp_path / "memories.db")
    remote.clear()
    value = remote.redeem(remote.issue_link(), store_path)
    key_file = tmp_path / "memories-dashboard.key"
    assert key_file.exists() and (key_file.stat().st_mode & 0o777) == 0o600
    remote.clear()  # what a restart forgets
    assert remote.session(value, store_path) is not None
    key_file.unlink()  # a new key ends every session
    remote.clear()
    assert remote.session(value, store_path) is None


def test_replacing_the_token_or_removing_the_client_ends_the_session(db):
    _clients(v={"a": acl.PERM_READ})
    value = remote.redeem(remote.issue_link("v"), database.DB_PATH)
    assert remote.session(value, database.DB_PATH) is not None
    acl.activate(acl.AclConfig(grants_by_client={"v": {"a": acl.PERM_READ}}, token_entries=(("tok-new", "v"),)))
    assert remote.session(value, database.DB_PATH) is None
    _clients(v={"a": acl.PERM_READ})
    assert remote.session(value, database.DB_PATH) is not None  # the old token again
    _clients(w={"a": acl.PERM_READ})
    assert remote.session(value, database.DB_PATH) is None
    acl.activate(acl.AclConfig(
        grants_by_client={"v": {"a": acl.PERM_READ}}, token_entries=(("tok-v", "v"),), per_subject_clients=frozenset({"v"})
    ))
    assert remote.session(value, database.DB_PATH) is None


def test_without_an_acl_the_session_is_bound_to_the_servers_token(db):
    value = remote.redeem(remote.issue_link(), database.DB_PATH, "server-token")
    assert remote.session(value, database.DB_PATH, "server-token") is not None
    assert remote.session(value, database.DB_PATH, "another-token") is None
    # A link made for a client cannot open a session when no ACL names it.
    assert remote.redeem(remote.issue_link("v"), database.DB_PATH, "server-token") is None


def test_a_session_cookie_cannot_be_altered(db):
    _clients(v={"a": acl.PERM_READ}, w={"*": acl.PERM_READ})
    value = remote.redeem(remote.issue_link("v"), database.DB_PATH)
    version, owner, until, mac = value.split(".")
    wider = ".".join((version, remote._b64(b"w"), until, mac))
    later = ".".join((version, owner, str(int(until) + 86400), mac))
    for forged in (wider, later, value[:-2], "v1.x.y.z", "", "garbage"):
        assert remote.session(forged, database.DB_PATH) is None, forged
    assert remote.session(value, database.DB_PATH) is not None


def test_the_grants_are_read_again_on_every_request(db):
    _clients(v={"a": acl.PERM_READ})
    value = remote.redeem(remote.issue_link("v"), database.DB_PATH)
    assert remote.session(value, database.DB_PATH)[0].grants == {"a": acl.PERM_READ}
    _clients(v={"b": acl.PERM_READ})
    assert remote.session(value, database.DB_PATH)[0].grants == {"b": acl.PERM_READ}


# ---- Wiring through the server's app

def _app(monkeypatch, on=True):
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", on)
    monkeypatch.setattr(config, "DASHBOARD", True)
    if not config.DASHBOARD_PUBLIC_URL:  # bug-1026: served only where people can reach it
        monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://memory.example.com")
    reached = []

    async def endpoint(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"mcp"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    return server._build_http_app(TOKEN, endpoint, lifespan), reached


async def _get(app, path, query=b"", headers=(), method="GET"):
    messages = []
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "https",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": query,
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8402),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        messages.append(m)

    await app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], {k.decode(): v.decode() for k, v in start.get("headers", [])}, body


async def _login(app, owner=""):
    """The cookie header a link for ``owner`` opens, through the app."""
    code = remote.issue_link(owner)
    status, headers, _ = await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)], method="POST")
    assert status == 204
    return headers["set-cookie"].split(";")[0]


@pytest.mark.asyncio
async def test_a_link_becomes_a_session_cookie_that_reads_the_viewers_agents(db, monkeypatch):
    ids, _ = await _two_agents(db)
    app, reached = _app(monkeypatch)
    _clients(v={"a": acl.PERM_READ})
    code = remote.issue_link("v")
    status, headers, _ = await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)], method="POST")
    assert status == 204
    cookie = headers["set-cookie"]
    for flag in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/dashboard/", f"Max-Age={remote.SESSION_SECONDS}"):
        assert flag in cookie
    sid = cookie.split(";")[0]
    status, _, body = await _get(app, "/dashboard/api/overview", headers=[("cookie", sid)])
    assert status == 200 and json.loads(body)["counts"]["memories"] == 1
    # The same code again is refused, and so is none at all.
    assert (await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)], method="POST"))[0] == 410
    assert (await _get(app, "/dashboard/api/session", method="POST"))[0] == 410
    assert reached == []


@pytest.mark.asyncio
async def test_without_a_session_the_dashboard_data_is_refused(db, monkeypatch):
    await _two_agents(db)
    app, reached = _app(monkeypatch)
    assert (await _get(app, "/dashboard/api/overview"))[0] == 401
    assert (await _get(app, "/dashboard/api/overview", headers=[("cookie", f"{remote.COOKIE}=forged")]))[0] == 401
    # The page itself carries no data and opens without one.
    status, _, body = await _get(app, "/dashboard/")
    assert status == 200 and b"app.js" in body
    assert (await _get(app, "/dashboard/api/overview", method="POST"))[0] == 405
    assert reached == []


@pytest.mark.asyncio
async def test_only_the_dashboard_prefix_skips_the_bearer_check(db, monkeypatch):
    app, reached = _app(monkeypatch)
    # The bare prefix too: Mount("/dashboard") does not match it, so a pass-through
    # for it would hand an unauthenticated request to the MCP mount behind.
    for path in ("/mcp", "/", "/dashboard", "/dashboardx", "/dashboard-api", "/mcp/dashboard"):
        assert (await _get(app, path, method="POST"))[0] == 401, path
        assert (await _get(app, path))[0] == 401, path
    # A path that only starts like the dashboard is routed to it, never to MCP.
    assert (await _get(app, "/dashboard/../mcp", method="POST"))[0] == 405
    assert reached == []
    # With a bearer token, MCP is reached as before.
    assert (await _get(app, "/mcp", method="POST", headers=[("authorization", f"Bearer {TOKEN}")]))[0] == 200
    assert reached == ["/mcp"]


@pytest.mark.asyncio
async def test_with_the_setting_off_there_is_no_dashboard(db, monkeypatch):
    app, reached = _app(monkeypatch, on=False)
    assert (await _get(app, "/dashboard/"))[0] == 401
    assert reached == []


# ---- The tool

@pytest.mark.asyncio
async def test_the_tool_needs_a_public_address_and_returns_a_one_time_link(db, monkeypatch):
    monkeypatch.setattr(config, "transport", lambda: "streamable-http")
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "")
    out = await server.do_open_dashboard()
    assert "CPERSONA_DASHBOARD_PUBLIC_URL" in json.dumps(out)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://memory.example.com")
    out = await server.do_open_dashboard()
    # The code is after the "#", so no request line (and no access log) carries it.
    assert out["ok"] and out["url"].startswith("https://memory.example.com/dashboard/#c=")
    code = out["url"].split("#c=", 1)[1]
    assert remote.redeem(code, database.DB_PATH) is not None
    assert "deprecated" not in out and out["hint"].endswith(server._REMOTE_WITHOUT_AN_AGENT)


@pytest.mark.asyncio
async def test_a_per_subject_connection_is_refused(db, monkeypatch):
    monkeypatch.setattr(config, "transport", lambda: "streamable-http")
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://memory.example.com")
    cfg = acl.AclConfig(grants_by_client={"p": {"*": acl.PERM_READ}}, token_entries=(), per_subject_clients=frozenset({"p"}))
    acl.activate(cfg)
    tok = acl.set_principal(acl.Principal(client_id="p"))
    try:
        out = await server.do_open_dashboard()
    finally:
        acl.reset_principal(tok)
        acl.activate(None)
    assert not out.get("ok") and "per-subject" in json.dumps(out)


@pytest.mark.asyncio
async def test_rows_tying_records_together_are_kept_only_when_every_end_is_visible(db):
    ids, ent = await _two_agents(db)
    await db.execute(
        "INSERT INTO record_nodes (parent_kind, parent_id, node_index, start_char, end_char, token_count, window) VALUES ('mem', ?, 0, 0, 5, 2, 512)",
        (ids["b"],),
    )
    await db.commit()
    conn = store.open_store(database.DB_PATH)
    Scope({"a": acl.PERM_READ}).apply(conn)
    try:
        refs = [r[0] for r in conn.execute("SELECT ref FROM entity_mentions")]
        assert refs == [f"mem:{ids['a']}"]  # the mention of b's memory is gone
        assert conn.execute("SELECT count(*) FROM relations").fetchone()[0] == 0  # it names b's memory
        assert conn.execute("SELECT count(*) FROM record_nodes").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM main.relations").fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_two_viewers_whose_stores_look_alike_still_get_their_own_pictures(db):
    # Inserted in the order a, b, d, b, a, c, the ids are n+1 .. n+6: a holds n+1 and
    # n+5, b holds n+2 and n+4, c holds n+6. A viewer of a and c and a viewer of b and
    # c then see three memories with the same highest id and the same sum of ids,
    # so a cache keyed only by what the store looks like would serve one the other's.
    for agent, text in (("a", "alpha one"), ("b", "bravo one"), ("d", "delta"), ("b", "bravo two"), ("a", "alpha two"), ("c", "charlie")):
        await db.execute(
            "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?, ?, '2026-10-01T00:00:00+00:00', ?)",
            (agent, text, _vec(1, 0, 0, 0)),
        )
    await db.commit()
    first = _answer("/api/map", Scope({"a": acl.PERM_READ, "c": acl.PERM_READ}), lens="clusters")[1]
    second = _answer("/api/map", Scope({"b": acl.PERM_READ, "c": acl.PERM_READ}), lens="clusters")[1]
    assert "alpha" in json.dumps(first)
    assert "alpha" not in json.dumps(second)


# ---- Found by the security review before merge

@pytest.mark.asyncio
async def test_store_health_is_shown_only_to_a_viewer_who_reads_every_agent(db, monkeypatch):
    await _two_agents(db)
    monkeypatch.setattr(server, "_dashboard_health", lambda loop: lambda: {"status": "healthy"})
    app, _ = _app(monkeypatch)

    async def health_for(grants):
        if grants is None:
            acl.activate(None)
            cookie = await _login(app)
        else:
            _clients(v=grants)
            cookie = await _login(app, "v")
        return await _get(app, "/dashboard/api/health", headers=[("cookie", cookie)])

    status, _, body = await health_for(None)
    assert status == 200 and json.loads(body)["status"] == "healthy"
    assert (await health_for({"*": acl.PERM_READ}))[0] == 200
    assert (await health_for({"a": acl.PERM_READ}))[0] == 404
    assert (await health_for({"*": acl.PERM_READ, "b": acl.PERM_NONE}))[0] == 404


@pytest.mark.asyncio
async def test_episodes_blocks_and_aliases_are_narrowed_too(db):
    ids, ent = await _two_agents(db)
    await db.execute("INSERT INTO episodes (agent_id, summary) VALUES ('a', 'alpha day'), ('b', 'bravo day')")
    await db.execute(
        "INSERT INTO record_blocks (parent_kind, parent_id, block_index, agent_id, start_char, end_char) "
        "VALUES ('mem', ?, 0, 'a', 0, 5), ('mem', ?, 0, 'b', 0, 5)",
        (ids["a"], ids["b"]),
    )
    cur = await db.execute(
        "INSERT INTO entities (agent_id, name, normalized, declared_by, created_at) VALUES ('b', 'Hidden', 'hidden', 'b', 'x')"
    )
    await db.execute(
        "INSERT INTO entity_aliases (entity_id, alias, normalized) VALUES (?, 'Thingy', 'thingy'), (?, 'Secret', 'secret')",
        (ent, cur.lastrowid),
    )
    await db.commit()
    only_a = Scope({"a": acl.PERM_READ})
    counts = _answer("/api/overview", only_a)[1]["counts"]
    assert counts["episodes"] == 1
    conn = store.open_store(database.DB_PATH)
    only_a.apply(conn)
    try:
        assert [r[0] for r in conn.execute("SELECT summary FROM episodes")] == ["alpha day"]
        assert [r[0] for r in conn.execute("SELECT parent_id FROM record_blocks")] == [ids["a"]]
        assert [r[0] for r in conn.execute("SELECT alias FROM entity_aliases")] == ["Thingy"]
        assert [r[0] for r in conn.execute("SELECT name FROM entities")] == ["Thing"]
    finally:
        conn.close()
    assert _answer("/api/overview", Scope(None))[1]["counts"]["episodes"] == 2


@pytest.mark.asyncio
async def test_full_text_search_and_the_other_lenses_stay_in_reach(db):
    ids, ent = await _two_agents(db)
    only_a = Scope({"a": acl.PERM_READ})
    # Three letters or more take the full-text index, which is not a narrowed view.
    assert _answer("/api/memories", only_a, q="bravo")[1]["rows"] == []
    assert [r["id"] for r in _answer("/api/memories", Scope(None), q="bravo")[1]["rows"]] == [ids["b"]]
    for lens in ("tree", "entities", "clusters"):
        code, out = _answer("/api/map", only_a, lens=lens)
        assert code == 200, (lens, out)
        assert "bravo" not in json.dumps(out) and f"m:{ids['b']}" not in json.dumps(out), lens
    assert _answer("/api/graph", only_a, cluster_of=ids["b"])[0] == 404
    assert _answer("/api/graph", only_a, cluster_of=ids["a"])[0] == 200


@pytest.mark.asyncio
async def test_without_a_known_caller_no_link_is_made(db):
    acl.activate(acl.AclConfig(grants_by_client={"p": {"*": acl.PERM_READ}}, token_entries=(), per_subject_clients=frozenset()))
    try:
        with pytest.raises(PermissionError):
            from cpersona.dashboard import scope as scope_module

            scope_module.for_principal()
    finally:
        acl.activate(None)


def test_one_client_asking_again_and_again_pushes_out_only_its_own_links(db):
    _clients(victim={"a": acl.PERM_READ}, flood={"b": acl.PERM_READ})
    victim = remote.issue_link("victim")
    first = remote.issue_link("flood")
    for _ in range(remote.MAX_PER_OWNER * 3):
        last = remote.issue_link("flood")
    assert remote.redeem(victim, database.DB_PATH) is not None
    assert remote.redeem(first, database.DB_PATH) is None  # the flooding client's oldest went first
    assert remote.redeem(last, database.DB_PATH) is not None


@pytest.mark.asyncio
async def test_two_session_cookies_are_not_guessed_between(db, monkeypatch):
    await _two_agents(db)
    app, _ = _app(monkeypatch)
    _clients(v={"a": acl.PERM_READ}, w={"*": acl.PERM_READ})
    sid = await _login(app, "v")
    other = await _login(app, "w")
    ok = await _get(app, "/dashboard/api/overview", headers=[("cookie", sid)])
    assert ok[0] == 200
    both = f"{other}; {sid}"
    assert (await _get(app, "/dashboard/api/overview", headers=[("cookie", both)]))[0] == 401


@pytest.mark.asyncio
async def test_a_head_request_neither_uses_a_code_up_nor_carries_a_body(db, monkeypatch):
    app, _ = _app(monkeypatch)
    code = remote.issue_link()
    # Only a POST opens a session: neither a HEAD nor a GET (a link or an image on
    # another page) uses a code up.
    for method in ("HEAD", "GET"):
        assert (await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)], method=method))[0] == 405
    assert remote.redeem(code, database.DB_PATH, TOKEN) is not None
    status, headers, body = await _get(app, "/dashboard/", method="HEAD")
    assert status == 200 and body == b"" and int(headers["content-length"]) > 0


@pytest.mark.asyncio
async def test_the_tool_refuses_a_public_address_a_browser_would_drop_the_cookie_from(db, monkeypatch):
    monkeypatch.setattr(config, "transport", lambda: "streamable-http")
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "http://memory.example.com")
    out = await server.do_open_dashboard()
    assert not out.get("ok") and "https://" in json.dumps(out)
    # Plain http only at a loopback address written as one: a browser looks the
    # name localhost up on ::1 first, where a program of another account can listen
    # when this server holds 127.0.0.1 alone, and be sent the link.
    for name in ("http://localhost:8402", "http://LOCALHOST:8402", "http://x.localhost:8402"):
        monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", name)
        out = await server.do_open_dashboard()
        assert not out.get("ok") and "localhost" in json.dumps(out), name
    # Nor the loopback address the server does not listen on, for the same reason:
    # a program there could relay to the server and read what passes.
    for bind, accepted, refused in (
        (None, "http://127.0.0.1:8402", "http://[::1]:8402"),
        ("0.0.0.0", "http://127.0.0.1:8402", "http://[::1]:8402"),
        ("::1", "http://[::1]:8402", "http://127.0.0.1:8402"),
        ("::", "http://[::1]:8402", "http://127.0.0.1:8402"),
    ):
        if bind is None:
            monkeypatch.delenv("CPERSONA_HTTP_HOST", raising=False)
        else:
            monkeypatch.setenv("CPERSONA_HTTP_HOST", bind)
        monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", accepted)
        assert (await server.do_open_dashboard())["ok"], (bind, accepted)
        monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", refused)
        out = await server.do_open_dashboard()
        assert not out.get("ok") and "CPERSONA_HTTP_HOST" in json.dumps(out), (bind, refused)
    monkeypatch.delenv("CPERSONA_HTTP_HOST", raising=False)
    # Nor at another port than the server's (80 when the address names none): a
    # program of another account may hold any other and relay.
    monkeypatch.delenv("CPERSONA_HTTP_PORT", raising=False)
    for address in ("http://127.0.0.1", "http://127.0.0.1:80", "http://127.0.0.1:8080", "http://127.0.0.1:8402x", "http://127.0.0.1:0"):
        monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", address)
        out = await server.do_open_dashboard()
        assert not out.get("ok") and "CPERSONA_HTTP_PORT" in json.dumps(out), address
    monkeypatch.setenv("CPERSONA_HTTP_PORT", "9000")
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "http://127.0.0.1:9000")
    assert (await server.do_open_dashboard())["ok"]
    # A port of 0 is a port named, not none: it is not taken as 80.
    monkeypatch.setenv("CPERSONA_HTTP_PORT", "80")
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "http://127.0.0.1:0")
    assert not (await server.do_open_dashboard()).get("ok")
    monkeypatch.delenv("CPERSONA_HTTP_PORT", raising=False)
    # An address a browser reads as another host than the server does: a browser
    # takes a backslash as a slash, so the last one opens evil.example.
    for misread in (
        "http://evil.example\\@127.0.0.1:8402",
        "https://evil.example@memory.example.com",
        "https://evil.example\\memory.example.com",
    ):
        monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", misread)
        out = await server.do_open_dashboard()
        assert not out.get("ok") and "backslash" in json.dumps(out), misread


def test_a_remote_viewer_is_not_told_where_the_store_is(tmp_path):
    missing = str(tmp_path / "no-such-store.db")
    code, out = web.answer(missing, "/api/overview", {}, "t.db", Scope({"a": acl.PERM_READ}))
    assert code == 409 and str(tmp_path) not in json.dumps(out)
    # The loopback page, on the person's own machine, still names the file.
    code, out = web.answer(missing, "/api/overview", {}, "t.db", None)
    assert code == 409 and "no-such-store" in json.dumps(out)


def _remote_registration(env_extra: dict) -> dict:
    import os
    import subprocess
    import sys

    env = {**os.environ, "CPERSONA_DB_PATH": database.DB_PATH, "CPERSONA_DASHBOARD_REMOTE": "true", **env_extra}
    if "CPERSONA_TRANSPORT" not in env_extra:
        env.pop("CPERSONA_TRANSPORT", None)
    code = (
        "import json; from cpersona import server, acl\n"
        "t = next(t for t in server.registry._tools if t.name == 'open_dashboard')\n"
        "demands = acl.ACL_CLASSIFICATION['open_dashboard']({})\n"
        "print(json.dumps({'authenticated_only': demands == list(acl._AUTHENTICATED_ONLY),"
        " 'description': t.description, 'idempotent': t.annotations.idempotentHint}))"
    )
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_over_http_any_authenticated_caller_may_ask_and_each_call_is_a_new_link():
    http = _remote_registration({"CPERSONA_TRANSPORT": "streamable-http"})
    assert http["authenticated_only"] and not http["idempotent"]
    assert "only the agents this connection can read" in http["description"]
    # Under stdio the page shows every agent, so the tool still demands read on all.
    local = _remote_registration({})
    assert not local["authenticated_only"] and local["idempotent"]
    assert "127.0.0.1" in local["description"]


@pytest.mark.asyncio
async def test_a_used_session_is_renewed_and_signing_out_drops_it(db, monkeypatch):
    await _two_agents(db)
    now = _clock(monkeypatch)
    app, _ = _app(monkeypatch)
    cookie = await _login(app)
    status, headers, _ = await _get(app, "/dashboard/api/overview", headers=[("cookie", cookie)])
    assert status == 200 and "set-cookie" not in headers
    now[0] += remote.SESSION_SECONDS / 2 + 1
    status, headers, _ = await _get(app, "/dashboard/api/overview", headers=[("cookie", cookie)])
    assert status == 200 and f"Max-Age={remote.SESSION_SECONDS}" in headers["set-cookie"]
    renewed = headers["set-cookie"].split(";")[0]
    now[0] += remote.SESSION_SECONDS / 2
    assert (await _get(app, "/dashboard/api/overview", headers=[("cookie", cookie)]))[0] == 401
    assert (await _get(app, "/dashboard/api/overview", headers=[("cookie", renewed)]))[0] == 200
    status, headers, _ = await _get(app, "/dashboard/api/logout", headers=[("cookie", renewed)])
    assert status == 204 and headers["set-cookie"].startswith(f"{remote.COOKIE}=;") and "Max-Age=0" in headers["set-cookie"]


@pytest.mark.asyncio
async def test_the_servers_token_binds_the_session_through_the_app(db, monkeypatch):
    await _two_agents(db)
    app, _ = _app(monkeypatch)
    cookie = await _login(app)
    assert (await _get(app, "/dashboard/api/overview", headers=[("cookie", cookie)]))[0] == 200
    # The same cookie under a server with another token is refused.
    value = cookie.split("=", 1)[1]
    assert remote.session(value, database.DB_PATH, "another") is None
    assert remote.session(value, database.DB_PATH, TOKEN) is not None


def test_a_client_without_a_static_token_gets_no_link_session(db):
    # bug-961: a client that signs in another way (OAuth) has no static token to bind
    # a link's session to, and such a session outlived the provider's refusal of the
    # person. It signs in on the page instead (tests/test_dashboard_sign_in.py).
    acl.activate(acl.AclConfig(grants_by_client={"v": {"a": acl.PERM_READ}, "w": {"*": acl.PERM_READ}}, token_entries=()))
    assert remote.redeem(remote.issue_link("v"), database.DB_PATH) is None


def test_a_session_is_held_to_the_name_in_its_signature_and_its_row(db):
    acl.activate(acl.AclConfig(
        grants_by_client={"v": {"a": acl.PERM_READ}, "w": {"*": acl.PERM_READ}},
        token_entries=(("tok-v", "v"), ("tok-w", "w")),
    ))
    value = remote.redeem(remote.issue_link("v"), database.DB_PATH)
    assert remote.session(value, database.DB_PATH)[0].grants == {"a": acl.PERM_READ}
    version, _owner, until, mac = value.split(".")
    assert remote.session(".".join((version, remote._b64(b"w"), until, mac)), database.DB_PATH) is None
    acl.activate(acl.AclConfig(grants_by_client={"w": {"*": acl.PERM_READ}}, token_entries=(("tok-w", "w"),)))
    assert remote.session(value, database.DB_PATH) is None


@pytest.mark.asyncio
async def test_a_session_opens_only_from_the_dashboards_own_page(db, monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "https://memory.example.com")
    app, _ = _app(monkeypatch)
    for refused in (
        [("sec-fetch-site", "cross-site")],
        [("sec-fetch-site", "same-site")],
        [("origin", "https://attacker.example")],
    ):
        code = remote.issue_link()
        status, _, _ = await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code), *refused], method="POST")
        assert status == 403, refused
        # Refused before the code is looked at, so it still opens a session.
        assert remote.redeem(code, database.DB_PATH, TOKEN) is not None
    # From the page itself, behind a proxy that names another Host, or from no page.
    for allowed in (
        [("sec-fetch-site", "same-origin"), ("origin", "https://memory.example.com"), ("host", "127.0.0.1:8402")],
        [("origin", "https://memory.example.com")],
        [],
    ):
        code = remote.issue_link()
        status, _, _ = await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code), *allowed], method="POST")
        assert status == 204, allowed


@pytest.mark.asyncio
async def test_on_a_plain_http_address_the_session_is_a_token_the_tab_holds(db, monkeypatch):
    # bug-994: a cookie for http://127.0.0.1 is sent to every program on the
    # machine, so there the page gets a token for its tab instead.
    ids, _ = await _two_agents(db)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "http://127.0.0.1:8402")
    app, _ = _app(monkeypatch)
    code = remote.issue_link()
    status, headers, body = await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)], method="POST")
    assert status == 200 and "set-cookie" not in headers
    answer = json.loads(body)
    assert answer["expires_in_seconds"] == remote.HEADER_SESSION_SECONDS
    assert headers["clear-site-data"] == '"cache", "storage"'
    token = answer["token"]
    ok = await _get(app, "/dashboard/api/overview", headers=[("authorization", f"Bearer {token}")])
    assert ok[0] == 200 and json.loads(ok[2])["counts"]["memories"] == 2
    # As a cookie it opens nothing, nor does a token signed with the store's key.
    assert (await _get(app, "/dashboard/api/overview", headers=[("cookie", f"{remote.COOKIE}={token}")]))[0] == 401
    stored = remote.redeem(remote.issue_link(), database.DB_PATH, TOKEN)
    assert (await _get(app, "/dashboard/api/overview", headers=[("authorization", f"Bearer {stored}")]))[0] == 401
    # Not installable: another program may hold this address between two visits.
    assert (await _get(app, "/dashboard/sw.js"))[0] == 404
    assert b'rel="manifest"' not in (await _get(app, "/dashboard/"))[2]
    # Signing out sets no cookie to drop.
    status, headers, _ = await _get(app, "/dashboard/api/logout")
    assert status == 204 and "set-cookie" not in headers



@pytest.mark.asyncio
async def test_only_a_session_held_in_the_tab_is_given_a_key_to_prove_its_server(db, monkeypatch):
    # On https the address proves the server, so a cookie session has no key.
    await _two_agents(db)
    app, _ = _app(monkeypatch)
    cookie = await _login(app)
    assert (await _get(app, "/dashboard/api/overview", headers=[("cookie", cookie)]))[0] == 200
    assert (await _get(app, "/dashboard/api/key", headers=[("cookie", cookie)]))[0] == 404
    assert (await _get(app, "/dashboard/api/proof", query=b"n=abc", headers=[("cookie", cookie)]))[0] == 404
    # On a plain-http address the page holds its session, and proves its server.
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "http://127.0.0.1:8402")
    app, _ = _app(monkeypatch)
    code = remote.issue_link()
    token = json.loads((await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)], method="POST"))[2])["token"]
    auth = [("authorization", f"Bearer {token}")]
    assert (await _get(app, "/dashboard/api/key"))[0] == 401
    given = json.loads((await _get(app, "/dashboard/api/key", headers=auth))[2])
    status, _, body = await _get(app, "/dashboard/api/proof", query=f"k={given['kid']}&n=a-nonce".encode())
    assert status == 200 and json.loads(body)["proof"] == page_proof(given["key"], "a-nonce")


@pytest.mark.asyncio
async def test_each_client_has_a_page_key_of_its_own(db, monkeypatch):
    # Clients of one server share its address: one that took the port after a
    # restart must not answer another's open tab with proofs, nor open the tabs it
    # sealed, so each client's pages prove the server with a key of their own.
    await _two_agents(db)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "http://127.0.0.1:8402")
    app, _ = _app(monkeypatch)
    _clients(v={"a": acl.PERM_READ}, w={"b": acl.PERM_READ})

    async def given(owner):
        code = remote.issue_link(owner)
        token = json.loads((await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)], method="POST"))[2])["token"]
        return json.loads((await _get(app, "/dashboard/api/key", headers=[("authorization", f"Bearer {token}")]))[2])

    v1, v2, w = await given("v"), await given("v"), await given("w")
    # A client's pages get the same key again, so a reload opens what they sealed.
    assert v1 == v2
    assert v1["kid"] != w["kid"] and v1["key"] != w["key"]
    # And the server proves each key under its own id only.
    status, _, body = await _get(app, "/dashboard/api/proof", query=f"k={w['kid']}&n=a-nonce".encode())
    assert json.loads(body)["proof"] == page_proof(w["key"], "a-nonce") != page_proof(v1["key"], "a-nonce")


@pytest.mark.asyncio
async def test_a_header_token_is_renewed_in_a_header_once_half_has_passed(db, monkeypatch):
    await _two_agents(db)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "http://127.0.0.1:8402")
    app, _ = _app(monkeypatch)
    code = remote.issue_link()
    token = json.loads((await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)], method="POST"))[2])["token"]
    fresh = await _get(app, "/dashboard/api/overview", headers=[("authorization", f"Bearer {token}")])
    assert remote.RENEWED_HEADER not in fresh[1]
    later = time.time() + remote.HEADER_SESSION_SECONDS * 0.6
    monkeypatch.setattr(remote.time, "time", lambda: later)
    status, headers, _ = await _get(app, "/dashboard/api/overview", headers=[("authorization", f"Bearer {token}")])
    assert status == 200 and headers[remote.RENEWED_HEADER] != token
    monkeypatch.setattr(remote.time, "time", lambda: later + remote.HEADER_SESSION_SECONDS)
    assert (await _get(app, "/dashboard/api/overview", headers=[("authorization", f"Bearer {token}")]))[0] == 401


@pytest.mark.asyncio
async def test_a_plain_http_address_in_upper_case_still_gets_a_token_not_a_cookie(db, monkeypatch):
    # bug-994: a browser reads the scheme in any case, and so does the server.
    await _two_agents(db)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "HTTP://127.0.0.1:8402")
    app, _ = _app(monkeypatch)
    code = remote.issue_link()
    status, headers, body = await _get(app, "/dashboard/api/session", headers=[("x-dashboard-code", code)], method="POST")
    assert status == 200 and "set-cookie" not in headers and json.loads(body)["token"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("public", "origin"),
    [
        ("https://memory.example.com/cp", "https://memory.example.com"),
        ("https://memory.example.com:443", "https://memory.example.com"),
        ("https://Memory.Example.com:8443/", "https://memory.example.com:8443"),
    ],
    ids=["path", "default-port", "case-and-port"],
)
async def test_the_page_at_the_public_address_opens_a_session_behind_a_proxy(db, monkeypatch, public, origin):
    # A proxy may hand the server another Host. The page's origin is still the
    # public address's, without its path or the scheme's own port.
    await _two_agents(db)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", public)
    app, _ = _app(monkeypatch)
    page = [("origin", origin), ("sec-fetch-site", "same-origin"), ("host", "internal:8402")]
    status, headers, _ = await _get(
        app, "/dashboard/api/session", headers=[("x-dashboard-code", remote.issue_link()), *page], method="POST"
    )
    assert status == 204 and headers["set-cookie"]
    # A page on another site is still refused.
    other = [("origin", "https://other.example.com"), ("host", "internal:8402")]
    status, *_ = await _get(
        app, "/dashboard/api/session", headers=[("x-dashboard-code", remote.issue_link()), *other], method="POST"
    )
    assert status == 403


def test_a_remote_session_has_one_spelling(db):
    # The expiry is signed as a number, so int() would take a sign, spaces, "_" or
    # leading zeros as the same session; only the spelling the server wrote opens.
    value = remote.redeem(remote.issue_link(), database.DB_PATH)
    assert remote.session(value, database.DB_PATH) is not None
    version, owner, until, mac = value.split(".")
    for spelled in (f"+{until}", f" {until}", f"{until} ", f"{until[:3]}_{until[3:]}", f"0{until}", "9" * 5000):
        assert remote.session(".".join((version, owner, spelled, mac)), database.DB_PATH) is None, spelled[:20]
    # The owner too: the decoder would drop padding and characters outside its alphabet.
    for spelled in (f"{owner}=", f"{owner}==", f"{owner}!", f"{owner}~", f" {owner}"):
        assert remote.session(".".join((version, spelled, until, mac)), database.DB_PATH) is None, spelled
