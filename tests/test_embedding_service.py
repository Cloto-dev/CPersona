"""Using the local embedding service with nothing configured (cpersona/embedding_service.py).

The service these tests find and start is ``fake_resident_embedding.py``, a real process
that keeps the record, the proof and the token as CEmbedding's local service does. Each
test has a home directory of its own, with the agreement and small stand-ins for the
model's files in it.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

import httpx
import pytest
import pytest_asyncio

from cpersona import acl, blocks, checks, config, database, embedding_model, embedding_service, generation, health
from cpersona import admin_handlers, in_process, maintenance_handlers, memory_handlers, nodes, server, service, tasks, vector, vector_backfill
from cpersona._vendored_mcp_common import fileperms, resident, resident_client
from cpersona._vendored_mcp_common.embedding_client import EmbeddingClient, EmbedOutcome
from cpersona._vendored_mcp_common.resident_client import Unavailable
from cpersona.isolation import isolation_where
from tests import fake_resident_embedding as fake

FAKE = os.path.abspath(fake.__file__)
FILES = {"model.onnx": b"graph " * 50, "tokenizer.json": b"tokenizer", "sentencepiece.bpe.model": b"pieces"}
DIGESTS = {
    "graph": hashlib.sha256(FILES["model.onnx"]).hexdigest(),
    "tokenizer": hashlib.sha256(FILES["tokenizer.json"]).hexdigest(),
}

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stand-in service ends on SIGTERM")


class Home:
    """The home directory of one test, and what its service did."""

    def __init__(self, path):
        self.path = path
        self.dir = path / ".cembedding"
        self.children = []  # each service a client here started
        self.agree()
        self.behave()

    def agree(self) -> None:
        directory = embedding_model.model_dir()
        os.makedirs(directory, mode=0o700, exist_ok=True)
        for name, data in FILES.items():
            with open(os.path.join(directory, name), "wb") as fh:
                fh.write(data)
        resident.write_record(embedding_model.record_path(), embedding_model._agreement())

    def behave(self, **how) -> None:
        # In one step: a service may be reading it.
        (self.dir / "fake.new").write_text(json.dumps({"digests": DIGESTS, **how}))
        os.replace(self.dir / "fake.new", self.dir / "fake.json")

    def log(self, event: str | None = None) -> list[dict]:
        path = self.dir / "fake.log"
        lines = path.read_text().splitlines() if path.exists() else []
        seen = [json.loads(line) for line in lines]
        return [e for e in seen if event is None or e["event"] == event]

    def texts(self) -> list[str]:
        return [t for e in self.log("request") for t in e.get("texts", [])]

    def record(self) -> dict | None:
        return resident.load_record(str(self.dir / "service.json"))

    def kill(self, how=signal.SIGTERM) -> None:
        """End the services this test started, and wait for them to be gone."""
        for child in list(self.children):  # not the one a client starts in its place meanwhile
            # By its number: on macOS it may be a job of launchd's, not a child of this process.
            if child.alive():
                os.kill(child.pid, how)
            wait_until(lambda child=child: not child.alive(), "a service to be gone")


def wait_until(done, what: str, seconds: float = 15.0):
    give_up = time.monotonic() + seconds
    while not (value := done()):
        assert time.monotonic() < give_up, f"waited {seconds} s for {what}"
        time.sleep(0.02)
    return value


def looks_ended() -> None:
    wait_until(lambda: not [t for t in threading.enumerate() if t.name.startswith("find ")], "the looks to end")


async def soon(done, what: str, seconds: float = 15.0):
    """``wait_until`` with the event loop running meanwhile."""
    give_up = time.monotonic() + seconds
    while not (value := done()):
        assert time.monotonic() < give_up, f"waited {seconds} s for {what}"
        await asyncio.sleep(0.02)
    return value


@pytest.fixture
def home(monkeypatch, tmp_path):
    """A user who configured nothing, agreed to the model and installed the package."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(config, "EMBEDDING_MODE", "none")
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", False)
    monkeypatch.setattr(
        embedding_model,
        "FILES",
        tuple(embedding_model.ModelFile(n, n, len(d), hashlib.sha256(d).hexdigest()) for n, d in FILES.items()),
    )
    monkeypatch.setattr(embedding_model, "package_missing", lambda: None)
    monkeypatch.setattr(embedding_service, "_argv", lambda: [sys.executable, "-P", FAKE])
    health._reset()
    home = Home(tmp_path)
    launch = service.launch

    def launched(*args):
        home.children.append(launch(*args))
        return home.children[-1]

    monkeypatch.setattr(service, "launch", launched)
    yield home
    looks_ended()
    home.kill(signal.SIGKILL)
    health._reset()


@pytest_asyncio.fixture
async def client(home, monkeypatch):
    """The client the server would build, installed; nothing has been looked for yet."""
    built = vector.build_embedding_client()
    await built.initialize()
    monkeypatch.setattr(vector, "_embedding_client", built)
    yield built
    await built.close()


async def _in_use(client) -> None:
    client.finder.seek()
    await soon(lambda: client.finder.state()[0] == "in_use", "the service to be found")
    await asyncio.wait_for(client.answers(), 15)  # what the finding thread left for the loop


# ---- What decides whether it is used


def test_a_user_who_agreed_and_configured_nothing_gets_the_local_service(home, monkeypatch):
    built = vector.build_embedding_client()
    assert isinstance(built, embedding_service.LocalClient)
    assert embedding_service.mode() == "none", "a client that is not installed is not in use"
    monkeypatch.setattr(vector, "_embedding_client", built)
    assert embedding_service.mode() == "local"
    assert home.log() == [], "building a client started a service"


def _without_agreement(home):
    os.remove(embedding_model.record_path())


def _without_a_file(home):
    os.remove(os.path.join(embedding_model.model_dir(), "tokenizer.json"))


@pytest.mark.parametrize(
    "lacking, said",
    [
        (_without_agreement, "`cpersona embedding install` asks before it fetches it"),
        (_without_a_file, "the embedding model is incomplete"),
    ],
)
def test_without_the_agreement_or_a_file_nothing_is_used(home, lacking, said):
    lacking(home)
    assert vector.build_embedding_client() is None
    assert said in embedding_service.missing()
    assert embedding_service.state() == {"mode": "none", "state": "not_set_up", "reason": embedding_service.missing()}


def test_without_the_package_nothing_is_used(home, monkeypatch):
    monkeypatch.setattr(embedding_model, "package_missing", lambda: "no package")
    assert vector.build_embedding_client() is None
    assert embedding_service.missing() == "no package"


def test_remote_vector_search_asks_for_a_server_of_the_users_own(home, monkeypatch):
    monkeypatch.setattr(config, "VECTOR_SEARCH_MODE", "remote")
    assert vector.build_embedding_client() is None
    assert "an embedding server of your own" in embedding_service.missing()


def test_a_written_mode_or_url_is_used_as_it_says(home, monkeypatch):
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", True)
    assert vector.build_embedding_client() is None, "a written `none` (or a URL alone) still means none"
    # Of a URL alone the user asked for more than they get, and is told what is missing.
    monkeypatch.setattr(config, "EMBEDDING_MODE_CONFIGURED", False)
    told = embedding_service.state()
    assert (told["mode"], told["state"]) == ("none", "off")
    assert "no embedding mode" in told["reason"] and "CPERSONA_EMBEDDING_MODE to `http`" in told["reason"]
    monkeypatch.setattr(config, "EMBEDDING_MODE_CONFIGURED", True)
    assert embedding_service.state() == {"mode": "none", "state": "off", "reason": None}
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_URL", "")
    built = vector.build_embedding_client()
    # `http` with no URL is a configuration to complete, not a wish for another backend.
    assert type(built) is EmbeddingClient and built._http_url == ""


@pytest.mark.parametrize(
    "name",
    [
        "CPERSONA_EMBEDDING_MODE",
        "EMBEDDING_MODE",
        "CPERSONA_EMBEDDING_URL",
        "EMBEDDING_HTTP_URL",
        "CPERSONA_EMBEDDING_API_URL",
        "EMBEDDING_API_URL",
    ],
)
def test_each_name_of_a_mode_or_a_url_counts_as_configured(name):
    import subprocess

    env = {k: v for k, v in os.environ.items() if "EMBEDDING" not in k}
    code = "from cpersona import config; print(config.EMBEDDING_CONFIGURED, config.EMBEDDING_MODE_CONFIGURED)"
    told = [
        subprocess.run([sys.executable, "-c", code], env=env | more, capture_output=True, text=True).stdout.split()
        for more in ({}, {name: ""}, {name: "none"})
    ]
    assert [configured for configured, _ in told] == ["False", "False", "True"]
    assert [mode for _, mode in told] == ["False", "False", str(name.endswith("_MODE"))]


def test_the_registry_entry_fills_in_nothing_that_counts_as_configured():
    # A client that installs from it writes the defaults it declares, and a written
    # `none` turns the local service off.
    root = os.path.dirname(os.path.dirname(os.path.abspath(config.__file__)))
    with open(os.path.join(root, "server.json"), encoding="utf-8") as fh:
        (package,) = json.load(fh)["packages"]
    embedding = {v["name"]: v for v in package["environmentVariables"] if "EMBEDDING" in v["name"]}
    assert "CPERSONA_EMBEDDING_MODE" in embedding
    assert [name for name, v in embedding.items() if "default" in v or "value" in v] == []


@pytest.mark.parametrize(
    "files, said",
    [
        ({}, "is not installed beside cpersona"),
        ({"__init__.py": ""}, "has no local service"),
        ({"__init__.py": "", "service.py": "raise RuntimeError('imported')"}, None),
    ],
)
def test_the_package_has_to_be_there_and_have_the_service(tmp_path, monkeypatch, files, said):
    package = tmp_path / "cembedding"
    if files:
        package.mkdir()
    for name, text in files.items():
        (package / name).write_text(text)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "cembedding", raising=False)
    try:
        found = embedding_model.package_missing()
    finally:
        sys.modules.pop("cembedding", None)
    assert found is None if said is None else said in found
    if said is not None:
        # An environment of uvx is not one to install into, and a service that runs does
        # not see a client's new entry.
        for do in ('`--from "cpersona[embedding]"` before `cpersona`', "`uvx cpersona service stop`", "pip install"):
            assert do in found


def test_the_extra_the_messages_name_brings_a_cembedding_that_has_the_service():
    import tomllib

    root = os.path.dirname(os.path.dirname(os.path.abspath(config.__file__)))
    with open(os.path.join(root, "pyproject.toml"), "rb") as fh:
        extras = tomllib.load(fh)["project"]["optional-dependencies"]
    named = set(re.findall(r"cpersona\[(\w+)\]", embedding_model._ADD_PACKAGE))
    assert named == set(extras) == {"embedding"}
    # 0.10.0 is the first release with cembedding/service.py, 0.10.1 the first that says what
    # is missing on a Windows without the Visual C++ runtime; the onnx extra brings the runtime.
    (needs,) = extras["embedding"]
    assert needs.startswith("cembedding[onnx]>=0.10.1")


def test_the_settings_of_a_user_who_configured_nothing_name_nothing_more(home, monkeypatch):
    # What a client's settings are compared with the running service's by.
    env = {"CPERSONA_DB_PATH": str(home.path / "a.db"), "PATH": os.environ["PATH"]}
    monkeypatch.setattr(vector, "_embedding_client", vector.build_embedding_client())
    assert embedding_service.mode() == "local"
    assert list(service.store_settings(env)) == ["CPERSONA_DB_PATH"]
    assert "EMBEDDING_PROVIDER" not in os.environ and "ONNX_MODEL_DIR" not in os.environ


# ---- Finding and starting


@pytest.mark.asyncio
async def test_a_request_does_not_wait_for_the_start(home, client):
    home.behave(delay=1.5)
    began = time.monotonic()
    result, outcome = await client.embed_with_outcome(["alpha"])
    assert time.monotonic() - began < 1.0, "the request waited for the service to start"
    assert result is None and "the local embedding service is starting" in outcome.error
    assert embedding_service.state() == {"mode": "local", "state": "starting", "reason": None}
    await soon(lambda: client.finder.state()[0] == "in_use", "the service to be found")
    result, outcome = await client.embed_with_outcome(["alpha"])
    assert outcome.ok and result == [pytest.approx(fake.vector("alpha"))]
    assert embedding_service.state() == {"mode": "local", "state": "in_use", "reason": None}
    assert len(home.log("start")) == 1


@pytest.mark.asyncio
async def test_the_service_is_started_with_a_fixed_environment(home, client, monkeypatch):
    for name in ("HTTPS_PROXY", "EMBEDDING_API_KEY", "ONNX_EP_PREFERENCE", "PYTHONPATH", "CPERSONA_ANYTHING"):
        monkeypatch.setenv(name, "of-the-client-that-started-it")
    await _in_use(client)
    (start,) = home.log("start")
    env = start["env"]
    assert "of-the-client-that-started-it" not in env.values()
    settings = {
        "EMBEDDING_TRANSPORT": "resident",
        "EMBEDDING_PROVIDER": "onnx_bge_m3",
        "ONNX_MODEL_DIR": str(home.dir / "models" / "bge-m3-int8"),
        "EMBEDDING_INDEX_ENABLED": "false",
        "PYTHONSAFEPATH": "1",
        "ORT_DISABLE_TELEMETRY": "1",
    }
    assert settings.items() <= env.items()
    # What the system itself adds to any process it starts.
    added = {"__CF_USER_TEXT_ENCODING", "LC_CTYPE"}
    assert set(env) - set(settings) - added <= set(embedding_service.PASSED)
    assert env["HOME"] == str(home.path) and env["PATH"] == os.environ["PATH"]
    assert os.path.realpath(start["cwd"]) == os.path.realpath(home.dir)


def test_the_command_is_the_package_run_away_from_the_working_directory():
    assert embedding_service._argv() == [sys.executable, "-P", "-m", "cembedding"]


def test_windows_is_told_to_read_and_write_utf_8(monkeypatch):
    assert "PYTHONUTF8" not in embedding_service._settings()
    monkeypatch.setattr(embedding_service.os, "name", "nt")
    assert embedding_service._settings()["PYTHONUTF8"] == "1"
    assert "SYSTEMROOT" in embedding_service.PASSED, "Windows needs it to make a socket"


@pytest.mark.asyncio
async def test_a_running_service_is_used_and_not_started_again(home, client, monkeypatch):
    await _in_use(client)
    other = embedding_service.local_client()
    await other.initialize()
    try:
        await _in_use(other)
        assert (await other.embed(["bravo"])) == [pytest.approx(fake.vector("bravo"))]
    finally:
        await other.close()
    assert len(home.log("start")) == 1


@pytest.mark.asyncio
async def test_two_starters_at_once_end_with_one_service(home):
    home.behave(delay=0.3)
    clients = [embedding_service.local_client() for _ in range(3)]
    for each in clients:
        await each.initialize()
    try:
        for each in clients:
            each.finder.seek()
        for each in clients:
            await soon(lambda c=each: c.finder.state()[0] == "in_use", "each to find it")
        assert len(home.log("start")) == 1
        assert len({c.finder.endpoint().port for c in clients}) == 1
    finally:
        for each in clients:
            await each.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL], ids=["it stopped", "it was killed"])
async def test_a_service_that_ended_is_started_again_by_the_next_request(home, client, how):
    await _in_use(client)
    assert await client.embed(["one"])
    before = home.record()
    home.kill(how)
    assert (home.record() is None) == (how == signal.SIGTERM)
    if how == signal.SIGTERM:
        assert embedding_service.state()["state"] == "idle"
        await asyncio.sleep(0.2)
        assert len(home.log("start")) == 1, "it was started again with nobody asking"
    result, outcome = await client.embed_with_outcome(["two"])
    assert result is None and not outcome.ok
    await soon(lambda: client.finder.state()[0] == "in_use", "the next one to be found")
    assert await client.embed(["two"]) == [pytest.approx(fake.vector("two"))]
    after = home.record()
    assert after["token"] != before["token"] and after["pid"] != before["pid"]


@pytest.mark.asyncio
async def test_a_service_another_client_restarted_is_found_through_its_record(home, client):
    await _in_use(client)
    before = home.record()
    home.kill()
    other = embedding_service.local_client()
    await other.initialize()
    try:
        await _in_use(other)
    finally:
        await other.close()
    assert home.record()["token"] != before["token"]
    assert client.finder.endpoint() is None, "the old port and token were still used"
    await client.embed(["again"])
    await soon(lambda: client.finder.state()[0] == "in_use", "the restarted one to be found")
    assert await client.embed(["again"])
    assert len(home.log("start")) == 2
    assert not home.log("unauthorized"), "a token was sent to a service it does not belong to"


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [True, False], ids=["on an open connection", "on a new one"])
async def test_a_service_that_is_stopping_is_looked_for_again(home, client, connected):
    await _in_use(client)
    if connected:  # proven already, so it is the request itself that is answered 503
        assert await client.embed(["before"])
    home.behave(stopping=True)
    result, outcome = await client.embed_with_outcome(["late"])
    assert result is None and "is starting" in outcome.error
    assert client.finder.endpoint() is None
    assert embedding_service.state()["state"] == "starting", "nothing was waiting to start the next one"
    home.kill()
    home.behave()
    await soon(lambda: client.finder.state()[0] == "in_use", "the next one to be started")
    assert len(home.log("start")) == 2


@pytest.mark.asyncio
async def test_a_service_that_takes_connections_and_answers_none_is_given_up(home, client, monkeypatch):
    monkeypatch.setattr(resident_client, "CONNECT_SECS", 0.3)
    await _in_use(client)
    pid = home.record()["pid"]
    monkeypatch.setattr(resident_client, "START_SECS", 0.5)
    os.kill(pid, signal.SIGSTOP)
    try:
        result, outcome = await client.embed_with_outcome(["one"])
        assert result is None and "is starting" in outcome.error, "no look began"
        assert client.finder.endpoint() is None
        await soon(lambda: client.finder.state()[0] == "failed", "the look to give up")
        assert "is running and did not answer within" in client.finder.state()[1]
        began = time.monotonic()
        await client.embed(["one"])
        assert time.monotonic() - began < 0.2, "each request spends the connect limit on it"
    finally:
        os.kill(pid, signal.SIGCONT)
    client.finder._retry_at = 0.0
    await client.embed(["one"])
    await soon(lambda: client.finder.state()[0] == "in_use", "it to be found again")
    assert home.record()["pid"] == pid and len(home.log("start")) == 1


@pytest.mark.asyncio
async def test_a_service_that_reads_its_model_before_it_says_which_it_is_is_waited_for(home, client):
    home.behave(thinks=1.0)
    await _in_use(client)
    asked = [e for e in home.log("request") if e["path"] == "/capabilities"]
    assert len(asked) == 1, "it was asked again while it was reading"


@pytest.mark.asyncio
async def test_a_service_that_dies_of_the_first_text_is_not_started_in_a_loop(home, client):
    # The model is loaded and named, and the process killed once it embeds: a machine
    # short of memory.
    home.behave(dies=True)
    for _ in range(8):
        found = await vector._search_vector(None, "a", "anything", 5)
        assert found == []
        await soon(lambda: not embedding_service.starting(), "the look to end")
    assert len(home.log("start")) == 2, "it was started again and again"
    assert client.finder._retry_at > time.monotonic() + 20
    why = "the last 2 that were found ended, or stopped answering, before they had done any work"
    assert embedding_service.state() == {"mode": "local", "state": "failed", "reason": why}
    assert why in health.maybe_advisory()["runbook"]
    # Found once more, after the wait: it answers the look as those before it did, so
    # that ends neither the failure nor what recalls say of it.
    home.behave()
    client.finder._retry_at = 0.0
    await client.embed(["one"])
    await soon(lambda: client.finder.endpoint() is not None, "it to be found")
    await asyncio.sleep(0.05)
    assert embedding_service.state()["reason"] == why
    assert health.is_faulted() and not client.last_outcome.ok
    # A text it embeds does.
    assert await client.embed(["one"])
    assert embedding_service.state() == {"mode": "local", "state": "in_use", "reason": None}


@pytest.mark.asyncio
async def test_what_keeps_the_service_from_starting_is_told_after_some_have_died(home, client):
    home.behave(dies=True)
    for _ in range(5):  # one that has it started and one it dies of, twice, and one that finds it gone
        await client.embed(["one"])
        await soon(lambda: not embedding_service.starting(), "the look to end")
    assert "before they had done any work" in embedding_service.state()["reason"]
    # Since then the environment has lost a package.
    home.behave(says="cannot start: onnxruntime is not installed")
    client.finder._retry_at = 0.0
    await client.embed(["one"])
    looks_ended()
    said = "cannot start: onnxruntime is not installed"
    told = embedding_service.state()
    assert told["state"] == "failed" and said in told["reason"]
    _, outcome = await client.embed_with_outcome(["one"])
    assert said in outcome.error, "a recall and the vector fill report another failure than the state does"


@pytest.mark.asyncio
async def test_a_recall_is_not_told_to_wait_for_a_service_that_hangs(home, client, db, monkeypatch):
    monkeypatch.setattr(resident_client, "CONNECT_SECS", 0.3)
    await _in_use(client)
    pid = home.record()["pid"]
    monkeypatch.setattr(resident_client, "START_SECS", 0.5)

    async def recalled() -> tuple[dict, dict]:
        advisory = (await memory_handlers.do_recall("a", "kettle", 5))["advisory"]
        return advisory, embedding_service.state()

    os.kill(pid, signal.SIGSTOP)
    try:
        advisory, told = await recalled()
        assert (advisory["severity"], told["state"]) == ("hint", "starting")
        await soon(lambda: client.finder.state()[0] == "failed", "the look to give up")
        monkeypatch.setattr(resident_client, "START_SECS", 3.0)
        for _ in range(3):
            client.finder._retry_at = 0.0
            advisory, told = await recalled()
            assert client.finder._looking, "the case is a recall made while it is looked for again"
            assert told["state"] == "failed" and "is running and did not answer within" in told["reason"]
            assert advisory["severity"] == "fault" and "Nothing has to be done" not in advisory["runbook"]
            assert "is running and did not answer within" in advisory["evidence"]
    finally:
        os.kill(pid, signal.SIGCONT)
    looks_ended()
    assert len(home.log("start")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tried_again", [False, True])
async def test_a_failed_start_is_in_the_state_at_once_and_in_the_second_recall(home, client, db, tried_again):
    # docs/embedding-server.md tells a reader which of the two knows first. A recall
    # reports a failure from the second failed request on, whichever server failed it, so
    # the first recall made after the failure ranks by keyword and says nothing.
    said = "cannot start: onnxruntime is not installed"
    home.behave(says=said)
    client.finder.seek()  # as the memory service does when it starts
    looks_ended()
    told = []
    for _ in range(3):
        if tried_again:
            client.finder._retry_at = 0.0
        found = await memory_handlers.do_recall("a", "kettle", 5)
        state = embedding_service.state()
        assert state["state"] == "failed" and said in state["reason"]
        told.append(found.get("advisory"))
        looks_ended()
    first, *later = told
    assert first is None
    assert [a["severity"] for a in later] == ["fault", "fault"]
    assert all(said in a["evidence"] and said in a["runbook"] for a in later)
    assert len(home.log("start")) == (4 if tried_again else 1)


# ---- Who is told the token and the text


class Stranger:
    """A program that took the service's port, and everything it was sent."""

    def __init__(self, port: int):
        self.heard = b""
        self.sock = socket.create_server(("127.0.0.1", port))
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                self.heard += conn.recv(65536)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 64\r\n\r\n" + b"0" * 64)
                conn.settimeout(0.5)
                try:
                    while more := conn.recv(65536):
                        self.heard += more
                except OSError:
                    pass


@pytest.mark.asyncio
async def test_what_took_the_port_receives_neither_the_token_nor_the_text(home, client):
    await _in_use(client)
    left = home.record()
    home.kill(signal.SIGKILL)
    stranger = Stranger(left["port"])
    try:
        result, outcome = await client.embed_with_outcome(["a private sentence"])
        assert result is None and not outcome.ok
        await soon(lambda: client.finder.state()[0] == "in_use", "a service of its own to be started")
        assert home.record()["port"] != left["port"]
        assert stranger.heard.startswith(b"POST /api/v1/proof ")
        assert left["token"].encode() not in stranger.heard and b"private sentence" not in stranger.heard
    finally:
        stranger.sock.close()


@pytest.mark.asyncio
async def test_no_log_line_and_no_error_carries_the_token(home, client, caplog):
    with caplog.at_level(logging.DEBUG):
        await _in_use(client)
        tokens = [home.record()["token"]]
        await client.embed(["one"])
        home.kill(signal.SIGKILL)
        _, outcome = await client.embed_with_outcome(["two"])
        await soon(lambda: client.finder.state()[0] == "in_use", "the next one to be found")
        tokens.append(home.record()["token"])
        await client.embed(["three"])
    said = caplog.text + str(outcome) + repr(client.finder.endpoint()) + (home.dir / "service.log").read_text()
    assert "was found on port" in said
    assert not [t for t in tokens if t in said]


# ---- A service that cannot be used


@pytest.mark.asyncio
async def test_a_service_that_cannot_start_is_said_and_not_tried_in_a_loop(home, client):
    home.behave(says=f"BGE-M3 ONNX model not found at {home.path}/models")
    await client.embed(["one"])
    await soon(lambda: client.finder.state()[0] == "failed", "the start to fail")
    for _ in range(5):
        _, outcome = await client.embed_with_outcome(["one"])
        assert "BGE-M3 ONNX model not found at ~/models" in outcome.error
        await asyncio.sleep(0.02)
    assert len(home.log("start")) == 1, "it was started again before the wait had passed"
    told = embedding_service.state()
    assert told["state"] == "failed" and "BGE-M3 ONNX model not found at ~/models" in told["reason"]
    # Once the wait has passed, the next request tries again; and the cause is gone.
    home.behave()
    client.finder._retry_at = 0.0
    await client.embed(["one"])
    in_use = {"mode": "local", "state": "in_use", "reason": None}
    await soon(lambda: embedding_service.state() == in_use, "it to be found, and the failure forgotten")


@pytest.mark.asyncio
async def test_no_reason_names_the_home_directory(home, client, monkeypatch):
    # An environment that was removed under the process that runs from it.
    monkeypatch.setattr(embedding_service, "_argv", lambda: [str(home.path / "uv" / "python"), "-m", "cembedding"])
    await client.embed(["one"])
    await soon(lambda: client.finder.state()[0] == "failed", "the start to fail")
    _, outcome = await client.embed_with_outcome(["one"])
    reason = embedding_service.state()["reason"]
    assert reason.startswith("it could not be started: ") and "'~/uv/python'" in reason
    assert str(home.path) not in reason + outcome.error


def test_a_reason_is_not_cut_inside_the_home_directory(home, monkeypatch):
    # The part of its path before the cut would name the user as the whole does.
    monkeypatch.setattr(
        embedding_service, "_argv", lambda: [sys.executable, "-c", f"print('a' * 295 + '{home.path}/models')"]
    )
    started = embedding_service._start()
    wait_until(lambda: not started.alive(), "it to end")
    assert started.why() == f"it ended as it started: {'a' * 295}~/mod (log: ~/.cembedding/service.log)"


@pytest.mark.asyncio
async def test_a_reason_is_of_this_start_and_not_of_an_earlier_one(home, client):
    (home.dir / "service.log").write_text("x ERROR: of an earlier start\n")
    home.behave(says="of this start")
    await client.embed(["one"])
    await soon(lambda: client.finder.state()[0] == "failed", "the start to fail")
    assert "of this start" in client.finder.state()[1]
    assert "earlier" not in client.finder.state()[1]


@pytest.mark.parametrize("room", [0, 1000], ids=["a log as long as one is kept", "a shorter one"])
def test_a_start_that_ends_without_a_word_is_not_given_an_earlier_reason(home, monkeypatch, room):
    log = home.dir / "service.log"
    log.write_text("x ERROR: of an earlier start\n")
    monkeypatch.setattr(service, "LOG_MAX_BYTES", log.stat().st_size + room)
    monkeypatch.setattr(embedding_service, "_argv", lambda: [sys.executable, "-c", "raise SystemExit(1)"])
    started = embedding_service._start()
    wait_until(lambda: not started.alive(), "it to end")
    assert started.why() == "it ended as it started: it said nothing (log: ~/.cembedding/service.log)"
    # Without a line marked as an error, the last line is the best there is.
    log.write_text(log.read_text() + "first\nsecond\nModuleNotFoundError: no onnxruntime\n\n")
    assert "as it started: ModuleNotFoundError: no onnxruntime (log" in started.why()
    log.unlink()
    assert "as it started: it said nothing (log" in started.why()


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["x ERROR: of an earlier start, and longer than a log may be\n" * 9, None])
async def test_a_reason_is_read_from_a_log_that_was_begun_afresh(home, client, monkeypatch, before):
    monkeypatch.setattr(service, "LOG_MAX_BYTES", 10)
    monkeypatch.setattr(
        embedding_service, "_argv", lambda: [sys.executable, "-c", "print('a' + 'x' * 400); raise SystemExit(1)"]
    )
    if before:
        (home.dir / "service.log").write_text(before)
    client.finder.seek()
    await soon(lambda: client.finder.state()[0] == "failed", "the start to fail")
    assert f"it ended as it started: a{'x' * 299} (log" in client.finder.state()[1], "its first 300 characters"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "how, said",
    [
        ({"api": 2}, "speaks version 2 of its interface and this CPersona speaks version 1"),
        ({"api": 0}, "speaks version 0 of its interface and this CPersona speaks version 1"),
        ({"digests": {**DIGESTS, "graph": "0" * 64}}, "does not run the model that was agreed to"),
        ({"digests": {**DIGESTS, "tokenizer": "0" * 64}}, "does not run the model that was agreed to"),
        ({"digests": None}, "does not run the model that was agreed to"),
    ],
    ids=["a newer interface", "an older interface", "another model", "another tokenizer", "a model it cannot name"],
)
async def test_a_running_service_that_does_not_fit_is_left_alone(home, client, how, said):
    home.behave(**how)
    client.finder.seek()
    await soon(lambda: client.finder.state()[0] == "failed", "it to be refused")
    assert said in client.finder.state()[1]
    client.finder._retry_at = 0.0
    client.finder.seek()
    await soon(lambda: client.finder.state()[0] == "failed", "it to be refused again")
    assert len(home.log("start")) == 1 and not home.log("end")
    os.kill(home.record()["pid"], 0)  # still running, for the clients it fits
    assert home.texts() == []


@pytest.mark.asyncio
async def test_nothing_is_sent_or_started_once_the_agreement_is_withdrawn(home, client):
    await _in_use(client)
    await client.embed(["before"])
    _without_agreement(home)
    _, outcome = await client.embed_with_outcome(["after"])
    assert "`cpersona embedding install`" in outcome.error
    assert embedding_service.state()["state"] == "not_set_up"
    assert "after" not in home.texts()
    home.kill()
    await client.embed(["after"])
    await asyncio.sleep(0.2)
    assert len(home.log("start")) == 1
    # Agreeing again needs no restart and no wait.
    home.agree()
    await client.embed(["again"])
    await soon(lambda: client.finder.state()[0] == "in_use", "it to be started again")


# ---- What stores, recalls, checks and the state route do with it


@pytest_asyncio.fixture
async def db(monkeypatch):
    conn = await database.get_db()
    for table in ("memories", "episodes", "pending_memory_tasks"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    yield conn
    conn = await database.get_db()  # a checkup closes the one above
    for table in ("memories", "episodes", "pending_memory_tasks"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()


@pytest_asyncio.fixture
async def queue(db, monkeypatch):
    running = tasks.MemoryTaskQueue()
    monkeypatch.setattr(tasks, "_task_queue", running)
    await running.start()
    yield running
    await running.stop()


async def _vectors_of(db) -> list[tuple[str, str]]:
    """(content, label) of each memory that has a vector."""
    return [
        (r[0], r[1])
        for r in await db.execute_fetchall(
            "SELECT content, embedding_model FROM memories WHERE embedding IS NOT NULL ORDER BY id"
        )
    ]


@pytest.mark.asyncio
async def test_a_record_stored_during_the_start_gets_its_vector_afterwards(home, client, queue, db, monkeypatch):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.2,))
    home.behave(delay=1.0)
    began = time.monotonic()
    stored = await memory_handlers.do_store("a", {"content": "written while it starts"})
    assert time.monotonic() - began < 0.9, "the store waited for the service"
    assert stored["result"] == "stored" and stored["embedded"] is False

    async def filled():
        return await _vectors_of(db)

    give_up = time.monotonic() + 15
    while not (rows := await filled()):
        assert time.monotonic() < give_up, "the fill did not write the vector"
        await asyncio.sleep(0.05)
    # With the name of what made it, although the store asked for that name too early.
    assert rows == [("written while it starts", "1:fake")]


@pytest.mark.asyncio
async def test_a_recall_during_the_start_answers_by_keyword_and_says_why(home, client, db):
    home.behave(delay=1.0)
    await memory_handlers.do_store("a", {"content": "the kettle is descaled monthly"})
    began = time.monotonic()
    found = await memory_handlers.do_recall("a", "kettle", 5)
    assert time.monotonic() - began < 0.9, "the recall waited for the service"
    assert [m["content"] for m in found["messages"]] == ["the kettle is descaled monthly"]
    advisory = found["advisory"]
    assert advisory["degraded"] is True and advisory["severity"] == "hint"
    assert "is starting" in advisory["reason"]
    assert "Nothing has to be done" in advisory["runbook"] and "Notify the user" not in advisory["runbook"]
    await soon(lambda: client.finder.state()[0] == "in_use", "the service to be found")
    assert "advisory" not in await memory_handlers.do_recall("a", "kettle", 5)


def test_a_failed_service_is_reported_without_a_server_to_start_by_hand(home, monkeypatch):
    monkeypatch.setattr(vector, "_embedding_client", embedding_service.local_client())
    for _ in range(2):
        health.observe_failure("why it failed")
    full, short = health.maybe_advisory()["runbook"], health.maybe_advisory()["runbook"]
    assert "**Notify the user:**" in full and "why it failed" in full
    assert "no server to start by hand" in full and "curl" not in full
    assert "why it failed" in short and len(short) < len(full) / 3


@pytest.mark.parametrize("mode", ["http", "api"])
def test_a_configured_server_that_fails_keeps_its_own_runbook(home, monkeypatch, mode):
    monkeypatch.setattr(config, "EMBEDDING_MODE", mode)
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", True)
    for _ in range(2):
        health.observe_failure("why it failed")
    told = [health.maybe_advisory()["runbook"] for _ in range(2)]
    assert told == [t.format(evidence="why it failed") for t in (health.FAULT_RUNBOOK_FULL, health.FAULT_RUNBOOK_SHORT)]


@pytest.mark.asyncio
async def test_recalls_made_during_the_start_leave_no_fault_behind(home, client, db):
    home.behave(delay=1.5)
    for _ in range(3):
        await memory_handlers.do_recall("a", "kettle", 5)
    assert health.is_faulted() and embedding_service.state()["state"] == "starting"
    await soon(lambda: client.finder.state()[0] == "in_use", "the service to be found")
    await asyncio.wait_for(client.answers(), 15)
    observed = health.observed_state()
    assert (observed["state"], observed["consecutive_failures"], observed["evidence"]) == ("unknown", 0, None)
    (found,) = await checks.check_embedding_backend(db, "", False)
    assert found["type"] == "embedding_backend_not_probed", "a report says the service that was found is not there"
    # A single failure after it is a single one.
    health.observe_failure("x")
    assert not health.is_faulted()


@pytest.mark.asyncio
async def test_a_failed_start_after_a_slow_one_is_still_told_in_full(home, client, monkeypatch):
    monkeypatch.setattr(embedding_service, "starting", lambda: True)
    for _ in range(2):
        health.observe_failure("is starting")
    assert "is starting" in health.maybe_advisory("s", declared=True)["reason"]
    monkeypatch.setattr(embedding_service, "starting", lambda: False)
    assert "**Notify the user:**" in health.maybe_advisory("s", declared=True)["runbook"]


def test_a_recall_that_was_answered_says_nothing_about_a_start(home, monkeypatch):
    # From the client's cache, say: a look is under way and this recall lacked nothing.
    monkeypatch.setattr(embedding_service, "starting", lambda: True)
    health.observe_ok()
    assert health.maybe_advisory() is None


def test_a_user_whose_model_cannot_be_used_is_told_what_is_missing(home, monkeypatch):
    # The model was agreed to, and the package that runs it is not there.
    monkeypatch.setattr(embedding_model, "package_missing", lambda: "the package is not installed")
    health.observe_config()
    full, short = health.maybe_advisory(), health.maybe_advisory()
    assert full["degraded"] is True and full["severity"] == "hint" and "**Notify the user:**" in full["runbook"]
    assert "What is missing: the package is not installed." in full["runbook"]
    assert "no server to run" in full["runbook"]
    assert short["runbook"] == "Reminder: recall stays keyword/FTS-only: the package is not installed."


def test_a_server_s_url_without_a_mode_is_reported_as_what_is_missing(home, monkeypatch):
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", True)
    monkeypatch.setattr(config, "EMBEDDING_MODE_CONFIGURED", False)
    health.observe_config()
    told = health.maybe_advisory()
    assert told["degraded"] is True and embedding_service.URL_WITHOUT_MODE in told["runbook"]


def test_the_hint_ends_when_the_service_is_taken_into_use(home, monkeypatch):
    health.observe_config()
    assert health.observed_state()["state"] == "hint"
    monkeypatch.setattr(vector, "_embedding_client", embedding_service.local_client())
    health.observe_config()
    assert health.observed_state()["state"] == "unknown" and health.maybe_advisory() is None
    health.observe_failure("x")
    health.observe_failure("x")
    health.observe_config()
    assert health.observed_state()["state"] == "fault", "a fault was cleared by the configuration"


@pytest.mark.asyncio
async def test_the_checks_name_the_local_service(home, client, db, monkeypatch):
    home.behave(says="it cannot")
    client.finder.seek()
    await soon(lambda: client.finder.state()[0] == "failed", "the start to fail")
    await client.embed(["x"])
    health.observe_failure("it cannot")
    (found,) = await checks.check_embedding_backend(db, "", True, {"expected_dim": None})
    assert found["type"] == "embedding_backend_unreachable"
    assert "starts its local embedding service itself" in found["hint"]
    monkeypatch.setattr(vector, "_embedding_client", EmbeddingClient("http", "http://x/embed"))
    for mode in ("http", "api"):  # a server of the user's own is the user's to restart
        monkeypatch.setattr(config, "EMBEDDING_MODE", mode)
        (found,) = await checks.check_embedding_backend(db, "", True, {"expected_dim": None})
        assert "restart or reconfigure it" in found["hint"]
    monkeypatch.setattr(config, "EMBEDDING_MODE", "none")
    monkeypatch.setattr(vector, "_embedding_client", None)
    _without_agreement(home)
    hint = checks._unrepairable_null_hint()
    assert "`cpersona embedding install`" in hint and "background fill" in hint
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", True)
    assert "CPERSONA_EMBEDDING_MODE is 'none'" in checks._unrepairable_null_hint()


@pytest.mark.asyncio
async def test_a_traced_recall_names_the_mode_in_use(home, client, db):
    found = await memory_handlers.do_recall("a", "anything", 5, trace=True)
    assert found["trace"]["config"]["embedding_mode"] == "local"


class _Answered:
    def __init__(self, outcome):
        self.last_outcome = outcome


@pytest.mark.parametrize(
    "outcome, state",
    [
        (None, {"state": "unknown", "reason": None}),
        (EmbedOutcome(attempted=True, ok=True), {"state": "in_use", "reason": None}),
        (EmbedOutcome(attempted=True, ok=False, error="refused"), {"state": "failed", "reason": "refused"}),
    ],
)
def test_the_state_of_a_configured_server_is_what_its_last_answer_was(monkeypatch, outcome, state):
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(vector, "_embedding_client", _Answered(outcome))
    assert embedding_service.state() == {"mode": "http", **state}


@pytest.mark.parametrize(
    "mode, configured, reported, name",
    [
        # Over HTTP the default name never reaches the server, so it is not told.
        ("http", False, None, None),
        ("http", True, None, "a-model"),
        ("http", True, "the-servers-own", "the-servers-own"),
        ("api", False, None, "a-model"),
    ],
)
def test_the_model_of_a_configured_server_is_named_where_it_is_known(monkeypatch, mode, configured, reported, name):
    monkeypatch.setattr(config, "EMBEDDING_MODE", mode)
    monkeypatch.setattr(config, "EMBEDDING_MODEL", "a-model")
    monkeypatch.setattr(config, "EMBEDDING_MODEL_CONFIGURED", configured)
    monkeypatch.setattr(generation, "_reported_model", reported)
    monkeypatch.setattr(vector, "_embedding_client", _Answered(None))
    assert embedding_service.model() == name
    monkeypatch.setattr(vector, "_embedding_client", None)
    assert embedding_service.model() is None, "nothing embeds"


def test_the_model_of_the_local_service_is_the_one_the_user_agreed_to(home, client, monkeypatch):
    # Whatever is configured or was reported for another server.
    monkeypatch.setattr(generation, "_reported_model", "another")
    assert embedding_service.model() == "bge-m3-int8"


@pytest.mark.asyncio
async def test_a_service_that_answers_with_an_error_is_not_in_use(home, client):
    await _in_use(client)
    client.last_outcome = EmbedOutcome(attempted=True, ok=False, error="HTTP 500")
    assert embedding_service.state() == {"mode": "local", "state": "failed", "reason": "HTTP 500"}


@pytest.mark.asyncio
async def test_the_last_outcome_is_of_a_request_and_not_of_the_cache():
    answers = [httpx.Response(200, json={"embeddings": [[1.0, 0.0]]}), httpx.Response(500)]
    client = EmbeddingClient("http", "http://x/embed", transport=httpx.MockTransport(lambda request: answers.pop(0)))
    await client.initialize()
    try:
        assert client.last_outcome is None
        await client.embed(["a"])
        assert client.last_outcome.ok
        await client.embed(["b"])
        assert not client.last_outcome.ok
        assert await client.embed(["a"])
        assert not client.last_outcome.ok, "an answer from the cache says nothing about the backend"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_the_state_route_tells_a_reader_of_everything_about_the_vectors(home, client, db, monkeypatch):
    from cpersona.dashboard import web
    from tests.test_api_v1 import _apps, _clients, _get

    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(config, "DASHBOARD", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", True)
    await _in_use(client)
    await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', 'no vector', '2026-10-01')")
    await db.commit()
    apps, _ = _apps()
    told = (await _get(apps["local"], "/api/v1/state")).json()["vectors"]
    assert (told["mode"], told["state"], told["reason"]) == ("local", "in_use", None)
    assert told["remote"] is False
    assert told["backfill"]["remaining"] == 1 and told["repair_busy"] is False
    _clients(some={"a": acl.PERM_READ}, every={"*": acl.PERM_READ})
    try:
        apps, _ = _apps()
        assert "vectors" not in (await _get(apps["remote"], "/api/v1/state", token="tok-some")).json()
        assert (await _get(apps["remote"], "/api/v1/state", token="tok-every")).json()["vectors"] == told
        monkeypatch.setattr(web, "answer", lambda *_: (429, {"error": "busy"}))
        refused = await _get(apps["remote"], "/api/v1/state", token="tok-every")
        assert (refused.status_code, refused.json()) == (429, {"error": "busy"})
    finally:
        acl.activate(None)
    # The same route with a server of the user's own on another machine.
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_URL", "https://embed.example/embed")
    monkeypatch.setattr(vector, "_embedding_client", _Answered(None))
    assert (await server._vectors())["remote"] is True


# ---- The server: at its start, and when the user agrees while it runs


@pytest.mark.asyncio
async def test_the_service_is_started_before_anything_needs_a_vector(home, monkeypatch):
    monkeypatch.setattr(vector, "_embedding_client", None)
    client = vector.build_embedding_client()
    began = time.monotonic()
    home.behave(delay=0.5)
    await server._use_embedding_client(client)
    try:
        assert time.monotonic() - began < 0.4, "the server waited for the service"
        assert vector._embedding_client is client
        await soon(lambda: client.finder.state()[0] == "in_use", "the service to be found")
        assert home.texts() == []
    finally:
        await client.close()


class _FarEnough(Exception):
    """Raised by the step of main() after those these tests are about."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode, configured, agreed, asked, calibrates",
    [
        ("http", True, True, True, True),
        ("none", True, True, False, False),
        ("none", "a URL", True, False, False),
        # Asked who it is once it answers, and calibrated against then.
        ("none", False, True, False, True),
        # The same task waits for the agreement.
        ("none", False, False, False, True),
    ],
    ids=["a server of the user's own", "a written none", "a URL and no mode", "agreed", "not agreed"],
)
async def test_what_the_server_does_as_it_starts(
    home, monkeypatch, caplog, mode, configured, agreed, asked, calibrates
):
    did = []

    async def nothing(*_):
        pass

    async def refresh(client):
        did.append("asked who it is")

    def after():
        raise _FarEnough

    monkeypatch.delenv("CPERSONA_ACL_FILE", raising=False)
    monkeypatch.setenv("CPERSONA_TRANSPORT", "streamable-http")
    monkeypatch.setenv("CPERSONA_AUTH_TOKEN", "t")
    monkeypatch.setattr(config, "EMBEDDING_MODE", mode)
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", bool(configured))
    monkeypatch.setattr(config, "EMBEDDING_MODE_CONFIGURED", configured is True)
    monkeypatch.setattr(config, "EMBEDDING_URL", "http://127.0.0.1:1/embed")
    monkeypatch.setattr(vector, "_embedding_client", None)
    monkeypatch.setattr(generation, "refresh", refresh)
    monkeypatch.setattr(server, "init_db", nothing)
    monkeypatch.setattr(server, "install_mgp_validation_filter", lambda: None)  # it stays on the root logger
    monkeypatch.setattr(server, "_schedule_startup_calibration", lambda: did.append("calibrates"))
    monkeypatch.setattr(server, "_schedule_startup_update_check", after)
    if not agreed:
        _without_agreement(home)
    with caplog.at_level(logging.INFO), pytest.raises(_FarEnough):
        await asyncio.wait_for(server.main(), 10)
    assert did == ["asked who it is"] * asked + ["calibrates"] * calibrates
    assert ("`cpersona embedding install`" in caplog.text) == (not agreed)
    assert (embedding_service.URL_WITHOUT_MODE in caplog.text) == (configured == "a URL")
    assert "without encryption" not in caplog.text


@pytest.mark.asyncio
async def test_the_server_warns_once_of_plain_http_to_another_machine_before_it_sends_anything(monkeypatch, caplog):
    async def use(client):
        raise _FarEnough

    monkeypatch.delenv("CPERSONA_ACL_FILE", raising=False)
    monkeypatch.setenv("CPERSONA_TRANSPORT", "streamable-http")
    monkeypatch.setenv("CPERSONA_AUTH_TOKEN", "t")
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_API_KEY", "KEY1")
    monkeypatch.setattr(server, "_use_embedding_client", use)
    for url, warned in (("http://embed.example/embed", 1), ("https://embed.example/embed", 0)):
        monkeypatch.setattr(config, "EMBEDDING_URL", url)
        caplog.clear()
        with caplog.at_level(logging.WARNING), pytest.raises(_FarEnough):
            await asyncio.wait_for(server.main(), 10)
        lines = [r.getMessage() for r in caplog.records if "without encryption" in r.getMessage()]
        assert len(lines) == warned
        assert "KEY1" not in caplog.text


@pytest.mark.asyncio
async def test_the_calibration_waits_for_the_first_answer(home, client, monkeypatch):
    calibrated = []

    async def calibrate(auto, on_change):
        calibrated.append(client.finder.state()[0])
        return {"action": "noop"}

    monkeypatch.setattr(server, "ensure_calibrated_on_startup", calibrate)
    home.behave(delay=0.5)
    task = server._schedule_startup_calibration()
    client.finder.seek()
    await asyncio.sleep(0.2)
    assert calibrated == [], "calibrated against recalls that rank by keyword alone"
    await asyncio.wait_for(task, 15)
    assert calibrated == ["in_use"]


@pytest.mark.asyncio
async def test_agreeing_while_the_server_runs_needs_no_restart(home, queue, db, monkeypatch):
    async def calibrate(auto, on_change):
        return {"action": "noop"}

    monkeypatch.setattr(vector, "_embedding_client", None)
    monkeypatch.setattr(server, "ensure_calibrated_on_startup", calibrate)
    monkeypatch.setattr(embedding_service, "AGREEMENT_CHECK_SECS", 0.05)
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.1,))
    blocks_queued = []

    async def queue_blocks():
        blocks_queued.append(embedding_service.mode())

    monkeypatch.setattr(server.blocks, "queue_backfill", queue_blocks)
    _without_agreement(home)
    await memory_handlers.do_store("a", {"content": "stored before the agreement"})
    task = server._schedule_startup_calibration()
    try:
        await asyncio.sleep(0.3)
        assert vector._embedding_client is None and home.log() == []
        assert embedding_service.state()["state"] == "not_set_up"
        home.agree()
        assert embedding_service.state() == {"mode": "none", "state": "starting", "reason": None}
        await asyncio.wait_for(task, 15)
        assert embedding_service.mode() == "local"
        assert blocks_queued == ["local"], "the blocks of the records from before wait for a restart"
        give_up = time.monotonic() + 15
        while await _vectors_of(db) != [("stored before the agreement", "1:fake")]:
            assert time.monotonic() < give_up, "the records from before were not filled"
            await asyncio.sleep(0.05)
    finally:
        task.cancel()
        if vector._embedding_client is not None:
            await vector._embedding_client.close()


@pytest.mark.asyncio
async def test_a_first_answer_makes_the_backend_be_asked_again_what_it_is(home, client):
    assert await generation.refresh(client) is None
    await soon(lambda: client.finder.state()[0] == "in_use", "the service to be found")
    await asyncio.sleep(0.05)
    assert await generation.refresh(client) == "1:fake"
    # A name that is known is kept through a restart.
    client._answering()
    assert generation.fingerprint() == "1:fake"


def test_a_service_found_after_the_loop_has_closed_is_nobodys_error(home):
    client = embedding_service.local_client()
    loop = asyncio.new_event_loop()
    loop.run_until_complete(client.initialize())
    loop.run_until_complete(client.close())
    loop.close()
    client._found()  # on the thread that looked, while this process stops


@pytest.mark.asyncio
async def test_a_report_starts_nothing_and_a_repair_waits_for_the_service(home, db, monkeypatch, capsys):
    from types import SimpleNamespace

    from cpersona import checkup

    monkeypatch.setattr(vector, "_embedding_client", None)
    await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', 'no vector', '2026-10-01')")
    # One with a vector, whose length the checks compare with that of a vector made now.
    await db.execute(
        "INSERT INTO memories (agent_id, content, timestamp, embedding, embedding_model)"
        " VALUES ('a', 'a vector', '2026-10-01', ?, '1:fake')",
        (struct.pack("<8f", *fake.vector("a vector")),),
    )
    await db.commit()
    monkeypatch.setattr(database, "SKIP_BOOT_MIGRATIONS", False)
    # No wait after the look that finds none, so that a check asking for a vector could
    # have the service looked for, and started, at once.
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (0.0,))
    asked = SimpleNamespace(fix=False, agent="", deep=False, strict=False, json=True)
    await checkup._run(asked)
    looks_ended()
    assert home.children == [], "a report started the service"
    asked.fix = True
    await checkup._run(asked)
    assert len(home.log("start")) == 1
    assert "no vector" in home.texts()


def test_the_install_command_says_what_is_still_missing(home, monkeypatch, capsys):
    monkeypatch.setattr(embedding_model, "install", lambda **_: None)
    assert embedding_model.main(["install", "--yes"]) == 0
    assert "CPersona starts the service that runs it" in capsys.readouterr().out
    monkeypatch.setattr(embedding_model, "package_missing", lambda: "the package is not there")
    assert embedding_model.main(["install", "--yes"]) == 0
    assert "CPersona cannot run it from this environment yet: the package is not there." in capsys.readouterr().out


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(503, json={"stopping": True}), httpx.Response(500), httpx.ConnectError("no proof")],
    ids=["stopping", "an error", "no proof"],
)
def test_a_service_that_does_not_say_what_it_runs_is_not_used_yet(home, monkeypatch, answer):
    def request(*_, **__):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(embedding_service.service_proof, "request", request)
    assert embedding_service._accept({"port": 1, "token": "t", "api": 1, "version": "0"}) is False


@pytest.mark.asyncio
async def test_a_server_of_the_users_own_is_reached_as_the_environment_says(home):
    own = EmbeddingClient("http", "http://x/embed")
    local = embedding_service.local_client()
    for client in (own, local):
        await client.initialize()
    # A proxy or a .netrc is for the server the user runs somewhere, not for this machine's.
    assert own._client.trust_env and not local._client.trust_env
    for client in (own, local):
        await client.close()


def test_a_service_is_given_a_minute_to_say_what_it_runs(home, monkeypatch):
    asked = []

    def request(*_, timeout, **__):
        asked.append((timeout.connect, timeout.read))
        raise httpx.ConnectError("no proof")

    monkeypatch.setattr(embedding_service.service_proof, "request", request)
    embedding_service._accept({"port": 1, "token": "t", "api": 1})
    assert asked == [(2.0, 60.0)]
    # A record that does not say which interface its service has is of one nobody knows.
    with pytest.raises(Unavailable, match="speaks version None of its interface"):
        embedding_service._accept({"port": 1, "token": "t"})
    assert len(asked) == 1


def test_a_start_the_system_refuses_is_a_reason(home, monkeypatch):
    def refuse(*_):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(service, "launch", refuse)
    with pytest.raises(Unavailable, match="it could not be started: .*denied"):
        embedding_service._start()


# ---- Kept stopped by the user


HOLD = "service.hold"


@pytest.fixture
def soon_noticed(monkeypatch):
    """A process looks for the start every moment rather than every five seconds."""
    monkeypatch.setattr(embedding_service, "AGREEMENT_CHECK_SECS", 0.05)


def _runs(home) -> bool:
    return resident.liveness_held(str(home.dir / "service.alive"))


@pytest.mark.asyncio
async def test_a_held_service_stops_and_no_client_starts_another(home, client, db, monkeypatch):
    monkeypatch.setattr(embedding_service, "STOP_WAIT_SECS", 10.0)
    await _in_use(client)
    assert await client.embed(["before"])
    # It takes the start lock as it ends, and would wait for whoever keeps that lock.
    assert await asyncio.to_thread(embedding_service.hold) is True
    assert not _runs(home)
    assert [e["held"] for e in home.log("asked to stop")] == [True], "it was asked before the hold was written"
    assert embedding_service.state() == {"mode": "local", "state": "held", "reason": None}
    stored = await memory_handlers.do_store("a", {"content": "the kettle is descaled monthly"})
    assert stored["result"] == "stored" and stored["embedded"] is False
    for _ in range(4):
        found = await memory_handlers.do_recall("a", "kettle", 5)
        assert [m["content"] for m in found["messages"]] == ["the kettle is descaled monthly"]
    looks_ended()
    assert len(home.log("start")) == 1
    observed = health.observed_state()
    assert (observed["state"], observed["consecutive_failures"], observed["evidence"]) == ("hint", 0, None)
    assert client.finder._failures == client.finder._fruitless == 0 and client.finder._retry_at == 0.0
    # Held again, with none running, is no error.
    assert embedding_service.hold() is False and embedding_service.is_held()


@pytest.mark.asyncio
async def test_a_recall_says_that_the_user_stopped_it_and_not_that_it_failed(home, client, db):
    for _ in range(2):
        health.observe_failure("an outage from before the hold")
    assert health.maybe_advisory()["severity"] == "fault"
    embedding_service.hold()
    first, second = [(await memory_handlers.do_recall("a", "kettle", 5))["advisory"] for _ in range(2)]
    assert [a["severity"] for a in (first, second)] == ["hint", "hint"]
    assert [a["reason"] for a in (first, second)] == [health.HELD_REASON] * 2
    assert first["evidence"] is None
    assert (first["runbook"], second["runbook"]) == (health.HELD_RUNBOOK_FULL, health.HELD_RUNBOOK_SHORT)
    for runbook in (first["runbook"], second["runbook"]):
        assert "`cpersona embedding start`" in runbook and "Notify the user" not in runbook
    # Once it is lifted the next recall lacks a vector for another reason.
    os.remove(home.dir / HOLD)
    third = await memory_handlers.do_recall("a", "kettle", 5)
    assert "is starting" in third["advisory"]["reason"]
    await soon(lambda: client.finder.state()[0] == "in_use", "it to be started")


@pytest.mark.asyncio
@pytest.mark.parametrize("old", [False, True], ids=["one that looks for the hold", "one of an earlier version"])
async def test_a_service_held_as_it_starts_ends_too(home, client, old):
    home.behave(delay=1.0, old=old)
    client.finder.seek()
    await soon(lambda: home.log("start"), "it to begin to start")
    assert await asyncio.to_thread(embedding_service.hold) is True
    looks_ended()
    assert not _runs(home) and home.record() is None and len(home.log("start")) == 1
    os.remove(home.dir / HOLD)
    assert client.finder.state() == ("idle", None), "the end of the one that was held counts as a failure"


@pytest.mark.asyncio
async def test_a_service_that_ends_for_a_hold_written_as_it_started_has_not_failed(home, client, monkeypatch, caplog):
    launch = service.launch

    def held_meanwhile(*args):  # after the client has looked for the hold
        (home.dir / HOLD).write_text("")
        return launch(*args)

    monkeypatch.setattr(service, "launch", held_meanwhile)
    client.finder.seek()
    looks_ended()
    assert home.log("held") and not _runs(home)
    os.remove(home.dir / HOLD)
    assert client.finder.state() == ("idle", None) and client.finder._failures == 0
    assert "is not available" not in caplog.text


@pytest.mark.asyncio
async def test_a_look_that_waited_for_another_client_starts_nothing_once_it_is_held(home, client):
    with resident.start_lock(str(home.dir / "service.lock"), 1.0):
        client.finder.seek()
        await asyncio.sleep(0.2)
        assert embedding_service.starting()
        (home.dir / HOLD).write_text("")  # its presence is the state, whatever is in it
    looks_ended()
    assert home.log("start") == []
    os.remove(home.dir / HOLD)
    assert client.finder.state() == ("idle", None)


def test_a_service_a_client_of_an_earlier_version_starts_is_not_used(home, monkeypatch):
    built = embedding_service.local_client()
    monkeypatch.setattr(vector, "_embedding_client", built)
    embedding_service.hold()
    home.behave(old=True)  # and one that does not look for the hold stays
    child = subprocess.Popen(embedding_service._argv())
    try:
        wait_until(lambda: home.log("ready"), "it to run")
        assert not built.finder.find() and embedding_service.state()["state"] == "held"
        assert home.log("request") == []
        # Holding it again stops that one.
        assert embedding_service.hold() is True
        assert child.wait(10) == 0
    finally:
        child.kill()
        child.wait()


@pytest.mark.asyncio
async def test_the_fill_carries_on_by_itself_soon_after_the_start(home, client, queue, db, monkeypatch, soon_noticed):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (3600.0,))
    queued = []

    async def queue_blocks():
        queued.append(client.finder.state()[0])

    monkeypatch.setattr(blocks, "queue_backfill", queue_blocks)
    await _in_use(client)
    await asyncio.to_thread(embedding_service.hold)
    asked = []
    embed = client.embed_with_outcome

    async def counted(texts):
        asked.append(texts)
        return await embed(texts)

    monkeypatch.setattr(client, "embed_with_outcome", counted)
    await memory_handlers.do_store("a", {"content": "stored while it is held"})
    await soon(lambda: vector_backfill._parked is not None, "the sweep to give way")
    asked.clear()  # the store asks for its own vector
    await asyncio.sleep(0.3)
    assert asked == [], "the sweep asked a service the user stopped"
    assert vector_backfill._failed == {} and vector_backfill._backoff_step == 0
    assert (await vector_backfill.state())["backfill"]["state"] == "paused_backend"
    assert await _vectors_of(db) == [] and queued == []
    home.behave(delay=0.5)
    assert await asyncio.to_thread(embedding_service.start) is None
    give_up = time.monotonic() + 10
    while await _vectors_of(db) != [("stored while it is held", "1:fake")]:
        assert time.monotonic() < give_up, "the fill did not carry on"
        await asyncio.sleep(0.05)
    assert queued == ["in_use"], "the blocks left out meanwhile wait for a restart"
    assert len(home.log("start")) == 2


@pytest.mark.asyncio
async def test_a_fill_that_waits_alone_notices_the_start(home, client, queue, db, monkeypatch, soon_noticed):
    monkeypatch.setattr(config, "BLOCK_BUILD_ENABLED", False)  # whose builds look for the start too
    await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', 'x', '2026-10-01')")
    await db.commit()
    embedding_service.hold()
    await vector_backfill.queue_vector_backfill("startup")
    await soon(lambda: vector_backfill._parked is not None, "the sweep to give way")
    os.remove(home.dir / HOLD)
    await _until_nothing_is_queued(db)
    assert await _vectors_of(db) == [("x", "1:fake")]


@pytest.mark.asyncio
async def test_a_request_cut_short_by_the_hold_is_not_held_against_its_record(home, client, queue, db, monkeypatch):
    await _in_use(client)
    monkeypatch.setattr(vector_backfill, "_schedule_resume", lambda delay: None)

    async def cut_short(texts):
        (home.dir / HOLD).write_text("")
        return None, EmbedOutcome(attempted=True, ok=False, error="stopping")

    monkeypatch.setattr(client, "embed_with_outcome", cut_short)
    await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', 'x', '2026-10-01')")
    await db.commit()
    await vector_backfill.queue_vector_backfill("startup")
    await soon(lambda: vector_backfill._parked is not None, "the sweep to give way")
    assert vector_backfill._parked_for == vector_backfill._HELD
    assert vector_backfill._failed == {} and vector_backfill._parked["after_id"] == 0


@pytest.mark.asyncio
async def test_a_sweep_that_waits_for_a_failed_service_notices_a_hold_and_its_end(
    home, client, queue, db, monkeypatch, soon_noticed
):
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (3600.0,))
    home.behave(says="it cannot")
    client.finder.seek()
    looks_ended()
    client.finder._retry_at = time.monotonic() + 3600
    await memory_handlers.do_store("a", {"content": "stored during the failure"})
    await soon(lambda: vector_backfill._parked_for == vector_backfill._BACKEND, "the sweep to wait")
    await asyncio.to_thread(embedding_service.hold)
    await soon(lambda: vector_backfill._parked_for == vector_backfill._HELD, "the hold to be noticed")
    vector_backfill.wake_after_recovery()
    home.behave()  # the user mended it
    os.remove(home.dir / HOLD)
    give_up = time.monotonic() + 10
    while not await _vectors_of(db):
        assert time.monotonic() < give_up, "the waits of the failure from before the hold went on"
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_no_blocks_are_queued_or_built_while_it_is_held(home, client, queue, db, monkeypatch, soon_noticed):
    monkeypatch.setattr(config, "BLOCK_BUILD_ENABLED", True)
    text = "The kettle is descaled monthly.\n\nThe filter is changed in spring.\n\nThe lid is loose."
    cur = await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', ?, '2026-10-01')", (text,))
    await db.commit()
    embedding_service.hold()
    assert await blocks.queue_build("mem", cur.lastrowid, "a", "") is None
    assert await blocks.queue_backfill() is False
    # Queued before the hold: not failed, retried and dropped, but left to the sweep.
    assert "kept stopped" in await blocks.build_blocks({"kind": "mem", "id": cur.lastrowid})
    assert "kept stopped" in await blocks.backfill({})
    swept = []

    async def sweep(payload):
        swept.append(payload)
        return "swept"

    monkeypatch.setattr(blocks, "backfill", sweep)
    await asyncio.sleep(0.2)
    assert swept == []
    os.remove(home.dir / HOLD)
    await soon(lambda: swept, "the sweep that builds what was left out")
    assert swept == [{}]


@pytest.mark.asyncio
async def test_the_checks_call_a_held_service_no_fault(home, client, db):
    await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', 'x', '2026-10-01')")
    await db.commit()
    assert (await checks.check_null_embedding(db, "", False))[0]["severity"] == "critical"
    embedding_service.hold()
    dim, reached = await checks.probe_embedding_dim()
    assert dim is None and health.observed_state()["consecutive_failures"] == 0
    for cache in (None, {"expected_dim": None, "dim_probe_reached_backend": reached}):
        (found,) = await checks.check_embedding_backend(db, "", cache is not None, cache)
        assert (found["type"], found["severity"]) == ("embedding_backend_held", "info")
        assert "`cpersona embedding start`" in found["hint"]
    (found,) = await checks.check_null_embedding(db, "", False)
    assert (found["severity"], found["repairable"]) == ("info", 0)
    assert "keeps the local embedding service stopped" in found["hint"]
    assert await checks.prefetch_null_embeddings(db, backend_answered=True) == {"memories": {}, "episodes": {}}


def test_the_hold_is_a_private_file_and_needs_no_model(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    before = time.time()
    assert embedding_service.hold() is False
    path = tmp_path / ".cembedding" / HOLD
    assert before <= json.loads(path.read_text())["held_at"] <= time.time()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert embedding_service.is_held()


def test_a_model_that_is_missing_is_told_before_the_hold(home, monkeypatch):
    monkeypatch.setattr(vector, "_embedding_client", embedding_service.local_client())
    embedding_service.hold()
    _without_a_file(home)
    told = embedding_service.state()
    assert told["state"] == "not_set_up" and "incomplete" in told["reason"] and not embedding_service.held()


def test_a_server_of_the_users_own_is_not_held(home, monkeypatch):
    (home.dir / HOLD).write_text("")
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(vector, "_embedding_client", _Answered(EmbedOutcome(attempted=True, ok=True)))
    assert not embedding_service.held() and embedding_service.state()["state"] == "in_use"
    health.observe_failure("x")
    assert health.observed_state()["consecutive_failures"] == 1


def test_a_start_while_it_is_being_stopped_ends_the_hold_and_says_so(home, monkeypatch, capsys):
    monkeypatch.setattr(embedding_service, "STOP_WAIT_SECS", 3.0)
    assert embedding_service.start() is None
    home.behave(deaf=True)
    real = service._ask_to_stop

    def asked(*args):
        real(*args)
        os.remove(home.dir / HOLD)

    monkeypatch.setattr(service, "_ask_to_stop", asked)
    assert embedding_model.main(["hold"]) == 1
    assert "was started again while it was being stopped" in capsys.readouterr().err
    assert len(home.log("asked to stop")) == 1


def test_a_service_that_does_not_stop_is_told_and_stays_held(home, monkeypatch, capsys):
    monkeypatch.setattr(embedding_service, "STOP_WAIT_SECS", 0.5)
    assert embedding_service.start() is None
    home.behave(deaf=True)
    began = time.monotonic()
    assert embedding_model.main(["hold"]) == 1
    assert time.monotonic() - began >= 0.5, "it was not given the time to finish its requests"
    said = capsys.readouterr().err
    assert "has not stopped within 0.5 seconds" in said and f"lsof {home.dir / 'service.alive'}" in said
    assert len(home.log("asked to stop")) == 1 and embedding_service.is_held() and _runs(home)


def test_the_commands_hold_it_and_start_it_again(home, capsys):
    assert embedding_model.main(["start"]) == 0
    assert "is running" in capsys.readouterr().out
    assert embedding_model.main(["start"]) == 0 and len(home.log("start")) == 1
    assert embedding_model.main(["hold"]) == 0
    assert "Stopped the local embedding service." in capsys.readouterr().out
    assert embedding_model.main(["hold"]) == 0
    assert "No local embedding service was running. It stays stopped" in capsys.readouterr().out
    assert embedding_model.main(["status"]) == 0
    assert "kept stopped until `cpersona embedding start`" in capsys.readouterr().out
    assert embedding_model.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["held"] is True
    assert embedding_model.main(["start"]) == 0
    capsys.readouterr()
    assert _runs(home) and not embedding_service.is_held()
    assert embedding_model.main(["status"]) == 0
    assert "kept stopped" not in capsys.readouterr().out
    assert embedding_model.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["held"] is False


@pytest.mark.parametrize("held", [True, False])
def test_a_start_with_something_missing_says_what_and_lifts_the_hold(home, capsys, held):
    if held:
        embedding_service.hold()
    _without_agreement(home)
    assert embedding_model.main(["start"]) == 1
    said = capsys.readouterr().err
    assert "`cpersona embedding install` asks before it fetches it" in said
    assert ("It is no longer kept stopped." in said) is held
    assert not embedding_service.is_held() and home.log("start") == []


def test_a_start_that_is_overtaken_by_a_hold_does_not_say_that_it_runs(home, monkeypatch, capsys):
    accept = embedding_service._accept

    def held_meanwhile(record):
        (home.dir / HOLD).write_text("")
        return accept(record)

    monkeypatch.setattr(embedding_service, "_accept", held_meanwhile)
    assert embedding_model.main(["start"]) == 1
    said = capsys.readouterr().err
    assert "was not started: the user stopped it" in said and "no longer" not in said


def test_a_start_that_fails_says_why(home, capsys):
    home.behave(says="cannot start: onnxruntime is not installed")
    assert embedding_model.main(["start"]) == 1
    assert "cannot start: onnxruntime is not installed" in capsys.readouterr().err


def test_a_directory_that_cannot_be_used_is_told_and_not_raised(home, monkeypatch, capsys):
    def refuse(*_):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(resident, "write_record", refuse)
    monkeypatch.setattr(service, "remove_hold", refuse)
    assert embedding_model.main(["hold"]) == 1 and embedding_model.main(["start"]) == 1
    assert capsys.readouterr().err.count("denied") == 2


LONG = "The kettle is descaled monthly by the owner. " * 6
PARAGRAPHS = "The kettle is descaled monthly.\n\nThe filter is changed in spring.\n\nThe lid is loose."


async def _parents_with(db, table: str) -> list[int]:
    return [r[0] for r in await db.execute_fetchall(f"SELECT DISTINCT parent_id FROM {table} ORDER BY parent_id")]


async def _queued(db) -> list[tuple[str, int]]:
    return [
        tuple(r) for r in await db.execute_fetchall("SELECT task_type, retries FROM pending_memory_tasks ORDER BY id")
    ]


async def _until_nothing_is_queued(db) -> None:
    give_up = time.monotonic() + 15
    while await _queued(db) or vector_backfill._parked is not None:
        assert time.monotonic() < give_up, f"still queued: {await _queued(db)}, parked: {vector_backfill._parked}"
        await asyncio.sleep(0.05)


@pytest_asyncio.fixture
async def derived(db):
    """No nodes and blocks of the tests before this one."""
    for table in ("record_nodes", "record_blocks"):
        await db.execute(f"DELETE FROM {table}")
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True], ids=["the same process", "one started again meanwhile"])
async def test_long_records_of_a_hold_get_their_nodes_after_the_start(
    home, client, queue, db, derived, monkeypatch, soon_noticed, caplog, restarted
):
    caplog.set_level(logging.INFO, "cpersona.tasks")
    home.behave(window=50)
    await _in_use(client)
    before = await memory_handlers.do_store("a", {"content": "zero " + LONG})
    assert before["nodes"] == {"status": "queued"}
    await _until_nothing_is_queued(db)
    assert await _parents_with(db, "record_nodes") == [before["id"]]
    await asyncio.to_thread(embedding_service.hold)
    held = await memory_handlers.do_store("a", {"content": "one " + LONG})
    short = await memory_handlers.do_store("a", {"content": "two"})
    # A merge copies records with the vectors they have, so nothing but this queues theirs.
    text = "three " + LONG
    cur = await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('b', ?, '2026-10-01')", (text,))
    await db.commit()
    copied = cur.lastrowid
    await admin_handlers._queue_derived_builds("b", [{"id": f"mem:{copied}", "text": text}], "")
    # Other work is not kept waiting behind them.
    await tasks._task_queue.enqueue("unknown", "a", {})
    await soon(lambda: "unknown task type" in caplog.text, "the work behind the builds")
    if restarted:
        await queue.stop()
        vector_backfill.stop()
        monkeypatch.setattr(tasks, "_task_queue", tasks.MemoryTaskQueue())
        await tasks._task_queue.start()
    await asyncio.sleep(0.3)
    assert await _queued(db) == [("build_nodes", 0)] * 3
    assert await asyncio.to_thread(embedding_service.start) is None
    if restarted:
        await vector_backfill.queue_vector_backfill("startup")
    await _until_nothing_is_queued(db)
    long = [before["id"], held["id"], copied]
    assert await _parents_with(db, "record_nodes") == long and short["id"] not in long
    # A block may not cross the end of a node: the sweep came after the builds.
    assert await blocks.records_without_current_blocks(db, isolation_where(agent_id=None)) == []
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "unknown task type" in errors[0], "waiting is no failure"
    if restarted:
        await tasks._task_queue.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["build_nodes", "build_blocks"])
async def test_a_build_the_hold_cuts_short_has_not_failed(home, client, queue, db, derived, monkeypatch, caplog, task):
    await _in_use(client)
    module, tries = (nodes if task == "build_nodes" else blocks), []
    build = getattr(module, task)

    async def cut_short(payload):
        tries.append(payload)
        if len(tries) == 1:
            (home.dir / HOLD).write_text("")
            raise RuntimeError("stopping")
        return await build(payload)

    monkeypatch.setattr(module, task, cut_short)
    await tasks._task_queue.enqueue(task, "a", {"kind": "mem", "id": 1})
    await soon(lambda: tries, "the build")
    await asyncio.sleep(0.2)
    # The nodes wait in the queue, and a sweep finds the blocks that are missing.
    assert await _queued(db) == ([(task, 0)] if task == "build_nodes" else [])
    assert "failed" not in caplog.text and vector_backfill.awaits_start()


@pytest.mark.asyncio
async def test_a_record_stored_as_the_hold_begins_is_measured_after_it(home, client, queue, monkeypatch):
    await _in_use(client)

    async def cut_short(texts):
        (home.dir / HOLD).write_text("")

    monkeypatch.setattr(client, "count_tokens", cut_short)
    assert await nodes.runs_past_window("x") is True
    os.remove(home.dir / HOLD)
    monkeypatch.setattr(client, "count_tokens", lambda texts: asyncio.sleep(0))
    assert await nodes.runs_past_window("x") is False, "a server without the report has no nodes to build"
    queued = []
    monkeypatch.setattr(nodes, "queue_build", lambda *build: asyncio.sleep(0, queued.append(build)))
    await admin_handlers._queue_derived_builds("a", [{"id": "mem:1", "text": "x"}], "")
    assert queued == [], "nor has a copied record"


@pytest.mark.asyncio
async def test_builds_that_wait_for_the_start_are_not_stale(home, client, db):
    await db.executemany(
        "INSERT INTO pending_memory_tasks (task_type, agent_id, payload, created_at) VALUES (?, 'a', '{}', ?)",
        [("build_nodes", "2026-10-01 00:00:00"), ("update_profile", "2026-10-01 00:00:00")],
    )
    await db.commit()
    embedding_service.hold()
    (found,) = await checks.check_stale_pending_tasks(db, "", True)
    assert found["count"] == found["repairable"] == 1
    assert await _queued(db) == [("build_nodes", 0)]
    assert await checks.check_stale_pending_tasks(db, "", False) == []
    os.remove(home.dir / HOLD)
    assert (await checks.check_stale_pending_tasks(db, "", False))[0]["count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fix", [False, True])
async def test_a_health_check_asks_for_no_repair_of_what_waits_for_the_start(home, client, db, derived, fix):
    await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', ?, '2026-10-01')", (PARAGRAPHS,))
    await db.commit()
    embedding_service.hold()
    report = await maintenance_handlers.do_check_health(agent_id="", fix=fix)
    found = {issue["type"]: issue for issue in report["issues"]}
    assert {i["severity"] for i in found.values()} == {"info"}
    assert (found["missing_nodes"]["count"], found["missing_nodes"]["repairable"]) == (None, None)
    assert "needs_human_review" not in found["missing_nodes"]
    assert (found["missing_blocks"]["count"], found["missing_blocks"]["repairable"]) == (1, 0)
    assert "build_failed" not in found["missing_blocks"] and found["missing_blocks"].get("built", 0) == 0
    for name in ("missing_nodes", "missing_blocks"):
        assert "`cpersona embedding start`" in found[name]["hint"] and "CEmbedding 0.8.0" not in found[name]["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [False, True], ids=["nothing asked meanwhile", "a record stored meanwhile"])
async def test_a_hold_that_ends_before_a_process_looks_for_it_ends_the_wait_too(
    home, client, queue, db, derived, monkeypatch, soon_noticed, stored
):
    """The natural way to restart a service that failed: hold, start, at once."""
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (3600.0,))
    client.finder._backoff = (3600.0,)
    home.behave(says="it cannot")
    client.finder.seek()
    looks_ended()
    await memory_handlers.do_store("a", {"content": "stored during the failure"})
    await soon(lambda: vector_backfill._parked_for == vector_backfill._BACKEND, "the sweep to wait")
    # Under the write lock: the queue may be writing on the same connection.
    async with database.transaction() as writing:
        cur = await writing.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', ?, '2026-10-01')", (PARAGRAPHS,))
    home.behave()  # the user mended it
    # On the event loop's thread, so that nothing else here runs until the start is over.
    embedding_service.hold()
    if stored:
        assert await blocks.queue_build("mem", cur.lastrowid, "a", "") is None
    assert embedding_service.start() is None
    give_up = time.monotonic() + 10
    while len(await _vectors_of(db)) != 2:
        assert time.monotonic() < give_up, "the waits of the failure from before the hold went on"
        await asyncio.sleep(0.05)
    assert embedding_service.state()["state"] == "in_use" and len(home.log("ready")) == 1
    if stored:
        await _until_nothing_is_queued(db)
        assert await _parents_with(db, "record_blocks") == [cur.lastrowid]


@pytest.mark.asyncio
async def test_what_waits_for_the_start_waits_until_the_service_is_found(home, client, queue, db, derived, soon_noticed):
    """A start that fails is the user's to mend, however long it takes them."""
    client.finder._backoff = (0.1,)
    home.behave(window=50)
    embedding_service.hold()
    held = await memory_handlers.do_store("a", {"content": LONG})
    home.behave(window=50, says="it cannot")
    assert "it cannot" in await asyncio.to_thread(embedding_service.start)
    await soon(lambda: len(home.log("start")) >= 4, "it to be tried again")
    assert await _queued(db) == [("build_nodes", 0)] and embedding_service.state()["state"] == "failed"
    home.behave(window=50)
    await soon(lambda: client.finder.state()[0] == "in_use", "it to start")
    await _until_nothing_is_queued(db)
    assert await _parents_with(db, "record_nodes") == await _parents_with(db, "record_blocks") == [held["id"]]


@pytest.mark.asyncio
async def test_builds_run_after_the_start_with_nothing_else_to_do(home, client, queue, db, derived, monkeypatch, soon_noticed):
    monkeypatch.setattr(config, "BLOCK_BUILD_ENABLED", False)
    home.behave(window=50)
    await _in_use(client)
    long = (await memory_handlers.do_store("a", {"content": LONG}))["id"]
    await _until_nothing_is_queued(db)
    await db.execute("DELETE FROM record_nodes")
    await db.commit()
    await asyncio.to_thread(embedding_service.hold)
    await nodes.queue_build("mem", long, "a", "")
    await soon(lambda: vector_backfill._resume_task is not None, "the queue to pass it over")
    assert await asyncio.to_thread(embedding_service.start) is None
    await _until_nothing_is_queued(db)
    assert await _parents_with(db, "record_nodes") == [long]


@pytest.mark.asyncio
@pytest.mark.parametrize("meanwhile", ["held again as it is found", "the sweep for the blocks cannot be queued"])
async def test_what_goes_wrong_at_the_start_leaves_no_build_waiting(
    home, client, queue, db, derived, monkeypatch, soon_noticed, meanwhile
):
    home.behave(window=50)
    await _in_use(client)
    long = (await memory_handlers.do_store("a", {"content": LONG}))["id"]
    await _until_nothing_is_queued(db)
    await db.execute("DELETE FROM record_nodes")
    await db.commit()
    came = []
    started_again = embedding_service.started_again

    async def held_again():
        await started_again()
        if not came:
            (home.dir / HOLD).write_text("")
        came.append(True)

    async def refused():
        came.append(True)
        raise RuntimeError("database is locked")

    if meanwhile == "held again as it is found":
        monkeypatch.setattr(embedding_service, "started_again", held_again)
    else:
        monkeypatch.setattr(blocks, "queue_backfill", refused)
    (home.dir / HOLD).write_text("")
    await nodes.queue_build("mem", long, "a", "")
    await soon(lambda: vector_backfill._resume_task is not None, "the queue to pass it over")
    os.remove(home.dir / HOLD)
    await soon(lambda: came, meanwhile)
    if embedding_service.is_held():
        await asyncio.sleep(0.2)
        assert await _queued(db) == [("build_nodes", 0)]
        os.remove(home.dir / HOLD)
    await _until_nothing_is_queued(db)
    assert await _parents_with(db, "record_nodes") == [long]


@pytest.mark.asyncio
async def test_a_wait_that_is_replaced_leaves_the_sweep_for_the_blocks_to_the_next(
    home, client, queue, monkeypatch, soon_noticed
):
    await _in_use(client)
    calls = []

    async def queue_blocks():
        calls.append(True)
        if len(calls) == 1:
            await asyncio.Event().wait()  # the store is busy

    monkeypatch.setattr(blocks, "queue_backfill", queue_blocks)
    (home.dir / HOLD).write_text("")
    assert vector_backfill.awaits_start()
    os.remove(home.dir / HOLD)
    await soon(lambda: calls, "the sweep to be queued")
    # A run of the fill that saw the hold gives way only now.
    vector_backfill._park(vector_backfill._payload("mem", 0), vector_backfill._HELD)
    await soon(lambda: len(calls) == 2, "the sweep to be queued by the wait that took over")


@pytest.mark.asyncio
async def test_a_service_that_fails_after_a_start_is_waited_for_from_the_first_wait(
    home, client, queue, db, monkeypatch, soon_noticed, caplog
):
    caplog.set_level(logging.INFO, "cpersona.vector_backfill")
    monkeypatch.setattr(vector_backfill, "BACKOFF_SECS", (3600.0, 7200.0, 10800.0))
    home.behave(says="it cannot")
    client.finder.seek()
    looks_ended()
    await memory_handlers.do_store("a", {"content": "stored during the failure"})
    await soon(lambda: vector_backfill._parked_for == vector_backfill._BACKEND, "the sweep to wait")
    embedding_service.hold()
    await soon(lambda: vector_backfill._parked_for == vector_backfill._HELD, "the hold to be noticed")
    home.behave(dies=True)
    os.remove(home.dir / HOLD)
    await soon(lambda: vector_backfill._parked_for == vector_backfill._BACKEND, "the sweep to wait again")
    waits = [r.args[0] for r in caplog.records if "trying again in" in r.msg]
    assert waits == [3600.0, 3600.0]


def test_a_hold_waits_out_the_look_of_another_client(home, monkeypatch):
    """That client may have waited a whole look for a third before its own began."""
    waits, lock = [], resident.start_lock

    def start_lock(path, seconds):
        waits.append(seconds)
        return lock(path, seconds)

    monkeypatch.setattr(resident, "start_lock", start_lock)
    assert embedding_service.hold() is False
    assert waits == [2 * resident_client.START_SECS] == [120.0]


@pytest.mark.asyncio
async def test_a_request_that_was_held_is_no_failure_of_a_service_that_goes_on(home, client, db, monkeypatch):
    monkeypatch.setattr(embedding_service, "STOP_WAIT_SECS", 0.3)
    await _in_use(client)
    home.behave(deaf=True)
    with pytest.raises(service.ServiceError, match="has not stopped"):
        await asyncio.to_thread(embedding_service.hold)
    await memory_handlers.do_recall("a", "kettle", 5)
    assert embedding_service.state()["state"] == "held"
    assert await asyncio.to_thread(embedding_service.start) is None
    assert embedding_service.state() == {"mode": "local", "state": "in_use", "reason": None}
    # One that was refused when it began, and ended after the start.
    embed = EmbeddingClient._embed

    async def lifted_meanwhile(self, texts):
        answer = await embed(self, texts)
        os.remove(home.dir / HOLD)
        return answer

    monkeypatch.setattr(EmbeddingClient, "_embed", lifted_meanwhile)
    (home.dir / HOLD).write_text("")
    assert await client.embed(["during the hold"]) is None
    assert embedding_service.state()["state"] == "in_use"
    # A failure that is the service's own is still told.
    monkeypatch.setattr(EmbeddingClient, "_embed", embed)
    home.behave(stopping=True)
    assert await client.embed(["after it"]) is None
    assert client.last_outcome is not None and not client.last_outcome.ok


# --- a command that serves its store itself (cpersona/in_process.py) -----------------


def test_a_command_finds_or_starts_the_service_and_says_why_there_is_none(home, monkeypatch):
    monkeypatch.setattr(in_process, "_read", lambda environ: True)
    assert in_process.wait_for_model({}) is None and len(home.log("start")) == 1
    assert in_process.wait_for_model({}) is None and len(home.log("start")) == 1  # found, not started again
    embedding_service.hold()
    assert in_process.wait_for_model({}) == embedding_service.HELD
    service.remove_hold(embedding_service._path(service.HOLD_SUFFIX))
    monkeypatch.setattr(embedding_service, "_argv", lambda: [sys.executable, "-c", "raise SystemExit('no such model')"])
    assert "no such model" in in_process.wait_for_model({})
    # Only the local service is one to wait for.
    monkeypatch.setattr(embedding_service, "find", lambda: pytest.fail("looked for"))
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", True)
    assert in_process.wait_for_model({}) is None
    monkeypatch.setattr(config, "EMBEDDING_CONFIGURED", False)
    monkeypatch.setattr(embedding_model, "package_missing", lambda: "the package")
    assert in_process.wait_for_model({}) is None


#: ``cpersona <tool>``, with the small model of these tests and the stand-in that runs it.
_COMMAND = f"""
import hashlib, sys
from cpersona import embedding_model, in_process, tool_cli
FILES = {FILES!r}
embedding_model.FILES = tuple(embedding_model.ModelFile(n, n, len(d), hashlib.sha256(d).hexdigest()) for n, d in FILES.items())
embedding_model.package_missing = lambda: None
read = in_process._read
def reading(environ):
    answer = read(environ)
    from cpersona import embedding_service
    embedding_service._argv = lambda: ARGV
    return answer
in_process._read = reading
sys.exit(tool_cli.call_tool(sys.argv[1:]))
"""


@pytest.mark.parametrize("works", [True, False])
def test_no_service_with_the_local_model_embeds_or_says_why_not(home, tmp_path, monkeypatch, works):
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path / "svc"))
    store = str(tmp_path / "a.db")
    env = {k: v for k, v in os.environ.items() if not k.startswith(service.SETTING_PREFIXES)} | {
        "CPERSONA_SERVICE_DIR": str(tmp_path / "svc"),
        "CPERSONA_DB_PATH": store,
        "CPERSONA_DASHBOARD_STORES_PATH": str(tmp_path / "stores.json"),
        "CPERSONA_UPDATE_CHECK": "false",
    }
    open(store, "wb").close()
    noted = {"stores": [{"path": store, "last_used": "2026-01-01", "settings": {"CPERSONA_DB_PATH": store, "CPERSONA_UPDATE_CHECK": "false"}}]}
    with fileperms.open_private(str(tmp_path / "stores.json"), "w", encoding="utf-8") as fh:
        json.dump(noted, fh)
    argv = [sys.executable, "-P", FAKE] if works else [sys.executable, "-c", "raise SystemExit('no such model')"]
    program = _COMMAND.replace("ARGV", repr(argv))
    began = time.monotonic()
    try:
        done = subprocess.run(
            [sys.executable, "-c", program, "store", "the kettle", "--agent_id", "a", "--no-service"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
    finally:
        embedding_service.hold()  # stops the stand-in the command started
    assert done.returncode == 0, done.stderr[-2000:]
    answer = json.loads(json.loads(done.stdout)["content"][0]["text"])
    assert answer["result"] == "stored" and answer["embedded"] is works
    assert ("only the words of memories are used now: " in done.stderr) is not works
    assert works or ("no such model" in done.stderr and "Traceback" not in done.stderr)
    assert not [row for row in service.known_services() if row["running"]] and time.monotonic() - began < 60
