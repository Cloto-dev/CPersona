"""The tools `tools/list` shows, and the gateways that reach the ones it leaves out.

By default the list carries the tools a session uses and three gateways;
`CPERSONA_TOOL_SURFACE=full` shows every tool by its own name. Every other tool is
an operation of one gateway under the name it has as a tool, checked against its
own schema and run by its own guarded handler.

The list tests run over the SDK's in-memory transport, so each assertion there is
about what a client receives.
"""

import json
import os
from types import SimpleNamespace

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from datetime import datetime, timedelta, timezone

from starlette.datastructures import Headers

from cpersona import acl, config, fileperms, memory_handlers, server, service, tool_surface

CORE = {"store", "reconstruct", "get_contents", "archive_episode", "update_memory", "delete_memory"}
GATEWAYS = {"read_ops", "write_ops", "destructive_ops"}

AGENT = "agent.tool-surface"


def _body(result):
    assert result.content, "a tool call must answer with content"
    return json.loads(result.content[0].text)


def _registered() -> set[str]:
    return {tool.name for tool in server.registry._tools}


async def _listed(session) -> list[str]:
    return [tool.name for tool in (await session.list_tools()).tools]


@pytest.fixture(autouse=True)
def _the_default_list(monkeypatch):
    """Each test starts on the default list; the suite as a whole runs on the full one."""
    monkeypatch.setattr(config, "TOOL_SURFACE", "default")


@pytest.mark.asyncio
async def test_the_default_list_is_the_shown_tools_and_nothing_else():
    async with create_connected_server_and_client_session(server.registry.server) as session:
        listed = await _listed(session)
    assert len(listed) == len(set(listed))
    assert set(listed) == CORE | GATEWAYS


@pytest.mark.asyncio
async def test_the_full_surface_lists_every_registered_tool(monkeypatch):
    monkeypatch.setattr(config, "TOOL_SURFACE", "full")
    async with create_connected_server_and_client_session(server.registry.server) as session:
        listed = await _listed(session)
    # Every tool by its own name, and no gateway to say each of them a second time.
    assert sorted(listed) == sorted(_registered() - GATEWAYS)
    assert CORE < set(listed) and "check_health" in listed


@pytest.mark.asyncio
async def test_a_tool_the_list_leaves_out_answers_a_call_by_its_own_name():
    async with create_connected_server_and_client_session(server.registry.server) as session:
        assert "lock_memory" not in await _listed(session)
        stored = _body(await session.call_tool("store", {"agent_id": AGENT, "content": "kept as written"}))
        locked = _body(await session.call_tool("lock_memory", {"agent_id": AGENT, "memory_id": stored["id"]}))
        edit = _body(
            await session.call_tool(
                "update_memory", {"agent_id": AGENT, "memory_id": stored["id"], "content": "rewritten"}
            )
        )
    assert locked["ok"] is True, locked
    # The lock took: the edit the locked memory refuses is the evidence, not the lock's own answer.
    assert edit["ok"] is False, edit


@pytest.mark.asyncio
async def test_a_call_to_a_tool_the_list_leaves_out_is_checked_against_its_schema():
    # From an empty cache, as a process that has answered no `tools/list` yet: the
    # call itself has to bring in the definition it is checked against.
    server.registry.server._tool_cache.clear()
    async with create_connected_server_and_client_session(server.registry.server) as session:
        refused = await session.call_tool("lock_memory", {"agent_id": AGENT, "memory_id": "not a number"})
    assert refused.isError is True
    assert refused.content[0].text.startswith("Input validation error"), refused.content[0].text


@pytest.mark.asyncio
async def test_the_list_is_the_same_after_a_tool_outside_it_has_been_called():
    async with create_connected_server_and_client_session(server.registry.server) as session:
        before = (await session.list_tools()).model_dump()
        await session.call_tool("get_queue_status", {})
        await session.call_tool("lock_memory", {"agent_id": AGENT, "memory_id": 1})
        after = (await session.list_tools()).model_dump()
    assert after == before


# ---------------------------------------------------------------------------
# The gateways
# ---------------------------------------------------------------------------


def _tool(name: str):
    return next(tool for tool in server.registry._tools if tool.name == name)


def _kind(tool) -> str:
    if tool.annotations.readOnlyHint:
        return "read_ops"
    return "destructive_ops" if tool.annotations.destructiveHint else "write_ops"


class _Spy:
    """Stands in for one tool's handler and keeps the arguments each call arrived with."""

    def __init__(self, monkeypatch, tool: str):
        self.calls: list[dict] = []
        monkeypatch.setitem(server.registry._handlers, tool, self)

    async def __call__(self, arguments: dict) -> dict:
        self.calls.append(arguments)
        return {"ok": True, "ran": True}


async def _through(gateway: str, op, args=None) -> dict:
    arguments = {"op": op} if args is None else {"op": op, "args": args}
    return await server.registry._handlers[gateway](arguments)


def test_each_gateway_tells_a_host_what_its_operations_can_do():
    read, write, destructive = (_tool(name).annotations for name in ("read_ops", "write_ops", "destructive_ops"))
    assert read.readOnlyHint is True
    assert (write.readOnlyHint, write.destructiveHint) == (False, False)
    assert (destructive.readOnlyHint, destructive.destructiveHint) == (False, True)


def test_every_tool_outside_the_default_list_is_an_operation_under_its_own_name():
    outside = _registered() - CORE - GATEWAYS
    assert outside, "nothing is left out of the default list, so there is nothing to reach"
    assert outside <= set(server._OPERATIONS)
    for name in outside:
        assert server._OPERATIONS[name].tool == name


def test_an_operation_sits_in_the_gateway_its_tool_is_annotated_for():
    split = set(server._ESCALATIONS)
    assert split == {"check_health", "deep_check", "check_update"}
    for name, operation in server._OPERATIONS.items():
        if operation.tool in split:
            continue
        assert operation.gateway == _kind(_tool(operation.tool)), name


@pytest.mark.parametrize(
    "tool, argument, repair",
    [("check_health", "fix", "repair_health"), ("deep_check", "fix", "repair_deep_check"), ("check_update", "apply", "apply_update")],
)
def test_a_tool_one_argument_makes_destructive_is_two_operations(tool, argument, repair):
    reading, repairing = server._OPERATIONS[tool], server._OPERATIONS[repair]
    assert (reading.gateway, repairing.gateway) == ("read_ops", "destructive_ops")
    assert reading.tool == repairing.tool == tool
    # Neither form offers the argument: one never sends it, the other always does.
    assert argument in _tool(tool).inputSchema["properties"]
    assert argument not in reading.schema["properties"] and argument not in repairing.schema["properties"]
    assert (reading.sets, repairing.sets) == ((), (argument, True))
    # The split follows the permission the call needs: reading without the argument,
    # writing with it. A tool whose bare call writes has no business in read_ops.
    scope = {"agent_id": "alpha"}
    bare = {required for _, required in acl.ACL_CLASSIFICATION[tool](scope)}
    escalated = {required for _, required in acl.ACL_CLASSIFICATION[tool]({**scope, argument: True})}
    assert bare == {acl.PERM_READ}
    assert acl.PERM_WRITE in escalated


def test_no_operation_of_the_reading_gateway_needs_more_than_read():
    """The gateway is annotated read-only, so a host may run it without asking."""
    scope = {"agent_id": "x", "source_agent_id": "x", "target_agent_id": "y", "input_path": "p"}
    reading = [operation for operation in server._OPERATIONS.values() if operation.gateway == "read_ops"]
    assert {"recall", "list_memories", "check_health"} <= {operation.name for operation in reading}
    for operation in reading:
        required = {level for _, level in acl.ACL_CLASSIFICATION[operation.tool](scope)}
        assert required == {acl.PERM_READ}, operation.name


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, "true", 1])
async def test_the_reading_form_refuses_the_argument_that_repairs(monkeypatch, value):
    spy = _Spy(monkeypatch, "check_health")
    refused = await _through("read_ops", "check_health", {"agent_id": "alpha", "fix": value})
    assert refused["ok"] is False
    assert (refused["use"], refused["op"]) == ("destructive_ops", "repair_health")
    assert spy.calls == []


@pytest.mark.asyncio
async def test_the_reading_form_never_sends_the_argument_and_the_repairing_form_always_does(monkeypatch):
    spy = _Spy(monkeypatch, "check_health")
    await _through("read_ops", "check_health", {"agent_id": "alpha", "fix": False})
    await _through("read_ops", "check_health", {"agent_id": "alpha"})
    await _through("destructive_ops", "repair_health", {"agent_id": "alpha"})
    await _through("destructive_ops", "repair_health", {"agent_id": "alpha", "fix": False})
    assert spy.calls == [
        {"agent_id": "alpha"},
        {"agent_id": "alpha"},
        {"agent_id": "alpha", "fix": True},
        {"agent_id": "alpha", "fix": True},
    ]


@pytest.mark.asyncio
async def test_an_operation_is_run_only_by_its_own_gateway(monkeypatch):
    spy = _Spy(monkeypatch, "delete_agent_data")
    for gateway in ("read_ops", "write_ops"):
        refused = await _through(gateway, "delete_agent_data", {"agent_id": "alpha"})
        assert refused["ok"] is False and refused["use"] == "destructive_ops", refused
        assert "delete_agent_data" not in refused["operations"]
    assert spy.calls == []
    ran = await _through("destructive_ops", "delete_agent_data", {"agent_id": "alpha"})
    assert ran == {"ok": True, "ran": True}
    assert spy.calls == [{"agent_id": "alpha"}]


@pytest.mark.asyncio
async def test_a_core_tool_is_not_an_operation_of_any_gateway(monkeypatch):
    spy = _Spy(monkeypatch, "delete_memory")
    for gateway in GATEWAYS:
        refused = await _through(gateway, "delete_memory", {"agent_id": "alpha", "memory_id": 1})
        assert refused["ok"] is False and "use" not in refused, refused
    assert spy.calls == []


@pytest.mark.asyncio
async def test_an_unknown_operation_is_answered_with_the_ones_the_gateway_has():
    refused = await _through("write_ops", "no_such_operation")
    assert refused["ok"] is False
    assert refused["operations"] == sorted(
        name for name, operation in server._OPERATIONS.items() if operation.gateway == "write_ops"
    )
    assert "lock_memory" in refused["operations"] and "recall" not in refused["operations"]


@pytest.mark.asyncio
async def test_arguments_the_operation_rejects_are_answered_with_its_schema_and_nothing_runs(monkeypatch):
    spy = _Spy(monkeypatch, "lock_memory")
    for args in ({"agent_id": "alpha", "memory_id": "not a number"}, {"agent_id": "alpha"}):
        refused = await _through("write_ops", "lock_memory", args)
        assert refused["ok"] is False, refused
        assert refused["arguments"] == _tool("lock_memory").inputSchema
    assert spy.calls == []


@pytest.mark.asyncio
async def test_args_that_are_not_an_object_never_reach_an_operation(monkeypatch):
    # resume_persistence takes no required argument, so nothing but the refusal of
    # the malformed `args` itself stands between this call and running it.
    spy = _Spy(monkeypatch, "resume_persistence")
    async with create_connected_server_and_client_session(server.registry.server) as session:
        refused = await session.call_tool("write_ops", {"op": "resume_persistence", "args": "session_key=x"})
        missing = await session.call_tool("write_ops", {"args": {}})
    assert refused.isError is True and refused.content[0].text.startswith("Input validation error")
    assert missing.isError is True and missing.content[0].text.startswith("Input validation error")
    assert spy.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gateway, op, tool, args",
    [
        # What an agent sent when it meant to read the repair's description: the repair ran.
        ("destructive_ops", "repair_health", "check_health", {"op": "describe", "agent_id": "alpha"}),
        ("destructive_ops", "delete_agent_data", "delete_agent_data", {"agent_id": "alpha", "confirm": True}),
        ("write_ops", "lock_memory", "lock_memory", {"agent_id": "alpha", "memory_id": 1, "describe": True}),
    ],
)
async def test_a_gateway_that_can_change_something_runs_nothing_it_was_not_exactly_asked_for(monkeypatch, gateway, op, tool, args):
    spy = _Spy(monkeypatch, tool)
    refused = await _through(gateway, op, args)
    assert refused["ok"] is False and "nothing was run" in refused["error"], refused
    # The refusal is the description the caller may have been after.
    assert refused["op"] == op and refused["description"] == _tool(tool).description
    assert spy.calls == []
    known = {key: value for key, value in args.items() if key in _tool(tool).inputSchema["properties"] and key != "fix"}
    assert (await _through(gateway, op, known)) == {"ok": True, "ran": True}
    assert len(spy.calls) == 1


@pytest.mark.asyncio
async def test_the_reading_gateway_takes_an_argument_it_does_not_know_as_the_tool_does(monkeypatch):
    spy = _Spy(monkeypatch, "list_memories")
    assert await _through("read_ops", "list_memories", {"agent_id": "alpha", "session_key": "s"}) == {"ok": True, "ran": True}
    assert spy.calls == [{"agent_id": "alpha", "session_key": "s"}]


@pytest.mark.asyncio
async def test_the_gateways_are_loaded_with_the_session_where_a_client_defers_definitions():
    async with create_connected_server_and_client_session(server.registry.server) as session:
        listed = {tool.name: tool for tool in (await session.list_tools()).tools}
    loaded = {name for name, tool in listed.items() if (tool.meta or {}).get("anthropic/alwaysLoad") is True}
    assert loaded == GATEWAYS | {"reconstruct", "store", "archive_episode"}


@pytest.mark.asyncio
async def test_describe_returns_an_operation_of_any_gateway_and_runs_nothing(monkeypatch):
    spy = _Spy(monkeypatch, "merge_memories")
    described = await _through("read_ops", "describe", {"op": "merge_memories"})
    assert described["ok"] is True
    assert described["gateway"] == "destructive_ops"
    assert described["description"] == _tool("merge_memories").description
    assert described["arguments"] == _tool("merge_memories").inputSchema
    assert spy.calls == []
    repair = await _through("read_ops", "describe", {"op": "repair_health"})
    assert repair["gateway"] == "destructive_ops" and repair["sets"] == {"fix": True}
    assert "fix" not in repair["arguments"]["properties"]
    unknown = await _through("read_ops", "describe", {"op": "no_such_operation"})
    assert unknown["ok"] is False and "merge_memories" in unknown["operations"]


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway", ["write_ops", "destructive_ops"])
async def test_only_the_reading_gateway_describes(gateway):
    refused = await _through(gateway, "describe", {"op": "merge_memories"})
    assert refused["ok"] is False
    assert "description" not in refused


def test_each_description_lists_its_own_operations_and_no_other_gateways():
    for gateway in GATEWAYS:
        description = _tool(gateway).description
        for name, operation in server._OPERATIONS.items():
            assert (f"- {name}(" in description) == (operation.gateway == gateway), (gateway, name)
    assert "- describe(op)" in _tool("read_ops").description
    assert "- describe(" not in _tool("write_ops").description + _tool("destructive_ops").description
    # An argument a form refuses or always sends is not among the ones it shows.
    assert "- check_health([agent_id, checks, session_key])" in _tool("read_ops").description
    assert "- repair_health([agent_id, checks, session_key])" in _tool("destructive_ops").description
    # A required argument that is not text carries its type: `args` has no schema of
    # its own to hold a caller to it.
    assert "- lock_memory(memory_id: int, [agent_id, session_key])" in _tool("write_ops").description
    assert "- delete_episode(episode_id: int, [agent_id, session_key])" in _tool("destructive_ops").description
    assert "- traverse(agent_id, entity, [" in _tool("read_ops").description
    # The key that scopes a pause is shown where it decides whose writes stop.
    assert "- pause_persistence([ttl_seconds, session_key])" in _tool("write_ops").description


@pytest.mark.asyncio
async def test_an_operation_through_its_gateway_does_what_the_tool_does():
    async with create_connected_server_and_client_session(server.registry.server) as session:
        stored = _body(await session.call_tool("store", {"agent_id": AGENT, "content": "reached through a gateway"}))
        locked = _body(
            await session.call_tool(
                "write_ops", {"op": "lock_memory", "args": {"agent_id": AGENT, "memory_id": stored["id"]}}
            )
        )
        edit = _body(
            await session.call_tool(
                "update_memory", {"agent_id": AGENT, "memory_id": stored["id"], "content": "rewritten"}
            )
        )
        listed = _body(await session.call_tool("read_ops", {"op": "list_memories", "args": {"agent_id": AGENT}}))
    assert locked["ok"] is True, locked
    assert edit["ok"] is False, edit
    assert "reached through a gateway" in json.dumps(listed)


def _reader_of_beta(tmp_path):
    path = tmp_path / "acl.json"
    path.write_text(json.dumps({"clients": [{"client_id": "reader", "token": "token-r", "grants": {"beta": "read"}}]}))
    acl.activate(acl.load_config(str(path)))
    return acl.set_principal(acl.Principal("reader"))


@pytest.mark.asyncio
async def test_a_gateway_grants_nothing_the_operation_would_refuse(tmp_path):
    token = _reader_of_beta(tmp_path)
    try:
        own = await _through("read_ops", "list_memories", {"agent_id": "beta"})
        other = await _through("read_ops", "list_memories", {"agent_id": "alpha"})
        write = await _through("write_ops", "update_profile", {"agent_id": "beta", "profile": "rewritten"})
        described = await _through("read_ops", "describe", {"op": "delete_agent_data"})
    finally:
        acl.reset_principal(token)
        acl.activate(None)
    assert own.get("error") != "permission_denied", own
    # The refusal is the operation's own: it names the tool that was not allowed.
    assert (other["error"], other["tool"], other["agent_id"]) == ("permission_denied", "list_memories", "alpha")
    assert (write["error"], write["tool"], write["required"]) == ("permission_denied", "update_profile", "read-write")
    # What an operation is, is what the tool list shows anyone.
    assert described["ok"] is True


# ---------------------------------------------------------------------------
# Which list, when nobody has said
# ---------------------------------------------------------------------------


@pytest.fixture
def unset(monkeypatch, tmp_path):
    """Nobody chose, and the store is a path of this test's own; returns that path."""
    monkeypatch.setattr(config, "TOOL_SURFACE", "")
    path = tmp_path / "store.db"
    monkeypatch.setattr(config, "DB_PATH", str(path))
    tool_surface._reset()
    return path


def _in_use(path) -> None:
    path.write_bytes(b"SQLite format 3 and what a store in use holds")


def test_a_store_that_is_not_there_yet_gets_the_default_list_and_one_in_use_keeps_the_full_one(unset):
    assert (tool_surface.store_kind(), tool_surface.surface()) == ("new", "default")
    # Nothing is decided for a store that does not exist: its creation decides.
    assert not os.path.exists(tool_surface.record_path())
    _in_use(unset)
    assert (tool_surface.store_kind(), tool_surface.surface()) == ("existing", "full")


def test_a_store_created_here_stays_new_once_it_fills_up(unset):
    tool_surface.store_was_created()
    _in_use(unset)
    tool_surface._reset()  # another process, reading what the first one wrote
    assert (tool_surface.store_kind(), tool_surface.surface()) == ("new", "default")
    assert json.loads(open(tool_surface.record_path()).read()) == {"store": "new"}


def test_creating_a_store_does_not_overwrite_what_was_decided_for_it(unset):
    _in_use(unset)
    assert tool_surface.store_kind() == "existing"
    tool_surface.store_was_created()
    tool_surface._reset()
    assert tool_surface.store_kind() == "existing"


def test_a_record_that_cannot_be_read_is_decided_again_from_the_store(unset):
    _in_use(unset)
    with open(tool_surface.record_path(), "w") as handle:
        handle.write('{"store": "neither"}')
    assert tool_surface.store_kind() == "existing"


def test_the_record_is_one_of_the_files_the_server_owns_and_is_private(unset):
    _in_use(unset)
    tool_surface.store_kind()
    assert tool_surface.record_path() == str(unset) + ".tool-surface.json"
    assert tool_surface.record_path() in {owned.path for owned in fileperms.owned_paths()}
    if fileperms.mode_bits_are_enforced():
        assert os.stat(tool_surface.record_path()).st_mode & 0o077 == 0


@pytest.mark.asyncio
async def test_opening_a_store_for_the_first_time_records_it_as_new(unset, monkeypatch):
    from cpersona import database

    monkeypatch.setattr(database, "DB_PATH", str(unset))
    monkeypatch.setattr(database, "_db", None)
    try:
        await database.get_db()
        assert os.path.getsize(unset) > 0
        tool_surface._reset()
        assert tool_surface.store_kind() == "new"
    finally:
        await database.close_db()


@pytest.mark.asyncio
async def test_opening_a_store_that_was_already_there_does_not_call_it_new(unset, monkeypatch):
    import sqlite3

    from cpersona import database

    with sqlite3.connect(unset) as earlier:
        earlier.execute("CREATE TABLE left_by_an_earlier_version (id INTEGER)")
    monkeypatch.setattr(database, "DB_PATH", str(unset))
    monkeypatch.setattr(database, "_db", None)
    try:
        await database.get_db()
        tool_surface._reset()
        assert tool_surface.store_kind() == "existing"
    finally:
        await database.close_db()


@pytest.mark.asyncio
async def test_the_list_follows_the_store_when_nobody_chose(unset):
    async with create_connected_server_and_client_session(server.registry.server) as session:
        new = set(await _listed(session))
        _in_use(unset)
        tool_surface._reset()
        in_use = set(await _listed(session))
    assert new == CORE | GATEWAYS
    assert in_use == _registered() - GATEWAYS


@pytest.mark.parametrize(
    "connection, server_setting, in_use, shown",
    [
        ("full", "default", False, "full"),  # the connection's choice comes first
        ("default", "full", True, "default"),
        ("", "full", False, "full"),  # then the server's
        ("", "default", True, "default"),
        ("", "", False, "default"),  # then the store
        ("", "", True, "full"),
        ("everything", "", True, "full"),  # a value that is not a choice is no choice
    ],
)
def test_a_connection_chooses_before_the_server_and_the_server_before_the_store(
    unset, monkeypatch, connection, server_setting, in_use, shown
):
    monkeypatch.setattr(config, "TOOL_SURFACE", server_setting)
    monkeypatch.setattr(tool_surface, "_connection_choice", lambda: connection)
    if in_use:
        _in_use(unset)
    assert tool_surface.surface() == shown


def test_the_server_reads_the_choice_from_the_header_of_the_request_it_is_answering():
    from mcp.server.lowlevel.server import request_ctx

    assert server._tool_surface_of_the_request() == ""  # no request
    token = request_ctx.set(SimpleNamespace(request=SimpleNamespace(headers=Headers({"x-cpersona-tool-surface": "Full"}))))
    try:
        assert server._tool_surface_of_the_request() == "full"
        assert tool_surface.chosen() == "full"
    finally:
        request_ctx.reset(token)
    token = request_ctx.set(SimpleNamespace(request=None))  # a transport with no HTTP request
    try:
        assert server._tool_surface_of_the_request() == ""
    finally:
        request_ctx.reset(token)


def test_a_relay_sends_its_clients_choice_and_keeps_it_out_of_the_stores_settings():
    assert service.tool_surface_headers({"CPERSONA_TOOL_SURFACE": " Full "}) == {"X-CPersona-Tool-Surface": "full"}
    assert service.tool_surface_headers({"CPERSONA_TOOL_SURFACE": "everything"}) == {}
    assert service.tool_surface_headers({}) == {}
    assert tool_surface.HEADER == "X-CPersona-Tool-Surface"
    # Two clients of one store may differ in it, so it is not compared between them.
    settings = service.store_settings({"CPERSONA_TOOL_SURFACE": "full", "CPERSONA_DB_PATH": "/tmp/x.db", "CPERSONA_RECALL_MODE": "rrf"})
    assert "CPERSONA_TOOL_SURFACE" not in settings and "CPERSONA_RECALL_MODE" in settings
    assert set(config.TOOL_SURFACES) == set(service.TOOL_SURFACES)


def test_a_relay_sends_the_choice_to_the_local_service_and_to_a_remote_server(monkeypatch):
    from cpersona import proxy_stdio

    relayed = {}

    async def relay(target, connection, interval):
        relayed.update(target=target)

    monkeypatch.setattr(service, "ensure", lambda **_: service.Service("k", "http://127.0.0.1:2/mcp/", "t", 4242, False, idle_minutes=4))
    monkeypatch.setattr(service, "_relay", relay)
    monkeypatch.setenv("CPERSONA_TOOL_SURFACE", "default")
    service.run_relay()
    assert relayed["target"].headers["X-CPersona-Tool-Surface"] == "default"
    assert proxy_stdio._default_target().headers == {"X-CPersona-Tool-Surface": "default"}
    monkeypatch.delenv("CPERSONA_TOOL_SURFACE")
    assert proxy_stdio._default_target().headers == {}


def test_a_service_is_not_started_with_one_clients_choice(monkeypatch):
    started = {}

    def spawn(env, log):
        started.update(env)
        raise OSError("stop here")

    monkeypatch.setattr(service, "_spawn", spawn)
    with pytest.raises(service.ServiceError):
        service._start("key", "/tmp/store.db", {}, {"CPERSONA_TOOL_SURFACE": "full", "CPERSONA_RECALL_MODE": "rrf"}, None)
    assert started["CPERSONA_RECALL_MODE"] == "rrf"
    assert "CPERSONA_TOOL_SURFACE" not in started


# ---------------------------------------------------------------------------
# The notice a store on the full list by default is given
# ---------------------------------------------------------------------------

_NOON = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def test_a_store_on_the_full_list_by_default_is_told_once_a_day(unset):
    _in_use(unset)
    first = tool_surface.notice(_NOON)
    assert first["kind"] == "tool_surface" and first["surface"] == "full"
    assert "CPERSONA_TOOL_SURFACE=default" in first["message"] and "CPERSONA_TOOL_SURFACE=full" in first["message"]
    # What was measured is the size of the definitions, and that is all the message claims.
    assert "tool definitions are about a third the size" in first["message"]
    assert "tokens in each session" not in first["message"]
    assert first["choices"] == {"default": "CPERSONA_TOOL_SURFACE=default", "full": "CPERSONA_TOOL_SURFACE=full"}
    assert tool_surface.notice(_NOON + timedelta(hours=23, minutes=59)) is None
    tool_surface._reset()  # the day is the store's, not the process's
    assert tool_surface.notice(_NOON + timedelta(hours=23, minutes=59)) is None
    again = tool_surface.notice(_NOON + timedelta(hours=24))
    assert again is not None and again["kind"] == "tool_surface"
    assert tool_surface.notice(_NOON + timedelta(hours=25)) is None
    # Being told changes nothing about which store this is.
    assert tool_surface.store_kind() == "existing"


def test_a_clock_set_back_does_not_silence_the_notice_for_good(unset):
    _in_use(unset)
    assert tool_surface.notice(_NOON) is not None
    assert tool_surface.notice(_NOON - timedelta(days=30)) is not None


@pytest.mark.parametrize("server_setting, connection", [("full", ""), ("default", ""), ("", "full"), ("", "default")])
def test_nothing_is_said_where_somebody_chose(unset, monkeypatch, server_setting, connection):
    _in_use(unset)
    monkeypatch.setattr(config, "TOOL_SURFACE", server_setting)
    monkeypatch.setattr(tool_surface, "_connection_choice", lambda: connection)
    assert tool_surface.notice(_NOON) is None
    # And the day was not spent on a connection that was told nothing.
    monkeypatch.setattr(config, "TOOL_SURFACE", "")
    monkeypatch.setattr(tool_surface, "_connection_choice", lambda: "")
    assert tool_surface.notice(_NOON) is not None


def test_nothing_is_said_about_a_new_store(unset):
    tool_surface.store_was_created()
    _in_use(unset)
    assert tool_surface.notice(_NOON) is None


@pytest.mark.asyncio
async def test_a_recall_carries_the_notice_and_reconstruct_forwards_it(unset):
    _in_use(unset)
    recalled = await memory_handlers.do_recall(AGENT, "anything at all", 5)
    assert recalled["suggestion"]["kind"] == "tool_surface"
    assert "suggestion" not in await memory_handlers.do_recall(AGENT, "anything at all", 5)
    with open(tool_surface.record_path(), "w") as handle:
        json.dump({"store": "existing"}, handle)  # the next day
    tool_surface._reset()
    rebuilt = await server.registry._handlers["reconstruct"]({"agent_id": AGENT, "query": "anything at all"})
    assert rebuilt["suggestion"]["kind"] == "tool_surface"


@pytest.mark.asyncio
async def test_another_suggestion_goes_first_and_the_notice_keeps_its_turn(unset, monkeypatch):
    _in_use(unset)

    async def other(**_):
        return {"kind": "coarse_index", "message": "another thing only the user can decide"}

    monkeypatch.setattr(memory_handlers.coarse_notice, "scope_notice", other)
    recalled = await memory_handlers.do_recall(AGENT, "anything at all", 5)
    assert recalled["suggestion"]["kind"] == "coarse_index"
    monkeypatch.undo()
    monkeypatch.setattr(config, "TOOL_SURFACE", "")
    monkeypatch.setattr(config, "DB_PATH", str(unset))
    assert tool_surface.notice(_NOON) is not None


def test_the_default_lists_definitions_are_about_a_third_of_the_full_lists():
    """The notice says so to the user; a definition that grew must not leave it saying it."""
    size = lambda names: sum(len(json.dumps(_tool(name).model_dump(exclude_none=True))) for name in names)  # noqa: E731
    ratio = size(CORE | GATEWAYS) / size(_registered() - GATEWAYS)
    assert 0.25 <= ratio <= 0.42, ratio


# ---------------------------------------------------------------------------
# What the shown tools say has to be readable from the list that shows them.
# ---------------------------------------------------------------------------


def _texts(node, path=""):
    """Every description in a tool's definition, with where it sits."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "description" and isinstance(value, str):
                yield path or "description", value
            else:
                yield from _texts(value, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for value in node:
            yield from _texts(value, path)


def _defers_to(text: str, tool: str) -> bool:
    """Whether a text leaves its own meaning to another tool's definition."""
    import re

    name = rf"`?{re.escape(tool)}`?"
    return bool(
        re.search(rf"[Ss]ame semantics as (in )?{name}(?![\w`])", text)
        or re.search(rf"\b[Ss]ee {name}(?![\w`])", text)
        or re.search(rf"\b{re.escape(tool)}'s\b", text)
    )


def test_the_check_for_a_deferral_reads_the_forms_these_texts_have_used():
    assert _defers_to("Per-user source filter -- same semantics as in `recall`.", "recall")
    assert _defers_to("the same object recall takes (see recall's time_cue)", "recall")
    assert _defers_to("Same semantics as list_memories.", "list_memories")
    assert not _defers_to("as reconstruct and recall return them", "recall")
    assert not _defers_to("same semantics as in `recall_with_context`", "recall")


def test_nothing_a_shown_tool_says_is_left_to_a_tool_the_list_does_not_show():
    """A reader of the default list cannot open the definition of a tool it leaves out."""
    hidden = _registered() - CORE - GATEWAYS
    left = [
        (shown, where, tool)
        for shown in sorted(CORE | GATEWAYS)
        for where, text in _texts(_tool(shown).model_dump(exclude_none=True))
        for tool in sorted(hidden)
        if _defers_to(text, tool)
    ]
    assert left == []


def test_reconstruct_says_what_a_time_cue_is_made_of_and_when_to_leave_it_out():
    """recall types the cue and reconstruct, which the default list shows, describes it in words."""
    typed = _tool("recall").inputSchema["properties"]["time_cue"]
    said = _tool("reconstruct").inputSchema["properties"]["time_cue"]["description"]
    for key in typed["properties"]:
        assert key in said, key
    for confidence in typed["properties"]["confidence"]["enum"]:
        assert f"'{confidence}'" in said, confidence
    relative, far = typed["properties"]["ago"]["oneOf"]
    for unit in relative["properties"]["unit"]["enum"]:
        assert f"'{unit}'" in said, unit
    assert f"'{far['enum'][0]}'" in said
    for rule in ("only if the request itself says when", "Leave it out when the request is about today", "never fill it with today's date"):
        assert rule in said, rule
    # Measured: told where the server's 24-hour line is, agents asked about today moved
    # the period's start a day back so that it would be used.
    assert "24 hours" not in said
