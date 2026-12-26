"""The database module across event loops, and its write connection's worker.

cpersona.database keeps its locks and its write connection at module level, so a
process that runs the store on one event loop after another (a script calling
asyncio.run() more than once, a host that closes the store and opens it again, a
test suite) meets them on a loop they were not made on. These tests drive that
with real loops, one asyncio.run() after another, inside a single test.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from cpersona import config, database, generation, server, tasks, vector


async def _contend_on_the_write_lock() -> None:
    lock = database.write_lock()

    async def hold():
        async with lock:
            await asyncio.sleep(0.01)

    await asyncio.gather(hold(), hold())


def test_a_lock_made_to_wait_on_one_loop_works_on_the_next():
    asyncio.run(_contend_on_the_write_lock())
    # Without the locks following the loop, the second loop's first contended
    # acquire raised "is bound to a different event loop".
    asyncio.run(_contend_on_the_write_lock())


def test_the_write_lock_can_be_fetched_outside_an_event_loop():
    # write_lock() is a plain function, so a caller may fetch it before any loop
    # runs. With no running loop there is nothing to follow: it hands out the
    # current lock rather than raising "no running event loop".
    lock = database.write_lock()
    assert isinstance(lock, asyncio.Lock)
    assert database.write_lock() is lock


def test_transactions_on_one_loop_after_another_both_commit():
    async def two_writers(tag: str) -> None:
        async def write(n: int) -> None:
            async with database.transaction() as db:
                await db.execute(
                    "INSERT INTO memories (agent_id, msg_id, content, source, timestamp) "
                    "VALUES (?, ?, ?, '{}', '2026-01-01T00:00:00+00:00')",
                    ("loop-agent", f"{tag}-{n}", f"{tag} {n}"),
                )
                await asyncio.sleep(0.01)

        await asyncio.gather(write(1), write(2))

    async def count() -> int:
        db = await database.get_db()
        rows = await db.execute_fetchall("SELECT COUNT(*) FROM memories WHERE agent_id = 'loop-agent'")
        return rows[0][0]

    async def clean() -> None:
        async with database.transaction() as db:
            await db.execute("DELETE FROM memories WHERE agent_id = 'loop-agent'")

    try:
        asyncio.run(two_writers("first"))
        asyncio.run(two_writers("second"))
        assert asyncio.run(count()) == 4
    finally:
        asyncio.run(clean())


def _bind_then_hold(loop, which: str):
    """On ``loop``: let the locks follow it, then take the named one and keep it."""

    async def take():
        database.write_lock()  # binds the locks to this loop
        lock = database.write_lock() if which == "write" else getattr(database, f"_{which}_lock")
        await lock.acquire()
        return lock

    return loop.run_until_complete(take())


async def _touch():
    return database.write_lock()


@pytest.mark.parametrize("which", ["write", "init", "read"])
def test_a_lock_still_held_by_an_open_loop_is_an_error(which):
    holder = asyncio.new_event_loop()
    lock = _bind_then_hold(holder, which)
    try:
        with pytest.raises(RuntimeError, match=f"database {which} lock is held by another event loop"):
            asyncio.run(_touch())
    finally:
        lock.release()
        holder.close()


@pytest.mark.parametrize("gone", ["closed", "collected"])
def test_a_write_lock_a_closed_loop_left_held_refuses_the_store_until_close_db(gone):
    import gc

    holder = asyncio.new_event_loop()
    _bind_then_hold(holder, "write")
    holder.close()
    if gone == "collected":
        del holder
        gc.collect()
    # That loop's writer never reached commit or rollback; a fresh lock would let
    # the next writer commit whatever it left on the shared connection.
    with pytest.raises(RuntimeError, match="call close_db"):
        asyncio.run(_touch())
    asyncio.run(database.close_db())

    async def take_again():
        async with database.write_lock():
            return True

    assert asyncio.run(asyncio.wait_for(take_again(), 5)) is True


@pytest.mark.parametrize("which", ["init", "read"])
def test_an_init_or_read_lock_a_closed_loop_left_held_is_replaced(which):
    holder = asyncio.new_event_loop()
    _bind_then_hold(holder, which)
    holder.close()  # its holder can never release it now
    asyncio.run(_touch())
    assert not getattr(database, f"_{which}_lock").locked()


def test_closing_the_store_on_its_own_loop_keeps_a_held_write_lock_held():
    # close_db() makes new locks only when their loop has closed. On the loop that
    # is still running, a writer that took the write lock before the close still
    # holds it, and the next writer waits for it instead of getting a fresh lock
    # beside it.
    async def scenario() -> list[str]:
        events: list[str] = []
        holding, release = asyncio.Event(), asyncio.Event()

        async def first() -> None:
            async with database.write_lock():
                events.append("first in")
                holding.set()
                await release.wait()
                events.append("first out")

        async def second() -> None:
            async with database.write_lock():
                events.append("second in")

        a = asyncio.create_task(first())
        await holding.wait()
        await database.close_db()
        b = asyncio.create_task(second())
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.wait_for(asyncio.gather(a, b), 5)
        return events

    assert asyncio.run(scenario()) == ["first in", "first out", "second in"]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_a_writer_a_closed_loop_abandoned_is_not_committed_by_the_next(tmp_path, monkeypatch):
    async def reopen():
        await database.close_db()
        monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "abandoned.db"))
        await database.get_db()

    async def insert(content):
        async with database.transaction() as db:
            await db.execute(
                "INSERT INTO memories (agent_id, content, timestamp) VALUES ('abandon-agent', ?, "
                "'2026-01-01T00:00:00+00:00')", (content,),
            )

    asyncio.run(reopen())
    holder = asyncio.new_event_loop()
    task = None

    async def half_written(started):
        async with database.transaction() as db:
            await db.execute(
                "INSERT INTO memories (agent_id, content, timestamp) VALUES ('abandon-agent', "
                "'first half', '2026-01-01T00:00:00+00:00')"
            )
            started.set()
            await asyncio.Event().wait()  # the second half never comes

    async def start():
        nonlocal task
        started = asyncio.Event()
        task = asyncio.get_running_loop().create_task(half_written(started))
        await started.wait()

    try:
        holder.run_until_complete(start())
        holder.close()  # closed with the transaction open; the task is not cancelled
        with pytest.raises(RuntimeError, match="call close_db"):
            asyncio.run(insert("unrelated"))
        asyncio.run(database.close_db())  # discards the abandoned statements
        asyncio.run(insert("after"))

        async def contents():
            db = await database.get_db()
            rows = await db.execute_fetchall(
                "SELECT content FROM memories WHERE agent_id = 'abandon-agent' ORDER BY id"
            )
            return [r[0] for r in rows]

        assert asyncio.run(contents()) == ["after"]
    finally:
        # Collect the abandoned coroutine here, under this test's warning filter:
        # its late rollback fails on the closed connection, which is harmless.
        import gc

        task = holder = None
        gc.collect()
        asyncio.run(database.close_db())


def _ask_for_a_closed_loop(conn, call) -> None:
    """Have ``conn``'s worker run ``call`` for a loop that has closed: it cannot deliver
    the answer, and ends (as tests/test_2618a2_bug923.py does for the readers)."""
    loop = asyncio.new_event_loop()
    future = loop.create_future()
    loop.close()
    conn._tx.put_nowait((future, call))


def _end_its_worker(conn) -> None:
    """End ``conn``'s worker the way a closed loop does."""
    _ask_for_a_closed_loop(conn, lambda: 1)
    conn._thread.join(timeout=5)
    assert not conn._thread.is_alive(), "the worker did not end; the test cannot stand for the defect"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # the worker ends on purpose
def test_a_write_connection_whose_worker_ended_is_an_error_not_a_hang(tmp_path, monkeypatch):
    async def open_on_its_own_file():
        await database.close_db()
        monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "dead-worker.db"))
        return await database.get_db()

    db = asyncio.run(open_on_its_own_file())
    try:
        _end_its_worker(db)

        for _ in range(2):  # and again: the dead writer is kept, never replaced by a second one
            with pytest.raises(RuntimeError, match="write connection stopped answering"):
                asyncio.run(asyncio.wait_for(database.get_db(), 5))
        assert database._db is db
    finally:
        # close_db() skips a connection with no worker (bug-923) and clears it.
        asyncio.run(database.close_db())


class _OldStyleConnection(threading.Thread):
    """The shape of an aiosqlite connection before 0.22: the connection is the Thread."""


def test_a_connection_that_is_itself_the_thread_is_checked_too():
    unstarted = _OldStyleConnection()
    assert not hasattr(unstarted, "_thread") or not isinstance(getattr(unstarted, "_thread", None), threading.Thread)
    assert database._serving(unstarted) is False

    release = threading.Event()
    running = _OldStyleConnection(target=release.wait)
    running.start()
    try:
        assert database._serving(running) is True
    finally:
        release.set()
        running.join(timeout=5)
    assert database._serving(running) is False


class _UnknownShapeConnection:
    """A connection whose worker cannot be found: it has no ``_thread`` and is not a Thread."""


def test_a_connection_whose_worker_cannot_be_found_counts_as_serving():
    # pyproject allows any aiosqlite below 1.0, so a later release may keep its
    # worker somewhere else. Reading such a connection as dead would make get_db()
    # refuse every call; it is kept instead, without the hang check, and never raises.
    assert database._serving(_UnknownShapeConnection()) is True


class _Client:
    closed = False

    async def initialize(self):
        pass

    async def close(self):
        self.closed = True


async def _drive_main_with_a_queue_that_fails_to_stop(monkeypatch, client):
    monkeypatch.setenv("CPERSONA_TRANSPORT", "streamable-http")
    monkeypatch.setenv("CPERSONA_AUTH_TOKEN", "t")

    async def stop_instead_of_serving():
        raise ValueError("stopped in place of serving")

    async def no_db():
        pass

    async def failing_stop(self):
        raise OSError("the queue would not stop")

    closed = []

    async def spy_close_db():
        # Closed all the same, on the loop that used it: main() has just abandoned the
        # startup calibration, whose read may still be running on a reader. Left cached
        # past this loop's end, that reader's worker ends when it answers, and the next
        # test to call the reader waits for ever.
        await database.close_db()
        closed.append(True)

    monkeypatch.setattr(server, "_run_http_server", stop_instead_of_serving)
    monkeypatch.setattr(server, "init_db", no_db)
    monkeypatch.setattr(server, "close_db", spy_close_db)
    monkeypatch.setattr(server, "install_mgp_validation_filter", lambda: None)
    monkeypatch.setattr(tasks.MemoryTaskQueue, "stop", failing_stop)

    async def no_identity_probe(_client=None):
        pass

    # main() builds its embedding client through this; hand it one to close.
    monkeypatch.setattr(vector, "build_embedding_client", lambda: client)
    monkeypatch.setattr(generation, "refresh", no_identity_probe)
    monkeypatch.setattr(server, "_log_vector_fallback_trade", lambda: None)
    # main() sets both; monkeypatch puts back what was there before the test.
    monkeypatch.setattr(tasks, "_task_queue", tasks._task_queue)
    monkeypatch.setattr(vector, "_embedding_client", vector._embedding_client)
    # So does the startup calibration, when it gets that far before main() abandons it.
    monkeypatch.setattr(config, "VECTOR_MIN_SIMILARITY", config.VECTOR_MIN_SIMILARITY)
    return closed


@pytest.mark.asyncio
async def test_shutdown_clears_the_queue_and_the_client_even_when_stopping_fails(monkeypatch):
    client = _Client()
    closed = await _drive_main_with_a_queue_that_fails_to_stop(monkeypatch, client)

    with pytest.raises(OSError, match="would not stop"):
        await server.main()

    assert tasks._task_queue is None, "a stopped queue was left for the next main() in this process"
    assert closed == [True], "close_db() was skipped because stopping the queue raised"
    assert vector._embedding_client is None and client.closed


_READERS = {
    "_get_read_db": ("_read_db", "_read_db_owner"),
    "_get_background_read_db": ("_bg_read_db", "_bg_read_db_owner"),
    "_get_side_read_db": ("_side_read_db", "_side_read_db_owner"),
}


async def _drop_the_reader(getter: str) -> None:
    cached, owner = _READERS[getter]
    conn = getattr(database, cached)
    if conn is not None and conn is not database._db:
        # Not close(), which waits for the worker's answer. The worker of a reader an
        # earlier test left behind may have ended with that test's loop, or be running
        # a call for it and about to end; its thread is over in either case.
        conn.stop()
        conn._thread.join(timeout=5)
        assert not conn._thread.is_alive(), "the reader's worker did not end"
    setattr(database, cached, None)
    setattr(database, owner, None)


@pytest.mark.parametrize("getter", sorted(_READERS))
def test_opening_a_reader_on_one_loop_after_another_works(getter):
    get = getattr(database, getter)

    async def two_openers():
        return await asyncio.gather(get(), get())

    asyncio.run(_drop_the_reader(getter))
    first = asyncio.run(two_openers())  # the second opener waits on the read lock
    if first[0] is database._db:
        pytest.skip("an in-memory database reads on the write connection")
    asyncio.run(_drop_the_reader(getter))
    try:
        # Without the read paths following the loop, this raised "is bound to a
        # different event loop" on the second opener's wait.
        second = asyncio.run(two_openers())
        assert second[0] is second[1]
    finally:
        asyncio.run(_drop_the_reader(getter))


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")  # the worker ends on purpose
@pytest.mark.parametrize("worker", ["ended", "running a call"])
@pytest.mark.parametrize("getter", sorted(_READERS))
def test_dropping_a_reader_a_closed_loop_left_returns(getter, worker):
    cached, owner = _READERS[getter]
    asyncio.run(_drop_the_reader(getter))
    reader = asyncio.run(getattr(database, getter)())
    if reader is database._db:
        pytest.skip("an in-memory database reads on the write connection")
    if worker == "ended":
        _end_its_worker(reader)
    else:
        # Alive when the drop begins, and ended by the answer it cannot deliver.
        answering = threading.Event()
        _ask_for_a_closed_loop(reader, lambda: answering.wait(5))
        threading.Timer(0.2, answering.set).start()
    # On a thread, and not under wait_for(): a close() that is cancelled waits for its
    # worker a second time, so the time limit would hang with it.
    dropping = threading.Thread(target=lambda: asyncio.run(_drop_the_reader(getter)), daemon=True)
    dropping.start()
    dropping.join(timeout=5)
    try:
        assert not dropping.is_alive(), "dropping a reader a closed loop left did not return"
        assert getattr(database, cached) is None and getattr(database, owner) is None
    finally:
        setattr(database, cached, None)
        setattr(database, owner, None)


def test_opening_the_write_connection_on_one_loop_after_another_works(tmp_path, monkeypatch):
    async def two_openers():
        return await asyncio.gather(database.get_db(), database.get_db())

    async def reopen_on(name):
        await database.close_db()
        monkeypatch.setattr(database, "DB_PATH", str(tmp_path / name))

    asyncio.run(reopen_on("first.db"))
    try:
        first = asyncio.run(two_openers())  # the second opener waits on the init lock
        asyncio.run(reopen_on("second.db"))
        # Without get_db() following the loop, this raised "is bound to a
        # different event loop" on the second opener's wait.
        second = asyncio.run(two_openers())
        assert second[0] is second[1] and second[0] is not first[0]
    finally:
        asyncio.run(database.close_db())


@pytest.mark.asyncio
async def test_shutdown_closes_the_client_even_when_closing_the_database_fails(monkeypatch):
    client = _Client()
    await _drive_main_with_a_queue_that_fails_to_stop(monkeypatch, client)

    async def plain_stop(self):
        pass

    async def failing_close_db():
        await database.close_db()  # as in the stand-in it replaces
        raise OSError("the database would not close")

    monkeypatch.setattr(tasks.MemoryTaskQueue, "stop", plain_stop)
    monkeypatch.setattr(server, "close_db", failing_close_db)

    with pytest.raises(OSError, match="would not close"):
        await server.main()

    assert tasks._task_queue is None
    assert vector._embedding_client is None and client.closed
