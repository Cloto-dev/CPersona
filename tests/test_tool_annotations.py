"""What each tool tells a host about itself through its MCP annotations.

A host decides from these hints whether to run a call without asking. The
protocol reads a missing destructiveHint as "destructive", but a host is free
to read it as "not destructive", so a tool that writes says which it is.
"""

import pytest

from cpersona import server

_TOOLS = {tool.name: tool for tool in server.registry._tools}

# Each of these only reads when called bare; the argument named here is what
# makes one call delete rows, rewrite them in bulk, or install software.
_DESTRUCTIVE_BY_ARGUMENT = {
    "check_health": "fix=true deletes duplicate and empty rows",
    "deep_check": "fix=true deletes the rows the short_content check reports",
    "migrate_channel_axis": "dry_run=false rewrites the channel of every matching row",
    "check_update": "apply=true installs another version of the server",
}


def test_every_tool_says_whether_it_only_reads():
    unstated = sorted(
        name
        for name, tool in _TOOLS.items()
        if tool.annotations is None or tool.annotations.readOnlyHint is None
    )
    assert unstated == []


def test_a_tool_that_writes_says_whether_it_is_destructive():
    writers = {name: tool for name, tool in _TOOLS.items() if tool.annotations.readOnlyHint is False}
    # The check below is about these tools; without them it would pass on nothing.
    assert {"store", "delete_memory", *_DESTRUCTIVE_BY_ARGUMENT} <= set(writers)
    unstated = sorted(name for name, tool in writers.items() if tool.annotations.destructiveHint is None)
    assert unstated == []


@pytest.mark.parametrize("name", sorted(_DESTRUCTIVE_BY_ARGUMENT))
def test_a_tool_one_argument_makes_destructive_is_annotated_for_that_call(name):
    annotations = _TOOLS[name].annotations
    assert annotations.readOnlyHint is False
    assert annotations.destructiveHint is True, _DESTRUCTIVE_BY_ARGUMENT[name]
