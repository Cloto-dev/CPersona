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
    """The finder's clock, set by the test, and moved on by each wait."""

    def __init__(self, now: list):
        self.now = now

    def monotonic(self) -> float:
        return self.now[0]

    def sleep(self, seconds: float) -> None:
        self.now[0] += seconds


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

    finder = _finder(tmp_path, start=start, backoff=(30.0, 60.0, 120.0))
    waits = []
    for _ in range(4):
        assert not finder.find()
        waits.append(finder._retry_at - now[0])
    assert waits == [30.0, 60.0, 120.0, 120.0]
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


def test_a_service_another_client_started_is_used_without_the_wait(tmp_path, monkeypatch):
    now, started, taken = [1000.0], [], []
    monkeypatch.setattr(resident_client, "time", _Clock(now))
    record = str(tmp_path / "svc" / "service.json")

    def accept(found):
        taken.append(found["token"])
        return found["token"] == "good"

    finder = _finder(tmp_path, start=lambda: started.append(1) or _Child(False), accept=accept)

    def seek():
        finder.seek()
        _wait_until(lambda: not finder.looking(), "the look to end")

    assert not finder.find()
    waits_until = finder._retry_at
    seek()
    assert started == [1] and not finder.unseen()
    # One that has ended by the time it is looked at: none is started in its place before
    # the wait is over, or two clients would start one after the other without a pause.
    resident.write_record(record, {"port": 1, "pid": 1, "token": "gone"})
    assert finder.unseen()
    seek()
    seek()
    assert taken == ["gone"] and started == [1]
    assert finder.state() == ("failed", "it ended") and finder._retry_at == waits_until and finder._failures == 1
    resident.write_record(record, {"port": 2, "pid": 1, "token": "good"})
    assert finder.unseen()
    seek()
    assert finder.state() == ("in_use", None) and not finder.unseen() and started == [1]


def test_a_record_that_cannot_be_read_does_not_end_the_wait(tmp_path):
    finder = _finder(tmp_path)
    assert not finder.find()
    (tmp_path / "svc" / "service.json").write_text("not json")
    finder.seek()
    assert not finder.unseen() and not finder.looking(), "every request would look again"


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


def test_a_look_gives_up_after_a_minute(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(resident_client, "time", _Clock(now))
    held = resident.hold_liveness(str(tmp_path / "svc" / "service.alive"))
    try:
        assert not _finder(tmp_path).find()
    finally:
        os.close(held)
    assert now[0] == pytest.approx(1060.0, abs=0.1)


def test_a_service_that_ends_while_it_is_waited_for_is_replaced(tmp_path):
    alive = str(tmp_path / "svc" / "service.alive")
    started = []

    def start():
        started.append(threading.current_thread().daemon)
        resident.write_record(str(tmp_path / "svc" / "service.json"), {"port": 2, "pid": 1, "token": "new"})
        return _Child()

    held = resident.hold_liveness(alive)
    finder = _finder(tmp_path, start=start)
    finder.seek()
    time.sleep(0.2)
    assert started == [] and finder.state() == ("starting", None)
    os.close(held)
    _wait_until(lambda: finder.state()[0] == "in_use", "the next one")
    assert started == [True], "a process that ends would wait for the service to come up"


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


def test_a_client_waits_for_the_look_of_another(tmp_path, monkeypatch):
    # One that holds the start lock lets go of it when its own look has ended, a little
    # after START_SECS at the latest. A shorter wait gives up on a service that comes up.
    waits = []
    lock = resident.start_lock

    def start_lock(path, seconds):
        waits.append(seconds)
        return lock(path, seconds)

    monkeypatch.setattr(resident_client.resident, "start_lock", start_lock)
    assert not _finder(tmp_path).find()
    assert waits == [2 * resident_client.START_SECS] == [120.0]


def test_a_record_that_cannot_be_read_is_part_of_the_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(resident_client, "START_SECS", 0.1)
    held = resident.hold_liveness(str(tmp_path / "svc" / "service.alive"))
    try:
        finder = _finder(tmp_path)
        assert not finder.find()
        assert finder.state()[1].endswith("did not answer within 0 seconds")
        (tmp_path / "svc" / "service.json").write_text("not json")
        assert not finder.find()
        why = str(resident_client.Finder._recorded(finder)[1])
        assert why and finder.state()[1].endswith(f"did not answer within 0 seconds ({why})")
    finally:
        os.close(held)


def test_a_look_that_only_looks_starts_nothing(tmp_path):
    started = []
    finder = _finder(tmp_path, start=lambda: started.append(1))
    assert not finder.find(start=False)
    assert started == [] and finder.state() == ("failed", "it is not running")


def test_an_error_in_a_look_is_a_reason_and_not_a_look_that_never_ends(tmp_path, caplog):
    def start():
        raise ZeroDivisionError("unforeseen")

    finder = _finder(tmp_path, start=start)
    assert not finder.find()
    assert finder.state() == ("failed", "ZeroDivisionError: unforeseen")
    assert "the service is not available: ZeroDivisionError: unforeseen (tried again after 30 s)" in caplog.text


def test_a_thread_the_system_refuses_is_a_reason(tmp_path, monkeypatch):
    finder = _finder(tmp_path)

    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(resident_client.threading.Thread, "start", refuse)
    finder.seek()
    assert finder.state() == ("failed", "it could not be looked for: can't start new thread")


def test_a_closed_finder_begins_no_look_and_ends_the_one_under_way(tmp_path, caplog):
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
    assert caplog.text == "", "a process that stops has nothing to warn of"


def test_a_refused_service_is_neither_looked_for_nor_reported_as_failed(tmp_path):
    refused = ["not agreed"]
    started = []
    finder = _finder(tmp_path, start=lambda: started.append(1), refuse=lambda: refused[0])
    finder.seek()
    assert not finder._looking and finder.state() == ("refused", "not agreed")
    assert finder.why() == "the service is not available: not agreed"
    assert not finder.find() and started == []


def test_a_refusal_ends_the_failures_before_it(tmp_path):
    refused, started = [None], []
    finder = _finder(tmp_path, start=lambda: started.append(1) or _Child(False), refuse=lambda: refused[0])
    assert not finder.find() and not finder.find()
    assert finder.state() == ("failed", "it ended") and finder._retry_at > time.monotonic() + 50
    refused[0] = "stopped by the user"
    assert finder.state() == ("refused", "stopped by the user")
    refused[0] = None
    assert finder.state() == ("idle", None)
    finder.seek()  # at once, and the next wait is the first one again
    _wait_until(lambda: finder.state()[0] == "failed", "the look to fail")
    assert len(started) == 3 and finder._failures == 1


def test_a_service_lost_to_a_refusal_has_not_failed(tmp_path):
    refused = [None]
    os.makedirs(tmp_path / "svc", mode=0o700)
    finder = _finder(tmp_path, refuse=lambda: refused[0])
    for n in range(3):
        refused[0] = None
        resident.write_record(str(tmp_path / "svc" / "service.json"), {"port": 1, "pid": 1, "token": f"t{n}"})
        assert finder.find()
        found = finder.endpoint()
        refused[0] = "stopped by the user"
        finder.lost(found)
    refused[0] = None
    assert finder._fruitless == 0 and finder.state() == ("idle", None)


def test_a_lost_service_is_forgotten_only_if_it_is_the_one_known(tmp_path):
    record = {"port": 1, "pid": 1, "token": "t"}
    os.makedirs(tmp_path / "svc", mode=0o700)
    resident.write_record(str(tmp_path / "svc" / "service.json"), record)
    finder = _finder(tmp_path)
    assert finder.find()
    found = finder.endpoint()
    finder.lost(resident_client.Endpoint(1, "another"))
    assert finder.endpoint() == found
    # One that was found twice is one service, whichever of the two a request went to.
    finder.lost(resident_client.Endpoint(1, "t"))
    assert finder.endpoint() is None and finder.state() == ("idle", None)


@pytest.mark.parametrize("port, token", [(1, "t"), (3, "t"), (2, "s"), (2, "u")])
def test_a_record_with_another_port_or_token_is_of_another_service(tmp_path, port, token):
    path = str(tmp_path / "svc" / "service.json")
    os.makedirs(tmp_path / "svc", mode=0o700)
    resident.write_record(path, {"port": 2, "pid": 1, "token": "t"})
    finder = _finder(tmp_path)
    assert finder.find() and finder.endpoint() is not None
    resident.write_record(path, {"port": port, "pid": 1, "token": token})
    assert finder.endpoint() is None


def test_a_record_that_can_no_longer_be_read_names_no_service(tmp_path):
    path = tmp_path / "svc" / "service.json"
    os.makedirs(tmp_path / "svc", mode=0o700)
    resident.write_record(str(path), {"port": 2, "pid": 1, "token": "t"})
    finder = _finder(tmp_path)
    assert finder.find()
    path.write_text("not json")
    assert finder.endpoint() is None and finder.state() == ("idle", None)


def test_a_look_a_caller_waits_for_is_a_look_too(tmp_path):
    # Another thread's request asks for the state, and for a look, while it is under way.
    seen = []

    def accept(record):
        seen.append(finder.state())
        finder.seek()
        return True

    os.makedirs(tmp_path / "svc", mode=0o700)
    resident.write_record(str(tmp_path / "svc" / "service.json"), {"port": 2, "pid": 1, "token": "t"})
    finder = _finder(tmp_path, accept=accept)
    assert finder.find()
    assert seen == [("starting", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status, taken", [(200, True), (500, True), (503, False), (504, True)])
async def test_only_503_says_that_the_service_did_not_take_a_request(tmp_path, monkeypatch, status, taken):
    os.makedirs(tmp_path / "svc", mode=0o700)
    resident.write_record(str(tmp_path / "svc" / "service.json"), {"port": 2, "pid": 1, "token": "t"})
    finder = _finder(tmp_path)
    assert finder.find()
    monkeypatch.setattr(finder, "seek", lambda: None)
    monkeypatch.setattr(
        resident_client.service_proof,
        "AsyncProvingTransport",
        lambda token: httpx.MockTransport(lambda request: httpx.Response(status)),
    )
    transport = resident_client.ResidentTransport(finder)
    request = httpx.Request("GET", "http://any/")
    if taken:
        assert (await transport.handle_async_request(request)).status_code == status
        assert finder.endpoint() is not None
    else:
        with pytest.raises(httpx.ConnectError):
            await transport.handle_async_request(request)
        assert finder.endpoint() is None
    await transport.aclose()


class _Service:
    """A service that is another one, on another port, each time it is started."""

    def __init__(self, tmp_path):
        self.record = str(tmp_path / "svc" / "service.json")
        self.starts = 0

    def __call__(self):
        self.starts += 1
        resident.write_record(self.record, {"port": self.starts, "pid": 1, "token": f"t{self.starts}"})
        return _Child()

    def ends(self, finder):
        """It ends, and the next request does not reach it."""
        there = finder.endpoint()
        os.remove(self.record)
        finder.lost(there)


def test_a_service_that_ends_before_it_has_worked_is_started_ever_more_rarely(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(resident_client, "time", _Clock(now))
    service = _Service(tmp_path)
    finder = _finder(tmp_path, start=service, backoff=(30.0, 60.0, 120.0))
    waits, told = [], []
    for _ in range(5):
        assert finder.find(), "each of them answers the look"
        told.append(finder.state()[0])
        service.ends(finder)
        waits.append(max(0.0, finder._retry_at - now[0]))
        told.append(finder.state()[0])
        now[0] += waits[-1]
    # Anything may have ended the first one.
    assert waits == [0.0, 30.0, 60.0, 120.0, 120.0]
    assert told == ["in_use", "idle", "in_use"] + ["failed"] * 7
    assert finder.state()[1] == "the last 5 that were found ended, or stopped answering, before they had done any work"
    assert finder.find() and finder.state()[0] == "failed", "finding one more says nothing about the next request"
    finder.worked(finder.endpoint())
    assert finder.state() == ("in_use", None)


def test_a_failure_is_told_until_it_has_ended_and_not_only_between_the_looks(tmp_path, monkeypatch):
    # One that holds its lock and does not answer: nothing is being started, however often
    # it is looked for.
    seen = []

    class Clock(_Clock):
        def sleep(self, seconds):
            seen.append((finder.state(), finder.why()))
            super().sleep(seconds)

    def during_the_look() -> set:
        seen.clear()
        finder.find()
        return set(seen)

    monkeypatch.setattr(resident_client, "time", Clock([1000.0]))
    service = _Service(tmp_path)
    finder = _finder(tmp_path, start=service)
    held = resident.hold_liveness(str(tmp_path / "svc" / "service.alive"))
    why = "one is running and did not answer within 60 seconds"
    try:
        # Before the first failure nobody can tell it from one that is slow to start.
        assert during_the_look() == {(("starting", None), "the service is starting")}
        for _ in range(2):
            assert during_the_look() == {(("failed", why), f"the service is not available: {why}")}
    finally:
        os.close(held)
    assert finder.find() and finder.state() == ("in_use", None)
    # Finding one has ended that failure.
    service.ends(finder)
    held = resident.hold_liveness(str(tmp_path / "svc" / "service.alive"))
    try:
        assert during_the_look() == {(("starting", None), "the service is starting")}
    finally:
        os.close(held)


def test_the_reason_is_of_the_last_failure_whichever_kind_it_was(tmp_path, monkeypatch):
    monkeypatch.setattr(resident_client, "time", _Clock([1000.0]))
    service, starts = _Service(tmp_path), [True]
    during = []

    def start():
        during.append(finder.state())
        return service() if starts[0] else _Child(False)

    finder = _finder(tmp_path, start=start)
    for _ in range(2):
        assert finder.find()
        service.ends(finder)
    ended = "the last 2 that were found ended, or stopped answering, before they had done any work"
    assert finder.state() == ("failed", ended)
    # The next one cannot start at all, and its reason names the thing to repair.
    starts[0] = False
    assert not finder.find() and finder.state() == ("failed", "it ended")
    # One is found again. That ends the failure to find one, and not the other.
    starts[0] = True
    assert finder.find() and finder.state() == ("failed", ended)
    assert during == [("starting", None)] * 2 + [("failed", ended), ("failed", "it ended")]
    finder.worked(finder.endpoint())
    assert finder.state() == ("in_use", None)


def test_a_service_that_has_worked_is_replaced_at_once_each_time(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(resident_client, "time", _Clock(now))
    service = _Service(tmp_path)
    finder = _finder(tmp_path, start=service)
    for works in (False, True, True, True, False):
        assert finder.find()
        if works:
            finder.worked(finder.endpoint())
        service.ends(finder)
        assert finder._retry_at <= now[0] and finder.state() == ("idle", None)
    # What an earlier one did says nothing for the one that is lost now.
    assert finder.find()
    service.ends(finder)
    assert finder._retry_at == now[0] + 30.0 and service.starts == 6


def test_a_service_that_has_worked_and_is_found_again_has_worked(tmp_path):
    service = _Service(tmp_path)
    finder = _finder(tmp_path, start=service)
    assert finder.find()
    service.ends(finder)
    assert finder.find()
    finder.worked(finder.endpoint())
    assert finder.find() and service.starts == 2
    service.ends(finder)
    assert finder.find()
    service.ends(finder)
    assert finder.state() == ("idle", None), "the end of one that had worked was counted"


def test_a_service_lost_twice_is_one_loss(tmp_path):
    # Two requests were on their way to it when it ended.
    finder = _finder(tmp_path, start=_Service(tmp_path))
    assert finder.find()
    gone = finder.endpoint()
    finder.lost(gone)
    finder.lost(gone)
    assert finder._retry_at == 0.0 and finder.state() == ("idle", None)


class _Connections(httpx.MockTransport):
    """Stands in for the proven connections to one service."""

    def __init__(self, response):
        super().__init__(lambda request: response)
        self.closed = False

    async def aclose(self):
        self.closed = True


class _Body(httpx.AsyncByteStream):
    closed = False

    async def __aiter__(self):
        yield b"{}"

    async def aclose(self):
        self.closed = True


def _connected(tmp_path, monkeypatch, *responses):
    """A transport whose finder has found a service, and what it opens for each one."""
    opened = []

    def connections(token):
        opened.append(_Connections(responses[len(opened)]))
        return opened[-1]

    monkeypatch.setattr(resident_client.service_proof, "AsyncProvingTransport", connections)
    service = _Service(tmp_path)
    finder = _finder(tmp_path, start=service)
    assert finder.find()
    # In place of a look: the service that did not take the request has ended.
    monkeypatch.setattr(finder, "seek", lambda: os.remove(service.record))
    return resident_client.ResidentTransport(finder), opened


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, status, work",
    [("POST", 200, True), ("DELETE", 200, True), ("GET", 200, False), ("POST", 500, False), ("POST", 413, False)],
)
async def test_work_is_what_was_asked_for_and_done(tmp_path, monkeypatch, method, status, work):
    # A service short of memory says which model it runs, and ends at the first text.
    transport, _ = _connected(tmp_path, monkeypatch, httpx.Response(status))
    did = []
    monkeypatch.setattr(transport.finder, "worked", did.append)
    await transport.handle_async_request(httpx.Request(method, "http://any/"))
    assert did == [transport.finder.endpoint()] * work


@pytest.mark.asyncio
async def test_what_is_no_longer_used_is_closed(tmp_path, monkeypatch):
    refusal = _Body()
    transport, opened = _connected(tmp_path, monkeypatch, httpx.Response(503, stream=refusal), httpx.Response(200))
    with pytest.raises(httpx.ConnectError):
        await transport.handle_async_request(httpx.Request("POST", "http://any/"))
    assert refusal.closed, "the connection of an answer that is not read stays taken"
    assert transport.finder.find()
    await transport.handle_async_request(httpx.Request("POST", "http://any/"))
    assert [c.closed for c in opened] == [True, False], "the connections to a service that was replaced stay open"
    await transport.aclose()
    assert opened[1].closed and transport.finder._closed


@pytest.mark.parametrize(
    "home, text, told",
    [
        ("/home/ann", "[Errno 2] No such file: '/home/ann/.cache/uv/python'", "[Errno 2] No such file: '~/.cache/uv/python'"),
        # As an OSError gives a path on Windows, and as a program there prints it.
        ("C:\\Users\\ann", r"not found: 'C:\\Users\\ann\\uv', C:\Users\ann\log", r"not found: '~\\uv', ~\log"),
        ("/", "/usr/bin/python: not found", "/usr/bin/python: not found"),
    ],
)
def test_a_reason_does_not_name_the_home_directory(tmp_path, monkeypatch, home, text, told):
    monkeypatch.setattr(resident_client.os.path, "expanduser", lambda path: home)
    if "\\" in home:
        import ntpath

        monkeypatch.setattr(resident_client.os.path, "dirname", ntpath.dirname)
    assert resident_client.without_home(text) == told


def test_every_reason_of_a_look_leaves_out_the_home_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(resident_client, "START_SECS", 0.1)

    def start():
        raise FileNotFoundError(2, "No such file or directory", str(tmp_path / "venv" / "python"))

    finder = _finder(tmp_path, start=start)
    assert not finder.find()
    assert finder.state()[1] == "FileNotFoundError: [Errno 2] No such file or directory: '~/venv/python'"
    held = resident.hold_liveness(str(tmp_path / "svc" / "service.alive"))
    try:
        (tmp_path / "svc" / "service.json").write_text("not json")
        assert not finder.find()
    finally:
        os.close(held)
    assert "~/svc/service.json" in finder.state()[1] and str(tmp_path) not in finder.why()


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
