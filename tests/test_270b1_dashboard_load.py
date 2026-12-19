"""2.7.0b1: what the dashboard serves, and how much it computes at once.

bug-1026: the remote dashboard was mounted, and let past the bearer check, whenever
it was turned on, though without a usable public address nobody could open a
session on it. bug-1070: its heavy requests were computed as often as they were
asked, all at once. bug-1071: a few quick pictures pushed out the one that took
seconds to draw.
"""

import contextlib
import logging
import threading
import time

import pytest
import pytest_asyncio

from cpersona import config, database, server
from cpersona.dashboard import graph, web

TOKEN = "t" * 32


# --- bug-1026 ---------------------------------------------------------------------


@pytest_asyncio.fixture
async def store():
    await database.get_db()
    yield database.DB_PATH


@pytest.fixture
def build(monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(config, "DASHBOARD_SESSION_KEY", "key-for-tests")
    monkeypatch.setattr(config, "DASHBOARD", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", True)
    reached = []

    def app_at(address):
        monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", address)

        async def endpoint(scope, receive, send):
            reached.append(scope["path"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"mcp"})

        @contextlib.asynccontextmanager
        async def lifespan(_app):
            yield

        return server._build_http_app(TOKEN, endpoint, lifespan)

    return app_at, reached


async def _status(app, path, method="GET", headers=()):
    messages = []
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "https",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8402),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        messages.append(m)

    await app(scope, receive, send)
    return next(m for m in messages if m["type"] == "http.response.start")["status"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    ["", "http://memory.example.com", "https://someone@memory.example.com", "http://localhost:8402"],
)
async def test_bug_1026_without_a_usable_public_address_the_remote_dashboard_is_not_served(store, build, caplog, address):
    app_at, reached = build
    with caplog.at_level(logging.WARNING, logger="cpersona.server"):
        app = app_at(address)
    assert "The remote dashboard is not served: CPERSONA_DASHBOARD_PUBLIC_URL" in caplog.text
    # Nothing below the prefix is let past the bearer check, and no link is asked for.
    assert await _status(app, "/dashboard/") == 401
    assert await _status(app, "/dashboard/api/overview") == 401
    bearer = [("authorization", f"Bearer {TOKEN}")]
    assert await _status(app, "/api/v1/dashboard/link", "POST", bearer) == 404
    # The server still serves its tools, and the read API behind the bearer check.
    assert await _status(app, "/mcp", "POST", bearer) == 200
    assert await _status(app, "/api/v1/overview", headers=bearer) == 200
    assert reached == ["/mcp"]


@pytest.mark.asyncio
async def test_bug_1026_with_a_usable_public_address_it_is_served(build, caplog):
    app_at, _ = build
    with caplog.at_level(logging.WARNING, logger="cpersona.server"):
        app = app_at("https://memory.example.com")
    assert "The remote dashboard is not served" not in caplog.text
    assert await _status(app, "/dashboard/") == 200  # the page; its data needs a session
    assert await _status(app, "/dashboard/api/overview") == 401


# --- bug-1070 ---------------------------------------------------------------------


@pytest.fixture
def held_search(monkeypatch):
    """A search that waits until the test lets it finish, and counts how many run."""
    release = threading.Event()
    state = {"calls": 0, "running": 0, "peak": 0}
    lock = threading.Lock()

    def search(conn, q, *args):
        with lock:
            state["calls"] += 1
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
        try:
            assert release.wait(10), "the test never let the search finish"
            return {"q": q, "drawn": state["calls"]}
        finally:
            with lock:
                state["running"] -= 1

    monkeypatch.setattr(web.store, "search", search)
    yield release, state
    release.set()  # a failed test leaves no search waiting


def _ask(store, q, answers, key):
    answers[key] = web.answer(store, "/api/search", {"q": q}, "t.db")


def _until(predicate, seconds=5.0):
    end = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < end, "the condition never held"
        time.sleep(0.005)


@pytest.mark.asyncio
async def test_bug_1070_a_request_asked_again_while_it_is_answered_shares_the_answer(store, held_search):
    release, state = held_search
    answers = {}
    first = threading.Thread(target=_ask, args=(store, "x", answers, 0))
    first.start()
    _until(lambda: state["calls"] == 1)
    again = [threading.Thread(target=_ask, args=(store, "x", answers, i)) for i in (1, 2)]
    for t in again:
        t.start()
    time.sleep(0.2)
    assert state["calls"] == 1  # the two asked again wait for the first, computing nothing
    release.set()
    for t in [first, *again]:
        t.join(10)
    assert answers[0] == answers[1] == answers[2] == (200, {"q": "x", "drawn": 1})
    # Once answered, the same request is computed afresh: nothing is kept from it here.
    assert web.answer(store, "/api/search", {"q": "x"}, "t.db") == (200, {"q": "x", "drawn": 2})


@pytest.mark.asyncio
async def test_bug_1070_at_most_two_heavy_requests_are_computed_at_once(store, held_search, monkeypatch):
    release, state = held_search
    monkeypatch.setattr(web, "HEAVY_WAIT_SECONDS", 0.2)
    answers = {}
    held = [threading.Thread(target=_ask, args=(store, q, answers, q)) for q in ("a", "b")]
    for t in held:
        t.start()
    _until(lambda: state["running"] == 2)
    # A third, different request finds no turn and is refused, computing nothing.
    third = threading.Thread(target=_ask, args=(store, "c", answers, "c"))
    third.start()
    third.join(2)
    assert state["calls"] == 2 and state["peak"] == 2
    assert answers.get("c", (None,))[0] == 429
    # A request that is not heavy does not wait for a turn.
    began = time.monotonic()
    assert web.answer(store, "/api/memory", {"id": "0"}, "t.db")[0] == 404
    assert time.monotonic() - began < 0.15
    release.set()
    for t in held:
        t.join(10)
    assert state["peak"] == 2
    assert answers["a"][0] == answers["b"][0] == 200
    assert web.answer(store, "/api/search", {"q": "c"}, "t.db")[0] == 200  # turns are given back


def test_bug_1070_a_heavy_request_waits_fifteen_seconds_for_a_turn(store, monkeypatch):
    # The documented wait is 15 seconds; a turn that never comes is stood in for, so
    # the test does not wait it out.
    waited = []

    class NoTurn:
        def acquire(self, blocking=True, timeout=None):
            waited.append(timeout)
            return False

        def release(self):
            raise AssertionError("a turn never taken was given back")

    monkeypatch.setattr(web, "_heavy_turns", NoTurn())
    status, body = web.answer(store, "/api/search", {"q": "x"}, "t.db")
    assert (status, body["ok"]) == (429, False)
    assert waited == [15.0]


@pytest.mark.asyncio
async def test_bug_1070_a_request_sharing_an_answer_that_failed_fails_the_same_way(store, monkeypatch):
    began, release = threading.Event(), threading.Event()
    calls = []

    def search(conn, q, *args):
        calls.append(q)
        began.set()
        assert release.wait(10), "the test never let the search finish"
        raise RuntimeError("the search broke")

    monkeypatch.setattr(web.store, "search", search)
    waiting = threading.Event()

    class Done(threading.Event):
        def wait(self, timeout=None):
            waiting.set()
            return super().wait(timeout)

    class Flight(web._Flight):
        def __init__(self):
            super().__init__()
            self.done = Done()

    monkeypatch.setattr(web, "_Flight", Flight)
    outcomes = {}

    def ask(key):
        try:
            outcomes[key] = web.answer(store, "/api/search", {"q": "x"}, "t.db")
        except RuntimeError as e:
            outcomes[key] = e

    first = threading.Thread(target=ask, args=(0,))
    first.start()
    assert began.wait(5)
    again = threading.Thread(target=ask, args=(1,))
    again.start()
    assert waiting.wait(5)  # it found the request being answered and waits on it
    release.set()
    first.join(10)
    again.join(10)
    assert calls == ["x"]  # the second computed nothing of its own
    assert isinstance(outcomes[0], RuntimeError)
    assert outcomes[1] is outcomes[0]  # not an empty answer: the same error


# --- bug-1071 ---------------------------------------------------------------------


@pytest.fixture
def pictures(monkeypatch):
    graph.clear_cache()
    monkeypatch.setattr(graph, "PICTURE_MAX", 2)
    yield lambda: set(graph._pictures)
    graph.clear_cache()


def test_bug_1071_a_picture_quick_to_draw_does_not_push_out_one_slow_to_draw(pictures):
    whole, a, b, c, d = (("viewer", f"[{i}]", "") for i in range(5))
    graph._keep(whole, (), {"whole": True}, 5.0)
    graph._keep(a, (), {}, 0.01)
    graph._keep(b, (), {}, 0.01)
    assert pictures() == {whole, b}  # the quicker one went, though the whole was used less recently
    graph._keep(c, (), {}, 0.001)
    assert pictures() == {whole, b}  # every other took longer: the quickest is not kept
    graph._keep(d, (), {}, 9.0)
    assert pictures() == {b, d}  # a slower one pushes out the least recently used of the quicker


@pytest.mark.asyncio
async def test_bug_1071_the_time_a_picture_took_to_draw_is_measured(store, pictures, monkeypatch):
    def folder(conn, path, month):
        if not path:
            time.sleep(0.05)  # the whole store takes longer than one folder
        return {"path": path, "nodes": []}

    monkeypatch.setattr(graph, "folder", folder)
    for path in ("[]", '["a"]', '["b"]'):
        assert web.answer(store, "/api/graph", {"path": path}, "t.db")[0] == 200
    # The whole store's picture stays; which of the two quick ones stays beside it
    # depends on which took a little longer.
    kept = {at[1] for at in pictures()}
    assert "[]" in kept and len(kept) == 2


def test_bug_1071_a_picture_costs_the_seconds_between_the_two_readings_of_the_clock(monkeypatch):
    # A fixed clock, so the cost is exact: the real clock reads seconds since boot,
    # where a remainder or a quotient of the two readings can still sort like the
    # difference does.
    readings = iter([0.5, 2.0])
    monkeypatch.setattr(graph.time, "monotonic", lambda: next(readings))
    monkeypatch.setattr(graph, "folder", lambda conn, path, month: {"path": path})
    assert graph._timed_folder(None, ["a"], "") == ({"path": ["a"]}, 1.5)


def test_bug_1071_the_picture_pushed_out_is_the_least_recently_used_whatever_its_name(pictures):
    # Names that sort after the newest one: the one pushed out is still chosen by
    # use and cost alone, never by how the names compare.
    late, middle, early = (("viewer", f"[{i}]", "") for i in (2, 1, 0))
    graph._keep(late, (), {}, 0.01)
    graph._keep(middle, (), {}, 0.01)
    graph._keep(early, (), {}, 0.01)
    assert pictures() == {middle, early}
