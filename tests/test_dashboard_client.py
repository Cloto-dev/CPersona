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
def test_settings_are_read_only_from_this_users_private_file(stores_file, tmp_path):
    db = str(tmp_path / "a.db")
    known_stores.remember(db, {"EMBEDDING_API_URL": "http://127.0.0.1:18000"})
    assert known_stores.settings_of(db) is not None
    # Anyone who could write the list could choose where the service sends what it embeds.
    os.chmod(stores_file, 0o644)
    assert known_stores.settings_of(db) is None
    os.chmod(stores_file, 0o600)
    planted = tmp_path / "planted.json"
    planted.write_text(stores_file.read_text())
    os.chmod(planted, 0o600)
    os.remove(stores_file)
    os.symlink(planted, stores_file)
    assert known_stores.settings_of(db) is None


def test_the_service_is_found_with_the_noted_settings_in_place_of_its_own(stores_file, tmp_path):
    db = str(tmp_path / "a.db")
    known_stores.remember(db, {"CPERSONA_DB_PATH": db, "EMBEDDING_API_URL": "http://noted"})
    terminal = {"PATH": "/bin", "CPERSONA_SERVICE_DIR": "/svc", "EMBEDDING_MODE": "none", "EMBEDDING_API_URL": "http://mine"}
    env = client.environ_for(db, terminal)
    assert env["EMBEDDING_API_URL"] == "http://noted"
    assert "EMBEDDING_MODE" not in env  # a store setting the noted service did not have
    assert env["PATH"] == "/bin" and env["CPERSONA_SERVICE_DIR"] == "/svc"  # not settings of the store
    assert env["CPERSONA_DB_PATH"] == db
    # With none noted, the dashboard's own settings are what it has.
    other = str(tmp_path / "b.db")
    assert client.environ_for(other, terminal)["EMBEDDING_API_URL"] == "http://mine"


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


def test_a_read_is_sent_again_once_after_the_service_went_away(monkeypatch, tmp_path):
    reader = client.ServiceReader(str(tmp_path / "a.db"), {})
    found = []
    monkeypatch.setattr(service, "ensure", lambda env, **kw: found.append(kw) or service.Service("k", "http://127.0.0.1:1/mcp/", "t", 1, False))
    sent = []

    def send(svc, route, query):
        sent.append(route)
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(reader, "_send", send)
    status, out = reader.answer("", "/api/overview", {}, "")
    assert status == 502 and "did not answer" in out["error"]
    assert sent == ["overview", "overview"]  # once more, and only once
    assert found == [{"any_settings": True}] * 2


def test_the_command_line_reports_a_service_it_cannot_use(monkeypatch, tmp_path, capsys):
    db = str(tmp_path / "a.db")
    monkeypatch.setattr(store, "open_store", lambda path: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(local, "probe", lambda port: None)
    monkeypatch.setattr(client.ServiceReader, "connect", lambda self: (_ for _ in ()).throw(service.ServiceError("no room")))
    monkeypatch.setattr(known_stores, "remember", lambda *a, **k: None)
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
    first = service.ensure(isolated)  # a client's relay
    assert known_stores.settings_of(db)["CPERSONA_MAX_MEMORIES"] == "777"
    service.stop(first.key)

    # A terminal with none of the store's settings opens the dashboard.
    terminal = {k: v for k, v in isolated.items() if k != "CPERSONA_MAX_MEMORIES"}
    reader = client.ServiceReader(db, terminal)
    started = reader.connect()
    assert started.started and started.pid != first.pid
    # The client that comes next is not refused: the service has its settings.
    joined = service.ensure(isolated)
    assert (joined.pid, joined.started) == (started.pid, False)
    # A dashboard with other settings and none noted reads from the running service
    # rather than being refused: a read does not depend on them.
    with monkeypatch.context() as m:
        m.setattr(known_stores, "settings_of", lambda path: None)
        stranger = client.ServiceReader(db, terminal).connect()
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
