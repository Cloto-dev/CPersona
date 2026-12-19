"""2.7.0b1: what a write may carry in, checked where it enters.

bug-1065: store kept a stamp its own parser could not read ('now', a Julian-day
number, 30 February) and left it to the invalid_timestamp check. SQLite reads
some of those values and the server does not, so the two disagreed about where
the row sits in time. store now refuses such a stamp; a restore still takes it.

bug-1066: the write paths refused an agent id longer than MAX_KEY_FIELD_LENGTH
(bug-1017), but only store and archive_episode published the bound, and for their
channel and project id alone: the tools that do not write took an agent id of
any length, and the reads a channel or a project id of any length. Every schema
now publishes it on each of those keys.
"""

import json

import pytest
import pytest_asyncio

from cpersona import admin_handlers, memory_handlers, server, session
from cpersona.config import MAX_KEY_FIELD_LENGTH
from cpersona.database import get_db

AGENT = "agent.b1.entry"
UNREADABLE = [
    "now",  # SQLite's own clock, to datetime()
    "2460000.5",  # a Julian-day number
    "1000-02-30T00:00:00+00:00",  # SQLite rolls the day into March
    "2099-01-01T00:00:00z",  # a lower-case zone letter
    "yesterday",
]


@pytest_asyncio.fixture
async def db():
    session.reset_pauses_for_tests()
    conn = await get_db()
    await conn.execute("DELETE FROM memories WHERE agent_id = ?", (AGENT,))
    await conn.commit()
    yield conn
    session.reset_pauses_for_tests()


async def _stamps(conn):
    rows = await conn.execute_fetchall("SELECT timestamp FROM memories WHERE agent_id = ? ORDER BY id", (AGENT,))
    return [row[0] for row in rows]


# ---------------------------------------------------------------- bug-1065


@pytest.mark.asyncio
@pytest.mark.parametrize("stamp", UNREADABLE)
async def test_bug_1065_store_refuses_a_stamp_the_server_cannot_read(db, stamp):
    res = await memory_handlers.do_store(AGENT, {"content": f"said at {stamp}", "timestamp": stamp})
    assert res["ok"] is False and res["result"] == "rejected", res
    assert repr(stamp) in res["reason"] and "2026-07-22T12:00:00+00:00" in res["reason"], res
    assert await _stamps(db) == []


@pytest.mark.asyncio
async def test_bug_1065_the_flat_form_is_held_to_the_same_rule(db):
    res = await server.do_store_boundary(AGENT, content="said at now", timestamp="now")
    assert res["result"] == "rejected" and "this server can read" in res["reason"], res
    assert await _stamps(db) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stamp",
    ["2026-07-22T12:00:00+09:00", "2026-07-22T03:00:00Z", "2026-07-22T03:00:00", "2026-07-22", "2026-07-22 03:00:00"],
)
async def test_bug_1065_store_keeps_every_stamp_the_server_reads(db, stamp):
    res = await memory_handlers.do_store(AGENT, {"content": f"said at {stamp}", "timestamp": stamp})
    assert res["result"] == "stored", res
    assert await _stamps(db) == [stamp]


@pytest.mark.asyncio
async def test_bug_1065_a_restore_still_takes_a_stamp_store_refuses(db, tmp_path):
    """An export written before the check holds such stamps; restoring it must
    give them back as they were, not drop the rows."""
    path = tmp_path / "backup.jsonl"
    path.write_text(
        json.dumps({"_type": "memory", "agent_id": AGENT, "content": "restored at now", "timestamp": "now"}) + "\n",
        encoding="utf-8",
    )
    res = await admin_handlers.do_import_memories(str(path), target_agent_id=AGENT)
    assert res["ok"] is True and res["imported_memories"] == 1, res
    assert await _stamps(db) == ["now"]


# ---------------------------------------------------------------- bug-1066


def _key_properties(schema, keys, path=""):
    for name, prop in (schema.get("properties") or {}).items():
        if not isinstance(prop, dict):
            continue
        if name in keys:
            yield f"{path}{name}", prop
        yield from _key_properties(prop, keys, f"{path}{name}.")
    if isinstance(schema.get("items"), dict):
        yield from _key_properties(schema["items"], keys, f"{path}[].")


AGENT_IDS = ("agent_id", "source_agent_id", "target_agent_id")


def _agent_id_properties(schema):
    return _key_properties(schema, AGENT_IDS)


def test_bug_1066_every_schema_publishes_the_bound_on_every_agent_id():
    found = {
        f"{tool.name}.{path}": prop.get("maxLength")
        for tool in server.registry._tools
        for path, prop in _agent_id_properties(tool.inputSchema)
    }
    # Most tools take one; a count this low would mean the walk stopped seeing them.
    assert len(found) >= 25, found
    assert {name: bound for name, bound in found.items() if bound != MAX_KEY_FIELD_LENGTH} == {}


def test_bug_1066_the_gateways_operations_carry_the_bound_too():
    found = {
        f"{name}.{path}": prop.get("maxLength")
        for name, operation in server._OPERATIONS.items()
        for path, prop in _agent_id_properties(operation.schema)
    }
    assert found, "no gateway operation takes an agent id"
    assert {name: bound for name, bound in found.items() if bound != MAX_KEY_FIELD_LENGTH} == {}


@pytest.mark.parametrize("tool", ["recall", "reconstruct", "list_memories", "delete_agent_data", "get_profile"])
def test_bug_1066_a_tool_that_does_not_write_refuses_an_agent_id_past_the_bound(tool):
    schema = server._TOOLS_BY_NAME[tool].inputSchema
    required = {name: "x" for name in schema.get("required", []) if name != "agent_id"}
    long = server._tool_schema_refusal(tool, {**required, "agent_id": "a" * (MAX_KEY_FIELD_LENGTH + 1)})
    assert long is not None and "too long" in long, long
    assert server._tool_schema_refusal(tool, {**required, "agent_id": "a" * MAX_KEY_FIELD_LENGTH}) is None


def test_bug_1066_every_schema_publishes_the_bound_on_every_channel_and_project_id():
    found = {
        f"{tool.name}.{path}": prop.get("maxLength")
        for tool in server.registry._tools
        for path, prop in _key_properties(tool.inputSchema, ("channel", "project_id"))
    }
    # The recall, listing and association tools take them besides store and
    # archive_episode; a count this low would mean the walk stopped seeing them.
    assert sum(path.endswith(".channel") for path in found) >= 7, found
    assert sum(path.endswith(".project_id") for path in found) >= 9, found
    assert {name: bound for name, bound in found.items() if bound != MAX_KEY_FIELD_LENGTH} == {}


@pytest.mark.parametrize(
    ("tool", "key"),
    [
        ("recall", "channel"),
        ("recall", "project_id"),
        ("reconstruct", "channel"),
        ("reconstruct", "project_id"),
        ("traverse", "channel"),
        ("list_memories", "project_id"),
        ("list_episodes", "project_id"),
        ("declare_associations", "project_id"),
    ],
)
def test_bug_1066_a_read_refuses_a_channel_or_project_id_past_the_bound(tool, key):
    schema = server._TOOLS_BY_NAME[tool].inputSchema
    required = {name: "x" for name in schema.get("required", []) if name != key}
    long = server._tool_schema_refusal(tool, {**required, key: "a" * (MAX_KEY_FIELD_LENGTH + 1)})
    assert long is not None and "too long" in long, long
    assert server._tool_schema_refusal(tool, {**required, key: "a" * MAX_KEY_FIELD_LENGTH}) is None


def test_bug_1066_the_walk_steps_over_a_property_that_is_not_an_object():
    # JSON Schema allows `true` as a subschema; the keys after it are still bound.
    schema = {"properties": {"extra": True, "agent_id": {"type": "string"}, "channel": {"type": "string"}}}
    server._bound_keys(schema)
    assert schema["properties"]["extra"] is True
    assert schema["properties"]["agent_id"]["maxLength"] == MAX_KEY_FIELD_LENGTH
    assert schema["properties"]["channel"]["maxLength"] == MAX_KEY_FIELD_LENGTH


def test_bug_1066_a_key_that_is_not_text_gets_no_length_bound():
    schema = {"properties": {"agent_id": {"type": "integer"}, "project_id": {"type": "array", "items": {"type": "string"}}}}
    server._bound_keys(schema)
    assert schema == {
        "properties": {"agent_id": {"type": "integer"}, "project_id": {"type": "array", "items": {"type": "string"}}}
    }


def test_bug_1066_a_key_with_no_type_does_not_stop_the_walk():
    schema = {"properties": {"channel": {"description": "any"}, "agent_id": {"type": "string"}}}
    server._bound_keys(schema)
    assert schema["properties"]["agent_id"]["maxLength"] == MAX_KEY_FIELD_LENGTH


def test_bug_1066_a_schema_read_from_json_text_is_bound_too():
    # A schema parsed at run time holds its own "string" objects, not the
    # literals in this module, so the type must be compared by value.
    schema = json.loads('{"properties": {"agent_id": {"type": "string"}}, "items": {"properties": {"channel": {"type": "string"}}}}')
    server._bound_keys(schema)
    assert schema["properties"]["agent_id"]["maxLength"] == MAX_KEY_FIELD_LENGTH
    assert schema["items"]["properties"]["channel"]["maxLength"] == MAX_KEY_FIELD_LENGTH
