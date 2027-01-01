"""A command that serves its store itself, with no service left behind (cpersona/in_process.py).

Everything here runs the command as a user does, in a process of its own: the server in
it reads its settings as it is imported, which a test's own process has done long before.
"""

import asyncio
import contextlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from cpersona import admin_handlers, config, database, embedding_service, in_process, server, service, tool_cli, vector
from tests.test_tool_cli import TOOLS, _open, _run, _text, real  # noqa: F401 - real is a fixture


@pytest.fixture
def noted(real):  # noqa: F811
    """A store with no embedding model, whose settings its client noted and whose service has stopped."""
    _open(real)
    _stopped(real)
    return real


def _stopped(env) -> None:
    service.stop()
    key = service.service_key(env["CPERSONA_DB_PATH"])
    assert service._ended(key, 15.0)


def _running() -> list[int]:
    return [row["pid"] for row in service.known_services() if row["running"]]


def _rows(env, sql: str) -> list:
    with contextlib.closing(sqlite3.connect(env["CPERSONA_DB_PATH"])) as db:
        return db.execute(sql).fetchall()


# --- nothing is left running -------------------------------------------------------


def test_a_command_without_a_model_answers_and_leaves_nothing_running(noted):
    stored = _text(_run(noted, "store", "the cat sat on the mat", "--agent_id", "a"))
    assert stored["result"] == "stored"
    found = _text(_run(noted, "reconstruct", "cat", "--agent_id", "a"))
    assert [item["content"] for item in found["items"]] == ["the cat sat on the mat"]
    listed = _run(noted, "tools")
    assert listed.returncode == 0 and "reconstruct" in listed.stdout and "read_ops" not in listed.stdout
    assert "--memory_id" in _run(noted, "delete_memory", "--help").stdout
    assert _run(noted, "delete_memory", str(stored["id"]), "--agent_id", "a").returncode == 2  # no --yes
    assert _running() == [] and service.known_services() == []
    # Nothing on a terminal but the answer: the server's own log stays out of it.
    assert listed.stderr == ""


def test_the_notice_that_no_model_is_in_use_comes_with_the_first_search_only(noted):
    first, second = (_text(_run(noted, "recall", "cat", "--agent_id", "a")) for _ in range(2))
    assert first["advisory"]["degraded"] is False and "advisory" not in second


def test_a_running_service_is_used_and_the_server_is_not_loaded_beside_it(real):  # noqa: F811
    _open(real)
    before = _running()
    program = (
        "import sys\nfrom cpersona import entry\nsys.argv = ['cpersona', 'store', 'x', '--agent_id', 'a']\n"
        "try:\n    entry.run()\nfinally:\n"
        "    print('cpersona.server' in sys.modules, file=sys.stderr)\n"
    )
    done = subprocess.run([sys.executable, "-c", program], env=real, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and done.stderr.strip() == "False", done.stderr[-2000:]
    assert _running() == before and len(before) == 1


def test_a_store_for_which_nothing_is_configured_leaves_nothing_running_either(real):  # noqa: F811
    env = {k: v for k, v in real.items() if k != "EMBEDDING_MODE"} | {"USERPROFILE": real["HOME"]}
    _open(env)
    _stopped(env)
    assert _text(_run(env, "store", "x", "--agent_id", "a"))["result"] == "stored"
    assert _running() == []


@pytest.mark.parametrize(
    "configured,mode,missing,used",
    # The mode as it is read from the environment, not the literal the code compares it with.
    [(True, "http", None, True), (True, "".join(["no", "ne"]), None, False), (False, "none", "the model", False), (False, "none", None, True)],
)
def test_a_model_is_in_use_where_one_is_configured_or_installed(monkeypatch, configured, mode, missing, used):
    monkeypatch.setattr(in_process, "_read", lambda environ: True)
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", configured)
    monkeypatch.setattr(config, "EMBEDDING_MODE", mode)
    monkeypatch.setattr(embedding_service, "missing", lambda: missing)
    assert in_process.uses_model({}) is used
    monkeypatch.setattr(in_process, "_read", lambda environ: False)
    assert in_process.uses_model({}) is True, "what cannot be told is left to a service"


# --- the server in this process -----------------------------------------------------


@pytest.fixture
def here(monkeypatch):
    """The server's place taken by an app that echoes, and what was done to the store."""
    done = []

    async def app(scope, receive, send):
        body = (await receive())["body"]
        if body == b"break":
            raise RuntimeError("a handler broke")
        await send({"type": "http.response.start", "status": 200, "headers": [(b"x-host", dict(scope["headers"])[b"host"])]})
        await send({"type": "http.response.body", "body": body[:3], "more_body": True})
        await send({"type": "http.response.body", "body": body[3:]})

    async def main(serve):
        done.append("opened")
        await serve(app)

    async def close_db():
        done.append("closed")

    monkeypatch.setattr(in_process, "_read", lambda environ: True)
    monkeypatch.setattr(in_process, "_apply", lambda environ: None)
    monkeypatch.setattr(server, "main", main)
    monkeypatch.setattr(database, "close_db", close_db)
    return in_process.InProcess(), done


ENVIRON = {"CPERSONA_SERVICE_TOKEN": "secret", "CPERSONA_DB_PATH": "/a.db"}


def test_messages_reach_the_server_in_this_process_until_it_is_closed(here, monkeypatch):
    inside, done = here
    # What the terminal names as a proxy is for the network, which nothing here uses.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")

    def connect():
        inside.start(ENVIRON)
        return in_process.URL, inside.token

    sender = tool_cli._Sender(connect, {}, local=True, here=inside)
    assert inside.running and sender.token == "secret" and done == ["opened"]
    answer = sender._post({"a": 1})
    assert answer.status_code == 200 and json.loads(answer.content) == {"a": 1}
    assert answer.headers["x-host"] == f"127.0.0.1:{in_process.PORT}"
    # As a service would answer it, and the server goes on.
    assert sender._client.post(in_process.URL, content=b"break").status_code == 500
    assert sender._client.post(in_process.URL, content=b"again").content == b"again"
    sender.close()
    assert done == ["opened", "closed"] and not inside.running
    inside.close()
    assert done == ["opened", "closed"]


@pytest.mark.parametrize("why,said", [(RuntimeError("no room"), ": no room"), (SystemExit(1), "; the lines above say why")])
def test_a_server_that_does_not_start_says_why(here, monkeypatch, why, said):
    inside, done = here

    async def main(serve):
        raise why

    monkeypatch.setattr(server, "main", main)
    with pytest.raises(service.ServiceError) as failed:
        inside.start(ENVIRON)
    assert str(failed.value) == f"CPersona could not open /a.db{said}"
    assert not inside.running and done == ["closed"]


def test_a_server_closed_before_it_began_never_begins(here):
    # Interrupted while the server's code is loaded, which is most of a start.
    inside, done = here
    loaded = threading.Event()
    inside._thread = threading.Thread(target=lambda: loaded.wait() and inside._run(), daemon=True)
    inside._thread.start()
    threading.Timer(0.2, loaded.set).start()
    inside.close()
    assert done == [] and not inside.running


def test_a_server_closed_while_it_opens_the_store_closes_it_and_says_nothing(here, monkeypatch, caplog):
    inside, done = here
    opening = threading.Event()

    async def main(serve):
        opening.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(server, "main", main)
    inside._thread = threading.Thread(target=inside._run, daemon=True)
    inside._thread.start()
    assert opening.wait(10)
    inside.close()
    assert done == ["closed"] and not inside.running and not caplog.records


def test_a_store_that_is_not_closed_cleanly_is_told(here, monkeypatch, caplog):
    inside, _ = here

    async def main(serve):
        await serve(None)
        raise OSError("disk full")

    monkeypatch.setattr(server, "main", main)
    inside.start(ENVIRON)
    inside.close()
    assert [record.getMessage() for record in caplog.records] == ["the store was not closed cleanly: disk full"]


def test_a_server_that_ends_by_itself_leaves_the_message_unanswered(here, monkeypatch):
    inside, _ = here

    async def main(serve):
        async def never(scope, receive, send):
            asyncio.get_running_loop().call_soon(inside._done.set)
            await asyncio.sleep(60)

        await serve(never)

    monkeypatch.setattr(server, "main", main)
    inside.start(ENVIRON)
    with pytest.raises(httpx.ReadError):
        inside.handle_request(httpx.Request("POST", in_process.URL, content=b"x"))
    inside.close()


# --- one answer, whichever way it is asked ------------------------------------------

#: Sends the calls read from its input through one conversation, and prints the answers.
_CALLS = """
import json, sys
from cpersona import tool_cli
name, calls = json.load(sys.stdin)
with tool_cli.connected(False, None, name) as session:
    listed = session.tools()
    answers = [session.call(tool, arguments) for tool, arguments in calls]
    here = "cpersona.server" in sys.modules
print(json.dumps([here, listed, answers]))
"""


def _answers(env, calls) -> tuple[bool, list, list]:
    done = subprocess.run(
        [sys.executable, "-c", _CALLS],
        env=env,
        input=json.dumps(["store", calls]),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert done.returncode == 0, done.stderr[-3000:]
    here, listed, answers = json.loads(done.stdout)
    return here, listed, answers


def _every_tool(directory: str) -> list:
    a = {"agent_id": "a"}
    exported = os.path.join(directory, "out.jsonl")
    return [
        ["store", a | {"content": "妹の誕生日は4月24日", "timestamp": "2026-01-02T03:04:05+00:00"}],
        ["store", a | {"content": "The dentist is on Friday", "project_id": "p", "timestamp": "2026-02-02T03:04:05+00:00"}],
        ["store", a | {"content": "The dentist moved to Monday", "project_id": "p", "timestamp": "2026-03-02T03:04:05+00:00"}],
        ["store", {"agent_id": "b", "content": "another agent's", "timestamp": "2026-03-02T03:04:05+00:00"}],
        [
            "declare_associations",
            a
            | {
                "anchor_ref": "mem:3",
                "associations": {
                    "entities": [{"name": "Dr. Ito"}, {"name": "the clinic"}],
                    "relations": [
                        {"subject": "mem:3", "predicate": "supersedes", "object": "mem:2"},
                        {"subject": "Dr. Ito", "predicate": "works at", "object": "the clinic"},
                    ],
                },
            },
        ],
        ["traverse", a | {"entity": "Dr. Ito"}],
        ["recall", a | {"query": "誕生日 プレゼント"}],
        ["recall_with_context", a | {"query": "dentist"}],
        ["reconstruct", a | {"query": "dentist", "mode": "full"}],
        ["get_contents", a | {"refs": ["mem:1"]}],
        ["update_profile", a | {"profile": "likes cats"}],
        ["get_profile", a],
        ["archive_episode", a | {"summary": "we spoke of cats", "keywords": "cats"}],
        ["list_episodes", a],
        ["update_memory", a | {"memory_id": 1, "content": "妹の誕生日は4月25日"}],
        ["lock_memory", a | {"memory_id": 1}],
        ["delete_memory", a | {"memory_id": 1}],
        ["unlock_memory", a | {"memory_id": 1}],
        ["delete_memory", a | {"memory_id": 1}],
        ["delete_episode", a | {"episode_id": 1}],
        ["list_memories", a],
        ["set_recall_precision", a | {"precision": "strict"}],
        ["get_recall_precision", a],
        ["calibrate_threshold", a],
        ["get_queue_status", {}],
        ["get_operating_context", {}],
        ["pause_persistence", {"session_key": "s"}],
        ["persistence_status", {"session_key": "s"}],
        ["store", a | {"content": "not kept", "session_key": "s"}],
        ["resume_persistence", {"session_key": "s"}],
        ["export_memories", a | {"output_path": exported}],
        ["import_memories", {"input_path": exported, "target_agent_id": "c"}],
        ["merge_memories", {"source_agent_id": "c", "target_agent_id": "a"}],
        ["check_health", a],
        ["get_session_findings", {}],
        ["deep_check", a],
        ["check_update", {}],
        ["read_ops", {"op": "get_profile", "args": a}],
        ["write_ops", {"op": "update_profile", "args": a | {"profile": "likes dogs"}}],
        ["destructive_ops", {"op": "delete_episode", "args": a | {"episode_id": 99}}],
        ["delete_agent_data", {"agent_id": "b"}],
    ]


#: The calls above whose answer is that they did nothing, by design: a locked record, too
#: few vectors to measure, no operating context, an episode that is not there.
_REFUSED = {"delete_memory", "set_recall_precision", "calibrate_threshold", "get_operating_context", "destructive_ops"}

#: Its answer is a link to a page the service serves, so a command leaves it to one.
_NOT_COMPARED = {"open_dashboard"}


def _settled(tool: str, answer: dict) -> dict:
    """``answer`` without the order the clock gave it: records stored within one second are
    listed one way, and those stored on both sides of its end the other."""
    if tool == "list_memories":
        listed = json.loads(answer["content"][0]["text"])
        listed["memories"].sort(key=lambda row: row["id"])
        answer["content"][0]["text"] = json.dumps(listed, ensure_ascii=False)
    return answer


def _plain(value, directory: str) -> str:
    """``value`` without what differs between any two runs: moments, durations and the folder."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    # A path is escaped once for each JSON text it is in (Windows).
    text = re.sub(r"\\+", "/", text.replace('\\"', "'")).replace(directory.replace("\\", "/"), "<dir>")
    text = re.sub(r"20\d\d-\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?(\+00:00|Z)?", "<time>", text)
    return re.sub(r"""(_ms|seconds|_bytes)(['"]): [\d.]+""", r"\1\2: 0", text)


def test_every_tool_answers_the_same_as_through_a_service(real, tmp_path):  # noqa: F811
    seen = {}
    for way in ("service", "here"):
        directory = str(tmp_path / way)
        os.mkdir(directory)
        env = real | {"CPERSONA_DB_PATH": os.path.join(directory, "a.db"), "CPERSONA_EXPORT_DIR": directory}
        _open(env | {"CPERSONA_DASHBOARD_STORES_PATH": os.path.join(directory, "stores.json")})
        env["CPERSONA_DASHBOARD_STORES_PATH"] = os.path.join(directory, "stores.json")
        if way == "here":
            _stopped(env)
        calls = _every_tool(directory)
        assert {tool for tool, _ in calls} == set(TOOLS) - _NOT_COMPARED, "a tool is not compared"
        here, listed, answers = _answers(env, calls)
        assert here is (way == "here")
        _stopped(env)
        tables = "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE '%_fts%' ORDER BY name"
        kept = {name: _rows(env, f'SELECT * FROM "{name}"') for (name,) in _rows(env, tables)}
        seen[way] = (
            listed,
            [_plain(_settled(tool, answer), directory) for (tool, _), answer in zip(calls, answers, strict=True)],
            {name: _plain([[str(c) for c in row] for row in rows], directory) for name, rows in kept.items()},
        )
    names = [tool for tool, _ in calls]
    assert seen["here"][0] == seen["service"][0]
    differing = [(n, h, s) for n, h, s in zip(names, seen["here"][1], seen["service"][1], strict=True) if h != s]
    assert not differing, differing[0]
    assert seen["here"][2] == seen["service"][2]
    # Two refusals agree as well as two answers do: the calls must have done something.
    refused = {n for n, answer in zip(names, seen["here"][1], strict=True) if '"isError": true' in answer or "'ok': false" in answer}
    assert refused == _REFUSED
    assert "妹の誕生日は4月24日" in seen["here"][1][6] and "the clinic" in seen["here"][1][5]


# --- when a service is used all the same --------------------------------------------


def test_the_tools_left_to_a_service_are_tools():
    assert tool_cli.KEPT_BY_A_SERVICE | tool_cli.LONG <= set(TOOLS)
    assert not tool_cli.KEPT_BY_A_SERVICE & tool_cli.LONG


@pytest.mark.parametrize(
    "argv", [["get_session_findings"], ["pause_persistence", "--session_key", "s"]], ids=["long", "kept"]
)
def test_what_is_long_or_has_to_last_is_asked_of_a_service(noted, argv):
    assert _run(noted, *argv).returncode == 0
    assert len(_running()) == 1
    if argv[0] == "pause_persistence":
        # The next command is held by the pause, which a process of its own would not know.
        assert _text(_run(noted, "store", "x", "--agent_id", "a", "--session_key", "s"))["persisted"] is False


def test_no_service_runs_a_long_tool_here_and_refuses_one_that_has_to_last(noted):
    assert _run(noted, "get_session_findings", "--no-service").returncode == 0
    kept = _run(noted, "pause_persistence", "--no-service")
    assert kept.returncode == 2 and kept.stdout == "" and "leave out --no-service" in kept.stderr
    assert _run(noted, "tools", "--no-service").returncode == 0
    assert _running() == []


def test_no_service_is_refused_beside_a_service_and_with_a_remote_server(real):  # noqa: F811
    _open(real)
    beside = _run(real, "store", "x", "--agent_id", "a", "--no-service")
    key = service.service_key(real["CPERSONA_DB_PATH"])
    assert beside.returncode == 2 and beside.stdout == "" and f"cpersona service stop {key}" in beside.stderr
    assert _rows(real, "SELECT count(*) FROM memories") == [(0,)]
    remote = _run(real, "list_memories", "--remote", "--no-service", CPERSONA_REMOTE_URL="https://x.test/mcp/")
    assert remote.returncode == 2 and "give one of them" in remote.stderr
    # A word after `--` is a value, not the option.
    assert _text(_run(real, "store", "--agent_id", "a", "--", "--no-service"))["result"] == "stored"


def test_a_store_kept_stopped_is_refused_here_too(noted):
    service.hold(noted["CPERSONA_DB_PATH"])
    refused = _run(noted, "store", "x", "--agent_id", "a", "--no-service")
    assert refused.returncode == 2 and "cpersona service start" in refused.stderr
    assert _rows(noted, "SELECT count(*) FROM memories") == [(0,)]


# --- a store with a model -----------------------------------------------------------


class _Embeds(BaseHTTPRequestHandler):
    """A stand-in for an embedding server: a vector for each text, as slowly as asked."""

    delay = 0.0
    texts: list = []

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self.path.endswith("/embed"):
            self.send_error(404)
            return
        type(self).texts += asked["texts"]
        time.sleep(type(self).delay)
        body = json.dumps({"embeddings": [[1.0] + [0.0] * 7 for _ in asked["texts"]]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass  # the command was stopped meanwhile

    def log_message(self, *args):
        pass


@pytest.fixture
def with_model(real):  # noqa: F811
    _Embeds.delay, _Embeds.texts = 0.0, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Embeds)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {k: v for k, v in real.items() if k != "EMBEDDING_MODE"} | {
        "CPERSONA_EMBEDDING_MODE": "http",
        "CPERSONA_EMBEDDING_URL": f"http://127.0.0.1:{server.server_port}/embed",
        "CPERSONA_BLOCK_BUILD_ENABLED": "true",
    }
    _open(env)
    _stopped(env)
    yield env
    server.shutdown()
    server.server_close()


def test_a_store_with_a_model_starts_its_service_unless_asked_not_to(with_model):
    # Its user was told that there was no model, before there was one.
    listed = with_model["CPERSONA_DASHBOARD_STORES_PATH"]
    with open(listed) as fh:
        stores = json.load(fh)
    stores["stores"][0]["told"] = True
    with open(listed, "w") as fh:
        json.dump(stores, fh)
    here = _text(_run(with_model, "store", "the kettle", "--agent_id", "a", "--no-service"))
    assert here["embedded"] is True and _running() == []
    with open(listed) as fh:
        assert "told" not in json.load(fh)["stores"][0], "it is not said again should the model go"
    # The work a service does afterwards is written down for the next one.
    assert _rows(with_model, "SELECT count(*) FROM pending_memory_tasks")[0][0] > 0
    assert _text(_run(with_model, "store", "the teapot", "--agent_id", "a"))["embedded"] is True
    assert len(_running()) == 1
    deadline = time.monotonic() + 20
    while _rows(with_model, "SELECT count(*) FROM pending_memory_tasks")[0][0] and time.monotonic() < deadline:
        time.sleep(0.1)
    assert _rows(with_model, "SELECT count(*) FROM pending_memory_tasks") == [(0,)]


@pytest.mark.skipif(os.name == "nt", reason="Windows ends a process without asking it")
def test_a_command_told_to_stop_closes_its_store_and_leaves_the_call_undone(with_model):
    _Embeds.delay = 20.0
    argv = [sys.executable, "-m", "cpersona", "store", "half done", "--agent_id", "a", "--no-service"]
    done = subprocess.Popen(argv, env=with_model, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 30
    while "half done" not in _Embeds.texts and time.monotonic() < deadline:
        time.sleep(0.05)
    began = time.monotonic()
    done.send_signal(signal.SIGTERM)
    out, err = done.communicate(timeout=30)
    assert done.returncode == 128 + signal.SIGTERM and out == "", err[-2000:]
    assert time.monotonic() - began < 10
    assert not os.path.exists(with_model["CPERSONA_DB_PATH"] + "-wal"), "the store was not closed"
    assert _rows(with_model, "SELECT count(*) FROM memories") == [(0,)]


def test_the_server_waits_a_moment_until_it_has_found_that_service_too(monkeypatch):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    here = in_process.InProcess()
    here._loop = loop
    client = object.__new__(embedding_service.LocalClient)
    client._answers = asyncio.Event()
    monkeypatch.setattr(vector, "_embedding_client", client)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    threading.Timer(0.3, lambda: loop.call_soon_threadsafe(client._answers.set)).start()
    began = time.monotonic()
    here.model_answers()
    assert client._answers.is_set() and time.monotonic() - began > 0.2
    client._answers.clear()
    monkeypatch.setattr(in_process, "MODEL_ANSWER_SECS", 0.1)
    here.model_answers()  # and no longer than that
    for other in (None, object()):
        monkeypatch.setattr(vector, "_embedding_client", other)
        in_process.InProcess().model_answers()  # it has no loop to wait with
    loop.call_soon_threadsafe(loop.stop)


@pytest.mark.parametrize("tool,waits", [("store", True), ("list_memories", False)])
def test_only_what_needs_a_vector_waits_for_the_model(noted, tool, waits):
    program = (
        "import sys\nfrom cpersona import in_process, tool_cli\n"
        "in_process.wait_for_model = lambda environ: 'it did not start'\n"
        "sys.exit(tool_cli.call_tool(sys.argv[1:]))"
    )
    argv = [tool, *(["x"] if waits else []), "--agent_id", "a", "--no-service"]
    done = subprocess.run([sys.executable, "-c", program, *argv], env=noted, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    assert ("only the words of memories are used now: it did not start" in done.stderr) is waits


# --- an earlier version's service ----------------------------------------------------


@pytest.fixture
def earlier(noted, monkeypatch):
    """An earlier version's service runs for the store."""
    program = "import sys, cpersona; cpersona.__version__ = '2.7.0b1'; from cpersona.entry import run; sys.argv = ['cpersona']; run()"
    with monkeypatch.context() as patched:
        patched.setattr(service, "_service_argv", lambda: [sys.executable, "-P", "-c", program])
        started = service.ensure(noted)
    assert service.instance(int(started.url.split(":")[2].split("/")[0]), started.token)["version"] == "2.7.0b1"
    return noted


def test_an_earlier_version_s_service_is_replaced_by_one_and_not_by_a_command(earlier):
    # Its clients go on with the new service, which one command would not leave them.
    assert _text(_run(earlier, "store", "x", "--agent_id", "a"))["result"] == "stored"
    (row,) = [row for row in service.known_services() if row["running"]]
    assert row["version"] == service.__version__


@pytest.mark.parametrize("option", [[], ["--no-service"]], ids=["default", "no service"])
def test_a_service_of_this_version_that_stops_is_waited_for_and_not_taken_for_another(real, monkeypatch, option):  # noqa: F811
    _open(real)
    key = service.service_key(real["CPERSONA_DB_PATH"])
    info = service._read_info(key)
    ended, ran = service._ended, []

    def stopping(each, wait):
        # Asked only once the look has found that it answers no more.
        service._ask_to_stop(info["port"], info["token"])
        return ended(each, 15.0)

    # What an earlier version left names no service, and is cleared away.
    left = service.legacy_keys(real["CPERSONA_DB_PATH"])[0]
    service._write_info(left, info | {"key": left, "version": "2.7.0a1"})
    with monkeypatch.context() as patched:
        # It is about to stop: its record is there, it holds the store and answers no more.
        patched.setattr(service, "_probe", lambda *a, **k: ("stopping", None))
        patched.setattr(service, "_ended", stopping)
        found = service.ensure(real, any_settings=True, start=not option, run_here=lambda environ: ran.append(environ) or True)
    assert found is None and len(ran) == 1 and not service._liveness_held(key)
    assert not os.path.exists(service._info_path(key)) and not os.path.exists(service._info_path(left))


def test_a_command_is_not_asked_to_serve_where_an_earlier_version_s_service_runs(earlier):
    taken = service.ensure(earlier, any_settings=True, run_here=lambda environ: pytest.fail("the command was asked"))
    assert taken.started and service.instance(int(taken.url.split(":")[2].split("/")[0]), taken.token)["version"] == service.__version__


def test_a_service_of_any_other_version_counts_as_one(noted, monkeypatch):
    key = service.service_key(noted["CPERSONA_DB_PATH"])
    monkeypatch.setattr(service, "_liveness_held", lambda each: True)
    for version, another in (("2.7.0a1", True), ("99.0", True), (service.__version__, False)):
        service._write_info(key, {"port": 9, "token": "t", "pid": 1, "version": version, "key": key})
        assert service._served_by_another_version(key, noted["CPERSONA_DB_PATH"]) is another


def test_no_service_is_refused_beside_a_service_it_cannot_use(noted):
    # 2.7.0a1's: recorded under a key of its own, and unable to prove itself.
    legacy = service.legacy_keys(service.store_path(noted))[-1]
    held = service.hold_liveness(legacy)
    try:
        service._write_info(legacy, {"port": 9, "token": "t", "pid": os.getpid(), "version": "2.7.0a1", "key": legacy})
        with pytest.raises(service.ServiceError, match="an earlier version's CPersona service is running"):
            service.ensure(noted, any_settings=True, start=False, run_here=lambda environ: pytest.fail("the command was asked"))
        assert os.path.exists(service._info_path(legacy)), "its clients would no longer find it"
    finally:
        os.close(held)
    # Ended, it is in nobody's way.
    asked = []
    assert service.ensure(noted, any_settings=True, start=False, run_here=lambda environ: asked.append(1) or True) is None
    assert asked == [1]


def test_no_service_leaves_an_earlier_version_s_service_alone(earlier):
    before = _running()
    refused = _run(earlier, "store", "x", "--agent_id", "a", "--no-service")
    assert refused.returncode == 2 and "is running for" in refused.stderr and "Traceback" not in refused.stderr
    assert _running() == before and len(before) == 1
    assert _rows(earlier, "SELECT count(*) FROM memories") == [(0,)]


#: Stops where the server has opened the store and has not said that it answers.
_OPENING = """
import asyncio, signal, sys
from cpersona import in_process, tool_cli
# A shell that runs the tests in the background has every child ignore Ctrl-C.
signal.signal(signal.SIGINT, signal.default_int_handler)
async def held_up(self, app):
    print("opened", flush=True)
    await asyncio.sleep(120)
in_process.InProcess._serve = held_up
sys.exit(tool_cli.call_tool(["store", "x", "--agent_id", "a"]))
"""


@pytest.mark.skipif(os.name == "nt", reason="Windows ends a process without asking it")
@pytest.mark.parametrize("times", [1, 2])
def test_a_command_interrupted_while_it_opens_its_store_closes_it_and_ends(noted, times):
    done = subprocess.Popen([sys.executable, "-c", _OPENING], env=noted, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert done.stdout.readline() == "opened\n"
    for _ in range(times):
        done.send_signal(signal.SIGINT)
    try:
        _, err = done.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        done.kill()
        pytest.fail("the command did not end")
    assert done.returncode == -signal.SIGINT and "AttributeError" not in err, err[-2000:]
    # A second one may cut the closing itself short: the command ends all the same, and
    # SQLite brings the store in order when it is opened next.
    assert times > 1 or not os.path.exists(noted["CPERSONA_DB_PATH"] + "-wal"), "the store was not closed"
    assert _rows(noted, "PRAGMA integrity_check") == [("ok",)]
    assert _text(_run(noted, "store", "x", "--agent_id", "a"))["result"] == "stored"


@pytest.mark.asyncio
@pytest.mark.parametrize("measured_by", ["this version", "another version"])
async def test_a_command_reads_what_was_calibrated_back_and_measures_nothing(monkeypatch, measured_by):
    version = admin_handlers._live_fingerprint() if measured_by == "this version" else "older"
    state = {"embedding_dim": 8, "scoring_version": version, "global_threshold": 0.4, "agent_betas": {}}
    restored = []

    async def dimension():
        return 8

    monkeypatch.setattr(admin_handlers, "_read_calibration_sidecar", lambda: (state, False))
    monkeypatch.setattr(admin_handlers, "_corpus_embedding_dim", dimension)
    monkeypatch.setattr(admin_handlers, "_restore_calibration_state", restored.append)
    monkeypatch.setattr(admin_handlers, "do_calibrate_threshold", lambda *a, **k: pytest.fail("measured"))
    monkeypatch.setattr(admin_handlers, "_backup_calibration_sidecar", lambda *a: pytest.fail("replaced"))
    # The gate was never measured, for which a service would measure now.
    monkeypatch.setattr(vector, "_fused_gate_signal", None)
    found = await admin_handlers.ensure_calibrated_on_startup(True, True, measure=False)
    # Automatic calibration stands for "do not trust what is there", as it does for a service.
    assert (found["action"], restored) == ("noop", [])
    found = await admin_handlers.ensure_calibrated_on_startup(False, False, measure=False)
    assert (found["action"], restored) == (("restored", [state]) if measured_by == "this version" else ("noop", []))


# --- one writer ---------------------------------------------------------------------


def test_commands_at_once_wait_for_each_other_and_all_are_stored(noted):
    argv = [sys.executable, "-m", "cpersona", "store", "--agent_id", "a"]
    started = [subprocess.Popen([*argv, f"memory {n}"], env=noted, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n in range(4)]
    for each in started:
        _, err = each.communicate(timeout=120)
        assert each.returncode == 0, err[-2000:]
    assert _rows(noted, "SELECT count(*) FROM memories") == [(4,)]
    assert _running() == []


#: Holds the store as a command does, for as long as its input stays open.
_HOLDER = """
import sys
from cpersona import tool_cli
with tool_cli.connected(False, None, "store") as session:
    print("holding", flush=True)
    sys.stdin.read()
    session.call("store", {"agent_id": "a", "content": "written while an app waited"})
"""


def test_an_app_that_opens_the_store_meanwhile_waits_for_the_command(noted):
    key = service.service_key(noted["CPERSONA_DB_PATH"])
    # A service that ended without cleaning up left its record.
    service._write_info(key, {"port": 9, "token": "t", "pid": 1, "proof": 1})
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER], env=noted, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert holder.stdout.readline() == "holding\n"
    assert not os.path.exists(service._info_path(key))
    found = []
    app = threading.Thread(target=lambda: found.append(service.ensure(noted)))
    app.start()
    time.sleep(1.0)
    assert not found, "a second writer was started"
    holder.stdin.close()
    assert holder.wait(timeout=60) == 0
    app.join(timeout=60)
    assert found and found[0].started
    assert _rows(noted, "SELECT content FROM memories") == [("written while an app waited",)]


# --- what goes wrong ----------------------------------------------------------------


def test_a_store_that_cannot_be_opened_ends_the_command_with_2_and_says_why(noted):
    with open(noted["CPERSONA_DB_PATH"], "wb") as fh:
        fh.write(b"this is not a database, whatever its name says" * 100)
    done = _run(noted, "store", "x", "--agent_id", "a")
    assert done.returncode == 2 and done.stdout == ""
    assert "CPersona could not open" in done.stderr and "Traceback" not in done.stderr
    assert _running() == []


@pytest.mark.parametrize("other", [{"CPERSONA_DB_PATH": ""}, {"CPERSONA_MAX_CONTENT_LENGTH": "20"}], ids=["store", "setting"])
def test_a_store_is_not_served_with_settings_read_before_its_own_were_in_place(noted, other):
    program = "from cpersona import config, tool_cli\nimport sys\nsys.exit(tool_cli.call_tool(['store', 'x' * 40, '--agent_id', 'a'{}]))"

    def run(extra):
        return subprocess.run(
            [sys.executable, "-c", program.format(extra)], env=noted | other, capture_output=True, text=True, timeout=120
        )

    refused = run(", '--no-service'")
    assert refused.returncode == 2 and "had read other settings" in refused.stderr and _running() == []
    # Without the option a service is started, which reads the store's settings itself.
    assert run("").returncode == 0 and len(_running()) == 1
    assert _rows(noted, "SELECT length(content) FROM memories") == [(40,)]


# --- cpersona init ------------------------------------------------------------------


def test_a_new_store_without_a_model_is_made_with_nothing_left_running(real):  # noqa: F811
    made = _run(real, "init", "--yes")
    assert made.returncode == 0 and "Created" in made.stdout and made.stderr == ""
    assert _running() == [] and service.known_services() == []
    # Its settings are noted, so the next command and an app's relay open it with them.
    assert _text(_run(real, "store", "x", "--agent_id", "a"))["result"] == "stored"
    assert _running() == []
    assert service.ensure(real).started


def test_a_new_store_that_cannot_be_opened_is_not_claimed(real, tmp_path):  # noqa: F811
    acl = tmp_path / "acl.json"
    acl.write_text("not a table")
    refused = _run(real, "init", "--yes", CPERSONA_ACL_FILE=str(acl))
    assert refused.returncode == 1 and refused.stdout == "" and "CPersona could not open" in refused.stderr


def test_a_path_in_the_settings_may_start_at_the_home_folder(real):  # noqa: F811
    refused = _run(real | {"CPERSONA_ACL_FILE": "~/no-such-table.json", "USERPROFILE": real["HOME"]}, "init", "--yes")
    assert refused.returncode == 1 and os.path.join(real["HOME"], "no-such-table.json") in refused.stderr.replace("\\\\", "\\")


def test_a_new_store_with_a_model_is_made_by_its_service(with_model, tmp_path):
    env = with_model | {"CPERSONA_DB_PATH": str(tmp_path / "new.db")}
    assert _run(env, "init", "--yes").returncode == 0
    assert len(_running()) == 1
