"""The ``cpersona`` command: decide what this process is before importing the server.

Importing ``cpersona.server`` takes about a second (it builds the tool registry and
reads the configuration). A stdio launch that only relays to the local service
(cpersona/service.py) needs none of it, so the choice is made here, from the
arguments and the environment alone.

- ``cpersona dashboard [...]`` opens the read-only dashboard.
- ``cpersona service list|stop [KEY]`` lists or stops local services.
- ``cpersona embedding install|status|remove`` fetches the embedding model a local
  embedding service runs, once the user agrees, says whether it is there, or
  deletes it.
- ``cpersona hook session-start|prompt|compact`` runs the agent plugin's hook for
  that event with this package's Python, for a host that has no other Python to
  run the plugin's script with.
- ``cpersona import ROOT --profile NAME`` reads another system's memories and
  reports what bringing them in would carry; with ``--write`` it sends them to
  the store's local service.
- ``cpersona tools`` lists the MCP tools, and ``cpersona <tool> ...`` calls one
  without an MCP client (cpersona/tool_cli.py).
- ``cpersona --help`` says all of this; any other word that is neither a command
  nor a tool is refused with that answer. Up to 2.7.0b1 such a word was ignored,
  and the command started a stdio server that waited on the terminal.
- ``cpersona`` with no arguments, under stdio (the default transport), relays to
  the local service: the store's own, or one started for this client alone
  (cpersona/service.py, ``own_service``).
- Under any other transport it starts the server in this process, as before.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

#: Where the plugin's hook script is, in the order looked at: the copy the wheel
#: carries inside the package (pyproject.toml, force-include), then the plugin's
#: own file in a source checkout. The plugin's file is the one source; the wheel's
#: copy is made from it at build time.
HOOK_SCRIPTS = (
    Path(__file__).with_name("agent_hooks.py"),
    Path(__file__).resolve().parent.parent / "plugin" / "scripts" / "cpersona_hooks.py",
)


def hook_module():
    """The plugin's hook script, loaded; None when it is not installed."""
    script = next((path for path in HOOK_SCRIPTS if path.is_file()), None)
    if script is None:
        return None
    spec = importlib.util.spec_from_file_location("cpersona_agent_hooks", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _hook_command(args: list[str]) -> int:
    """Run the plugin's hook for the event named in ``args``.

    A hook never blocks its host: with no script to run, it adds nothing and
    exits 0, as the script itself does on input it cannot read.
    """
    module = hook_module()
    if module is None:
        print("cpersona hook: the hook script is not installed", file=sys.stderr)
        return 0
    return module.main(["cpersona hook", *args])


def _service_command(args: list[str]) -> int:
    from cpersona import service

    if args[:1] == ["list"] or not args:
        rows = service.known_services()
        print(json.dumps(rows, indent=1) if rows else "No local services recorded.")
        return 0
    if args[:1] == ["stop"]:
        asked = service.stop(args[1] if len(args) > 1 else None)
        print(f"Asked {len(asked)} service(s) to stop." if asked else "No running local service to stop.")
        return 0
    print("usage: cpersona service [list | stop [KEY]]", file=sys.stderr)
    return 2


def _dashboard_command(args: list[str]) -> int:
    from cpersona.dashboard.__main__ import main as dashboard_main

    return dashboard_main(args)


def _embedding_command(args: list[str]) -> int:
    from cpersona.embedding_model import main as embedding_main

    return embedding_main(args)


def _import_command(args: list[str]) -> int:
    from cpersona.importer.cli import main as import_main

    try:
        return import_main(args)
    except KeyboardInterrupt:
        # Python ends an interrupted program the way the terminal expects,
        # which is what stops a shell loop around it. The command has said
        # what it did, and a traceback would bury that.
        sys.tracebacklimit = 0
        raise


def _tools_command(args: list[str]) -> int:
    from cpersona import tool_cli

    return tool_cli.list_tools(args)


#: The words the command takes for itself. A tool is called by its MCP name in
#: the same place, so no tool may be named as one of these or as one of
#: HELP_WORDS (tests/test_tool_cli.py checks the server's tools).
SUBCOMMANDS = {
    "dashboard": _dashboard_command,
    "service": _service_command,
    "embedding": _embedding_command,
    "hook": _hook_command,
    "import": _import_command,
    "tools": _tools_command,
}
HELP_WORDS = ("help", "-h", "--help")

USAGE = """\
usage: cpersona [COMMAND ... | TOOL ...]

With no arguments, cpersona is the MCP server: under stdio, the default
transport, it relays its client to the store's local service.

commands:
  dashboard              open the read-only dashboard of a store
  service list|stop      list or stop the local services on this machine
  embedding ...          install, check or remove the embedding model
  hook EVENT             run the agent plugin's hook for EVENT
  import ROOT            bring in memories another tool keeps as files
  tools                  list the MCP tools; each runs as a command

  TOOL [MAIN] [--NAME VALUE ...] [--yes] [--remote]
                         call one MCP tool and print its result as JSON;
                         `cpersona TOOL --help` lists its arguments"""


def run() -> None:
    """Entry point for the ``cpersona`` console script and ``python -m cpersona``."""
    if len(sys.argv) > 1:
        word = sys.argv[1]
        if word in SUBCOMMANDS:
            sys.exit(SUBCOMMANDS[word](sys.argv[2:]))
        if word in HELP_WORDS:
            print(USAGE)
            sys.exit(0)
        if word.startswith("-"):
            print(f"cpersona: unknown option {word}\n\n{USAGE}", file=sys.stderr)
            sys.exit(2)
        from cpersona import tool_cli

        sys.exit(tool_cli.call_tool(sys.argv[1:]))
    from cpersona import service

    if os.environ.get("CPERSONA_TRANSPORT", "stdio") == "stdio":
        try:
            service.run_relay()
        except service.ToldToStop as told:
            # Not through Python's shutdown, which aborts on the input still open.
            os._exit(told.code)
        return
    from cpersona.server import serve

    serve()
