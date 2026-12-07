"""The tools `tools/list` shows, and the gateways that reach the ones it leaves out.

By default the list carries the tools a session uses and three gateways;
`CPERSONA_TOOL_SURFACE=full` shows every tool by its own name. Every other tool is
an operation of one gateway under the name it has as a tool, checked against its
own schema and run by its own guarded handler.

The list tests run over the SDK's in-memory transport, so each assertion there is
about what a client receives.
"""

import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from cpersona import acl, config, server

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
