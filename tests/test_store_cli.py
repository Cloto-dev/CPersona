"""``cpersona init`` and ``cpersona backup`` (cpersona/store_cli.py).

Most tests call the commands in this process, on small stores made with sqlite3 or
with a stand-in for the service; the last ones run them against a real local service.
"""

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from cpersona import entry, in_process, known_stores, server, service, store_cli, tool_cli
from cpersona._vendored_mcp_common import fileperms

COMMANDS = {"init": store_cli.init, "backup": store_cli.backup}


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home folder of its own, with the list of stores and the services in it."""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(home / ".cpersona" / "services"))
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(home / ".cpersona" / "stores.json"))
    for name in ("CPERSONA_DB_PATH", "CPERSONA_AGENT_ID", "CLAUDE_PLUGIN_OPTION_AGENT_ID"):
        monkeypatch.delenv(name, raising=False)
    yield home
    service.stop()


@pytest.fixture(autouse=True)
def _made_by_a_service(monkeypatch):
    """This process read its settings long before the store's, so what makes a store here is
    its service. tests/test_in_process.py runs the command as a user does."""
    monkeypatch.setattr(in_process, "uses_model", lambda environ: True)


@pytest.fixture
def no_service(monkeypatch):
    """Fails the test when a service is looked for."""
    monkeypatch.setattr(service, "ensure", lambda *a, **k: pytest.fail("a service was looked for"))


def _make(path: Path, texts=(), *, wal=True) -> Path:
    """A store with the tables the commands read, as a closed one is: a single file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        if wal:
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE schema_version (version INTEGER)")
        conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT)")
        conn.executemany("INSERT INTO memories (content) VALUES (?)", [(text,) for text in texts])
        conn.commit()
    return path


def _texts(path) -> list[str]:
    with contextlib.closing(sqlite3.connect(f"{Path(path).as_uri()}?immutable=1", uri=True)) as conn:
        return [text for (text,) in conn.execute("SELECT content FROM memories ORDER BY id")]


def _note(*paths) -> None:
    for path in paths:
        known_stores.remember(str(path), {"EMBEDDING_MODE": "none"})


def _everything(folder: Path) -> dict:
    """Every name below ``folder``, with the bytes and the time of each file. The
    contents of a -shm are left out: a reader of an open store marks its place there."""
    found = {}
    for path in sorted(folder.rglob("*")):
        name = str(path.relative_to(folder))
        if path.is_symlink():
            found[name] = os.readlink(path)
        elif path.is_file() and not name.endswith("-shm"):
            found[name] = (path.read_bytes(), path.stat().st_mtime_ns)
        else:
            found[name] = None
    return found


def _names(folder: Path) -> list[str]:
    return sorted(os.listdir(folder))


def test_the_new_commands_are_commands_and_no_tool_has_their_names():
    tools = {tool.name for tool in server.registry._tools}
    assert len(tools) >= 30 and set(COMMANDS) <= set(entry.SUBCOMMANDS)
    assert not tools & set(COMMANDS)


@pytest.mark.parametrize("word", sorted(COMMANDS))
def test_each_word_runs_its_command_with_the_words_after_it(monkeypatch, word):
    monkeypatch.setattr(store_cli, word, lambda argv: (word, argv))
    assert entry.SUBCOMMANDS[word](["a", "--b"]) == (word, ["a", "--b"])


# --- cpersona init: nothing without consent -----------------------------------------


def test_without_yes_nothing_at_all_is_made_and_the_text_says_what_would_be(home, tmp_path, capsys, no_service):
    before = _everything(tmp_path)
    assert store_cli.init([]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "cpersona init: nothing was created yet. This would create a new, empty memory store:\n"
        f"  {home / '.cpersona' / 'memory.db'}\n"
        f"and its folder, {home / '.cpersona'}, which does not exist yet.\n"
        "To create it, run this again with --yes.\n"
        "If you are an AI assistant: ask the user whether to create a new memory, and run it again with --yes only "
        "after they agree.\n"
    )
    assert _everything(tmp_path) == before == {"home": None}


def test_without_yes_the_stores_already_there_are_listed_and_left_as_they_are(home, tmp_path, capsys, no_service):
    closed = _make(tmp_path / "s" / "closed.db", ["one"])
    in_use = _make(tmp_path / "s" / "in use #1.db", ["one", "two"])
    holds_none = _make(tmp_path / "s" / "holds none.db")
    unreadable = tmp_path / "s" / "unreadable.db"
    unreadable.write_bytes(b"SQLite format 3\0" + b"\xff" * 5000)
    # Left by a service that was killed, its -shm lost: to be read it needs a new one.
    killed = _make(tmp_path / "s" / "killed.db", ["one"])
    killed.with_name("killed.db-wal").write_bytes(b"\0" * 40)
    empty, gone = tmp_path / "s" / "empty.db", _make(tmp_path / "s" / "gone.db")
    empty.touch()
    rows = [closed, in_use, holds_none, unreadable, killed, empty, gone]
    listing = home / ".cpersona" / "stores.json"
    listing.parent.mkdir()
    listing.write_text(json.dumps({"stores": [{"path": str(p), "last_used": f"2026-01-0{9 - n}"} for n, p in enumerate(rows)]}))
    gone.unlink()
    with contextlib.closing(sqlite3.connect(in_use)) as conn:
        conn.execute("INSERT INTO memories (content) VALUES ('three')")
        conn.commit()  # in the -wal only
        before = _everything(tmp_path)
        assert os.path.join("s", "in use #1.db-wal") in before
        assert store_cli.init([str(tmp_path / "s" / "new.db")]) == 2
        after = _everything(tmp_path)
    assert after == before
    lines = capsys.readouterr().err.splitlines()
    assert lines[1:-2] == [
        f"  {tmp_path / 's' / 'new.db'}",
        "Stores already on this computer:",
        f"  {closed} (1 memory)",
        f"  {in_use} (3 memories)",
        f"  {holds_none} (0 memories)",
        f"  {unreadable}",
        f"  {killed}",
        "To use one of them instead, set CPERSONA_DB_PATH to its path. Once there is one more store, every command "
        "needs CPERSONA_DB_PATH to say which one it means.",
    ]


def test_the_place_is_the_argument_else_the_setting_else_the_default(home, tmp_path, monkeypatch, capsys, no_service):
    monkeypatch.chdir(tmp_path)
    environ = {"CPERSONA_DB_PATH": str(tmp_path / "set.db")}
    here = Path(os.getcwd())
    for argv, env, place in (
        ([str(tmp_path / "given.db")], environ, tmp_path / "given.db"),
        (["rel/given.db"], environ, here / "rel" / "given.db"),
        (["~/given.db"], environ, home / "given.db"),
        ([], environ, tmp_path / "set.db"),
        ([], {"CPERSONA_DB_PATH": ""}, home / ".cpersona" / "memory.db"),
    ):
        assert store_cli.init(argv, env) == 2
        assert capsys.readouterr().err.splitlines()[1] == f"  {place}"


@pytest.mark.parametrize("yes", [[], ["--yes"]])
def test_a_store_that_exists_is_left_as_it_is(home, tmp_path, capsys, no_service, yes):
    store = _make(tmp_path / "s" / "a.db", ["one"])
    os.utime(store, ns=(10**18, 10**18))
    _note(store)
    before = _everything(tmp_path)
    assert store_cli.init([str(store), *yes]) == 0
    assert _everything(tmp_path) == before and store.stat().st_mtime_ns == 10**18
    captured = capsys.readouterr()
    assert captured.err == "" and captured.out == (
        f"There is already a store at {store}. Nothing was changed. The next commands find it with nothing to set: "
        "it is the only store known on this computer.\n"
    )


def test_a_store_that_exists_and_is_not_known_here_is_told_with_how_to_start_it(home, tmp_path, capsys, no_service):
    store = _make(tmp_path / "copied.db", ["one"])
    assert store_cli.init([str(store), "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Set CPERSONA_DB_PATH to that path" in out and "`cpersona service start`" in out


@pytest.mark.parametrize("yes", [[], ["--yes"]])
@pytest.mark.parametrize("why", ["damaged", "its -shm is lost"])
def test_a_store_that_cannot_be_read_now_is_not_told_as_another_file(home, tmp_path, capsys, no_service, yes, why):
    # Told that it is no store, its user would name another place and leave the memories.
    if why == "damaged":
        store = _damaged(tmp_path / "a.db", "tables")
    else:
        store = _make(tmp_path / "a.db", ["one"])
        Path(f"{store}-wal").write_bytes(b"\0" * 40)
    before = _everything(tmp_path)
    assert store_cli.init([str(store), *yes]) == 0
    assert f"There is already a store at {store}. Nothing was changed." in capsys.readouterr().out
    assert _everything(tmp_path) == before


def test_a_store_listed_under_two_names_is_not_found_with_nothing_set(home, tmp_path, capsys, no_service):
    store = _make(tmp_path / "a.db", ["one"])
    listing = home / ".cpersona" / "stores.json"
    listing.parent.mkdir()
    listing.write_text(json.dumps({"stores": [{"path": str(store)}, {"path": os.path.join(str(tmp_path), ".", "a.db")}]}))
    assert store_cli.init([str(store)]) == 0
    assert "Set CPERSONA_DB_PATH to that path" in capsys.readouterr().out
    # As the next command answers when nothing is set.
    assert tool_cli.call_tool(["list_memories", "--agent_id", "a"], {}) == 2
    assert "which store?" in capsys.readouterr().err


def test_a_list_of_stores_that_is_not_private_notes_nothing(home, tmp_path, monkeypatch, capsys, no_service):
    store = _make(tmp_path / "a.db", ["one"])

    def unusable(_path):
        raise known_stores.UnusableNote("not this user's private file")

    monkeypatch.setattr(known_stores, "settings_of", unusable)
    assert store_cli.init([str(store)]) == 0
    assert "No settings are noted for it on this computer" in capsys.readouterr().out


@pytest.mark.parametrize("word", sorted(COMMANDS))
def test_help_is_an_answer_and_no_failure(home, tmp_path, capsys, no_service, word):
    assert COMMANDS[word](["--help"], {}) == 0
    assert f"usage: cpersona {word}" in capsys.readouterr().out and _everything(tmp_path) == {"home": None}


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps a working directory in use, and resolves a name without this call")
@pytest.mark.parametrize("word", sorted(COMMANDS))
def test_a_working_directory_that_is_gone_is_told(home, tmp_path, monkeypatch, capsys, no_service, word):
    def gone():
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(os, "getcwd", gone)
    assert COMMANDS[word]([], {"CPERSONA_DB_PATH": "rel.db"}) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "the working directory cannot be read, so rel.db names no file" in captured.err


def test_one_byte_is_something_to_lose_and_a_name_that_cannot_be_is_nothing(tmp_path):
    (tmp_path / "one").write_bytes(b"x")
    (tmp_path / "none").touch()
    assert store_cli._has_content(str(tmp_path / "one")) is True
    for name in ("none", "missing", "", "a\0b"):
        assert store_cli._has_content(str(tmp_path / name)) is False


def test_an_error_is_known_by_its_primary_code():
    longer = _error(sqlite3.SQLITE_IOERR_READ, "disk I/O error")
    assert longer.sqlite_errorcode != sqlite3.SQLITE_IOERR
    assert store_cli._says(longer, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_IOERR)
    assert not store_cli._says(longer, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
    # The driver's own errors, and those of the system, have no code.
    assert not store_cli._says(sqlite3.ProgrammingError("closed"), sqlite3.SQLITE_OK, sqlite3.SQLITE_ERROR)
    assert not store_cli._says(OSError(sqlite3.SQLITE_BUSY, "x"), sqlite3.SQLITE_BUSY)


@pytest.mark.parametrize("yes", [[], ["--yes"]])
def test_a_name_that_is_no_file_to_make_is_refused(home, tmp_path, monkeypatch, capsys, no_service, yes):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "folder"
    folder.mkdir()
    text = tmp_path / "notes.txt"
    text.write_text("not a database")
    with contextlib.closing(sqlite3.connect(tmp_path / "other.db")) as conn:
        conn.execute("CREATE TABLE memories (id INTEGER)")
    before = _everything(tmp_path)
    for argv, env, said in (
        ([str(folder)], {}, "is a folder"),
        ([], {"CPERSONA_DB_PATH": str(folder)}, "is a folder"),
        ([""], {}, "is a folder"),
        (["not-there/"], {}, "is a folder"),
        ([":memory:"], {}, "is not the path of a file"),
        (["file:x.db"], {}, "is not the path of a file"),
        ([], {"CPERSONA_DB_PATH": ":memory:"}, "is not the path of a file"),
        # Read as every later command reads it, this names another file.
        ([], {"CPERSONA_DB_PATH": store_cli.DEFAULT_STORE}, "does not expand ~"),
        ([str(text)], {}, "is not a CPersona store"),
        ([str(tmp_path / "other.db")], {}, "is not a CPersona store"),
        ([str(tmp_path / "a.db"), "b.db"], {}, "unrecognized arguments"),
        # No abbreviation stands for consent.
        ([str(tmp_path / "a.db"), "--ye"], {}, "unrecognized arguments"),
    ):
        assert store_cli.init([*argv, *yes], env) == 2, argv
        captured = capsys.readouterr()
        assert captured.out == "" and said in captured.err, argv
    assert _everything(tmp_path) == before


# --- cpersona init --yes -------------------------------------------------------------


@pytest.fixture
def starts(monkeypatch):
    """A stand-in for the service: what it is started with, and what its start does."""

    def started(env):
        _make(Path(env["CPERSONA_DB_PATH"]))
        _note(env["CPERSONA_DB_PATH"])

    holder = {"asked": [], "does": started}

    def ensure(environ, **options):
        assert callable(options.pop("run_here"))
        holder["asked"].append((environ, options))
        holder["does"](environ)
        return types.SimpleNamespace(key="k", url="", token="")

    monkeypatch.setattr(service, "ensure", ensure)
    return holder


def test_with_yes_the_store_s_service_is_started_with_this_terminal_s_settings(home, tmp_path, monkeypatch, capsys, starts):
    monkeypatch.chdir(tmp_path)
    place = os.path.join(os.getcwd(), "a.db")
    assert store_cli.init(["a.db", "--yes"], {"CPERSONA_DB_PATH": "/other.db", "EMBEDDING_MODE": "none"}) == 0
    assert starts["asked"] == [({"CPERSONA_DB_PATH": place, "EMBEDDING_MODE": "none"}, {})]
    assert capsys.readouterr().out.startswith(f"Created {place}. ")


def test_the_answer_says_how_the_next_command_names_the_store(home, tmp_path, capsys, starts):
    nothing, set_it = "The next commands find it with nothing to set", "Set CPERSONA_DB_PATH to that path"
    first, second = str(tmp_path / "first.db"), str(tmp_path / "second.db")

    def found_by_itself(path, environ):
        assert store_cli.init([path, "--yes"], environ) == 0
        [line] = capsys.readouterr().out.splitlines()
        assert path in line and (nothing in line) != (set_it in line)
        return nothing in line

    assert found_by_itself(first, {}) is True
    assert found_by_itself(first, {"CPERSONA_DB_PATH": first}) is True
    # The setting names another store, which the next command would open.
    assert found_by_itself(first, {"CPERSONA_DB_PATH": second}) is False
    # The only one known is another store: this one was not noted.
    starts["does"], note = (lambda env: _make(Path(env["CPERSONA_DB_PATH"]))), starts["does"]
    third = str(tmp_path / "third.db")
    assert found_by_itself(third, {}) is False
    starts["does"] = note
    # Two are known: without the setting, the next command cannot tell them apart.
    assert found_by_itself(second, {"CPERSONA_DB_PATH": second}) is False
    assert found_by_itself(first, {}) is False


def test_a_store_whose_settings_are_not_noted_is_created_and_that_is_said(home, tmp_path, capsys, starts):
    starts["does"] = lambda env: _make(Path(env["CPERSONA_DB_PATH"]))
    assert store_cli.init([str(tmp_path / "a.db"), "--yes"], {}) == 0
    out = capsys.readouterr().out
    assert "Set CPERSONA_DB_PATH to that path" in out and "reach it only while its service runs" in out


@pytest.mark.parametrize("does", ["raises", "makes nothing", "leaves an empty file"])
def test_a_store_that_was_not_made_is_not_claimed(home, tmp_path, capsys, starts, does):
    def fail(env):
        if does == "raises":
            raise service.ServiceError("the service did not start")
        if does == "leaves an empty file":
            Path(env["CPERSONA_DB_PATH"]).touch()

    starts["does"] = fail
    assert store_cli.init([str(tmp_path / "a.db"), "--yes"], {}) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "Created" not in captured.err
    assert ("the service did not start" if does == "raises" else "the file is not there") in captured.err


def test_a_command_with_no_store_says_how_to_make_one_and_to_check_the_setting(home, tmp_path, capsys, no_service):
    missing = str(tmp_path / "typo.db")
    offered = "`cpersona init` creates one, once the user agrees"
    assert tool_cli.call_tool(["store", "x", "--agent_id", "a"], {}) == 2
    err = capsys.readouterr().err
    assert offered in err and "Set CPERSONA_DB_PATH" in err
    assert tool_cli.call_tool(["store", "x", "--agent_id", "a"], {"CPERSONA_DB_PATH": missing}) == 2
    err = capsys.readouterr().err
    assert offered in err and "Check CPERSONA_DB_PATH" in err and missing in err
    # With several known, or a store that is there, making another is not the answer.
    _note(_make(tmp_path / "a.db"), _make(tmp_path / "b.db"))
    assert tool_cli.call_tool(["store", "x"], {}) == 2
    assert "cpersona init" not in capsys.readouterr().err
    assert "cpersona init" not in tool_cli._unnoted(str(_make(tmp_path / "c.db")))


def test_a_store_that_was_moved_away_is_not_made_anew_from_its_note(home, tmp_path, capsys, no_service):
    store = _make(tmp_path / "a.db", ["one"])
    _note(store)
    store.rename(tmp_path / "moved.db")
    before = _everything(tmp_path)
    assert tool_cli.call_tool(["store", "two", "--agent_id", "a"], {"CPERSONA_DB_PATH": str(store)}) == 2
    said = capsys.readouterr()
    assert said.out == "" and f"there is no store at {store}" in said.err and "cpersona init" in said.err
    assert _everything(tmp_path) == before and not store.exists()


def test_only_a_service_that_runs_for_a_file_that_is_gone_is_named(home, tmp_path, monkeypatch, capsys):
    there, gone = _make(tmp_path / "there.db"), str(tmp_path / "gone.db")
    asked = []

    def known_services(**options):
        asked.append(options)
        return [
            {"store": str(there), "running": True},
            {"store": str(tmp_path / "stopped.db"), "running": False},
            {"store": None, "running": True},
            {"running": True},
            {"store": gone, "running": True},
        ]

    with monkeypatch.context() as patched:
        patched.setattr(service, "known_services", known_services)
        assert tool_cli.call_tool(["list_memories", "--agent_id", "a"], {}) == 2
    err = capsys.readouterr().err
    assert err.count("is running, but the file is not there") == 1 and tool_cli._still_held(gone) in err
    # To be asked must not keep a service running that nothing uses.
    assert asked == [{"count_as_use": False}]


def test_a_command_says_once_that_the_file_is_gone(home, tmp_path, monkeypatch, capsys):
    asked = []

    def ensure(_environ, **options):
        asked.append(options)
        return types.SimpleNamespace(key="k", url="http://127.0.0.1:1/mcp", token="t")

    monkeypatch.setattr(service, "ensure", ensure)
    monkeypatch.setattr(tool_cli, "_was_served", lambda _store: True)
    store = str(tmp_path / "gone.db")
    assert tool_cli.call_tool(["list_memories", "--agent_id", "a"], {"CPERSONA_DB_PATH": store}) != 0
    # Nothing answered, so the service was looked for again, and never started.
    assert len(asked) >= 2 and all(options == {"any_settings": True, "start": False} for options in asked)
    assert capsys.readouterr().err.count(f"cpersona: {tool_cli._still_held(store)}\n") == 1


@pytest.mark.parametrize("yes", [[], ["--yes"]])
@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
@pytest.mark.parametrize("emptied", [False, True])
def test_no_store_is_made_beside_what_is_left_of_another(home, tmp_path, capsys, no_service, yes, suffix, emptied):
    # SQLite would throw it away, with the memories that are in it alone.
    store = tmp_path / "s" / "a.db"
    _make(store, ["one"])
    with contextlib.closing(sqlite3.connect(store)) as conn:
        conn.execute("INSERT INTO memories (content) VALUES ('only here')")
        conn.commit()
        left = Path(f"{store}-wal").read_bytes()
    assert b"only here" in left
    store.rename(tmp_path / "moved.db")
    Path(f"{store}{suffix}").write_bytes(left)
    if emptied:
        store.touch()
    before = _everything(tmp_path)
    assert store_cli.init([str(store), *yes], {}) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and f"{store.resolve()}{suffix} is there" in captured.err
    assert "may hold memories" in captured.err and "Put the store's file back beside it, or name another place" in captured.err
    assert f"If you deleted that store on purpose, delete {store.resolve()}{suffix} as well" in captured.err
    assert _everything(tmp_path) == before


@pytest.mark.parametrize("asked", ["none runs", "kept stopped", "cannot be told"])
def test_a_service_of_a_store_that_is_gone_is_looked_for_and_never_started(home, tmp_path, monkeypatch, capsys, asked):
    store, looked = str(tmp_path / "a.db"), []

    def ensure(environ, **options):
        looked.append((environ["CPERSONA_DB_PATH"], options))
        if asked == "kept stopped":
            raise service.ServiceHeld("kept stopped")
        if asked == "cannot be told":
            raise service.ServiceError("the service directory cannot be used")

    monkeypatch.setattr(service, "ensure", ensure)
    monkeypatch.setattr(tool_cli, "_was_served", lambda _store: True)
    assert store_cli.init([store], {}) == 2
    err = capsys.readouterr().err
    assert ("the service directory cannot be used" if asked == "cannot be told" else "nothing was created yet") in err
    assert store_cli.backup([], {"CPERSONA_DB_PATH": store}) == 2
    err = capsys.readouterr().err
    assert ("the service directory cannot be used" if asked == "cannot be told" else f"there is no store at {store}") in err
    assert looked == [(store, {"any_settings": True, "start": False})] * 2 and _everything(tmp_path) == {"home": None}


def test_a_wal_of_no_bytes_holds_nothing_to_lose(home, tmp_path, capsys, starts):
    # A reader leaves one beside a store that no service has open.
    (tmp_path / "a.db-wal").touch()
    assert store_cli.init([str(tmp_path / "a.db")], {}) == 2
    assert "nothing was created yet" in capsys.readouterr().err
    assert store_cli.init([str(tmp_path / "a.db"), "--yes"], {}) == 0


@pytest.mark.skipif(os.name == "nt", reason="a link needs a privilege on Windows")
def test_what_is_left_is_looked_for_where_a_link_leads(home, tmp_path, capsys, no_service):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "a.db-wal").write_bytes(b"commits")
    (tmp_path / "link.db").symlink_to(tmp_path / "real" / "a.db")
    assert store_cli.init([str(tmp_path / "link.db"), "--yes"], {}) == 2
    assert f"{(tmp_path / 'real').resolve() / 'a.db-wal'} is there" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="a link needs a privilege on Windows")
def test_a_store_in_use_is_known_through_a_link(home, tmp_path, capsys, no_service):
    store, link = tmp_path / "real" / "a.db", tmp_path / "link.db"
    store.parent.mkdir()
    link.symlink_to(store)
    with contextlib.closing(sqlite3.connect(store)) as conn:
        # Its tables are in the -wal only, as those of a store just made are.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE schema_version (version INTEGER)")
        conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT)")
        conn.execute("INSERT INTO memories (content) VALUES ('one')")
        conn.commit()
        assert store_cli.init([str(link)], {}) == 0
        assert "There is already a store" in capsys.readouterr().out
        _note(link)
        assert store_cli.init([str(tmp_path / "new.db")], {}) == 2
        assert f"  {link} (1 memory)\n" in capsys.readouterr().err


# --- cpersona backup -----------------------------------------------------------------


def _backed_up(capsys, *argv, store) -> dict:
    assert store_cli.backup(list(argv), {"CPERSONA_DB_PATH": str(store)}) == 0, capsys.readouterr().err
    captured = capsys.readouterr()
    assert captured.err == ""
    return json.loads(captured.out)


def _backed_up_from(capsys, store) -> str:
    capsys.readouterr()
    return _backed_up(capsys, store=store)["backup"]


def _refused(capsys, *argv, store, code=2) -> str:
    ended = store_cli.backup(list(argv), {"CPERSONA_DB_PATH": str(store)})
    captured = capsys.readouterr()
    assert (ended, captured.out) == (code, ""), captured.err
    return captured.err


def test_the_copy_is_one_private_file_that_holds_what_the_store_holds(home, tmp_path, capsys, no_service):
    store = _make(tmp_path / "s" / "a.db", ["one", "two"])
    before = (store.read_bytes(), store.stat().st_mtime_ns)
    umask = os.umask(0)
    try:
        answer = _backed_up(capsys, store=store)
    finally:
        os.umask(umask)
    made = Path(answer["backup"])
    assert answer == {"ok": True, "backup": str(made), "memories": 2, "removed": []}
    assert made.parent == tmp_path / "s" / "backup" and re.fullmatch(r"a\.db-\d{8}-\d{6}\.db", made.name)
    assert abs(time.mktime(time.strptime(made.name, "a.db-%Y%m%d-%H%M%S.db")) - time.time()) < 60
    assert _texts(made) == ["one", "two"]
    assert made.read_bytes()[18:20] == b"\x01\x01", "the header still says WAL"
    # Nothing else, beside the copy or beside the store, which is as it was.
    assert _names(made.parent) == [made.name] and _names(store.parent) == ["a.db", "backup"]
    assert (store.read_bytes(), store.stat().st_mtime_ns) == before
    if os.name != "nt":
        assert made.stat().st_mode & 0o777 == 0o600 and made.parent.stat().st_mode & 0o777 == 0o700


def test_a_store_in_use_is_copied_as_its_last_commit_left_it(home, tmp_path, capsys):
    store = _make(tmp_path / "a.db", ["one"])
    with contextlib.closing(sqlite3.connect(store, isolation_level=None)) as writer:
        writer.execute("INSERT INTO memories (content) VALUES ('in the -wal only')")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO memories (content) VALUES ('not committed')")
        answer = _backed_up(capsys, str(tmp_path / "copy.db"), store=store)
        writer.execute("COMMIT")
    assert answer == {"ok": True, "backup": str(tmp_path / "copy.db"), "memories": 2, "removed": []}
    assert _texts(tmp_path / "copy.db") == ["one", "in the -wal only"]
    assert _names(tmp_path) == ["a.db", "copy.db", "home"]


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="the folder can be written to")
def test_a_store_in_a_folder_that_is_read_only_is_copied_elsewhere(home, tmp_path, monkeypatch, capsys):
    store = _make(tmp_path / "s" / "a.db", ["one"])
    os.chmod(store.parent, 0o500)
    try:
        err = _refused(capsys, store=store)
        assert f"the store's folder, {store.parent}, is read-only for you" in err and "Name a FILE in another folder" in err
        assert _backed_up(capsys, str(tmp_path / "copy.db"), store=store)["memories"] == 1
        # Nothing holds off a service of the folder's owner meanwhile.
        copy = store_cli._copy

        def written_meanwhile(source, tmp):
            copy(source, tmp)
            os.utime(store)

        def opened_meanwhile(source, tmp):
            copy(source, tmp)
            os.chmod(store.parent, 0o700)
            Path(f"{store}-wal").write_bytes(b"commits")
            os.chmod(store.parent, 0o500)

        def replaced_meanwhile(source, tmp):
            copy(source, tmp)
            os.utime(store, ns=(10**18, 10**18))  # an older file has taken its place

        # Written to, or only opened to be, its new memories in the -wal.
        for meanwhile in (written_meanwhile, replaced_meanwhile, opened_meanwhile):
            monkeypatch.setattr(store_cli, "_copy", meanwhile)
            assert "was written to while it was copied" in _refused(capsys, str(tmp_path / "torn.db"), store=store, code=1)
        os.chmod(store.parent, 0o700)
        Path(f"{store}-wal").unlink()
    finally:
        os.chmod(store.parent, 0o700)
    assert _texts(tmp_path / "copy.db") == ["one"] and _names(store.parent) == ["a.db"]
    assert _names(tmp_path) == ["copy.db", "home", "s"]


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="the folder can be written to")
@pytest.mark.parametrize("shut", ["the folder of FILE, before", "the folder of FILE, after", "backup alone"])
def test_the_store_s_folder_is_not_blamed_for_another_one(home, tmp_path, capsys, shut):
    store = _make(tmp_path / "s" / "a.db", ["one"])
    if shut == "backup alone":
        folder, argv, closed = store.parent / "backup", [], []
    else:
        # By name, before and after the store's own folder, which is read-only as well.
        folder = tmp_path / ("a" if shut.endswith("before") else "z") / "shut"
        argv, closed = [str(folder / "copy.db")], [store.parent]
    folder.mkdir(parents=True)
    for each in (folder, *closed):
        os.chmod(each, 0o500)
    try:
        err = _refused(capsys, *argv, store=store, code=1)
    finally:
        for each in (folder, *closed):
            os.chmod(each, 0o700)
    assert "was not copied: " in err and "Permission denied" in err and "Name a FILE in another folder" not in err


def _error(code: int, message: str) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError(message)
    error.sqlite_errorcode = code
    return error


@pytest.mark.parametrize("can_be_read", [True, False])
def test_a_store_on_a_read_only_volume_is_copied_when_its_file_can_be_read(home, tmp_path, monkeypatch, capsys, can_be_read):
    # There SQLite says that it cannot open a file: the -shm it cannot make.
    store = _make(tmp_path / "s" / "a.db", ["one"])
    connect, access = sqlite3.connect, os.access

    class ReadOnlyVolume:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql):
            if "sqlite_master" in sql:
                raise _error(sqlite3.SQLITE_CANTOPEN, "unable to open database file")
            return self.conn.execute(sql)

        def close(self):
            self.conn.close()

    monkeypatch.setattr(
        sqlite3, "connect", lambda name, **more: ReadOnlyVolume(connect(name, **more)) if "mode=rw" in str(name) else connect(name, **more)
    )
    monkeypatch.setattr(os, "access", lambda path, mode, **more: can_be_read if str(path) == str(store) else access(path, mode, **more))
    if can_be_read:
        assert _backed_up(capsys, str(tmp_path / "copy.db"), store=store)["memories"] == 1
        assert _texts(tmp_path / "copy.db") == ["one"]
    else:
        assert "unable to open database file" in _refused(capsys, str(tmp_path / "copy.db"), store=store, code=1)
        assert _names(tmp_path) == ["home", "s"]


def test_a_copy_that_could_not_be_checked_is_not_told_as_damaged(home, tmp_path, monkeypatch, capsys):
    store = _make(tmp_path / "a.db", ["one"])

    def fail(_conn):
        raise _error(sqlite3.SQLITE_IOERR, "disk I/O error")

    monkeypatch.setattr(store_cli, "_count", fail)
    err = _refused(capsys, str(tmp_path / "copy.db"), store=store, code=1)
    assert "was not copied: disk I/O error" in err and "damaged" not in err
    assert _names(tmp_path) == ["a.db", "home"]


@pytest.mark.parametrize(
    ("asked", "answered", "said", "code"),
    [
        # Any other mode, whatever its name: one file would not be the whole copy.
        ("journal_mode = DELETE", "wal", "was not copied: the copy stayed in wal mode", 1),
        ("journal_mode = DELETE", "another", "was not copied: the copy stayed in another mode", 1),
        ("journal_mode = DELETE", None, "was not copied: disk I/O error", 1),
        ("quick_check", "row 1 missing from index by_text", "is damaged (row 1 missing from index by_text)", 1),
        ("quick_check", "*** in database main ***", "is damaged (*** in database main ***)", 1),
    ],
)
def test_what_sqlite_answers_about_the_copy_is_taken_as_it_is(home, tmp_path, monkeypatch, capsys, asked, answered, said, code):
    store, connect = _make(tmp_path / "a.db", ["one"]), sqlite3.connect

    class Copy(sqlite3.Connection):
        def execute(self, sql, *more):
            if asked not in sql:
                return super().execute(sql, *more)
            if answered is None:
                raise _error(sqlite3.SQLITE_IOERR, "disk I/O error")
            return super().execute("SELECT ?", (answered,))

    monkeypatch.setattr(
        sqlite3, "connect", lambda name, **more: connect(name, **more, **({} if "?mode=" in str(name) else {"factory": Copy}))
    )
    assert said in _refused(capsys, str(tmp_path / "copy.db"), store=store, code=code)
    # Damaged, the copy is kept; one that may not be whole is not.
    assert _names(tmp_path) == (["a.db", "copy.db", "home"] if "damaged" in said else ["a.db", "home"])


def test_how_long_a_locked_store_is_waited_for(home, tmp_path, monkeypatch, capsys, no_service):
    store, connect, waits = _make(tmp_path / "a.db", ["one"]), sqlite3.connect, {}

    def noted(name, **more):
        if "?mode=" in str(name):
            waits[str(name).partition("?")[2]] = more["timeout"]
        return connect(name, **more)

    monkeypatch.setattr(sqlite3, "connect", noted)
    assert store_cli.init([str(store)]) == 0
    _backed_up_from(capsys, store)
    # Half a minute to copy it, and a second only to say what is there.
    assert waits == {"mode=ro&immutable=1": 1.0, "mode=rw": 30.0}


def test_the_answer_names_a_folder_as_it_is_written(home, tmp_path, capsys):
    store = _make(tmp_path / "記憶" / "é.db", ["one"])
    assert store_cli.backup([], {"CPERSONA_DB_PATH": str(store)}) == 0
    out = capsys.readouterr().out
    assert "記憶" in out and Path(json.loads(out)["backup"]).parent.parent == store.parent and json.loads(out)["memories"] == 1


def test_the_store_is_the_one_the_tools_work_on(home, tmp_path, capsys):
    store = _make(tmp_path / "s" / "a.db", ["one"])
    _note(store)
    assert store_cli.backup([], {}) == 0
    assert Path(json.loads(capsys.readouterr().out)["backup"]).parent == tmp_path / "s" / "backup"
    _note(_make(tmp_path / "s" / "b.db"))
    assert store_cli.backup([], {}) == 2
    assert "which store?" in capsys.readouterr().err


def test_what_is_no_store_is_not_copied(home, tmp_path, capsys):
    (tmp_path / "notes.txt").write_text("not a database")
    (tmp_path / "empty.db").touch()
    with contextlib.closing(sqlite3.connect(tmp_path / "other.db")) as conn:
        conn.execute("CREATE TABLE memories (id INTEGER)")
    before = _everything(tmp_path)
    for name, said in (
        ("notes.txt", "is not a CPersona store"),
        ("empty.db", "is not a CPersona store"),
        ("other.db", "is not a CPersona store"),
        ("missing.db", "there is no store at"),
        ("home", "is not a file"),
    ):
        assert said in _refused(capsys, store=tmp_path / name)
    assert "is not the path" in _refused(capsys, store=":memory:")
    assert _everything(tmp_path) == before


def test_two_copies_in_one_second_are_two_files(home, tmp_path, monkeypatch, capsys):
    store = _make(tmp_path / "a.db", ["one"])
    now = ["20260101-000000", "20260101-000000", "20260101-000000", "20260101-000001"]
    waited = []
    clock = types.SimpleNamespace(strftime=lambda _form: now.pop(0), strptime=time.strptime, sleep=waited.append)
    monkeypatch.setattr(store_cli, "time", clock)
    first = Path(_backed_up(capsys, store=store)["backup"])
    kept = first.read_bytes()
    with contextlib.closing(sqlite3.connect(store)) as conn:
        conn.execute("INSERT INTO memories (content) VALUES ('two')")
        conn.commit()
    second = Path(_backed_up(capsys, store=store)["backup"])
    assert [first.name, second.name] == ["a.db-20260101-000000.db", "a.db-20260101-000001.db"] == _names(first.parent)
    assert first.read_bytes() == kept and _texts(second) == ["one", "two"]
    assert waited == [0.1, 0.1]


@pytest.mark.parametrize("links", [True, False])
def test_a_file_that_exists_is_never_overwritten(home, tmp_path, monkeypatch, capsys, links):
    if not links:

        def refused(*_a, **_k):
            raise PermissionError("no hard links on this file system")

        monkeypatch.setattr(os, "link", refused)
    store = _make(tmp_path / "a.db", ["one"])
    there = tmp_path / "there.db"
    there.write_text("mine")
    folder = tmp_path / "folder"
    folder.mkdir()
    before = _everything(tmp_path)
    assert "is a folder" in _refused(capsys, f"{tmp_path / 'new'}/", store=store)
    for file in (there, store, folder, ""):
        assert "never overwrites a file" in _refused(capsys, str(file), store=store)
    assert _everything(tmp_path) == before

    # One that appears while the store is copied is another program's as well.
    real_copy, late = store_cli._copy, tmp_path / "late.db"

    def copy(source, tmp):
        late.write_text("mine")
        return real_copy(source, tmp)

    monkeypatch.setattr(store_cli, "_copy", copy)
    assert "never overwrites a file" in _refused(capsys, str(late), store=store)
    assert late.read_text() == "mine" and _names(tmp_path) == ["a.db", "folder", "home", "late.db", "there.db"]
    # And where nothing is in the way, the copy gets its name either way.
    monkeypatch.setattr(store_cli, "_copy", real_copy)
    assert _backed_up(capsys, str(tmp_path / "copy.db"), store=store)["memories"] == 1
    assert _texts(tmp_path / "copy.db") == ["one"]
    assert _names(tmp_path) == ["a.db", "copy.db", "folder", "home", "late.db", "there.db"]


@pytest.mark.skipif(os.name == "nt", reason="a link needs a privilege on Windows")
def test_a_link_to_nothing_is_a_file_that_exists(home, tmp_path, capsys):
    store = _make(tmp_path / "a.db", ["one"])
    (tmp_path / "link.db").symlink_to(tmp_path / "not there.db")
    assert "never overwrites a file" in _refused(capsys, str(tmp_path / "link.db"), store=store)
    assert _names(tmp_path) == ["a.db", "home", "link.db"]


def test_a_copy_does_not_take_a_name_sqlite_reads_with_another_file(home, tmp_path, capsys):
    store = _make(tmp_path / "a.db", ["one"])
    (tmp_path / "copy.db-wal").write_bytes(b"left")
    before = _everything(tmp_path)
    for suffix in ("-wal", "-shm", "-journal"):
        assert "SQLite uses for the store itself" in _refused(capsys, f"{store}{suffix}", store=store)
    if os.name != "nt":
        # The store under another spelling of its folder.
        way = tmp_path / "home" / "way"
        way.symlink_to(tmp_path)
        assert "SQLite uses for the store itself" in _refused(capsys, str(way / "a.db-wal"), store=store)
        way.unlink()
    assert "copy.db-wal is there" in _refused(capsys, str(tmp_path / "copy.db"), store=store)
    (tmp_path / "copy.db-journal").touch()
    assert "copy.db-wal is there" in _refused(capsys, str(tmp_path / "copy.db"), store=store)
    (tmp_path / "copy.db-journal").unlink()
    assert "there is no folder" in _refused(capsys, str(tmp_path / "unmounted" / "copy.db"), store=store)
    assert _everything(tmp_path) == before


@pytest.mark.parametrize("fails", ["while copying", "at the end"])
def test_a_copy_that_fails_leaves_nothing_and_deletes_nothing(home, tmp_path, monkeypatch, capsys, fails):
    store = _make(tmp_path / "a.db", ["one"])
    old = [_make(tmp_path / "backup" / f"a.db-2020010{n}-000000.db").name for n in (1, 2, 3)]

    def fail(*args):
        if fails == "while copying":
            Path(args[1] + "-journal").touch()  # as SQLite leaves it when the disk is full
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store_cli, "_copy" if fails == "while copying" else "_publish", fail)
    assert "was not copied" in _refused(capsys, "--keep", "1", store=store, code=1)
    assert _names(tmp_path / "backup") == old


@pytest.mark.parametrize("locked", ["before it is read", "before it is copied"])
def test_a_locked_store_is_waited_for_and_then_given_up(home, tmp_path, monkeypatch, capsys, locked):
    # Not in WAL mode, where a reader never waits: a lock that keeps one out.
    store = _make(tmp_path / "a.db", ["one"], wal=False)
    monkeypatch.setattr(store_cli, "LOCK_WAIT_SECS", 0.3)
    with contextlib.closing(sqlite3.connect(store, isolation_level=None)) as other:
        if locked == "before it is read":
            other.execute("BEGIN EXCLUSIVE")
        else:
            beside = fileperms.temp_beside

            def lock_then_make(path):
                other.execute("BEGIN EXCLUSIVE")
                return beside(path)

            monkeypatch.setattr(fileperms, "temp_beside", lock_then_make)
        started = time.monotonic()
        err = _refused(capsys, str(tmp_path / "copy.db"), store=store, code=1)
        assert 0.25 < time.monotonic() - started < 10
        other.execute("ROLLBACK")
    assert "was locked by another program for 0.3 seconds" in err
    assert _names(tmp_path) == ["a.db", "home"]


def test_keep_deletes_the_oldest_copies_and_only_what_has_exactly_their_form(home, tmp_path, capsys):
    store = _make(tmp_path / "a.db", ["one"])
    folder = tmp_path / "backup"
    old = [_make(folder / f"a.db-{stamp}.db") for stamp in ("20191231-235959", "20200101-000000", "20200101-000001", "20210101-000000")]
    # Touched last though named first: the name says how old a copy is, not its file's time.
    os.utime(old[0])
    others = [
        "b-20200101-000000.db",  # another store's
        "a-20200101-000000.db",  # and that of one named without an ending
        "aa.db-20200101-000000.db",
        "a.db.db-20200101-000000.db",
        "a.db-20200101-000000-2.db",
        "a.db-20200101-000000.db.bak",
        "a.db-20200101-000000.sqlite",
        "a.db-20200101-0000000.db",
        "a.db-20201301-000000.db",  # no such month
        "a.db-20200101.db",
        "a.dbX20200101-000000.db",
        "a.db",
    ]
    for name in others:
        (folder / name).write_text("mine")
    (folder / "a.db-20200102-000000.db").mkdir()
    links = [] if os.name == "nt" else ["a.db-20200103-000000.db"]
    for name in links:
        (folder / name).symlink_to(store)

    # Without --keep, nothing is deleted.
    first = _backed_up(capsys, store=store)
    assert first["removed"] == [] and all(path.exists() for path in old)
    answer = _backed_up(capsys, "--keep", "3", store=store)
    assert answer["removed"] == [str(path) for path in old[:3]]
    kept = {"a.db-20210101-000000.db", Path(first["backup"]).name, Path(answer["backup"]).name}
    assert set(_names(folder)) == {*others, "a.db-20200102-000000.db", *links, *kept} and len(kept) == 3
    # More than there are: nothing to delete.
    assert _backed_up(capsys, "--keep", "9", store=store)["removed"] == []


def _damaged(path: Path, where: str) -> Path:
    """A store SQLite opens and finds damaged: a page of an index, of the memories, or the list of its tables."""
    _make(path, [f"note {i} " + "x" * 900 for i in range(60)], wal=False)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE INDEX by_text ON memories (content)")
        conn.commit()
        roots = dict(conn.execute("SELECT name, rootpage FROM sqlite_master"))
        [(size,)] = conn.execute("PRAGMA page_size")
    page = {"index": roots.get("by_text"), "memories": roots["memories"], "tables": 1}[where]
    raw = bytearray(path.read_bytes())
    start = (page - 1) * size + (100 if page == 1 else 0)
    raw[start : page * size] = b"\xff" * (page * size - start)
    path.write_bytes(raw)
    return path


@pytest.mark.parametrize("argv", [[], ["--keep", "1"], ["copy.db"]])
@pytest.mark.parametrize("where", ["index", "memories", "tables"])
def test_a_damaged_store_is_copied_as_it_is_and_that_is_no_success(home, tmp_path, monkeypatch, capsys, where, argv):
    monkeypatch.chdir(tmp_path)
    store = _damaged(tmp_path / "a.db", where)
    good = [_make(tmp_path / "backup" / f"a.db-2020010{n}-000000.db", ["one"]).name for n in (1, 2)]
    said = _refused(capsys, *argv, store=store, code=1)
    made = re.search(r"copied to (.+) as it is", said)[1]
    assert f"{store} is damaged (" in said and "no older copy was deleted" in said
    # Page for page, but for the header's count of changes.
    assert Path(made).read_bytes()[100:] == store.read_bytes()[100:]
    if argv == ["copy.db"]:
        assert made == os.path.join(os.getcwd(), "copy.db") and _names(tmp_path / "backup") == good
        assert _names(tmp_path) == ["a.db", "backup", "copy.db", "home"]
    else:
        assert _names(tmp_path / "backup") == [*good, os.path.basename(made)]


def test_keep_deletes_no_copy_that_is_not_older_than_the_one_just_made(home, tmp_path, monkeypatch, capsys):
    store = _make(tmp_path / "a.db", ["one"])
    old = [_make(tmp_path / "backup" / f"a.db-{year}0101-000000.db").name for year in (2020, 2021, 2023, 2024)]
    # Another command made its copy after this one did, or the clock was set back. Each
    # deleting the other's copy, two commands at once would leave none.
    clock = types.SimpleNamespace(strftime=lambda _form: "20220101-000000", strptime=time.strptime, sleep=time.sleep)
    monkeypatch.setattr(store_cli, "time", clock)
    answer = _backed_up(capsys, "--keep", "1", store=store)
    assert [Path(path).name for path in answer["removed"]] == old[:2]
    assert _names(tmp_path / "backup") == ["a.db-20220101-000000.db", *old[2:]]


@pytest.mark.skipif(os.name == "nt", reason="a link needs a privilege on Windows")
@pytest.mark.parametrize("linked", ["the folder", "the store", "the store in its own folder"])
def test_keep_is_refused_where_the_folder_can_hold_another_store_s_copies(home, tmp_path, capsys, linked):
    real = _make(tmp_path / "real" / "a.db", ["one"])
    _make(tmp_path / "real" / "backup" / "a.db-20200101-000000.db")
    if linked == "the folder":
        store = _make(tmp_path / "mine" / "a.db", ["one", "two"])
        (tmp_path / "mine" / "backup").symlink_to(tmp_path / "real" / "backup")
    else:
        store = (tmp_path / "mine" if linked == "the store" else tmp_path / "real") / "link.db"
        store.parent.mkdir(exist_ok=True)
        store.symlink_to(real)
    before = _everything(tmp_path)
    assert "is a link" in _refused(capsys, "--keep", "1", store=store)
    assert _everything(tmp_path) == before
    # Without --keep nothing is deleted, so a link does no harm.
    answer = _backed_up(capsys, store=store)
    assert answer["removed"] == [] and Path(answer["backup"]).parent == store.parent / "backup"
    assert (tmp_path / "real" / "backup" / "a.db-20200101-000000.db").exists()


@pytest.mark.skipif(os.name == "nt", reason="a link needs a privilege on Windows")
def test_keep_works_for_a_store_in_a_folder_reached_through_a_link(home, tmp_path, capsys):
    _make(tmp_path / "real" / "a.db", ["one"])
    old = _make(tmp_path / "real" / "backup" / "a.db-20200101-000000.db")
    (tmp_path / "way").symlink_to(tmp_path / "real")
    answer = _backed_up(capsys, "--keep", "1", store=tmp_path / "way" / "a.db")
    assert answer["removed"] == [str(tmp_path / "way" / "backup" / old.name)] and not old.exists()


def test_stores_that_differ_in_their_ending_do_not_delete_each_other_s_copies(home, tmp_path, capsys):
    stores = [_make(tmp_path / name, ["one"]) for name in ("a", "a.db", "a.sqlite")]
    first = [_backed_up(capsys, store=store)["backup"] for store in stores]
    second = [_backed_up(capsys, "--keep", "1", store=store) for store in stores]
    assert [answer["removed"] for answer in second] == [[path] for path in first]
    assert sorted(Path(answer["backup"]).name[:-19] for answer in second) == ["a", "a.db", "a.sqlite"]
    assert _names(tmp_path / "backup") == sorted(Path(answer["backup"]).name for answer in second)


def test_an_older_copy_that_cannot_be_deleted_does_not_fail_the_backup(home, tmp_path, monkeypatch, capsys):
    store = _make(tmp_path / "a.db", ["one"])
    old = [_make(tmp_path / "backup" / f"a.db-2020010{n}-000000.db") for n in (1, 2)]
    unlink = os.unlink

    def refuse_first(path):
        if str(path) == str(old[0]):
            raise PermissionError(13, "Permission denied", str(path))
        unlink(path)

    monkeypatch.setattr(os, "unlink", refuse_first)
    assert store_cli.backup(["--keep", "1"], {"CPERSONA_DB_PATH": str(store)}) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["removed"] == [str(old[1])] and old[0].exists()
    assert "could not be deleted" in captured.err and str(old[0]) in captured.err.replace("\\\\", "\\")


def test_an_older_copy_another_command_deleted_first_is_passed_over(home, tmp_path, monkeypatch, capsys):
    store = _make(tmp_path / "a.db", ["one"])
    old = [_make(tmp_path / "backup" / f"a.db-2020010{n}-000000.db") for n in (1, 2)]
    unlink = os.unlink

    def deleted_first(path):
        unlink(path)
        if str(path) == str(old[0]):
            raise FileNotFoundError(2, "No such file or directory", str(path))

    monkeypatch.setattr(os, "unlink", deleted_first)
    assert _backed_up(capsys, "--keep", "1", store=store)["removed"] == [str(old[1])]
    assert not any(path.exists() for path in old)


@pytest.mark.parametrize("argv", [["--keep", "0"], ["--keep", "-1"], ["--keep", "x"], ["--keep"], ["copy.db", "--keep", "1"], ["--kee", "1"]])
def test_a_keep_that_means_nothing_is_refused_before_anything_is_made(home, tmp_path, monkeypatch, capsys, argv):
    monkeypatch.chdir(tmp_path)
    store = _make(tmp_path / "a.db", ["one"])
    _make(tmp_path / "backup" / "a.db-20200101-000000.db")
    before = _everything(tmp_path)
    _refused(capsys, *argv, store=store)
    assert _everything(tmp_path) == before


# --- against a real service ------------------------------------------------------------


@pytest.fixture
def terminal(home):
    """The environment of a terminal that has nothing of CPersona's set but what keeps a test offline."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(service.SETTING_PREFIXES)}
    return env | {"EMBEDDING_MODE": "none", "CPERSONA_UPDATE_CHECK": "false"}


def _run(env, *argv, cwd):
    # The package is found from any folder, as an installed one is.
    path = os.pathsep.join(filter(None, [str(Path(entry.__file__).parent.parent), env.get("PYTHONPATH")]))
    return subprocess.run(
        [sys.executable, "-m", "cpersona", *argv],
        env=env | {"PYTHONPATH": path},
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )


def test_a_store_made_from_a_terminal_is_used_from_it_backed_up_and_put_back(home, tmp_path, terminal):
    here, elsewhere = tmp_path / "here", tmp_path / "elsewhere"
    here.mkdir()
    elsewhere.mkdir()
    store = home / ".cpersona" / "memory.db"

    asked = _run(terminal, "init", cwd=here)
    assert asked.returncode == 2 and asked.stdout == "" and _names(home) == [] and str(store) in asked.stderr
    made = _run(terminal, "init", "--yes", cwd=here)
    assert made.returncode == 0, made.stderr[-2000:]
    assert made.stdout == (
        f"Created {store}. The next commands find it with nothing to set: it is the only store known on this computer.\n"
    )
    if os.name != "nt":
        assert store.stat().st_mode & 0o777 == 0o600

    # From another folder, with nothing set but what the terminal had.
    stored = _run(terminal, "store", "the blue mug is the one asked for", "--agent_id", "a", cwd=elsewhere)
    assert stored.returncode == 0, stored.stderr[-2000:]
    found = _run(terminal, "reconstruct", "blue mug", "--agent_id", "a", cwd=elsewhere)
    assert found.returncode == 0, found.stderr[-2000:]
    [item] = json.loads(json.loads(found.stdout)["content"][0]["text"])["items"]
    assert item["content"] == "the blue mug is the one asked for"
    assert _names(here) == _names(elsewhere) == []

    # A copy, a later memory, and the copy put back as docs/cli.md says.
    copied = json.loads(_run(terminal, "backup", cwd=elsewhere).stdout)
    assert copied["memories"] == 1 and _texts(copied["backup"]) == ["the blue mug is the one asked for"]
    _run(terminal, "store", "a later memory", "--agent_id", "a", cwd=elsewhere)
    assert _run(terminal, "service", "hold", str(store), cwd=elsewhere).returncode == 0
    store.write_bytes(Path(copied["backup"]).read_bytes())
    for suffix in ("-wal", "-shm"):
        Path(f"{store}{suffix}").unlink(missing_ok=True)
    started = _run(terminal, "service", "start", str(store), cwd=elsewhere)
    assert started.returncode == 0, started.stderr[-2000:]
    listed = json.loads(_run(terminal, "list_memories", "--agent_id", "a", cwd=elsewhere).stdout)
    memories = json.loads(listed["content"][0]["text"])["memories"]
    assert [memory["content"] for memory in memories] == ["the blue mug is the one asked for"]


@pytest.mark.skipif(os.name == "nt", reason="Windows does not let go of a file that is open")
@pytest.mark.parametrize("sidecars", ["left", "gone too"])
def test_what_a_deleted_store_held_is_read_and_exported_from_the_service_that_runs(home, tmp_path, terminal, capsys, sidecars):
    store = tmp_path / "s" / "a.db"
    assert store_cli.init([str(store), "--yes"], terminal) == 0
    env = terminal | {"CPERSONA_DB_PATH": str(store)}
    assert tool_cli.call_tool(["store", "held by the service alone", "--agent_id", "a"], env) == 0
    ((pid, _),) = [(row["pid"], row["key"]) for row in service.known_services()]
    away = tmp_path / "away"
    away.mkdir()
    for path in [store, *(Path(f"{store}{suffix}") for suffix in ("-wal", "-shm"))][: 1 if sidecars == "left" else 3]:
        path.rename(away / path.name)
    capsys.readouterr()

    # No store is made, with or without --yes, and stopping the service is not the advice.
    # Nor is `cpersona init` offered in its place to a backup or a command that names no store.
    unnamed = {name: value for name, value in env.items() if name != "CPERSONA_DB_PATH"}
    for refuse in (
        lambda: store_cli.init([str(store)], env | {"CPERSONA_MAX_MEMORIES": "7"}),
        lambda: store_cli.init([str(store), "--yes"], env | {"CPERSONA_MAX_MEMORIES": "7"}),
        lambda: store_cli.backup([], env),
        lambda: store_cli.backup([], unnamed),
        lambda: tool_cli.call_tool(["list_memories", "--agent_id", "a"], unnamed),
    ):
        assert refuse() == 2
        captured = capsys.readouterr()
        err = captured.err
        assert captured.out == "" and str(store) in err and "cpersona init`" not in err
        assert "stops by itself when nothing uses it" in err
        assert "still holds the memories" in err and "before you stop it" in err
        assert '`cpersona export_memories FILE --agent_id "" --yes`' in err
        assert "service stop" not in err
    # Read on connections the service opened before and after the file went. None may
    # make an empty file there: SQLite would throw away the -wal that is left.
    left = {path.name for path in store.parent.iterdir()}
    exported = tmp_path / "out.jsonl"
    assert tool_cli.call_tool(["export_memories", str(exported), "--agent_id", "", "--yes"], env) == 0
    assert "held by the service alone" in exported.read_text(encoding="utf-8")
    for command in (["reconstruct", "held service"], ["list_memories"]):
        capsys.readouterr()
        assert tool_cli.call_tool([*command, "--agent_id", "a"], env) == 0
        captured = capsys.readouterr()
        assert "held by the service alone" in captured.out
        # Every command says so, in one line, beside its answer.
        assert captured.err == f"cpersona: {tool_cli._still_held(str(store))}\n"
    assert {path.name for path in store.parent.iterdir()} == left and (f"{store.name}-wal" in left) is (sidecars == "left")
    assert not store.exists() and [row["pid"] for row in service.known_services()] == [pid]

    # Once it has stopped, none is started for a store that is not there.
    service.stop()
    deadline = time.monotonic() + 30
    while service.known_services() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert tool_cli.call_tool(["list_memories", "--agent_id", "a"], env) == 2
    assert f"there is no store at {store}" in capsys.readouterr().err
    assert not store.exists() and service.known_services() == []


@pytest.mark.skipif(os.name == "nt", reason="Windows does not let go of a file that is open")
@pytest.mark.parametrize("runs", [True, False])
def test_a_copy_is_put_back_where_the_store_s_file_is_gone_as_the_docs_say(home, tmp_path, terminal, capsys, monkeypatch, runs):
    store = tmp_path / "a.db"
    assert store_cli.init([str(store), "--yes"], terminal) == 0
    env = terminal | {"CPERSONA_DB_PATH": str(store)}
    assert tool_cli.call_tool(["store", "in the copy", "--agent_id", "a"], env) == 0
    copy = Path(_backed_up_from(capsys, store))
    if not runs:
        assert service.hold(str(store)) and service.release(service.service_key(str(store)))
    store.rename(tmp_path / "moved.db")
    # With no service, the first line is refused and left out.
    assert entry._service_command(["hold", str(store)]) == (0 if runs else 1)
    store.write_bytes(copy.read_bytes())
    for suffix in ("-wal", "-shm"):
        Path(f"{store}{suffix}").unlink(missing_ok=True)
    for name in [name for name in os.environ if name.startswith(service.SETTING_PREFIXES) and name not in terminal]:
        if name not in ("CPERSONA_SERVICE_DIR", "CPERSONA_DASHBOARD_STORES_PATH"):
            monkeypatch.delenv(name)
    assert entry._service_command(["start", str(store)]) == 0
    capsys.readouterr()
    assert tool_cli.call_tool(["list_memories", "--agent_id", "a"], env) == 0
    assert "in the copy" in capsys.readouterr().out


def test_an_empty_file_is_not_a_store_yet(home, tmp_path, terminal, capsys):
    store = tmp_path / "a.db"
    store.touch()
    assert store_cli.init([str(store)], terminal) == 2
    assert "nothing was created yet" in capsys.readouterr().err
    assert store.read_bytes() == b"" and _names(tmp_path) == ["a.db", "home"]
    assert store_cli.init([str(store), "--yes"], terminal) == 0
    assert capsys.readouterr().out.startswith(f"Created {store}. ")
    assert store_cli._memories(str(store)) == 0


def test_a_service_that_cannot_start_ends_the_command_with_1(home, tmp_path, terminal, capsys):
    (tmp_path / "file").write_text("not a folder")
    store = tmp_path / "file" / "a.db"
    assert store_cli.init([str(store), "--yes"], terminal) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and f"the CPersona service for {store} did not start" in captured.err
    assert service.known_services() == [] and known_stores.known() == []


def test_a_store_is_copied_while_its_service_writes(home, tmp_path, terminal, capsys):
    store = tmp_path / "s" / "a.db"
    assert store_cli.init([str(store), "--yes"], terminal) == 0
    env = terminal | {"CPERSONA_DB_PATH": str(store)}
    written, wrong, stop = [], [], threading.Event()

    def write():
        with tool_cli.connected(False, env) as session:
            while not stop.is_set():
                text = f"memory number {len(written)}"
                if tool_cli.failed(session.call("store", {"agent_id": "a", "content": text})):
                    wrong.append(text)
                written.append(text)

    writer = threading.Thread(target=write)
    writer.start()
    copies = []
    capsys.readouterr()
    try:
        for number in range(5):
            had = len(written)
            copies.append((had, _backed_up(capsys, str(tmp_path / f"copy{number}.db"), store=store)))
            deadline = time.monotonic() + 60
            while len(written) < had + 3 and writer.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
    finally:
        stop.set()
        writer.join(60)
    assert wrong == [] and copies[-1][0] >= 12
    for had, answer in copies:
        texts = _texts(answer["backup"])
        # All there was when the copy began, and nothing half written.
        assert texts == written[: len(texts)] and len(texts) == answer["memories"] >= had
        with contextlib.closing(sqlite3.connect(answer["backup"])) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    # At rest, the copy holds the rows the store holds.
    last = _backed_up(capsys, store=store)
    assert last["memories"] == len(written)
    with contextlib.closing(sqlite3.connect(last["backup"])) as conn:
        conn.execute("ATTACH DATABASE ? AS store", (str(store),))
        for table in ("memories", "schema_version"):
            assert conn.execute(f"SELECT * FROM main.{table} EXCEPT SELECT * FROM store.{table}").fetchall() == []
            assert conn.execute(f"SELECT * FROM store.{table} EXCEPT SELECT * FROM main.{table}").fetchall() == []


def test_no_command_loads_the_server(home, tmp_path, terminal):
    store = _make(tmp_path / "a.db", ["one"])
    program = (
        "import sys\n"
        "from cpersona import store_cli\n"
        f"assert store_cli.init([{str(tmp_path / 'b.db')!r}]) == 2\n"
        "assert store_cli.backup([]) == 0\n"
        "assert 'cpersona.server' not in sys.modules\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program],
        env=terminal | {"CPERSONA_DB_PATH": str(store)},
        cwd=Path(entry.__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert done.returncode == 0, done.stderr[-2000:]
