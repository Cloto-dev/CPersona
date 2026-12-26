"""``cpersona proxy --remote ID`` (cpersona/remotes.py): the stdio proxy for a server registered in CPersona+.

The helper that gives the token is a small program of the tests, run as the real one is.
The remote server is an httpx transport in most tests, and one https server with a
certificate made here for the run of the whole command. Every token the tests use holds
the word SECRET, which may appear in nothing the command says.
"""

import datetime
import http.server
import json
import logging
import os
import shlex
import ssl
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from cpersona import entry, proxy_stdio, remotes, service
from cpersona._vendored_mcp_common import fileperms

ID = "r_7f3a9c2e"
BASE = "https://memory.example.com"
_REAL_CLIENT = httpx.AsyncClient

#: Answers each run with the next step of its plan, the last one again after that, and
#: notes what it was given.
_HELPER = """\
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
calls = os.path.join(here, "calls.jsonl")
run = len(open(calls).readlines()) if os.path.exists(calls) else 0
with open(calls, "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}) + "\\n")
plan = json.load(open(os.path.join(here, "plan.json")))
step = plan[min(run, len(plan) - 1)]
sys.stderr.write("SECRET, from the helper's standard error\\n")
sys.stderr.flush()
time.sleep(step.get("sleep", 0))
sys.stdout.buffer.write(bytes.fromhex(step["out"]))
if step["code"] < 0:  # ended by the system or by the person, after it wrote
    sys.stdout.flush()
    os.kill(os.getpid(), -step["code"])
sys.exit(step["code"])
"""


class Helper:
    def __init__(self, folder):
        self.folder = folder
        script = folder / "helper.py"
        script.write_text(_HELPER)
        if os.name == "nt":
            self.path = folder / "helper.cmd"
            self.path.write_text(f'@"{sys.executable}" "{script}" %*\n')
        else:
            self.path = folder / "helper"
            self.path.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n')
            self.path.chmod(0o700)

    def answers(self, *steps):
        (self.folder / "plan.json").write_text(json.dumps(steps))

    @property
    def calls(self) -> list[dict]:
        noted = self.folder / "calls.jsonl"
        return [json.loads(line) for line in noted.read_text().splitlines()] if noted.exists() else []

    @property
    def refreshes(self) -> list[bool]:
        """For each run, whether it was asked to renew the token."""
        return [call["argv"][2:] == ["--refresh"] for call in self.calls]


def step(out, code=0, **more) -> dict:
    data = out if isinstance(out, bytes) else (out if isinstance(out, str) else json.dumps(out)).encode() + b"\n"
    return {"out": data.hex(), "code": code} | more


def gives(token, url=f"{BASE}/mcp", **more) -> dict:
    return step({"url": url, "token": token}, **more)


def fails(error) -> dict:
    return step({"error": error, "message": "SECRET, from the helper's message"}, code=1)


def request(number, method="tools/call") -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": number, "method": method}).encode()


def answered(message) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": {}})


class Box:
    """One user's home, a helper, and the command run in this process."""

    def __init__(self, tmp_path, monkeypatch, capfd, caplog):
        self.monkeypatch, self.capfd, self.caplog = monkeypatch, capfd, caplog
        self.home = tmp_path / "home"
        folder = tmp_path / "the app"  # a space, as in "/Applications/My Apps"
        folder.mkdir()
        self.helper = Helper(folder)
        self.list = self.home / ".cpersona" / "remotes.json"
        self.list.parent.mkdir(parents=True)
        self.register()
        self.local_services: list = []
        self.sent: list = []

    def register(self, base_url=BASE, **over):
        row = {"id": ID, "label": "自宅のサーバー", "base_url": base_url, "auth": "oauth"}
        self.write({"version": 1, "helper": str(self.helper.path), "remotes": [{"id": "r_00000000"}, row]} | over)

    def write(self, listed):
        text = listed if isinstance(listed, str) else json.dumps(listed, ensure_ascii=False)
        self.list.write_text(text, encoding="utf-8")
        self.list.chmod(0o600)

    def run(self, handler, *lines, one_by_one=False) -> list[dict]:
        """What the client is answered when it writes ``lines`` and closes its end."""
        monkeypatch, written = self.monkeypatch, []
        self.written = written
        waiting = list(lines)

        class Input:
            def readline(self):
                return waiting.pop(0) + b"\n" if waiting else b""

        async def handle(asked):
            self.sent.append((str(asked.url), asked.headers.get("authorization")))
            answer = handler(asked, json.loads(asked.content))
            return await answer if hasattr(answer, "__await__") else answer

        def client(**kwargs):
            return _REAL_CLIENT(transport=httpx.MockTransport(handle), **kwargs)

        monkeypatch.setattr(proxy_stdio.sys, "stdin", SimpleNamespace(buffer=Input()))
        monkeypatch.setattr(proxy_stdio.httpx, "AsyncClient", client)
        monkeypatch.setattr(proxy_stdio, "_write_stdout", written.append)
        monkeypatch.setattr(sys, "argv", ["cpersona", "proxy", "--remote", ID])
        if one_by_one:  # the next line is read once the one before it is answered
            monkeypatch.setenv("CPERSONA_PROXY_MAX_INFLIGHT", "1")
        with self.caplog.at_level("DEBUG"), pytest.raises(SystemExit) as ended:
            entry.run()
        assert not ended.value.code
        out, err = self.capfd.readouterr()
        for said in (*written, out, err, self.caplog.text):
            assert "SECRET" not in said, said
        assert self.local_services == [], "a failure must not reach the local service, which is another memory"
        assert all(call["stdin"] == "" for call in self.helper.calls)
        return [json.loads(line) for line in written]

    def refused(self) -> str:
        """The one sentence the client's request is answered with, nothing having been sent."""
        before = len(self.sent)
        (message,) = self.run(lambda asked, message: answered(message), request(1, "initialize"))
        assert self.sent[before:] == [], "sent to the server"
        assert message["id"] == 1 and message["error"]["code"] == -32000
        return message["error"]["message"]


@pytest.fixture
def box(tmp_path, monkeypatch, capfd, caplog):
    box = Box(tmp_path, monkeypatch, capfd, caplog)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(box.home))
    # What the proxy reads without --remote is not looked at with it.
    monkeypatch.setattr(proxy_stdio, "REMOTE_URL", "https://other.example.com/mcp")
    monkeypatch.setattr(proxy_stdio, "AUTH_TOKEN", "SECRET-of-the-environment")
    for name in ("ensure", "start_own", "run_relay", "launch"):
        monkeypatch.setattr(service, name, lambda *a, _name=name, **k: box.local_services.append(_name))
    level = logging.getLogger("httpx").level  # the command sets it for its process
    yield box
    logging.getLogger("httpx").setLevel(level)


async def _until(happened):
    import asyncio

    for _ in range(2000):
        if happened():
            return
        await asyncio.sleep(0.005)
    pytest.fail("did not happen")


# --- the round trip ----------------------------------------------------------------


def test_messages_go_to_the_registered_server_with_the_token_the_app_gives(box, monkeypatch):
    monkeypatch.setenv("CPERSONA_TOOL_SURFACE", "full")
    box.helper.answers(gives("SECRET-1"))
    surfaces = []

    def handler(asked, message):
        surfaces.append(asked.headers.get(service.TOOL_SURFACE_HEADER))
        return answered(message)

    answers = box.run(handler, request(1, "initialize"), request(2))
    assert sorted(a["id"] for a in answers) == [1, 2] and all(a["result"] == {} for a in answers)
    assert box.sent == [(f"{BASE}/mcp", "Bearer SECRET-1")] * 2
    assert surfaces == ["full", "full"]
    # Both messages waited for one run of the helper, which was asked for this server.
    assert [call["argv"] for call in box.helper.calls] == [["--credential-for", ID]]


def test_a_server_under_a_path_keeps_it(box):
    box.register(f"{BASE}/memory")
    box.helper.answers(gives("SECRET-1", f"{BASE}/memory/mcp"))
    box.run(lambda asked, message: answered(message), request(1))
    assert box.sent == [(f"{BASE}/memory/mcp", "Bearer SECRET-1")]


# --- a token the server refuses ----------------------------------------------------


def _wants(token):
    """A server that takes only ``token``."""

    def handler(asked, message):
        if asked.headers["authorization"] != f"Bearer {token}":
            return httpx.Response(401, json={"error": "invalid_token"})
        return answered(message)

    return handler


def test_a_refused_token_is_renewed_once_and_the_same_message_goes_again(box):
    box.helper.answers(gives("SECRET-1"), gives("SECRET-2"))
    (answer,) = box.run(_wants("SECRET-2"), request(1))
    assert answer["result"] == {}
    assert [token for _, token in box.sent] == ["Bearer SECRET-1", "Bearer SECRET-2"]
    assert [call["argv"] for call in box.helper.calls] == [
        ["--credential-for", ID],
        ["--credential-for", ID, "--refresh"],
    ]


def test_a_token_is_renewed_as_often_as_it_expires(box):
    # A token may last for minutes, and an AI app stays open for days.
    box.helper.answers(*[gives(f"SECRET-{n}") for n in range(1, 6)])
    (*answers,) = box.run(
        lambda asked, message: _wants(f"SECRET-{message['id'] + 1}")(asked, message),
        *[request(n) for n in range(1, 5)],
        one_by_one=True,
    )
    assert [a.get("result") for a in answers] == [{}] * 4
    assert box.helper.refreshes == [False, True, True, True, True]


def test_messages_refused_together_share_one_renewal(box):
    import asyncio

    box.helper.answers(gives("SECRET-1"), gives("SECRET-2"), gives("SECRET-3"))
    refused, all_refused = [], asyncio.Event()

    async def handler(asked, message):
        if asked.headers["authorization"] == "Bearer SECRET-1":
            refused.append(message["id"])
            if len(refused) == 3:
                all_refused.set()
            await all_refused.wait()
            return httpx.Response(401)
        return _wants("SECRET-2")(asked, message)

    answers = box.run(handler, *[request(n) for n in (1, 2, 3)])
    assert sorted(a["id"] for a in answers) == [1, 2, 3] and all(a.get("result") == {} for a in answers), answers
    assert box.helper.refreshes == [False, True]
    assert len(box.sent) == 6


@pytest.mark.parametrize("first", ["SECRET-1", "SECRET-9"])  # before and after the renewed one in the alphabet
def test_a_message_refused_after_the_renewal_takes_the_renewed_token(box, first):
    import asyncio

    box.helper.answers(gives(first), gives("SECRET-2"), gives("SECRET-3"))
    renewed = asyncio.Event()

    async def handler(asked, message):
        if asked.headers["authorization"] == f"Bearer {first}":
            if message["id"] == 2:  # its refusal is on the way while the other's token is renewed
                await renewed.wait()
            return httpx.Response(401)
        renewed.set()
        return _wants("SECRET-2")(asked, message)

    answers = box.run(handler, request(1), request(2))
    assert all(a.get("result") == {} for a in answers) and len(answers) == 2, answers
    assert box.helper.refreshes == [False, True]


def test_a_renewal_that_gives_the_refused_token_again_is_none(box):
    box.helper.answers(gives("SECRET-1"), gives("SECRET-1"), gives("SECRET-2"))

    async def handler(asked, message):
        if asked.headers["authorization"] == "Bearer SECRET-1":
            if message["id"] == 2:  # its refusal is on the way until the other's has been renewed in vain
                await _until(lambda: "sign in again" in box.caplog.text or len(box.written) == 1)
            return httpx.Response(401)
        return _wants("SECRET-2")(asked, message)

    answers = {a["id"]: a for a in box.run(handler, request(1), request(2))}
    assert "sign in again" in answers[1]["error"]["message"] and answers[2]["result"] == {}
    assert box.helper.refreshes == [False, True, True]
    # The server had refused that very token: the first message did not go again with it.
    assert [token for _, token in box.sent] == ["Bearer SECRET-1", "Bearer SECRET-1", "Bearer SECRET-2"]


def test_a_renewed_token_that_is_refused_too_means_signing_in_again(box):
    box.helper.answers(gives("SECRET-1"), gives("SECRET-2"), gives("SECRET-3"))
    (answer,) = box.run(_wants("another"), request(1))
    assert answer["error"] == {"code": -32000, "message": "Remote authentication expired; sign in again in CPersona+."}
    assert len(box.sent) == 2 and box.helper.refreshes == [False, True]


def test_a_renewal_that_fails_is_told_to_every_message_waiting_for_it(box):
    import asyncio

    box.helper.answers(gives("SECRET-1"), fails("auth_expired"))
    refused, all_refused = [], asyncio.Event()

    async def handler(asked, message):
        refused.append(message["id"])
        if len(refused) == 3:
            all_refused.set()
        await all_refused.wait()
        return httpx.Response(401)

    answers = box.run(handler, *[request(n) for n in (1, 2, 3)])
    assert sorted(a["id"] for a in answers) == [1, 2, 3]
    assert {a["error"]["message"] for a in answers} == {"Remote authentication expired; sign in again in CPersona+."}
    assert box.helper.refreshes == [False, True] and len(box.sent) == 3


def test_after_signing_in_again_the_same_client_goes_on(box):
    box.helper.answers(gives("SECRET-1"), fails("auth_expired"), gives("SECRET-2"))
    first, second = box.run(_wants("SECRET-2"), request(1), request(2), one_by_one=True)
    assert "sign in again" in first["error"]["message"] and second["result"] == {}


@pytest.mark.parametrize("status", [403, 503])
def test_another_refusal_renews_nothing_and_is_not_sent_again(box, status):
    # 503 means unread from the local service; here a gateway may say it.
    box.helper.answers(gives("SECRET-1"), gives("SECRET-2"))
    (answer,) = box.run(lambda *_: httpx.Response(status, text="closed"), request(1))
    assert answer["error"]["message"] == f"Remote returned HTTP {status}: closed"
    assert box.helper.refreshes == [False] and len(box.sent) == 1


def test_a_server_that_cannot_be_reached_renews_nothing(box):
    box.helper.answers(gives("SECRET-1"), gives("SECRET-2"))

    def handler(asked, message):
        raise httpx.ConnectError("refused", request=asked)

    (answer,) = box.run(handler, request(1))
    assert answer["error"]["message"] == "Remote request failed: ConnectError: refused"
    assert box.helper.refreshes == [False]


def test_a_redirect_is_not_followed(box):
    box.helper.answers(gives("SECRET-1"))
    moved = httpx.Response(307, headers={"location": "https://other.example.com/mcp"})
    (answer,) = box.run(lambda *_: moved, request(1))
    assert "HTTP 307" in answer["error"]["message"]
    assert box.sent == [(f"{BASE}/mcp", "Bearer SECRET-1")]


# --- what the server says about the token ------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        lambda token: httpx.Response(403, text=f"no rights for {token}"),
        # Cut at 200 characters, in the middle of the token.
        lambda token: httpx.Response(500, text="x" * 193 + token),
        lambda token: httpx.Response(200, text=f"<html>{token}</html>"),
        lambda token: httpx.Response(200, text=f"data: {token}\n\n", headers={"content-type": "text/event-stream"}),
        lambda token: httpx.Response(200, text="<html>", headers={"content-type": f"text/{token}"}),
        lambda token: httpx.RemoteProtocolError(f"illegal header line: {token}"),
        lambda token: ValueError(f"unforeseen, with {token}"),
    ],
)
@pytest.mark.parametrize("renewed", [False, True])
def test_a_server_that_repeats_the_token_does_not_bring_it_to_the_client(box, answer, renewed):
    box.helper.answers(gives("SECRET-1"), gives("SECRET-2"))

    def handler(asked, message):
        token = asked.headers["authorization"].removeprefix("Bearer ")
        given = httpx.Response(401) if renewed and token == "SECRET-1" else answer(token)
        if isinstance(given, Exception):
            raise given
        return given

    (told,) = box.run(handler, request(1))
    assert "[token" in told["error"]["message"]


def test_a_token_written_as_json_may_write_it_is_struck_out_too(box):
    box.helper.answers(gives("SECRET/1/a"))
    (told,) = box.run(lambda *_: httpx.Response(403, text='{"for": "SECRET\\/1\\/a"}'), request(1))
    assert told["error"]["message"] == 'Remote returned HTTP 403: {"for": "[token]"}'


def test_the_status_line_is_not_logged(box):
    # Its text is the server's to choose, and the HTTP client logs it.
    box.helper.answers(gives("SECRET-1"))
    (told,) = box.run(lambda *_: httpx.Response(403, extensions={"reason_phrase": b"no rights for SECRET-1"}), request(1))
    assert told["error"]["message"] == "Remote returned HTTP 403: "


def test_a_line_that_is_no_message_is_logged_without_the_token(box):
    box.helper.answers(gives("SECRET-1"))
    ok = '{"jsonrpc":"2.0","id":1,"result":{}}'
    events = httpx.Response(200, text=f"data: {ok}\n\ndata: is SECRET-1\n\n", headers={"content-type": "text/event-stream"})
    assert box.run(lambda *_: events, request(1)) == [json.loads(ok)]
    assert "'is [token]'" in box.caplog.text


@pytest.mark.parametrize("status", [401, 503])
def test_the_proxy_that_has_its_token_from_the_environment_answers_as_before(box, status):
    # python -m cpersona.proxy_stdio renews nothing: it says what the server said.
    import asyncio

    box.monkeypatch.setattr(proxy_stdio, "AUTH_TOKEN", "a-test-token")
    asked, written = [], []

    def handler(request):
        asked.append(request.headers["authorization"])
        return httpx.Response(status, text=f" a-test-token {'x' * 300}")

    lines = [request(1) + b"\n", b""]
    box.monkeypatch.setattr(proxy_stdio.sys, "stdin", SimpleNamespace(buffer=SimpleNamespace(readline=lambda: lines.pop(0))))
    box.monkeypatch.setattr(proxy_stdio, "_write_stdout", written.append)
    box.monkeypatch.setattr(
        proxy_stdio.httpx, "AsyncClient", lambda **kwargs: _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)
    )
    asyncio.run(proxy_stdio.main())
    (line,) = written
    assert json.loads(line)["error"]["message"] == f"Remote returned HTTP {status}: a-test-token {'x' * 187}"
    assert asked == ["Bearer a-test-token"] and box.helper.calls == []


# --- what the helper says ----------------------------------------------------------


@pytest.mark.parametrize("renewing", [False, True])
@pytest.mark.parametrize(
    ("error", "told"),
    [
        ("auth_expired", "sign in again in CPersona+"),
        ("unknown_remote", "no longer registered in CPersona+"),
        ("keychain_unavailable", "credential store"),
        ("offline", "could not reach the network"),
    ],
)
def test_each_error_of_the_helper_says_what_to_do(box, error, told, renewing):
    if renewing:
        box.helper.answers(gives("SECRET-1"), fails(error))
        (answer,) = box.run(lambda *_: httpx.Response(401), request(1))
        message = answer["error"]["message"]
        assert len(box.sent) == 1
    else:
        box.helper.answers(fails(error))
        message = box.refused()
    assert told in message and "CPersona+" in message
    assert "ended with code 1" in box.caplog.text


def test_a_notification_that_cannot_be_sent_is_not_answered(box):
    box.helper.answers(fails("offline"))
    line = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
    assert box.run(lambda *_: httpx.Response(202), line) == [] and box.sent == []


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is two processes there, and the second outlives the first")
def test_a_helper_that_hangs_is_ended_and_the_client_is_answered(box, monkeypatch):
    monkeypatch.setattr(remotes, "HELPER_TIMEOUT_SECS", 0.5)
    box.helper.answers(gives("SECRET-1", sleep=40))
    began = time.monotonic()
    assert "did not answer within 0.5 seconds" in box.refused()
    assert time.monotonic() - began < 20


def test_a_helper_whose_output_stays_open_is_given_up_on(box, monkeypatch):
    # On Windows a program the helper started can hold it, and reading it has no time limit.
    let_go = threading.Event()
    monkeypatch.setattr(remotes, "credential", lambda *_: let_go.wait(5))
    monkeypatch.setattr(remotes, "ASKING_TIMEOUT_SECS", 0.2)

    def handler(asked, message):
        pytest.fail("sent")

    monkeypatch.setattr(remotes, "_too_slow", lambda: let_go.set() or "too slow")
    began = time.monotonic()
    (answer,) = box.run(handler, request(1))
    assert answer["error"]["message"] == "too slow" and time.monotonic() - began < 4


def test_the_helper_has_twenty_seconds():
    assert remotes.HELPER_TIMEOUT_SECS == 20.0
    # Longer: the helper is ended first where that works, and what it said is known.
    assert remotes.ASKING_TIMEOUT_SECS == 25.0


def test_other_messages_are_answered_while_the_helper_runs(box):
    box.helper.answers(gives("SECRET-1"), gives("SECRET-2", sleep=1.5))
    answered_at = {}

    async def handler(asked, message):
        if message["id"] == 1 and asked.headers["authorization"] == "Bearer SECRET-1":
            return httpx.Response(401)
        if message["id"] == 2:
            await _until(lambda: len(box.helper.calls) == 2)  # the renewal has begun
        answered_at[message["id"]] = time.monotonic()
        return answered(message)

    answers = box.run(handler, request(1), request(2))
    assert len(answers) == 2 and all(a.get("result") == {} for a in answers), answers
    assert answered_at[1] - answered_at[2] > 0.5


GOOD = {"url": f"{BASE}/mcp", "token": "SECRET-1"}


@pytest.mark.parametrize(
    "said",
    [
        step(""),
        step(b""),
        step("SECRET-1"),
        step("{SECRET"),
        step(b'{"url": "' + BASE.encode() + b'/mcp", "token": "SECRET-\xff"}\n'),
        step(json.dumps(GOOD, indent=1)),
        step(json.dumps(GOOD) + "\nand SECRET more"),
        step([GOOD]),
        step("[" * 200_000),
        step({"url": GOOD["url"]}),
        step({"token": "SECRET-1"}),
        step(GOOD | {"token": ""}),
        step(GOOD | {"token": ["SECRET-1"]}),
        step(GOOD | {"token": "SECRET 1"}),
        step(GOOD | {"token": "SECRET-1\r\nX-Other: 1"}),
        step(GOOD | {"token": "SECRET-é"}),
        step(GOOD, code=1),
        step(GOOD, code=2),
        step({"error": "auth_expired", "message": ""}, code=0),
        step({"error": "auth_expired", "message": ""}, code=3),
        step({"error": "SECRET", "message": ""}, code=1),
        step({"error": ["auth_expired"], "message": ""}, code=1),
        *(
            pytest.param(step(written, code=-15), marks=pytest.mark.skipif(os.name == "nt", reason="no signal ends a program there"))
            for written in (GOOD, {"error": "auth_expired", "message": ""})
        ),
    ],
)
def test_an_answer_that_is_not_the_one_agreed_on_is_not_used(box, said):
    box.helper.answers(said)
    assert box.refused() == remotes.NO_ANSWER


@pytest.mark.parametrize(
    "url",
    ["https://other.example.com/mcp", "http://memory.example.com/mcp", f"{BASE}/mcp/", f"{BASE}/other/mcp", BASE, ""],
)
def test_a_token_for_another_address_is_not_sent(box, url):
    # The list may have been changed since the sign-in: its address gets no token.
    box.helper.answers(gives("SECRET-1", url))
    assert box.refused() == remotes.OTHER_ADDRESS


# --- the list ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url",
    [
        "http://memory.example.com",
        "http://127.0.0.1:8402",
        "https://user:pass@memory.example.com",
        "https://user@memory.example.com",
        "https://memory.example.com?key=1",
        "https://memory.example.com#part",
        "https://",
        "https://memory.example.com:port",
        "memory.example.com",
        "",
        None,
        5,
    ],
)
def test_an_address_that_is_not_https_alone_is_not_used(box, base_url):
    box.register(base_url)
    box.helper.answers(gives("SECRET-1", f"{base_url}/mcp"))
    assert box.refused() == remotes.NOT_HTTPS
    assert box.helper.calls == [], "no token is asked for"


def test_a_server_that_is_not_in_the_list_is_told_so(box):
    box.register(remotes=[{"id": "r_00000000", "base_url": BASE}, "r_7f3a9c2e"])
    assert box.refused() == remotes.UNKNOWN
    box.list.unlink()
    assert box.refused() == remotes.UNKNOWN
    assert box.helper.calls == []


@pytest.mark.parametrize(
    "over",
    [
        "{",
        "[]",
        {"version": 2},
        {"version": None},
        {"remotes": None},
        {"remotes": {ID: {"base_url": BASE}}},
    ],
)
def test_a_list_that_cannot_be_read_is_told_so(box, over):
    if isinstance(over, str):
        box.write(over)
    else:
        box.register(**over)
    told = box.refused()
    assert told.startswith("The list of remote servers at ") and " cannot be read; " in told
    assert box.helper.calls == []


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="mode bits are not the access control here")
@pytest.mark.parametrize("mode", [0o620, 0o602, 0o644])
def test_a_list_that_others_can_reach_names_no_program_to_run(box, mode):
    box.helper.answers(gives("SECRET-1"))
    box.list.chmod(mode)
    told = box.refused()
    assert "is not this user's private file" in told and box.helper.calls == []
    # Whoever could write it may have changed the program it names, so making it private
    # again is not the advice: CPersona+ writes it anew.
    assert "quit CPersona+ and open it again" in told and "chmod" not in told
    assert str(box.home) not in told and "~/.cpersona/remotes.json" in told


@pytest.mark.skipif(os.name == "nt", reason="making a link needs a privilege there")
def test_a_link_in_place_of_the_list_is_not_followed(box):
    elsewhere = box.home / "elsewhere.json"
    box.list.rename(elsewhere)
    box.list.symlink_to(elsewhere)
    assert "is not this user's private file" in box.refused()


def test_the_list_is_read_as_utf8_whatever_the_system_uses(box, monkeypatch):
    real = os.fdopen
    monkeypatch.setattr(fileperms.os, "fdopen", lambda fd, *a, encoding=None, **k: real(fd, *a, encoding=encoding or "ascii", **k))
    box.helper.answers(gives("SECRET-1"))
    (answer,) = box.run(lambda asked, message: answered(message), request(1))
    assert answer["result"] == {}


def test_the_list_is_read_again_for_each_token(box):
    # The server was given another address while the AI app stayed open.
    box.helper.answers(gives("SECRET-1"), gives("SECRET-2", "https://new.example.com/mcp"))

    def handler(asked, message):
        if asked.url.host == "new.example.com":
            return answered(message)
        box.register("https://new.example.com")
        return httpx.Response(401)

    (answer,) = box.run(handler, request(1))
    assert answer["result"] == {}
    assert box.sent == [(f"{BASE}/mcp", "Bearer SECRET-1"), ("https://new.example.com/mcp", "Bearer SECRET-2")]


def test_a_server_that_is_removed_gets_nothing_more_from_an_open_app(box):
    box.helper.answers(gives("SECRET-1"))

    def handler(asked, message):
        if message["id"] == 2:
            box.register(remotes=[])
        return answered(message)

    answers = box.run(handler, *[request(n) for n in (1, 2, 3, 4)], one_by_one=True)
    assert [a.get("result") for a in answers] == [{}, {}, None, None]
    assert {a["error"]["message"] for a in answers[2:]} == {remotes.UNKNOWN}
    assert len(box.sent) == 2


def test_a_server_that_is_removed_while_the_helper_runs_gets_nothing_after_that(box, monkeypatch):
    box.helper.answers(gives("SECRET-1"))
    real = remotes.credential

    def removed_meanwhile(*asked):
        given = real(*asked)
        box.register(remotes=[])
        return given

    monkeypatch.setattr(remotes, "credential", removed_meanwhile)
    answers = box.run(lambda asked, message: answered(message), *[request(n) for n in (1, 2, 3)], one_by_one=True)
    assert [a.get("result") for a in answers] == [{}, None, None] and len(box.sent) == 1


@pytest.mark.skipif(os.name == "nt", reason="an open file cannot be removed there")
def test_a_list_that_is_gone_is_noticed_by_an_open_app(box):
    box.helper.answers(gives("SECRET-1"))

    def handler(asked, message):
        box.list.unlink()
        return answered(message)

    first, second = box.run(handler, request(1), request(2), one_by_one=True)
    assert first["result"] == {} and second["error"]["message"] == remotes.UNKNOWN


def test_after_signing_out_an_open_app_sends_nothing_until_the_user_signs_in(box):
    box.helper.answers(gives("SECRET-1"), fails("auth_expired"), gives("SECRET-2"))

    def handler(asked, message):
        box.register(signed_out=True)  # CPersona+ notes it in the list
        return answered(message)

    first, second, third = box.run(handler, *[request(n) for n in (1, 2, 3)], one_by_one=True)
    assert first["result"] == third["result"] == {} and "sign in again" in second["error"]["message"]
    assert [token for _, token in box.sent] == ["Bearer SECRET-1", "Bearer SECRET-2"]
    assert box.helper.refreshes == [False, False, False]


def test_a_list_written_for_another_reason_changes_nothing(box):
    box.helper.answers(gives("SECRET-1"))

    def handler(asked, message):
        if message["id"] == 1:
            box.register(note="another server was added")
        return answered(message)

    answers = box.run(handler, *[request(n) for n in (1, 2, 3)], one_by_one=True)
    assert [a.get("result") for a in answers] == [{}, {}, {}]
    # Asked again once, and not for each message after that.
    assert box.helper.refreshes == [False, False]


@pytest.mark.parametrize("first", ["SECRET-1", "SECRET-9"])
def test_a_message_refused_before_the_list_was_written_renews_nothing_again(box, first):
    import asyncio

    box.helper.answers(gives(first), gives("SECRET-2"), gives("SECRET-2"))
    renewed = asyncio.Event()

    async def handler(asked, message):
        if asked.headers["authorization"] == f"Bearer {first}":
            if message["id"] == 2:
                await renewed.wait()
            return httpx.Response(401)
        if message["id"] == 1:
            box.register(note="written after the renewal")
            renewed.set()
        return _wants("SECRET-2")(asked, message)

    answers = box.run(handler, request(1), request(2))
    assert len(answers) == 2 and all(a.get("result") == {} for a in answers), answers
    assert box.helper.refreshes == [False, True, False]


@pytest.mark.parametrize("asked_again", ["gives the refused token", "fails"])
def test_a_refusal_while_the_list_is_asked_about_again(box, asked_again):
    import asyncio

    fail = asked_again == "fails"
    box.helper.answers(
        gives("SECRET-1"), (fails("offline") if fail else gives("SECRET-1")) | {"sleep": 0.5}, gives("SECRET-2")
    )
    written = asyncio.Event()

    async def handler(asked, message):
        if asked.headers["authorization"] == "Bearer SECRET-2":
            return answered(message)
        if message["id"] == 1:
            await written.wait()
            await _until(lambda: len(box.helper.calls) == 2)  # for message 3, as the list was written
            return httpx.Response(401)
        if message["id"] == 2:
            box.register(note="written")
            written.set()
            return answered(message)
        return httpx.Response(401)

    box.monkeypatch.setenv("CPERSONA_PROXY_MAX_INFLIGHT", "2")
    answers = {a["id"]: a for a in box.run(handler, *[request(n) for n in (1, 2, 3)])}
    if fail:
        assert all("could not reach the network" in answers[n]["error"]["message"] for n in (1, 3))
        assert box.helper.refreshes == [False, False]
    else:
        assert all(answers[n].get("result") == {} for n in (1, 2, 3)), answers
        assert box.helper.refreshes == [False, False, True]


def test_a_failure_that_is_over_is_not_told_to_a_message_refused_later(box):
    # The person may have signed in, or the network be back, since.
    box.helper.answers(gives("SECRET-1"), fails("offline"), gives("SECRET-2"))

    async def handler(asked, message):
        if asked.headers["authorization"] == "Bearer SECRET-2":
            return answered(message)
        if message["id"] == 1:
            box.register(note="written")
            return answered(message)
        await _until(lambda: len(box.written) == 2)  # message 3 was told of the failure
        return httpx.Response(401)

    import asyncio

    real, sent = handler, asyncio.Event()

    async def together(asked, message):
        if message["id"] == 1:
            await sent.wait()  # message 2 is on its way before the list is written
        if message["id"] == 2:
            sent.set()
        return await real(asked, message)

    box.monkeypatch.setenv("CPERSONA_PROXY_MAX_INFLIGHT", "2")
    answers = {a["id"]: a for a in box.run(together, *[request(n) for n in (1, 2, 3)])}
    assert "could not reach the network" in answers[3]["error"]["message"]
    assert answers[1]["result"] == answers[2]["result"] == {}
    assert box.helper.refreshes == [False, False, True]


@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="a folder cannot be opened as a file there")
def test_a_folder_in_place_of_the_list_leaves_no_file_open(box):
    box.list.unlink()
    box.list.mkdir(mode=0o700)
    before = os.open(os.devnull, os.O_RDONLY)
    os.close(before)
    for _ in range(3):
        with pytest.raises(remotes.RemoteError):
            remotes.listed(ID)
    after = os.open(os.devnull, os.O_RDONLY)
    os.close(after)
    assert after == before


@pytest.mark.parametrize("how", ["missing", "folder", "relative", "no text", "not a program"])
def test_an_app_that_is_not_where_the_list_says_is_told_so(box, how, monkeypatch):
    box.helper.answers(gives("SECRET-1"))
    monkeypatch.chdir(box.helper.folder)
    not_a_program = box.helper.folder / "notes.txt"
    not_a_program.write_text("not a program")
    not_a_program.chmod(0o600)
    helper = {
        "missing": str(box.helper.folder / "gone"),
        "folder": str(box.helper.folder),
        "relative": os.path.join(".", box.helper.path.name),
        "no text": 5,
        "not a program": str(not_a_program),
    }[how]
    box.register(helper=helper)
    assert box.refused() == remotes.NO_APP
    assert box.helper.calls == []
    # Nothing is run but a file, and one that the system cannot run is told the same.
    assert ("could not be started" in box.caplog.text) == (how == "not a program")


# --- the command -------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--remote"],
        [ID],
        ["--local", ID],
        ["--server", ID],
        ["--remote", ID, "more"],
        ["--remote", ""],
        ["--remote", "r_7f3a9c2"],
        ["--remote", "r_7f3a9c2e0"],
        ["--remote", "r_7F3A9C2E"],
        ["--remote", "x_7f3a9c2e"],
        ["--remote", f"{ID}\n"],
        ["--remote", "--refresh"],
        ["--help"],
    ],
)
def test_other_arguments_are_answered_with_the_usage(box, monkeypatch, args):
    monkeypatch.setattr(proxy_stdio, "main", lambda target: pytest.fail("relayed"))
    monkeypatch.setattr(sys, "argv", ["cpersona", "proxy", *args])
    with pytest.raises(SystemExit) as ended:
        entry.run()
    assert ended.value.code == 2
    out, err = box.capfd.readouterr()
    assert out == "" and err.startswith("usage: cpersona proxy --remote ID")


def test_the_command_does_not_load_the_server(box):
    code = (
        "import sys; from cpersona import entry\n"
        f"sys.argv = ['cpersona', 'proxy', '--remote', {ID!r}]\n"
        "try:\n    entry.run()\n"
        "except SystemExit as ended:\n    print(ended.code, 'cpersona.remotes' in sys.modules, 'cpersona.server' in sys.modules)\n"
    )
    ran = subprocess.run([sys.executable, "-c", code], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=50)
    assert ran.stdout.split() == ["0", "True", "False"], ran.stderr


def _certificate(folder) -> tuple[str, str]:
    """A certificate for 127.0.0.1 with its key, and that of the authority that signed it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    import ipaddress

    now = datetime.datetime.now(datetime.timezone.utc)
    pem = serialization.Encoding.PEM

    def signed(name, key, issuer, issuer_key, *extensions):
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
        )
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical)
        return builder.sign(issuer_key, hashes.SHA256()).public_bytes(pem)

    authority_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    signs = x509.KeyUsage(False, False, False, False, False, True, True, False, False)
    authority = signed(
        "test authority", authority_key, "test authority", authority_key,
        (x509.BasicConstraints(ca=True, path_length=None), True), (signs, True),
    )
    here = x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    server = signed("test server", key, "test authority", authority_key, (here, False))
    private = key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    (folder / "server.pem").write_bytes(server + private)
    (folder / "authority.pem").write_bytes(authority)
    return str(folder / "server.pem"), str(folder / "authority.pem")


class _Remote(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.server.seen.append((self.path, self.headers["authorization"], message["id"]))
        refused = self.headers["authorization"] != "Bearer SECRET-2"
        body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"n": message["id"]}}).encode()
        self.send_response(401 if refused else 200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", "0" if refused else str(len(body)))
        self.end_headers()
        self.wfile.write(b"" if refused else body)

    def log_message(self, *args):
        pass


@pytest.fixture
def remote(tmp_path):
    pem, authority = _certificate(tmp_path)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Remote)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.seen, server.authority = [], authority
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def test_the_whole_command_against_an_https_server(box, remote, tmp_path):
    base = f"https://127.0.0.1:{remote.server_address[1]}"
    box.register(base)
    box.helper.answers(gives("SECRET-1", f"{base}/mcp"), gives("SECRET-2", f"{base}/mcp"))
    services, store = tmp_path / "services", tmp_path / "store.db"
    env = os.environ | {
        "SSL_CERT_FILE": remote.authority,
        "CPERSONA_SERVICE_DIR": str(services),
        "CPERSONA_DB_PATH": str(store),
    }
    argv = [sys.executable, "-m", "cpersona", "proxy", "--remote", ID]
    # Its input stays open until both are answered: the helper must not read it.
    with subprocess.Popen(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proxy:
        answers = []
        for number in (1, 2):
            proxy.stdin.write(request(number) + b"\n")
            proxy.stdin.flush()
            answers.append(json.loads(proxy.stdout.readline()))
        out, err = proxy.communicate(timeout=30)
    assert [a["result"] for a in answers] == [{"n": 1}, {"n": 2}], err
    assert proxy.returncode == 0 and out == b""
    assert remote.seen == [("/mcp", "Bearer SECRET-1", 1), ("/mcp", "Bearer SECRET-2", 1), ("/mcp", "Bearer SECRET-2", 2)]
    assert box.helper.refreshes == [False, True] and all(call["stdin"] == "" for call in box.helper.calls)
    assert b"SECRET" not in err and b"Proxy starting" in err
    assert not services.exists() and not store.exists(), "no local service was started"


def test_a_server_whose_certificate_is_not_trusted_gets_no_token(box, remote):
    base = f"https://127.0.0.1:{remote.server_address[1]}"
    box.register(base)
    box.helper.answers(gives("SECRET-2", f"{base}/mcp"))
    ran = subprocess.run(
        [sys.executable, "-m", "cpersona", "proxy", "--remote", ID], input=request(1), capture_output=True, timeout=50
    )
    assert "Remote request failed: ConnectError" in json.loads(ran.stdout)["error"]["message"]
    assert remote.seen == [] and b"SECRET" not in ran.stdout + ran.stderr
