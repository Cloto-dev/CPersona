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
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from datetime import datetime, timedelta, timezone

from starlette.datastructures import Headers

from cpersona import acl, checks, config, memory_handlers, recall_log, server, service, tool_surface
from cpersona._vendored_mcp_common import fileperms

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
    assert tool_surface.record_path() in {owned.path for owned in checks.owned_paths()}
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
    monkeypatch.setattr(proxy_stdio, "REMOTE_URL", "https://memory.example.com/mcp")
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
    # A named connection reads its list before it recalls; what decided that list is kept with it.
    assert tool_surface.shown_to("aaaa1111aaaa1111") == (server_setting or connection)
    assert tool_surface.notice(_NOON, connection="aaaa1111aaaa1111") is None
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
    # Recorded now: run on its own, the recall creates the suite's shared store, and
    # that would record this test's path as a new one.
    assert tool_surface.store_kind() == "existing"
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
    assert tool_surface.store_kind() == "existing"  # recorded before the recall, as in the test above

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
# The list a store's owner chose for it
# ---------------------------------------------------------------------------


def _record_on_disk() -> dict:
    with open(tool_surface.record_path(), encoding="utf-8") as handle:
        return json.load(handle)


@pytest.mark.parametrize(
    "connection, server_setting, own, in_use, decided",
    [
        ("full", "", "default", False, ("full", "connection")),
        ("", "default", "full", True, ("default", "server")),
        ("", "", "default", True, ("default", "store_choice")),  # before the store's age
        ("", "", "full", False, ("full", "store_choice")),
        ("", "", None, True, ("full", "store_age")),
        ("", "", None, False, ("default", "store_age")),
    ],
)
def test_the_stores_choice_comes_after_the_server_and_before_the_stores_age(
    unset, monkeypatch, connection, server_setting, own, in_use, decided
):
    if in_use:
        _in_use(unset)
    assert tool_surface.choose(own) is True
    monkeypatch.setattr(config, "TOOL_SURFACE", server_setting)
    monkeypatch.setattr(tool_surface, "_connection_choice", lambda: connection)
    assert tool_surface.decision() == decided
    assert tool_surface.surface() == decided[0]
    assert tool_surface.described(connection) == {"surface": decided[0], "decided_by": decided[1], "store_choice": own}


def test_the_choice_is_kept_beside_the_store_with_what_was_known_of_it(unset):
    _in_use(unset)
    assert tool_surface.notice(_NOON) is not None
    assert tool_surface.choose("default") is True
    assert _record_on_disk() == {"store": "existing", "told_at": _NOON.isoformat(), "chosen": "default"}
    if fileperms.mode_bits_are_enforced():
        assert os.stat(tool_surface.record_path()).st_mode & 0o077 == 0
    tool_surface._reset()  # another process
    assert tool_surface.decision() == ("default", "store_choice")
    assert tool_surface.choose(None) is True
    assert _record_on_disk() == {"store": "existing", "told_at": _NOON.isoformat()}
    tool_surface._reset()
    assert tool_surface.decision() == ("full", "store_age")
    with pytest.raises(ValueError):
        tool_surface.choose("everything")


def test_a_choice_made_for_a_store_not_created_yet_keeps_it_new(unset):
    assert tool_surface.choose("full") is True
    assert _record_on_disk() == {"store": "new", "chosen": "full"}
    tool_surface.store_was_created()
    assert _record_on_disk() == {"store": "new", "chosen": "full"}


def test_a_choice_for_a_store_held_in_memory_stands_and_writes_no_file(unset, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    before = sorted(os.listdir(tmp_path))
    monkeypatch.setattr(config, "DB_PATH", ":memory:")
    assert tool_surface.choose("full") is True
    assert tool_surface.decision() == ("full", "store_choice")
    assert tool_surface.choose(None) is True
    assert tool_surface.decision() == ("default", "store_age")
    assert sorted(os.listdir(tmp_path)) == before


@pytest.mark.parametrize("damaged", ["everything", "Full", 1, None, ["full"], {"list": "full"}])
def test_a_choice_this_version_cannot_read_is_no_choice(unset, damaged):
    _in_use(unset)
    with open(tool_surface.record_path(), "w") as handle:
        json.dump({"store": "existing", "chosen": damaged}, handle)
    assert tool_surface.decision() == ("full", "store_age")
    assert tool_surface.described() == {"surface": "full", "decided_by": "store_age", "store_choice": None}
    assert tool_surface.notice(_NOON) is not None
    # What a later version wrote is left as it was.
    assert _record_on_disk() == {"store": "existing", "chosen": damaged, "told_at": _NOON.isoformat()}


@pytest.mark.parametrize("own", ["full", "default"])
def test_nothing_is_said_about_a_store_whose_owner_chose(unset, own):
    _in_use(unset)
    tool_surface.choose(own)
    assert tool_surface.notice(_NOON) is None
    assert "told_at" not in _record_on_disk()
    tool_surface.choose(None)
    assert tool_surface.notice(_NOON) is not None


def test_a_connection_that_has_the_default_list_is_not_told_it_has_the_full_one(unset):
    """The notice is about the list the connection was shown, not the one the record would decide now."""
    _in_use(unset)
    tool_surface.choose("default")
    # A server whose connections have no name, and a named connection of the local service.
    assert tool_surface.shown_to(None) == tool_surface.shown_to("aaaa1111aaaa1111") == "default"
    tool_surface.choose(None)
    assert tool_surface.notice(_NOON) is None
    assert tool_surface.notice(_NOON, connection="aaaa1111aaaa1111") is None
    # The store's one notice of the day was not spent on them.
    assert _record_on_disk() == {"store": "existing"}
    # Connections that come after are shown the full list and told so.
    assert tool_surface.shown_to("bbbb2222bbbb2222") == "full"
    assert tool_surface.notice(_NOON, connection="bbbb2222bbbb2222")["surface"] == "full"
    assert _record_on_disk() == {"store": "existing", "told_at": _NOON.isoformat()}


@pytest.mark.parametrize("own", ["full", "default"])
@pytest.mark.parametrize("connection", [None, "aaaa1111aaaa1111"])
def test_nothing_is_said_to_a_connection_shown_the_full_list_before_the_owner_chose(unset, own, connection):
    _in_use(unset)
    assert tool_surface.shown_to(connection) == "full"
    tool_surface.choose(own)
    assert tool_surface.notice(_NOON, connection=connection) is None
    assert "told_at" not in _record_on_disk()


@pytest.mark.parametrize("connection", [None, "aaaa1111aaaa1111"])
def test_nothing_is_said_to_a_connection_that_has_the_full_list_by_the_owners_choice(unset, connection):
    """Clearing the choice later does not make its list one that nobody chose."""
    _in_use(unset)
    tool_surface.choose("full")
    assert tool_surface.shown_to(connection) == "full"
    tool_surface.choose(None)
    assert tool_surface.notice(now=_NOON, connection=connection) is None
    # The store's one notice of the day is left for a connection the age decides for.
    assert tool_surface.notice(now=_NOON, connection="bbbb2222bbbb2222") is not None


def test_a_connection_that_has_not_asked_for_the_list_is_told_and_nothing_is_kept_for_it(unset):
    _in_use(unset)
    assert tool_surface.notice(_NOON, connection="aaaa1111aaaa1111") is not None
    assert tool_surface._shown == {}
    tool_surface.choose("default")
    assert tool_surface.shown_to("aaaa1111aaaa1111") == "default"


@pytest.mark.asyncio
async def test_a_recall_asks_for_the_notice_of_its_own_connection(unset):
    from cpersona import session

    _in_use(unset)
    tool_surface.choose("default")
    assert tool_surface.shown_to("aaaa1111aaaa1111") == "default"
    tool_surface.choose(None)
    assert tool_surface.shown_to(None) == "full"

    async def recalled_by(name):
        token = session.CONNECTION.set(name)
        try:
            return await memory_handlers.do_recall(AGENT, "anything at all", 5)
        finally:
            session.CONNECTION.reset(token)

    assert "suggestion" not in await recalled_by("aaaa1111aaaa1111")
    assert (await recalled_by(None))["suggestion"]["kind"] == "tool_surface"


def test_a_choice_another_process_wrote_is_read_by_a_running_one(unset):
    _in_use(unset)
    assert tool_surface.surface() == "full"
    with open(tool_surface.record_path(), "w") as handle:
        json.dump({"store": "existing", "chosen": "default"}, handle)
    assert tool_surface.decision() == ("default", "store_choice")
    # A record that cannot be read leaves what was known.
    with open(tool_surface.record_path(), "w") as handle:
        handle.write("{not json")
    assert tool_surface.decision() == ("default", "store_choice")


def _another_process_writes_first(monkeypatch, record: dict) -> None:
    """Have another process replace the record the moment before this one takes the lock."""
    real = fileperms.lock_file

    def wait_for_it(fd):
        with open(tool_surface.record_path(), "w") as handle:
            json.dump(record, handle)
        real(fd)

    monkeypatch.setattr(fileperms, "lock_file", wait_for_it)


def test_a_told_at_written_meanwhile_does_not_lose_the_choice(unset, monkeypatch):
    _in_use(unset)
    assert tool_surface.store_kind() == "existing"  # this process knows the store, without a choice
    _another_process_writes_first(monkeypatch, {"store": "existing", "chosen": "default"})
    tool_surface._keep({"told_at": _NOON.isoformat()})
    assert _record_on_disk() == {"store": "existing", "chosen": "default", "told_at": _NOON.isoformat()}


def test_a_choice_made_meanwhile_does_not_lose_the_told_at(unset, monkeypatch):
    _in_use(unset)
    assert tool_surface.store_kind() == "existing"
    _another_process_writes_first(monkeypatch, {"store": "existing", "told_at": _NOON.isoformat()})
    assert tool_surface.choose("full") is True
    assert _record_on_disk() == {"store": "existing", "told_at": _NOON.isoformat(), "chosen": "full"}
    # Nor is the told_at a reason to tell again.
    assert tool_surface.notice(_NOON + timedelta(hours=1)) is None


def test_a_choice_that_cannot_take_the_lock_is_not_written(unset, monkeypatch):
    _in_use(unset)
    assert tool_surface.store_kind() == "existing"
    before = _record_on_disk()

    def refused(fd):
        raise OSError("the lock could not be taken")

    monkeypatch.setattr(fileperms, "lock_file", refused)
    assert tool_surface.choose("default") is False
    assert _record_on_disk() == before
    # Nor does it hold in this process, where it would be gone at the next start.
    assert tool_surface.decision() == ("full", "store_age")


def test_a_choice_that_was_not_written_leaves_what_was_known_of_the_store(unset, monkeypatch):
    tool_surface.store_was_created()
    _in_use(unset)  # a new store that has filled up: still new
    before = _record_on_disk()

    def refused(fd):
        raise OSError("the lock could not be taken")

    monkeypatch.setattr(fileperms, "lock_file", refused)
    assert tool_surface.choose("full") is False
    monkeypatch.undo()
    monkeypatch.setattr(config, "TOOL_SURFACE", "")
    monkeypatch.setattr(config, "DB_PATH", str(unset))
    assert tool_surface.decision() == ("default", "store_age")
    assert _record_on_disk() == before


def _no_lock(monkeypatch, meanwhile=None) -> None:
    """A filesystem that does not lock; ``meanwhile`` is what another process writes as this one tries."""

    def refused(fd):
        if meanwhile is not None:
            with open(tool_surface.record_path(), "w") as handle:
                json.dump(meanwhile, handle)
        raise OSError(37, "No locks available")

    monkeypatch.setattr(fileperms, "lock_file", refused)


def test_without_a_lock_a_new_store_is_still_recorded_as_new(unset, monkeypatch):
    _no_lock(monkeypatch)
    tool_surface.store_was_created()
    assert _record_on_disk() == {"store": "new"}
    if fileperms.mode_bits_are_enforced():
        assert os.stat(tool_surface.record_path()).st_mode & 0o077 == 0
    _in_use(unset)
    tool_surface._reset()  # the next start, with what the store holds by then
    assert (tool_surface.store_kind(), tool_surface.surface()) == ("new", "default")
    # And a store that was in use before is recorded as such.
    os.remove(tool_surface.record_path())
    tool_surface._reset()
    assert tool_surface.store_kind() == "existing"
    tool_surface._reset()
    os.remove(unset)
    assert tool_surface.store_kind() == "existing"
    assert [name for name in os.listdir(unset.parent) if ".tmp" in name] == []


def test_without_a_lock_the_first_record_never_replaces_one_another_process_wrote(unset, monkeypatch):
    _no_lock(monkeypatch, meanwhile={"store": "existing", "chosen": "default"})
    tool_surface.store_was_created()
    assert _record_on_disk() == {"store": "existing", "chosen": "default"}
    assert tool_surface.decision() == ("default", "store_choice")
    assert [name for name in os.listdir(unset.parent) if ".tmp" in name] == []


def test_without_a_lock_nothing_but_the_first_record_is_written(unset, monkeypatch):
    _in_use(unset)
    assert tool_surface.store_kind() == "existing"
    _no_lock(monkeypatch)
    assert tool_surface.notice(_NOON) is not None
    assert _record_on_disk() == {"store": "existing"}


def test_a_notice_that_could_not_be_recorded_is_not_given_again_by_the_same_process(unset, monkeypatch):
    """The file has not changed since it was read, so what this process knows beyond it stands."""
    _in_use(unset)
    assert tool_surface.store_kind() == "existing"
    _no_lock(monkeypatch)
    assert tool_surface.notice(_NOON) is not None
    assert tool_surface.notice(_NOON + timedelta(hours=1)) is None
    assert _record_on_disk() == {"store": "existing"}


def test_a_record_being_read_is_not_taken_for_one_that_is_not_there(unset, monkeypatch):
    """The API's worker threads read it too: one that asks while another is still reading is not told there is none."""
    tool_surface.store_was_created()
    _in_use(unset)
    tool_surface._reset()  # another process, which has not read it yet
    real, meanwhile, others = tool_surface._read, [], []

    def slow(path):
        if not others:
            others.append(threading.Thread(target=lambda: meanwhile.append(tool_surface.store_kind()), daemon=True))
            others[0].start()
            others[0].join(0.5)  # it may be made to wait for this one, so not for ever
        return real(path)

    monkeypatch.setattr(tool_surface, "_read", slow)
    assert tool_surface.store_kind() == "new"
    others[0].join(10)
    assert meanwhile == ["new"]
    assert _record_on_disk() == {"store": "new"}


def test_a_record_read_while_another_is_written_does_not_replace_it(unset, monkeypatch):
    """A thread that asks while this one records a notice is answered with the record as it was written."""
    _in_use(unset)
    assert tool_surface.store_kind() == "existing"
    real, told, others = tool_surface._publish, [], []

    def publish(*args, **kwargs):
        others.append(threading.Thread(target=lambda: told.append(dict(tool_surface._record())), daemon=True))
        others[0].start()
        others[0].join(0.5)  # it is made to wait, so not for ever
        told.append("written")
        return real(*args, **kwargs)

    monkeypatch.setattr(tool_surface, "_publish", publish)
    assert tool_surface.notice(_NOON) is not None
    others[0].join(10)
    assert told == ["written", {"store": "existing", "told_at": _NOON.isoformat()}]


def test_a_lock_that_cannot_be_opened_is_a_lock_that_is_not_held(unset):
    os.mkdir(tool_surface.record_path() + ".lock")  # a directory cannot be opened as the lock file
    tool_surface.store_was_created()
    assert _record_on_disk() == {"store": "new"}
    # A choice waits for the lock, because it could undo what another process wrote.
    assert tool_surface.choose("full") is False
    assert _record_on_disk() == {"store": "new"}
    assert tool_surface.decision() == ("default", "store_age")


def test_the_lock_is_free_as_soon_as_the_record_is_written(unset, monkeypatch):
    """Closing the lock file does not free it while a process forked meanwhile holds a copy of the descriptor."""
    real, copies = fileperms.lock_file, []

    def lock_and_copy(fd):
        real(fd)
        copies.append(os.dup(fd))

    monkeypatch.setattr(fileperms, "lock_file", lock_and_copy)
    _in_use(unset)
    assert tool_surface.store_kind() == "existing"
    another = fileperms.open_lock(tool_surface.record_path() + ".lock")
    try:
        assert len(copies) == 1
        assert fileperms.try_lock_file(another) is True
    finally:
        for fd in (another, *copies):
            os.close(fd)


def test_a_choice_for_a_store_with_no_record_that_cannot_take_the_lock_is_not_written(unset, monkeypatch):
    _no_lock(monkeypatch)
    assert tool_surface.choose("full") is False
    assert not os.path.exists(tool_surface.record_path())
    # Nor does it hold in this process, where it would be gone at the next start.
    assert tool_surface.decision() == ("default", "store_age")


def test_a_record_that_cannot_be_replaced_is_reported_and_left_as_it_was(unset, monkeypatch):
    _in_use(unset)
    assert tool_surface.store_kind() == "existing"
    before = _record_on_disk()

    def no_room(path, tag=".tmp"):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(fileperms, "temp_beside", no_room)
    assert tool_surface.choose("default") is False
    assert _record_on_disk() == before
    assert tool_surface.decision() == ("full", "store_age")


def test_each_choice_written_leaves_one_line_in_the_log(unset, monkeypatch, caplog):
    import logging

    _in_use(unset)
    caplog.set_level(logging.INFO, logger=tool_surface.__name__)
    assert tool_surface.choose("default") is True
    assert tool_surface.choose(None) is True

    def said():
        return [r.getMessage() for r in caplog.records if r.levelno == logging.INFO and r.name == tool_surface.__name__]

    assert said() == [
        "tool surface: the store's own tool list is now default (it was none)",
        "tool surface: the store's own tool list is now none (it was default)",
    ]
    caplog.clear()
    _no_lock(monkeypatch)
    assert tool_surface.choose("full") is False
    assert said() == []


@pytest.mark.asyncio
async def test_a_connection_keeps_the_list_it_was_shown_first(unset):
    from cpersona import session

    _in_use(unset)

    async def listed_to(name):
        token = session.CONNECTION.set(name)
        try:
            async with create_connected_server_and_client_session(server.registry.server) as client:
                return client, set(await _listed(client))
        finally:
            session.CONNECTION.reset(token)

    token = session.CONNECTION.set("aaaa1111aaaa1111")
    try:
        async with create_connected_server_and_client_session(server.registry.server) as connected:
            before = set(await _listed(connected))
            assert tool_surface.choose("default") is True
            during = set(await _listed(connected))
    finally:
        session.CONNECTION.reset(token)
    _, after = await listed_to("bbbb2222bbbb2222")
    assert before == during == _registered() - GATEWAYS
    assert after == CORE | GATEWAYS
    tool_surface.choose(None)
    assert tool_surface.shown_to("bbbb2222bbbb2222") == "default"
    assert tool_surface.shown_to("cccc3333cccc3333") == "full"


@pytest.mark.asyncio
async def test_a_server_whose_connections_have_no_name_keeps_the_list_it_decided_first(unset, monkeypatch):
    """An HTTP server keeps no session, so it cannot tell a new connection from one that has a list."""
    _in_use(unset)
    async with create_connected_server_and_client_session(server.registry.server) as connected:
        before = set(await _listed(connected))
        assert tool_surface.choose("default") is True
        during = set(await _listed(connected))
    assert before == during == _registered() - GATEWAYS
    assert tool_surface.shown_to(None) == tool_surface.shown_to("") == "full"
    assert tool_surface.decision(named=False) == ("full", "store_age")
    assert tool_surface.described(named=False)["surface"] == "full"
    # A connection with a name, and the next start, are decided by the choice.
    assert tool_surface.shown_to("dddd4444dddd4444") == "default"
    assert tool_surface.described()["surface"] == "default"
    tool_surface._reset()
    assert tool_surface.shown_to(None) == "default"
    tool_surface.choose(None)
    assert tool_surface.decision(named=False) == ("default", "store_choice")
    # What a connection or the server asks for still comes first.
    monkeypatch.setattr(tool_surface, "_connection_choice", lambda: "full")
    assert tool_surface.shown_to(None) == "full"


def test_what_a_connection_sent_decides_before_the_store_whether_it_has_a_name_or_not(unset):
    _in_use(unset)
    for named in (True, False):
        assert tool_surface.decision(asked="default", named=named) == ("default", "connection")
        assert tool_surface.described(asked="default", named=named) == {
            "surface": "default",
            "decided_by": "connection",
            "store_choice": None,
        }
        assert tool_surface.decision(asked="", named=named) == ("full", "store_age")


@pytest.mark.parametrize("bound", [256, 2000])
def test_the_connections_that_asked_most_recently_are_remembered_up_to_the_bound(unset, monkeypatch, bound):
    """256 is the bound the service has. The other is one that a count equals without being the same object."""
    if bound != 256:
        monkeypatch.setattr(tool_surface, "MAX_CONNECTIONS", bound)
    _in_use(unset)
    names = [f"{n:016x}" for n in range(bound)]
    assert {tool_surface.shown_to(name) for name in names} == {"full"}
    tool_surface.choose("default")
    # Every one of them is remembered; the next to come takes the place of the first.
    assert {tool_surface.shown_to(name) for name in names} == {"full"}
    assert tool_surface.shown_to("one more") == "default"
    assert tool_surface.shown_to(names[0]) == "default"
    assert tool_surface.shown_to(names[2]) == "full"
    assert len(tool_surface._shown) == bound


def test_the_oldest_connection_is_forgotten_at_the_bound(unset, monkeypatch):
    monkeypatch.setattr(tool_surface, "MAX_CONNECTIONS", 2)
    _in_use(unset)
    assert [tool_surface.shown_to(name) for name in ("one", "two")] == ["full", "full"]
    tool_surface.choose("default")
    assert tool_surface.shown_to("three") == "default"
    assert set(tool_surface._shown) == {"two", "three"}
    assert tool_surface.shown_to("two") == "full"
    assert tool_surface.shown_to("one") == "default"


def test_a_connection_that_keeps_asking_is_not_the_one_forgotten(unset, monkeypatch):
    monkeypatch.setattr(tool_surface, "MAX_CONNECTIONS", 2)
    _in_use(unset)
    assert [tool_surface.shown_to(name) for name in ("long-lived", "brief")] == ["full", "full"]
    tool_surface.choose("default")
    assert tool_surface.shown_to("long-lived") == "full"  # it asks again
    assert tool_surface.shown_to("another brief one") == "default"
    assert set(tool_surface._shown) == {"long-lived", "another brief one"}
    assert tool_surface.shown_to("long-lived") == "full"


@pytest.mark.asyncio
async def test_the_server_declares_no_change_to_its_list_and_sends_none(unset):
    """A client reads the list when it connects, so a choice reaches the next connection."""
    notices = []

    async def heard(message):
        notices.append(message)

    async with create_connected_server_and_client_session(server.registry.server, message_handler=heard) as client:
        initialized = await client.initialize()
        assert not initialized.capabilities.tools.listChanged
        await _listed(client)
        tool_surface.choose("full")
        await _listed(client)
    assert notices == []


# ---------------------------------------------------------------------------
# The versioned API's tool-surface route
# ---------------------------------------------------------------------------

_TOKEN = "bearer-for-tool-surface"
_PORT = 48781
_HOST = f"127.0.0.1:{_PORT}"


def _apps(stopping=lambda: False):
    import contextlib

    async def endpoint(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"mcp"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    local = server._build_local_service_app(_TOKEN, _PORT, endpoint, lifespan, server._Activity(), lambda: None, stopping)
    http = server._build_http_app(_TOKEN, endpoint, lifespan, acl_config=acl.active_config())
    return {"local": local, "remote": http}


async def _ask(app, method="GET", body=None, *, token=_TOKEN, raw=None, more=None, route="tool-surface"):
    import httpx

    headers = {"host": _HOST, **(more or {})}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    content = raw if raw is not None else (json.dumps(body).encode() if body is not None or method == "POST" else None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{_HOST}") as client:
        return await client.request(method, f"/api/v1/{route}", headers=headers, content=content)


@pytest.fixture
def api(unset, monkeypatch):
    """A store in use, and an HTTP server that has the write route and the read API."""
    monkeypatch.setattr(config, "HTTP_WRITE_ROUTE", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", False)
    _in_use(unset)
    yield unset
    acl.activate(None)


@pytest.mark.asyncio
async def test_the_route_says_which_list_a_client_is_shown_next_and_why(api, monkeypatch):
    for name, app in _apps().items():
        response = await _ask(app)
        assert response.status_code == 200, (name, response.text)
        assert response.json() == {"ok": True, "surface": "full", "decided_by": "store_age", "store_choice": None}
        # A client that sends a choice is answered with it, as its relay would be.
        asked = await _ask(app, more={"X-CPersona-Tool-Surface": " Default "})
        assert asked.json() == {"ok": True, "surface": "default", "decided_by": "connection", "store_choice": None}
        head = await _ask(app, "HEAD")
        assert head.status_code == 200 and head.content == b""
    monkeypatch.setattr(config, "TOOL_SURFACE", "default")
    assert (await _ask(_apps()["remote"])).json()["decided_by"] == "server"


@pytest.mark.asyncio
async def test_the_local_services_owner_sets_and_clears_the_stores_choice(api):
    app = _apps()["local"]
    response = await _ask(app, "POST", {"choice": "default"})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "surface": "default", "decided_by": "store_choice", "store_choice": "default"}
    assert _record_on_disk()["chosen"] == "default"
    assert (await _ask(_apps()["remote"])).json()["store_choice"] == "default"
    cleared = await _ask(app, "POST", {"choice": None})
    assert cleared.json() == {"ok": True, "surface": "full", "decided_by": "store_age", "store_choice": None}
    assert "chosen" not in _record_on_disk()


@pytest.mark.asyncio
async def test_an_http_server_answers_with_the_list_it_decided_first(api):
    remote, local = _apps()["remote"], _apps()["local"]
    assert (await _ask(remote)).json()["surface"] == "full"
    assert (await _ask(local, "POST", {"choice": "default"})).status_code == 200
    # Its connections have no name, so the choice reaches them at its next start.
    assert (await _ask(remote)).json() == {"ok": True, "surface": "full", "decided_by": "store_age", "store_choice": "default"}
    assert (await _ask(local)).json()["surface"] == "default"


@pytest.mark.asyncio
async def test_an_http_server_only_reads_the_choice(api):
    response = await _ask(_apps()["remote"], "POST", {"choice": "default"})
    assert response.status_code == 405
    assert response.headers["allow"] == "GET, HEAD"
    assert tool_surface.store_choice() == ""
    for method in ("PUT", "DELETE", "PATCH"):
        refused = await _ask(_apps()["local"], method, {"choice": "default"})
        assert refused.status_code == 405, method
        assert refused.json()["ok"] is False
        assert refused.headers["allow"] == "GET, HEAD, POST"
    assert tool_surface.store_choice() == ""


@pytest.mark.asyncio
async def test_the_choice_is_behind_the_checks_the_write_route_is_behind(api, monkeypatch):
    local = _apps()["local"]
    for name, app in _apps().items():
        for token in (None, "wrong"):
            assert (await _ask(app, token=token)).status_code == 401, (name, token)
    for token in (None, "wrong"):
        assert (await _ask(local, "POST", {"choice": "default"}, token=token)).status_code == 401
    for origin in ("https://elsewhere.example", "null"):
        assert (await _ask(local, "POST", {"choice": "default"}, more={"origin": origin})).status_code == 403
    assert (await _ask(_apps(stopping=lambda: True)["local"], "POST", {"choice": "default"})).status_code == 503
    for raw in (b'{"choice": ', b"[]", b'"default"', b'{"choice": "everything"}', b'{"choice": "default", "also": 1}', b"{}"):
        refused = await _ask(local, "POST", raw=raw)
        assert refused.status_code == 400, raw
        assert refused.json()["ok"] is False
        assert "nothing was changed" in refused.json()["error"]
    monkeypatch.setattr(config, "HTTP_BODY_LIMIT_MODE", "off")  # the route's own budget, not the middleware's
    monkeypatch.setattr(config, "HTTP_MAX_BODY_BYTES", 40)
    too_long = await _ask(local, "POST", raw=b'{"choice": "default"' + b" " * 40 + b"}")
    assert too_long.status_code == 413
    assert too_long.json()["ok"] is False
    assert (await _ask(local, "POST", {"choice": "default"})).status_code == 200
    assert tool_surface.store_choice() == "default"


@pytest.mark.asyncio
async def test_with_an_access_table_only_the_owner_chooses(api):
    acl.activate(acl.AclConfig(grants_by_client={"local": {"*": acl.PERM_WRITE}}, token_entries=()))
    local = _apps()["local"]
    refused = await _ask(local, "POST", {"choice": "default"})
    assert refused.status_code == 403
    assert refused.json() == {"ok": False, "error": "Only the store's owner chooses its tool list."}
    assert tool_surface.store_choice() == ""
    # The local principal still reads it, as it reads the rest of the API.
    assert (await _ask(local)).json()["surface"] == "full"
    acl.activate(acl.AclConfig(grants_by_client={"v": {"*": acl.PERM_READ}}, token_entries=(("tok-v", "v"),)))
    unread = await _ask(_apps()["local"])
    assert unread.status_code == 403
    assert unread.json()["ok"] is False


@pytest.mark.asyncio
async def test_a_choice_that_could_not_be_written_is_answered_so(api, monkeypatch):
    monkeypatch.setattr(tool_surface, "choose", lambda own: False)
    response = await _ask(_apps()["local"], "POST", {"choice": "default"})
    assert response.status_code == 500
    assert response.json()["ok"] is False


# The other choice of the store's owner, whether recalls are recorded, made by the same
# POST on the route that answers them.


@pytest.fixture
def recalls_api(api, monkeypatch):
    monkeypatch.setattr(config, "RECALL_LOG", None)
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 200)
    return api


def _recording(recalls: bool, by: str, own, held: int = 0, newest: int | None = None) -> dict:
    return {
        "recalls": recalls, "writes": True, "decided_by": by, "store_choice": own, "recalls_kept": 200, "recalls_held": held,
        "newest_recall": held if newest is None else newest,
    }


@pytest.mark.asyncio
async def test_the_local_services_owner_turns_the_recording_of_recalls_on_and_off(recalls_api, monkeypatch):
    app = _apps()["local"]
    assert tool_surface.choose("full") is True
    for own, recalls, by in ((True, True, "store_choice"), (False, False, "store_choice"), (None, False, "default")):
        response = await _ask(app, "POST", {"choice": own}, route="recalls")
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True, "recording": _recording(recalls, by, own)}
        assert recall_log.enabled() is recalls
        assert _record_on_disk() == {"store": "existing", "chosen": "full", **({} if own is None else {"record_recalls": own})}
    # While the server's setting decides, the choice is taken and changes only itself.
    monkeypatch.setattr(config, "RECALL_LOG", False)
    response = await _ask(app, "POST", {"choice": True}, route="recalls")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "recording": _recording(False, "server", True)}


@pytest.mark.asyncio
async def test_the_choice_about_recalls_is_that_of_the_store_the_api_answers_for(recalls_api, tmp_path):
    from cpersona.dashboard import api as read_api

    other = tmp_path / "other.db"
    _in_use(other)

    async def writes(_payload):
        raise AssertionError("the write route was run")

    app = read_api.make_app(str(other), read_api.caller_viewer, local=True, writes=writes)
    response = await _ask(app, "POST", {"choice": True}, route="recalls")
    assert response.json() == {"ok": True, "recording": _recording(True, "store_choice", True)}
    assert recall_log.store_choice(str(other)) is True and recall_log.store_choice(str(recalls_api)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        b'{"choice": 1}', b'{"choice": 0}', b'{"choice": 1.0}', b'{"choice": "true"}', b'{"choice": ""}', b'{"choice": [true]}',
        b'{"choice": "full"}', b"{}", b'{"recalls": true}', b'{"choice": false, "also": 1}', b"true", b"null", b"[]", b'{"choice": ', b"",
    ],
)
async def test_a_body_that_is_not_the_choice_changes_nothing(recalls_api, raw):
    assert recall_log.choose(True, str(recalls_api)) is True
    refused = await _ask(_apps()["local"], "POST", raw=raw, route="recalls")
    assert refused.status_code == 400, refused.text
    assert refused.json()["ok"] is False and refused.json()["error"].endswith("; nothing was changed.")
    assert recall_log.store_choice(str(recalls_api)) is True


@pytest.mark.asyncio
async def test_a_choice_about_recalls_is_refused_where_and_as_one_of_the_tool_list_is(recalls_api, monkeypatch):
    before = tool_surface.store_kind(), _record_on_disk()

    async def both(app, method="POST", status=None, **more):
        """The two routes' answers to one request, each with the choice it takes."""
        out = []
        for route, own in (("tool-surface", "default"), ("recalls", True)):
            response = await _ask(app, method, None if "raw" in more else {"choice": own}, route=route, **more)
            out.append((response.status_code, response.headers.get("allow"), response.json()))
        assert out[0][0] == status, out
        assert out[1][:2] == out[0][:2], out
        assert (tool_surface.store_kind(), _record_on_disk()) == before
        return out[0][2], out[1][2]

    apps = _apps()
    for method in ("PUT", "DELETE", "PATCH"):
        for app in apps.values():
            tools, recalls = await both(app, method, 405)
            assert recalls == tools
    tools, recalls = await both(apps["remote"], status=405)
    assert recalls == tools
    for more, status in (
        ({"token": None}, 401),
        ({"token": "wrong"}, 401),
        ({"more": {"origin": "https://elsewhere.example"}}, 403),
        ({"raw": b"{"}, 400),
    ):
        tools, recalls = await both(apps["local"], status=status, **more)
        assert recalls == tools
    tools, recalls = await both(_apps(stopping=lambda: True)["local"], status=503)
    assert recalls == tools

    acl.activate(acl.AclConfig(grants_by_client={"local": {"*": acl.PERM_WRITE}}, token_entries=()))
    _, recalls = await both(_apps()["local"], status=403)
    assert recalls == {"ok": False, "error": "Only the store's owner chooses whether its recalls are recorded."}
    acl.activate(acl.AclConfig(grants_by_client={"v": {"*": acl.PERM_READ}}, token_entries=(("tok-v", "v"),)))
    tools, recalls = await both(_apps()["local"], status=403)
    assert recalls == tools
    acl.activate(None)

    def refused(fd):
        raise OSError("the lock could not be taken")

    with monkeypatch.context() as patched:
        patched.setattr(fileperms, "lock_file", refused)
        tools, recalls = await both(apps["local"], status=500)
        assert recalls == tools and recalls["ok"] is False
        assert recall_log.decision(str(recalls_api)) == (False, "default")
    monkeypatch.setattr(config, "HTTP_BODY_LIMIT_MODE", "off")
    monkeypatch.setattr(config, "HTTP_MAX_BODY_BYTES", 40)
    tools, recalls = await both(apps["local"], status=413, raw=b'{"choice": null' + b" " * 40 + b"}")
    assert recalls == tools


def _keep_recalls(monkeypatch, store, *agents: str) -> None:
    """A recall of each agent and a write of one, in the history of ``store``."""
    with monkeypatch.context() as patched:
        patched.setattr(config, "DB_PATH", str(store))
        for agent in agents:
            assert recall_log.write(
                tool="recall", agent_id=agent, project_id="", channel="", deep=False, query="q", args={}, returned=[], ms=1.0, trace={}
            )
        call = recall_log._Call("mcp")
        call.changes["a"] = recall_log._Change()
        recall_log._write_changes("store", call, "", 0.0)


def _history(store) -> tuple[int, int]:
    """How many recalls and how many writes the history of ``store`` holds."""
    conn = sqlite3.connect(recall_log.path_for(str(store)))
    try:
        return tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in ("recall_log", "write_log"))
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setting, own, recalls, by",
    [
        (True, None, True, "server"),
        (False, True, False, "server"),
        (None, True, True, "store_choice"),
        (None, False, False, "store_choice"),
        (None, None, False, "default"),
    ],
)
async def test_the_owner_deletes_every_recall_kept_whatever_decides_the_recording(recalls_api, monkeypatch, setting, own, recalls, by):
    app = _apps()["local"]
    assert recall_log.choose(own, str(recalls_api)) is True
    monkeypatch.setattr(config, "RECALL_LOG", setting)
    before = _record_on_disk()
    # Nothing kept: nothing deleted, and no file made.
    response = await _ask(app, "POST", {"clear": True}, route="recalls")
    assert (response.status_code, response.json()) == (200, {"ok": True, "cleared": 0, "recording": _recording(recalls, by, own)})
    assert not os.path.exists(recall_log.log_path())
    _keep_recalls(monkeypatch, recalls_api, "a", "b", "a")
    held = await _ask(app, "POST", {"choice": own}, route="recalls")
    assert held.json() == {"ok": True, "recording": _recording(recalls, by, own, held=3)}
    response = await _ask(app, "POST", {"clear": True}, route="recalls")
    assert (response.status_code, response.json()) == (200, {"ok": True, "cleared": 3, "recording": _recording(recalls, by, own)})
    assert _history(recalls_api) == (0, 1)
    assert _record_on_disk() == before


@pytest.mark.asyncio
async def test_the_recalls_recorded_since_the_owner_was_told_of_them_stay(recalls_api, monkeypatch):
    app = _apps()["local"]
    assert recall_log.choose(True, str(recalls_api)) is True
    _keep_recalls(monkeypatch, recalls_api, "a", "b")
    told = (await _ask(app, "POST", {"choice": True}, route="recalls")).json()["recording"]
    assert (told["recalls_held"], told["newest_recall"]) == (2, 2)
    # An owner who was told of none deletes none.
    none = await _ask(app, "POST", {"clear": True, "through": 0}, route="recalls")
    assert (none.status_code, none.json()["cleared"], _history(recalls_api)[0]) == (200, 0, 2)
    _keep_recalls(monkeypatch, recalls_api, "a")
    response = await _ask(app, "POST", {"clear": True, "through": told["newest_recall"]}, route="recalls")
    want = {"ok": True, "cleared": 2, "recording": _recording(True, "store_choice", True, held=1, newest=3)}
    assert (response.status_code, response.json()) == (200, want)
    # The largest id there can be is one.
    last = await _ask(app, "POST", {"clear": True, "through": 2**63 - 1}, route="recalls")
    assert (last.status_code, last.json()["cleared"], _history(recalls_api)[0]) == (200, 1, 0)


@pytest.mark.asyncio
async def test_the_recalls_deleted_are_those_of_the_store_the_api_answers_for(recalls_api, monkeypatch, tmp_path):
    from cpersona.dashboard import api as read_api

    other = tmp_path / "other.db"
    _in_use(other)
    for store in (recalls_api, other):
        _keep_recalls(monkeypatch, store, "a")

    async def writes(_payload):
        raise AssertionError("the write route was run")

    app = read_api.make_app(str(other), read_api.caller_viewer, local=True, writes=writes)
    assert (await _ask(app, "POST", {"clear": True}, route="recalls")).json()["cleared"] == 1
    assert _history(other) == (0, 1) and _history(recalls_api) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        b'{"clear": false}', b'{"clear": null}', b'{"clear": 1}', b'{"clear": "true"}', b'{"clear": [true]}',
        b'{"clear": true, "choice": false}', b'{"clear": true, "also": 1}', b'["clear"]',
        b'{"clear": true, "through": null}', b'{"clear": true, "through": "1"}', b'{"clear": true, "through": true}',
        b'{"clear": true, "through": 1.0}', b'{"clear": true, "through": -1}', b'{"clear": true, "through": 9223372036854775808}',
        b'{"clear": false, "through": 1}', b'{"through": 1}', b'{"clear": true, "through": 1, "choice": null}',
    ],
)
async def test_a_body_that_does_not_ask_for_it_deletes_no_recall(recalls_api, monkeypatch, raw):
    assert recall_log.choose(True, str(recalls_api)) is True
    _keep_recalls(monkeypatch, recalls_api, "a")
    refused = await _ask(_apps()["local"], "POST", raw=raw, route="recalls")
    assert refused.status_code == 400 and refused.json()["ok"] is False
    assert refused.json()["error"].endswith("; nothing was changed.") and '{"clear": true}' in refused.json()["error"]
    assert _history(recalls_api) == (1, 1) and recall_log.store_choice(str(recalls_api)) is True


@pytest.mark.asyncio
async def test_only_the_owner_deletes_the_recalls_and_only_on_their_route(recalls_api, monkeypatch):
    _keep_recalls(monkeypatch, recalls_api, "a")
    clear = {"clear": True}
    assert (await _ask(_apps()["local"], "POST", clear)).status_code == 400  # the tool list has nothing to delete
    assert (await _ask(_apps()["remote"], "POST", clear, route="recalls")).status_code == 405
    assert (await _ask(_apps()["local"], "POST", clear, route="recalls", token=None)).status_code == 401
    acl.activate(acl.AclConfig(grants_by_client={"local": {"*": acl.PERM_WRITE}}, token_entries=()))
    refused = await _ask(_apps()["local"], "POST", clear, route="recalls")
    assert (refused.status_code, refused.json()["ok"]) == (403, False)
    assert _history(recalls_api) == (1, 1)


@pytest.mark.asyncio
async def test_recalls_that_could_not_be_deleted_are_answered_so(recalls_api, monkeypatch):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.05)
    _keep_recalls(monkeypatch, recalls_api, "a")
    holder = sqlite3.connect(recall_log.log_path())
    try:
        holder.execute("BEGIN IMMEDIATE")
        response = await _ask(_apps()["local"], "POST", {"clear": True}, route="recalls")
    finally:
        holder.close()
    assert response.status_code == 500
    assert set(response.json()) == {"ok", "error"} and response.json()["ok"] is False
    assert _history(recalls_api) == (1, 1)


async def _tools_listed_by_the_local_service(headers: dict) -> list[str]:
    """tools/list through the local service's app and the session manager it serves with."""
    import contextlib

    import httpx

    manager = server._http_session_manager()

    async def endpoint(scope, receive, send):
        await manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    app = server._build_local_service_app(_TOKEN, _PORT, endpoint, lifespan, server._Activity(), lambda: None, lambda: False)
    sent = {
        "host": _HOST,
        "Authorization": f"Bearer {_TOKEN}",
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        **headers,
    }
    async with manager.run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{_HOST}") as client:
            response = await client.post("/mcp/", headers=sent, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 200, response.text
    data = next(line[5:].strip() for line in response.text.splitlines() if line.startswith("data:"))
    return [tool["name"] for tool in json.loads(data)["result"]["tools"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("asked, shown", [(" Full ", "full"), ("default", "default"), ("", "default")])
async def test_the_list_a_client_asks_for_in_the_header_is_the_one_it_is_shown(unset, named, asked, shown):
    """On a new store, so only the header can make the list the full one."""
    headers = {service.TOOL_SURFACE_HEADER: asked} if asked else {}
    if named:
        headers[service.CONNECTION_HEADER] = "eeee5555eeee5555"
    listed = await _tools_listed_by_the_local_service(headers)
    assert len(listed) == len(set(listed))
    assert set(listed) == (_registered() - GATEWAYS if shown == "full" else CORE | GATEWAYS)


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
    for rule in ("only if the request itself says when", "Never fill it with today's date"):
        assert rule in said, rule
