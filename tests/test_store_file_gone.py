"""A store whose file was moved or deleted (cpersona/database.py): a server that runs
goes on reading it, and one that starts does not destroy what is left of it.

SQLite throws away a -wal it finds beside an empty database. The commits that were not
yet written into the store's file are in that -wal alone.
"""

import asyncio
import contextlib
import os
import sqlite3
import subprocess
import sys

import pytest

from cpersona import database, service, session, tasks

SEAMS = ("connection", "background_connection", "side_connection")
moves_open_files = pytest.mark.skipif(os.name == "nt", reason="Windows does not let go of a file that is open")


@pytest.fixture
def store(tmp_path):
    """The path the server opens, in place of the suite's shared store, and nothing opened yet."""
    session.reset_pauses_for_tests()
    saved = (database._db, database.DB_PATH, tasks._task_queue)
    folder = tmp_path / "s"
    folder.mkdir()
    database._db, database.DB_PATH, tasks._task_queue = None, str(folder / "a.db"), None
    yield folder / "a.db"
    database._db, database.DB_PATH, tasks._task_queue = saved
    session.reset_pauses_for_tests()


async def _count(db) -> int:
    [(count,)] = await db.execute_fetchall("SELECT count(*) FROM memories")
    return count


async def _add(content: str) -> None:
    async with database.transaction() as db:
        await db.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', ?, '2026-01-01')", (content,))


def _spelled(name: str) -> str:
    """``name`` as an environment gives it: equal to the name in the code, and another object."""
    return "".join(list(name))


def _everything(folder) -> dict:
    return {path.name: path.read_bytes() for path in folder.iterdir() if not path.name.endswith("-shm")}


# --- a server that runs ----------------------------------------------------------------


@moves_open_files
@pytest.mark.asyncio
@pytest.mark.parametrize("seam", SEAMS)
async def test_a_reader_opened_once_the_file_is_gone_reads_the_store_and_makes_nothing(store, tmp_path, seam):
    try:
        await database.get_db()
        await _add("one")
        store.rename(tmp_path / "moved.db")
        before = _everything(store.parent)
        assert "a.db-wal" in before
        async with getattr(database, seam)() as db:
            assert await _count(db) == 1
        assert _everything(store.parent) == before
    finally:
        await database.close_db()


@moves_open_files
@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [False, True])
async def test_a_snapshot_is_the_last_commit_whatever_the_writer_is_doing(store, tmp_path, monkeypatch, relative):
    if relative:
        monkeypatch.chdir(store.parent)
        monkeypatch.setattr(database, "DB_PATH", store.name)
    try:
        await database.get_db()
        await _add("one")
        async with database.connection() as db:  # open when the file goes
            assert await _count(db) == 1
        store.rename(tmp_path / "moved.db")
        async with database.read_snapshot() as snap:
            assert await _count(snap) == 1
        async with database.transaction() as writer:
            await writer.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', 'open', '2026-01-02')")

            async def copied() -> int:
                async with database.read_snapshot() as snap:
                    return await _count(snap)

            assert await asyncio.wait_for(copied(), 10) == 1
        assert not store.exists()
    finally:
        await database.close_db()


@moves_open_files
@pytest.mark.asyncio
@pytest.mark.parametrize("relative", [False, True])
async def test_a_file_that_is_put_back_gets_its_own_readers_again(store, tmp_path, monkeypatch, relative):
    if relative:
        monkeypatch.chdir(store.parent)
        monkeypatch.setattr(database, "DB_PATH", store.name)
    try:
        await database.get_db()
        await _add("one")
        store.rename(tmp_path / "moved.db")
        for seam in SEAMS:
            async with getattr(database, seam)() as db:
                assert db is database._db
        (tmp_path / "moved.db").rename(store)
        async with database.transaction() as writer:
            await writer.execute("INSERT INTO memories (agent_id, content, timestamp) VALUES ('a', 'open', '2026-01-02')")
            assert await _count(writer) == 2
            readers = []
            for seam in SEAMS:
                async with getattr(database, seam)() as db:
                    # The writer's own connection would show what is not committed.
                    assert await _count(db) == 1, seam
                    readers.append(db)
        assert len({id(db) for db in [database._db, *readers]}) == 4
    finally:
        await database.close_db()


def test_a_name_that_is_no_path_is_not_taken_for_a_file_that_is_gone(monkeypatch, tmp_path):
    # What a file: name opens is SQLite's to say; it is opened as it always was.
    monkeypatch.setattr(database, "DB_PATH", f"file:{tmp_path / 'a.db'}")
    assert database._only_reached_through_the_writer() is False
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "a.db"))
    assert database._only_reached_through_the_writer() is True
    monkeypatch.setattr(database, "DB_PATH", _spelled(":memory:"))
    assert database._only_reached_through_the_writer() is True
    # And in memory whatever files there are.
    monkeypatch.setattr(database.os.path, "exists", lambda _path: True)
    assert database._only_reached_through_the_writer() is True


# --- a server that starts --------------------------------------------------------------


def _killed_store(path) -> None:
    """A store whose process was killed, its last commit in the -wal alone."""
    program = (
        "import os, sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1])\n"
        "conn.execute('PRAGMA journal_mode = WAL')\n"
        "conn.execute('PRAGMA wal_autocheckpoint = 0')\n"
        "conn.execute('CREATE TABLE kept (content TEXT)')\n"
        "conn.execute(\"INSERT INTO kept VALUES ('only in the -wal')\")\n"
        "conn.commit()\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-c", program, str(path)], check=True, timeout=60)
    assert b"only in the -wal" in path.with_name(f"{path.name}-wal").read_bytes()
    assert b"only in the -wal" not in path.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("file", ["gone", "empty", "gone, through a link"])
async def test_no_store_is_made_beside_a_wal_with_commits_in_it(store, tmp_path, monkeypatch, file):
    _killed_store(store)
    left = f"{store.resolve()}-wal"
    store.rename(tmp_path / "moved.db")
    if file == "empty":
        store.touch()
    if file == "gone, through a link":
        if os.name == "nt":
            pytest.skip("a link needs a privilege on Windows")
        (tmp_path / "link.db").symlink_to(store)
        monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "link.db"))
    before, beside = _everything(store.parent), sorted(os.listdir(tmp_path))
    with pytest.raises(RuntimeError) as refused:
        await database.get_db()
    assert f"{left} is there" in str(refused.value) and database.DB_PATH in str(refused.value)
    assert ("is an empty file" if file == "empty" else "is not there") in str(refused.value)
    assert "Put the store's file back beside it, or move the -wal file away" in str(refused.value)
    assert _everything(store.parent) == before and sorted(os.listdir(tmp_path)) == beside
    # The file put back, nothing was lost.
    (tmp_path / "moved.db").replace(store)
    with contextlib.closing(sqlite3.connect(store)) as conn:
        assert conn.execute("SELECT content FROM kept").fetchall() == [("only in the -wal",)]


def test_what_is_left_is_looked_for_by_a_relative_name_and_not_for_a_store_in_memory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.db-wal").write_bytes(b"commits")
    with pytest.raises(RuntimeError, match="a.db is not there"):
        database._refuse_to_lose_a_wal("a.db")
    # Nothing on the disk is that store's.
    monkeypatch.setattr(database, "_size", lambda path: 7 if path.endswith("-wal") else 0)
    database._refuse_to_lose_a_wal(_spelled(":memory:"))


@pytest.mark.asyncio
async def test_a_store_whose_process_was_killed_opens_with_what_its_wal_holds(store):
    _killed_store(store)
    try:
        db = await database.get_db()
        assert await db.execute_fetchall("SELECT content FROM kept") == [("only in the -wal",)]
    finally:
        await database.close_db()


@pytest.mark.asyncio
@pytest.mark.parametrize("left", ["a.db-wal of no bytes", "a.db-journal"])
async def test_what_a_store_that_is_being_made_has_beside_it_does_not_stop_a_start(store, left):
    if left == "a.db-journal":
        store.with_name("a.db-journal").write_bytes(b"another process makes the store")
    else:
        store.with_name("a.db-wal").touch()
    try:
        assert await _count(await database.get_db()) == 0
    finally:
        await database.close_db()


def test_the_reason_reaches_the_client(tmp_path, monkeypatch):
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path / "services"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(service.SETTING_PREFIXES)}
    env |= {
        # For the service that is started too: it would use the user's own folder.
        "CPERSONA_SERVICE_DIR": str(tmp_path / "services"),
        "CPERSONA_DB_PATH": str(tmp_path / "s" / "a.db"),
        "CPERSONA_DASHBOARD_STORES_PATH": str(tmp_path / "stores.json"),
        "EMBEDDING_MODE": "none",
        "CPERSONA_UPDATE_CHECK": "false",
    }
    (tmp_path / "s").mkdir()
    (tmp_path / "s" / "a.db-wal").write_bytes(b"commits")
    try:
        with pytest.raises(service.ServiceError) as refused:
            service.ensure(env)
    finally:
        service.stop()
    assert "did not start" in str(refused.value) and "a.db-wal is there, but" in str(refused.value)
    assert "Put the store's file back beside it" in str(refused.value)
    assert _everything(tmp_path / "s") == {"a.db-wal": b"commits"}
