"""An install that another program manages: what the file in its environment changes.

A desktop app that keeps CPersona in an environment of its own writes
``cpersona-managed-by`` at the root of that environment. The check for a new release
is then off unless ``CPERSONA_UPDATE_CHECK`` asks for it, and no surface offers an
install command, whatever the setting.

Which environment it is and what the settings are is read once, when the process
starts, so the behaviour is asserted in processes of their own, each with a prefix that
does or does not hold the file. Each one is offered a newer release twice, by the index
(a stub transport) and by a fresh cache file, so a check that runs is seen.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from cpersona import acl, config, embedding_model, server, update_check

ROOT = pathlib.Path(__file__).resolve().parent.parent
MARKER = "cpersona-managed-by"
RUNNING, NEWER = "2.5.10", "2.5.11"

_CHILD = """
import asyncio, json, os, sys
sys.prefix = sys.argv[1]
import httpx
from cpersona import config, maintenance_handlers, service, update_check

update_check.__version__ = sys.argv[2]
fetched, cache_reads, started = [], [], []

def index(request):
    fetched.append(str(request.url))
    return httpx.Response(200, json={"versions": [sys.argv[2], sys.argv[3]], "files": []})

async def start(*argv, **kwargs):
    started.append(argv)
    raise AssertionError("a process was started")

read_cache = update_check._read_cache
update_check._transport = httpx.MockTransport(index)
update_check._read_cache = lambda running: cache_reads.append(running) or read_cache(running)
asyncio.create_subprocess_exec = start

async def main():
    startup = await update_check.run_startup_check()
    refreshed = await maintenance_handlers.do_check_update(refresh=True)
    applied = await maintenance_handlers.do_check_update(apply=True)
    settings = service.store_settings()
    print(json.dumps({
        "startup": startup, "refreshed": refreshed, "applied": applied,
        "notice": update_check.notice("s1", True), "issues": update_check.health_issues(True),
        "fetched": fetched, "cache_reads": cache_reads, "started": started,
        "settings": settings, "digest": service.settings_digest(settings, "salt"),
    }))

asyncio.run(main())
"""


def _surfaces(tmp_path, *, managed_by: str | None, setting: str | None) -> dict:
    """What every surface answers in a process started in this environment."""
    prefix = tmp_path / "environment"
    prefix.mkdir(exist_ok=True)
    marker = prefix / MARKER
    marker.unlink(missing_ok=True)
    if managed_by is not None:
        marker.write_text(managed_by, encoding="utf-8")
    store = tmp_path / "store"
    store.mkdir(exist_ok=True)
    verdict = {"state": "newer", "running": RUNNING, "kind": "newer", "available": NEWER, "reason": None}
    (store / update_check.CACHE_FILENAME).write_text(
        json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(), "running": RUNNING, "verdict": verdict})
    )
    env = {k: v for k, v in os.environ.items() if k != "CPERSONA_UPDATE_CHECK"}
    env |= {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PYTHONPATH": str(ROOT)}
    env["CPERSONA_DB_PATH"] = str(store / "memory.sqlite3")
    if setting is not None:
        env["CPERSONA_UPDATE_CHECK"] = setting
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, str(prefix), RUNNING, NEWER],
        env=env, cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("setting", [None, ""])
def test_a_managed_install_is_off_as_the_setting_turns_it_off(tmp_path, setting):
    managed = _surfaces(tmp_path, managed_by="Acme Notes\n", setting=setting)
    assert (managed["fetched"], managed["cache_reads"], managed["started"]) == ([], [], [])
    assert managed["notice"] is None and managed["issues"] == []
    assert managed["startup"]["state"] == "disabled"
    assert managed["refreshed"]["state"] == "disabled" and managed["refreshed"]["enabled"] is False

    off = _surfaces(tmp_path, managed_by=None, setting="false")
    # Why it is off, and how it is updated, are the only differences.
    assert managed["applied"].pop("apply_result") == {
        "applied": False,
        "reason": "update checking is disabled (this install is managed by Acme Notes), "
        "so there is no verdict to act on",
    }
    assert off["applied"].pop("apply_result") == {
        "applied": False,
        "reason": "update checking is disabled (CPERSONA_UPDATE_CHECK=false), so there is no verdict to act on",
    }
    for answers in (managed, off):
        for answer in ("refreshed", "applied"):
            method = answers[answer].pop("install")["method"]
            assert (method == "managed") is (answers is managed)
        for name in ("settings", "digest"):
            del answers[name]
    assert managed == off


def test_the_file_turns_nothing_off_where_it_is_not(tmp_path):
    plain = _surfaces(tmp_path, managed_by=None, setting=None)
    assert plain["startup"]["state"] == "newer" and plain["cache_reads"] == [RUNNING]
    assert len(plain["fetched"]) == 1, "refresh=true asks the index"
    assert plain["notice"]["install"]["method"] != "managed" and plain["notice"]["install"]["command"]
    assert "Updating is never automatic: " in plain["notice"]["message"]
    assert "CPERSONA_UPDATE_CHECK=apply" in plain["applied"]["apply_result"]["reason"]


@pytest.mark.parametrize("setting", ["true", "apply"])
def test_a_check_that_is_asked_for_runs_and_offers_no_command(tmp_path, setting):
    asked = _surfaces(tmp_path, managed_by="Acme Notes\n", setting=setting)
    assert asked["cache_reads"] == [RUNNING] and len(asked["fetched"]) == 1
    assert asked["refreshed"]["state"] == "newer" and asked["refreshed"]["available"] == NEWER
    note = asked["refreshed"]["install"]["note"]
    assert note.startswith("update CPersona through Acme Notes, which manages this install")
    assert asked["refreshed"]["install"] == {
        "method": "managed", "command": "", "note": note, "restart_required": True,
    }
    assert asked["notice"]["install"] == {"method": "managed", "command": "", "restart_required": True}
    [issue] = asked["issues"]
    assert issue["install_method"] == "managed" and issue["hint"].startswith(note)
    for message in (asked["notice"]["message"], asked["refreshed"]["message"], issue["detail"]):
        assert f"To update: {note}." in message and "never automatic" not in message
    # Nothing starts, also under the value that lets apply=true install elsewhere.
    assert asked["started"] == []
    assert asked["applied"]["apply_result"] == {
        "applied": False, "reason": note, "install": asked["refreshed"]["install"],
    }


def test_a_managed_install_whose_setting_is_off_names_the_setting(tmp_path):
    off = _surfaces(tmp_path, managed_by="Acme Notes\n", setting="false")
    assert off["fetched"] == [] and off["refreshed"]["state"] == "disabled"
    assert off["applied"]["apply_result"]["reason"].startswith(
        "update checking is disabled (CPERSONA_UPDATE_CHECK=false)"
    )
    assert off["applied"]["install"]["method"] == "managed" and off["applied"]["install"]["command"] == ""


def test_the_file_is_no_setting_of_the_store(tmp_path):
    """Clients of one store whose settings differ are refused, so an app that manages
    its own install must not differ from the person's other clients by doing so."""
    managed = _surfaces(tmp_path, managed_by="Acme Notes\n", setting=None)
    plain = _surfaces(tmp_path, managed_by=None, setting=None)
    assert "CPERSONA_DB_PATH" in plain["settings"]
    assert managed["settings"] == plain["settings"] and managed["digest"] == plain["digest"]


def test_there_is_nothing_to_run_in_a_managed_install(monkeypatch):
    # An install apply() cannot update has no steps, whatever release is on offer.
    monkeypatch.setattr(config, "MANAGED_BY", "Acme Notes")
    install = update_check.detect_install(NEWER)
    assert (install["method"], install["command"], install["argv_steps"]) == ("managed", "", [])
    assert install["restart_required"] is True


def test_the_file_is_heeded_in_an_environment_uvx_would_have_built(monkeypatch):
    # A program may keep CPersona in an environment of uv's cache: the relaunch uvx
    # would be offered there is not that program's way to update it.
    monkeypatch.setattr(update_check.sys, "prefix", "/home/u/.cache/uv/archive-v0/abcdef")
    monkeypatch.setattr(config, "MANAGED_BY", "")
    assert update_check.detect_install(NEWER)["method"] == "uvx"
    monkeypatch.setattr(config, "MANAGED_BY", "Acme Notes")
    install = update_check.detect_install(NEWER)
    assert (install["method"], install["command"]) == ("managed", "")
    assert "through Acme Notes" in install["note"] and "uvx" not in install["note"]


def test_a_caller_of_one_agent_is_told_which_program_updates_it(monkeypatch):
    """What is kept from such a caller is a command with the host's paths, and a
    managed install has none: its note names the program to every caller."""
    verdict = {"state": "newer", "running": RUNNING, "kind": "newer", "available": NEWER, "reason": None}
    monkeypatch.setattr(config, "MANAGED_BY", "Acme Notes")
    monkeypatch.setattr(config, "UPDATE_CHECK_ENABLED", True)
    monkeypatch.setattr(update_check, "_verdict", verdict)
    monkeypatch.setattr(update_check, "_told_sessions", {})
    acl.activate(acl.AclConfig(grants_by_client={"one": {"a": acl.PERM_READ}}, token_entries=(("token", "one"),)))
    token = acl.set_principal(acl.Principal("one"))
    try:
        assert not acl.caller_holds_every_agent(acl.PERM_READ)
        message = update_check.notice("s1", True)["message"]
        [issue] = update_check.health_issues(False)
    finally:
        acl.reset_principal(token)
        acl.activate(None)
    for said in (message, issue["detail"], issue["hint"]):
        assert "update CPersona through Acme Notes" in said and "host" not in said


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("left_to_manager", "said"),
    [
        (True, "update check: update checking is disabled (this install is managed by Acme Notes)"),
        (False, "update check: disabled by CPERSONA_UPDATE_CHECK"),
    ],
)
async def test_the_log_says_what_turned_the_check_off(monkeypatch, caplog, left_to_manager, said):
    monkeypatch.setattr(config, "MANAGED_BY", "Acme Notes")
    monkeypatch.setattr(config, "UPDATE_CHECK_ENABLED", False)
    monkeypatch.setattr(config, "UPDATE_CHECK_LEFT_TO_MANAGER", left_to_manager)
    with caplog.at_level("DEBUG", logger=update_check.logger.name):
        await update_check.run_startup_check()
    assert [r.getMessage() for r in caplog.records if r.name == update_check.logger.name] == [said]


UNNAMED = "the program that installed it"


@pytest.mark.parametrize(
    ("held", "name"),
    [
        (b"Acme Notes", "Acme Notes"),
        (b"Acme Notes\nwritten by its installer\n", "Acme Notes"),
        (b"\xef\xbb\xbf  Acme \t Notes  \r\nmore", "Acme Notes"),
        ("メモ帳\n".encode(), "メモ帳"),
        (b"A\x1b[31mcme\x00\x07 \xe2\x80\xaeNotes\n", "A[31mcme Notes"),
        (b"Acme\rNotes", "Acme"),
        ("Acme\u2028Notes".encode(), "Acme"),
        (b"Acme\n\xff\xfe", "Acme"),
        (b"X", "X"),
        (b"x" * 80 + b"\n", "x" * 80),
        (b"x" * 81 + b"\n", UNNAMED),
        (b"x" * 5000, UNNAMED),
        (b"", UNNAMED),
        (b"\nAcme Notes\n", UNNAMED),
        (b" \t\r\n", UNNAMED),
        (b"\x00\x1b\n", UNNAMED),
        (b"caf\xe9\n", UNNAMED),
        ("Acme\n".encode("utf-16"), UNNAMED),
    ],
)
def test_the_first_line_is_the_name_and_an_odd_one_is_still_managed(tmp_path, held, name):
    marker = tmp_path / MARKER
    marker.write_bytes(held)
    assert config._read_managed_by(str(marker)) == name


def test_a_file_that_is_not_there_is_no_statement(tmp_path):
    assert config._read_managed_by(str(tmp_path / MARKER)) == ""
    assert config._read_managed_by(str(tmp_path / "gone" / MARKER)) == ""


def test_what_is_there_and_cannot_be_read_is_still_managed(tmp_path, monkeypatch):
    directory = tmp_path / "directory"
    directory.mkdir()
    assert config._read_managed_by(str(directory)) == UNNAMED
    marker = tmp_path / MARKER
    marker.write_text("Acme Notes\n")

    def refused(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("builtins.open", refused)
    found = config._read_managed_by(str(marker))
    monkeypatch.undo()
    assert found == UNNAMED


@pytest.mark.skipif(os.name == "nt", reason="links and named pipes need a POSIX filesystem")
def test_a_dangling_link_and_a_named_pipe_are_managed_and_nothing_waits(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "gone")
    assert config._read_managed_by(str(link)) == UNNAMED
    # Opening a pipe nobody writes to does not return: a process of its own, with a limit.
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    done = subprocess.run(
        [sys.executable, "-c", "import sys; from cpersona import config; print(config._read_managed_by(sys.argv[1]))",
         str(pipe)],
        env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, timeout=20, check=True,
    )
    assert done.stdout.strip() == UNNAMED


def test_only_the_start_of_an_endless_file_is_read(tmp_path, monkeypatch):
    marker = tmp_path / MARKER
    marker.write_bytes(b"Acme\n" + b"x" * 100_000)
    asked = []
    real_open = open

    def watched(*args, **kwargs):
        handle = real_open(*args, **{**kwargs, "buffering": 0})

        class Watched:
            __enter__ = lambda self: self  # noqa: E731
            __exit__ = lambda self, *exc: handle.close()  # noqa: E731

            def read(self, size=-1):
                asked.append(size)
                return handle.read(size)

        return Watched()

    monkeypatch.setattr("builtins.open", watched)
    found = config._read_managed_by(str(marker))
    monkeypatch.undo()
    assert found == "Acme"
    assert len(asked) == 1 and 0 < asked[0] <= 4096


@pytest.mark.parametrize(
    ("missing", "said_first"),
    [
        ("cembedding", "the cembedding package is not installed beside cpersona. "),
        ("cembedding.service", "the installed cembedding package has no local service, which a newer version has. "),
    ],
)
def test_a_missing_package_is_not_to_be_installed_by_hand_there(monkeypatch, missing, said_first):
    monkeypatch.setattr(embedding_model.importlib.util, "find_spec", lambda name: None if name == missing else object())
    monkeypatch.setattr(config, "MANAGED_BY", "Acme Notes")
    said = embedding_model.package_missing()
    monkeypatch.undo()
    assert said.startswith(said_first)
    assert "managed by Acme Notes" in said
    assert "pip install" not in said and "uvx" not in said


def test_the_file_is_documented_under_the_name_that_is_read():
    assert config.MANAGED_BY_FILE == MARKER
    for page in ("configuration.md", "tools.md"):
        assert f"`{MARKER}`" in (ROOT / "docs" / page).read_text(encoding="utf-8"), page
    described = {t.name: t for t in server.registry._tools}["check_update"].description
    assert "checkout / managed / unknown)" in described and "Managed installs default to that." in described
