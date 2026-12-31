"""``cpersona <tool>``: call one MCP tool from a terminal, without an MCP client.

::

    cpersona tools                              # the tools, from the server's tools/list
    cpersona <tool> --help                      # one tool's arguments, from its input schema
    cpersona <tool> [MAIN] [--name value ...] [--yes] [--no-service] [--remote]

A tool is named as MCP names it. Its arguments are the ones its input schema
declares, each typed from that schema; one of them, the main one, may also be
given without its name (:func:`main_argument`). What is printed is the MCP result
of the call as JSON, unchanged. Nothing here describes a tool by hand: the list,
the help and the types all come from ``tools/list``, so they cannot drift from
the tools.

A tool whose definition is marked destructive (``destructiveHint``, read as the
server's gateways read it: :func:`destructive`) runs only with ``--yes``. Without
it the tool is not called; the command says what it would have been called
with and exits 2. ``--yes`` stops a mistyped command or a script that went
wrong. It does not stop an agent, which can add it; an agent is held by its
host's permission for each command, so a host should allow ``cpersona <tool>``
tool by tool rather than ``cpersona`` as a whole. Such a tool also takes no
default agent id: its command line says whose records it is about
(:func:`needed_arguments`).

The call goes to the store's local service while one runs, over loopback on a proven
connection, as a stdio client's does (cpersona/service.py). Where none runs and the
store uses no embedding model, the command serves the store itself, and leaves
nothing running (cpersona/in_process.py, :func:`_serves_itself`). With a model a
service is started, since it keeps warm what each command would otherwise load again;
``--no-service`` has the command serve the store itself there too. A terminal has
none of the settings an MCP client gives its server, so the store is served with the
settings its clients last ran a service with, as ``cpersona import --write`` does
(cpersona/importer/write.py). Where no settings are noted for the store (no
client has opened it through a local service yet, or its clients turn the notes
off with ``CPERSONA_DASHBOARD_STORES=false``), a service that is running is used
as it is, and none is started, in this process or beside it: one started here would
run on this terminal's settings, write with them, and refuse the store's own
clients afterwards. The command is then refused. With ``--remote`` the call goes instead to the server
``CPERSONA_REMOTE_URL`` names, with ``CPERSONA_AUTH_TOKEN``, over https only, as
the stdio proxy sends (cpersona/proxy_stdio.py).

Each command is one MCP conversation: ``initialize``, ``tools/list`` and, for a
call, ``tools/call``. It asks for the full tool list (``X-CPersona-Tool-Surface:
full``): a command line carries no tool definitions into a model's context, so
there is no reason to show it fewer tools, and every tool is called by its own
name.

Nothing here imports the server: a command that a service answers starts without
loading it.
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import json
import os
import re
import sys
from collections.abc import Callable, Iterator

import httpx

#: The protocol version this command speaks. Every version the server's MCP
#: library answers carries initialize, tools/list and tools/call alike.
PROTOCOL_VERSION = "2025-06-18"

#: This command's own options. No tool may take an argument by one of these names:
#: the command would take it for itself (tests/test_tool_cli.py checks the server's tools).
OWN_OPTIONS = ("yes", "remote", "no_service", "help")

#: The tools whose effect has to outlast the command, so that a service runs them: a
#: pause is kept in the memory of the process it was asked of, the dashboard's page is
#: served by it, and an update replaces the installed package from it.
KEPT_BY_A_SERVICE = frozenset({"pause_persistence", "open_dashboard", "check_update"})

#: The tools that may read or write the whole store, which can take longer than an AI
#: app that opens the store meanwhile waits for it (``service.END_WAIT_SECS``). A
#: service answers that app while it runs them, so it is the one asked.
LONG = frozenset(
    {
        "calibrate_threshold",
        "check_health",
        "deep_check",
        "export_memories",
        "get_session_findings",
        "import_memories",
        "merge_memories",
    }
)

#: Arguments that name whose records a call is about, or which session's: never
#: the main argument of a tool that requires none (:func:`main_argument`).
SCOPE_ARGUMENTS = ("agent_id", "session_key", "channel", "project_id", "source_agent_id", "target_agent_id")

#: What a tool name looks like. Another word is no tool, and is refused before
#: any service is found or started for it.
TOOL_NAME = re.compile(r"[a-z][a-z0-9_]*")

#: The exit codes: a call that failed, answered with an error (:func:`failed`) or
#: got no answer, and a command that called no tool (a wrong argument, a
#: destructive tool without --yes, or a store the command cannot reach). They are
#: apart so that a script knows when it may repeat the command without the tool
#: having run already.
FAILED, NOT_RUN = 1, 2

#: How long a request may take. A tool call can run for minutes (a deep check of
#: a large store), as it may through the stdio relay.
TIMEOUT = httpx.Timeout(30.0, read=300.0)


class CommandError(Exception):
    """What went wrong, in words, and the exit code it ends the command with."""

    def __init__(self, message: str, code: int = FAILED):
        super().__init__(message)
        self.code = code


class RpcError(CommandError):
    """The server answered a request with a JSON-RPC error."""


# --- the conversation --------------------------------------------------------------


class Session:
    """One MCP conversation, through ``send``: a JSON-RPC message in, the messages
    the server answered it with out."""

    def __init__(self, send: Callable[[dict], list[dict]]):
        self._send = send
        self._next_id = 0

    def request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        asked = self._next_id
        answers = self._send({"jsonrpc": "2.0", "id": asked, "method": method, "params": params or {}})
        answer = next((a for a in answers if isinstance(a, dict) and a.get("id") == asked), None)
        if answer is None:
            raise CommandError(f"the server sent no answer to {method}")
        if "error" in answer:
            raise RpcError(f"the server refused {method}: {json.dumps(answer['error'], ensure_ascii=False)}")
        result = answer.get("result")
        if not isinstance(result, dict):
            raise CommandError(f"the server answered {method} without a result")
        return result

    def initialize(self) -> None:
        self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "cpersona-command-line", "version": _version()},
            },
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def tools(self) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        while True:
            result = self.request("tools/list", {"cursor": cursor} if cursor else {})
            tools += [t for t in result.get("tools") or [] if isinstance(t, dict) and isinstance(t.get("name"), str)]
            cursor = result.get("nextCursor")
            if not cursor:
                return tools

    def call(self, name: str, arguments: dict) -> dict:
        return self.request("tools/call", {"name": name, "arguments": arguments})


def _version() -> str:
    from cpersona import __version__

    return __version__


def _excerpt(response: httpx.Response) -> str:
    """The start of a response's body, for a message about it."""
    return response.text.strip()[:200]


def _messages(response: httpx.Response) -> list[dict]:
    """The JSON-RPC messages a response carries, read as the stdio relay reads them."""
    from cpersona import proxy_stdio

    if not response.is_success:
        raise CommandError(f"the server answered HTTP {response.status_code}: {_excerpt(response)}")
    try:
        texts = proxy_stdio._response_messages(response)
    except proxy_stdio._NotJsonRpc:
        raise CommandError(
            f"the server answered with something that is not a JSON-RPC message: {_excerpt(response)}"
        ) from None
    return [json.loads(text) for text in texts]


class _Sender:
    """Sends a message over HTTP to the address ``connect`` gives.

    ``connect`` returns the MCP address and the token to send with it. For the
    local service it is asked again, once, when the service did not take a
    message: nothing listens at the address (the service stopped), or what
    answers refused the message unread (401, 503). Nothing ran then, so the
    message can go to the service found again. A remote server's message is sent
    once: one that got no answer may have run.

    Where ``connect`` started ``here``, the server in this process, everything goes to that.
    """

    def __init__(self, connect: Callable[[], tuple[str, str]], headers: dict, local: bool, here=None):
        self._connect = connect
        self._headers = headers
        self._local = local
        self.url, self.token = connect()
        if here is not None and here.running:
            self._client = httpx.Client(transport=here, timeout=None, trust_env=False)
        elif local:
            from cpersona._vendored_mcp_common import service_proof

            # Proven on each new connection and never through a proxy: a program
            # that took the port after the service stopped gets neither the token
            # nor a message (cpersona/_vendored_mcp_common/service_proof.py).
            self._client = httpx.Client(
                transport=service_proof.ProvingTransport(lambda: self.token), timeout=TIMEOUT, trust_env=False
            )
        else:
            # A redirect is not followed: it would take the message, which may hold
            # a memory, to wherever it points.
            self._client = httpx.Client(timeout=TIMEOUT, follow_redirects=False)

    def close(self) -> None:
        self._client.close()

    def _post(self, message: dict) -> httpx.Response:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self._headers}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return self._client.post(self.url, json=message, headers=headers)

    def __call__(self, message: dict) -> list[dict]:
        from cpersona import proxy_stdio

        try:
            try:
                response = self._post(message)
                unread = self._local and response.status_code in proxy_stdio.UNREAD_STATUSES
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if not self._local:
                    raise
                unread = True
            if unread:
                self.url, self.token = self._connect()
                response = self._post(message)
        except httpx.HTTPError as e:
            raise CommandError(f"the server did not answer: {type(e).__name__}: {e}") from None
        if "id" not in message and response.status_code == 202:
            return []  # a notification: accepted, and owed no answer
        return _messages(response)


# --- reaching the store ------------------------------------------------------------


def _store(environ: dict[str, str]) -> str:
    """The database the command works on: ``CPERSONA_DB_PATH``, else the only store
    a CPersona server has opened on this machine.

    There is no fallback on the store opened last, as the read-only dashboard
    has: a command can write, and with several stores that would be a guess
    about whose memories it changes.
    """
    named = environ.get("CPERSONA_DB_PATH")
    if named:
        return named
    from cpersona import known_stores

    seen = [row["path"] for row in known_stores.known()]
    if len(seen) == 1:
        [only] = seen
        return only
    held = [] if seen else _held_by_a_service_alone()
    if held:
        raise CommandError("\n".join(map(_still_held, held)), NOT_RUN)
    listed = "".join(f"\n  {path}" for path in seen) or " none. `cpersona init` creates one, once the user agrees."
    raise CommandError(
        f"which store? Set CPERSONA_DB_PATH to the store's database file. Stores CPersona servers have opened:{listed}",
        NOT_RUN,
    )


#: The tools that turn a text into a vector, for which a command that serves its store
#: waits for the local embedding service.
EMBEDS = frozenset({"archive_episode", "recall", "recall_with_context", "reconstruct", "store", "update_memory"})


def _serves_itself(name: str, without_service: bool, environ: dict[str, str]) -> bool:
    """Whether the command of the tool ``name`` serves its store itself where no service
    runs, rather than start one with ``environ``."""
    from cpersona import in_process

    return without_service or not (name in KEPT_BY_A_SERVICE or name in LONG or in_process.uses_model(environ))


@contextlib.contextmanager
def _local_sender(environ: dict[str, str], name: str = "", without_service: bool = False) -> Iterator[_Sender]:
    from cpersona import in_process

    # Closed however this ends: a server left running would keep the process alive.
    with contextlib.closing(in_process.InProcess()) as here, _reached(environ, name, without_service, here) as sender:
        yield sender


@contextlib.contextmanager
def _reached(environ: dict[str, str], name: str, without_service: bool, here) -> Iterator[_Sender]:
    """The sender to the store's service, or to ``here`` where that serves the store."""
    from cpersona import in_process, known_stores, service
    from cpersona.dashboard import client

    if without_service and name in KEPT_BY_A_SERVICE:
        raise CommandError("this needs a CPersona service, which goes on running after the command: leave out --no-service", NOT_RUN)

    def run_here(service_environ: dict[str, str]) -> bool:
        if not _serves_itself(name, without_service, service_environ):
            return False
        here.start(service_environ)
        return True

    connection = service.connection_id()
    headers = {service.CONNECTION_HEADER: connection, service.TOOL_SURFACE_HEADER: "full"}
    if service.own_service(environ):
        # Its store is not named by a path (":memory:", a "file:" name), so no
        # service is shared for it: it is this command's alone, and ends with it.
        def connect_own() -> tuple[str, str]:
            try:
                here.start(service.own_environ(environ))
            except (service.ServiceError, OSError) as e:
                raise CommandError(str(e), NOT_RUN) from None
            return in_process.URL, here.token

        with _closing(_Sender(connect_own, headers, local=True, here=here)) as sender:
            yield sender
        return
    store = _store(environ)
    told = reached = False

    def connect() -> tuple[str, str]:
        nonlocal told, reached
        gone = _is_gone(store)
        try:
            # None is started for a store that was moved or deleted, also where its settings
            # are noted: it would make an empty store in its place.
            reader = None if gone else client.reader_for(store, environ)
            if reader is not None:
                # Found, or started, with the settings the store's clients ran its
                # service with, which this terminal does not have.
                waits = without_service and name in EMBEDS
                found = reader.connect(start=False) if waits else None
                if found is None:
                    if waits and (why := in_process.wait_for_model(reader.environ)):
                        _write(f"cpersona: only the words of memories are used now: {why}", sys.stderr)
                        waits = False
                    # Not here once a service was reached: the messages go to one from then on.
                    found = reader.connect(run_here=None if reached else run_here, start=not without_service)
                if found is None:
                    if waits:
                        here.model_answers()
                    return in_process.URL, here.token
            elif gone and not _was_served(store):
                found = None
            else:
                # Not known here, or gone: the service that runs is used, and none is
                # started. What a deleted store held last is only in that service.
                found = service.ensure({**environ, "CPERSONA_DB_PATH": store}, any_settings=True, start=False)
        except (known_stores.UnusableNote, service.ServiceError) as e:
            raise CommandError(str(e), NOT_RUN) from None
        if found is None:
            raise CommandError(_unnoted(store), NOT_RUN)
        if without_service:
            raise CommandError(
                f"a CPersona service is running for {store}, and two programs must not write one store. Leave out "
                f"--no-service to use it, or stop it with `cpersona service stop {found.key}` and run this again.",
                NOT_RUN,
            )
        if gone and not told:
            told = True
            _write(f"cpersona: {_still_held(store)}", sys.stderr)
        reached = True
        return found.url, found.token

    with _closing(_Sender(connect, headers, local=True, here=here)) as sender:
        # A command that is the first process of a container stops the service
        # before it exits, as a relay does: the system kills every other process
        # of the container when it exits, the service wherever it is in a write. One
        # that serves the store itself closes it before it exits.
        with service._exit_on_sigterm() if here.running else service._stop_on_exit(sender, _key(store)):
            yield sender


@contextlib.contextmanager
def _closing(sender: _Sender) -> Iterator[_Sender]:
    try:
        yield sender
    finally:
        sender.close()


def _is_gone(store: str) -> bool:
    """Whether there is no file at ``store``; False when the working directory to resolve it is gone."""
    from cpersona import service

    try:
        return not os.path.exists(service.store_path({"CPERSONA_DB_PATH": store}))
    except OSError:
        return False


def _was_served(store: str) -> bool:
    """Whether a service has run for ``store`` on this machine. None is looked for
    otherwise: that leaves lock files in the service directory, for a mistyped path too."""
    from cpersona import service

    key = _key(store)
    return bool(key) and os.path.exists(service.alive_path(key))


def _held_by_a_service_alone() -> list[str]:
    """The stores whose file is gone and whose service still runs. Such a store is not
    among the known ones, which are those whose file is there."""
    from cpersona import service

    rows = service.known_services(count_as_use=False)
    return [r["store"] for r in rows if r["running"] and isinstance(r.get("store"), str) and _is_gone(r["store"])]


def _still_held(store: str) -> str:
    """What to do about a store whose file is gone while its service runs."""
    return (
        f"the CPersona service for {store} is running, but the file is not there: it was moved or deleted while the "
        "service had it open. That service still holds the memories, until it stops; it also stops by itself when "
        "nothing uses it for a while. Look for the moved file and put it back, or, with CPERSONA_DB_PATH set to "
        f"{store}, write every agent's memories to a file with `cpersona export_memories FILE --agent_id \"\" --yes`, "
        "before you stop it."
    )


def _unnoted(store: str) -> str:
    """Why a store whose settings are not noted, and whose service does not run, is not reached."""
    if not os.path.exists(store):
        # Most often a mistyped CPERSONA_DB_PATH: nothing is created for it.
        return (
            f"there is no store at {store}. Check CPERSONA_DB_PATH. If there is no memory yet, `cpersona init` "
            "creates one, once the user agrees."
        )
    return (
        f"no local service this command can use is running for {store}, and the settings its clients run one with "
        "are not known here: no client has opened the store through a local service yet (a server that serves "
        "HTTP does not note them), or its clients set CPERSONA_DASHBOARD_STORES=false, which keeps them from "
        "being noted. A service started from this terminal would run on its settings and refuse the store's own "
        "clients afterwards. Open the store once from the client that uses it, then run this again; where "
        "CPERSONA_DASHBOARD_STORES is false, run it while that client is open."
    )


def _key(store: str) -> str:
    """The key of the service for ``store``; "" when the working directory to resolve it is gone."""
    from cpersona import service

    try:
        return service.service_key(service.store_path({"CPERSONA_DB_PATH": store}))
    except OSError:
        return ""


@contextlib.contextmanager
def _remote_sender(environ: dict[str, str]) -> Iterator[_Sender]:
    from cpersona import service
    from cpersona.dashboard import client

    url = environ.get("CPERSONA_REMOTE_URL", "").strip()
    if not url:
        raise CommandError("CPERSONA_REMOTE_URL is not set: --remote calls the server whose MCP address it holds.", NOT_RUN)
    try:
        # https only, as the stdio proxy and `cpersona dashboard --remote` send
        # the token: over plain http, whatever listens at the address receives it.
        client.remote_name(url)
    except RuntimeError as e:
        raise CommandError(str(e), NOT_RUN) from None
    token = environ.get("CPERSONA_AUTH_TOKEN", "")
    sender = _Sender(lambda: (url, token), {service.TOOL_SURFACE_HEADER: "full"}, local=False)
    try:
        yield sender
    finally:
        sender.close()


@contextlib.contextmanager
def connected(
    remote: bool, environ: dict[str, str] | None = None, name: str = "", without_service: bool = False
) -> Iterator[Session]:
    """An initialized MCP session with the store's service, this process in its place
    (:func:`_serves_itself`, for the tool ``name``), or the remote server."""
    env = dict(os.environ if environ is None else environ)
    if remote and without_service:
        raise CommandError("--remote calls another server and --no-service this computer's store; give one of them", NOT_RUN)
    with _remote_sender(env) if remote else _local_sender(env, name, without_service) as sender:
        session = Session(sender)
        session.initialize()
        yield session


# --- reading a tool's definition -----------------------------------------------------


def destructive(tool: dict) -> bool:
    """Whether ``tool`` runs only with --yes: the rule the server's gateways sort
    tools by (``_gateway_of`` in cpersona/server.py). A tool marked read-only is
    not; any other is when it is marked destructive."""
    annotations = tool.get("annotations") or {}
    if annotations.get("readOnlyHint"):
        return False
    return bool(annotations.get("destructiveHint"))


def _schema(tool: dict) -> dict:
    schema = tool.get("inputSchema")
    return schema if isinstance(schema, dict) else {}


def _properties(tool: dict) -> dict[str, dict]:
    props = _schema(tool).get("properties")
    return {k: v if isinstance(v, dict) else {} for k, v in props.items()} if isinstance(props, dict) else {}


def _required(tool: dict) -> list[str]:
    required = _schema(tool).get("required")
    return [name for name in required if isinstance(name, str)] if isinstance(required, list) else []


def needed_arguments(tool: dict) -> list[str]:
    """The arguments a call of ``tool`` from the command line must have: the ones
    its schema requires and, for a destructive tool, an ``agent_id`` it takes even
    where the schema makes it optional. Without it the tool deletes a record
    whoever owns it, or works on every agent's records; an empty ``agent_id``
    asks for that outright."""
    required = _required(tool)
    if destructive(tool) and "agent_id" in _properties(tool) and "agent_id" not in required:
        return ["agent_id", *required]
    return required


def main_argument(tool: dict) -> str | None:
    """The argument that may be given without its name: the first required one
    other than ``agent_id``, which has a default (:func:`default_agent_id`). A tool
    that requires none takes its first text argument that does not name whose
    records or which session the call is about (``store``'s ``content``)."""
    props = _properties(tool)
    if "required" in _schema(tool):
        return next((name for name in _required(tool) if name != "agent_id" and name in props), None)
    return next(
        (name for name, prop in props.items() if name not in SCOPE_ARGUMENTS and _kinds(prop) == {"string"}),
        None,
    )


def _kinds(schema: dict) -> set[str]:
    """The JSON types ``schema`` allows; empty for any."""
    kind = schema.get("type")
    if isinstance(kind, str):
        return {kind}
    if isinstance(kind, list):
        return {k for k in kind if isinstance(k, str)}
    kinds: set[str] = set()
    for key in ("anyOf", "oneOf"):
        for option in schema.get(key) or []:
            if isinstance(option, dict):
                inner = _kinds(option)
                if not inner:
                    return set()
                kinds |= inner
    return kinds


#: The JSON types a value read from JSON has, by its Python type.
_KINDS_OF = {
    bool: {"boolean"},
    int: {"integer", "number"},  # a whole number is a number too
    float: {"number"},
    str: {"string"},
    list: {"array"},
    dict: {"object"},
    type(None): {"null"},
}


def _value(schema: dict, text: str) -> object:
    """``text`` as the value ``schema`` asks for. Raises ValueError naming the type."""
    kinds = _kinds(schema)
    if kinds == {"string"}:
        return text
    try:
        parsed = json.loads(text)
    except ValueError:
        pass
    else:
        if not kinds or kinds & _KINDS_OF[type(parsed)]:
            return parsed
    if not kinds or "string" in kinds:
        return text
    raise ValueError(f"expected {' or '.join(sorted(kinds))}")


def _list_value(schema: dict, texts: list[str]) -> list:
    """An array argument from its occurrences: each a JSON list, or one item."""
    items = schema.get("items") if isinstance(schema.get("items"), dict) else {}
    values: list = []
    for text in texts:
        if text.lstrip().startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                values += parsed
                continue
        values.append(_value(items, text))
    return values


# --- the command line of one tool --------------------------------------------------

NO_SERVICE_HELP = (
    "do the work in this command instead of starting the store's local service, and leave nothing running; "
    "refused while that service runs. A store without an embedding model needs no option for it"
)

#: Where the parser keeps the main argument given without its name.
_MAIN = " main"


def _help(prop: dict, required: bool) -> str:
    parts = ["Required." if required else "", str(prop.get("description") or "").strip()]
    if isinstance(prop.get("enum"), list):
        parts.append("One of: " + ", ".join(json.dumps(v, ensure_ascii=False) for v in prop["enum"]) + ".")
    if "default" in prop:
        parts.append(f"Default: {json.dumps(prop['default'], ensure_ascii=False)}.")
    # argparse formats help with %, and a description may carry one.
    return " ".join(p for p in parts if p).replace("%", "%%")


def _metavar(prop: dict) -> str:
    kinds = _kinds(prop)
    if len(kinds) == 1:
        return {"string": "TEXT", "integer": "INT", "number": "NUMBER", "object": "JSON"}.get(next(iter(kinds)), "VALUE")
    return "VALUE"


def _option_strings(name: str) -> list[str]:
    return [f"--{name}"] + ([f"--{name.replace('_', '-')}"] if "_" in name else [])


def tool_parser(tool: dict) -> argparse.ArgumentParser:
    """The parser of ``cpersona <tool>``, built from the tool's definition alone."""
    name = tool["name"]
    props = _properties(tool)
    needed = set(needed_arguments(tool))
    main = main_argument(tool)
    epilog = ["Prints the MCP result of the call as JSON. Arrays take the option once per item, or a JSON list."]
    if destructive(tool):
        epilog.append("This tool is marked destructive: it runs only with --yes.")
    parser = argparse.ArgumentParser(
        prog=f"cpersona {name}",
        # Not %-formatted by argparse (only text naming %(prog) is), unlike the help of each argument.
        description=str(tool.get("description") or ""),
        epilog=" ".join(epilog),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    if main is not None:
        many = _kinds(props[main]) == {"array"}
        parser.add_argument(
            _MAIN,
            nargs="*" if many else "?",
            metavar=main.upper(),
            help=f"the same as --{main}",
        )
    for prop_name, prop in props.items():
        flags = _option_strings(prop_name)
        helptext = _help(prop, prop_name in needed)
        if _kinds(prop) == {"boolean"}:
            parser.add_argument(*flags, dest=prop_name, action=argparse.BooleanOptionalAction, help=helptext)
        else:
            parser.add_argument(*flags, dest=prop_name, action="append", metavar=_metavar(prop), help=helptext)
    parser.add_argument("--yes", dest=" yes", action="store_true", help="run a tool that is marked destructive")
    parser.add_argument(
        "--remote",
        dest=" remote",
        action="store_true",
        help="call the server at $CPERSONA_REMOTE_URL (its https MCP address) with $CPERSONA_AUTH_TOKEN, "
        "instead of the store's local service",
    )
    parser.add_argument("--no-service", dest=" no_service", action="store_true", help=NO_SERVICE_HELP)
    return parser


def _before_and_after_options(argv: list[str]) -> tuple[list[str], list[str]]:
    """``argv`` before ``--``, and the words after it, which are values whatever
    they look like. Split here, as argparse reads options among them again on
    Python 3.11 when positionals and options are intermixed."""
    if "--" not in argv:
        return argv, []
    end = argv.index("--")
    return argv[:end], argv[end + 1 :]


def tool_arguments(tool: dict, argv: list[str], agent_id: str | None = None) -> tuple[dict, bool]:
    """The arguments ``argv`` gives ``tool``, typed from its schema, and whether
    --yes was given. ``agent_id`` fills in an ``agent_id`` the tool takes and
    ``argv`` does not give. Raises SystemExit as argparse does: 0 after --help,
    2 for a command line that is not the tool's."""
    parser = tool_parser(tool)
    words, plain = _before_and_after_options(argv)
    # Intermixed: the main argument may come after an option, or around one.
    found = vars(parser.parse_intermixed_args(words))
    given = found.get(_MAIN)
    if isinstance(given, list):
        found[_MAIN] = given + plain
    elif _MAIN in found and given is None and len(plain) == 1:
        [found[_MAIN]] = plain
    elif plain:
        parser.error(f"unrecognized arguments: {' '.join(plain)}")
    if destructive(tool):
        # A destructive call is the one its command line spells, whose records
        # included: a default nobody typed would choose them unseen, and --yes
        # given at once would never show them. It is asked for, not left out
        # (needed_arguments).
        agent_id = None
    props = _properties(tool)
    main = main_argument(tool)
    arguments: dict = {}
    for name, prop in props.items():
        given = found.get(name)
        if name == main and found.get(_MAIN) not in (None, []):
            if given is not None:
                parser.error(f"{main.upper()} and --{main} are one argument; give it once")
            given = found[_MAIN] if isinstance(found[_MAIN], list) else [found[_MAIN]]
        if given is None:
            continue
        if isinstance(given, bool):
            arguments[name] = given
            continue
        try:
            if _kinds(prop) == {"array"}:
                arguments[name] = _list_value(prop, given)
            else:
                text, *more = given
                if more:
                    parser.error(f"--{name} is given {len(given)} times; it takes one value")
                arguments[name] = _value(prop, text)
        except ValueError as e:
            parser.error(f"--{name}: {e}")
    if "agent_id" in props and "agent_id" not in arguments and agent_id:
        arguments["agent_id"] = agent_id
    missing = [name for name in needed_arguments(tool) if name not in arguments]
    if missing:
        how = ""
        if "agent_id" in missing:
            how = (
                " (a tool marked destructive takes no default agent id: name the agent whose records the call is "
                'about, or give --agent_id "" for every agent, where the tool allows that)'
                if destructive(tool)
                else " (or set CPERSONA_AGENT_ID, the agent id the cpersona plugin's notes name)"
            )
        parser.error("the following arguments are required: " + ", ".join(f"--{n}" for n in missing) + how)
    return arguments, bool(found.get(" yes"))


def default_agent_id() -> str | None:
    """The agent id the cpersona agent plugin is set to, as its hooks read it:
    the plugin's ``agent_id`` option, else ``CPERSONA_AGENT_ID``. None when neither
    names one; the command then never guesses one."""
    from cpersona import entry

    module = entry.hook_module()
    return module.configured_agent_id() if module is not None else None


# --- the commands ------------------------------------------------------------------


def _summary(tool: dict) -> str:
    """The first sentence of a tool's description."""
    text = " ".join(str(tool.get("description") or "").split())
    end = re.search(r"(?<=[.!?])\s", text)
    return text[: end.start()] if end else text


def failed(result: dict) -> bool:
    """Whether a call's result says it failed: marked as an error, or a tool's
    own answer, its one text, saying so as the tools do (``ok`` false, or an
    ``error``; cpersona-memory skill, "Failures")."""
    if result.get("isError"):
        return True
    content = result.get("content")
    if not isinstance(content, list) or len(content) != 1:
        return False
    [item] = content
    if not isinstance(item, dict) or item.get("type") != "text" or not isinstance(item.get("text"), str):
        return False
    try:
        answer = json.loads(item["text"])
    except ValueError:
        return False
    return isinstance(answer, dict) and (answer.get("ok") is False or "error" in answer)


def _close_commands(name: str) -> list[str]:
    """The command's own words close to ``name``: a mistyped ``dashboard`` is no tool either."""
    from cpersona import entry

    # `stdio` is for a client's configuration, and near to the tool named store.
    typed = [word for word in entry.SUBCOMMANDS if word != "stdio"]
    return difflib.get_close_matches(name, typed, n=2)


def _remote_asked(argv: list[str]) -> bool:
    return "--remote" in _before_and_after_options(argv)[0]


def _no_service_asked(argv: list[str]) -> bool:
    return "--no-service" in _before_and_after_options(argv)[0]


def _write(text: str, stream) -> None:
    """``text`` and a line end, as UTF-8 whatever the console's code page."""
    out = getattr(stream, "buffer", None)
    if out is None:
        stream.write(text + "\n")
        stream.flush()
        return
    stream.flush()
    out.write((text + "\n").encode("utf-8"))
    out.flush()


def _fail(command: str, message: str, code: int) -> int:
    _write(f"{command}: {message}", sys.stderr)
    return code


def list_tools(argv: list[str], environ: dict[str, str] | None = None) -> int:
    """``cpersona tools [--remote]``."""
    parser = argparse.ArgumentParser(
        prog="cpersona tools",
        description="List the MCP tools, each of which runs as `cpersona <tool>`.",
        allow_abbrev=False,
    )
    parser.add_argument("--remote", action="store_true", help="list the tools of the server at $CPERSONA_REMOTE_URL")
    parser.add_argument("--no-service", action="store_true", help=NO_SERVICE_HELP)
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    try:
        with connected(args.remote, environ, without_service=args.no_service) as session:
            tools = session.tools()
    except CommandError as e:
        return _fail("cpersona tools", str(e), e.code)
    longest = max((t["name"] for t in tools), key=len, default="")
    lines = [f"{t['name']:<{len(longest)}}  {'[--yes] ' if destructive(t) else ''}{_summary(t)}" for t in tools]
    lines.append("")
    lines.append("`cpersona <tool> --help` lists a tool's arguments. [--yes]: marked destructive, runs only with --yes.")
    _write("\n".join(lines), sys.stdout)
    return 0


def call_tool(argv: list[str], environ: dict[str, str] | None = None) -> int:
    """``cpersona <tool> ...``: ``argv`` starts with the tool's name."""
    name, rest = argv[0], argv[1:]
    command = f"cpersona {name}"
    if not TOOL_NAME.fullmatch(name):
        return _fail("cpersona", f"{name!r} is not a command or a tool. `cpersona --help` lists the commands.", NOT_RUN)
    tools: dict[str, dict] | None = None
    try:
        with connected(_remote_asked(rest), environ, name, _no_service_asked(rest)) as session:
            tools = {tool["name"]: tool for tool in session.tools()}
            tool = tools.get(name)
            if tool is None:
                close = _close_commands(name) + difflib.get_close_matches(name, list(tools), n=3)
                hint = f" Did you mean {', '.join(close)}?" if close else ""
                return _fail(
                    "cpersona",
                    f"{name} is not a command or a tool.{hint} `cpersona --help` lists the commands, "
                    "and `cpersona tools` the tools.",
                    NOT_RUN,
                )
            try:
                arguments, yes = tool_arguments(tool, rest, default_agent_id())
            except SystemExit as e:
                return int(e.code or 0)
            if destructive(tool) and not yes:
                return _fail(
                    command,
                    "not run. The tool is marked destructive, so it runs only with --yes. It would have been "
                    f"called with: {json.dumps(arguments, ensure_ascii=False, sort_keys=True)}",
                    NOT_RUN,
                )
            result = session.call(name, arguments)
    except CommandError as e:
        close = _close_commands(name) if tools is None else []
        # The tools were not read, so whether the word is one is not known; a
        # command close to it may be what was meant.
        hint = f" If you meant a command: {', '.join(f'cpersona {c}' for c in close)}." if close else ""
        # Nor was one called: the list is read before the call.
        return _fail(command, str(e) + hint, NOT_RUN if tools is None else e.code)
    _write(json.dumps(result, ensure_ascii=False), sys.stdout)
    return FAILED if failed(result) else 0
