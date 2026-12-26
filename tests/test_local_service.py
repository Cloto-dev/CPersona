"""The local service (docs/LOCAL_SERVICE_DESIGN.md): what decides which service a
client uses, the service's door, the connection bucket, the idle stop, the relay's
recovery and the command's choice of what to run.

One test starts real services in subprocesses (``test_clients_of_one_store_share
one_service``); the rest drive the pieces directly.
"""

import asyncio
import contextlib
import errno
import hashlib
import hmac
import http.server
import json
import logging
import os
import re
import runpy
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from cpersona import checks, config, detach, entry, health, proxy_stdio, server, service, session
from cpersona._vendored_mcp_common import fileperms, listen, resident, service_proof

# --- which service a client uses ---------------------------------------------------


def test_store_settings_leave_out_connection_settings_and_other_variables(tmp_path):
    env = {
        "CPERSONA_DB_PATH": str(tmp_path / "a.db"),
        "CPERSONA_MAX_MEMORIES": "5",
        "EMBEDDING_MODE": "http",
        "CPERSONA_AUTH_TOKEN": "t",
        "CPERSONA_TRANSPORT": "stdio",
        "CPERSONA_PROXY_MAX_INFLIGHT": "4",
        "HOME": "/home/x",
        "PATH": "/bin",
    }
    settings = service.store_settings(env)
    assert set(settings) == {"CPERSONA_DB_PATH", "CPERSONA_MAX_MEMORIES", "EMBEDDING_MODE"}


def test_relative_paths_are_compared_as_the_files_they_name(tmp_path, monkeypatch):
    # Same text, different working directory: a different file, so a different setting.
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    env = {"CPERSONA_DB_PATH": "x.db", "CPERSONA_ACL_FILE": "acl.json"}
    monkeypatch.chdir(tmp_path / "one")
    first = service.store_settings(env)
    monkeypatch.chdir(tmp_path / "two")
    second = service.store_settings(env)
    # The file it names, spelled as the file is (on Windows in folded case).
    assert first["CPERSONA_DB_PATH"] == service.canonical_store(str(tmp_path / "one" / "x.db"))
    assert service.differing_settings(first, second) == ["CPERSONA_ACL_FILE", "CPERSONA_DB_PATH"]


def test_the_default_store_is_the_relative_default_made_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert service.store_path({}) == str(tmp_path / "data" / "cpersona.db")


def test_a_mismatch_names_settings_and_never_carries_a_value():
    salt = "s"
    a = service.settings_digest({"EMBEDDING_API_KEY": "secret-one", "CPERSONA_X": "1"}, salt)
    b = service.settings_digest({"EMBEDDING_API_KEY": "secret-two", "CPERSONA_X": "1"}, salt)
    assert service.differing_settings(a, b) == ["EMBEDDING_API_KEY"]
    assert "secret" not in json.dumps(a)
    # A setting one side has and the other lacks is a difference too.
    assert service.differing_settings(a, {"CPERSONA_X": a["CPERSONA_X"]}) == ["EMBEDDING_API_KEY"]


def test_a_client_with_the_embedding_servers_key_and_one_without_it_differ(tmp_path):
    env = {"CPERSONA_DB_PATH": str(tmp_path / "x.db"), "CPERSONA_EMBEDDING_MODE": "http"}
    keyed = service.settings_digest(service.store_settings({**env, "CPERSONA_EMBEDDING_API_KEY": "secret-key"}), "s")
    plain = service.settings_digest(service.store_settings(env), "s")
    assert service.differing_settings(keyed, plain) == ["CPERSONA_EMBEDDING_API_KEY"]
    assert "secret-key" not in json.dumps(keyed)


def test_the_digest_is_keyed_by_the_service_salt():
    settings = {"EMBEDDING_API_KEY": "k"}
    assert service.settings_digest(settings, "a") != service.settings_digest(settings, "b")
    assert service.settings_digest(settings, "a") == service.settings_digest(settings, "a")


def test_the_key_names_the_store_and_not_the_version():
    # bug-1040: one key, and so one liveness lock, per store whatever the version.
    store = os.path.abspath("/a.db")
    spelled = service.canonical_store(store)
    assert service.service_key(store) == hashlib.sha256(spelled.encode()).hexdigest()[:16]
    assert service.service_key(store) != service.service_key(os.path.abspath("/b.db"))
    # What 2.7.0a1 computed for the same store, which its relays and services
    # still use: the key named the version too.
    a1 = hashlib.sha256(f"{store}\0" "2.7.0a1".encode()).hexdigest()[:16]
    if os.name == "nt":
        # Windows folds the case, so the key 2.7.0a2 gave this spelling is an
        # earlier version's as well, and comes first (its service holds 2.7.0a1's lock too).
        assert spelled == store.lower()
        assert service.legacy_keys(store) == [hashlib.sha256(store.encode()).hexdigest()[:16], a1]
    else:
        assert spelled == store == "/a.db"
        assert service.legacy_keys(store) == [a1]


def test_the_replacement_wait_is_the_one_the_design_doc_promises():
    # The doc tells a reader how long a relay waits for an older service to stop.
    doc = (Path(__file__).resolve().parents[1] / "docs" / "LOCAL_SERVICE_DESIGN.md").read_text(encoding="utf-8")
    promised = re.findall(r"let go of the store \(up to (\d+) seconds", doc)
    assert [float(s) for s in promised] == [service.REPLACE_WAIT_SECS]


@pytest.mark.parametrize(
    ("theirs", "mine", "older"),
    [
        ("2.7.0a1", "2.7.0a2", True),
        ("2.7.0a2", "2.7.0a1", False),
        ("2.7.0a2", "2.7.0a2", False),
        ("2.7.0rc1", "2.7.0", True),
        ("2.7.0", "2.7.1a1", True),
        ("2.10.0", "2.9.0", False),
        (None, "2.7.0", False),
        ("not a version", "2.7.0", False),
        ("2.6.0", "not a version", False),
    ],
)
def test_only_a_readable_older_version_is_replaced(theirs, mine, older):
    assert service._older(theirs, mine) is older


@pytest.mark.parametrize("name", [":memory:", "file:x.db", "file:x.db?mode=rwc"])
def test_a_store_that_is_not_a_path_is_kept_as_given_and_gets_a_service_of_its_own(tmp_path, monkeypatch, name):
    # Not <cwd>/:memory:, and not a file: name turned into a path. A private
    # in-memory store shared by every client would show each the others' memories.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(service, "_first_process", lambda: False)
    assert service.store_path({"CPERSONA_DB_PATH": name}) == name
    assert service.store_settings({"CPERSONA_DB_PATH": name})["CPERSONA_DB_PATH"] == name
    assert service.own_service({"CPERSONA_DB_PATH": name}) is True
    assert service.own_service({"CPERSONA_DB_PATH": "x.db"}) is False
    assert service.own_service({"CPERSONA_DB_PATH": "memory.db"}) is False
    assert service.own_service({}) is False


def test_an_empty_setting_is_the_setting_unset(tmp_path):
    store = {"CPERSONA_DB_PATH": str(tmp_path / "a.db")}
    unset = service.store_settings(store)
    empty = service.store_settings(store | {"CPERSONA_EXPORT_DIR": "", "CPERSONA_MAX_MEMORIES": ""})
    assert empty == unset
    assert service.differing_settings(service.settings_digest(empty, "s"), service.settings_digest(unset, "s")) == []
    # Unless config reads "" as a value of its own rather than as the default
    # (config.EMBEDDING_API_URL and config.EMBEDDING_MODEL).
    for name in ("EMBEDDING_API_URL", "EMBEDDING_MODEL"):
        assert service.differing_settings(service.store_settings(store | {name: ""}), unset) == [name]


# --- the connection bucket ----------------------------------------------------------


def test_a_keyless_caller_lands_in_its_connection_bucket():
    token = session.CONNECTION.set("abc123")
    try:
        assert session.resolve_session_key("") == ("connection:abc123", False)
        assert session.resolve_session_key(session.TRANSPORT_KEY) == ("connection:abc123", False)
        # A declared key still wins.
        assert session.resolve_session_key("mine") == ("mine", True)
    finally:
        session.CONNECTION.reset(token)
    assert session.resolve_session_key("") == (session.TRANSPORT_KEY, False)


def test_a_keyless_pause_on_one_connection_leaves_another_writing():
    def pause_on(name):
        token = session.CONNECTION.set(name)
        try:
            key, declared = session.resolve_session_key("")
            session.pause_for(key, declared, 60)
        finally:
            session.CONNECTION.reset(token)

    def paused_on(name):
        token = session.CONNECTION.set(name)
        try:
            key, declared = session.resolve_session_key("")
            return session.pause_status_for(key, declared)["paused"]
        finally:
            session.CONNECTION.reset(token)

    pause_on("aaaa1111")
    try:
        assert paused_on("aaaa1111") is True
        assert paused_on("bbbb2222") is False
    finally:
        token = session.CONNECTION.set("aaaa1111")
        session.resume_for(*session.resolve_session_key(""))
        session.CONNECTION.reset(token)


def test_the_full_advisory_reaches_each_connection_once(monkeypatch):
    monkeypatch.setattr(health, "_state", health.FAULT)
    monkeypatch.setattr(health, "_severity", "fault")
    monkeypatch.setattr(health, "_advisory_emitted", False)
    monkeypatch.setattr(health, "_told_sessions", {})
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    first = health.maybe_advisory("connection:aaaa1111", False)
    again = health.maybe_advisory("connection:aaaa1111", False)
    other = health.maybe_advisory("connection:bbbb2222", False)
    assert first["runbook"] != again["runbook"]
    assert other["runbook"] == first["runbook"]


# --- the service's door -------------------------------------------------------------

TOKEN = "service-token"
PORT = 48999


def _service_app(stopping=lambda: False, fails=False):
    seen = {}
    activity = server._Activity()

    async def endpoint(scope, receive, send):
        seen["connection"] = session.CONNECTION.get()
        seen["principal"] = server.acl.current_principal() if server.acl.is_active() else None
        seen["in_flight"] = activity.in_flight
        if fails:
            raise RuntimeError("endpoint failed")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    stopped = []
    app = server._build_local_service_app(TOKEN, PORT, endpoint, lifespan, activity, lambda: stopped.append(1), stopping)
    return app, seen, activity, stopped


async def _call(app, path="/mcp/", method="POST", headers=None, host=f"127.0.0.1:{PORT}"):
    transport = httpx.ASGITransport(app=app)
    # The Host header is set as given; the URL only has to parse.
    async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{PORT}") as client:
        return await client.request(method, path, headers={"host": host, **(headers or {})})


def _auth(**extra):
    return {"Authorization": f"Bearer {TOKEN}", **extra}


@pytest.mark.asyncio
async def test_a_request_without_the_token_never_reaches_the_endpoint():
    app, seen, _, _ = _service_app()
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {TOKEN}"}):
        response = await _call(app, headers=headers)
        assert response.status_code == 401
    assert seen == {}


@pytest.mark.asyncio
async def test_a_request_naming_another_host_is_refused():
    # A page that rebinds its own name to 127.0.0.1 sends its name as Host. Refused
    # before the token is looked at, and on the proof route too, which is served
    # without one.
    app, seen, _, _ = _service_app()
    for host in (f"attacker.example:{PORT}", "127.0.0.1:1", f"127.0.0.1:{PORT}.attacker.example", "127.0.0.1", f"localhost.:{PORT}"):
        response = await _call(app, headers=_auth(), host=host)
        assert response.status_code == 421, host
        response = await _call(app, path=service_proof.PATH, host=host)
        assert response.status_code == 421, host
    assert seen == {}
    # The loopback names, with this service's port, in any case.
    for host in (f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}", f"LocalHost:{PORT}"):
        response = await _call(app, headers=_auth(), host=host)
        assert response.status_code == 200, host


@pytest.mark.asyncio
async def test_a_request_from_a_web_page_on_another_site_is_refused():
    # The HTTP transport's Origin check, made with the token present.
    app, seen, _, _ = _service_app()
    for origin in ("https://attacker.example", "http://attacker.example:48999", "null"):
        response = await _call(app, headers=_auth(Origin=origin))
        assert response.status_code == 403, origin
    assert seen == {}
    response = await _call(app, headers=_auth(Origin=f"http://127.0.0.1:{PORT}"))
    assert response.status_code == 200


# The proof for a nonce, computed here apart from cpersona/_vendored_mcp_common/service_proof.py, so that a
# change to what the service's answer covers fails here rather than moving both sides.
def _proof_by_hand(token: str, nonce: bytes, port: int) -> str:
    key = hmac.new(token.encode(), b"cpersona-proof-key-v1", hashlib.sha256).digest()
    framed = b"".join(len(part).to_bytes(4, "big") + part for part in (b"cpersona-service-proof-v1", nonce, str(port).encode()))
    return hmac.new(key, framed, hashlib.sha256).hexdigest()


def test_the_proof_covers_the_token_the_nonce_and_the_port():
    nonce = bytes(range(32))
    assert service_proof.answer("service-token", nonce, 48999) == _proof_by_hand("service-token", nonce, 48999)
    # Pinned: a relay and a service of different versions must agree on it.
    assert service_proof.answer("service-token", nonce, 48999) == (
        "14b87425aea1f8d63a9699560f9f35ff1de7643a7b78ac6ea3c95d46d452012a"
    )
    others = {
        service_proof.answer("other-token", nonce, 48999),
        service_proof.answer("service-token", bytes(32), 48999),
        service_proof.answer("service-token", nonce, 48998),
    }
    assert len(others) == 3 and service_proof.answer("service-token", nonce, 48999) not in others
    # Not keyed with the token itself: a value that meant something to a check
    # keyed with the token would then be had for the asking.
    plain = hmac.new(b"service-token", nonce, hashlib.sha256).hexdigest()
    assert service_proof.answer("service-token", nonce, 48999) != plain


@pytest.mark.asyncio
async def test_the_proof_is_answered_without_the_token_and_is_not_use():
    app, seen, activity, _ = _service_app()
    before = activity.last
    nonce = os.urandom(service_proof.NONCE_BYTES)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{PORT}") as client:
        response = await client.post(service_proof.PATH, content=nonce)
    assert response.status_code == 200
    assert response.text == _proof_by_hand(TOKEN, nonce, PORT)
    # Nothing behind the door ran, and a proof does not keep the service from idling.
    assert seen == {} and activity.last == before and activity.in_flight == 0


@pytest.mark.asyncio
async def test_the_proof_is_the_only_path_served_without_the_token():
    app, seen, _, stopped = _service_app()
    for method, path in (
        ("GET", "/api/v1/instance"),
        ("POST", "/api/v1/stop"),
        ("GET", "/api/v1/memories"),
        ("POST", "/api/v1/batch"),
        ("POST", f"{service_proof.PATH}/"),
        ("POST", f"{service_proof.PATH}x"),
        ("POST", "/api/v1/proo"),
        ("POST", f"/mcp{service_proof.PATH}"),
        ("POST", "/mcp/"),
    ):
        response = await _call(app, path=path, method=method)
        assert response.status_code == 401, (method, path)
    assert seen == {} and stopped == []


@pytest.mark.asyncio
async def test_the_proof_refuses_what_is_not_a_question_from_this_machine():
    app, seen, _, _ = _service_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{PORT}") as client:
        for size in (0, 31, 33, 4096):
            assert (await client.post(service_proof.PATH, content=b"x" * size)).status_code == 400, size
        nonce = os.urandom(service_proof.NONCE_BYTES)
        refused = await client.post(service_proof.PATH, content=nonce, headers={"Origin": "https://attacker.example"})
        assert refused.status_code == 403
        # Only POST; another method lands on the read API, which answers it as a
        # refusal of the route and reads nothing.
        assert (await client.get(service_proof.PATH)).status_code in (401, 405)
    assert seen == {}
    stopping_app, _, _, _ = _service_app(stopping=lambda: True)
    transport = httpx.ASGITransport(app=stopping_app)
    async with httpx.AsyncClient(transport=transport, base_url=f"http://127.0.0.1:{PORT}") as client:
        # A client that proved this connection would send its request to a service
        # about to close it.
        assert (await client.post(service_proof.PATH, content=nonce)).status_code == 503


async def _proof_held_back(app, headers):
    """The status the proof route answers a question whose body never comes."""
    sent = []

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": service_proof.PATH,
        "raw_path": service_proof.PATH.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", f"127.0.0.1:{PORT}".encode()), *headers],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", PORT),
    }
    await asyncio.wait_for(app(scope, receive, send), 2.0)
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


@pytest.mark.asyncio
async def test_the_proof_reads_no_body_but_a_nonce_and_waits_for_it_briefly(monkeypatch):
    # Answered without the token: a body of another declared length is refused
    # unread, and one held back is given up on, so neither can hold the service.
    app, seen, _, _ = _service_app()
    monkeypatch.setattr(service_proof, "BODY_WAIT_SECS", 30.0)
    for headers in ([(b"content-length", b"64")], [(b"content-length", b"999999999")], [(b"transfer-encoding", b"chunked")], []):
        assert await _proof_held_back(app, headers) == 400, headers
    monkeypatch.setattr(service_proof, "BODY_WAIT_SECS", 0.2)
    assert await _proof_held_back(app, [(b"content-length", b"32")]) == 408
    assert seen == {}


def test_a_proof_question_held_back_does_not_keep_the_service_from_stopping(monkeypatch):
    # The service waits for the requests it is running before it stops; a question
    # whose nonce never comes must not be one of them, or anything on the machine
    # could keep a stopped or replaced service holding its store.
    monkeypatch.setattr(service_proof, "BODY_WAIT_SECS", 0.3)
    import uvicorn

    async def run():
        socks, _ = listen.loopback()
        port = socks[0].getsockname()[1]
        holder = {}

        def stop():
            holder["stopping"] = True
            holder["server"].should_exit = True

        async def endpoint(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        @contextlib.asynccontextmanager
        async def lifespan(_app):
            yield

        app = server._build_local_service_app(
            TOKEN, port, endpoint, lifespan, server._Activity(), stop, lambda: holder.get("stopping", False)
        )
        holder["server"] = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="warning"))
        serving = asyncio.create_task(holder["server"].serve(sockets=socks))
        try:
            while not holder["server"].started:
                await asyncio.sleep(0.02)
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                f"POST {service_proof.PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Length: 32\r\n\r\n".encode()
            )
            await writer.drain()
            await asyncio.sleep(0.1)
            stop()
            done, _ = await asyncio.wait({serving}, timeout=3.0)
            writer.close()
            return bool(done)
        finally:
            holder["server"].force_exit = True
            await asyncio.wait({serving}, timeout=5.0)
            for sock in socks:
                sock.close()

    assert asyncio.run(run()), "the service was still running 3 seconds after it was asked to stop"


@pytest.mark.asyncio
async def test_every_request_counts_as_use():
    # The heartbeat is a request to /api/v1/instance: if a request did not move the
    # last use, an open but quiet client would see its service stop under it.
    app, _, activity, _ = _service_app()
    for path, method in (("/mcp/", "POST"), ("/api/v1/instance", "GET")):
        activity.last -= 1000
        before = time.monotonic()
        response = await _call(app, path=path, method=method, headers=_auth())
        assert response.status_code == 200
        assert activity.last >= before, path
        assert activity.idle_for() < 5


@pytest.mark.asyncio
async def test_the_connection_name_becomes_the_bucket_and_a_malformed_one_is_ignored():
    app, seen, activity, _ = _service_app()
    response = await _call(app, headers=_auth(**{service.CONNECTION_HEADER: "0123abcd0123abcd"}))
    assert response.status_code == 200
    assert seen["connection"] == "0123abcd0123abcd"
    assert seen["in_flight"] == 1 and activity.in_flight == 0
    # The name belongs to the request: once it is answered the caller's context no
    # longer carries it, or the next request without a name lands in this bucket.
    assert session.CONNECTION.get() is None
    await _call(app, headers=_auth(**{service.CONNECTION_HEADER: "not a name!"}))
    assert seen["connection"] is None
    assert session.CONNECTION.get() is None
    # A caller that already had a connection gets its own back, not a blank one.
    caller = session.CONNECTION.set("feedfacefeedface")
    try:
        await _call(app, headers=_auth(**{service.CONNECTION_HEADER: "0123abcd0123abcd"}))
        assert seen["connection"] == "0123abcd0123abcd"
        assert session.CONNECTION.get() == "feedfacefeedface"
        await _call(app, headers=_auth(**{service.CONNECTION_HEADER: "not a name!"}))
        assert seen["connection"] is None
        assert session.CONNECTION.get() == "feedfacefeedface"
        # A request that names no connection runs in no bucket, and the caller still
        # gets its own connection back: without this, a request lacking the header
        # either lands in the caller's bucket or leaves the caller with none.
        seen.clear()
        await _call(app, headers=_auth())
        assert "connection" in seen and seen["connection"] is None
        assert session.CONNECTION.get() == "feedfacefeedface"
        # An endpoint that raises still hands the caller its connection back, or the
        # failed request's name stays on the caller and the next unnamed request
        # lands in that bucket.
        failing, failing_seen, failing_activity, _ = _service_app(fails=True)
        with pytest.raises(RuntimeError, match="endpoint failed"):
            await _call(failing, headers=_auth(**{service.CONNECTION_HEADER: "0123abcd0123abcd"}))
        assert failing_seen["connection"] == "0123abcd0123abcd"
        assert failing_activity.in_flight == 0
        assert session.CONNECTION.get() == "feedfacefeedface"
    finally:
        session.CONNECTION.reset(caller)
    # The same holds with no connection of the caller's own: a failed named request
    # does not leave its name behind.
    failing, failing_seen, _, _ = _service_app(fails=True)
    with pytest.raises(RuntimeError, match="endpoint failed"):
        await _call(failing, headers=_auth(**{service.CONNECTION_HEADER: "0123abcd0123abcd"}))
    assert failing_seen["connection"] == "0123abcd0123abcd"
    assert session.CONNECTION.get() is None


@pytest.mark.asyncio
async def test_only_listed_paths_reach_anything():
    app, seen, _, _ = _service_app()
    response = await _call(app, path="/anything", headers=_auth())
    assert response.status_code == 404
    assert seen == {}


@pytest.mark.asyncio
async def test_with_an_acl_every_request_is_the_local_principal(monkeypatch):
    principal = server.acl.Principal(server.acl.LOCAL_CLIENT_ID)
    monkeypatch.setattr(server.acl, "is_active", lambda: True)
    holder = {}
    monkeypatch.setattr(server.acl, "set_principal", lambda p: holder.setdefault("p", p) and "tok")
    monkeypatch.setattr(server.acl, "reset_principal", lambda t: holder.setdefault("reset", t))
    monkeypatch.setattr(server.acl, "current_principal", lambda: holder.get("p"), raising=False)
    app, seen, _, _ = _service_app()
    await _call(app, headers=_auth())
    assert holder["p"] == principal
    assert holder["reset"] == "tok"


@pytest.mark.asyncio
async def test_instance_answers_who_it_is_and_refuses_while_stopping(monkeypatch):
    monkeypatch.setenv("CPERSONA_SERVICE_KEY", "k1")
    monkeypatch.setenv("CPERSONA_SERVICE_SETTINGS", json.dumps({"CPERSONA_X": "h"}))
    app, _, _, _ = _service_app()
    body = (await _call(app, path="/api/v1/instance", method="GET", headers=_auth())).json()
    assert body["service"] == "cpersona" and body["key"] == "k1" and body["settings"] == {"CPERSONA_X": "h"}
    assert body["version"] == server.__version__
    app, _, _, _ = _service_app(stopping=lambda: True)
    response = await _call(app, path="/api/v1/instance", method="GET", headers=_auth())
    assert response.status_code == 503 and "key" not in response.json()


@pytest.mark.asyncio
async def test_a_message_that_arrives_while_stopping_is_not_run():
    # The relay takes the 503 as a message that was not read and sends it to the
    # next service; run here, it would land in a service on its way out.
    app, seen, _, _ = _service_app(stopping=lambda: True)
    response = await _call(app, headers=_auth())
    assert response.status_code == 503 and response.json() == {"service": "cpersona", "stopping": True}
    assert seen == {}
    app, seen, _, _ = _service_app()
    assert (await _call(app, headers=_auth())).status_code == 200 and "connection" in seen


@pytest.mark.asyncio
async def test_stop_asks_the_server_to_exit():
    app, _, _, stopped = _service_app()
    assert (await _call(app, path="/api/v1/stop", headers=_auth())).status_code == 200
    assert stopped == [1]
    assert (await _call(app, path="/api/v1/stop", method="GET", headers=_auth())).status_code == 405


# --- the idle stop ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_service_stops_once_idle_and_not_before():
    activity = server._Activity()
    stopped = []
    activity.last -= 10
    await asyncio.wait_for(server._idle_watch(activity, lambda: stopped.append(1), 5, interval=0.01), 1)
    assert stopped == [1]


@pytest.mark.asyncio
async def test_a_request_in_progress_or_a_recent_one_keeps_it_running():
    activity = server._Activity()
    stopped = []
    activity.last -= 10
    activity.in_flight = 1
    watch = asyncio.create_task(server._idle_watch(activity, lambda: stopped.append(1), 5, interval=0.01))
    await asyncio.sleep(0.05)
    assert stopped == []
    activity.in_flight = 0
    activity.last = __import__("time").monotonic()
    await asyncio.sleep(0.05)
    assert stopped == []
    watch.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await watch


@pytest.mark.asyncio
async def test_zero_never_stops():
    activity = server._Activity()
    activity.last -= 10_000
    stopped = []
    await asyncio.wait_for(server._idle_watch(activity, lambda: stopped.append(1), 0, interval=0.01), 1)
    assert stopped == []


# --- the relay's recovery -----------------------------------------------------------


class _Client:
    def __init__(self, fail_first):
        self.fail_first = fail_first
        self.urls = []

    async def post(self, url, content, headers):
        self.urls.append((url, headers.get("Authorization"), headers.get(service.CONNECTION_HEADER)))
        if len(self.urls) <= self.fail_first:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})


@pytest.mark.asyncio
async def test_a_message_recovery_clears_is_sent_again_to_the_service_found():
    client = _Client(fail_first=1)
    out = asyncio.Queue()

    async def recover(target, sent_with):
        target.url, target.token = "http://127.0.0.1:2/mcp/", "new"
        return None

    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", headers={service.CONNECTION_HEADER: "c1"}, recover=recover)
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert client.urls == [("http://127.0.0.1:1/mcp/", "Bearer old", "c1"), ("http://127.0.0.1:2/mcp/", "Bearer new", "c1")]
    assert isinstance(out.get_nowait(), list)


@pytest.mark.asyncio
async def test_recovery_is_tried_once_and_a_failure_is_reported():
    client = _Client(fail_first=5)
    out = asyncio.Queue()
    calls = []

    async def recover(target, sent_with):
        calls.append(1)
        return None

    target = proxy_stdio.Target(url="u", token="t", recover=recover)
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert calls == [1] and len(client.urls) == 2
    assert isinstance(out.get_nowait(), proxy_stdio._ErrorFor)

    client, out, calls = _Client(fail_first=1), asyncio.Queue(), []

    async def cannot(target, sent_with):
        calls.append(1)
        return "the reason recovery gives"

    target = proxy_stdio.Target(url="u", token="t", recover=cannot)
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert len(client.urls) == 1
    error = out.get_nowait()
    assert isinstance(error, proxy_stdio._ErrorFor) and error.message == "the reason recovery gives"


class _TimesOut(_Client):
    async def post(self, url, content, headers):
        self.urls.append(url)
        raise httpx.ReadTimeout("no answer")


@pytest.mark.asyncio
async def test_a_message_that_may_have_been_sent_is_never_sent_again():
    # A timeout or a dropped answer may follow a call that ran: sending it again
    # could store a memory twice. Only "nothing listens" is retried.
    client = _TimesOut(fail_first=0)
    out = asyncio.Queue()
    calls = []

    async def recover(target, sent_with):
        calls.append(1)
        return None

    target = proxy_stdio.Target(url="u", token="t", recover=recover)
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert client.urls == ["u"] and calls == []
    assert isinstance(out.get_nowait(), proxy_stdio._ErrorFor)


@pytest.mark.asyncio
async def test_a_remote_target_is_not_retried():
    client = _Client(fail_first=1)
    out = asyncio.Queue()
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, proxy_stdio.Target(url="u", token=""))
    assert len(client.urls) == 1
    assert isinstance(out.get_nowait(), proxy_stdio._ErrorFor)


class _Answers(_Client):
    """Answers the first ``len(statuses)`` posts with those statuses, then 200."""

    def __init__(self, *statuses):
        super().__init__(fail_first=0)
        self.statuses = list(statuses)

    async def post(self, url, content, headers):
        self.urls.append((url, headers.get("Authorization"), headers.get(service.CONNECTION_HEADER)))
        if self.statuses:
            return httpx.Response(self.statuses.pop(0), json={"error": "x"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 503])
async def test_a_message_the_local_service_refused_unread_is_recovered(status):
    # 401: the token is not the service's (its port is another program's now);
    # 503: the service is stopping. Nothing ran, so recovery's rules apply: the
    # same service takes the message again.
    client, out, calls = _Answers(status), asyncio.Queue(), []

    async def recover(target, sent_with):
        calls.append(sent_with)
        target.url = "http://127.0.0.1:2/mcp/"
        return None

    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", recover=recover)
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert calls == ["old"]
    assert [url[0] for url in client.urls] == ["http://127.0.0.1:1/mcp/", "http://127.0.0.1:2/mcp/"]
    assert isinstance(out.get_nowait(), list)


@pytest.mark.asyncio
async def test_a_refused_message_is_not_resent_to_a_replaced_service(monkeypatch):
    monkeypatch.setattr(service, "ensure", lambda **_: _found(started=True))
    client, out = _Answers(401), asyncio.Queue()
    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", recover=service._recoverer("c1"))
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert len(client.urls) == 1
    assert out.get_nowait().message == service.RESTARTED


@pytest.mark.asyncio
@pytest.mark.parametrize(("relay", "status"), [("remote", 401), ("remote", 503), ("local", 500), ("local", 404)])
async def test_only_the_local_relay_recovers_and_only_an_unread_message(relay, status):
    # A remote server's 401 or 503 is that server's answer, and a 500 may follow a
    # call that ran: none is sent again.
    calls = []

    async def recover(target, sent_with):
        calls.append(sent_with)
        return None

    target = proxy_stdio.Target(url="u", token="t", recover=recover if relay == "local" else None)
    client, out = _Answers(status), asyncio.Queue()
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert len(client.urls) == 1 and calls == []
    assert out.get_nowait().message.startswith(f"Remote returned HTTP {status}")


@pytest.mark.asyncio
async def test_a_relay_without_a_service_asks_again_with_each_request(monkeypatch):
    # Its first attempt found none (a busy service, say). Each request asks once
    # more, without the long wait; one that still finds none is answered with why,
    # and the first service found is used without telling the client it was
    # replaced: it never had one.
    attempts = [service.ServiceError("the reason it could not be had"), _found(started=True)]
    asked = []

    def ensure(**kwargs):
        asked.append(kwargs)
        found = attempts.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(service, "ensure", ensure)
    client, out = _Client(fail_first=0), asyncio.Queue()
    target = proxy_stdio.Target(url="", token="", headers={service.CONNECTION_HEADER: "c1"}, recover=service._recoverer("c1"))
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert client.urls == []
    assert out.get_nowait().message == "the reason it could not be had"
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":2,"method":"x"}', {}, out, None, target)
    assert client.urls == [("http://127.0.0.1:2/mcp/", "Bearer new", "c1")]
    assert isinstance(out.get_nowait(), list)
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":3,"method":"x"}', {}, out, None, target)
    assert len(client.urls) == 2 and isinstance(out.get_nowait(), list)
    assert asked == [{"connection": "c1", "patient": False}] * 2


@pytest.mark.asyncio
async def test_two_requests_of_a_relay_without_a_service_find_it_once(monkeypatch):
    # The second request asks while the first one's search is still running, so it
    # waits for it; it then uses the service the first one found.
    asked, entered, both_asking = [], [], threading.Event()

    def ensure(**kwargs):
        asked.append(kwargs)
        both_asking.wait(5)  # the order is fixed here, not left to the scheduler
        return _found(started=True)

    monkeypatch.setattr(service, "ensure", ensure)
    recover = service._recoverer("c1")

    async def recover_counted(target, sent_with):
        entered.append(sent_with)
        if len(entered) == 2:
            both_asking.set()
        return await recover(target, sent_with)

    target = proxy_stdio.Target(url="", token="", recover=recover_counted)
    client, out = _Client(fail_first=0), asyncio.Queue()
    await asyncio.wait_for(
        asyncio.gather(
            proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target),
            proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":2,"method":"x"}', {}, out, None, target),
        ),
        10,
    )
    assert entered == [None, None] and both_asking.is_set()
    assert len(asked) == 1 and [url[0] for url in client.urls] == ["http://127.0.0.1:2/mcp/"] * 2


def _found(started, url="http://127.0.0.1:2/mcp/", token="new"):
    return service.Service("k", url, token, 4242, started)


@pytest.mark.asyncio
async def test_a_recovery_that_waited_in_vain_is_not_waited_for_again(monkeypatch):
    # The service this relay used still holds its store but cannot be reached. The
    # first message that fails waits for it. The messages after it look once and
    # are answered at once, until a service is found; a failure of that one is
    # waited for again.
    attempts = [
        service.ServiceError("it holds the store and does not answer"),
        service.ServiceError("it holds the store and does not answer"),
        _found(started=True),
        service.ServiceError("the new one does not answer either"),
    ]
    asked = []

    def ensure(**kwargs):
        asked.append(kwargs)
        found = attempts.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(service, "ensure", ensure)
    client, out = _Client(fail_first=99), asyncio.Queue()
    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", recover=service._recoverer("c1"))
    for number in range(1, 5):
        line = b'{"jsonrpc":"2.0","id":%d,"method":"x"}' % number
        await proxy_stdio._forward(client, line, {}, out, None, target)
    # ensure() waits unless it is told not to.
    assert [found.get("patient", True) for found in asked] == [True, False, False, True]
    assert all(found["connection"] == "c1" for found in asked)
    answers = [out.get_nowait().message for _ in range(4)]
    stopped = "The local CPersona service stopped and could not be started again: "
    assert answers == [
        stopped + "it holds the store and does not answer",
        stopped + "it holds the store and does not answer",
        service.RESTARTED,
        stopped + "the new one does not answer either",
    ]
    # Nothing was sent twice: each message went out once, the last one to the new service.
    assert [url[:2] for url in client.urls] == [("http://127.0.0.1:1/mcp/", "Bearer old")] * 3 + [
        ("http://127.0.0.1:2/mcp/", "Bearer new")
    ]


@pytest.mark.asyncio
async def test_a_service_that_answered_again_is_waited_for_the_next_time_it_fails(monkeypatch):
    # The recovery that looked once found the same service answering after all. That
    # ends the looking-once: the next failure is a new one, and is waited for.
    same = _found(started=False, url="http://127.0.0.1:1/mcp/", token="old")
    attempts = [service.ServiceError("not yet"), same, service.ServiceError("gone again")]
    asked = []

    def ensure(**kwargs):
        asked.append(kwargs)
        found = attempts.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(service, "ensure", ensure)
    client, out = _Client(fail_first=99), asyncio.Queue()
    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", recover=service._recoverer("c1"))
    for number in range(1, 4):
        line = b'{"jsonrpc":"2.0","id":%d,"method":"x"}' % number
        await proxy_stdio._forward(client, line, {}, out, None, target)
    assert [found.get("patient", True) for found in asked] == [True, False, True]
    answers = [out.get_nowait().message for _ in range(3)]
    assert answers[0].endswith("not yet") and answers[2].endswith("gone again")
    # The second message was sent again to the service that answered, and that send failed.
    assert answers[1].startswith("Remote request failed") and len(client.urls) == 4


@pytest.mark.asyncio
async def test_a_request_is_not_resent_to_a_service_started_anew(monkeypatch):
    # A new service holds none of the in-memory state the old one had for this
    # connection (a keyless no-persist pause), so the client is told before
    # anything more is sent; the next request goes to the new service.
    monkeypatch.setattr(service, "ensure", lambda **_: _found(started=True))
    client, out = _Client(fail_first=1), asyncio.Queue()
    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", recover=service._recoverer("c1"))
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert len(client.urls) == 1
    error = out.get_nowait()
    assert isinstance(error, proxy_stdio._ErrorFor) and error.message == service.RESTARTED
    assert "no-persist pause" in error.message and "not sent" in error.message
    assert (target.url, target.token) == ("http://127.0.0.1:2/mcp/", "new")
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":2,"method":"x"}', {}, out, None, target)
    assert client.urls[1][:2] == ("http://127.0.0.1:2/mcp/", "Bearer new")
    assert isinstance(out.get_nowait(), list)


@pytest.mark.asyncio
async def test_a_request_is_resent_to_a_service_that_was_already_running(monkeypatch):
    # The same service (same token): nothing it held for this connection was lost.
    monkeypatch.setattr(service, "ensure", lambda **_: _found(started=False, token="same"))
    client, out = _Client(fail_first=1), asyncio.Queue()
    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="same", recover=service._recoverer("c1"))
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert [url[:2] for url in client.urls] == [("http://127.0.0.1:1/mcp/", "Bearer same"), ("http://127.0.0.1:2/mcp/", "Bearer same")]
    assert isinstance(out.get_nowait(), list)


@pytest.mark.asyncio
async def test_a_request_is_not_resent_to_a_service_another_relay_started(monkeypatch):
    # Another relay of the same store restarted the service first, so this relay
    # finds it running rather than starting it. It is still a new process, without
    # this connection's no-persist pause; its token says so.
    monkeypatch.setattr(service, "ensure", lambda **_: _found(started=False, token="new"))
    client, out = _Client(fail_first=1), asyncio.Queue()
    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", recover=service._recoverer("c1"))
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert len(client.urls) == 1
    assert out.get_nowait().message == service.RESTARTED
    assert (target.url, target.token) == ("http://127.0.0.1:2/mcp/", "new")


@pytest.mark.asyncio
async def test_two_requests_that_fail_together_are_both_told_of_the_new_service(monkeypatch):
    # Both were sent to the old service. The second one's failure comes back only
    # after the first one's recovery has started the new service and pointed the
    # target at it, so the target already carries the new token when the second
    # recovers. Neither may run on the new service unannounced: the old service's
    # no-persist pause is gone for both.
    found = iter([_found(started=True, token="new"), _found(started=False, token="new")])
    monkeypatch.setattr(service, "ensure", lambda **_: next(found))
    second_sent, first_recovered = asyncio.Event(), asyncio.Event()
    posts = []

    class Client:
        # The order is fixed by events, not left to the scheduler: both requests
        # go to the old service, the first fails, and the second fails only once
        # the first's recovery is over.
        async def post(self, url, content, headers):
            request = json.loads(content)["id"]
            posts.append((url, headers.get("Authorization"), request))
            if request == 1:
                await second_sent.wait()
            elif len(posts) == 2:
                second_sent.set()
                await first_recovered.wait()
            raise httpx.ConnectError("refused")

    recover = service._recoverer("c1")

    async def recover_then_mark(target, sent_with):
        try:
            return await recover(target, sent_with)
        finally:
            first_recovered.set()

    out = asyncio.Queue()
    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", recover=recover_then_mark)
    await asyncio.wait_for(
        asyncio.gather(
            proxy_stdio._forward(Client(), b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target),
            proxy_stdio._forward(Client(), b'{"jsonrpc":"2.0","id":2,"method":"x"}', {}, out, None, target),
        ),
        5,
    )
    assert posts == [("http://127.0.0.1:1/mcp/", "Bearer old", 1), ("http://127.0.0.1:1/mcp/", "Bearer old", 2)]
    answers = [out.get_nowait(), out.get_nowait()]
    assert [a.message for a in answers] == [service.RESTARTED, service.RESTARTED]


def test_a_service_records_itself_and_removes_only_its_own_record(monkeypatch, tmp_path):
    # The service writes its record once it listens, so no relay killed while it
    # waits can leave it running unrecorded; and it removes the record as it ends,
    # but not one another service wrote.
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("CPERSONA_DB_PATH", str(tmp_path / "a.db"))
    service.advertise("k", 4321, "mine", "salt", {"CPERSONA_DB_PATH": "d"})
    info = service._read_info("k")
    assert info["pid"] == os.getpid() and info["port"] == 4321 and info["token"] == "mine"
    assert info["salt"] == "salt" and info["settings"] == {"CPERSONA_DB_PATH": "d"}
    assert info["version"] == service.__version__ and info["store"] == str(tmp_path / "a.db")
    assert service._proves(info)
    service.withdraw("k", "someone-else")
    assert service._read_info("k") is not None
    service.withdraw("k", "mine")
    assert service._read_info("k") is None
    service.withdraw("k", "mine")  # nothing left to remove


def test_a_record_that_cannot_be_removed_does_not_keep_the_service_from_ending(monkeypatch, tmp_path, caplog):
    # On Windows a record another process has open cannot be removed. Left behind,
    # it is no harm: a relay asks the liveness lock before it follows a record.
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("CPERSONA_DB_PATH", str(tmp_path / "a.db"))
    service.advertise("k", 4321, "mine", "salt", {})

    def refused(path):
        raise PermissionError(13, "in use", path)

    monkeypatch.setattr(service.os, "remove", refused)
    with caplog.at_level(logging.WARNING, logger=service.logger.name):
        service.withdraw("k", "mine")
    assert service._read_info("k") is not None and "was not removed" in caplog.text


def test_a_record_is_written_while_a_reader_briefly_holds_it(monkeypatch, tmp_path):
    # On Windows a file another process has open cannot be replaced, and the relay
    # that started the service reads for its record every 50 ms.
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("CPERSONA_DB_PATH", str(tmp_path / "a.db"))
    real, refusals = os.replace, []

    def replace(src, dst):
        if len(refusals) < 2:
            refusals.append(dst)
            raise PermissionError(13, "in use", dst)
        real(src, dst)

    monkeypatch.setattr(service.os, "replace", replace)
    service.advertise("k", 4321, "mine", "salt", {})
    assert len(refusals) == 2 and service._read_info("k")["token"] == "mine"
    # A refusal that lasts is not waited out for ever.
    monkeypatch.setattr(service.os, "replace", lambda src, dst: (_ for _ in ()).throw(PermissionError(13, "in use")))
    started = time.monotonic()
    with pytest.raises(PermissionError):
        resident.replace_file(str(tmp_path / "x"), str(tmp_path / "y"), wait=0.2)
    assert time.monotonic() - started < 2.0
    assert not [name for name in os.listdir(tmp_path) if ".tmp." in name]


def test_a_later_version_of_the_proof_counts_as_a_service_that_proves_itself():
    # Taking a later mark for an earlier version's would have this client ask a newer
    # service to stop, unproven, and start its own over it.
    assert service._proves({"proof": service_proof.VERSION})
    assert service._proves({"proof": service_proof.VERSION + 1})
    for mark in (None, 0, True, "1", 1.0):
        assert not service._proves({"proof": mark}), mark
    assert not service._proves({})


@pytest.mark.skipif(os.name == "nt", reason="Windows does not let a process remove its working directory")
def test_a_removed_working_directory_is_reported_as_a_service_error(monkeypatch, tmp_path):
    # A relative store path is resolved against the working directory; with that
    # directory gone, the relay still answers its client with the reason.
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    with pytest.raises(service.ServiceError):
        service.ensure({"CPERSONA_DB_PATH": "data/cpersona.db"}, connection="c1")


@pytest.mark.asyncio
async def test_a_failed_recovery_tells_the_client_why(monkeypatch):
    reason = "the CPersona service for /a.db is running with other settings: CPERSONA_MAX_MEMORIES differ."

    def refuse(**_):
        raise service.SettingsMismatch(reason)

    monkeypatch.setattr(service, "ensure", refuse)
    client, out = _Client(fail_first=1), asyncio.Queue()
    target = proxy_stdio.Target(url="http://127.0.0.1:1/mcp/", token="old", recover=service._recoverer("c1"))
    await proxy_stdio._forward(client, b'{"jsonrpc":"2.0","id":1,"method":"x"}', {}, out, None, target)
    assert len(client.urls) == 1
    error = out.get_nowait()
    assert reason in error.message and "ConnectError" not in error.message


# --- the command --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "relay"),
        ({"CPERSONA_TRANSPORT": "stdio"}, "relay"),
        # 2.7.0b1: no longer read; the client is relayed all the same.
        ({"CPERSONA_LOCAL_SERVICE": "off"}, "relay"),
        ({"CPERSONA_TRANSPORT": "streamable-http"}, "serve"),
        ({"CPERSONA_TRANSPORT": "local-service"}, "serve"),
        # Relayed too, to a service of its own (test_270b1_own_service.py).
        ({"CPERSONA_DB_PATH": ":memory:"}, "relay"),
    ],
)
def test_the_command_relays_only_a_stdio_launch(monkeypatch, env, expected):
    for name in ("CPERSONA_TRANSPORT", "CPERSONA_LOCAL_SERVICE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    ran = []
    monkeypatch.setattr(sys, "argv", ["cpersona"])
    monkeypatch.setattr(service, "run_relay", lambda: ran.append("relay"))
    monkeypatch.setattr(server, "serve", lambda: ran.append("serve"))
    entry.run()
    assert ran == [expected]


@pytest.mark.parametrize("launch", ["server.py", "python -m cpersona"])
@pytest.mark.parametrize(
    ("env", "expected"), [({}, "relay"), ({"CPERSONA_LOCAL_SERVICE": "off"}, "relay"), ({"CPERSONA_TRANSPORT": "streamable-http"}, "serve")]
)
def test_every_documented_launch_makes_the_command_s_choice(monkeypatch, launch, env, expected):
    """A git-clone install starts ``python server.py`` from the repository root, and
    ``python -m cpersona`` is the other documented launch. Both must make the choice
    the console script makes: a stdio launch relays to the local service. The root
    shim of 2.7.0a1 imported the server's own ``run`` and served in its process, so
    every client started that way was a second processing path beside the service."""
    for name in ("CPERSONA_TRANSPORT", "CPERSONA_LOCAL_SERVICE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    ran = []
    monkeypatch.setattr(sys, "argv", [launch])
    monkeypatch.setattr(service, "run_relay", lambda: ran.append("relay"))
    monkeypatch.setattr(server, "serve", lambda: ran.append("serve"))
    # Recorded rather than run, so a shim that bypasses the entry fails here
    # instead of starting a real stdio server and waiting on the test's stdin.
    monkeypatch.setattr(server, "run", lambda: ran.append("server.run, in process"))
    if launch == "server.py":
        runpy.run_path(str(Path(__file__).resolve().parents[1] / "server.py"), run_name="__main__")
    else:
        runpy.run_module("cpersona", run_name="__main__")
    assert ran == [expected]


def test_the_local_service_counts_as_serving_the_local_user(monkeypatch):
    for name, local in (("stdio", True), ("local-service", True), ("streamable-http", False)):
        monkeypatch.setenv("CPERSONA_TRANSPORT", name)
        assert config.serves_local_user() is local
        assert config.shared_transport() is (name == "streamable-http")
    config.validate_transport()


def test_the_local_service_will_not_start_without_its_token(monkeypatch):
    monkeypatch.setenv("CPERSONA_TRANSPORT", "local-service")
    monkeypatch.delenv("CPERSONA_SERVICE_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="CPERSONA_SERVICE_TOKEN"):
        server._preflight_http_auth()
    monkeypatch.setenv("CPERSONA_SERVICE_TOKEN", "t")
    server._preflight_http_auth()


# --- the Windows launcher -----------------------------------------------------------


@pytest.fixture
def windows_spawn(monkeypatch, tmp_path):
    """Run _spawn's Windows branch here, with subprocess.run recorded instead of run."""
    for name, value in (("DETACHED_PROCESS", 0x8), ("CREATE_NEW_PROCESS_GROUP", 0x200), ("CREATE_NO_WINDOW", 0x08000000)):
        monkeypatch.setattr(service.subprocess, name, value, raising=False)
    monkeypatch.setattr(service.os, "name", "nt")
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs)
        behaviour = calls_behaviour[0]
        if isinstance(behaviour, BaseException):
            raise behaviour
        return service.subprocess.CompletedProcess(args, 0, stdout=behaviour, stderr="")

    calls_behaviour = ["4242\n"]
    monkeypatch.setattr(service.subprocess, "run", run)
    return calls, calls_behaviour, str(tmp_path / "s.log")


def test_the_windows_launcher_does_not_inherit_the_relay_stdin(windows_spawn):
    # Restarting a service runs while the relay's reader thread has a read pending on
    # its stdin; a launcher that inherits that pipe waited on it at startup on Windows.
    calls, _, log = windows_spawn
    assert service._spawn({}, log).pid == 4242
    assert calls[0]["stdin"] is service.subprocess.DEVNULL
    assert calls[0]["creationflags"] & detach.CREATE_BREAKAWAY_FROM_JOB


def test_a_launcher_that_hangs_or_fails_is_a_service_error(windows_spawn):
    calls, behaviour, log = windows_spawn
    behaviour[0] = service.subprocess.TimeoutExpired("python", 60)
    with pytest.raises(service.ServiceError, match="launcher failed"):
        service._spawn({}, log)
    behaviour[0] = "not a pid"
    with pytest.raises(service.ServiceError, match="launcher failed"):
        service._spawn({}, log)


# --- real services ------------------------------------------------------------------


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path / "svc"))
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(service.SETTING_PREFIXES)
    } | {
        "CPERSONA_SERVICE_DIR": str(tmp_path / "svc"),
        "CPERSONA_DB_PATH": str(tmp_path / "a.db"),
        "EMBEDDING_MODE": "none",
        "CPERSONA_DASHBOARD_STORES": "false",
        "CPERSONA_UPDATE_CHECK": "false",
    }
    yield env
    service.stop()


def test_clients_of_one_store_share_one_service(isolated, monkeypatch):
    first = service.ensure(isolated)
    assert first.started
    second = service.ensure(isolated)
    assert (second.key, second.url, second.pid, second.started) == (first.key, first.url, first.pid, False)
    info = json.loads((open(os.path.join(isolated["CPERSONA_SERVICE_DIR"], f"{first.key}.json")).read()))
    if os.name != "nt":
        assert oct(os.stat(os.path.join(isolated["CPERSONA_SERVICE_DIR"], f"{first.key}.json")).st_mode & 0o777) == "0o600"
    # Recorded by the service itself: its own process id (on Windows the relay starts
    # a launcher, and in a virtual environment the service is the child of another
    # process), and the mark of a service that proves itself.
    assert info["token"] == first.token and info["pid"] == first.pid and service._proves(info)
    assert service.instance(info["port"], first.token)["pid"] == first.pid
    # It does not answer as the service to a client without its token.
    assert service._probe(info["port"], "another-token") == (service.ABSENT, None)

    with pytest.raises(service.SettingsMismatch, match="CPERSONA_MAX_MEMORIES") as caught:
        service.ensure(isolated | {"CPERSONA_MAX_MEMORIES": "7"})
    assert "7" not in str(caught.value).replace(isolated["CPERSONA_DB_PATH"], "")

    assert service._liveness_held(first.key)
    # bug-1040: the service holds the lock a 2.7.0a1 service of this store would
    # hold, so a client still on 2.7.0a1 is refused rather than starting a second
    # writer beside it, and a relay of this version does not take that lock for a
    # 2.7.0a1 service to stop.
    store = service.store_path(isolated)
    legacy = _a1_key(store)
    assert service._liveness_held(legacy)
    with pytest.raises(service.ServiceError, match="was not started"):
        service._running(legacy, store, service.store_settings(isolated), None, patient=False)
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 0.5)
    assert service.ensure(isolated).pid == first.pid
    assert service.stop(first.key) == [first.key]
    # It removes its record as it ends.
    deadline = time.monotonic() + 10
    while service._read_info(first.key) is not None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert service._read_info(first.key) is None
    # A stopping or stopped service is not reused: the next client gets a new one,
    # once the stopping one has let go of the store.
    third = service.ensure(isolated)
    assert third.started and third.pid != first.pid


# --- the service records ------------------------------------------------------------


def _record(env, port, *, pid=None, token="t", salt="s", proves=True):
    """Write the record a started service would have, for ``env``'s store.

    ``proves=False`` writes it as the relay of a version before services recorded
    themselves did: without the mark that the service answers proofs.
    """
    key = service.service_key(service.store_path(env))
    fileperms.makedirs_private(service.service_dir())
    info = {"key": key, "port": port, "pid": os.getpid() if pid is None else pid, "token": token, "salt": salt}
    service._write_info(key, info | ({"proof": service_proof.VERSION} if proves else {}))
    return key


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
def test_a_service_record_that_is_not_a_private_file_is_refused(isolated, tmp_path):
    key = _record(isolated, 1)
    path = service._info_path(key)
    assert service._read_info(key)["port"] == 1
    os.chmod(path, 0o644)
    assert service._read_info(key) is None
    os.chmod(path, 0o600)
    planted = tmp_path / "planted.json"
    planted.write_text(json.dumps({"port": 2, "token": "theirs"}))
    os.chmod(planted, 0o600)
    os.remove(path)
    os.symlink(planted, path)
    assert service._read_info(key) is None


def test_the_permissions_check_covers_the_service_records(isolated, monkeypatch):
    key = _record(isolated, 1)
    with open(service.log_path(key), "w") as fh:
        fh.write("started\n")
    monkeypatch.setattr(config, "DB_PATH", isolated["CPERSONA_DB_PATH"])
    owned = {p.path: p.kind for p in checks.owned_paths()}
    assert owned[service._info_path(key)] == "file"
    assert owned[service.log_path(key)] == "file"
    assert owned[service.service_dir()] == "dir"


# --- the liveness lock --------------------------------------------------------------

_TRY_LOCK = "import sys; from cpersona._vendored_mcp_common import fileperms; print(fileperms.try_lock_file(fileperms.open_lock(sys.argv[1])))"
_HOLD_LOCK = (
    "import sys, time; from cpersona._vendored_mcp_common import fileperms; fd = fileperms.open_lock(sys.argv[1]); "
    "print(fileperms.try_lock_file(fd), flush=True); time.sleep(60)"
)


def test_the_liveness_lock_is_held_per_open_file_and_freed_with_its_holder(tmp_path):
    path = str(tmp_path / "k.alive")

    def another_process_takes_it():
        done = subprocess.run([sys.executable, "-c", _TRY_LOCK, path], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip() == "True"

    first, second = fileperms.open_lock(path), fileperms.open_lock(path)
    try:
        assert fileperms.try_lock_file(first) is True
        # Refused to another open of the file in this same process -- what the tests
        # that hold the lock through a descriptor of their own rely on -- and to
        # another process.
        assert fileperms.try_lock_file(second) is False
        assert another_process_takes_it() is False
        os.close(first)
        first = None
        assert fileperms.try_lock_file(second) is True
        fileperms.unlock_file(second)
        assert another_process_takes_it() is True
    finally:
        for fd in (first, second):
            if fd is not None:
                os.close(fd)


def _lock_frees(fd: int) -> bool:
    """Whether ``fd`` can take the lock once its holder has been killed and reaped.

    On POSIX the lock is gone by the time the holder is reaped, so this asks
    once. On Windows the process a test starts from a virtual environment is
    its launcher, and the interpreter that holds the lock is the launcher's
    child: the child ends when the launcher does, and its lock with it, a few
    milliseconds later (measured on a hosted Windows runner: 1 to 6 ms).
    """
    deadline = time.monotonic() + (10.0 if os.name == "nt" else 0.0)
    while not fileperms.try_lock_file(fd):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def test_a_holder_that_is_killed_lets_go_of_the_liveness_lock(tmp_path):
    path = str(tmp_path / "k.alive")
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD_LOCK, path],
        stdout=subprocess.PIPE,
        text=True,
    )
    fd = fileperms.open_lock(path)
    try:
        assert holder.stdout.readline().strip() == "True"
        assert fileperms.try_lock_file(fd) is False
        holder.kill()
        holder.wait(10)
        assert _lock_frees(fd)
    finally:
        os.close(fd)
        if holder.poll() is None:
            holder.kill()
            holder.wait(10)
        holder.stdout.close()


def test_a_service_finding_its_store_held_exits_without_serving(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("CPERSONA_SERVICE_KEY", "k1")
    monkeypatch.setattr(server, "_liveness_fd", None)
    monkeypatch.setattr(server, "_legacy_liveness_fds", [])
    other = service.hold_liveness("k1")
    try:
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exited:
            server._hold_service_liveness()
    finally:
        os.close(other)
    assert exited.value.code == 1 and server._liveness_fd is None
    assert "Another CPersona local service" in caplog.text and service.alive_path("k1") in caplog.text
    server._hold_service_liveness()
    try:
        assert service._liveness_held("k1")
    finally:
        for fd in [server._liveness_fd, *server._legacy_liveness_fds]:
            os.close(fd)
    assert not service._liveness_held("k1")
    monkeypatch.delenv("CPERSONA_SERVICE_KEY")
    with pytest.raises(RuntimeError, match="CPERSONA_SERVICE_KEY"):
        server._hold_service_liveness()


def test_a_service_finding_a_2_7_0a1_service_of_its_store_exits(monkeypatch, tmp_path, caplog):
    # bug-1040: the backstop for a relay that started it while a 2.7.0a1 service
    # still held the store. It lets go of its own lock as it exits.
    store = str(tmp_path / "a.db")
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(tmp_path))
    monkeypatch.setenv("CPERSONA_DB_PATH", store)
    monkeypatch.setenv("CPERSONA_SERVICE_KEY", "k2")
    monkeypatch.setattr(server, "_liveness_fd", None)
    monkeypatch.setattr(server, "_legacy_liveness_fds", [])
    legacy = _a1_key(store)
    other = service.hold_liveness(legacy)
    try:
        with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as exited:
            server._hold_service_liveness()
        assert exited.value.code == 1 and server._liveness_fd is None
        assert "earlier version" in caplog.text and service.alive_path(legacy) in caplog.text
        assert not service._liveness_held("k2")
    finally:
        os.close(other)
    server._hold_service_liveness()
    try:
        assert service._liveness_held(legacy) and service._liveness_held("k2")
    finally:
        for fd in [server._liveness_fd, *server._legacy_liveness_fds]:
            os.close(fd)


def test_a_second_service_for_a_store_exits_before_opening_it(isolated):
    key = service.service_key(service.store_path(isolated))
    held = service.hold_liveness(key)
    try:
        done = subprocess.run(
            [sys.executable, "-m", "cpersona"],
            env=isolated
            | {
                "CPERSONA_TRANSPORT": "local-service",
                "CPERSONA_SERVICE_TOKEN": "t",
                "CPERSONA_SERVICE_KEY": key,
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        os.close(held)
    assert done.returncode == 1, done.stderr[-500:]
    assert "Another CPersona local service" in done.stderr
    assert not os.path.exists(isolated["CPERSONA_DB_PATH"])


def test_a_process_number_that_names_a_group_is_never_alive():
    # 0 and negative numbers name process groups to os.kill, which would answer
    # for this process's own group. Still asked on Windows, of a service started
    # through the launcher, which leaves only its number.
    assert service._alive(os.getpid()) is True
    assert service._alive(0) is False and service._alive(-1) is False


# --- finding or starting a service, with stand-ins ----------------------------------


class _Listener:
    """A loopback HTTP server answering every request with ``body``; it records them.

    It proves itself as the service holding ``token`` (cpersona/_vendored_mcp_common/service_proof.py),
    recording each proof it gives in ``proofs`` apart from ``requests``; with
    ``token=None`` it cannot, and answers the proof request as any other, as a
    program that took a service's port would. ``delay_first`` holds the first
    answer to a request other than a proof back that long, as a service busy with
    something else would.
    """

    def __init__(self, body, delay_first=0.0, token="t", on_request=None):
        self.requests = []
        self.proofs = []
        listener = self

        class Handler(http.server.BaseHTTPRequestHandler):
            # Keeps the connection, as the service does: a proven connection carries
            # the requests that follow on it.
            protocol_version = "HTTP/1.1"

            def _answer(self):
                # Read what was sent before answering. A socket closed with bytes
                # still unread is reset, and the reset can reach the client before
                # it has read the answer.
                sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == service_proof.PATH and token is not None:
                    listener.proofs.append(dict(self.headers))
                    data = service_proof.answer(token, sent, listener.port).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                listener.requests.append((self.command, self.path, dict(self.headers)))
                if on_request is not None:
                    on_request(listener.requests[-1])
                if len(listener.requests) == 1 and delay_first:
                    time.sleep(delay_first)
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _answer

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class _Proxy:
    """A port that counts the connections made to it and closes each unanswered."""

    def __init__(self):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.connections = 0
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._done.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.connections += 1
            conn.close()

    def close(self):
        self._done.set()
        self._thread.join(2)
        self.sock.close()


@pytest.fixture
def proxied(monkeypatch):
    proxy = _Proxy()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, proxy.url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    yield proxy
    proxy.close()


def _answer_for(env, key, salt="s"):
    """What the service for ``env``'s store answers /api/v1/instance with."""
    return {"service": "cpersona", "key": key, "settings": service.settings_digest(service.store_settings(env), salt), "idle_minutes": 30}


@pytest.fixture
def no_spawn(monkeypatch):
    """Record each start a test does not expect and refuse it."""
    spawned = []

    def spawn(env, log):
        spawned.append(env)
        raise OSError("a start this test does not expect")

    monkeypatch.setattr(service, "_spawn", spawn)
    return spawned


@pytest.fixture
def stand_in(monkeypatch, tmp_path_factory):
    """Run ``python -c <code>`` as the service and keep each child started, ended at teardown."""
    children = []
    real_spawn = service._spawn
    # _STAND_IN watches this file and ends when it is removed at teardown. On
    # Windows the relay starts the service through a launcher that has exited, so
    # there is no process to end, and the process the launcher started is, in a
    # virtual environment, another launcher with the interpreter as its child.
    alive = tmp_path_factory.mktemp("stand-ins") / "alive"
    alive.touch()

    def use(code):
        monkeypatch.setattr(service, "_service_argv", lambda: [sys.executable, "-c", code])

    def spawn(env, log):
        child = real_spawn(env | {"STAND_IN_ALIVE_WHILE": str(alive)}, log)
        children.append(child)
        return child

    monkeypatch.setattr(service, "_spawn", spawn)
    yield use, children
    alive.unlink()
    for child in children:
        if child.proc is not None and child.proc.poll() is None:
            try:
                child.proc.wait(2)
            except subprocess.TimeoutExpired:
                child.proc.kill()
                child.proc.wait(5)


# A service as far as a relay can tell: it holds the store's liveness lock, listens on
# a port it bound itself, records itself there, proves itself, answers
# /api/v1/instance as the service it was started as with a version
# (STAND_IN_VERSION, else this package's), stops when asked unless STAND_IN_STOPS
# is "0", and removes its record as it ends. With STAND_IN_PROVES "0" it is a
# service of a version before services proved themselves (2.7.0a1): it answers the
# proof route 404, its record does not carry the mark, and it leaves the record
# behind, as such a service did (its relay wrote it). STAND_IN_ANSWERS_SETTINGS
# makes it answer with other settings than it was started with. STAND_IN_ALSO_HOLDS
# names more liveness locks it holds for its life, comma-separated, as a service holds
# those of the keys earlier versions had for its store.
_STAND_IN = r"""
import http.server, json, os, sys, threading, time
from cpersona import service
from cpersona._vendored_mcp_common import service_proof
# Ends with the test that started it, when STAND_IN_ALIVE_WHILE is gone (see the fixture).
alive_while = os.environ.get("STAND_IN_ALIVE_WHILE")
if alive_while:
    def end_with_the_test():
        while os.path.exists(alive_while):
            time.sleep(0.1)
        os._exit(0)
    threading.Thread(target=end_with_the_test, daemon=True).start()
key, token = os.environ["CPERSONA_SERVICE_KEY"], os.environ["CPERSONA_SERVICE_TOKEN"]
held = service.hold_liveness(key)
if held is None:
    sys.exit(1)
also = [service.hold_liveness(k) for k in os.environ.get("STAND_IN_ALSO_HOLDS", "").split(",") if k]
settings = json.loads(os.environ["CPERSONA_SERVICE_SETTINGS"])
answer = {
    "service": "cpersona",
    "key": key,
    "settings": json.loads(os.environ.get("STAND_IN_ANSWERS_SETTINGS", "null")) or settings,
    "idle_minutes": 1,
    "version": os.environ.get("STAND_IN_VERSION", service.__version__),
}
stops = os.environ.get("STAND_IN_STOPS", "1") == "1"
proves = os.environ.get("STAND_IN_PROVES", "1") == "1"
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def _send(self, data, kind, status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        self._send(json.dumps(answer).encode(), "application/json")
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == service_proof.PATH:
            if proves:
                self._send(service_proof.answer(token, body, self.server.server_address[1]).encode(), "text/plain")
            else:
                self._send(b"{}", "application/json", 404)
            return
        self.do_GET()
        if stops:
            threading.Thread(target=self.server.shutdown).start()
    def log_message(self, *args):
        pass
httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
service.advertise(key, httpd.server_address[1], token, os.environ["CPERSONA_SERVICE_SALT"], settings)
if not proves:
    record = service._read_info(key)
    del record["proof"]
    service._write_info(key, record)
httpd.serve_forever()
if proves:
    service.withdraw(key, token)
"""
_VERSIONED_STAND_IN = _STAND_IN


def test_a_started_service_is_recorded_with_its_idle_period(isolated, stand_in):
    use, children = stand_in
    use(_STAND_IN)
    first = service.ensure(isolated)
    # The process id is the one the service recorded, its own (on Windows the
    # process the relay started is a launcher).
    info = service._read_info(first.key)
    assert first.started and first.idle_minutes == 1 and first.pid == info["pid"]
    if os.name != "nt":
        assert first.pid == children[0].pid
    again = service.ensure(isolated)
    assert (again.started, again.url, again.idle_minutes) == (False, first.url, 1)
    assert len(children) == 1


def test_a_service_that_exits_at_once_is_reported_promptly(isolated, stand_in, monkeypatch):
    # The child is a zombie until it is reaped, and os.kill(pid, 0) succeeds on a
    # zombie: asked that way, a service that failed at startup was waited for
    # until the deadline.
    use, _ = stand_in
    use("print('the stand-in could not open its store'); raise SystemExit(3)")
    monkeypatch.setattr(service, "START_TIMEOUT_SECS", 10.0)
    began = time.monotonic()
    with pytest.raises(service.ServiceError, match="did not start") as caught:
        service.ensure(isolated)
    assert time.monotonic() - began < 5
    assert "the stand-in could not open its store" in str(caught.value)


def test_a_started_service_answering_with_other_settings_is_not_used(isolated, stand_in, monkeypatch):
    # A service that runs with other settings than the relay started it with (lost
    # on the way to it, say) would serve this client with them: it is ended and
    # reported, not used.
    use, children = stand_in
    use(_STAND_IN)
    monkeypatch.setattr(service, "START_TIMEOUT_SECS", 1.5)
    with pytest.raises(service.ServiceError, match="did not start"):
        service.ensure(isolated | {"STAND_IN_ANSWERS_SETTINGS": json.dumps({"CPERSONA_MAX_MEMORIES": "other"})})
    assert len(children) == 1 and _has_ended(children[0])


def _has_ended(child, within: float = 5.0) -> bool:
    """Whether a started service process ended, asked the way the relay asks it.

    POSIX holds the process itself, which ``end()`` waits for. Windows starts the
    service through a launcher that exits at once, so only its number is known,
    and ``end()`` returns once the process is told to end, before it is gone.
    """
    deadline = time.monotonic() + within
    while child.alive():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _port(found) -> int:
    return int(found.url.rsplit(":", 1)[1].split("/", 1)[0])


def _a1_key(store: str) -> str:
    """The key 2.7.0a1 had for ``store``, wherever it sits among the earlier keys
    (2.7.0a2's comes first where the spelling is not the file's, as on Windows)."""
    return next(key for key, version, _ in service._legacy(store) if version == "2.7.0a1")


def _start_2_7_0a1(env, extra=None):
    """Start the stand-in as the 2.7.0a1 service of ``env``'s store: under that
    version's key, unable to prove itself. Returns once it has recorded itself."""
    fileperms.makedirs_private(service.service_dir())
    store = service.store_path(env)
    legacy, token = _a1_key(store), "a1-token"
    child = env | (extra or {}) | {
        "STAND_IN_VERSION": "2.7.0a1",
        "STAND_IN_PROVES": "0",
        "CPERSONA_SERVICE_KEY": legacy,
        "CPERSONA_SERVICE_TOKEN": token,
        "CPERSONA_SERVICE_SALT": "s",
        "CPERSONA_SERVICE_SETTINGS": "{}",
    }
    service._spawn(child, service.log_path(legacy))

    # The stand-in records itself as a service of this version does, then writes
    # the record again without the proof's mark: wait for the second.
    def recorded() -> bool:
        info = service._read_info(legacy) or {}
        return info.get("token") == token and "proof" not in info

    deadline = time.monotonic() + 30
    while not recorded():
        assert time.monotonic() < deadline, service._log_tail(legacy)
        time.sleep(0.05)
    return legacy


def test_an_older_version_s_service_is_stopped_and_replaced(isolated, stand_in, monkeypatch):
    # bug-1040: not joined, and not left running beside a second service.
    use, children = stand_in
    use(_VERSIONED_STAND_IN)
    # The stand-in stops at once when asked; a relay that never asks would wait.
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 5.0)
    old = service.ensure(isolated | {"STAND_IN_VERSION": "2.6.0"})
    assert old.started
    new = service.ensure(isolated)
    assert new.started and new.key == old.key and new.pid != old.pid and len(children) == 2
    assert _has_ended(children[0])
    assert service.instance(_port(new), new.token)["version"] == service.__version__


def test_looking_for_the_service_stops_an_older_one_unless_told_not_to(isolated, stand_in, monkeypatch):
    use, children = stand_in
    use(_VERSIONED_STAND_IN)
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 5.0)
    old = service.ensure(isolated | {"STAND_IN_VERSION": "2.6.0"})
    store = service.store_path(isolated)
    assert service._running(old.key, store, None, None, True, replace=False).pid == old.pid
    assert children[0].alive()
    assert service._running(old.key, store, None, None, True) is None
    assert _has_ended(children[0])


def test_a_newer_version_s_service_is_used_not_replaced(isolated, stand_in):
    use, children = stand_in
    use(_VERSIONED_STAND_IN)
    newer = service.ensure(isolated | {"STAND_IN_VERSION": "99.0"})
    again = service.ensure(isolated)
    assert (again.started, again.pid, again.url) == (False, newer.pid, newer.url) and len(children) == 1


def test_a_service_only_looked_for_is_neither_started_nor_stopped(isolated, stand_in):
    # start=False: for a command that does not know the settings to start one with.
    use, children = stand_in
    use(_VERSIONED_STAND_IN)
    assert service.ensure(isolated, any_settings=True, start=False) is None and children == []
    old = service.ensure(isolated | {"STAND_IN_VERSION": "2.6.0", "CPERSONA_MAX_MEMORIES": "7"})
    # An earlier version's is used as it is: stopped, nothing would take its place.
    found = service.ensure(isolated, any_settings=True, start=False)
    assert (found.started, found.pid, found.url) == (False, old.pid, old.url)
    assert len(children) == 1 and children[0].alive()


def test_an_older_service_that_does_not_stop_gets_no_second_beside_it(isolated, stand_in, monkeypatch):
    use, children = stand_in
    use(_VERSIONED_STAND_IN)
    old = service.ensure(isolated | {"STAND_IN_VERSION": "2.6.0", "STAND_IN_STOPS": "0"})
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 0.5)
    with pytest.raises(service.ServiceError, match="has not stopped yet"):
        service.ensure(isolated)
    # A relay that asks again with each request looks once rather than waiting.
    looks, real_held = [], service._liveness_held
    monkeypatch.setattr(service, "_liveness_held", lambda key: looks.append(key) or real_held(key))
    with pytest.raises(service.ServiceError, match="has not stopped yet"):
        service.ensure(isolated, patient=False)
    # Once to find that a service runs, once to see whether it has ended: no wait.
    assert looks.count(old.key) == 2
    assert len(children) == 1 and children[0].alive()


def test_a_2_7_0a1_service_of_the_store_is_left_running_when_none_is_to_be_started(isolated, stand_in, monkeypatch):
    use, children = stand_in
    use(_VERSIONED_STAND_IN)
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 5.0)
    legacy = _start_2_7_0a1(isolated)
    # It cannot prove itself, so it is not used; it is not stopped either.
    assert service.ensure(isolated, any_settings=True, start=False) is None
    assert service._liveness_held(legacy) and os.path.exists(service._info_path(legacy))
    assert len(children) == 1 and children[0].alive()


def test_a_2_7_0a1_service_of_the_store_is_stopped_before_this_version_starts(isolated, stand_in, monkeypatch):
    use, children = stand_in
    use(_VERSIONED_STAND_IN)
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 5.0)
    store = service.store_path(isolated)
    legacy = _start_2_7_0a1(isolated)
    old = service._read_info(legacy)
    assert service._liveness_held(legacy) and not service._proves(old)
    new = service.ensure(isolated)
    assert new.started and new.key == service.service_key(store) and new.pid != old["pid"]
    assert _has_ended(children[0])
    assert not os.path.exists(service._info_path(legacy))


def _spellings(tmp_path):
    """One store named two ways: through its folder, and through a link to it."""
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    return str(real / "a.db"), str(tmp_path / "link" / "a.db")


@pytest.mark.skipif(os.name == "nt", reason="a link to a folder needs a privilege on Windows")
def test_two_spellings_of_one_store_share_its_service(isolated, stand_in, tmp_path):
    # Up to 2.7.0a2 the key was the spelling: the second client started a second
    # service, and so a second writer, on the same file.
    use, children = stand_in
    use(_STAND_IN)
    as_is, through_link = _spellings(tmp_path)
    first = service.ensure(isolated | {"CPERSONA_DB_PATH": through_link})
    again = service.ensure(isolated | {"CPERSONA_DB_PATH": as_is})
    assert first.started and (again.started, again.pid, again.url) == (False, first.pid, first.url)
    assert len(children) == 1


@pytest.mark.skipif(os.name == "nt", reason="a link to a folder needs a privilege on Windows")
def test_a_2_7_0a2_service_keyed_by_its_client_s_spelling_is_stopped_first(isolated, stand_in, tmp_path, monkeypatch):
    use, children = stand_in
    use(_STAND_IN)
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 5.0)
    as_is, through_link = _spellings(tmp_path)
    env = isolated | {"CPERSONA_DB_PATH": through_link}
    fileperms.makedirs_private(service.service_dir())
    # As 2.7.0a2 keyed it: the hash of the path as the client spelled it. Like
    # 2.7.0a2's own, the service also holds the lock 2.7.0a1 had for that spelling,
    # and has no record under it: a relay that looked there first found the lock
    # held, nothing to ask, and refused once its wait ran out.
    old, token = hashlib.sha256(through_link.encode()).hexdigest()[:16], "a2-token"
    a1 = hashlib.sha256(f"{through_link}\0" "2.7.0a1".encode()).hexdigest()[:16]
    assert old != service.service_key(through_link)
    service._spawn(
        env
        | {
            "STAND_IN_VERSION": "2.7.0a2",
            "STAND_IN_ALSO_HOLDS": a1,
            "CPERSONA_SERVICE_KEY": old,
            "CPERSONA_SERVICE_TOKEN": token,
            "CPERSONA_SERVICE_SALT": "s",
            "CPERSONA_SERVICE_SETTINGS": "{}",
        },
        service.log_path(old),
    )
    deadline = time.monotonic() + 30
    while (service._read_info(old) or {}).get("token") != token:
        assert time.monotonic() < deadline, service._log_tail(old)
        time.sleep(0.05)
    assert service._liveness_held(a1)
    new = service.ensure(env)
    assert new.started and new.key == service.service_key(as_is) and len(children) == 2
    assert _has_ended(children[0]) and not os.path.exists(service._info_path(old))


def test_a_relay_holds_the_2_7_0a1_start_lock_while_it_looks_and_starts(isolated, no_spawn, monkeypatch):
    # A 2.7.0a1 relay takes that lock before it starts its service; held here, none
    # starts one between this relay stopping it and this version's service taking
    # its liveness lock.
    store = service.store_path(isolated)
    lock = os.path.join(service.service_dir(), f"{_a1_key(store)}.lock")
    free = []

    def look(key, store, patient):
        fd = fileperms.open_lock(lock)
        try:
            free.append(fileperms.try_lock_file(fd))
        finally:
            os.close(fd)

    monkeypatch.setattr(service, "_stop_legacy", look)
    with pytest.raises(service.ServiceError, match="could not be started"):
        service.ensure(isolated)
    assert free == [False] and len(no_spawn) == 1


@pytest.mark.parametrize("patient", [True, False])
@pytest.mark.parametrize("held", ["this version's", "2.7.0a1's"])
def test_a_client_that_waits_in_vain_behind_others_is_told_so(isolated, no_spawn, monkeypatch, held, patient):
    # Nothing is wrong with the directory: others held the lock for the whole wait. The
    # wait is a short one for a relay that asks again with every request, whose
    # messages would otherwise each take two minutes, one behind the other.
    monkeypatch.setattr(service, "PROBE_TIMEOUT_SECS", 0.1)
    store = service.store_path(isolated)
    key = service.service_key(store)
    lock = key if held == "this version's" else _a1_key(store)
    with service._locked(lock):
        monkeypatch.setattr(service, "START_TIMEOUT_SECS", 0.2)
        with pytest.raises(service.ServiceError) as caught:
            service.ensure(isolated, patient=patient)
    told = str(caught.value)
    waited = "0.4" if patient else "0.1"
    assert f"{lock}.lock was still locked by another process after {waited} seconds" in told
    assert "other clients of this store were finding or starting it" in told and "directory" not in told
    # Why they hold it is not known here, so the service that keeps them waiting is named too.
    assert service._how_to_end(key) in told
    assert no_spawn == []


def test_a_directory_whose_file_system_times_out_is_not_taken_for_a_held_lock(isolated, no_spawn, monkeypatch):
    # The system's own time-out is a TimeoutError too: no client holds the lock then.
    def start_lock(path, timeout):
        raise OSError(errno.ETIMEDOUT, "Operation timed out", path)

    monkeypatch.setattr(service.resident, "start_lock", start_lock)
    with pytest.raises(service.ServiceError, match="could not use its directory .*Operation timed out"):
        service.ensure(isolated)
    assert no_spawn == []


def test_a_2_7_0a1_service_that_does_not_stop_gets_no_second_beside_it(isolated, stand_in, monkeypatch):
    use, children = stand_in
    use(_VERSIONED_STAND_IN)
    legacy = _start_2_7_0a1(isolated, {"STAND_IN_STOPS": "0"})
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 0.5)
    with pytest.raises(service.ServiceError, match="earlier version"):
        service.ensure(isolated)
    # Impatient: the lock is looked at to find the service and once more to see
    # whether it has ended, with no wait between.
    looks, real_held = [], service._liveness_held
    monkeypatch.setattr(service, "_liveness_held", lambda key: looks.append(key) or real_held(key))
    with pytest.raises(service.ServiceError, match="earlier version"):
        service.ensure(isolated, patient=False)
    assert looks.count(legacy) == 2
    assert len(children) == 1 and children[0].alive()
    assert os.path.exists(service._info_path(legacy))


def test_a_service_that_never_answers_is_ended_at_the_deadline(isolated, stand_in, monkeypatch):
    # It was never recorded: left running it would hold the store, and no relay
    # could find it or stop it.
    use, children = stand_in
    use("import time; time.sleep(30)")
    monkeypatch.setattr(service, "START_TIMEOUT_SECS", 0.5)
    with pytest.raises(service.ServiceError, match="did not start"):
        service.ensure(isolated)
    assert _has_ended(children[0])


def test_a_service_that_cannot_record_itself_does_not_serve(isolated, monkeypatch):
    # No relay could find it: it would hold the store with nobody using it, and the
    # next relay would start a second writer. A real service, whose record's name
    # is taken by a directory it cannot replace.
    key = service.service_key(service.store_path(isolated))
    fileperms.makedirs_private(service.service_dir())
    os.mkdir(service._info_path(key))
    started = []
    real_spawn = service._spawn
    monkeypatch.setattr(service, "_spawn", lambda env, log: started.append(real_spawn(env, log)) or started[-1])
    with pytest.raises(service.ServiceError, match="did not start"):
        service.ensure(isolated)
    assert len(started) == 1 and _has_ended(started[0], within=10.0)
    assert not service._liveness_held(key)


@pytest.fixture
def alive(isolated):
    """Hold the liveness lock of ``isolated``'s store, as a running service does.

    Through a descriptor of its own: the lock belongs to the open file, so the
    relay's own open of the file in this process is refused, as another
    process's would be (test_the_liveness_lock_is_held_per_open_file_and_freed_with_its_holder).
    """
    held = []

    def hold():
        fd = service.hold_liveness(service.service_key(service.store_path(isolated)))
        assert fd is not None
        held.append(fd)
        return fd

    yield hold
    for fd in held:
        with contextlib.suppress(OSError):
            os.close(fd)


def test_a_recorded_service_that_is_slow_to_answer_is_not_started_twice(isolated, no_spawn, monkeypatch, alive):
    # A port that takes the connection and never answers, and a service that holds
    # the store: a second service now would be a second writer on the store.
    monkeypatch.setattr(service, "PROBE_TIMEOUT_SECS", 0.2)
    monkeypatch.setattr(service, "BUSY_WAIT_SECS", 0.4)
    alive()
    with socket.create_server(("127.0.0.1", 0)) as silent:
        _record(isolated, silent.getsockname()[1], pid=4242)
        with pytest.raises(service.ServiceError, match="running .* but did not answer") as caught:
            service.ensure(isolated)
    assert no_spawn == []
    # The recorded process id is not known to be the service's: it is named as the
    # record's, and nobody is told to end it.
    assert "recorded process 4242" in str(caught.value)
    assert "end process" not in str(caught.value)


def test_a_slow_service_that_answers_in_the_end_is_used(isolated, no_spawn, monkeypatch, alive):
    monkeypatch.setattr(service, "PROBE_TIMEOUT_SECS", 0.2)
    monkeypatch.setattr(service, "BUSY_WAIT_SECS", 10.0)
    alive()
    key = service.service_key(service.store_path(isolated))
    listener = _Listener(_answer_for(isolated, key), delay_first=0.6)
    try:
        _record(isolated, listener.port)
        found = service.ensure(isolated)
    finally:
        listener.close()
    assert (found.started, found.url) == (False, f"http://127.0.0.1:{listener.port}/mcp/")
    assert no_spawn == []


def test_a_slow_port_with_no_service_running_is_a_stale_record(isolated, no_spawn, monkeypatch):
    # A record from before a restart of the machine: its port taken by a program
    # that does not answer, its process id another live process (this one). No
    # service holds the store, so a new one is started rather than waited for.
    monkeypatch.setattr(service, "PROBE_TIMEOUT_SECS", 0.2)
    monkeypatch.setattr(service, "BUSY_WAIT_SECS", 0.5)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        _record(isolated, silent.getsockname()[1], pid=os.getpid())
        with pytest.raises(service.ServiceError, match="could not be started"):
            service.ensure(isolated)
    assert len(no_spawn) == 1


@pytest.mark.parametrize("patient", [True, False])
def test_a_retry_looks_once_where_the_first_attempt_waits(isolated, no_spawn, monkeypatch, alive, patient):
    # A relay with no service asks again with every request; each of those must
    # not hold its request for the long wait the first attempt already made.
    monkeypatch.setattr(service, "PROBE_TIMEOUT_SECS", 0.2)
    monkeypatch.setattr(service, "BUSY_WAIT_SECS", 0.4)
    monkeypatch.setattr(service, "END_WAIT_SECS", 0.4)
    probes, looks = [], []
    real_probe, real_held = service._probe, service._liveness_held

    def probe(port, token, connection=None, timeout=None, proven=True):
        probes.append(timeout)
        return real_probe(port, token, connection, timeout, proven)

    monkeypatch.setattr(service, "_probe", probe)
    monkeypatch.setattr(service, "_liveness_held", lambda key: looks.append(key) or real_held(key))
    alive()
    with socket.create_server(("127.0.0.1", 0)) as silent:
        _record(isolated, silent.getsockname()[1])
        with pytest.raises(service.ServiceError, match="did not answer"):
            service.ensure(isolated, patient=patient)
    assert probes == ([None, 0.4] if patient else [None])
    probes.clear()
    looks.clear()
    key = service.service_key(service.store_path(isolated))
    os.remove(service._info_path(key))
    with pytest.raises(service.ServiceError, match="has no record"):
        service.ensure(isolated, patient=patient)
    # Looks at this store's lock to find whether a service runs, and once more to
    # see whether it has ended, with no wait between unless patient; the relay also
    # looks once at the lock a 2.7.0a1 service of the store would hold (bug-1040),
    # which is not a wait.
    looks = [k for k in looks if k == key]
    assert len(looks) > 2 if patient else len(looks) == 2
    assert no_spawn == []


def test_a_service_answering_with_another_key_is_not_used(isolated, no_spawn, monkeypatch, alive):
    # What proves itself on the recorded port but answers as the service of another
    # store is not this store's: the client is not sent there, and no second
    # service is started while this store's runs.
    monkeypatch.setattr(service, "END_WAIT_SECS", 0.2)
    alive()
    key = service.service_key(service.store_path(isolated))
    listener = _Listener(_answer_for(isolated, key) | {"key": "0" * 16})
    try:
        _record(isolated, listener.port)
        with pytest.raises(service.ServiceError, match="does not answer as this store's service"):
            service.ensure(isolated)
    finally:
        listener.close()
    assert len(listener.proofs) == 1 and no_spawn == []


@pytest.mark.parametrize("record", ["missing", "nothing listens", "another key"])
def test_no_service_is_started_while_one_holds_the_store(isolated, no_spawn, monkeypatch, alive, record):
    # The record does not lead to the running service: a second one would be a
    # second writer, so the client is told how to recover instead.
    monkeypatch.setattr(service, "END_WAIT_SECS", 0.3)
    alive()
    key = service.service_key(service.store_path(isolated))
    listener = None
    if record == "nothing listens":
        with socket.create_server(("127.0.0.1", 0)) as closed:
            port = closed.getsockname()[1]
        _record(isolated, port)
    elif record == "another key":
        listener = _Listener(_answer_for(isolated, key) | {"key": "0" * 16})
        _record(isolated, listener.port)
    try:
        with pytest.raises(service.ServiceError, match="is running") as caught:
            service.ensure(isolated)
    finally:
        if listener is not None:
            listener.close()
    assert no_spawn == []
    message = str(caught.value)
    # What works when the record does not lead to the service; `cpersona service
    # stop` goes through the record, so it is not offered.
    assert service.alive_path(key) in message and "lsof" in message and "idle period" in message
    assert "service stop" not in message
    assert service.stop() == []


def test_a_service_that_ends_while_the_relay_waits_is_replaced(isolated, no_spawn, monkeypatch, alive):
    # A service that is stopping holds the store until it has closed it; the relay
    # waits for that rather than report it, then starts the next one.
    monkeypatch.setattr(service, "END_WAIT_SECS", 30.0)
    fd = alive()
    seen_held = threading.Event()
    real_held = service._liveness_held

    def held(key):
        answer = real_held(key)
        if answer:
            seen_held.set()
        return answer

    monkeypatch.setattr(service, "_liveness_held", held)

    def end_once_seen():
        # Ends only after the relay has found it running, so the wait is what
        # sees it end.
        seen_held.wait(10)
        os.close(fd)

    ender = threading.Thread(target=end_once_seen)
    ender.start()
    try:
        with pytest.raises(service.ServiceError, match="could not be started"):
            service.ensure(isolated)
    finally:
        ender.join(10)
    assert seen_held.is_set() and len(no_spawn) == 1


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
@pytest.mark.parametrize("refused", ["widened", "symlink"])
def test_a_refused_record_of_a_running_service_is_reported_not_replaced(isolated, no_spawn, monkeypatch, alive, tmp_path, refused):
    monkeypatch.setattr(service, "END_WAIT_SECS", 0.3)
    key = _record(isolated, 1)
    path = service._info_path(key)
    if refused == "widened":
        os.chmod(path, 0o644)
    else:
        planted = tmp_path / "planted.json"
        planted.write_text(json.dumps({"port": 2, "token": "theirs"}))
        os.chmod(planted, 0o600)
        os.remove(path)
        os.symlink(planted, path)
    alive()
    with pytest.raises(service.ServiceError, match="cannot be used") as caught:
        service.ensure(isolated)
    assert no_spawn == []
    assert path in str(caught.value) and f"chmod 600 {path}" in str(caught.value)
    assert os.path.islink(path) is (refused == "symlink")


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="permission bits are not the access control here")
def test_a_refused_record_with_no_service_running_is_replaced(isolated, no_spawn):
    key = _record(isolated, 1)
    os.chmod(service._info_path(key), 0o644)
    with pytest.raises(service.ServiceError, match="could not be started"):
        service.ensure(isolated)
    assert len(no_spawn) == 1


def test_one_relay_at_a_time_finds_or_starts_a_service(isolated):
    # Two relays that both found nothing would start two services on one store.
    held, release, order = threading.Event(), threading.Event(), []

    def first():
        with service._locked("k"):
            order.append("first in")
            held.set()
            release.wait(5)
            order.append("first out")

    def second():
        with service._locked("k"):
            order.append("second in")

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    try:
        threads[0].start()
        assert held.wait(5)
        threads[1].start()
        time.sleep(0.3)
        assert order == ["first in"]
    finally:
        release.set()
        for thread in threads:
            thread.join(5)
    assert order == ["first in", "first out", "second in"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX sessions")
def test_a_service_runs_in_a_session_of_its_own(tmp_path, monkeypatch):
    # Outside the client's session, so a terminal that closes or a client that
    # signals its process group does not take the shared service with it. A job of
    # launchd's is outside it too, in launchd's own (tests/test_service_launchd.py).
    monkeypatch.setattr(service, "MACOS", False)
    monkeypatch.setattr(service, "_service_argv", lambda: [sys.executable, "-c", "import os; print('leader', os.getsid(0) == os.getpid())"])
    log = tmp_path / "s.log"
    child = service._spawn(dict(os.environ), str(log))
    assert child.proc.wait(10) == 0
    assert log.read_text().strip() == "leader True"


def test_loopback_calls_never_go_through_a_configured_proxy(isolated, proxied, alive):
    # The service's token, and through the relay every message, would reach it.
    key = service.service_key(service.store_path(isolated))
    listener = _Listener(_answer_for(isolated, key))
    try:
        found = service.instance(listener.port, "t")
        assert found is not None and found["key"] == key
        _record(isolated, listener.port)
        assert service.stop() == [key]
        local = proxy_stdio.Target(url=f"http://127.0.0.1:{listener.port}/mcp/", token="t", trust_env=False, prove=True)

        async def post():
            async with proxy_stdio.http_client(local) as client:
                return await client.post(local.url, content=b"{}")

        assert asyncio.run(post()).status_code == 200
        # A running service of a version that cannot prove itself is still reached
        # directly.
        alive()
        _record(isolated, listener.port, proves=False)
        assert service.stop() == [key]
    finally:
        listener.close()
    assert [request[:2] for request in listener.requests] == [
        ("GET", "/api/v1/instance"),
        ("GET", "/api/v1/instance"),
        ("POST", "/api/v1/stop"),
        ("POST", "/mcp/"),
        ("GET", "/api/v1/instance"),
        ("POST", "/api/v1/stop"),
    ]
    # The first four each on a connection of its own, proven before the request was
    # sent on it; the last two on connections that are not, as that version asks.
    assert len(listener.proofs) == 4
    assert proxied.connections == 0


def test_a_remote_server_is_still_reached_through_the_configured_proxy(proxied, monkeypatch):
    monkeypatch.setattr(proxy_stdio, "REMOTE_URL", "https://memory.example.com/mcp")
    listener = _Listener({})
    remote = proxy_stdio.Target(url=f"http://127.0.0.1:{listener.port}/mcp", token="")
    assert proxy_stdio._default_target().trust_env is True

    async def post():
        async with proxy_stdio.http_client(remote) as client:
            return await client.post(remote.url, content=b"{}")

    try:
        with pytest.raises(httpx.HTTPError):
            asyncio.run(post())
    finally:
        listener.close()
    assert listener.requests == [] and proxied.connections == 1


# --- the relay ----------------------------------------------------------------------


def test_the_relay_names_its_connection_and_skips_the_proxy(monkeypatch):
    # The suite runs with a tool list chosen (conftest); this relay's client chose none.
    monkeypatch.delenv("CPERSONA_TOOL_SURFACE", raising=False)
    asked, relayed = {}, {}

    def ensure(**kwargs):
        asked.update(kwargs)
        return service.Service("k", "http://127.0.0.1:2/mcp/", "t", 4242, False, idle_minutes=4)

    async def relay(target, connection, interval):
        relayed.update(target=target, connection=connection, interval=interval)

    monkeypatch.setattr(service, "ensure", ensure)
    monkeypatch.setattr(service, "_relay", relay)
    service.run_relay()
    target = relayed["target"]
    assert (target.url, target.token) == ("http://127.0.0.1:2/mcp/", "t")
    assert asked["connection"] == relayed["connection"]
    assert server._CONNECTION_NAME.fullmatch(asked["connection"])
    assert target.headers == {service.CONNECTION_HEADER: asked["connection"]}
    assert target.trust_env is False and target.recover is not None
    assert relayed["interval"] == 120.0


def test_a_relay_whose_first_attempt_failed_still_relays(monkeypatch):
    monkeypatch.delenv("CPERSONA_TOOL_SURFACE", raising=False)
    relayed = {}

    def ensure(**kwargs):
        raise service.ServiceError("busy")

    async def relay(target, connection, interval):
        relayed.update(target=target, connection=connection, interval=interval)

    monkeypatch.setattr(service, "ensure", ensure)
    monkeypatch.setattr(service, "_relay", relay)
    monkeypatch.setattr(config, "SERVICE_IDLE_MINUTES", 4)
    service.run_relay()
    target = relayed["target"]
    assert (target.url, target.token) == ("", "") and target.recover is not None
    assert target.headers == {service.CONNECTION_HEADER: relayed["connection"]} and target.trust_env is False
    # The idle period of the service it will find, which has this relay's settings.
    assert relayed["interval"] == 120.0


def test_the_heartbeat_waits_for_a_service(monkeypatch):
    calls = []
    monkeypatch.setattr(service, "instance", lambda port, token, connection: calls.append((port, token)))

    async def client_open(target):
        await asyncio.sleep(0.2)
        assert calls == []
        target.url, target.token = "http://127.0.0.1:4321/mcp/", "t"  # a request found one
        await asyncio.sleep(0.2)

    monkeypatch.setattr(proxy_stdio, "main", client_open)
    asyncio.run(service._relay(proxy_stdio.Target(url="", token=""), "c1", 0.02))
    assert calls and set(calls) == {(4321, "t")}


@pytest.mark.parametrize(("idle", "interval"), [(None, 300.0), (0, None), (1, 30.0), (4, 120.0), (10, 300.0), (30, 300.0)])
def test_the_heartbeat_falls_inside_the_idle_period(idle, interval):
    assert service.heartbeat_secs(idle) == interval


@pytest.mark.parametrize(("interval", "beats"), [(0.02, True), (None, False)])
def test_the_relay_beats_while_its_client_is_open(monkeypatch, interval, beats):
    calls = []
    monkeypatch.setattr(service, "instance", lambda port, token, connection: calls.append((port, token, connection)))

    async def client_open(target):
        await asyncio.sleep(0.3)

    monkeypatch.setattr(proxy_stdio, "main", client_open)
    target = proxy_stdio.Target(url="http://127.0.0.1:4321/mcp/", token="t")
    asyncio.run(service._relay(target, "c1", interval))
    if beats:
        assert len(calls) >= 3 and set(calls) == {(4321, "t", "c1")}
    else:
        assert calls == []


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a directory this user cannot write")
def test_a_service_directory_that_cannot_be_made_is_reported_to_the_client(isolated, tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    services = locked / "services"
    try:
        done = subprocess.run(
            [sys.executable, "-c", "from cpersona import service; service.run_relay()"],
            input="".join(json.dumps({"jsonrpc": "2.0", "id": n, "method": "initialize", "params": {}}) + "\n" for n in (7, 8)),
            env=isolated | {"CPERSONA_SERVICE_DIR": str(services)},
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        locked.chmod(0o700)
    assert done.stdout.strip(), f"the client was given no answer; the relay said: {done.stderr[-500:]}"
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    # Every request asks for a service again, and each is told why there is none.
    assert sorted(reply["id"] for reply in replies) == [7, 8]
    for reply in replies:
        assert str(services) in reply["error"]["message"] and "Permission denied" in reply["error"]["message"]


# --- who answers on the recorded port -----------------------------------------------


def test_a_stranger_on_the_recorded_port_is_sent_nothing_after_the_service_stopped(isolated, no_spawn):
    # bug-1003: the service stopped and left its record; another program took its
    # port and answers as the store's service would, with the key anyone can work
    # out. No service holds the store, so the port is not even asked: a service of
    # its own is started (refused here).
    key = service.service_key(service.store_path(isolated))
    stranger = _Listener({"service": "cpersona", "key": key, "settings": {}, "idle_minutes": 30}, token=None)
    try:
        _record(isolated, stranger.port)
        for any_settings in (True, False):
            with pytest.raises(service.ServiceError, match="could not be started"):
                service.ensure(isolated, any_settings=any_settings)
        assert stranger.requests == [] and stranger.proofs == []
        assert len(no_spawn) == 2
    finally:
        stranger.close()


def test_a_stranger_on_the_recorded_port_is_never_sent_the_token(isolated, no_spawn, monkeypatch, alive):
    # A service holds the store but what answers on the recorded port does not prove
    # it holds the record's token: it is sent the proof question and nothing else,
    # and no second service is started beside the running one.
    monkeypatch.setattr(service, "END_WAIT_SECS", 0.2)
    alive()
    key = service.service_key(service.store_path(isolated))
    stranger = _Listener({"service": "cpersona", "key": key, "settings": {}, "idle_minutes": 30}, token=None)
    try:
        _record(isolated, stranger.port, token="the-token")
        with pytest.raises(service.ServiceError, match="does not answer as this store's service"):
            service.ensure(isolated, any_settings=True)
    finally:
        stranger.close()
    assert [request[:2] for request in stranger.requests] == [("POST", service_proof.PATH)]
    assert "the-token" not in json.dumps(stranger.requests) and no_spawn == []
    # The service the record names proves itself, and is taken whatever its settings.
    digest = service.settings_digest({"CPERSONA_MAX_MEMORIES": "7"}, "s")
    own = _Listener({"service": "cpersona", "key": key, "settings": digest, "idle_minutes": 30})
    try:
        _record(isolated, own.port)
        found = service.ensure(isolated, any_settings=True)
        assert found.url == f"http://127.0.0.1:{own.port}/mcp/" and not found.started
        assert len(own.proofs) == 1 and no_spawn == []
    finally:
        own.close()


def test_a_service_of_a_version_that_cannot_prove_itself_is_asked_to_stop(isolated, no_spawn, monkeypatch, alive):
    # Its record was written by the relay of an earlier version, without the mark of
    # a service that proves itself. It is replaced as an older version's service is:
    # asked to stop with its own token, and nothing else is sent to it.
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 5.0)
    fd = alive()

    def on_request(request):
        if request[:2] == ("POST", "/api/v1/stop"):
            os.close(fd)  # the service lets go of the store as it ends

    old = _Listener({"stopping": True}, token=None, on_request=on_request)
    try:
        _record(isolated, old.port, token="old-token", proves=False)
        with pytest.raises(service.ServiceError, match="could not be started"):
            service.ensure(isolated)
    finally:
        old.close()
    assert [request[:2] for request in old.requests] == [("POST", "/api/v1/stop")]
    assert old.requests[0][2]["Authorization"] == "Bearer old-token"
    assert len(no_spawn) == 1


def test_a_service_that_cannot_prove_itself_is_sent_nothing_when_none_is_to_be_started(isolated, no_spawn, monkeypatch, alive):
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 0.3)
    alive()
    old = _Listener({"stopping": True}, token=None)
    try:
        _record(isolated, old.port, token="old-token", proves=False)
        assert service.ensure(isolated, any_settings=True, start=False) is None
    finally:
        old.close()
    assert old.requests == [] and no_spawn == []


def test_a_service_of_a_version_that_cannot_prove_itself_and_does_not_stop_gets_no_second(isolated, no_spawn, monkeypatch, alive):
    monkeypatch.setattr(service, "REPLACE_WAIT_SECS", 0.3)
    alive()
    old = _Listener({"stopping": True}, token=None)
    try:
        _record(isolated, old.port, token="old-token", proves=False)
        with pytest.raises(service.ServiceError, match="has not stopped yet"):
            service.ensure(isolated)
    finally:
        old.close()
    assert no_spawn == []


def test_a_start_sends_nothing_until_its_service_has_recorded_itself(isolated, monkeypatch):
    # bug-964, bug-1019: the relay used to pick the port and ask it, with the new
    # service's token, until the service answered; whatever bound the port first
    # received the token. Now the relay talks to no port until a record carrying
    # the token it gave appears -- not to the one a stale record names -- and ends
    # a service that never records itself.
    key = service.service_key(service.store_path(isolated))
    stranger = _Listener({"service": "cpersona", "key": key, "settings": {}, "idle_minutes": 30}, token=None)
    ended, given = [], {}

    class Child:
        pid = 4242

        def alive(self):
            return True

        def end(self):
            ended.append(self.pid)

    def spawn(env, log):
        given.update(env)
        return Child()

    monkeypatch.setattr(service, "_spawn", spawn)
    monkeypatch.setattr(service, "START_TIMEOUT_SECS", 0.5)
    try:
        _record(isolated, stranger.port, token="a-service-that-ended")
        with pytest.raises(service.ServiceError, match="did not start"):
            service.ensure(isolated | {"CPERSONA_HTTP_PORT": str(stranger.port), "CPERSONA_HTTP_HOST": "0.0.0.0"})
    finally:
        stranger.close()
    assert stranger.requests == [] and stranger.proofs == [] and ended == [4242]
    # The service picks its own address; the client's HTTP settings are not passed.
    assert "CPERSONA_HTTP_PORT" not in given and "CPERSONA_HTTP_HOST" not in given
    assert given["CPERSONA_SERVICE_TOKEN"] != "a-service-that-ended" and given["CPERSONA_SERVICE_SALT"]


def test_the_service_list_asks_no_unproven_port_whose_store_no_service_holds(isolated):
    # A record of a version that cannot prove itself, left behind by a service that
    # has ended: its port may be another program's, which is sent nothing (not the
    # dead token either) and not listed as the service.
    stranger = _Listener({"service": "cpersona"}, token=None)
    try:
        key = _record(isolated, stranger.port, proves=False)
        rows = service.known_services()
        assert [(row["key"], row["running"]) for row in rows] == [(key, False)]
        assert service.stop() == []
    finally:
        stranger.close()
    assert stranger.requests == []


@pytest.mark.parametrize("proves", [True, False])
@pytest.mark.parametrize(("state", "running"), [(service.ANSWERED, True), (service.BUSY, False), (service.ABSENT, False)])
def test_the_service_list_calls_running_only_a_service_that_answered_within_a_second(isolated, monkeypatch, proves, state, running):
    waited = []

    def probe(port, token, timeout=None, proven=True):
        waited.append((timeout, proven))
        return state, None

    monkeypatch.setattr(service, "_probe", probe)
    monkeypatch.setattr(service, "_liveness_held", lambda key: True)
    _record(isolated, 9, proves=proves)
    assert [row["running"] for row in service.known_services()] == [running]
    assert waited == [(1.0, proves)]


def test_the_service_list_leaves_out_what_tells_a_service_apart(isolated):
    key = service.service_key(service.store_path(isolated))
    fileperms.makedirs_private(service.service_dir())
    digest = service.settings_digest({"CPERSONA_MAX_MEMORIES": "7"}, "s")
    service._write_info(
        key, {"key": key, "port": 1, "pid": os.getpid(), "token": "t", "salt": "s", "settings": digest, "proof": 1}
    )
    rows = service.known_services()
    assert [row["key"] for row in rows] == [key] and rows[0]["running"] is False
    # The token, the salt and the digests stay in the owner-only record.
    assert not {"token", "salt", "settings"} & set(rows[0])
