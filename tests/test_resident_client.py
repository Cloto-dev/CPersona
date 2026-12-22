"""The rules a resident service is found and started by (_vendored_mcp_common/resident_client.py),
with stand-ins for the service itself. A real process is found, started and lost in
test_embedding_service.py."""

import os
import threading
import time

import httpx
import pytest

from cpersona._vendored_mcp_common import resident, resident_client
from cpersona._vendored_mcp_common.resident_client import Finder


def _wait_until(done, what: str, seconds: float = 15.0) -> None:
    give_up = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < give_up, f"waited {seconds} s for {what}"
        time.sleep(0.02)


class _Clock:
    """The finder's clock, set by the test."""

    sleep = staticmethod(time.sleep)

    def __init__(self, now: list):
        self.monotonic = lambda: now[0]


class _Child:
    def __init__(self, alive=True):
        self._alive = alive

    def alive(self):
        return self._alive

    def why(self):
        return "it ended"


def _finder(tmp_path, **parts) -> Finder:
    parts = {"start": lambda: _Child(False), "accept": lambda record: True, "backoff": (30.0, 60.0), **parts}
    return Finder(str(tmp_path / "svc"), "service", label="the service", **parts)


def test_the_wait_grows_with_each_failure_and_starts_again_after_a_success(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(resident_client, "time", _Clock(now))
    good = [False]

    def start():
        if good[0]:
            resident.write_record(str(tmp_path / "svc" / "service.json"), {"port": 1, "pid": 1, "token": "t"})
            return _Child()
        return _Child(False)

    finder = _finder(tmp_path, start=start)
    waits = []
    for _ in range(3):
        assert not finder.find()
        waits.append(finder._retry_at - now[0])
    assert waits == [30.0, 60.0, 60.0]
    good[0] = True
    assert finder.find() and finder.state() == ("in_use", None)
    os.remove(tmp_path / "svc" / "service.json")
    good[0] = False
    assert not finder.find()
    assert finder._retry_at - now[0] == 30.0


def test_a_look_begins_only_once_the_wait_has_passed(tmp_path, monkeypatch):
    now, looks = [1000.0], []
    monkeypatch.setattr(resident_client, "time", _Clock(now))
    finder = _finder(tmp_path)
    monkeypatch.setattr(finder, "_look", lambda start: looks.append(start))
    finder._ended(None, "why")
    finder.seek()
    now[0] += 29.9
    finder.seek()
    assert looks == []
    now[0] += 0.1
    finder.seek()
    _wait_until(lambda: looks == [True], "the look")
    finder.seek()
    assert looks == [True], "a second look began while the first was under way"


def test_nothing_is_started_while_a_service_runs_that_does_not_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(resident_client, "START_SECS", 0.2)
    started = []
    finder = _finder(tmp_path, start=lambda: started.append(1), accept=lambda record: False)
    held = resident.hold_liveness(str(tmp_path / "svc" / "service.alive"))
    try:
        assert not finder.find()
        assert finder.state()[0] == "failed" and "did not answer within" in finder.state()[1]
    finally:
        os.close(held)
    assert started == []


def test_a_service_that_ends_while_it_is_waited_for_is_replaced(tmp_path):
    alive = str(tmp_path / "svc" / "service.alive")
    started = []

    def start():
        started.append(1)
        resident.write_record(str(tmp_path / "svc" / "service.json"), {"port": 2, "pid": 1, "token": "new"})
        return _Child()

    held = resident.hold_liveness(alive)
    finder = _finder(tmp_path, start=start)
    finder.seek()
    time.sleep(0.2)
    assert started == [] and finder.state() == ("starting", None)
    os.close(held)
    _wait_until(lambda: finder.state()[0] == "in_use", "the next one")
    assert started == [1]


def test_the_record_of_an_ended_service_is_not_taken_for_the_one_started(tmp_path):
    record = str(tmp_path / "svc" / "service.json")
    os.makedirs(tmp_path / "svc", mode=0o700)
    resident.write_record(record, {"port": 1, "pid": 1, "token": "old"})
    asked = []

    def accept(found):
        asked.append(found["token"])
        return len(asked) > 1  # what is on the old port now proves nothing the first time

    def start():
        threading.Timer(0.3, resident.write_record, (record, {"port": 2, "pid": 1, "token": "new"})).start()
        return _Child()

    finder = _finder(tmp_path, start=start, accept=accept)
    assert finder.find()
    assert asked == ["old", "new"]


def test_a_look_that_only_looks_starts_nothing(tmp_path):
    started = []
    finder = _finder(tmp_path, start=lambda: started.append(1))
    assert not finder.find(start=False)
    assert started == [] and finder.state() == ("failed", "it is not running")


def test_an_error_in_a_look_is_a_reason_and_not_a_look_that_never_ends(tmp_path):
    def start():
        raise ZeroDivisionError("unforeseen")

    finder = _finder(tmp_path, start=start)
    assert not finder.find()
    assert finder.state() == ("failed", "ZeroDivisionError: unforeseen")


def test_a_thread_the_system_refuses_is_a_reason(tmp_path, monkeypatch):
    finder = _finder(tmp_path)

    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(resident_client.threading.Thread, "start", refuse)
    finder.seek()
    assert finder.state() == ("failed", "it could not be looked for: can't start new thread")


def test_a_closed_finder_begins_no_look_and_ends_the_one_under_way(tmp_path):
    held = resident.hold_liveness(str(tmp_path / "svc" / "service.alive"))
    finder = _finder(tmp_path)
    try:
        finder.seek()
        time.sleep(0.1)
        finder.close()
        _wait_until(lambda: finder.state()[0] == "failed", "the look to end")
    finally:
        os.close(held)
    finder._retry_at = 0.0
    finder.seek()
    assert finder.state() == ("failed", "this process is stopping")


def test_a_refused_service_is_neither_looked_for_nor_reported_as_failed(tmp_path):
    refused = ["not agreed"]
    started = []
    finder = _finder(tmp_path, start=lambda: started.append(1), refuse=lambda: refused[0])
    finder.seek()
    assert not finder._looking and finder.state() == ("refused", "not agreed")
    assert finder.why() == "the service is not available: not agreed"
    assert not finder.find() and started == []


def test_a_lost_service_is_forgotten_only_if_it_is_the_one_known(tmp_path):
    record = {"port": 1, "pid": 1, "token": "t"}
    os.makedirs(tmp_path / "svc", mode=0o700)
    resident.write_record(str(tmp_path / "svc" / "service.json"), record)
    finder = _finder(tmp_path)
    assert finder.find()
    found = finder.endpoint()
    finder.lost(resident_client.Endpoint(1, "another"))
    assert finder.endpoint() == found
    finder.lost(found)
    assert finder.endpoint() is None and finder.state() == ("idle", None)


@pytest.mark.asyncio
async def test_a_connection_is_given_two_seconds_whatever_the_request_allows(tmp_path, monkeypatch):
    sent = resident_client._addressed(
        httpx.Request("POST", "http://any/embed?x=1", json={"a": 1}, extensions={"timeout": {"connect": 30, "read": 30}}),
        resident_client.Endpoint(4321, "the-token"),
    )
    assert str(sent.url) == "http://127.0.0.1:4321/embed?x=1"
    assert sent.headers["Host"] == "127.0.0.1:4321" and sent.headers["Authorization"] == "Bearer the-token"
    assert sent.extensions["timeout"] == {"connect": 2.0, "read": 30}
    less = httpx.Request("GET", "http://any/", extensions={"timeout": {"connect": 0.5}})
    assert resident_client._addressed(less, resident_client.Endpoint(1, "t")).extensions["timeout"]["connect"] == 0.5
    never = httpx.Request("GET", "http://any/", extensions={"timeout": {"connect": None}})
    assert resident_client._addressed(never, resident_client.Endpoint(1, "t")).extensions["timeout"]["connect"] == 2.0
