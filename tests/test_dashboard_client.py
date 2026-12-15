"""The command line's dashboard reads through the local service (dashboard/client.py).

What has to hold: the page's data comes from the store's service and not from the
file; when no service runs, the dashboard starts one configured as the store's
clients configured theirs, so a client that comes after it is not refused; and a
service that stopped while the page was open is found or started again on the next
read. One test starts real services in subprocesses; the rest drive the pieces.
"""

import json
import os
import threading
import urllib.request

import httpx
import pytest

from cpersona import fileperms, known_stores, service
from cpersona.dashboard import __main__ as dashboard_cli
from cpersona.dashboard import client, local, store, web


@pytest.fixture
def stores_file(tmp_path, monkeypatch):
    path = tmp_path / "stores.json"
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(path))
    monkeypatch.setattr("cpersona.config.DASHBOARD_STORES", True)
    return path


# ---- The settings a service notes beside its store

def test_a_note_without_settings_keeps_the_ones_a_service_noted(stores_file, tmp_path):
    db = str(tmp_path / "a.db")
    known_stores.remember(db, {"CPERSONA_DB_PATH": db, "EMBEDDING_API_URL": "http://127.0.0.1:18000"})
    # The dashboard notes the store it was named with, with no settings of its own.
    known_stores.remember(db)
    assert known_stores.settings_of(db) == {"CPERSONA_DB_PATH": db, "EMBEDDING_API_URL": "http://127.0.0.1:18000"}
    # A service that runs with other settings replaces them.
    known_stores.remember(db, {"CPERSONA_DB_PATH": db})
    assert known_stores.settings_of(db) == {"CPERSONA_DB_PATH": db}
    assert known_stores.settings_of(str(tmp_path / "other.db")) is None


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
def test_settings_are_read_only_from_this_users_private_file_and_never_copied_into_it(stores_file, tmp_path):
    db = str(tmp_path / "a.db")
    known_stores.remember(db, {"EMBEDDING_API_URL": "http://127.0.0.1:18000"})
    assert known_stores.settings_of(db) is not None
    # Anyone who could write the list could choose the service's environment, so
    # its settings are not known: a dashboard stops rather than guess.
    os.chmod(stores_file, 0o644)
    with pytest.raises(known_stores.UnusableNote, match="chmod 600"):
        known_stores.settings_of(db)
    # A note rewrites the list as this user's private file; the settings of a list
    # that was not one are left out of it rather than vouched for.
    known_stores.remember(db)
    assert oct(os.stat(stores_file).st_mode & 0o777) == "0o600"
    assert known_stores.settings_of(db) is None
    # The same for a list that is a link to someone else's file.
    planted = tmp_path / "planted.json"
    planted.write_text(json.dumps({"stores": [{"path": db, "settings": {"EMBEDDING_API_URL": "http://elsewhere"}}]}))
    os.chmod(planted, 0o644)
    os.remove(stores_file)
    os.symlink(planted, stores_file)
    with pytest.raises(known_stores.UnusableNote):
        known_stores.settings_of(db)
    known_stores.remember(db)
    assert not os.path.islink(stores_file)
    assert known_stores.settings_of(db) is None


def test_only_a_stores_settings_are_read_back(stores_file, tmp_path, monkeypatch):
    db = str(tmp_path / "a.db")
    known_stores.remember(
        db,
        {
            "CPERSONA_DB_PATH": db,
            "EMBEDDING_MODE": "http",
            # Names a store's settings never have: what the service would run, and
            # how one connection is made.
            "PYTHONPATH": "/somewhere/else",
            "DYLD_INSERT_LIBRARIES": "/somewhere/lib.dylib",
            "CPERSONA_TRANSPORT": "streamable-http",
        },
    )
    assert known_stores.settings_of(db) == {"CPERSONA_DB_PATH": db, "EMBEDDING_MODE": "http"}
    # The dashboard keeps to those names too, whatever the list hands it.
    env = client.environ_for(db, {"CPERSONA_DB_PATH": db, "PYTHONPATH": "/x"}, {"PATH": "/bin"})
    assert "PYTHONPATH" not in env and env["CPERSONA_DB_PATH"] == db


def test_a_store_named_another_way_finds_its_clients_note(stores_file, tmp_path):
    real = tmp_path / "real.db"
    real.write_bytes(b"")
    link = tmp_path / "link.db"
    os.symlink(real, link)
    known_stores.remember(str(real), {"CPERSONA_DB_PATH": str(real), "EMBEDDING_MODE": "http"})
    assert known_stores.settings_of(str(link))["EMBEDDING_MODE"] == "http"
    # The service is found under the name its clients use, which is its key.
    assert client.reader_for(str(link), {}).environ["CPERSONA_DB_PATH"] == str(real)


def test_the_list_is_among_the_files_the_permission_check_reads(stores_file):
    assert str(stores_file) in {p.path for p in fileperms.owned_paths()}


def test_the_service_is_found_with_the_noted_settings_in_place_of_its_own(stores_file, tmp_path):
    db = str(tmp_path / "a.db")
    known_stores.remember(db, {"CPERSONA_DB_PATH": db, "EMBEDDING_API_URL": "http://noted"})
    terminal = {"PATH": "/bin", "CPERSONA_SERVICE_DIR": "/svc", "EMBEDDING_MODE": "none", "EMBEDDING_API_URL": "http://mine"}
    env = client.reader_for(db, terminal).environ
    assert env["EMBEDDING_API_URL"] == "http://noted"
    assert "EMBEDDING_MODE" not in env  # a store setting the noted service did not have
    assert env["PATH"] == "/bin" and env["CPERSONA_SERVICE_DIR"] == "/svc"  # not settings of the store
    assert env["CPERSONA_DB_PATH"] == db


def test_without_a_note_the_dashboard_reads_the_file_itself(stores_file, tmp_path, monkeypatch):
    # No client has used the store through a service yet (right after an upgrade,
    # say): a service started with the terminal's settings would refuse the client
    # that comes next, so none is started.
    db = str(tmp_path / "a.db")
    assert client.reader_for(db, {"EMBEDDING_MODE": "none"}) is None
    monkeypatch.setattr(store, "open_store", lambda path: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(local, "probe", lambda port: None)
    seen = {}
    monkeypatch.setattr(web, "make_server", lambda path, port, **kw: seen.update(kw) or (_ for _ in ()).throw(OSError("stop here")))
    assert dashboard_cli.main(["--db", db, "--port", "0", "--no-browser"]) == 2
    assert seen["read"] is None and seen["health"] is None


def test_the_list_is_written_through_a_temp_file_no_other_writer_holds(stores_file, monkeypatch, tmp_path):
    db = str(tmp_path / "a.db")
    # A file at the name a writer would derive from the list's name and its process.
    planted = tmp_path / f"stores.json.tmp.{os.getpid()}"
    planted.write_text("planted")
    known_stores.remember(db, {"CPERSONA_DB_PATH": db})
    assert planted.read_text() == "planted"
    assert known_stores.settings_of(db) == {"CPERSONA_DB_PATH": db}
    # A write that fails leaves no temp file holding the list's keys behind.
    monkeypatch.setattr(known_stores.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("disk full")))
    known_stores.remember(db, {"CPERSONA_DB_PATH": db, "EMBEDDING_API_URL": "http://127.0.0.1:18000"})
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("stores.json")) == ["stores.json", planted.name]


# ---- The page's data comes from the reader it is given

def test_the_handler_answers_from_the_reader_it_is_given_and_not_the_file(tmp_path):
    asked = []

    def read(db_path, route, q, name):
        asked.append((route, q))
        return 200, {"from": "service"}

    server, _ = web.make_server(str(tmp_path / "none.db"), 0, token="tok", read=read)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/memories?q=x", headers={"Authorization": "Bearer tok", "Host": f"127.0.0.1:{port}"}
        )
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - loopback
            assert json.loads(response.read()) == {"from": "service"}
    finally:
        server.shutdown()
        server.server_close()
    assert asked == [("/api/memories", {"q": "x"})]


def test_each_read_finds_the_service_again_and_goes_through_no_proxy(monkeypatch, tmp_path):
    reader = client.ServiceReader({})
    found = []
    monkeypatch.setattr(service, "ensure", lambda env, **kw: found.append(kw) or service.Service("k", "http://127.0.0.1:1/mcp/", "t", 1, False))
    calls = []

    def request(method, url, token, **kw):
        calls.append((method, url, token))
        return httpx.Response(200, json={"ok": True})

    # Through the proving client (cpersona/service_proof.py), which proves each
    # connection and never uses a proxy named in the environment: either would
    # otherwise hand the service's token to another program.
    monkeypatch.setattr(client.service_proof, "request", request)
    for _ in range(2):
        assert reader.answer("", "/api/overview", {}, "") == (200, {"ok": True})
    # Found again for each read: a port the service left may be another program's now.
    assert len(found) == 2
    assert calls[0] == ("GET", "http://127.0.0.1:1/api/v1/overview", "t")


def test_a_route_that_is_not_one_word_is_not_sent(monkeypatch, tmp_path):
    reader = client.ServiceReader({})
    monkeypatch.setattr(service, "ensure", lambda env, **kw: pytest.fail("the service was asked"))
    # The service's own routes are not the read API's: instance names the store's path.
    for route in ("/api/../../mcp/", "/api/x/../instance", "/api/overview/", "/api/Overview", "/api/instance", "/api/stop"):
        assert reader.answer("", route, {}, "")[0] == 404, route


def test_a_read_answered_by_a_stopping_service_is_sent_to_the_next_one(monkeypatch, tmp_path):
    reader = client.ServiceReader({})
    monkeypatch.setattr(service, "ensure", lambda env, **kw: service.Service("k", "http://127.0.0.1:1/mcp/", "t", 1, False))
    answers = [httpx.Response(503, json={"stopping": True}), httpx.Response(200, json={"rows": []})]
    monkeypatch.setattr(reader, "_send", lambda svc, route, query: answers.pop(0))
    assert reader.answer("", "/api/memories", {}, "") == (200, {"rows": []})
    assert answers == []


@pytest.mark.parametrize(
    "failure",
    # Nothing listens or what listens did not prove itself (a ConnectError), or the
    # proof was not answered in time: in each, nothing but the proof was sent.
    [httpx.ConnectError("refused"), httpx.ConnectTimeout("the proof was not answered in time")],
)
def test_a_read_is_sent_again_once_after_the_service_went_away(monkeypatch, tmp_path, failure):
    reader = client.ServiceReader({})
    found = []
    monkeypatch.setattr(service, "ensure", lambda env, **kw: found.append(kw) or service.Service("k", "http://127.0.0.1:1/mcp/", "t", 1, False))
    sent = []

    def send(svc, route, query):
        sent.append(route)
        raise failure

    monkeypatch.setattr(reader, "_send", send)
    status, out = reader.answer("", "/api/overview", {}, "")
    assert status == 502 and "did not answer" in out["error"]
    assert sent == ["overview", "overview"]  # once more, and only once
    assert found == [{"any_settings": True}] * 2


def test_the_command_line_stops_when_the_noted_settings_cannot_be_trusted(monkeypatch, tmp_path, capsys):
    db = str(tmp_path / "a.db")
    monkeypatch.setattr(store, "open_store", lambda path: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(local, "probe", lambda port: None)
    monkeypatch.setattr(known_stores, "remember", lambda *a, **k: None)
    monkeypatch.setattr(known_stores, "settings_of", lambda path: (_ for _ in ()).throw(known_stores.UnusableNote("chmod 600 it")))
    monkeypatch.setattr(web, "make_server", lambda *a, **kw: pytest.fail("the dashboard started"))
    assert dashboard_cli.main(["--db", db, "--port", "0", "--no-browser"]) == 2
    assert "chmod 600 it" in capsys.readouterr().err


def test_the_command_line_reports_a_service_it_cannot_use(monkeypatch, tmp_path, capsys):
    db = str(tmp_path / "a.db")
    monkeypatch.setattr(store, "open_store", lambda path: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(local, "probe", lambda port: None)
    monkeypatch.setattr(client.ServiceReader, "connect", lambda self: (_ for _ in ()).throw(service.ServiceError("no room")))
    monkeypatch.setattr(known_stores, "remember", lambda *a, **k: None)
    monkeypatch.setattr(known_stores, "settings_of", lambda path: {"CPERSONA_DB_PATH": db})
    assert dashboard_cli.main(["--db", db, "--port", "0", "--no-browser"]) == 2
    assert "no room" in capsys.readouterr().err


def test_with_the_service_turned_off_the_dashboard_reads_the_file(monkeypatch, tmp_path):
    monkeypatch.setenv("CPERSONA_LOCAL_SERVICE", "off")
    db = str(tmp_path / "a.db")
    monkeypatch.setattr(store, "open_store", lambda path: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(local, "probe", lambda port: None)
    monkeypatch.setattr(known_stores, "remember", lambda *a, **k: None)
    seen = {}
    monkeypatch.setattr(web, "make_server", lambda path, port, **kw: seen.update(kw) or (_ for _ in ()).throw(OSError("stop here")))
    assert dashboard_cli.main(["--db", db, "--port", "0", "--no-browser"]) == 2
    assert seen["read"] is None and seen["health"] is None


def test_a_service_the_page_starts_later_gets_the_settings_noted_by_then(stores_file, monkeypatch, tmp_path):
    monkeypatch.delenv("CPERSONA_LOCAL_SERVICE", raising=False)
    db = str(tmp_path / "a.db")
    known_stores.remember(db, {"CPERSONA_DB_PATH": db, "EMBEDDING_API_URL": "http://127.0.0.1:18000"})
    reader = client.reader_for(db, {})
    # While the page was open, the store's clients moved to another embedding server
    # and their service noted it; the clients would refuse a service on the old one.
    known_stores.remember(db, {"CPERSONA_DB_PATH": db, "EMBEDDING_API_URL": "http://127.0.0.1:18001"})
    started = []
    monkeypatch.setattr(service, "ensure", lambda env, **kw: started.append(env) or service.Service("k", "http://127.0.0.1:1/mcp/", "t", 1, False))
    reader.connect()
    assert started[-1]["EMBEDDING_API_URL"] == "http://127.0.0.1:18001"
    if fileperms.mode_bits_are_enforced():
        # A list widened meanwhile is reported on the page, not used.
        os.chmod(stores_file, 0o644)
        with pytest.raises(service.ServiceError, match="chmod 600"):
            reader.connect()
        assert len(started) == 1


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
def test_a_list_this_user_does_not_keep_private_stops_the_dashboard_before_it_is_written(stores_file, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("CPERSONA_LOCAL_SERVICE", raising=False)
    db = str(tmp_path / "a.db")
    known_stores.remember(db, {"CPERSONA_DB_PATH": db, "EMBEDDING_API_URL": "http://127.0.0.1:18000"})
    os.chmod(stores_file, 0o644)
    before = stores_file.read_text()
    monkeypatch.setattr(store, "open_store", lambda path: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(local, "probe", lambda port: None)
    monkeypatch.setattr(web, "make_server", lambda *a, **kw: pytest.fail("the dashboard started"))
    assert dashboard_cli.main(["--db", db, "--port", "0", "--no-browser"]) == 2
    assert "chmod 600" in capsys.readouterr().err
    # Left as it was: noting the store again would have replaced it with a private
    # list without its settings, and the dashboard would have read the file instead.
    assert stores_file.read_text() == before
    assert os.stat(stores_file).st_mode & 0o777 == 0o644


# ---- Real services

@pytest.fixture
def isolated(tmp_path, monkeypatch, stores_file):
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path / "svc"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(service.SETTING_PREFIXES)} | {
        "CPERSONA_SERVICE_DIR": str(tmp_path / "svc"),
        "CPERSONA_DB_PATH": str(tmp_path / "a.db"),
        "CPERSONA_DASHBOARD_STORES_PATH": str(stores_file),
        "EMBEDDING_MODE": "none",
        "CPERSONA_UPDATE_CHECK": "false",
        # A store setting a terminal would not have.
        "CPERSONA_MAX_MEMORIES": "777",
    }
    yield env
    service.stop()


def test_the_dashboard_starts_the_service_as_the_stores_clients_did_and_reads_through_it(isolated, monkeypatch):
    db = isolated["CPERSONA_DB_PATH"]
    terminal = {k: v for k, v in isolated.items() if k != "CPERSONA_MAX_MEMORIES"}
    # Opened before any client has used the store, the dashboard starts no service.
    assert client.reader_for(db, terminal) is None
    assert service.known_services() == []

    first = service.ensure(isolated)  # a client's relay
    assert known_stores.settings_of(db)["CPERSONA_MAX_MEMORIES"] == "777"
    service.stop(first.key)

    assert service._ended(first.key, service.END_WAIT_SECS)
    # A terminal with none of the store's settings opens the dashboard.
    reader = client.reader_for(db, terminal)
    started = reader.connect()
    assert started.started and started.pid != first.pid
    # The client that comes next is not refused: the service has its settings.
    joined = service.ensure(isolated)
    assert (joined.pid, joined.started) == (started.pid, False)
    # A dashboard whose noted settings differ from the running service's (a client
    # changed them since) reads from it rather than being refused: a read does not
    # depend on them.
    stranger = client.ServiceReader(client.environ_for(db, {"CPERSONA_DB_PATH": db, "CPERSONA_MAX_MEMORIES": "5"}, terminal)).connect()
    assert (stranger.pid, stranger.started) == (started.pid, False)

    name = os.path.basename(db)
    status, out = reader.answer(db, "/api/overview", {}, name)
    assert status == 200
    assert out == json.loads(json.dumps(web.answer(db, "/api/overview", {}, name)[1]))
    assert "status" in reader.health()

    # The service stops (once idle, say) while the page is open: the next read
    # finds no service and starts it again.
    service.stop(started.key)
    assert service._ended(started.key, service.END_WAIT_SECS)
    status, _ = reader.answer(db, "/api/memories", {}, name)
    assert status == 200
    assert reader._service.pid not in (first.pid, started.pid)
