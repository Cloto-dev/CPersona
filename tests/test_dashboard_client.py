"""The command line's dashboard and the local service (dashboard/client.py).

What has to hold: the page is served by the store's service and reads through it,
not the file; when no service runs, the dashboard starts one configured as the
store's clients configured theirs, so a client that comes after it is not
refused; and with no settings noted, or the service turned off, the dashboard
serves the file itself. One test starts real services in subprocesses; the rest
drive the pieces.
"""

import json
import os
import socket
from urllib.parse import urlsplit

import httpx
import pytest

from cpersona import checks, known_stores, service
from cpersona._vendored_mcp_common import fileperms
from cpersona.dashboard import __main__ as dashboard_cli
from cpersona.dashboard import client, store, web
from tests.conftest import page_proof


def _has_v6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return False
    return True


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
    assert str(stores_file) in {p.path for p in checks.owned_paths()}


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
    seen = {}
    monkeypatch.setattr(web, "make_server", lambda path, *a, **kw: seen.update(kw, path=path) or (_ for _ in ()).throw(OSError("stop here")))
    assert dashboard_cli.main(["--db", db, "--no-browser"]) == 2
    # It serves the page itself and reads the file: no reader is handed to it.
    assert seen == {"path": db}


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


def test_the_command_line_stops_when_the_noted_settings_cannot_be_trusted(monkeypatch, tmp_path, capsys):
    db = str(tmp_path / "a.db")
    monkeypatch.setattr(store, "open_store", lambda path: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(known_stores, "remember", lambda *a, **k: None)
    monkeypatch.setattr(known_stores, "settings_of", lambda path: (_ for _ in ()).throw(known_stores.UnusableNote("chmod 600 it")))
    monkeypatch.setattr(web, "make_server", lambda *a, **kw: pytest.fail("the dashboard started"))
    assert dashboard_cli.main(["--db", db, "--no-browser"]) == 2
    assert "chmod 600 it" in capsys.readouterr().err


def test_the_command_line_reports_a_service_it_cannot_use(monkeypatch, tmp_path, capsys):
    db = str(tmp_path / "a.db")
    monkeypatch.setattr(store, "open_store", lambda path: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(client.ServiceReader, "connect", lambda self: (_ for _ in ()).throw(service.ServiceError("no room")))
    monkeypatch.setattr(known_stores, "remember", lambda *a, **k: None)
    monkeypatch.setattr(known_stores, "settings_of", lambda path: {"CPERSONA_DB_PATH": db})
    assert dashboard_cli.main(["--db", db, "--no-browser"]) == 2
    assert "no room" in capsys.readouterr().err


def test_with_the_service_turned_off_the_dashboard_reads_the_file(monkeypatch, tmp_path):
    monkeypatch.setenv("CPERSONA_LOCAL_SERVICE", "off")
    db = str(tmp_path / "a.db")
    monkeypatch.setattr(store, "open_store", lambda path: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(known_stores, "remember", lambda *a, **k: None)
    seen = {}
    monkeypatch.setattr(web, "make_server", lambda path, *a, **kw: seen.update(kw, path=path) or (_ for _ in ()).throw(OSError("stop here")))
    assert dashboard_cli.main(["--db", db, "--no-browser"]) == 2
    # It serves the page itself and reads the file: no reader is handed to it.
    assert seen == {"path": db}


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
    monkeypatch.setattr(web, "make_server", lambda *a, **kw: pytest.fail("the dashboard started"))
    assert dashboard_cli.main(["--db", db, "--no-browser"]) == 2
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

    # The service serves the dashboard: a link it gives on a proven connection
    # opens a session at the page's own host name, and the page reads the store.
    url = dashboard_cli._link(started)
    parts = urlsplit(url)
    code = parts.fragment.removeprefix("c=")
    with httpx.Client(base_url=f"http://127.0.0.1:{parts.port}", headers={"Host": parts.netloc}, trust_env=False, timeout=60) as http:
        opened = http.post("/dashboard/api/session", headers={"X-Dashboard-Code": code})
        assert opened.status_code == 200 and "set-cookie" not in opened.headers
        auth = {"Authorization": f"Bearer {opened.json()['token']}"}
        overview = http.get("/dashboard/api/overview", headers=auth)
        assert overview.status_code == 200 and "counts" in overview.json()
        assert "status" in http.get("/dashboard/api/health", headers=auth).json()
        # The page proves the service before each request with a key it was given.
        given = http.get("/dashboard/api/key", headers=auth).json()
        proof = http.get("/dashboard/api/proof", params={"k": given["kid"], "n": "a-nonce"}).json()["proof"]
        assert proof == page_proof(given["key"], "a-nonce")
        # At the loopback address the page is not served, nor its data.
        assert http.get("/dashboard/api/overview", headers={**auth, "Host": f"127.0.0.1:{parts.port}"}).status_code == 421
        # A browser looks the page's name up on ::1 first: the service holds its port
        # there too, so no other program is sent the sign-in or the session.
        if _has_v6_loopback():
            v6 = httpx.Client(base_url=f"http://[::1]:{parts.port}", headers={"Host": parts.netloc}, trust_env=False, timeout=60)
            with v6:
                assert v6.get("/dashboard/api/overview", headers=auth).status_code == 200
