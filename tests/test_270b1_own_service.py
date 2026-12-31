"""A service of a relay's own (cpersona/service.py, ``own_service`` and ``start_own``).

From 2.7.0b1 nothing serves a stdio client in the client's own process. A client
that cannot share its store's service -- a store not named by a path -- gets a
service started for it alone: the relay's child, recorded nowhere, stopped by the
relay before it exits and stopping by itself when the relay is gone. A relay that
is the first process of a container uses its store's service, and stops it before
it exits. What has to hold:

- the decision: which clients get one;
- it is started with what it needs and records itself nowhere (no record, no lock,
  no note in the list of stores), and two clients get two;
- it stops cleanly when its relay closes its input or dies, however it dies;
- the relay uses it, and stops it before returning; a service that stopped is
  started again and the client is told what was lost;
- the server refuses to serve stdio in process.

Some tests start real services in subprocesses; the rest drive the pieces.
"""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from cpersona import server, service


def _env(tmp_path, **extra) -> dict[str, str]:
    """A child's environment: this process's, without its store settings, plus these."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(service.SETTING_PREFIXES)}
    env |= {
        "CPERSONA_SERVICE_DIR": str(tmp_path / "svc"),
        "CPERSONA_DB_PATH": ":memory:",
        "EMBEDDING_MODE": "none",
        "CPERSONA_UPDATE_CHECK": "false",
        "CPERSONA_DASHBOARD_STORES": "true",
        "CPERSONA_DASHBOARD_STORES_PATH": str(tmp_path / "stores.json"),
        "STAND_IN_ALIVE_WHILE": str(tmp_path / "stand-ins-alive"),
    }
    return env | extra


@pytest.fixture(autouse=True)
def _stand_ins_end_with_the_test(tmp_path):
    """_STAND_IN, started with _env's settings, watches this file and ends when it is
    removed at teardown. On Windows, in a virtual environment, the process a relay
    starts is a launcher with the interpreter as its child, and ending it ends
    only the launcher."""
    alive = tmp_path / "stand-ins-alive"
    alive.touch()
    yield
    alive.unlink()


def _gone(pid: int, within: float = 15.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not service._alive(pid):
            return True
        time.sleep(0.05)
    return False


# --- which clients get one ---------------------------------------------------------


@pytest.mark.parametrize(("pid", "first"), [(1, True), (2, False), (4242, False)])
def test_the_first_process_of_a_container_is_known_by_its_pid_and_shares_its_store_s_service(monkeypatch, pid, first):
    # docker run -i: the relay is the container's first process. It uses its store's
    # service like any other relay (another relay in the container can join it), and
    # stops it before it exits.
    with monkeypatch.context() as m:
        # Only while asked: the test runner reads the process id too.
        m.setattr(service.os, "getpid", lambda: pid)
        found, decided = service._first_process(), service.own_service({"CPERSONA_DB_PATH": "/data/cpersona.db"})
    assert found is (os.name != "nt" and first)
    assert decided is False


def test_a_store_not_named_by_a_path_gets_one_wherever_the_relay_runs(monkeypatch):
    monkeypatch.setattr(service, "_first_process", lambda: False)
    for name in (":memory:", "file:a.db", "file:a.db?mode=memory&cache=shared"):
        assert service.own_service({"CPERSONA_DB_PATH": name}) is True
    for name in ("a.db", "/data/memory.db", "data/file.db", ""):
        assert service.own_service({"CPERSONA_DB_PATH": name}) is False


def test_the_own_setting_is_read_only_as_one(monkeypatch):
    assert service.is_own({service.OWN_SETTING: "1"}) is True
    for value in ("", "0", "true", "yes"):
        assert service.is_own({service.OWN_SETTING: value}) is False
    assert service.is_own({}) is False
    # A connection setting: it never makes two clients' stores differ.
    assert service.OWN_SETTING in service.CONNECTION_SETTINGS
    assert "CPERSONA_LOCAL_SERVICE" in service.CONNECTION_SETTINGS


# --- how it is started ---------------------------------------------------------------


def test_it_is_started_as_the_relay_s_child_with_what_it_needs(tmp_path, monkeypatch):
    seen = {}

    def popen(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        raise OSError("not started here")

    monkeypatch.setattr(service.subprocess, "Popen", popen)
    monkeypatch.chdir(tmp_path)
    env = _env(
        tmp_path,
        CPERSONA_DB_PATH="file:a.db?mode=rwc",
        CPERSONA_ACL_FILE="acl.json",
        CPERSONA_AUTH_TOKEN="the client's own",
        CPERSONA_HTTP_PORT="8402",
        CPERSONA_TOOL_SURFACE="full",
        CPERSONA_SERVICE_IDLE_MINUTES="30",
    )
    with pytest.raises(service.ServiceError, match="could not be started: not started here"):
        service.start_own(env)
    child = seen["env"]
    assert seen["argv"] == service._service_argv()
    # In the relay's own working directory, where a relative file: name names a file.
    assert seen["cwd"] == str(tmp_path)
    assert seen["stdin"] == subprocess.PIPE and seen["stdout"] == subprocess.PIPE
    # Not detached: it stays in the relay's session (and, on Windows, its job).
    assert "start_new_session" not in seen
    assert child["CPERSONA_TRANSPORT"] == "local-service" and child[service.OWN_SETTING] == "1"
    # It never stops on its own while its relay runs: a store in memory would be lost.
    assert child["CPERSONA_SERVICE_IDLE_MINUTES"] == "0"
    assert child["CPERSONA_DB_PATH"] == "file:a.db?mode=rwc"  # as given, not made a path
    assert child["CPERSONA_ACL_FILE"] == str(tmp_path / "acl.json")  # made absolute
    assert child["PYTHONSAFEPATH"] == "1"
    assert child["CPERSONA_SERVICE_TOKEN"] and len(child["CPERSONA_SERVICE_KEY"]) == 16
    for name in ("CPERSONA_AUTH_TOKEN", "CPERSONA_HTTP_PORT", "CPERSONA_TOOL_SURFACE"):
        assert name not in child


def test_a_removed_working_directory_is_a_service_error(tmp_path, monkeypatch):
    monkeypatch.setattr(service.os, "getcwd", lambda: (_ for _ in ()).throw(FileNotFoundError("gone")))
    monkeypatch.setattr(service.subprocess, "Popen", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(service.ServiceError, match="could not be started: gone"):
        service.start_own(_env(tmp_path))


# A service as far as a relay that started it can tell: it writes a line, then the
# ready line with its port (STAND_IN_READY replaces what follows the prefix; "none"
# exits without one), proves itself, answers /api/v1/instance with its key
# (STAND_IN_KEY replaces it) and pid 4242, and exits when its input closes, unless
# STAND_IN_IGNORES_INPUT is "1".
_STAND_IN = r"""
import http.server, json, os, sys, threading, time
from cpersona import service
from cpersona._vendored_mcp_common import service_proof
# Ends with the test that started it, when STAND_IN_ALIVE_WHILE is gone (see the fixture).
alive_while = os.environ.get("STAND_IN_ALIVE_WHILE")
if alive_while:
    def end_with_the_test():
        while os.path.exists(alive_while):
            time.sleep(0.1)
        os._exit(0)
    threading.Thread(target=end_with_the_test, daemon=True).start()
token = os.environ["CPERSONA_SERVICE_TOKEN"]
key = os.environ.get("STAND_IN_KEY") or os.environ["CPERSONA_SERVICE_KEY"]
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def _send(self, data, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        self._send(json.dumps({"service": "cpersona", "key": key, "pid": 4242}).encode(), "application/json")
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send(service_proof.answer(token, body, self.server.server_address[1]).encode(), "text/plain")
    def log_message(self, *args):
        pass
httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
print("a message of the service", flush=True)
ready = os.environ.get("STAND_IN_READY") or json.dumps({"port": httpd.server_address[1]})
if ready == "none":
    if os.environ.get("STAND_IN_IGNORES_INPUT") == "1":
        time.sleep(60)
    sys.exit(1)
print(service.READY_PREFIX + ready, flush=True)
if os.environ.get("STAND_IN_IGNORES_INPUT") == "1":
    time.sleep(60)
else:
    sys.stdin.buffer.read()
"""


@pytest.fixture
def stand_in(monkeypatch):
    monkeypatch.setattr(service, "_service_argv", lambda: [sys.executable, "-c", _STAND_IN])
    started = []
    real = service.start_own

    def start(*args, **kwargs):
        own = real(*args, **kwargs)
        started.append(own)
        return own

    monkeypatch.setattr(service, "start_own", start)
    yield started
    for own in started:
        if own.proc.poll() is None:
            own.proc.kill()
            own.proc.wait(5)


def test_the_port_is_read_from_the_ready_line_and_other_output_is_passed_on(tmp_path, stand_in, capfd):
    own = service.start_own(_env(tmp_path), connection="c1")
    port = int(own.service.url.rsplit(":", 1)[1].split("/", 1)[0])
    assert own.service.url == f"http://127.0.0.1:{port}/mcp/"
    assert service.instance(port, own.service.token)["key"] == own.service.key
    # The process id is the one the service gives, its own (on Windows the process
    # started can be a launcher).
    assert own.service.pid == 4242 and own.service.started and own.service.idle_minutes == 0
    deadline = time.monotonic() + 5
    err = ""
    while "a message of the service" not in err and time.monotonic() < deadline:
        err += capfd.readouterr().err
        time.sleep(0.05)
    assert "a message of the service" in err and service.READY_PREFIX not in err
    own.end()
    assert own.proc.returncode == 0


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        ({"STAND_IN_READY": "none"}, "did not start"),
        ({"STAND_IN_READY": "not json"}, "gave no port"),
        ({"STAND_IN_READY": '{"no": "port"}'}, "gave no port"),
        ({"STAND_IN_READY": json.dumps({"port": 1})}, "did not answer on port 1"),
        ({"STAND_IN_KEY": "another-key"}, "did not answer on port"),
    ],
)
def test_a_service_that_does_not_start_is_ended_and_reported_at_once(tmp_path, monkeypatch, extra, why):
    monkeypatch.setattr(service, "_service_argv", lambda: [sys.executable, "-c", _STAND_IN])
    monkeypatch.setattr(service, "START_TIMEOUT_SECS", 30.0)
    started = []
    real = subprocess.Popen

    def popen(*args, **kwargs):
        started.append(real(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(service.subprocess, "Popen", popen)
    before = time.monotonic()
    with pytest.raises(service.ServiceError, match=why):
        service.start_own(_env(tmp_path, **extra))
    # Reported when it is known, not at the deadline: one that gave no ready line
    # exited, and the end of its output says so.
    assert time.monotonic() - before < 15
    assert started[0].poll() is not None


def test_a_service_that_never_gives_its_port_is_given_up_at_the_deadline(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_service_argv", lambda: [sys.executable, "-c", _STAND_IN])
    monkeypatch.setattr(service, "START_TIMEOUT_SECS", 1.0)
    started = []
    real = subprocess.Popen
    monkeypatch.setattr(service.subprocess, "Popen", lambda *a, **k: started.append(real(*a, **k)) or started[-1])
    env = _env(tmp_path, STAND_IN_READY="none", STAND_IN_IGNORES_INPUT="1")
    with pytest.raises(service.ServiceError, match="did not start"):
        service.start_own(env)
    assert started[0].poll() is not None


def test_one_that_does_not_stop_when_asked_is_ended(tmp_path, stand_in):
    own = service.start_own(_env(tmp_path, STAND_IN_IGNORES_INPUT="1"))
    before = time.monotonic()
    own.end(wait=0.2)
    assert own.proc.returncode not in (None, 0)
    assert time.monotonic() - before < 10


# --- the real service ----------------------------------------------------------------


def test_two_clients_of_memory_get_two_services_recorded_nowhere(tmp_path):
    env = _env(tmp_path)
    first = service.start_own(env)
    try:
        second = service.start_own(env)
        try:
            assert first.service.pid != second.service.pid
            assert first.service.url != second.service.url
            for own in (first, second):
                port = int(own.service.url.rsplit(":", 1)[1].split("/", 1)[0])
                answer = service.instance(port, own.service.token)
                assert answer["key"] == own.service.key and answer["idle_minutes"] == 0
        finally:
            second.end()
        assert second.proc.returncode == 0
    finally:
        first.end()
    # Stopped by its input closing, cleanly: not ended by a signal.
    assert first.proc.returncode == 0
    # No record, no lock, no log in the service directory, and no note in the
    # list of stores: no other client may find it.
    assert not (tmp_path / "svc").exists()
    assert not (tmp_path / "stores.json").exists()


_RELAY = r"""
import sys
from cpersona import service
own = service.start_own()
print(own.service.pid, flush=True)
sys.stdin.read()
"""


def test_it_stops_by_itself_when_its_relay_is_killed(tmp_path):
    relay = subprocess.Popen(
        [sys.executable, "-c", _RELAY],
        env=_env(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        pid = int(relay.stdout.readline())
        assert service._alive(pid)
        relay.kill()  # no chance to stop it: the system closes its input
        relay.wait(10)
        assert _gone(pid), "the service outlived its relay"
    finally:
        if relay.poll() is None:
            relay.kill()


# --- the relay ---------------------------------------------------------------------------


class _Own:
    def __init__(self, token="t1", url="http://127.0.0.1:9/mcp/", running=False):
        self.service = service.Service("key-m", url, token, 7, True, 0)
        self.ended = []
        # poll(): None while it runs, its exit status once it has exited.
        self.proc = type("P", (), {"poll": staticmethod(lambda: None if running else 0)})()

    def end(self, wait=service.END_WAIT_SECS):
        self.ended.append(wait)


@pytest.mark.parametrize(("db", "first"), [(":memory:", False), ("file:a.db", False), ("file:a.db", True)])
def test_the_relay_uses_a_service_of_its_own_and_stops_it_before_returning(monkeypatch, caplog, db, first):
    monkeypatch.setenv("CPERSONA_DB_PATH", db)
    monkeypatch.setenv("CPERSONA_LOCAL_SERVICE", "off")
    monkeypatch.setattr(service, "_first_process", lambda: first)
    monkeypatch.setattr(service, "ensure", lambda *a, **k: pytest.fail("used the store's shared service"))
    own = _Own()
    monkeypatch.setattr(service, "start_own", lambda **kw: own)
    relayed = {}

    async def relay(target, connection, interval):
        relayed.update(url=target.url, token=target.token, interval=interval, ended=list(own.ended))

    monkeypatch.setattr(service, "_relay", relay)
    service.run_relay()
    # Relayed to it, with no heartbeat (it does not stop while its relay runs),
    # and stopped only once the relaying was over.
    assert relayed == {"url": own.service.url, "token": "t1", "interval": None, "ended": []}
    assert own.ended == [service.END_WAIT_SECS]
    assert "CPERSONA_LOCAL_SERVICE is no longer read" in caplog.text


def test_a_relay_whose_service_did_not_start_still_answers_its_client(monkeypatch, caplog):
    monkeypatch.setenv("CPERSONA_DB_PATH", ":memory:")
    monkeypatch.delenv("CPERSONA_LOCAL_SERVICE", raising=False)
    monkeypatch.setattr(service, "start_own", lambda **kw: (_ for _ in ()).throw(service.ServiceError("no python")))
    relayed = {}

    async def relay(target, connection, interval):
        relayed.update(url=target.url)

    monkeypatch.setattr(service, "_relay", relay)
    service.run_relay()
    # It relays with no service, and each request asks for one again.
    assert relayed == {"url": ""}
    assert "no python" in caplog.text and "no longer read" not in caplog.text


def test_a_relay_of_the_store_s_service_still_uses_the_shared_one(monkeypatch):
    monkeypatch.setenv("CPERSONA_DB_PATH", "/data/a.db")
    monkeypatch.setattr(service, "_first_process", lambda: False)
    monkeypatch.setattr(service, "start_own", lambda **kw: pytest.fail("started a service of its own"))
    found = service.Service("k", "http://127.0.0.1:9/mcp/", "shared", 7, False, 30)
    monkeypatch.setattr(service, "ensure", lambda **kw: found)
    relayed = {}

    async def relay(target, connection, interval):
        relayed.update(token=target.token, interval=interval)

    monkeypatch.setattr(service, "_relay", relay)
    service.run_relay()
    assert relayed == {"token": "shared", "interval": service.heartbeat_secs(30)}


class _Target:
    def __init__(self, url="", token=""):
        self.url, self.token = url, token


def _recovery(monkeypatch, starts):
    """A recoverer whose start_own hands out ``starts`` in turn (an exception is raised)."""
    holder = {}
    queue = list(starts)

    def start(**kw):
        nxt = queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    monkeypatch.setattr(service, "start_own", start)
    return holder, service._own_recoverer(holder, "c1")


@pytest.mark.asyncio
async def test_a_relay_without_its_service_starts_it_with_the_first_request(monkeypatch):
    first = _Own("t1")
    holder, recover = _recovery(monkeypatch, [first])
    target = _Target()
    assert await recover(target, None) is None
    assert (target.url, target.token, holder["own"]) == (first.service.url, "t1", first)
    # A second message that found no service while the first was starting it.
    assert await recover(target, None) is None
    assert holder["own"] is first


@pytest.mark.asyncio
async def test_a_service_that_stopped_is_started_again_and_the_loss_is_told(monkeypatch):
    first, second = _Own("t1"), _Own("t2", "http://127.0.0.1:10/mcp/")
    holder, recover = _recovery(monkeypatch, [second])
    holder["own"] = first
    target = _Target(first.service.url, "t1")
    told = await recover(target, "t1")
    assert told == service.OWN_RESTARTED and ":memory:" in told
    # The one that failed is ended at once, not waited for.
    assert first.ended == [0.0]
    assert (target.url, target.token, holder["own"]) == (second.service.url, "t2", second)
    # A message sent to the first one before it was replaced is told too, and does
    # not start a third.
    assert await recover(target, "t1") == service.OWN_RESTARTED
    assert holder["own"] is second and second.ended == []


@pytest.mark.asyncio
async def test_a_service_that_cannot_be_started_is_reported(monkeypatch):
    holder, recover = _recovery(monkeypatch, [service.ServiceError("no room"), service.ServiceError("no room")])
    assert await recover(_Target(), None) == "no room"
    old = _Own("t1")
    holder["own"] = old
    told = await recover(_Target(old.service.url, "t1"), "t1")
    assert told == "This client's CPersona service stopped and could not be started again: no room"
    # The next message starts one again rather than send to the one that stopped.
    assert "own" not in holder and old.ended == [0.0]


# --- the server ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_server_refuses_to_serve_stdio_in_process(monkeypatch):
    monkeypatch.setenv("CPERSONA_TRANSPORT", "stdio")
    monkeypatch.delenv("CPERSONA_ACL_FILE", raising=False)

    async def opened():
        pytest.fail("the database was opened before the refusal")

    monkeypatch.setattr(server, "init_db", opened)
    with pytest.raises(RuntimeError, match="not served in process"):
        await server.main()


def test_the_service_tells_its_relay_the_port_on_one_line(capsys):
    server._tell_relay_the_port(4321)
    out = capsys.readouterr().out
    assert out == service.READY_PREFIX + '{"port": 4321}\n'


@pytest.mark.asyncio
async def test_the_service_stops_once_its_input_closes(monkeypatch):
    read, write = os.pipe()
    stdin = os.fdopen(read, "r")
    monkeypatch.setattr(sys, "stdin", stdin)
    stopped = asyncio.Event()
    server._stop_when_input_ends(stopped.set, asyncio.get_running_loop())
    os.write(write, b"anything the relay sends is read past\n")
    await asyncio.sleep(0.2)
    assert not stopped.is_set()
    os.close(write)
    await asyncio.wait_for(stopped.wait(), 5)
    stdin.close()


# --- the same, held line by line in this process ------------------------------------
#
# The tests above that start real services see these lines only from a subprocess,
# and some of the in-process ones passed whatever the line chose. The ones below
# run each line here and check what it chose.


class _Os:
    """``os`` as service.py sees it, with another ``name`` and ``getpid``. Patched in
    the module only: os.name itself, changed for the whole process, makes pathlib
    build Windows paths, which breaks pytest's own reporting."""

    def __init__(self, name, pid=None):
        self.name, self._pid = name, pid

    def getpid(self):
        return self._pid if self._pid is not None else os.getpid()

    def __getattr__(self, attr):
        return getattr(os, attr)


def test_pid_1_on_windows_is_not_the_first_process_of_a_container(monkeypatch):
    # The name compared by value: one built at run time is not the interned literal.
    monkeypatch.setattr(service, "os", _Os("".join(["n", "t"]), 1))
    assert service._first_process() is False
    monkeypatch.setattr(service, "os", _Os("posix", 1))
    assert service._first_process() is True


def test_its_window_is_hidden_on_windows_only(tmp_path, monkeypatch):
    seen = {}

    def popen(argv, **kwargs):
        seen.update(kwargs)
        raise OSError("not started here")

    monkeypatch.setattr(service.subprocess, "Popen", popen)
    monkeypatch.setattr(service, "os", _Os("posix"))
    with pytest.raises(service.ServiceError):
        service.start_own(_env(tmp_path))
    assert seen["creationflags"] == 0
    monkeypatch.setattr(service.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(service, "os", _Os("".join(["n", "t"])))
    with pytest.raises(service.ServiceError):
        service.start_own(_env(tmp_path))
    assert seen["creationflags"] == 0x08000000


def test_its_token_carries_32_random_bytes(tmp_path, monkeypatch):
    seen = {}

    def popen(argv, **kwargs):
        seen.update(kwargs)
        raise OSError("not started here")

    monkeypatch.setattr(service.subprocess, "Popen", popen)
    with pytest.raises(service.ServiceError):
        service.start_own(_env(tmp_path))
    # secrets.token_urlsafe(32): 43 characters of base64 with no padding.
    assert len(seen["env"]["CPERSONA_SERVICE_TOKEN"]) == 43


@pytest.mark.skipif(os.name == "nt", reason="Windows does not let the working directory of a process be removed")
def test_a_store_that_cannot_be_made_a_path_is_named_as_given(tmp_path, monkeypatch):
    # With the working directory gone a relative store cannot be made absolute,
    # and the error names the store the client set.
    monkeypatch.setattr(service.os, "getcwd", lambda: (_ for _ in ()).throw(FileNotFoundError("gone")))
    monkeypatch.setattr(service.subprocess, "Popen", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(service.ServiceError, match="for rel/a.db could not be started"):
        service.start_own(_env(tmp_path, CPERSONA_DB_PATH="rel/a.db"))


class _Proc:
    """A started service as start_own sees it: its output, its input, its pid."""

    def __init__(self, port=5):
        import threading

        self.done = threading.Event()  # its output stays open until this is set
        self.stdout = self._output(port)
        self.stdin = open(os.devnull, "wb")
        self.pid = 99

    def poll(self):
        return None

    def _output(self, port):
        yield (service.READY_PREFIX + json.dumps({"port": port}) + "\n").encode()
        self.done.wait(10)


def _probed(monkeypatch, answer):
    """start_own on a stand-in process whose probe gives ``answer(key)``; the ends asked for."""
    seen, ended = {}, []

    def popen(argv, **kwargs):
        seen.update(kwargs, proc=_Proc())
        return seen["proc"]

    monkeypatch.setattr(service.subprocess, "Popen", popen)
    seen["timeouts"] = []

    def probe(port, token, connection, timeout):
        seen["timeouts"].append(timeout)
        return answer(seen["env"]["CPERSONA_SERVICE_KEY"])

    monkeypatch.setattr(service, "_probe", probe)
    monkeypatch.setattr(service.Own, "end", lambda self, wait=service.END_WAIT_SECS: ended.append(wait))
    return seen, ended


def _copy(s: str) -> str:
    return "".join(list(s))  # equal, and not the same object


def test_a_service_that_answers_with_its_key_is_used(tmp_path, monkeypatch):
    seen, ended = _probed(monkeypatch, lambda key: (_copy(service.ANSWERED), {"key": _copy(key), "pid": 4242}))
    own = service.start_own(_env(tmp_path))
    assert own.service.url == "http://127.0.0.1:5/mcp/" and own.service.pid == 4242
    assert own.service.token == seen["env"]["CPERSONA_SERVICE_TOKEN"] and ended == []
    # Its output is read on a thread that does not hold the relay open at exit.
    import threading

    readers = [t for t in threading.enumerate() if t.name == "cpersona-own-service-output"]
    seen["proc"].done.set()
    assert readers and all(t.daemon for t in readers)


@pytest.mark.parametrize(
    "answer",
    [
        lambda key: (service.ANSWERED, {"key": key + "0"}),
        lambda key: (service.ANSWERED, {"key": key[:-1]}),
        lambda key: (service.ABSENT, {"key": key}),
        lambda key: (service.ANSWERED, None),
    ],
    ids=["a-longer-key", "a-shorter-key", "absent", "no-answer"],
)
def test_a_service_that_does_not_answer_as_itself_is_ended_at_once(tmp_path, monkeypatch, answer):
    seen, ended = _probed(monkeypatch, answer)
    with pytest.raises(service.ServiceError, match="did not answer on port 5"):
        service.start_own(_env(tmp_path))
    seen["proc"].done.set()
    # Ended without waiting: it is not the service this relay started, or not yet.
    assert ended == [0]


def test_the_relay_trusts_no_proxy_and_asks_its_service_to_prove_itself(monkeypatch):
    monkeypatch.setenv("CPERSONA_DB_PATH", ":memory:")
    monkeypatch.setattr(service, "start_own", lambda **kw: _Own())
    relayed = {}

    async def relay(target, connection, interval):
        relayed.update(trust_env=target.trust_env, prove=target.prove)

    monkeypatch.setattr(service, "_relay", relay)
    service.run_relay()
    assert relayed == {"trust_env": False, "prove": True}


@pytest.mark.asyncio
async def test_the_service_a_message_failed_on_is_known_by_its_token_s_value(monkeypatch):
    first, second = _Own("t1"), _Own("t2", "http://127.0.0.1:10/mcp/")
    holder, recover = _recovery(monkeypatch, [second])
    holder["own"] = first
    assert await recover(_Target(first.service.url, "t1"), _copy("t1")) == service.OWN_RESTARTED
    assert holder["own"] is second and first.ended == [0.0]


@pytest.mark.asyncio
async def test_a_message_sent_to_an_older_service_starts_none(monkeypatch):
    # Its token sorts after the current one's: only the same token restarts.
    holder, recover = _recovery(monkeypatch, [])
    current = _Own("a")
    holder["own"] = current
    assert await recover(_Target(current.service.url, "a"), "b") == service.OWN_RESTARTED
    assert holder["own"] is current and current.ended == []


@pytest.mark.asyncio
async def test_input_is_read_to_its_end_however_much_comes_first(monkeypatch):
    import threading

    read, write = os.pipe()
    stdin = os.fdopen(read, "r")
    monkeypatch.setattr(sys, "stdin", stdin)
    stopped = asyncio.Event()
    server._stop_when_input_ends(stopped.set, asyncio.get_running_loop())
    try:
        # More than one read's worth: a reader that stopped after the first would stop here.
        await asyncio.to_thread(os.write, write, b"x" * 70000)
        await asyncio.sleep(0.3)
        assert not stopped.is_set()
        # A thread that does not hold the service open at exit.
        reader = [t for t in threading.enumerate() if t.name == "cpersona-relay-input"]
        assert reader and all(t.daemon for t in reader)
    finally:
        os.close(write)  # lets the reader end whatever was asserted
    await asyncio.wait_for(stopped.wait(), 5)
    stdin.close()


class _Served(Exception):
    pass


async def _drive_main(monkeypatch, transport, own=False, command=False, client=None):
    """Run main() up to serving under ``transport``; what it held, noted and served."""
    from cpersona import known_stores, tasks

    monkeypatch.setenv("CPERSONA_TRANSPORT", transport)
    monkeypatch.setenv("CPERSONA_AUTH_TOKEN", "t")
    monkeypatch.setenv("CPERSONA_SERVICE_TOKEN", "s")
    monkeypatch.delenv("CPERSONA_ACL_FILE", raising=False)
    if own:
        monkeypatch.setenv(service.OWN_SETTING, "1")
    else:
        monkeypatch.delenv(service.OWN_SETTING, raising=False)
    did = {"held": 0, "noted": [], "served": None}
    told_, queue, background = [], [], []

    async def nothing():
        pass

    def held():
        did["held"] += 1

    def serve(name):
        async def run():
            did["served"] = name
            raise _Served(name)

        return run

    monkeypatch.setattr(server, "init_db", nothing)
    monkeypatch.setattr(server, "close_db", nothing)
    monkeypatch.setattr(server, "install_mgp_validation_filter", lambda: None)
    monkeypatch.setattr(server, "_hold_service_liveness", held)
    monkeypatch.setattr(known_stores, "remember", lambda path, settings, told: did["noted"].append((path, settings)) or told_.append(told))
    monkeypatch.setattr(server, "_run_http_server", serve("http"))
    monkeypatch.setattr(server, "_run_local_service", serve("local"))
    monkeypatch.setattr(tasks, "_task_queue", tasks._task_queue)
    if command:
        did |= {"told": told_, "queue": queue, "background": background}

        async def one_command(app):
            did["served"] = "command"
            headers = {"Host": f"127.0.0.1:{server.in_process.PORT}", "Authorization": "Bearer s"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as asking:
                did["answers"] = (await asking.get("/api/v1/instance")).status_code
                did["page"] = (await asking.post("/api/v1/dashboard/link")).status_code
            queue.append(tasks._task_queue is not None and tasks._task_queue._task is None)

        async def found():
            background.append("index")

        monkeypatch.setattr(server.vector, "build_embedding_client", lambda: client)
        monkeypatch.setattr(server, "_schedule_startup_calibration", lambda: background.append("calibration"))
        monkeypatch.setattr(server, "_schedule_startup_update_check", lambda: background.append("release"))
        monkeypatch.setattr(server.vector_backfill, "queue_vector_backfill", lambda why: background.append("vectors"))
        monkeypatch.setattr(server.blocks, "queue_backfill", lambda: background.append("blocks"))
        monkeypatch.setattr(server.block_index, "on_startup", found)
        monkeypatch.setattr(server.vector_index, "on_startup", found)

        async def read_back(auto, changed, measure):
            background.append(("calibration", auto, changed, measure))

        monkeypatch.setattr(server, "ensure_calibrated_on_startup", read_back)
        await server.main(serve=one_command)
        return did
    with pytest.raises(_Served):
        await server.main()
    return did


@pytest.mark.asyncio
async def test_main_serves_http_and_notes_the_store_with_no_settings(monkeypatch):
    did = await _drive_main(monkeypatch, "streamable-http")
    assert did == {"held": 0, "noted": [(server.config.DB_PATH, None)], "served": "http"}


@pytest.mark.asyncio
async def test_main_serves_the_store_s_service_held_and_noted_with_its_settings(monkeypatch):
    did = await _drive_main(monkeypatch, "local-service")
    assert did == {"held": 1, "noted": [(server.config.DB_PATH, service.store_settings())], "served": "local"}


@pytest.mark.asyncio
async def test_main_serves_a_relay_s_own_service_without_holding_its_store(monkeypatch):
    did = await _drive_main(monkeypatch, "local-service", own=True)
    assert did == {"held": 0, "noted": [(server.config.DB_PATH, service.store_settings())], "served": "local"}


class _Client:
    async def initialize(self):
        pass

    async def close(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("client,told", [(None, None), (_Client(), False)], ids=["no model", "a model"])
async def test_main_serves_a_command_and_begins_nothing_that_would_outlast_it(monkeypatch, client, told):
    did = await _drive_main(monkeypatch, "local-service", command=True, client=client)
    assert did["served"] == "command" and did["noted"] == [(server.config.DB_PATH, service.store_settings())]
    # Tasks are taken and not run; what was calibrated is read back.
    assert did["queue"] == [True] and did["background"] == [("calibration", False, False, False)]
    # It answers as a service does, but for a page that would go with the command.
    assert (did["answers"], did["page"]) == (200, 503)
    # A store with a model: should that go, its user is told again.
    assert did["told"] == [told]


@pytest.mark.asyncio
async def test_a_store_whose_user_agrees_to_a_model_meanwhile_is_told_again_should_it_go(monkeypatch):
    from cpersona import known_stores

    built, noted = [None, _Client()], []

    async def nothing(*args):
        pass

    monkeypatch.setattr(server.config, "EMBEDDING_CONFIGURED", False)
    monkeypatch.setattr(server.vector, "_embedding_client", None)
    monkeypatch.setattr(server.vector, "build_embedding_client", lambda: built.pop(0))
    monkeypatch.setattr(server.embedding_service, "AGREEMENT_CHECK_SECS", 0)
    monkeypatch.setattr(server.vector_backfill, "queue_vector_backfill", nothing)
    monkeypatch.setattr(server.blocks, "queue_backfill", nothing)
    monkeypatch.setattr(known_stores, "remember", lambda path, told: noted.append((path, told)))
    await server._embedding_in_use()
    assert built == [] and noted == [(server.config.DB_PATH, False)]


@pytest.mark.parametrize("db", [":memory:", "file:a.db", "file:a.db?mode=memory&cache=shared"])
def test_a_store_that_is_not_a_path_is_never_noted(tmp_path, monkeypatch, db):
    from cpersona import known_stores

    monkeypatch.setattr(server.config, "DASHBOARD_STORES", True)
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(tmp_path / "stores.json"))
    known_stores.remember(str(tmp_path / "a.db"), None)
    assert (tmp_path / "stores.json").exists()
    (tmp_path / "stores.json").unlink()
    known_stores.remember(db, {"CPERSONA_DB_PATH": db})
    assert not (tmp_path / "stores.json").exists()


def test_a_service_slow_to_answer_is_asked_again_until_it_does(tmp_path, monkeypatch):
    answers = []

    def answer(key):
        answers.append(key)
        return (service.BUSY, {"key": key}) if len(answers) < 3 else (service.ANSWERED, {"key": key})

    seen, ended = _probed(monkeypatch, answer)
    own = service.start_own(_env(tmp_path))
    seen["proc"].done.set()
    assert len(answers) == 3 and own.service.url == "http://127.0.0.1:5/mcp/" and ended == []


def test_a_service_still_slow_at_the_deadline_is_given_up(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "START_TIMEOUT_SECS", 0.3)
    seen, ended = _probed(monkeypatch, lambda key: (service.BUSY, {"key": key}))
    started = time.monotonic()
    with pytest.raises(service.ServiceError, match="did not answer on port 5"):
        service.start_own(_env(tmp_path))
    seen["proc"].done.set()
    assert ended == [0] and time.monotonic() - started < 10


# The state as _probe gives it, and an equal copy: it is told by its value either way.
@pytest.mark.parametrize("state", [service.ANSWERED, _copy(service.ANSWERED)], ids=["constant", "copy"])
@pytest.mark.asyncio
async def test_a_message_its_running_service_refused_goes_to_it_again(monkeypatch, state):
    holder, recover = _recovery(monkeypatch, [])
    running = _Own("token-1", running=True)
    holder["own"] = running

    def probe(port, token, connection, timeout):
        assert (port, token) == (9, "token-1")
        return state, {"key": _copy("key-m")}

    monkeypatch.setattr(service, "_probe", probe)
    # Nothing ended, nothing started: the store it holds in memory is kept.
    assert await recover(_Target(running.service.url, "token-1"), _copy("token-1")) is None
    assert holder["own"] is running and running.ended == []


@pytest.mark.parametrize(
    "probed",
    [(service.ABSENT, None), (service.BUSY, None), (service.ANSWERED, {"key": "key-a"}), (service.ANSWERED, {"key": "key-z"})],
    ids=["absent", "busy", "a-key-before-its-own", "a-key-after-its-own"],
)
@pytest.mark.asyncio
async def test_a_running_service_that_does_not_answer_as_itself_is_started_again(monkeypatch, probed):
    second = _Own("t2", "http://127.0.0.1:10/mcp/")
    holder, recover = _recovery(monkeypatch, [second])
    running = _Own("t1", running=True)
    holder["own"] = running
    monkeypatch.setattr(service, "_probe", lambda port, token, connection, timeout: probed)
    assert await recover(_Target(running.service.url, "t1"), "t1") == service.OWN_RESTARTED
    assert holder["own"] is second and running.ended == [0.0]


def test_the_store_s_service_never_inherits_the_own_setting(monkeypatch):
    seen = {}

    def spawn(child, log):
        seen.update(child)
        raise OSError("not started here")

    monkeypatch.setattr(service, "_spawn", spawn)
    with pytest.raises(service.ServiceError):
        service._start("k", "/data/a.db", {}, {service.OWN_SETTING: "1", "CPERSONA_DB_PATH": "/data/a.db"}, None)
    assert seen["CPERSONA_TRANSPORT"] == "local-service" and service.OWN_SETTING not in seen


@pytest.mark.parametrize(("now", "before"), [("t2", "t1"), ("t1", "t2")], ids=["after", "before"])
@pytest.mark.asyncio
async def test_a_message_sent_to_the_service_it_replaced_is_told_even_while_the_new_one_answers(monkeypatch, now, before):
    holder, recover = _recovery(monkeypatch, [])
    current = _Own(now, "http://127.0.0.1:10/mcp/", running=True)
    holder["own"] = current
    monkeypatch.setattr(service, "_probe", lambda port, token, connection, timeout: (service.ANSWERED, {"key": "key-m"}))
    # Sent with the token of the one before: what that one held is gone, and the client is told.
    assert await recover(_Target(current.service.url, now), before) == service.OWN_RESTARTED
    assert holder["own"] is current and current.ended == []


# --- the first process of a container -----------------------------------------------


def _relay_as(monkeypatch, first, during=None, stopped=True):
    """run_relay to the store's service at port 9, as the first process or not; what it asked."""
    import signal

    monkeypatch.setenv("CPERSONA_DB_PATH", "/data/a.db")
    monkeypatch.setattr(service, "_first_process", lambda: first)
    monkeypatch.setattr(service, "start_own", lambda **kw: pytest.fail("started a service of its own"))
    found = service.Service("k", "http://127.0.0.1:9/mcp/", "shared", 7, False, 30)
    monkeypatch.setattr(service, "ensure", lambda **kw: found)
    did = {"asked": [], "waited": [], "handler": None}
    monkeypatch.setattr(service, "_ask_to_stop", lambda port, token, proven=True: did["asked"].append((port, token)))
    monkeypatch.setattr(service, "_ended", lambda key, wait: did["waited"].append((key, wait)) or stopped)

    async def relay(target, connection, interval):
        did["handler"] = signal.getsignal(signal.SIGTERM)
        did["asked_while_relaying"] = list(did["asked"])
        if during:
            await during()

    monkeypatch.setattr(service, "_relay", relay)
    return did


def test_a_first_process_relay_stops_the_store_s_service_before_it_exits(monkeypatch):
    import signal

    def placed_here(*_):
        pass

    original = signal.signal(signal.SIGTERM, placed_here)
    try:
        did = _relay_as(monkeypatch, True)
        service.run_relay()
        after = signal.getsignal(signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, original)
    # Not while it relays: when its client has closed, and then it waits for the stop.
    assert did["asked_while_relaying"] == [] and did["asked"] == [(9, "shared")]
    assert did["waited"] == [(service.service_key("/data/a.db"), service.END_WAIT_SECS)]
    # SIGTERM exits it while it relays, and what was there is put back after.
    assert did["handler"] is service._exit_when_told and after is placed_here


@pytest.mark.parametrize("stopped", [True, False])
def test_a_service_that_has_not_stopped_in_time_is_reported(monkeypatch, caplog, stopped):
    _relay_as(monkeypatch, True, stopped=stopped)
    with caplog.at_level("WARNING", logger=service.logger.name):
        service.run_relay()
    warned = [r for r in caplog.records if "has not stopped" in r.getMessage()]
    assert len(warned) == (0 if stopped else 1)


def test_what_took_the_port_of_the_service_is_not_told_its_token_at_the_end(monkeypatch):
    heard = []

    class Stranger(BaseHTTPRequestHandler):
        def do_POST(self):
            heard.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    monkeypatch.setattr(service, "_first_process", lambda: True)
    with HTTPServer(("127.0.0.1", 0), Stranger) as there:
        threading.Thread(target=there.serve_forever, daemon=True).start()
        with service._stop_on_exit(_Target(f"http://127.0.0.1:{there.server_port}/mcp/", "shared"), ""):
            pass
        there.shutdown()
    assert heard and heard == [("/api/v1/proof", None)] * len(heard)


def test_any_other_relay_leaves_the_store_s_service_running(monkeypatch):
    import signal

    before = signal.getsignal(signal.SIGTERM)
    did = _relay_as(monkeypatch, False)
    service.run_relay()
    assert did["asked"] == [] and did["waited"] == [] and did["handler"] is before


@pytest.mark.skipif(os.name == "nt", reason="os.kill with SIGTERM ends a Windows process at once")
def test_sigterm_ends_a_first_process_relay_through_its_stop(monkeypatch):
    import signal

    async def told_to_stop():
        # Sent only to a handler that exits: without one, SIGTERM would end the test run.
        assert signal.getsignal(signal.SIGTERM) is service._exit_when_told
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(5)
        pytest.fail("SIGTERM did not end the relay")

    did = _relay_as(monkeypatch, True, told_to_stop)
    with pytest.raises(SystemExit) as ended:
        service.run_relay()
    assert ended.value.code == 128 + signal.SIGTERM
    assert did["asked"] == [(9, "shared")]


@pytest.mark.skipif(os.name == "nt", reason="os.kill with SIGTERM ends a Windows process at once")
def test_sigterm_ends_a_first_process_relay_s_own_service_too(monkeypatch):
    import signal

    monkeypatch.setenv("CPERSONA_DB_PATH", "file:a.db")
    monkeypatch.setattr(service, "_first_process", lambda: True)
    own = _Own()
    monkeypatch.setattr(service, "start_own", lambda **kw: own)

    async def relay(target, connection, interval):
        # Sent only to a handler that exits: without one, SIGTERM would end the test run.
        assert signal.getsignal(signal.SIGTERM) is service._exit_when_told
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(5)
        pytest.fail("SIGTERM did not end the relay")

    monkeypatch.setattr(service, "_relay", relay)
    with pytest.raises(SystemExit):
        service.run_relay()
    # A file: store is on disk: it is stopped, not killed with the namespace.
    assert own.ended == [service.END_WAIT_SECS]


# A first-process relay whose service is found at a port nothing listens on: it
# answers a request with an error, and says when its cleanup asks the service to stop.
_TOLD_TO_STOP = r"""
import socket, sys
from cpersona import entry, service

free = socket.socket()
free.bind(("127.0.0.1", 0))
port = free.getsockname()[1]
free.close()
service._first_process = lambda: True
service.ensure = lambda **kw: service.Service("k", f"http://127.0.0.1:{port}/mcp/", "t", 7, False, 30)
service._ask_to_stop = lambda *a, **k: print("asked the service to stop", file=sys.stderr, flush=True)
service._ended = lambda key, wait: True
sys.argv = ["cpersona"]
entry.run()
"""


@pytest.mark.skipif(os.name == "nt", reason="os.kill with SIGTERM ends a Windows process at once")
def test_a_first_process_relay_told_to_stop_with_its_input_open_exits_as_told(tmp_path):
    # docker stop: SIGTERM while the client still holds the relay's input. The
    # thread that reads it waits holding the lock of sys.stdin.buffer, and Python's
    # shutdown aborted on that lock after the cleanup had stopped the service: 133
    # in a container, -6 (SIGABRT) here.
    import signal

    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    with open(tmp_path / "stderr.txt", "w") as err:
        proc = subprocess.Popen(
            [sys.executable, "-c", _TOLD_TO_STOP],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=err,
            env=_env(tmp_path, CPERSONA_DB_PATH=str(tmp_path / "a.db")),
        )
        try:
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            proc.stdin.flush()
            # Answered, so the reader has gone back to waiting for the next line.
            assert proc.stdout.readline()
            time.sleep(0.2)
            proc.send_signal(signal.SIGTERM)
            code = proc.wait(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdin.close()
            proc.stdout.close()
    logged = (tmp_path / "stderr.txt").read_text()
    assert "asked the service to stop" in logged and "Fatal Python error" not in logged, logged[-2000:]
    assert code == 128 + signal.SIGTERM


def _entry_relay_raising(monkeypatch, raised):
    """entry.run as the stdio entry, with a relay that raises ``raised``; the codes
    it ended the process with, through os._exit."""
    from cpersona import entry

    monkeypatch.setattr(sys, "argv", ["cpersona"])
    monkeypatch.delenv("CPERSONA_TRANSPORT", raising=False)

    def relay():
        raise raised

    monkeypatch.setattr(service, "run_relay", relay)
    exited = []
    monkeypatch.setattr(entry.os, "_exit", exited.append)
    return entry.run, exited


def test_the_entry_ends_a_relay_told_to_stop_with_the_code_it_was_told(monkeypatch):
    run, exited = _entry_relay_raising(monkeypatch, service.ToldToStop(143))
    run()
    assert exited == [143]


def test_any_other_exit_of_a_relay_is_left_to_python(monkeypatch):
    run, exited = _entry_relay_raising(monkeypatch, SystemExit(1))
    with pytest.raises(SystemExit) as ended:
        run()
    assert ended.value.code == 1 and exited == []


def test_a_relay_whose_store_cannot_be_resolved_does_not_wait_on_it(monkeypatch):
    did = _relay_as(monkeypatch, True)
    monkeypatch.setattr(service, "_store_key", lambda: "")
    service.run_relay()
    assert did["asked"] == [(9, "shared")] and did["waited"] == []


@pytest.mark.skipif(os.name == "nt", reason="Windows does not let the working directory of a process be removed")
def test_a_store_key_needs_a_working_directory(monkeypatch):
    monkeypatch.setenv("CPERSONA_DB_PATH", "rel/a.db")
    monkeypatch.setattr(service.os, "getcwd", lambda: (_ for _ in ()).throw(FileNotFoundError("gone")))
    assert service._store_key() == ""


class _Clock:
    """``time`` as service.py sees it, with a monotonic clock the test moves."""

    def __init__(self, now):
        self.now = now

    def monotonic(self):
        return self.now

    def __getattr__(self, attr):
        return getattr(time, attr)


# A clock read long after boot, and one read just after: the time left is the
# deadline less the clock, which no other arithmetic of the two gives at both.
@pytest.mark.parametrize("start", [1000.0, 1.0])
def test_a_slow_service_is_asked_until_the_clock_passes_the_deadline_and_no_longer(tmp_path, monkeypatch, start):
    clock = _Clock(start)
    monkeypatch.setattr(service, "time", clock)
    monkeypatch.setattr(service, "START_TIMEOUT_SECS", 3.0)
    asked = []

    def answer(key):
        asked.append(clock.now)
        if len(asked) > 20:
            pytest.fail("asked long past the deadline")
        clock.now += 1.0
        # Not the constant itself: busy is told by its value.
        return _copy(service.BUSY), None

    seen, ended = _probed(monkeypatch, answer)
    with pytest.raises(service.ServiceError, match="did not answer on port 5"):
        service.start_own(_env(tmp_path))
    seen["proc"].done.set()
    # The deadline is 3 seconds on: asked then, which is not past it, and not after.
    assert asked == [start, start + 1, start + 2, start + 3] and ended == [0]
    # Each time given what is left until the deadline, and never less than the
    # 2 seconds after which Windows refuses a port nothing listens on.
    assert seen["timeouts"] == [3.0, service.PROBE_TIMEOUT_SECS, service.PROBE_TIMEOUT_SECS, service.PROBE_TIMEOUT_SECS]
