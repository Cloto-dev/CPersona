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

    config.RRF_K = config.RRF_K + 1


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

    async def hold():
        async with database._write_lock:
            await asyncio.sleep(0.01)

    await asyncio.gather(hold(), hold())


@pytest.mark.asyncio
async def test_makes_the_write_lock_wait():
    from cpersona import database

    await _contend_on_the_write_lock()
    assert getattr(database._write_lock, "_loop", None) is not None


@pytest.mark.asyncio
async def test_waits_on_the_write_lock_on_another_loop():
    await _contend_on_the_write_lock()


def test_leaves_health_and_calibration_changed():
    from cpersona import health, vector

    health._consecutive_failures = 5
    vector._agent_thresholds["probe"] = 0.5
    vector._global_fused_gate = 0.25


def test_finds_health_and_calibration_fresh():
    from cpersona import health, vector

    assert health._consecutive_failures == 0
    assert vector._agent_thresholds == {}
    assert vector._global_fused_gate is None
