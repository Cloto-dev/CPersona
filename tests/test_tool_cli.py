"""``cpersona <tool>`` (cpersona/tool_cli.py): one MCP tool called from a terminal.

Most tests drive the pieces directly, with the server's own tool definitions as
tools/list gives them; the last ones run the command against a real local service
in a subprocess.
"""

import contextlib
import json
import os
import socket
import subprocess
import sys
import time
import types

import httpx
import pytest

from cpersona import entry, server, service, tool_cli


def _listed() -> dict[str, dict]:
    """The server's tools, each as tools/list sends it."""
    return {t.name: t.model_dump(mode="json", exclude_none=True) for t in server.registry._tools}


TOOLS = _listed()


# --- the names the command takes for itself -------------------------------------


def test_no_tool_is_named_as_a_word_the_command_takes_for_itself():
    # A tool named `tools`, `import` or `help` would never be called: the command
    # takes the word first. A new tool or a new subcommand must not do that.
    assert {"dashboard", "service", "embedding", "hook", "import", "stdio", "tools"} <= set(entry.SUBCOMMANDS)
    taken = set(entry.SUBCOMMANDS) | set(entry.HELP_WORDS)
    assert len(TOOLS) >= 30, "gate collapsed: the registry looks empty"
    assert not taken & set(TOOLS), sorted(taken & set(TOOLS))
    # And every tool is named as the command reads a tool's name: one that is
    # not would be listed by `cpersona tools` and refused when called.
    assert [name for name in TOOLS if not tool_cli.TOOL_NAME.fullmatch(name)] == []


def test_no_tool_argument_is_named_as_one_of_the_command_s_own_options():
    own = {f"--{name}" for name in tool_cli.OWN_OPTIONS}
    own |= {flag.replace("_", "-") for flag in own}
    assert own == {"--yes", "--remote", "--help", "--no-service", "--no_service"}
    clashing = [
        (name, flag)
        for name, tool in TOOLS.items()
        for prop in tool["inputSchema"].get("properties", {})
        for flag in tool_cli._option_strings(prop)
        if flag in own
    ]
    assert not clashing, clashing
    # And every tool's command line can be built: argparse refuses a clash outright.
    for tool in TOOLS.values():
        tool_cli.tool_parser(tool)


def test_a_tool_named_as_a_subcommand_or_taking_an_own_option_is_what_the_check_finds(monkeypatch):
    # The two checks above, shown to fail on what they exist to find.
    monkeypatch.setitem(entry.SUBCOMMANDS, "reconstruct", lambda args: 0)
    with pytest.raises(AssertionError):
        test_no_tool_is_named_as_a_word_the_command_takes_for_itself()
    monkeypatch.delitem(entry.SUBCOMMANDS, "reconstruct")
    monkeypatch.setitem(TOOLS, "get-contents", TOOLS["get_contents"])
    with pytest.raises(AssertionError, match="get-contents"):
        test_no_tool_is_named_as_a_word_the_command_takes_for_itself()
    monkeypatch.delitem(TOOLS, "get-contents")
    bad = {**TOOLS["recall"], "inputSchema": {"type": "object", "properties": {"yes": {"type": "boolean"}}}}
    monkeypatch.setitem(TOOLS, "recall", bad)
    with pytest.raises(AssertionError):
        test_no_tool_argument_is_named_as_one_of_the_command_s_own_options()


# --- which tools need --yes ------------------------------------------------------


def test_the_tools_that_need_yes_are_the_ones_the_gateways_count_destructive():
    needs_yes = {name for name, tool in TOOLS.items() if tool_cli.destructive(tool)}
    by_gateway = {t.name for t in server.registry._tools if server._gateway_of(t) == server.DESTRUCTIVE_GATEWAY}
    assert needs_yes == by_gateway
    assert {"delete_memory", "delete_agent_data", "merge_memories"} <= needs_yes
    assert not {"store", "reconstruct", "update_memory", "list_memories"} & needs_yes


@pytest.mark.parametrize(
    ("annotations", "needs_yes"),
    [
        ({"readOnlyHint": False, "destructiveHint": True}, True),
        ({"destructiveHint": True}, True),
        ({"readOnlyHint": True, "destructiveHint": True}, False),
        ({"readOnlyHint": False, "destructiveHint": False}, False),
        ({}, False),
    ],
)
def test_destructive_is_read_as_the_gateways_read_it(annotations, needs_yes):
    assert tool_cli.destructive({"name": "t", "annotations": annotations}) is needs_yes


# --- the main argument and the types ---------------------------------------------


@pytest.mark.parametrize(
    ("tool", "main"),
    [
        ("reconstruct", "query"),
        ("recall", "query"),
        ("get_contents", "refs"),
        ("store", "content"),
        ("get_operating_context", "section"),
        ("update_memory", "memory_id"),
        ("delete_memory", "memory_id"),
        ("merge_memories", "source_agent_id"),
        # Requires only the agent: nothing else is its main argument.
        ("declare_associations", None),
        ("get_profile", None),
        # Requires nothing and takes no text but scope and session keys.
        ("list_memories", None),
        ("persistence_status", None),
        ("check_health", None),
    ],
)
def test_the_main_argument(tool, main):
    assert tool_cli.main_argument(TOOLS[tool]) == main


def _defined(properties: dict, **schema) -> dict:
    """A tool with these arguments, read from JSON as the command receives one:
    its strings are equal to the ones the command looks for, not the same objects."""
    return json.loads(json.dumps({"name": "t", "inputSchema": {"type": "object", "properties": properties, **schema}}))


def test_the_main_argument_is_the_first_required_one_that_is_not_the_agent_id():
    text = {"type": "string"}
    # `a_ref` sorts before `agent_id`, `query` after it: the name decides, not its place in the alphabet.
    for name in ("a_ref", "query"):
        tool = _defined({"agent_id": text, name: text}, required=["agent_id", name])
        assert tool_cli.main_argument(tool) == name


def test_the_main_argument_of_a_tool_that_requires_none_takes_text_and_only_text():
    text = {"type": "string"}
    either, nullable = {"type": ["string", "integer"]}, {"type": ["string", "null"]}
    assert tool_cli.main_argument(_defined({"any": {}, "either": either, "nullable": nullable, "text": text})) == "text"
    assert tool_cli.main_argument(_defined({"any": {}, "either": either, "nullable": nullable})) is None


def _args(tool: str, *argv: str, agent: str | None = None):
    return tool_cli.tool_arguments(TOOLS[tool], list(argv), agent)


def test_arguments_are_typed_from_the_schema():
    arguments, yes = _args("reconstruct", "what we decided", "--agent_id", "a", "--count", "3", "--deep")
    assert arguments == {"agent_id": "a", "query": "what we decided", "count": 3, "deep": True} and yes is False
    assert _args("reconstruct", "q", "--agent-id", "a", "--no-deep")[0]["deep"] is False
    # Text stays text, however much it looks like a number.
    assert _args("reconstruct", "--query", "42", "--agent_id", "7")[0] == {"query": "42", "agent_id": "7"}
    # Quotes in text are the text's: a phrase searched for as it was written keeps them.
    assert _args("reconstruct", '"the exact words"', "--agent_id", "a")[0]["query"] == '"the exact words"'
    assert _args("reconstruct", "--query=q", "--agent_id=a", "--time_cue", '{"days": 2}')[0]["time_cue"] == {"days": 2}
    # Every argument is read, whatever came before it on the command line.
    assert _args("reconstruct", "q", "--deep", "--channel", "c", agent="a")[0]["channel"] == "c"
    # A whole number is a number too; a word is neither.
    assert _args("calibrate_threshold", "--agent_id", "a", "--z_factor", "2")[0]["z_factor"] == 2
    assert _args("calibrate_threshold", "--agent_id", "a", "--z_factor", "1.5")[0]["z_factor"] == 1.5


def test_the_words_after_the_end_of_options_are_the_main_argument_whatever_they_look_like(capsys):
    arguments, yes = _args("reconstruct", "--agent_id", "a", "--", "--yes")
    assert arguments == {"agent_id": "a", "query": "--yes"} and yes is False
    # Only the first `--` ends the options.
    assert _args("reconstruct", "--agent_id", "a", "--", "--")[0]["query"] == "--"
    # An array takes the words on both sides of it.
    assert _args("get_contents", "mem:1", "--agent_id", "a", "--", "mem:2", "--deep")[0]["refs"] == ["mem:1", "mem:2", "--deep"]
    assert _args("get_contents", "--agent_id", "a", "--", "mem:1")[0]["refs"] == ["mem:1"]
    # One value more than the tool takes is refused, not dropped.
    for argv in (
        ("reconstruct", "q", "--agent_id", "a", "--", "more"),
        ("reconstruct", "--agent_id", "a", "--", "q", "more"),
        ("get_profile", "--agent_id", "a", "--", "more"),
    ):
        with pytest.raises(SystemExit) as refused:
            _args(*argv)
        assert refused.value.code == 2
        assert "unrecognized arguments: " in capsys.readouterr().err
    # With nothing after it, it says nothing.
    assert _args("reconstruct", "q", "--agent_id", "a", "--")[0] == {"agent_id": "a", "query": "q"}


def test_the_main_argument_may_come_after_an_option_and_an_array_takes_several():
    arguments, _ = _args("get_contents", "--agent_id", "a", "mem:1", "mem:2")
    assert arguments == {"agent_id": "a", "refs": ["mem:1", "mem:2"]}
    arguments, _ = _args("get_contents", "--refs", "mem:1", "--refs", '{"ref": "mem:2", "node": 3}', agent="a")
    assert arguments["refs"] == ["mem:1", {"ref": "mem:2", "node": 3}]
    assert _args("get_contents", "--refs", '["mem:1", "ep:2"]', agent="a")[0]["refs"] == ["mem:1", "ep:2"]
    assert _args("get_contents", "--refs", '["mem:1"]', "--refs", "ep:2", agent="a")[0]["refs"] == ["mem:1", "ep:2"]


def test_a_value_that_may_be_one_of_several_types_is_read_as_one_of_them():
    either = {"anyOf": [{"type": "integer"}, {"type": "null"}]}
    assert tool_cli._value(either, "3") == 3 and tool_cli._value(either, "null") is None
    with pytest.raises(ValueError, match="integer or null"):
        tool_cli._value(either, "three")
    # An option of any type makes the whole value any type.
    assert tool_cli._value({"anyOf": [{"type": "integer"}, {}]}, "three") == "three"
    assert tool_cli._value({"type": ["string", "integer"]}, "7") == 7
    # And an argument of any type takes whatever JSON the text is, and any other text.
    assert tool_cli._value({}, "7") == 7 and tool_cli._value({}, '"7"') == "7" and tool_cli._value({}, "seven") == "seven"


@pytest.mark.parametrize(
    ("kind", "read"),
    [
        ("boolean", {"true": True}),
        ("integer", {"1": 1}),
        # A whole number is a number too.
        ("number", {"1": 1, "1.5": 1.5}),
        ("array", {"[1]": [1]}),
        ("object", {'{"a": 1}': {"a": 1}}),
        ("null", {"null": None}),
    ],
)
def test_a_value_of_another_type_than_the_argument_s_is_refused(kind, read):
    for text in ("true", "1", "1.5", '"text"', "[1]", '{"a": 1}', "null", "not json"):
        if text in read:
            value = tool_cli._value({"type": kind}, text)
            assert value == read[text] and type(value) is type(read[text])
        else:
            with pytest.raises(ValueError, match=f"expected {kind}$"):
                tool_cli._value({"type": kind}, text)


def test_an_argument_of_one_type_among_several_is_neither_a_flag_nor_a_list():
    properties = {
        "any": {},
        "flag": {"type": "boolean"},
        "maybe_flag": {"type": ["boolean", "null"]},
        "list": {"type": "array"},
        "maybe_list": {"type": ["array", "null"]},
    }
    tool = _defined(properties, required=[])

    def given(*argv):
        return tool_cli.tool_arguments(tool, list(argv))[0]

    assert given("--flag", "--list", "1", "--list", "2") == {"flag": True, "list": [1, 2]}
    assert given("--any", "7", "--maybe_flag", "true", "--maybe_list", "[1]") == {"any": 7, "maybe_flag": True, "maybe_list": [1]}
    assert given("--maybe_flag", "null", "--maybe_list", "null") == {"maybe_flag": None, "maybe_list": None}


@pytest.mark.parametrize("schema", [{}, {"type": ["array", "null"]}])
def test_a_main_argument_that_need_not_be_a_list_takes_one_word(capsys, schema):
    tool = _defined({"what": schema}, required=["what"])
    assert tool_cli.tool_arguments(tool, ["[1]"])[0] == {"what": [1]}
    assert tool_cli.tool_arguments(tool, ["--", "[1]"])[0] == {"what": [1]}
    for argv in (["[1]", "[2]"], ["--", "[1]", "[2]"]):
        with pytest.raises(SystemExit) as refused:
            tool_cli.tool_arguments(tool, argv)
        assert refused.value.code == 2
        assert "unrecognized arguments: " in capsys.readouterr().err


def test_an_item_of_a_list_is_typed_as_the_list_s_items_are():
    texts = {"type": "array", "items": {"type": "string"}}
    assert tool_cli._list_value(texts, ["42", "true"]) == ["42", "true"]
    # A word that only begins like a JSON list is an item.
    assert tool_cli._list_value(texts, ["[draft] notes", "[1, 2"]) == ["[draft] notes", "[1, 2"]
    with pytest.raises(ValueError, match="expected integer"):
        tool_cli._list_value({"type": "array", "items": {"type": "integer"}}, ["one"])
    # Items the schema says nothing of are of any type.
    for schema in ({"type": "array"}, {"type": "array", "items": True}):
        assert tool_cli._list_value(schema, ["42", "word"]) == [42, "word"]


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["q", "--query", "q2"], "give it once"),
        (["q", "--count", "x"], "--count: expected integer"),
        (["q", "--count", "1", "--count", "2"], "--count is given 2 times"),
        (["q", "--nosuch", "1"], "unrecognized arguments"),
        # No abbreviations: a prefix of one argument would become another's.
        (["q", "--cou", "1"], "unrecognized arguments"),
        (["--agent_id", "a"], "required: --query"),
        (["q", "--time_cue", "[1]"], "--time_cue: expected object"),
    ],
)
def test_a_command_line_that_is_not_the_tool_s_is_refused(capsys, argv, said):
    with pytest.raises(SystemExit) as ended:
        _args("reconstruct", *argv, agent="a")
    assert ended.value.code == 2
    assert said in capsys.readouterr().err


def test_the_agent_id_comes_from_the_plugin_s_setting_when_not_given(monkeypatch):
    for name in ("CLAUDE_PLUGIN_OPTION_AGENT_ID", "CPERSONA_AGENT_ID"):
        monkeypatch.delenv(name, raising=False)
    assert tool_cli.default_agent_id() is None
    monkeypatch.setenv("CPERSONA_AGENT_ID", "codex")
    assert tool_cli.default_agent_id() == "codex"
    # The plugin's own option wins, as it does in the plugin's notes.
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_AGENT_ID", "claude-code")
    assert tool_cli.default_agent_id() == "claude-code"

    assert _args("reconstruct", "q", agent="d")[0]["agent_id"] == "d"
    assert _args("reconstruct", "q", "--agent_id", "given", agent="d")[0]["agent_id"] == "given"
    # Never added to a tool that takes no agent_id.
    assert "agent_id" not in _args("get_queue_status", agent="d")[0]


def test_a_destructive_tool_takes_no_default_agent_id(capsys):
    # Its scope is what the command line spells: a default nobody typed would
    # choose whose records are deleted, and with --yes it is never shown.
    assert _args("delete_memory", "12", "--agent_id", "a", agent="main")[0]["agent_id"] == "a"
    with pytest.raises(SystemExit) as ended:
        _args("delete_agent_data", "--yes", agent="main")
    assert ended.value.code == 2
    err = capsys.readouterr().err
    assert "required: --agent_id" in err and "takes no default agent id" in err and "CPERSONA_AGENT_ID" not in err
    # A tool that is not destructive still takes it.
    assert _args("get_profile", agent="main")[0] == {"agent_id": "main"}


#: Every destructive tool that takes an agent_id, with its other required arguments.
AGENT_OF_DESTRUCTIVE = {
    "check_health": [],
    "declare_associations": [],
    "deep_check": [],
    "delete_agent_data": [],
    "delete_episode": ["12"],
    "delete_memory": ["12"],
    "export_memories": ["/tmp/out.jsonl"],
}


@pytest.mark.parametrize("tool", sorted(AGENT_OF_DESTRUCTIVE))
@pytest.mark.parametrize("agent", ["main", None])
def test_a_destructive_tool_is_refused_until_the_command_line_names_an_agent(capsys, tool, agent):
    # Where the schema makes agent_id optional it narrows the call: without it
    # delete_memory deletes the row whoever owns it, and check_health repairs
    # every agent's records. Leaving it out is refused, never sent on.
    assert set(AGENT_OF_DESTRUCTIVE) == {
        name for name, t in TOOLS.items() if tool_cli.destructive(t) and "agent_id" in t["inputSchema"]["properties"]
    }
    rest = AGENT_OF_DESTRUCTIVE[tool]
    for argv in ([*rest, "--yes"], rest):
        with pytest.raises(SystemExit) as ended:
            _args(tool, *argv, agent=agent)
        assert ended.value.code == 2
        err = capsys.readouterr().err
        assert "required: --agent_id (a tool marked destructive takes no default agent id" in err
        assert '--agent_id ""' in err
    # An empty one is an answer: every agent, for a tool that takes it so.
    assert _args(tool, *rest, "--agent_id", "", agent=agent)[0]["agent_id"] == ""
    assert _args(tool, *rest, "--agent_id=", agent=agent)[0]["agent_id"] == ""
    # And the help says that it is needed, which the schema alone does not.
    with pytest.raises(SystemExit):
        _args(tool, "--help")
    help_of_agent_id = " ".join(capsys.readouterr().out.split()).split("--agent-id TEXT ")[1]
    assert help_of_agent_id.startswith("Required. ")


def test_a_tool_that_is_not_destructive_may_leave_out_an_optional_agent_id():
    # lock_memory's agent_id is optional as delete_memory's is, and nothing is lost by it.
    assert "agent_id" not in TOOLS["lock_memory"]["inputSchema"]["required"]
    assert _args("lock_memory", "12") == ({"memory_id": 12}, False)


def test_without_an_agent_id_a_tool_that_requires_one_says_how_to_give_it(capsys):
    with pytest.raises(SystemExit) as ended:
        _args("get_profile", agent=None)
    assert ended.value.code == 2
    err = capsys.readouterr().err
    assert "required: --agent_id" in err and "CPERSONA_AGENT_ID" in err


def test_help_is_built_from_the_definition_and_survives_a_percent_sign(capsys):
    tool = {
        "name": "t",
        "description": "Does 100% of it.",
        "inputSchema": {
            "type": "object",
            "properties": {"q": {"type": "string", "description": "the 50% part"}, "n": {"type": "integer", "default": 5}},
            "required": ["q"],
        },
        "annotations": {"destructiveHint": True},
    }
    with pytest.raises(SystemExit) as ended:
        tool_cli.tool_arguments(tool, ["--help"])
    assert ended.value.code == 0
    out = capsys.readouterr().out
    assert "Does 100% of it." in out and "Required. the 50% part" in out and "Default: 5." in out
    assert "--q TEXT" in out and "--n INT" in out
    assert "runs only with --yes" in out


def test_help_shows_choices_defaults_and_types_as_the_definition_has_them(capsys):
    properties = {
        "tone": {"type": "string", "enum": ["丁寧", "plain"], "default": "丁寧"},
        "any": {},
        "either": {"type": ["string", "integer"]},
    }
    with pytest.raises(SystemExit) as ended:
        tool_cli.tool_arguments(_defined(properties, required=[]), ["--help"])
    assert ended.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    assert '--tone TEXT One of: "丁寧", "plain". Default: "丁寧".' in out
    # No one type to name.
    assert "--any VALUE" in out and "--either VALUE" in out


# --- the conversation ------------------------------------------------------------


class _Server:
    """A stand-in for the server's MCP endpoint: what it was sent, and its tools."""

    def __init__(self, tools=None, result=None, pages=1):
        self.sent: list[dict] = []
        self.tools = list((tools or TOOLS).values())
        self.result = result if result is not None else {"content": [{"type": "text", "text": "{}"}], "isError": False}
        self.pages = pages

    def __call__(self, message: dict) -> list[dict]:
        self.sent.append(message)
        if "id" not in message:
            return []
        method = message["method"]
        if method == "initialize":
            result = {"protocolVersion": tool_cli.PROTOCOL_VERSION, "capabilities": {}}
        elif method == "tools/list":
            page = int(message["params"].get("cursor") or 0)
            size = -(-len(self.tools) // self.pages)
            result = {"tools": self.tools[page * size : (page + 1) * size]}
            if page + 1 < self.pages:
                result["nextCursor"] = str(page + 1)
        else:
            result = self.result
        # An answer to another request first: only the one with this id is taken.
        return [{"jsonrpc": "2.0", "id": -1, "result": {}}, {"jsonrpc": "2.0", "id": message["id"], "result": result}]

    def methods(self) -> list[str]:
        return [m["method"] for m in self.sent]


@pytest.fixture
def stand_in(monkeypatch):
    holder = {"server": _Server(), "remote": []}

    @contextlib.contextmanager
    def connected(remote, environ=None, name="", without_service=False):
        holder["remote"].append(remote)
        session = tool_cli.Session(holder["server"])
        session.initialize()
        yield session

    monkeypatch.setattr(tool_cli, "connected", connected)
    for name in ("CLAUDE_PLUGIN_OPTION_AGENT_ID", "CPERSONA_AGENT_ID"):
        monkeypatch.delenv(name, raising=False)
    return holder


def test_a_call_is_initialize_then_the_list_then_the_call_and_prints_the_result_unchanged(stand_in, capsys):
    result = {"content": [{"type": "text", "text": '{"ok": true, "記憶": 1}'}], "isError": False, "structuredContent": {"a": 1}}
    stand_in["server"].result = result
    assert tool_cli.call_tool(["reconstruct", "q", "--agent_id", "a"]) == 0
    server_ = stand_in["server"]
    assert server_.methods() == ["initialize", "notifications/initialized", "tools/list", "tools/call"]
    assert server_.sent[0]["params"]["protocolVersion"] == tool_cli.PROTOCOL_VERSION
    assert server_.sent[-1]["params"] == {"name": "reconstruct", "arguments": {"query": "q", "agent_id": "a"}}
    out = capsys.readouterr().out
    assert json.loads(out) == result and "記憶" in out
    assert stand_in["remote"] == [False]


def test_help_ends_the_command_with_0_and_calls_nothing(stand_in, capsys):
    assert tool_cli.call_tool(["reconstruct", "--help"]) == 0
    assert capsys.readouterr().out.startswith("usage: cpersona reconstruct")
    assert stand_in["server"].methods()[-1] == "tools/list"
    assert tool_cli.list_tools(["--help"]) == 0
    assert capsys.readouterr().out.startswith("usage: cpersona tools")
    assert len(stand_in["remote"]) == 1


def test_the_result_is_printed_as_utf_8_whatever_the_console_s_code_page():
    import io

    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    tool_cli._write('{"text": "記憶"}', console)
    assert console.buffer.getvalue() == '{"text": "記憶"}\n'.encode("utf-8")
    plain = io.StringIO()
    tool_cli._write("no buffer", plain)
    assert plain.getvalue() == "no buffer\n"


def test_a_result_marked_as_an_error_is_printed_and_ends_the_command_with_1(stand_in, capsys):
    stand_in["server"].result = {"content": [{"type": "text", "text": "boom"}], "isError": True}
    assert tool_cli.call_tool(["reconstruct", "q", "--agent_id", "a"]) == 1
    assert json.loads(capsys.readouterr().out)["isError"] is True


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ('{"ok": false, "error": "Memory 9999 not found"}', 1),
        ('{"ok": false, "result": "rejected", "reason": "empty"}', 1),
        # The outermost dispatch answers an unknown tool or an escaped exception so.
        ('{"error": "boom"}', 1),
        ('{"ok": true, "deleted_id": 3}', 0),
        # A read answers without ok; a skipped store is not a failure.
        ('{"count": 0, "memories": []}', 0),
        ('{"ok": true, "result": "skipped", "persisted": false}', 0),
        # Only false says that it failed.
        ('{"ok": 0}', 0),
        ("not json", 0),
        ('["error"]', 0),
    ],
)
def test_a_tool_that_answers_it_failed_ends_the_command_with_1(stand_in, capsys, text, code):
    stand_in["server"].result = {"content": [{"type": "text", "text": text}], "isError": False}
    assert tool_cli.call_tool(["reconstruct", "q", "--agent_id", "a"]) == code
    # Printed unchanged either way.
    assert json.loads(capsys.readouterr().out)["content"][0]["text"] == text


@pytest.mark.parametrize(("unanswered", "code"), [("initialize", 2), ("tools/list", 2), ("tools/call", 1)])
def test_a_server_that_stops_answering_ends_the_command_with_2_until_the_tool_is_called(stand_in, capsys, unanswered, code):
    # 2 says that the tool did not run; a call that got no answer may have.
    class Silent(_Server):
        def __call__(self, message):
            answers = super().__call__(message)
            return [] if message["method"] == unanswered else answers

    stand_in["server"] = Silent()
    assert tool_cli.call_tool(["reconstruct", "q", "--agent_id", "a"]) == code
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"cpersona reconstruct: the server sent no answer to {unanswered}\n"
    assert ("tools/call" in stand_in["server"].methods()) is (code == 1)


def test_only_a_single_text_answer_is_read_for_a_failure():
    text = {"type": "text", "text": '{"ok": false}'}
    assert tool_cli.failed({"content": [text]}) is True
    assert tool_cli.failed({"content": [text, text]}) is False
    for kind in ("image", "video"):
        assert tool_cli.failed({"content": [{"type": kind, "text": '{"ok": false}'}]}) is False
    for item in ("text", {"type": "text"}, {"type": "text", "text": {"ok": False}}):
        assert tool_cli.failed({"content": [item]}) is False
    assert tool_cli.failed({"content": []}) is False and tool_cli.failed({}) is False
    # As a result arrives: read from JSON, its strings are equal to the literals, not the same objects.
    assert tool_cli.failed(json.loads('{"content": [{"type": "text", "text": "{\\"ok\\": false}"}]}')) is True


def test_a_destructive_tool_without_yes_is_not_called_and_says_what_it_would_have_done(stand_in, capsys):
    assert tool_cli.call_tool(["delete_memory", "12", "--agent_id", "a"]) == 2
    assert "tools/call" not in stand_in["server"].methods()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cpersona delete_memory: not run" in captured.err
    assert '{"agent_id": "a", "memory_id": 12}' in captured.err

    assert tool_cli.call_tool(["delete_memory", "12", "--agent_id", "a", "--yes"]) == 0
    assert stand_in["server"].sent[-1]["params"] == {"name": "delete_memory", "arguments": {"agent_id": "a", "memory_id": 12}}


def test_what_a_destructive_tool_would_have_been_called_with_is_shown_by_name_and_as_written(stand_in, capsys):
    properties = {"note": {"type": "string"}, "keep": {"type": "integer"}}
    stand_in["server"].tools = [_defined(properties, required=["note"]) | {"annotations": {"destructiveHint": True}}]
    assert tool_cli.call_tool(["t", "記憶", "--keep", "2"]) == 2
    assert capsys.readouterr().err.endswith('called with: {"keep": 2, "note": "記憶"}\n')


def test_a_destructive_tool_without_an_agent_is_not_called_whatever_the_default(stand_in, monkeypatch, capsys):
    monkeypatch.setenv("CPERSONA_AGENT_ID", "main")
    for argv in (["delete_memory", "1", "--yes"], ["check_health", "--fix", "--yes"]):
        assert tool_cli.call_tool(argv) == 2
        assert "required: --agent_id" in capsys.readouterr().err
    assert "tools/call" not in stand_in["server"].methods()
    assert tool_cli.call_tool(["check_health", "--agent_id", "", "--yes"]) == 0
    assert stand_in["server"].sent[-1]["params"] == {"name": "check_health", "arguments": {"agent_id": ""}}


def test_remote_is_chosen_before_the_list_is_read(stand_in):
    assert tool_cli.call_tool(["reconstruct", "q", "--agent_id", "a", "--remote"]) == 0
    # A value that is the word itself does not count once `--` ends the options.
    assert tool_cli.call_tool(["reconstruct", "--agent_id", "a", "--", "--remote"]) == 0
    assert stand_in["remote"] == [True, False]
    assert stand_in["server"].sent[-1]["params"]["arguments"]["query"] == "--remote"


def test_an_unknown_tool_is_refused_with_the_names_close_to_it(stand_in, capsys):
    assert tool_cli.call_tool(["reconstuct", "q"]) == 2
    err = capsys.readouterr().err
    assert "reconstuct is not a command or a tool" in err and "Did you mean reconstruct" in err
    assert "tools/call" not in stand_in["server"].methods()
    # Three tools at most, as difflib ranks them.
    stand_in["server"].tools = [{"name": n} for n in ("list_a", "list_b", "list_c", "list_d")]
    assert tool_cli.call_tool(["list_"]) == 2
    assert "Did you mean list_d, list_c, list_b?" in capsys.readouterr().err


def test_a_word_that_cannot_be_a_tool_is_refused_without_reaching_the_service(stand_in, capsys):
    assert tool_cli.call_tool(["what did we decide"]) == 2
    assert stand_in["remote"] == []
    assert "is not a command or a tool" in capsys.readouterr().err


def test_a_mistyped_command_is_named_whether_or_not_the_tools_could_be_read(stand_in, monkeypatch, capsys):
    reached = tool_cli.connected
    assert tool_cli.call_tool(["dashbord"]) == 2
    assert "Did you mean dashboard, open_dashboard?" in capsys.readouterr().err
    assert tool_cli.call_tool(["tool"]) == 2
    assert "Did you mean tools?" in capsys.readouterr().err

    @contextlib.contextmanager
    def no_store(*args, **kwargs):
        raise tool_cli.CommandError("which store? ...", 2)
        yield

    monkeypatch.setattr(tool_cli, "connected", no_store)
    assert tool_cli.call_tool(["dashbord"]) == 2
    assert capsys.readouterr().err == "cpersona dashbord: which store? ... If you meant a command: cpersona dashboard.\n"
    # A word close to no command is told only why it was not run.
    assert tool_cli.call_tool(["reconstruct", "q"]) == 2
    assert capsys.readouterr().err == "cpersona reconstruct: which store? ...\n"

    # Once the tools are read, a word that is one is no mistyped command, however close.
    monkeypatch.setattr(tool_cli, "connected", reached)
    stand_in["server"].tools = [{"name": "servise", "annotations": {}}]

    def refused(self, name, arguments):
        raise tool_cli.RpcError("the server refused tools/call: no")

    monkeypatch.setattr(tool_cli.Session, "call", refused)
    assert tool_cli.call_tool(["servise"], {}) == 1
    assert capsys.readouterr().err == "cpersona servise: the server refused tools/call: no\n"


def test_no_more_than_two_commands_are_named_for_a_mistyped_one(stand_in, monkeypatch, capsys):
    monkeypatch.setattr(entry, "SUBCOMMANDS", dict.fromkeys(("list_a", "list_b", "list_c")))
    assert tool_cli.call_tool(["list_"]) == 2
    assert "Did you mean list_c, list_b? " in capsys.readouterr().err


def test_the_tool_list_names_every_tool_and_marks_the_ones_that_need_yes(stand_in, capsys):
    stand_in["server"].pages = 3
    assert tool_cli.list_tools([]) == 0
    lines = capsys.readouterr().out.splitlines()
    rows = {line.split()[0]: line for line in lines if line and not line.startswith("`")}
    assert set(rows) == set(TOOLS)
    assert "[--yes]" in rows["delete_memory"] and "[--yes]" not in rows["reconstruct"]
    assert stand_in["server"].methods().count("tools/list") == 3


def test_a_tool_is_listed_with_the_first_sentence_of_its_description(stand_in, capsys):
    stand_in["server"].tools = [
        {"name": "one", "description": "Reads a thing.  It does more\nthan that.", "annotations": {}},
        {"name": "two_long", "annotations": {"destructiveHint": True}},
        # Not tools: left out rather than taken for one.
        "junk",
        {"name": 3},
    ]
    assert tool_cli.list_tools([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == ["one       Reads a thing.", "two_long  [--yes] "]
    # A server with no tools: only what the list ends with.
    stand_in["server"].tools = []
    assert tool_cli.list_tools([]) == 0
    assert capsys.readouterr().out.splitlines() == lines[2:]


def test_the_tool_list_takes_no_abbreviated_option_and_reports_a_failure(monkeypatch, capsys):
    monkeypatch.setattr(tool_cli, "connected", lambda *a, **k: pytest.fail("connected"))
    assert tool_cli.list_tools(["--rem"]) == 2
    assert "unrecognized arguments: --rem" in capsys.readouterr().err

    @contextlib.contextmanager
    def unreachable(*args, **kwargs):
        raise tool_cli.CommandError("no service", 1)
        yield

    monkeypatch.setattr(tool_cli, "connected", unreachable)
    assert tool_cli.list_tools([]) == 1
    assert capsys.readouterr().err == "cpersona tools: no service\n"


def test_a_json_rpc_error_is_a_failure_with_its_reason():
    def send(message):
        return [{"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32602, "message": "bad params"}}]

    with pytest.raises(tool_cli.RpcError, match="bad params"):
        tool_cli.Session(send).request("tools/call")
    # In the server's words, whatever their language.
    refusal = {"code": -32602, "message": "引数が違います"}
    with pytest.raises(tool_cli.RpcError, match="引数が違います"):
        tool_cli.Session(lambda m: [{"jsonrpc": "2.0", "id": m["id"], "error": refusal}]).request("tools/call")
    with pytest.raises(tool_cli.CommandError, match="no answer"):
        tool_cli.Session(lambda m: [{"jsonrpc": "2.0", "id": 99, "result": {}}]).request("tools/list")


def test_each_request_is_numbered_and_its_answer_known_by_that_number_however_long_the_conversation():
    asked = []

    def send(message):
        asked.append(message["id"])
        # Read from JSON, as an answer is: an equal number, not the same object.
        return json.loads(json.dumps([{"jsonrpc": "2.0", "id": message["id"], "result": {"to": message["id"]}}]))

    session = tool_cli.Session(send)
    assert [session.request("tools/list")["to"] for _ in range(300)] == list(range(1, 301)) == asked


# --- reaching the service ---------------------------------------------------------


def _sender(monkeypatch, handler, addresses, *, local):
    """A sender whose HTTP goes to ``handler``, connecting to each of ``addresses`` in turn."""
    asked = []

    def connect():
        asked.append(addresses[len(asked)])
        return asked[-1]

    sender = tool_cli._Sender(connect, {"X-Test": "1"}, local=local)
    sender._client.close()
    sender._client = httpx.Client(transport=httpx.MockTransport(handler))
    return sender, asked


def _answer(request):
    body = json.loads(request.content)
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"to": str(request.url)}})


#: How a message is not taken before anything of it was sent.
UNSENT = {"connect": httpx.ConnectError, "connect in time": httpx.ConnectTimeout}


@pytest.mark.parametrize("failure", [*UNSENT, 503, 401])
def test_a_local_message_the_service_did_not_take_goes_once_to_the_service_found_again(monkeypatch, failure):
    def handler(request):
        if request.url.host == "first":
            if failure in UNSENT:
                raise UNSENT[failure]("refused", request=request)
            return httpx.Response(failure)
        assert request.headers["authorization"] == "Bearer t2" and request.headers["x-test"] == "1"
        return _answer(request)

    sender, asked = _sender(monkeypatch, handler, [("http://first/mcp/", "t1"), ("http://second/mcp/", "t2")], local=True)
    assert tool_cli.Session(sender).request("tools/list") == {"to": "http://second/mcp/"}
    assert len(asked) == 2


@pytest.mark.parametrize("failure", [*UNSENT, 503])
def test_a_remote_message_is_sent_once(monkeypatch, failure):
    sent = []

    def handler(request):
        sent.append(request)
        if failure in UNSENT:
            raise UNSENT[failure]("refused", request=request)
        return httpx.Response(failure, text="unavailable")

    sender, asked = _sender(monkeypatch, handler, [("https://remote/mcp/", "tok"), ("https://other/mcp/", "x")], local=False)
    with pytest.raises(tool_cli.CommandError):
        tool_cli.Session(sender).request("tools/call")
    assert len(sent) == 1 and len(asked) == 1


def _answered(monkeypatch, method, response):
    """What ``method`` brings back from a server that gives ``response`` to every message."""
    sender, _ = _sender(monkeypatch, lambda request: response, [("https://remote/mcp/", "tok")], local=False)
    message = {"jsonrpc": "2.0", "method": method}
    return sender(message if method.startswith("notifications/") else message | {"id": 1})


@pytest.mark.parametrize(("status", "read"), [(199, False), (200, True), (299, True), (300, False), (404, False), (500, False)])
def test_an_answer_is_read_only_with_a_status_that_says_success(monkeypatch, status, read):
    answer = {"jsonrpc": "2.0", "id": 1, "result": {}}
    if read:
        assert _answered(monkeypatch, "tools/list", httpx.Response(status, json=answer)) == [answer]
        return
    with pytest.raises(tool_cli.CommandError, match=f"the server answered HTTP {status}: ") as refused:
        _answered(monkeypatch, "tools/list", httpx.Response(status, json=answer))
    assert refused.value.code == 1


@pytest.mark.parametrize(
    ("status", "said"),
    [(502, "the server answered HTTP 502: "), (200, "the server answered with something that is not a JSON-RPC message: ")],
)
def test_a_page_in_place_of_an_answer_is_reported_with_its_first_200_characters(monkeypatch, status, said):
    page = "<p>" + "".join(chr(ord("a") + n % 26) for n in range(400))
    with pytest.raises(tool_cli.CommandError) as refused:
        _answered(monkeypatch, "tools/list", httpx.Response(status, text=f"\n  {page}"))
    assert str(refused.value) == said + page[:200] and refused.value.code == 1


def test_only_a_notification_may_be_accepted_without_an_answer(monkeypatch):
    # 202 is how a server takes a notification, whatever it writes beside it.
    accepted = httpx.Response(202, text="Accepted")
    assert _answered(monkeypatch, "notifications/initialized", accepted) == []
    # A request is owed an answer, and a page or an error is none to a notification either.
    for method, response, said in (
        ("tools/list", accepted, "not a JSON-RPC message: Accepted"),
        ("notifications/initialized", httpx.Response(200, text="Sign in"), "not a JSON-RPC message: Sign in"),
        ("notifications/initialized", httpx.Response(500, text="broken"), "HTTP 500: broken"),
    ):
        with pytest.raises(tool_cli.CommandError, match=said):
            _answered(monkeypatch, method, response)


@pytest.fixture
def sent(monkeypatch):
    """Every request a command sends, local or remote, to a server that takes it with what ``answers`` returns."""
    from cpersona._vendored_mcp_common import service_proof
    from cpersona.dashboard import client

    requests = []
    answers = {"with": _answer}

    def take(request):
        requests.append(request)
        return answers["with"](request)

    found = service.Service("key", "http://127.0.0.1:4321/mcp/", "t", 1, True)
    monkeypatch.setattr(client, "reader_for", lambda *a, **k: types.SimpleNamespace(connect=lambda **how: found))
    monkeypatch.setattr(service_proof, "ProvingTransport", lambda token: httpx.MockTransport(take))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: take(request))
    return types.SimpleNamespace(requests=requests, answers=answers)


REMOTE = {"CPERSONA_REMOTE_URL": "https://memory.example.test/mcp/", "CPERSONA_AUTH_TOKEN": "tok"}


@pytest.mark.parametrize("status", [302, 307, 308])
def test_a_redirect_is_not_followed_and_nothing_is_sent_where_it_points(sent, capsys, status):
    sent.answers["with"] = lambda request: httpx.Response(status, headers={"Location": "https://elsewhere.test/mcp/"}, text="moved")
    assert tool_cli.call_tool(["store", "a secret", "--remote"], REMOTE) == 2
    assert [str(request.url) for request in sent.requests] == ["https://memory.example.test/mcp/"]
    assert sent.requests[0].headers["authorization"] == "Bearer tok"
    assert capsys.readouterr().err == f"cpersona store: the server answered HTTP {status}: moved\n"


@pytest.mark.parametrize("remote", [False, True])
def test_a_request_waits_30_seconds_to_be_taken_and_300_for_its_answer(sent, tmp_path, remote):
    (tmp_path / "a.db").touch()
    with (tool_cli._remote_sender(REMOTE) if remote else tool_cli._local_sender({"CPERSONA_DB_PATH": str(tmp_path / "a.db")})) as sender:
        sender({"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
    (request,) = sent.requests
    assert request.extensions["timeout"] == {"connect": 30.0, "read": 300.0, "write": 30.0, "pool": 30.0}


def test_the_local_service_is_asked_for_the_full_tool_list_on_a_connection_of_each_command(monkeypatch, tmp_path):
    from cpersona.dashboard import client

    made = []

    class Recorded:
        def __init__(self, connect, headers, *, local, here=None):
            made.append((headers, local))

        def close(self):
            pass

    monkeypatch.setattr(tool_cli, "_Sender", Recorded)
    monkeypatch.setattr(client, "reader_for", lambda *a, **k: object())
    for _ in range(2):
        with tool_cli._local_sender({"CPERSONA_DB_PATH": str(tmp_path / "a.db")}):
            pass
    (first, local), (second, _) = made
    assert first[service.TOOL_SURFACE_HEADER] == "full" and local is True
    # A connection of its own: a keyless pause_persistence holds only its own command.
    assert first[service.CONNECTION_HEADER] != second[service.CONNECTION_HEADER]


def test_a_command_that_is_a_container_s_first_process_stops_the_service_before_it_exits(monkeypatch, tmp_path):
    from cpersona.dashboard import client

    class Sender:
        url, token = "http://127.0.0.1:4321/mcp/", "t"

        def __init__(self, connect, headers, *, local, here=None):
            pass

        def close(self):
            pass

    asked = []
    monkeypatch.setattr(tool_cli, "_Sender", Sender)
    monkeypatch.setattr(client, "reader_for", lambda *a, **k: object())
    monkeypatch.setattr(service, "_ask_to_stop", lambda port, token, *a: asked.append((port, token)))
    monkeypatch.setattr(service, "_ended", lambda key, wait: True)
    store = str(tmp_path / "a.db")
    for first, expected in ((False, []), (True, [(4321, "t")])):
        monkeypatch.setattr(service, "_first_process", lambda first=first: first)
        with tool_cli._local_sender({"CPERSONA_DB_PATH": store}):
            pass
        assert asked == expected
    assert tool_cli._key(store) == service.service_key(store)


def test_a_command_whose_service_stopped_goes_to_the_next_one_and_does_not_serve_itself(monkeypatch, tmp_path):
    # Its client talks to a service from the first message on.
    from cpersona._vendored_mcp_common import service_proof
    from cpersona.dashboard import client

    (tmp_path / "a.db").touch()
    offered = []

    def connect(run_here=None, start=True):
        offered.append(run_here is not None)
        return service.Service("key", f"http://127.0.0.1:{4320 + len(offered)}/mcp/", "t", 1, True)

    def handler(request):
        if request.url.port == 4321:
            raise httpx.ConnectError("refused", request=request)
        return _answer(request)

    monkeypatch.setattr(client, "reader_for", lambda *a, **k: types.SimpleNamespace(connect=connect))
    monkeypatch.setattr(service_proof, "ProvingTransport", lambda token: httpx.MockTransport(handler))
    with tool_cli._local_sender({"CPERSONA_DB_PATH": str(tmp_path / "a.db")}, "store") as sender:
        assert sender({"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
    assert offered == [True, False]


@pytest.mark.parametrize("why", [service.ServiceError("no such table"), OSError("no working directory")])
def test_a_store_of_the_command_s_own_that_does_not_open_ends_it_with_2(monkeypatch, capsys, why):
    from cpersona import in_process

    def start(self, environ):
        raise why

    monkeypatch.setattr(in_process.InProcess, "start", start)
    assert tool_cli.call_tool(["store", "x", "--agent_id", "a"], {"CPERSONA_DB_PATH": ":memory:"}) == 2
    assert capsys.readouterr().err == f"cpersona store: {why}\n"


@pytest.mark.parametrize(
    "argv,asked", [(["--no-service"], True), (["--", "--no-service"], False), (["--no-service", "--", "x"], True), ([], False)]
)
def test_the_option_is_one_before_the_end_of_options_only(argv, asked):
    assert tool_cli._no_service_asked(argv) is asked


@pytest.mark.parametrize("why", [None, "it did not start"])
def test_no_service_ends_none_and_waits_for_the_model_before_the_store_is_held(monkeypatch, tmp_path, capsys, why):
    from cpersona import in_process
    from cpersona.dashboard import client

    (tmp_path / "a.db").touch()
    did = []

    class Here:
        running, token = True, "t"

        def model_answers(self):
            did.append("answers")

        def close(self):
            pass

    def connect(run_here=None, start=True):
        did.append(("held" if run_here else "looked", start))

    monkeypatch.setattr(in_process, "InProcess", Here)
    monkeypatch.setattr(in_process, "wait_for_model", lambda environ: did.append("waited") or why)
    monkeypatch.setattr(client, "reader_for", lambda *a, **k: types.SimpleNamespace(connect=connect, environ={}))
    environ = {"CPERSONA_DB_PATH": str(tmp_path / "a.db")}
    with tool_cli._local_sender(environ, "store", without_service=True):
        pass
    # Where there is no model to wait for, the held store does not wait for one again.
    assert did == [("looked", False), "waited", ("held", False), *([] if why else ["answers"])]
    assert ("only the words of memories are used now: it did not start" in capsys.readouterr().err) is bool(why)
    did.clear()
    with tool_cli._local_sender(environ, "store"):
        pass
    assert did == [("held", True)]


def test_a_command_stopped_while_it_waits_for_the_model_closes_its_store(monkeypatch, tmp_path):
    from cpersona import in_process
    from cpersona.dashboard import client

    (tmp_path / "a.db").touch()
    closed = []

    class Here:
        running, token = True, "t"

        def model_answers(self):
            raise KeyboardInterrupt

        def close(self):
            closed.append(True)

    monkeypatch.setattr(in_process, "InProcess", Here)
    monkeypatch.setattr(in_process, "wait_for_model", lambda environ: None)
    monkeypatch.setattr(client, "reader_for", lambda *a, **k: types.SimpleNamespace(connect=lambda **how: None, environ={}))
    with pytest.raises(KeyboardInterrupt):
        with tool_cli._local_sender({"CPERSONA_DB_PATH": str(tmp_path / "a.db")}, "store", without_service=True):
            pytest.fail("reached")
    assert closed


@pytest.mark.skipif(os.name == "nt", reason="Windows does not let a process remove its working directory")
def test_a_store_found_before_the_working_directory_went_is_still_reached(sent, monkeypatch, tmp_path):
    # The service's key is read from the path only to stop it at the end; without
    # a directory to resolve the path in, the call goes on.
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    with tool_cli._local_sender({"CPERSONA_DB_PATH": "a.db"}) as sender:
        assert sender({"jsonrpc": "2.0", "id": 1, "method": "tools/call"})[0]["result"] == {"to": "http://127.0.0.1:4321/mcp/"}


@pytest.mark.parametrize("lost", ["at once", "before the call"])
def test_a_store_whose_service_cannot_be_reached_ends_the_command_with_2(monkeypatch, tmp_path, capsys, lost):
    # Whether it was never reached, or stopped after the tools were read and could
    # not be found again: nothing took the call, so the tool did not run.
    from cpersona._vendored_mcp_common import service_proof
    from cpersona.dashboard import client

    (tmp_path / "a.db").touch()
    reached, taken = [], []

    def connect(*args, **kwargs):
        if lost == "at once" or reached:
            raise service.ServiceError("no service to use")
        reached.append(True)
        return service.Service("key", "http://127.0.0.1:4321/mcp/", "t", 1, True)

    def handler(request):
        message = json.loads(request.content)
        if message["method"] == "tools/call":
            raise httpx.ConnectError("refused", request=request)
        taken.append(message["method"])
        if "id" not in message:
            return httpx.Response(202)
        result = {"tools": list(TOOLS.values())} if message["method"] == "tools/list" else {}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    monkeypatch.setattr(client, "reader_for", lambda *a, **k: types.SimpleNamespace(connect=connect))
    monkeypatch.setattr(service_proof, "ProvingTransport", lambda token: httpx.MockTransport(handler))
    environ = {"CPERSONA_DB_PATH": str(tmp_path / "a.db")}

    assert tool_cli.call_tool(["store", "y", "--agent_id", "a"], environ) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "cpersona store: no service to use\n"
    assert taken == ([] if lost == "at once" else ["initialize", "notifications/initialized", "tools/list"])
    if lost == "at once":
        assert tool_cli.list_tools([], environ) == 2


def test_a_remote_server_is_asked_for_the_full_tool_list_with_its_token(monkeypatch):
    made = []

    class Recorded:
        def __init__(self, connect, headers, *, local, here=None):
            made.append((connect(), headers, local))

        def close(self):
            pass

    monkeypatch.setattr(tool_cli, "_Sender", Recorded)
    environ = {"CPERSONA_REMOTE_URL": " https://memory.example.test/mcp/ ", "CPERSONA_AUTH_TOKEN": "tok"}
    with tool_cli._remote_sender(environ):
        pass
    ((address, headers, local),) = made
    assert address == ("https://memory.example.test/mcp/", "tok") and local is False
    assert headers == {service.TOOL_SURFACE_HEADER: "full"}


def test_remote_needs_an_https_address_and_sends_nothing_otherwise(monkeypatch, capsys):
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("sent"))
    for url, said in (("", "CPERSONA_REMOTE_URL is not set"), ("http://example.test/mcp/", "https")):
        environ = {"CPERSONA_REMOTE_URL": url, "CPERSONA_AUTH_TOKEN": "secret-token"}
        with pytest.raises(tool_cli.CommandError) as refused:
            with tool_cli.connected(True, environ):
                pass
        assert said in str(refused.value) and refused.value.code == 2
        assert "secret-token" not in str(refused.value)


def test_the_store_is_the_one_named_else_the_only_one_known(monkeypatch, tmp_path):
    notes = tmp_path / "stores.json"
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(notes))
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    a.touch()
    b.touch()
    assert tool_cli._store({"CPERSONA_DB_PATH": "/named.db"}) == "/named.db"
    with pytest.raises(tool_cli.CommandError, match="none") as none:
        tool_cli._store({})
    assert none.value.code == 2
    notes.write_text(json.dumps({"stores": [{"path": str(a), "last_used": "2026-01-02"}]}))
    assert tool_cli._store({}) == str(a)
    notes.write_text(json.dumps({"stores": [{"path": str(a), "last_used": "2026-01-02"}, {"path": str(b), "last_used": "2026-01-03"}]}))
    with pytest.raises(tool_cli.CommandError, match="which store") as several:
        tool_cli._store({})
    # Several: named, never the one used last.
    assert str(a) in str(several.value) and str(b) in str(several.value)


# --- the command's other words ----------------------------------------------------


@pytest.mark.parametrize("word", ["--help", "-h", "help"])
def test_help_answers_and_starts_nothing(monkeypatch, capsys, word):
    monkeypatch.setattr(sys, "argv", ["cpersona", word])
    monkeypatch.setattr(service, "run_relay", lambda: pytest.fail("relayed"))
    monkeypatch.setattr(tool_cli, "connected", lambda *a, **k: pytest.fail("connected"))
    with pytest.raises(SystemExit) as ended:
        entry.run()
    assert ended.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: cpersona") and all(f"\n  {name}" in out for name in entry.SUBCOMMANDS)


@pytest.mark.parametrize(
    ("argv", "said"),
    [(["--version"], "unknown option --version"), (["two words"], "is not a command or a tool")],
)
def test_a_word_that_is_neither_a_command_nor_a_tool_no_longer_starts_a_server(monkeypatch, capsys, argv, said):
    monkeypatch.setattr(sys, "argv", ["cpersona", *argv])
    monkeypatch.setattr(service, "run_relay", lambda: pytest.fail("relayed"))
    monkeypatch.setattr(server, "serve", lambda: pytest.fail("served"))
    with pytest.raises(SystemExit) as ended:
        entry.run()
    assert ended.value.code == 2
    assert said in capsys.readouterr().err


def test_stdio_serves_a_client_as_no_word_does(monkeypatch):
    # An MCP client's entry can hold it: refused, that client has no memory.
    relayed = []
    monkeypatch.setattr(service, "run_relay", lambda: relayed.append(1))
    monkeypatch.setattr(server, "serve", lambda: pytest.fail("served over HTTP"))
    monkeypatch.setattr(tool_cli, "call_tool", lambda argv: pytest.fail("taken for a tool"))
    monkeypatch.setenv("CPERSONA_TRANSPORT", "streamable-http")
    monkeypatch.setattr(sys, "argv", ["cpersona", "stdio"])
    with pytest.raises(SystemExit) as ended:
        entry.run()
    assert not ended.value.code and relayed == [1]


def test_stdio_takes_no_arguments(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["cpersona", "stdio", "--db", "x.db"])
    monkeypatch.setattr(service, "run_relay", lambda: pytest.fail("relayed"))
    with pytest.raises(SystemExit) as ended:
        entry.run()
    assert ended.value.code == 2 and "'--db'" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [[], ["stdio"]])
def test_a_relay_told_to_stop_ends_at_once_with_its_code(monkeypatch, argv):
    def told():
        raise service.ToldToStop(143)

    ended = []
    monkeypatch.setattr(service, "run_relay", told)
    monkeypatch.setattr(entry.os, "_exit", ended.append)
    monkeypatch.delenv("CPERSONA_TRANSPORT", raising=False)
    monkeypatch.setattr(sys, "argv", ["cpersona", *argv])
    if argv:
        with pytest.raises(SystemExit):
            entry.run()
    else:
        entry.run()
    assert ended == [143]


def test_a_tool_word_goes_to_the_tool_command(monkeypatch):
    called = []
    monkeypatch.setattr(sys, "argv", ["cpersona", "reconstruct", "q"])
    monkeypatch.setattr(tool_cli, "call_tool", lambda argv: called.append(argv) or 0)
    monkeypatch.setattr(service, "run_relay", lambda: pytest.fail("relayed"))
    with pytest.raises(SystemExit):
        entry.run()
    assert called == [["reconstruct", "q"]]


# --- against a real service -------------------------------------------------------


@pytest.fixture
def real(tmp_path, monkeypatch):
    """The environment of a terminal whose store is tmp_path/a.db; the services it
    starts are stopped at the end."""
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path / "svc"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(service.SETTING_PREFIXES)}
    env |= {
        "HOME": str(tmp_path / "home"),
        "CPERSONA_SERVICE_DIR": str(tmp_path / "svc"),
        "CPERSONA_DB_PATH": str(tmp_path / "a.db"),
        "CPERSONA_DASHBOARD_STORES_PATH": str(tmp_path / "stores.json"),
        "EMBEDDING_MODE": "none",
        "CPERSONA_UPDATE_CHECK": "false",
    }
    yield env
    service.stop()


def _open(env) -> None:
    """Open the store as its MCP client's relay does: the service starts with the
    client's settings and notes them, for a terminal to find."""
    service.ensure(env)
    deadline = time.monotonic() + 10
    while '"settings"' not in _read(env["CPERSONA_DASHBOARD_STORES_PATH"]) and time.monotonic() < deadline:
        time.sleep(0.1)


def _run(env, *argv, **extra):
    done = subprocess.run(
        [sys.executable, "-m", "cpersona", *argv],
        env=env | extra,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    return done


def _text(done) -> dict:
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(json.loads(done.stdout)["content"][0]["text"])


def test_the_command_against_a_real_service(real):
    _open(real)
    # The store is new, so a client that asks for nothing is shown the default
    # list (the gateways): every tool by its name is shown only to one that asks.
    listed = _run(real, "tools")
    assert listed.returncode == 0, listed.stderr[-2000:]
    names = {line.split()[0] for line in listed.stdout.splitlines() if line and not line.startswith("`")}
    assert {"list_memories", "delete_memory", "reconstruct", "check_update"} <= names
    assert "read_ops" not in names

    stored = _text(_run(real, "store", "the cat sat on the mat", "--agent_id", "a"))
    assert stored["result"] == "stored"
    row = stored["id"]
    assert _text(_run(real, "list_memories", CPERSONA_AGENT_ID="a"))["count"] == 1

    refused = _run(real, "delete_memory", str(row), "--agent_id", "a")
    assert refused.returncode == 2 and refused.stdout == ""
    assert f'"memory_id": {row}' in refused.stderr
    assert _text(_run(real, "list_memories", "--agent_id", "a"))["count"] == 1

    # Another agent's terminal, which names no agent: the row is not its own.
    unnamed = _run(real, "delete_memory", str(row), "--yes", CPERSONA_AGENT_ID="b")
    assert unnamed.returncode == 2 and "required: --agent_id" in unnamed.stderr
    assert _text(_run(real, "list_memories", "--agent_id", "a"))["count"] == 1

    assert _text(_run(real, "delete_memory", str(row), "--agent_id", "a", "--yes"))["deleted_id"] == row
    assert _text(_run(real, "list_memories", "--agent_id", "a"))["count"] == 0

    # Each command is a connection of its own: a pause without a session key
    # holds the command that asked for it, not the next one.
    assert _text(_run(real, "pause_persistence"))["paused"] is True
    assert _text(_run(real, "store", "after a keyless pause", "--agent_id", "a"))["result"] == "stored"

    # A tool's answer that it failed ends the command with 1, printed as it came.
    missing = _run(real, "delete_memory", "999999", "--agent_id", "a", "--yes")
    assert missing.returncode == 1 and json.loads(json.loads(missing.stdout)["content"][0]["text"])["ok"] is False


def test_nothing_for_the_local_service_goes_through_a_proxy_the_terminal_names(real):
    _open(real)
    with socket.create_server(("127.0.0.1", 0)) as proxy:
        address = f"http://127.0.0.1:{proxy.getsockname()[1]}"
        named = {name: address for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")}
        assert _text(_run(real | {"NO_PROXY": "", "no_proxy": ""}, "store", "kept here", "--agent_id", "a", **named))["result"] == "stored"
        # Whatever connected while the command ran is waiting to be accepted.
        proxy.setblocking(False)
        with pytest.raises(BlockingIOError):
            proxy.accept()


def test_the_default_agent_id_is_not_a_setting_of_the_store():
    # A terminal that sets it, as the command reads it, would otherwise start the
    # store's service with it and have every client that does not set it refused.
    env = {"CPERSONA_DB_PATH": "/a.db", "CPERSONA_AGENT_ID": "a", "CPERSONA_MAX_MEMORIES": "5"}
    assert set(service.store_settings(env)) == {"CPERSONA_DB_PATH", "CPERSONA_MAX_MEMORIES"}


def test_a_command_with_an_agent_id_set_leaves_the_service_to_every_client(real):
    _open(real)
    service.stop()
    # The command starts the stopped service again, with the noted settings and
    # whatever else its terminal carries.
    _text(_run(real, "store", "first", "--agent_id", "a", CPERSONA_AGENT_ID="a"))
    # The relay of a client that does not set it finds that service, not a refusal.
    without = {k: v for k, v in real.items() if k != "CPERSONA_AGENT_ID"}
    service.ensure(without)


def test_a_terminal_without_the_store_s_settings_uses_the_service_its_clients_ran(real):
    # The store's client started the service with these settings, and it noted them.
    _open(real)
    _text(_run(real, "store", "noted", "--agent_id", "a"))
    # A terminal with none of them, and no store named: the only store known, through
    # the service its clients run. With this terminal's own settings it would be refused.
    bare = {k: v for k, v in real.items() if k not in ("CPERSONA_DB_PATH", "EMBEDDING_MODE")}
    bare["CPERSONA_MAX_MEMORIES"] = "7"
    assert _text(_run(bare, "list_memories", "--agent_id", "a"))["count"] == 1


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


@pytest.mark.parametrize("noted", ["path only", "no row", "no file"])
def test_a_store_whose_settings_are_not_noted_is_refused_and_nothing_is_started(real, monkeypatch, capsys, noted):
    # A server of the HTTP transport notes its store's path and not its settings
    # (so did 2.6.16 to 2.7.0a1): a service started from a terminal would run on
    # the terminal's settings beside it and refuse the store's clients afterwards.
    from cpersona import known_stores

    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", real["CPERSONA_DASHBOARD_STORES_PATH"])
    store = os.path.join(os.path.dirname(real["CPERSONA_DB_PATH"]), "typo", "new.db")
    if noted != "no file":
        store = real["CPERSONA_DB_PATH"]
        open(store, "wb").close()
    if noted == "path only":
        known_stores.remember(store, None)
        assert known_stores.known() and known_stores.settings_of(store) is None
    env = real | {"CPERSONA_DB_PATH": store}
    for argv in (["list_memories", "--agent_id", "a"], ["nosuchtool"]):
        assert tool_cli.call_tool(argv, env) == 2
        err = capsys.readouterr().err
        assert ("there is no store at" if noted == "no file" else "Open the store once from the client") in err
        # The other reason nothing is noted, which opening the store again does not change.
        assert ("CPERSONA_DASHBOARD_STORES=false" in err) is (noted != "no file")
    assert tool_cli.list_tools([], env) == 2
    # No service was started, and a mistyped path is left as nothing.
    assert service.known_services() == []
    if noted == "no file":
        assert not os.path.exists(os.path.dirname(store))
        assert not os.path.exists(real["CPERSONA_SERVICE_DIR"])


def test_a_store_whose_clients_turn_the_notes_off_is_reached_while_its_service_runs(real, monkeypatch, capsys):
    # CPERSONA_DASHBOARD_STORES=false notes no settings however often the client
    # opens the store. The service that client runs is used as it is, whatever
    # this terminal's settings; once it has stopped, none is started here.
    running = service.ensure(real | {"CPERSONA_DASHBOARD_STORES": "false", "CPERSONA_MAX_MEMORIES": "7"})
    terminal = real | {"CPERSONA_MAX_MEMORIES": "9"}
    assert _text(_run(terminal, "store", "unnoted", "--agent_id", "a"))["result"] == "stored"
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", real["CPERSONA_DASHBOARD_STORES_PATH"])
    assert tool_cli.call_tool(["list_memories", "--agent_id", "a"], terminal) == 0
    assert json.loads(json.loads(capsys.readouterr().out)["content"][0]["text"])["count"] == 1
    assert [(row["key"], row["pid"]) for row in service.known_services()] == [(running.key, running.pid)]
    assert '"settings"' not in _read(real["CPERSONA_DASHBOARD_STORES_PATH"])

    service.stop()
    refused = _run(terminal, "list_memories", "--agent_id", "a")
    assert refused.returncode == 2 and refused.stdout == ""
    assert "CPERSONA_DASHBOARD_STORES is false, run it while that client is open" in refused.stderr
    assert service.known_services() == []


@pytest.mark.parametrize("lost", ["notes", "record"])
def test_a_command_that_cannot_reach_the_store_s_running_service_ends_with_2(real, monkeypatch, capsys, lost):
    if lost == "notes" and os.name == "nt":
        pytest.skip("Windows keeps no permission bits for others")
    _open(real)
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", real["CPERSONA_DASHBOARD_STORES_PATH"])
    monkeypatch.setattr(service, "END_WAIT_SECS", 0.0)
    ((key, pid),) = [(row["key"], row["pid"]) for row in service.known_services()]
    record = service._info_path(key)
    if lost == "notes":
        os.chmod(real["CPERSONA_DASHBOARD_STORES_PATH"], 0o644)
    else:
        os.rename(record, record + ".aside")
    try:
        assert tool_cli.call_tool(["store", "y", "--agent_id", "a"], real) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        said = "is not this user's private file" if lost == "notes" else "it has no record"
        assert captured.err.startswith("cpersona store: ") and said in captured.err
        assert tool_cli.list_tools([], real) == 2
    finally:
        if lost == "notes":
            os.chmod(real["CPERSONA_DASHBOARD_STORES_PATH"], 0o600)
        else:
            os.rename(record + ".aside", record)
    # Reached again, the same service holds nothing: the refused command ran nothing.
    capsys.readouterr()
    assert tool_cli.call_tool(["list_memories", "--agent_id", "a"], real) == 0
    assert json.loads(json.loads(capsys.readouterr().out)["content"][0]["text"])["count"] == 0
    assert [(row["key"], row["pid"]) for row in service.known_services()] == [(key, pid)]


def test_the_command_does_not_load_the_server(real):
    _open(real)
    program = (
        "import sys\n"
        "from cpersona import entry\n"
        "sys.argv = ['cpersona', 'list_memories', '--agent_id', 'a']\n"
        "try:\n"
        "    entry.run()\n"
        "finally:\n"
        "    print('server loaded' if 'cpersona.server' in sys.modules else 'server not loaded', file=sys.stderr)\n"
    )
    done = subprocess.run([sys.executable, "-c", program], env=real, capture_output=True, text=True, timeout=180)
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stderr.strip().endswith("server not loaded")


def test_a_store_named_by_no_path_is_the_command_s_own_and_ends_with_it(real):
    memory = real | {"CPERSONA_DB_PATH": ":memory:"}
    assert _text(_run(memory, "store", "only here", "--agent_id", "a"))["result"] == "stored"
    # Its own: a second command does not see the first one's store.
    assert _text(_run(memory, "list_memories", "--agent_id", "a"))["count"] == 0
    # And none was recorded as a store's service.
    assert service.known_services() == []
