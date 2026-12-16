"""Probe tests that tests/test_suite_order_and_leaks.py runs in a child pytest.

The file name does not start with test_, so a normal run never collects these:
several of them leave shared state behind on purpose, to show that the suite's
guards in tests/conftest.py name them.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

import pytest


def _record(name: str) -> None:
    log = os.environ.get("CPERSONA_PROBE_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(name + "\n")


def test_order_1():
    _record("1")


def test_order_2():
    _record("2")


def test_order_3():
    _record("3")


def test_order_4():
    _record("4")


def test_order_5():
    _record("5")


def test_order_6():
    _record("6")


def test_leaves_an_environment_variable():
    os.environ["CPERSONA_PROBE_LEFT"] = "1"


def test_leaves_a_config_value():
    from cpersona import config

    _record(f"RRF_K={config.RRF_K}")
    config.RRF_K = config.RRF_K + 1


def test_finds_the_environment_as_it_was():
    assert "CPERSONA_PROBE_LEFT" not in os.environ


def test_records_the_config_value():
    from cpersona import config

    _record(f"RRF_K={config.RRF_K}")


def test_finds_no_task_queue_left():
    from cpersona import tasks

    assert type(tasks._task_queue) is not object


def test_changes_a_preset_variable():
    os.environ["CPERSONA_PROBE_PRESET"] = "after"


def test_deletes_a_preset_variable():
    del os.environ["CPERSONA_PROBE_GONE"]


def test_finds_the_preset_variables():
    assert os.environ.get("CPERSONA_PROBE_PRESET") == "before"
    assert os.environ.get("CPERSONA_PROBE_GONE") == "before"


def test_adds_a_config_attribute():
    from cpersona import config

    config.PROBE_ADDED = 1


def test_finds_no_added_config_attribute():
    from cpersona import config

    assert not hasattr(config, "PROBE_ADDED")


def test_deletes_a_config_value_that_is_none():
    from cpersona import config

    assert config.RECONSTRUCT_FORCED_BUDGET is None
    del config.RECONSTRUCT_FORCED_BUDGET


def test_finds_the_config_value_that_is_none():
    from cpersona import config

    assert hasattr(config, "RECONSTRUCT_FORCED_BUDGET")
    assert config.RECONSTRUCT_FORCED_BUDGET is None


def test_leaves_fts_switched():
    from cpersona import database

    database.FTS_ENABLED = not database.FTS_ENABLED


def test_leaves_boot_migrations_skipped():
    from cpersona import database

    database.SKIP_BOOT_MIGRATIONS = not database.SKIP_BOOT_MIGRATIONS


def _end_the_worker(db) -> None:
    """End the worker the way a closed loop does: a call whose answer cannot be delivered."""
    loop = asyncio.new_event_loop()
    future = loop.create_future()
    loop.close()
    db._tx.put_nowait((future, lambda: 1))
    worker = getattr(db, "_thread", db)  # before aiosqlite 0.22 the connection is the Thread
    worker.join(timeout=5)
    assert not worker.is_alive()


def test_leaves_a_dead_write_connection():
    from cpersona import database

    _end_the_worker(asyncio.run(database.get_db()))


def test_leaves_a_dead_writer_inside_a_write_transaction():
    from cpersona import database

    db = asyncio.run(database.get_db())
    asyncio.run(db.execute("BEGIN IMMEDIATE"))  # SQLite's write lock, held by this connection
    _end_the_worker(db)


def test_writes_after_a_dead_writer_held_the_lock():
    from cpersona import database

    async def write() -> None:
        db = await database.get_db()
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("ROLLBACK")

    asyncio.run(asyncio.wait_for(write(), 4))  # busy_timeout is 5 s: a held lock fails here


def test_leaves_the_writer_inside_a_write_transaction():
    from cpersona import database

    async def begin() -> None:
        db = await database.get_db()
        await db.execute("BEGIN IMMEDIATE")  # SQLite's write lock, on a connection that still answers

    asyncio.run(begin())


def test_writes_from_another_connection_after_the_writer_held_the_lock():
    import sqlite3

    from cpersona import database

    other = sqlite3.connect(database.DB_PATH, timeout=4, isolation_level=None)  # under busy_timeout's 5 s
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
    finally:
        other.close()


def test_leaves_a_writer_busy_for_a_closed_loop():
    import time

    from cpersona import database

    async def start_a_slow_call() -> None:
        db = await database.get_db()
        await db.create_function("probe_slow", 0, lambda: time.sleep(1.5) or 1)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(db.execute("SELECT probe_slow()"), 0.1)

    # The loop closes while the worker is still inside the slow call; the worker ends
    # only when it then tries to answer that loop.
    asyncio.run(start_a_slow_call())


def test_leaves_the_store_on_another_file(tmp_path):
    from cpersona import database

    async def reopen_elsewhere() -> None:
        await database.close_db()
        database.DB_PATH = str(tmp_path / "elsewhere.db")
        await database.get_db()

    asyncio.run(reopen_elsewhere())


def test_finds_the_store_on_its_own_file():
    from cpersona import database

    async def files() -> list[str]:
        writer = await database.get_db()
        reader = await database._get_read_db()
        return [os.path.realpath(row[2]) for db in (writer, reader)
                for row in await db.execute_fetchall("PRAGMA database_list") if row[1] == "main"]

    pinned = os.path.realpath(os.environ["CPERSONA_DB_PATH"])
    assert asyncio.run(files()) == [pinned, pinned]


def test_opens_the_store_after_a_dead_writer():
    from cpersona import database

    db = asyncio.run(asyncio.wait_for(database.get_db(), 5))
    assert database._serving(db)


@pytest.fixture(scope="module")
def caches_at_module_end():
    yield
    from cpersona import health, vector

    fresh = health._consecutive_failures == 0 and vector._agent_thresholds == {} and vector._calibration_purges == {}
    _record("caches-fresh" if fresh else "caches-left")


def test_leaves_caches_for_the_module_end(caches_at_module_end):
    from cpersona import health, vector

    health._consecutive_failures = 5
    vector._agent_thresholds["probe"] = 0.5
    vector._calibration_purges["probe"] = 1


def test_leaves_the_task_queue():
    from cpersona import tasks

    tasks._task_queue = object()


def test_restores_what_it_changes(monkeypatch):
    from cpersona import config

    monkeypatch.setenv("CPERSONA_PROBE_LEFT", "1")
    monkeypatch.setattr(config, "RRF_K", config.RRF_K + 1)


def test_pauses_persistence():
    from cpersona import session

    session._pauses["probe"] = datetime.now(timezone.utc)


def test_finds_no_pause():
    from cpersona import session

    assert session._pauses == {}


async def _contend_on_the_write_lock():
    from cpersona import database

    lock = database.write_lock()

    async def hold():
        async with lock:
            await asyncio.sleep(0.01)

    await asyncio.gather(hold(), hold())


@pytest.mark.asyncio
async def test_makes_the_write_lock_wait():
    from cpersona import database

    await _contend_on_the_write_lock()
    assert getattr(database.write_lock(), "_loop", None) is not None


@pytest.mark.asyncio
async def test_waits_on_the_write_lock_on_another_loop():
    await _contend_on_the_write_lock()


def test_leaves_health_and_calibration_changed():
    from cpersona import health, vector

    health._consecutive_failures = 5
    vector._agent_thresholds["probe"] = 0.5
    vector._global_fused_gate = 0.25
    vector._calibration_authority["agent_thresholds"].add("probe")
    vector._global_calibration_pending.add("global_fused_gate")
    vector._calibration_purges["probe"] = 1
    from cpersona import update_check

    update_check._notice_emitted = True
    update_check._told_sessions["probe"] = "2.0.0"


def test_finds_health_and_calibration_fresh():
    from cpersona import health, update_check, vector

    assert update_check._notice_emitted is False
    assert update_check._told_sessions == {}

    assert health._consecutive_failures == 0
    assert vector._agent_thresholds == {}
    assert vector._global_fused_gate is None
    assert vector._calibration_authority["agent_thresholds"] == set()
    assert vector._global_calibration_pending == set()
    assert vector._calibration_purges == {}


def test_commits_into_a_temporary_repository(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "f").write_text("x")
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "probe"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_reaches_a_loopback_stub_with_a_default_client():
    import http.server
    import threading

    import httpx

    class Stub(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"stub")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert httpx.get(f"http://127.0.0.1:{server.server_port}/", timeout=5).text == "stub"
    finally:
        server.shutdown()
        server.server_close()


def test_sees_no_proxy_and_no_git_redirect():
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "GIT_DIR"):
        assert name not in os.environ, name
    assert "127.0.0.1" in os.environ["NO_PROXY"].split(",")


def test_reads_no_global_git_config():
    import subprocess

    cp = subprocess.run(["git", "config", "--global", "--get", "probe.marker"], capture_output=True, text=True)
    assert cp.stdout.strip() == ""


def test_waits_on_a_future_nothing_resolves():
    async def waits_on_a_future_nothing_resolves():
        await asyncio.get_running_loop().create_future()

    asyncio.run(waits_on_a_future_nothing_resolves())


def test_runs_for_one_second_first():
    import time

    time.sleep(1.0)


def test_runs_for_one_second_second():
    import time

    time.sleep(1.0)


def test_runs_for_one_second_third():
    import time

    time.sleep(1.0)
