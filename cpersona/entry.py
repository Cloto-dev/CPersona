"""The ``cpersona`` command: decide what this process is before importing the server.

Importing ``cpersona.server`` takes about a second (it builds the tool registry and
reads the configuration). A stdio launch that only relays to the local service
(cpersona/service.py) needs none of it, so the choice is made here, from the
arguments and the environment alone.

- ``cpersona dashboard [...]`` opens the read-only dashboard.
- ``cpersona service list`` lists the local services; ``stop [STORE|KEY]`` stops
  them until their next use, ``hold [STORE|KEY]`` stops them and keeps them
  stopped, and ``start [STORE|KEY]`` lifts the hold and starts them.
- ``cpersona embedding install|status|remove`` fetches the embedding model a local
  embedding service runs, once the user agrees, says whether it is there, or
  deletes it; ``hold`` stops that service and keeps it stopped, and ``start``
  lifts the hold and starts it.
- ``cpersona doctor`` says how CPersona is connected on this computer: the AI apps'
  entries, their stores and services, and what is wrong with them. It only reads,
  and shows no token or address (cpersona/doctor.py).
- ``cpersona hook session-start|prompt|compact`` runs the agent plugin's hook for
  that event with this package's Python, for a host that has no other Python to
  run the plugin's script with.
- ``cpersona proxy --remote ID`` relays an AI app's stdio client to a remote server
  registered in CPersona+, which gives it the server's address and token
  (cpersona/remotes.py).
- ``cpersona import ROOT --profile NAME`` reads another system's memories and
  reports what bringing them in would carry; with ``--write`` it sends them to
  the store's local service.
- ``cpersona tools`` lists the MCP tools, and ``cpersona <tool> ...`` calls one
  without an MCP client (cpersona/tool_cli.py).
- ``cpersona init`` makes a new store once the user agrees, and ``cpersona backup``
  copies a store while it is in use (cpersona/store_cli.py).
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
import re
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


SERVICE_USAGE = "usage: cpersona service [list | stop [STORE | KEY] | hold [STORE | KEY] | start [STORE | KEY]]"

#: How ``cpersona service list`` shows a store's key: 16 hex digits. An argument of
#: that form is a key; a file with such a name is written ``./NAME``.
_KEY = re.compile(r"[0-9a-f]{16}")


def _named(name: str) -> tuple[str, str | None]:
    """The key and the store an argument names: a store's path, or the key
    ``cpersona service list`` shows, whose store is found in its record, its hold
    or the stores noted (``known_stores``); the store None when none of them names
    it. Raises ValueError for a name that is not a path (``:memory:``, ``file:``)."""
    from cpersona import known_stores, service

    if _KEY.fullmatch(name):
        store = service.store_of(name)
        if store is None:
            noted = (row["path"] for row in known_stores.known() if service.service_key(row["path"]) == name)
            store = next(noted, None)
        return name, store
    if service.own_service({"CPERSONA_DB_PATH": name}):
        raise ValueError(
            f"{name} names a store private to one client, whose service is that client's own: it is not "
            "kept stopped or started by this command, and stops when that client closes."
        )
    store = os.path.abspath(os.path.expanduser(name))
    return service.service_key(store), store


def _start_environ(store: str, key: str) -> dict[str, str] | None:
    """The environment ``cpersona service start`` starts ``store``'s service with:
    the settings its last service ran with, as the dashboard starts it
    (``known_stores.settings_of``), since a service started with a terminal's
    settings would refuse every client that comes after it. With none noted, this
    process's own when it names this same store (``CPERSONA_DB_PATH``), as an MCP
    client's environment does; otherwise None.

    Raises ``known_stores.UnusableNote`` when the list that notes them cannot be
    trusted.
    """
    from cpersona import known_stores, service
    from cpersona.dashboard.client import environ_for

    noted = known_stores.settings_of(store)
    if noted is not None:
        return environ_for(store, noted)
    # Only a store this process names: the relative default would be a guess.
    if os.environ.get("CPERSONA_DB_PATH") and not service.own_service() and service.service_key(service.store_path()) == key:
        return dict(os.environ)
    return None


def _start(key: str, store: str | None) -> int:
    """``cpersona service start`` for the store ``key`` names: 0 once its service runs."""
    from cpersona import known_stores, service

    if store is None:
        if service.release(key):
            print(
                f"The store with key {key} is no longer kept stopped, but it is not known here, so its "
                "service was not started: the first AI app that uses the store starts it. Name the store's "
                "path to start it now.",
                file=sys.stderr,
            )
        else:
            print(f"No store is known with key {key}. Name the store's path instead.", file=sys.stderr)
        return 1
    # The store's own key, should ``key`` be one an earlier version gave it.
    key = service.service_key(store)
    try:
        environ = _start_environ(store, key)
    except known_stores.UnusableNote as e:
        print(f"The CPersona service for {store} was not started: {e}", file=sys.stderr)
        return 1
    if environ is None:
        lifted = service.release(key)
        print(
            f"The CPersona service for {store} was not started: no settings are noted for it, and a service "
            "started with this terminal's settings would refuse the AI apps that use the store. "
            + ("It is no longer kept stopped, so the" if lifted else "The")
            + " first AI app that uses it starts it with its own settings.",
            file=sys.stderr,
        )
        return 1
    was_held = service.is_held(key)
    try:
        found = service.ensure(environ, any_settings=True, release=True)
    except service.ServiceError as e:
        print(f"The CPersona service for {store} did not start: {e}", file=sys.stderr)
        # ensure lifts the hold before it starts the service, so a start that fails
        # after that leaves the store no longer kept stopped, and one refused before
        # it (its lock not granted, say) leaves it held: the user is told which.
        if service.is_held(key):
            print("It is still kept stopped.", file=sys.stderr)
        elif was_held:
            print(
                "It is no longer kept stopped, so the first AI app that uses it tries to start it again.",
                file=sys.stderr,
            )
        return 1
    print(f"{'Started' if found.started else 'Already running:'} the CPersona service for {store} (pid {found.pid}).")
    return 0


def _hold(store: str) -> int:
    """``cpersona service hold`` for one store: 0 once its service has stopped."""
    from cpersona import service

    key = service.service_key(store)
    try:
        asked = service.hold(store)
    except service.ServiceError as e:
        print(e, file=sys.stderr)
        return 1
    print(
        f"{'Stopped the CPersona service for' if asked else 'No CPersona service was running for'} {store}. "
        f"It stays stopped until `cpersona service start {key}`."
    )
    return 0


def _stop_command(key: str | None, store: str | None) -> int:
    """``cpersona service stop``: 0, a service running or not."""
    from cpersona import service

    asked = service.stop(key)
    print(f"Asked {len(asked)} service(s) to stop." if asked else "No running local service to stop.")
    return 0


def _hold_command(key: str | None, store: str | None) -> int:
    """``cpersona service hold``: 0 once every store it names is kept stopped and its service has stopped."""
    from cpersona import service

    if key is None:
        # As `stop` with no name: the store of every recorded service that runs.
        running = {r["store"] for r in service.known_services() if r["running"] and isinstance(r.get("store"), str)}
        if not running:
            print("No running local service to stop. Name a store to keep it stopped: cpersona service hold STORE", file=sys.stderr)
            return 1
        return max([_hold(s) for s in sorted(running)])
    if store is None:
        print(f"No store is known with key {key}. Name the store's path instead.", file=sys.stderr)
        return 1
    # A mistyped path is not held: there is no such store to keep stopped.
    if not (os.path.isfile(store) or service.is_held(key) or service.store_of(key) is not None):
        print(f"No CPersona store at {store}: nothing was kept stopped.", file=sys.stderr)
        return 1
    return _hold(store)


def _start_command(key: str | None, store: str | None) -> int:
    """``cpersona service start``: 0 once the service of every store it names runs."""
    from cpersona import service

    if key is None:
        held = [(r["key"], service.store_of(r["key"])) for r in service.known_services() if r["held"]]
        if not held:
            print("No store is kept stopped. Name the store to start: cpersona service start STORE", file=sys.stderr)
            return 1
        return max([_start(k, s) for k, s in held])
    return _start(key, store)


#: What runs each ``cpersona service`` command that takes a name, given the key and
#: the store it names (:func:`_named`), both None when none is named.
_NAMED_COMMANDS = {"stop": _stop_command, "hold": _hold_command, "start": _start_command}


def _service_command(args: list[str]) -> int:
    from cpersona import service

    command, names = args[0] if args else "list", args[1:]
    try:
        if command == "list":
            rows = service.known_services()
            print(json.dumps(rows, indent=1) if rows else "No local services recorded.")
            return 0
        if command not in _NAMED_COMMANDS or len(names) > 1 or any(not n or n.startswith("-") for n in names):
            print(SERVICE_USAGE, file=sys.stderr)
            return 2
        try:
            key, store = _named(*names) if names else (None, None)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        return _NAMED_COMMANDS[command](key, store)
    except OSError as e:
        # As service.ensure reports it to a client: a directory that cannot be
        # written, or a lock or a hold another process kept for too long.
        print(f"cpersona service {command} could not use the service directory {service.service_dir()}: {e}", file=sys.stderr)
        return 1


def _dashboard_command(args: list[str]) -> int:
    from cpersona.dashboard.__main__ import main as dashboard_main

    return dashboard_main(args)


def _embedding_command(args: list[str]) -> int:
    from cpersona.embedding_model import main as embedding_main

    return embedding_main(args)


def _doctor_command(args: list[str]) -> int:
    from cpersona.doctor import main as doctor_main

    return doctor_main(args)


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


def _relay() -> None:
    """Serve one client over stdio, through its store's local service."""
    from cpersona import service

    try:
        service.run_relay()
    except service.ToldToStop as told:
        # Not through Python's shutdown, which aborts on the input still open.
        os._exit(told.code)


def _stdio_command(args: list[str]) -> int:
    """What ``cpersona`` does without a word, for a client that needs one: Cursor
    cuts a command that has no arguments at each space, so a path with a space
    in it starts only when something follows."""
    if args:
        print(f"cpersona stdio: takes no arguments, not {args[0]!r}", file=sys.stderr)
        return 2
    _relay()
    return 0


def _proxy_command(args: list[str]) -> int:
    from cpersona.remotes import main as proxy_main

    return proxy_main(args)


def _tools_command(args: list[str]) -> int:
    from cpersona import tool_cli

    return tool_cli.list_tools(args)


def _init_command(args: list[str]) -> int:
    from cpersona import store_cli

    return store_cli.init(args)


def _backup_command(args: list[str]) -> int:
    from cpersona import store_cli

    return store_cli.backup(args)


#: The words the command takes for itself. A tool is called by its MCP name in
#: the same place, so no tool may be named as one of these or as one of
#: HELP_WORDS (tests/test_tool_cli.py checks the server's tools).
SUBCOMMANDS = {
    "dashboard": _dashboard_command,
    "service": _service_command,
    "embedding": _embedding_command,
    "doctor": _doctor_command,
    "hook": _hook_command,
    "import": _import_command,
    "stdio": _stdio_command,
    "proxy": _proxy_command,
    "tools": _tools_command,
    "init": _init_command,
    "backup": _backup_command,
}
HELP_WORDS = ("help", "-h", "--help")

USAGE = """\
usage: cpersona [COMMAND ... | TOOL ...]

With no arguments, cpersona is the MCP server: under stdio, the default
transport, it relays its client to the store's local service.

commands:
  dashboard              open the read-only dashboard of a store
  service ...            list, stop, hold or start the local services
  embedding ...          install, check or remove the embedding model; hold or
                         start the service that runs it
  doctor                 say how CPersona is connected on this computer
  hook EVENT             run the agent plugin's hook for EVENT
  import ROOT            bring in memories another tool keeps as files
  stdio                  the MCP server over stdio, for a client whose
                         configuration needs an argument
  proxy --remote ID      relay a stdio client to a remote server registered in
                         CPersona+, which keeps the token
  tools                  list the MCP tools; each runs as a command
  init [PATH]            create a new store; without --yes, say what it would
                         create
  backup [FILE]          copy the store to one file while it is in use

  TOOL [MAIN] [--NAME VALUE ...] [--yes] [--no-service] [--remote]
                         call one MCP tool and print its result as JSON;
                         `cpersona TOOL --help` lists its arguments"""


def run() -> None:
    """Entry point for the ``cpersona`` console script and ``python -m cpersona``."""
    args = sys.argv[1:]
    if args:
        word, *rest = args
        if word in SUBCOMMANDS:
            sys.exit(SUBCOMMANDS[word](rest))
        if word in HELP_WORDS:
            print(USAGE)
            sys.exit(0)
        if word.startswith("-"):
            print(f"cpersona: unknown option {word}\n\n{USAGE}", file=sys.stderr)
            sys.exit(2)
        from cpersona import tool_cli

        sys.exit(tool_cli.call_tool(args))
    if os.environ.get("CPERSONA_TRANSPORT", "stdio") == "stdio":
        _relay()
        return
    from cpersona.server import serve

    serve()
