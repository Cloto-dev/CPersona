"""The suite's order switch and shared-state guards (tests/conftest.py).

Each case runs probe tests from tests/suite_probes.py (or
tests/suite_probe_env_at_import.py) in a child pytest, because the probes leave
state behind on purpose and the guards act at teardown and after collection,
which a test cannot observe from inside its own run.
"""

from __future__ import annotations

import importlib
import json
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PROBES = "tests/suite_probes.py"
ORDER = [f"{PROBES}::test_order_{i}" for i in range(1, 7)]


def _child(*node_ids: str, tmp_path: Path, order: str = "", leaks: str = "fail",
           extra_env: dict | None = None, drop_env: tuple = (), options: tuple = (),
           timeout: float = 180) -> tuple[subprocess.CompletedProcess, list[str]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "order.log"
    env = {k: v for k, v in os.environ.items() if k not in drop_env}
    env.update({"CPERSONA_TEST_ORDER": order, "CPERSONA_TEST_LEAKS": leaks, "CPERSONA_PROBE_LOG": str(log)})
    env.update(extra_env or {})
    cp = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-header", "-rfE", *options, *node_ids],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=timeout,
    )
    ran = log.read_text().split() if log.exists() else []
    return cp, ran


# --------------------------------------------------------------------------
# CPERSONA_TEST_ORDER
# --------------------------------------------------------------------------

def test_without_an_order_the_tests_run_as_collected(tmp_path):
    cp, ran = _child(*ORDER, tmp_path=tmp_path)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert ran == ["1", "2", "3", "4", "5", "6"]


def test_reverse_runs_the_tests_backwards(tmp_path):
    cp, ran = _child(*ORDER, tmp_path=tmp_path, order="reverse")
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert ran == ["6", "5", "4", "3", "2", "1"]


def test_a_seed_gives_the_same_shuffle_every_time(tmp_path):
    expected = ["1", "2", "3", "4", "5", "6"]
    random.Random("17").shuffle(expected)
    assert expected != ["1", "2", "3", "4", "5", "6"]  # the seed must actually move something
    first, ran = _child(*ORDER, tmp_path=tmp_path / "a", order="shuffle:17")
    again, ran_again = _child(*ORDER, tmp_path=tmp_path / "b", order="shuffle:17")
    assert first.returncode == again.returncode == 0, first.stdout + again.stdout
    assert ran == ran_again == expected


@pytest.mark.parametrize("order", ["sideways", "shuffle:", "shuffle"])
def test_an_order_the_switch_does_not_know_stops_the_run(tmp_path, order):
    cp, ran = _child(*ORDER, tmp_path=tmp_path, order=order)
    assert cp.returncode == pytest.ExitCode.USAGE_ERROR
    assert "CPERSONA_TEST_ORDER" in cp.stderr
    assert ran == []


# --------------------------------------------------------------------------
# State a test must put back
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "probe, named",
    [
        ("test_leaves_an_environment_variable", "os.environ: CPERSONA_PROBE_LEFT"),
        ("test_leaves_a_config_value", "config: RRF_K"),
        ("test_leaves_the_task_queue", "tasks._task_queue"),
        ("test_leaves_fts_switched", "database.FTS_ENABLED"),
        ("test_leaves_boot_migrations_skipped", "database.SKIP_BOOT_MIGRATIONS"),
        ("test_adds_a_config_attribute", "config: PROBE_ADDED"),
        ("test_deletes_a_config_value_that_is_none", "config: RECONSTRUCT_FORCED_BUDGET"),
    ],
)
def test_a_test_that_leaves_shared_state_is_named_and_errored(tmp_path, probe, named):
    cp, _ = _child(f"{PROBES}::{probe}", tmp_path=tmp_path)
    assert cp.returncode == pytest.ExitCode.TESTS_FAILED, cp.stdout
    assert f"ERROR {PROBES}::{probe}" in cp.stdout
    assert "changed shared state and did not put it back" in cp.stdout
    assert named in cp.stdout


@pytest.mark.parametrize("leaks", ["fail", "warn"])
def test_state_a_test_left_is_put_back_before_the_next_test(tmp_path, leaks):
    # (test, leaves state behind) in run order; each "finds" test checks what it left.
    sequence = [
        ("test_leaves_an_environment_variable", True),
        ("test_finds_the_environment_as_it_was", False),
        ("test_changes_a_preset_variable", True),
        ("test_deletes_a_preset_variable", True),
        ("test_finds_the_preset_variables", False),
        ("test_leaves_a_config_value", True),
        ("test_records_the_config_value", False),
        ("test_adds_a_config_attribute", True),
        ("test_finds_no_added_config_attribute", False),
        ("test_deletes_a_config_value_that_is_none", True),
        ("test_finds_the_config_value_that_is_none", False),
        ("test_leaves_the_task_queue", True),
        ("test_finds_no_task_queue_left", False),
    ]
    cp, ran = _child(
        *(f"{PROBES}::{name}" for name, _ in sequence), tmp_path=tmp_path, leaks=leaks,
        extra_env={"CPERSONA_PROBE_PRESET": "before", "CPERSONA_PROBE_GONE": "before"},
    )
    for name, leaves in sequence:
        assert f"FAILED {PROBES}::{name}" not in cp.stdout, cp.stdout
        if leaks == "fail" and leaves:
            assert f"ERROR {PROBES}::{name}" in cp.stdout, cp.stdout
    assert f"{len(sequence)} passed" in cp.stdout, cp.stdout
    read = [line for line in ran if line.startswith("RRF_K=")]
    assert len(read) == 2 and read[0] == read[1]  # read before the change, read by the next test


def test_a_test_that_leaves_a_dead_write_connection_is_named_and_the_next_opens_a_new_one(tmp_path):
    cp, _ = _child(
        f"{PROBES}::test_leaves_a_dead_write_connection", f"{PROBES}::test_opens_the_store_after_a_dead_writer",
        tmp_path=tmp_path,
    )
    assert cp.returncode == pytest.ExitCode.TESTS_FAILED, cp.stdout
    assert f"ERROR {PROBES}::test_leaves_a_dead_write_connection" in cp.stdout
    assert "write connection without its worker thread" in cp.stdout
    assert f"FAILED {PROBES}::test_opens_the_store_after_a_dead_writer" not in cp.stdout, cp.stdout
    assert "2 passed" in cp.stdout, cp.stdout


def test_a_dead_writer_inside_a_write_transaction_does_not_lock_out_the_next_test(tmp_path):
    # The dead connection holds SQLite's write lock until it is freed; the next test's
    # writer would otherwise wait out busy_timeout and fail "database is locked". On
    # Python 3.12 only a collection frees it, so this catches a cleanup that skips the
    # collection there; on 3.13 it is freed without one, which is why no catalog entry
    # removes the collection (the mutation proof runs on 3.13).
    cp, _ = _child(
        f"{PROBES}::test_leaves_a_dead_writer_inside_a_write_transaction",
        f"{PROBES}::test_writes_after_a_dead_writer_held_the_lock",
        tmp_path=tmp_path,
    )
    assert f"ERROR {PROBES}::test_leaves_a_dead_writer_inside_a_write_transaction" in cp.stdout, cp.stdout
    assert f"FAILED {PROBES}::test_writes_after_a_dead_writer_held_the_lock" not in cp.stdout, cp.stdout
    assert "2 passed" in cp.stdout, cp.stdout


def test_a_test_that_leaves_the_writer_inside_a_transaction_is_named_and_rolled_back(tmp_path):
    # The writer is shared by every test, so its open transaction would hold SQLite's
    # write lock into the next test, and a write from another connection there would
    # wait out busy_timeout and fail "database is locked". Writes on the same
    # connection never notice, which is why the suite's usual order hid it.
    cp, _ = _child(
        f"{PROBES}::test_leaves_the_writer_inside_a_write_transaction",
        f"{PROBES}::test_writes_from_another_connection_after_the_writer_held_the_lock",
        tmp_path=tmp_path,
    )
    assert f"ERROR {PROBES}::test_leaves_the_writer_inside_a_write_transaction" in cp.stdout, cp.stdout
    assert "left the shared write connection inside a transaction" in cp.stdout, cp.stdout
    assert (
        f"FAILED {PROBES}::test_writes_from_another_connection_after_the_writer_held_the_lock" not in cp.stdout
    ), cp.stdout
    assert "2 passed" in cp.stdout, cp.stdout


def test_a_writer_still_busy_for_a_closed_loop_is_charged_to_the_test_that_left_it(tmp_path):
    # Its worker is alive at the guard and ends after the cleanup has queued a call
    # behind the slow one; the bounded cleanup errors this test, not the next.
    cp, _ = _child(
        f"{PROBES}::test_leaves_a_writer_busy_for_a_closed_loop", f"{PROBES}::test_opens_the_store_after_a_dead_writer",
        tmp_path=tmp_path, extra_env={"CPERSONA_TEST_CLEANUP_SECONDS": "3"}, timeout=40,
    )
    assert f"ERROR {PROBES}::test_leaves_a_writer_busy_for_a_closed_loop" in cp.stdout, cp.stdout
    assert "did not answer within 3s" in cp.stdout, cp.stdout
    assert f"FAILED {PROBES}::test_opens_the_store_after_a_dead_writer" not in cp.stdout, cp.stdout
    assert f"ERROR {PROBES}::test_opens_the_store_after_a_dead_writer" not in cp.stdout, cp.stdout


def test_a_test_that_moves_the_database_is_named_and_the_next_test_is_on_the_pinned_file(tmp_path):
    # Putting the path back is not enough: the writer opened on the other file is
    # still cached, and the next test would write there while its readers open the
    # pinned file.
    cp, _ = _child(
        f"{PROBES}::test_leaves_the_store_on_another_file", f"{PROBES}::test_finds_the_store_on_its_own_file",
        tmp_path=tmp_path,
    )
    assert f"ERROR {PROBES}::test_leaves_the_store_on_another_file" in cp.stdout, cp.stdout
    assert "database.DB_PATH" in cp.stdout, cp.stdout
    assert f"FAILED {PROBES}::test_finds_the_store_on_its_own_file" not in cp.stdout, cp.stdout
    assert "2 passed" in cp.stdout, cp.stdout


def test_a_connection_close_db_leaves_open_is_closed_directly(monkeypatch):
    # The shared-connection cleanup closes every cached connection itself after
    # close_db(), so a close_db() that misses one cannot leave its non-daemon worker
    # thread running and hang the interpreter's exit.
    import asyncio

    from cpersona import database

    helpers = importlib.import_module("tests.conftest")
    reader = asyncio.run(database._get_background_read_db())

    async def close_nothing() -> None:
        return None

    try:
        monkeypatch.setattr(database, "close_db", close_nothing)
        helpers._close_shared_connections()
        assert reader._connection is None, "the reader close_db left open was not closed"
        assert database._bg_read_db is None
    finally:
        if reader._connection is not None:  # a cleanup that missed it must not leave its worker running
            asyncio.run(reader.close())


def test_with_the_guard_off_a_dead_write_connection_does_not_hang_the_run(tmp_path):
    # Nothing drops the dead writer here, so the fixtures that query the shared
    # connection after a test, and the session-end close, meet it. Each has to
    # skip or drop it: a call on a connection with no worker waits forever.
    cp, _ = _child(
        f"{PROBES}::test_leaves_a_dead_write_connection", f"{PROBES}::test_opens_the_store_after_a_dead_writer",
        tmp_path=tmp_path, leaks="off", timeout=40,
    )
    assert f"FAILED {PROBES}::test_opens_the_store_after_a_dead_writer" in cp.stdout, cp.stdout
    assert "write connection stopped answering" in cp.stdout, cp.stdout
    assert "1 failed, 1 passed" in cp.stdout, cp.stdout


def test_what_monkeypatch_undoes_is_not_a_leak(tmp_path):
    cp, _ = _child(f"{PROBES}::test_restores_what_it_changes", tmp_path=tmp_path)
    assert cp.returncode == 0, cp.stdout + cp.stderr


def test_warn_lists_the_test_and_does_not_fail(tmp_path):
    cp, _ = _child(f"{PROBES}::test_leaves_an_environment_variable", tmp_path=tmp_path, leaks="warn")
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "shared state left behind" in cp.stdout
    assert f"{PROBES}::test_leaves_an_environment_variable: os.environ: CPERSONA_PROBE_LEFT" in cp.stdout


def test_off_does_not_compare(tmp_path):
    cp, _ = _child(f"{PROBES}::test_leaves_an_environment_variable", tmp_path=tmp_path, leaks="off")
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "shared state left behind" not in cp.stdout


def test_an_unknown_leak_mode_stops_the_run(tmp_path):
    cp, _ = _child(f"{PROBES}::test_order_1", tmp_path=tmp_path, leaks="loud")
    assert cp.returncode != 0
    assert "CPERSONA_TEST_LEAKS" in cp.stdout + cp.stderr


def test_a_module_that_writes_the_environment_at_import_stops_the_run(tmp_path):
    cp, _ = _child("tests/suite_probe_env_at_import.py", tmp_path=tmp_path)
    assert cp.returncode == pytest.ExitCode.USAGE_ERROR
    assert "tests/suite_probe_env_at_import.py: CPERSONA_PROBE_AT_IMPORT" in cp.stderr


def test_under_warn_an_import_time_write_is_listed_and_the_run_goes_on(tmp_path):
    cp, _ = _child("tests/suite_probe_env_at_import.py", tmp_path=tmp_path, leaks="warn")
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "environment written at import" in cp.stdout
    assert "tests/suite_probe_env_at_import.py: CPERSONA_PROBE_AT_IMPORT" in cp.stdout


# --------------------------------------------------------------------------
# Caches the server changes as it works start fresh for every test
# --------------------------------------------------------------------------

def test_a_pause_one_test_left_is_gone_for_the_next(tmp_path):
    cp, _ = _child(f"{PROBES}::test_pauses_persistence", f"{PROBES}::test_finds_no_pause", tmp_path=tmp_path)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "2 passed" in cp.stdout



def test_health_and_calibration_one_test_left_are_fresh_for_the_next(tmp_path):
    cp, _ = _child(
        f"{PROBES}::test_leaves_health_and_calibration_changed", f"{PROBES}::test_finds_health_and_calibration_fresh",
        tmp_path=tmp_path,
    )
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "2 passed" in cp.stdout

@pytest.mark.parametrize("leaks", ["fail", "off"])
def test_caches_a_test_left_are_reset_after_it_as_well(tmp_path, leaks):
    # A module-scoped fixture tears down after the test's own teardown, so what it
    # finds is what the last test of a run leaves for the session's teardown.
    cp, ran = _child(f"{PROBES}::test_leaves_caches_for_the_module_end", tmp_path=tmp_path, leaks=leaks)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert ran == ["caches-fresh"]


def test_the_calibration_reset_reaches_every_calibration_value(monkeypatch):
    """vector.reset_calibration_for_tests() against a fresh interpreter's values.

    The names are found by their prefix, so a calibration value added to vector.py
    is dirtied here too, and the reset has to know it."""
    import re
    import types

    from cpersona import vector

    prefix = re.compile(r"^_(agent_|global_|fused_gate|calibration)")
    names = sorted(
        n for n, v in vars(vector).items()
        if prefix.match(n) and not callable(v) and not isinstance(v, types.ModuleType)
    )
    assert {"_agent_thresholds", "_global_fused_gate", "_calibration_authority",
            "_global_calibration_pending", "_calibration_purges"} <= set(names)
    fresh = subprocess.run(
        [sys.executable, "-c",
         "import json, sys; import cpersona.vector as v; "
         f"print(json.dumps({{n: repr(getattr(v, n)) for n in {names!r}}}))"],
        cwd=REPO, capture_output=True, text=True, check=True, timeout=60,
    ).stdout
    for name in names:
        value = getattr(vector, name)
        if isinstance(value, dict) and value and all(isinstance(x, set) for x in value.values()):
            for owned in value.values():
                owned.add("probe")
        elif isinstance(value, dict):
            value["probe"] = 1
        elif isinstance(value, set):
            value.add("probe")
        else:
            monkeypatch.setattr(vector, name, "probe")
    vector.reset_calibration_for_tests()
    assert {n: repr(getattr(vector, n)) for n in names} == json.loads(fresh)


def test_the_order_switch_reorders_after_other_plugins(request):
    conftest = os.path.join("tests", "conftest.py")
    impls = [
        impl for impl in request.config.pluginmanager.hook.pytest_collection_modifyitems.get_hookimpls()
        if str(getattr(impl.plugin, "__file__", "")).endswith(conftest)
    ]
    assert len(impls) == 1
    assert impls[0].trylast


def test_a_lock_one_test_made_wait_does_not_fail_the_next_loop(tmp_path):
    cp, _ = _child(
        f"{PROBES}::test_makes_the_write_lock_wait", f"{PROBES}::test_waits_on_the_write_lock_on_another_loop",
        tmp_path=tmp_path,
    )
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "2 passed" in cp.stdout


# --------------------------------------------------------------------------
# conftest's pins run once per process
# --------------------------------------------------------------------------

def test_importing_tests_conftest_again_moves_nothing():
    pinned = {k: os.environ.get(k) for k in ("TMPDIR", "CPERSONA_DB_PATH", "CPERSONA_SERVICE_DIR",
                                              "CPERSONA_DASHBOARD_STORES_PATH", "CPERSONA_UPDATE_CHECK")}
    root = tempfile.tempdir
    module = importlib.import_module("tests.conftest")
    importlib.reload(module)  # runs its top level again, as a second import does
    assert {k: os.environ.get(k) for k in pinned} == pinned
    assert tempfile.tempdir == root


def test_the_suite_runs_with_the_update_check_off():
    # server.main() would otherwise fetch pypi.org's index in the background; the
    # update check's own tests turn it on per test against a stub transport.
    from cpersona import config

    assert os.environ["CPERSONA_UPDATE_CHECK"] == "false"
    assert config.UPDATE_CHECK_ENABLED is False


# --------------------------------------------------------------------------
# The developer's shell does not reach git or httpx in the suite
# --------------------------------------------------------------------------

# This process's own conftest already set these; the child must start without
# them so that what it finds is its own conftest's doing.
_PINNED_BY_PARENT = ("NO_PROXY", "no_proxy", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "XDG_CONFIG_HOME")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def test_an_inherited_git_dir_does_not_receive_the_tests_commits(tmp_path):
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    _git("-C", str(decoy), "init", "-q")
    _git("-C", str(decoy), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "decoy")
    cp, _ = _child(f"{PROBES}::test_commits_into_a_temporary_repository", tmp_path=tmp_path / "run",
                   extra_env={"GIT_DIR": str(decoy / ".git")}, drop_env=_PINNED_BY_PARENT)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert _git("-C", str(decoy), "rev-list", "--count", "HEAD").strip() == "1"


def test_an_inherited_proxy_does_not_take_loopback_requests(tmp_path):
    # Port 9 (discard) is closed on a normal machine: a request sent to it fails.
    cp, _ = _child(f"{PROBES}::test_reaches_a_loopback_stub_with_a_default_client", tmp_path=tmp_path,
                   extra_env={"HTTP_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9"},
                   drop_env=_PINNED_BY_PARENT)
    assert cp.returncode == 0, cp.stdout + cp.stderr


def test_proxy_and_git_variables_are_cleared_and_loopback_is_exempt(tmp_path):
    cp, _ = _child(f"{PROBES}::test_sees_no_proxy_and_no_git_redirect", tmp_path=tmp_path,
                   extra_env={"HTTP_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
                              "GIT_DIR": str(tmp_path / "nowhere")},
                   drop_env=_PINNED_BY_PARENT)
    assert cp.returncode == 0, cp.stdout + cp.stderr


def test_the_developers_global_git_config_is_not_read(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text("[probe]\n\tmarker = from-the-developer\n")
    cp, _ = _child(f"{PROBES}::test_reads_no_global_git_config", tmp_path=tmp_path / "run",
                   extra_env={"HOME": str(home)}, drop_env=_PINNED_BY_PARENT)
    assert cp.returncode == 0, cp.stdout + cp.stderr


# --------------------------------------------------------------------------
# What a stuck test's event loops are waiting on
# --------------------------------------------------------------------------

_STUCK = f"{PROBES}::test_waits_on_a_future_nothing_resolves"
_ONE_SECOND = [f"{PROBES}::test_runs_for_one_second_{n}" for n in ("first", "second", "third")]


def test_a_test_stuck_in_an_event_loop_has_its_tasks_written_before_faulthandler_stops_it(tmp_path):
    # Asked at 3 s (three quarters of 4 s); faulthandler stops the process at 4 s.
    cp, _ = _child(_STUCK, tmp_path=tmp_path, timeout=60,
                   options=("-o", "faulthandler_timeout=4", "-o", "faulthandler_exit_on_timeout=true"))
    err = cp.stderr
    assert cp.returncode != 0, cp.stdout + err
    asked = err.find(f"--- {_STUCK} has run 3 s; asking 1 running event loop(s) for their tasks")
    tasks = err.find(f"--- tasks of the event loop running {_STUCK}:")
    stopped = err.find("Timeout (0:00:04)!")
    assert -1 < asked < tasks < stopped, err
    assert err.count("running event loop(s) for their tasks") == 1, err  # once per test
    written = err[tasks:stopped]
    # The task, what it waits on, and the frame it is suspended in.
    assert "wait_for=<Future pending" in written, written
    assert "in waits_on_a_future_nothing_resolves" in written, written
    assert "--- database state:" in written and "_read_lock: locked=False" in written, written


def test_tests_that_each_end_in_time_are_never_asked_for_their_tasks(tmp_path):
    # Three one-second tests with the question at 2.4 s: together they pass it,
    # each alone does not. The watch starts over with every test.
    cp, ran = _child(*_ONE_SECOND, tmp_path=tmp_path, timeout=60,
                     options=("-o", "faulthandler_timeout=3.2", "-o", "faulthandler_exit_on_timeout=true"))
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "running event loop(s) for their tasks" not in cp.stderr, cp.stderr


def test_without_faulthandler_timeout_no_test_is_asked_for_its_tasks(tmp_path):
    cp, _ = _child(_ONE_SECOND[0], tmp_path=tmp_path, timeout=60)
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "running event loop(s) for their tasks" not in cp.stderr, cp.stderr
