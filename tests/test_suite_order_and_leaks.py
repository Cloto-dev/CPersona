"""The suite's order switch and shared-state guards (tests/conftest.py).

Each case runs probe tests from tests/suite_probes.py (or
tests/suite_probe_env_at_import.py) in a child pytest, because the probes leave
state behind on purpose and the guards act at teardown and after collection,
which a test cannot observe from inside its own run.
"""

from __future__ import annotations

import importlib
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
           extra_env: dict | None = None, drop_env: tuple = ()) -> tuple[subprocess.CompletedProcess, list[str]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    log = tmp_path / "order.log"
    env = {k: v for k, v in os.environ.items() if k not in drop_env}
    env.update({"CPERSONA_TEST_ORDER": order, "CPERSONA_TEST_LEAKS": leaks, "CPERSONA_PROBE_LOG": str(log)})
    env.update(extra_env or {})
    cp = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-header", "-rfE", *node_ids],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=180,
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
    ],
)
def test_a_test_that_leaves_shared_state_is_named_and_errored(tmp_path, probe, named):
    cp, _ = _child(f"{PROBES}::{probe}", tmp_path=tmp_path)
    assert cp.returncode == pytest.ExitCode.TESTS_FAILED, cp.stdout
    assert f"ERROR {PROBES}::{probe}" in cp.stdout
    assert "changed shared state and did not put it back" in cp.stdout
    assert named in cp.stdout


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
                                              "CPERSONA_DASHBOARD_STORES_PATH")}
    root = tempfile.tempdir
    module = importlib.import_module("tests.conftest")
    importlib.reload(module)  # runs its top level again, as a second import does
    assert {k: os.environ.get(k) for k in pinned} == pinned
    assert tempfile.tempdir == root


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
