"""Regression tests for the dashboard's sign-in secrets (2.6.18a2).

The dashboard promises that another user of the same machine can reach its port
but not the data. One way round that is pinned here (bug-914, a proof relayed by
a program on the fixed dashboard port, went with that dashboard in 2.7.0a2: the
command line now proves the store's service on each connection, see
tests/test_service_proof.py):

  bug-918  The browser was started with the secret-bearing address as an argument
           (on Linux, xdg-open and the browser itself), and other accounts can read
           a process's arguments: the bearer token of open_dashboard, the one-time
           code of the command line.
"""

import os
import sqlite3
import stat
import sys
import time
import webbrowser
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest
import pytest_asyncio

from cpersona import config, database
from cpersona.dashboard import remote, web
from cpersona.dashboard.__main__ import main as dashboard_main

SECRET = "TOP SECRET u12 note"


@pytest_asyncio.fixture(autouse=True)
async def _schema():
    await database.get_db()


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(tmp_path / "stores.json"))
    monkeypatch.delenv("CPERSONA_DB_PATH", raising=False)
    remote.clear()
    yield
    remote.clear()


def _db(tmp_path):
    path = tmp_path / "owner.db"
    src = sqlite3.connect(database.DB_PATH)
    dst = sqlite3.connect(path)
    src.backup(dst)
    src.close()
    dst.execute(
        "INSERT INTO memories (agent_id, project_id, channel, content, timestamp) VALUES (?,?,?,?,?)",
        ("owner", "", "", SECRET, "2026-07-01T00:00:00+00:00"),
    )
    dst.commit()
    dst.close()
    return str(path)


def _linux_browser(monkeypatch):
    """webbrowser as CPython registers it first on Linux when xdg-open is installed,
    with the process it starts recorded instead of started."""
    spawned = []

    class FakePopen:
        def __init__(self, cmdline, **kw):
            spawned.append(list(cmdline))

        def poll(self):
            return None

    monkeypatch.setattr(webbrowser, "_tryorder", ["xdg-open"])
    monkeypatch.setattr(webbrowser, "_browsers", {"xdg-open": [None, webbrowser.BackgroundBrowser("xdg-open")]})
    monkeypatch.setattr(webbrowser, "_os_preferred_browser", None)
    monkeypatch.setattr(webbrowser.subprocess, "Popen", FakePopen)
    return spawned


def _forwards_to(spawned, address, secret):
    """The browser was given an owner-only local page that sends it on to
    ``address``; the secret is in no argument."""
    assert spawned, "no browser was started"
    assert not any(secret in arg for cmd in spawned for arg in cmd), "the secret is on a child's command line"
    target = spawned[-1][-1]
    assert target.startswith("file://"), target
    page = unquote(urlparse(target).path)
    assert stat.S_IMODE(os.stat(page).st_mode) == 0o600
    text = open(page, encoding="utf-8").read()
    assert f'http-equiv="refresh" content="0;url={address}"' in text
    return page


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX")
@pytest.mark.asyncio
async def test_bug_918_open_dashboard_keeps_the_token_off_the_command_line(monkeypatch):
    from cpersona import server
    from cpersona.dashboard import embedded

    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(web, "FORWARD_SECONDS", 0.2, raising=False)
    spawned = _linux_browser(monkeypatch)
    try:
        out = await server.do_open_dashboard(open_browser=True)
        assert out["ok"] and out["opened"] is True
        page = _forwards_to(spawned, out["url"], out["url"].split("#t=")[1])
        # The page goes once the browser has had time to read it.
        deadline = time.monotonic() + 5
        while os.path.exists(page) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not os.path.exists(page)
    finally:
        embedded.stop_all()


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX")
def test_bug_918_the_command_line_keeps_the_sign_in_code_off_the_command_line(tmp_path, monkeypatch, capsys):
    from cpersona import service
    from cpersona._vendored_mcp_common import service_proof
    from cpersona.dashboard import client

    db = _db(tmp_path)
    link = f"http://{'d4' * 16}.localhost:48711/dashboard/#c=" + "S" * 32
    monkeypatch.setattr(client, "reader_for", lambda path: client.ServiceReader({}))
    monkeypatch.setattr(
        client.ServiceReader, "connect", lambda self: service.Service("k", "http://127.0.0.1:48711/mcp/", "t", 1, False)
    )

    class _Answer:
        status_code = 200

        def json(self):
            return {"url": link}

    monkeypatch.setattr(service_proof, "request", lambda *a, **kw: _Answer())
    spawned = _linux_browser(monkeypatch)
    # Run from a terminal: without one the code is not printed (bug-1016).
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert dashboard_main(["--db", db]) == 0
    address = capsys.readouterr().out.split("(read-only): ", 1)[1].split()[0]
    assert address == link
    _forwards_to(spawned, address, address.split("#c=")[1])


def test_bug_918_a_page_that_cannot_be_written_leaves_the_secret_out(monkeypatch):
    def refuse(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(web.tempfile, "mkstemp", refuse)
    assert web.browser_address("http://127.0.0.1:48700/#c=one-time") == "http://127.0.0.1:48700/"


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX")
def test_bug_918_a_forwarding_page_an_exited_command_left_is_removed_by_the_next(tmp_path, monkeypatch):
    # The command exits once the browser is open, before it could remove its own
    # page: the next one removes this user's pages older than FORWARD_SECONDS.
    monkeypatch.setattr(web.tempfile, "tempdir", str(tmp_path))
    old = tmp_path / "cpersona-dashboard-old.html"
    recent = tmp_path / "cpersona-dashboard-recent.html"
    other = tmp_path / "another-program.html"
    for path in (old, recent, other):
        path.write_text("x")
    pointer = tmp_path / "cpersona-dashboard-pointer.html"
    pointer.symlink_to(other)
    past = time.time() - web.FORWARD_SECONDS - 5
    for path in (old, other):
        os.utime(path, (past, past))
    os.utime(pointer, (past, past), follow_symlinks=False)
    address = web.browser_address(f"http://{'e5' * 16}.localhost:48712/dashboard/#c=" + "F" * 32)
    assert not old.exists()
    assert recent.exists() and other.exists() and pointer.is_symlink()
    made = Path(unquote(urlparse(address).path))
    assert made.parent == tmp_path and made.exists()
