"""2.7.0b1: tools the 2.7 line removes stay removed.

bug-1024: migrate_channel_axis was a one-time repair for memories a chat bridge had
filed under the channel 'discord', and it let any caller with write access re-file or
move those memories in bulk. It is gone: a call by its name reaches no handler, the
destructive gateway has no such operation, and no ACL row demands anything for it.
"""

import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from cpersona import acl, server

REMOVED = "migrate_channel_axis"


def test_bug_1024_the_tool_is_not_registered():
    assert REMOVED not in {tool.name for tool in server.registry._tools}
    assert REMOVED not in server.registry._handlers
    assert REMOVED not in server._OPERATIONS
    assert REMOVED not in acl.ACL_CLASSIFICATION


@pytest.mark.asyncio
async def test_bug_1024_a_call_by_its_name_runs_nothing():
    async with create_connected_server_and_client_session(server.registry.server) as session:
        listed = {tool.name for tool in (await session.list_tools()).tools}
        result = await session.call_tool(REMOVED, {"dry_run": False})
    assert REMOVED not in listed
    assert json.loads(result.content[0].text) == {"error": f"Unknown tool: {REMOVED}"}, result


@pytest.mark.asyncio
async def test_bug_1024_the_destructive_gateway_has_no_such_operation():
    answer = await server.registry._handlers[server.DESTRUCTIVE_GATEWAY]({"op": REMOVED, "args": {"dry_run": False}})
    body = answer if isinstance(answer, dict) else json.loads(answer[0].text)
    assert body["ok"] is False, body
    assert f"has no operation {REMOVED!r}" in body["error"], body
    assert REMOVED not in body["operations"]
