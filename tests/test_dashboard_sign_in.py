"""Signing in on the remote dashboard's page through an identity provider (bug-961).

The sign-in is driven through the dashboard's own app with a provider that answers
as the protocol says, and a verifier that accepts only the access tokens that
provider issued. A session has to end when the provider refuses to renew it, when it
is unused for ``IDLE_SECONDS``, when ``ABSOLUTE_SECONDS`` have passed, when the
client's row goes, and when the person signs out; and a link may no longer open a
session for a client an identity provider asserts.
"""

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import json
import logging
import os
import secrets
import sqlite3
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio

from cpersona import acl, checks, config, database, server
from cpersona._vendored_mcp_common import fileperms
from cpersona.dashboard import __main__ as dashboard_cli
from cpersona.dashboard import remote, sign_in
from cpersona.database import get_db

ISSUER = "https://idp.example"
CLIENT_ID = "dash-client"
OWNER = f"oauth:{ISSUER}:{CLIENT_ID}"
PUBLIC = "https://memory.example.com"
RESOURCE = "https://memory.example.com/mcp"
SECRET = "the-client-secret"
METADATA = {
    "issuer": ISSUER,
    "authorization_endpoint": f"{ISSUER}/oauth2/authorize",
    "token_endpoint": f"{ISSUER}/oauth2/token",
    "revocation_endpoint": f"{ISSUER}/oauth2/revoke",
    "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
}


class Verifier:
    """Accepts the access tokens ``mint`` issued, and nothing else."""

    def __init__(self):
        self.tokens = {}

    def mint(self, exp: float, client_id: str = OWNER, subject: str = "alice") -> str:
        token = secrets.token_urlsafe(16)
        self.tokens[token] = SimpleNamespace(client_id=client_id, subject=subject, expires_at=int(exp))
        return token

    async def verify_token(self, token):
        return self.tokens.get(token)


class Idp:
    """A provider: its metadata, and a token endpoint whose answers a test chooses."""

    def __init__(self, verifier, clock):
        self.verifier = verifier
        self.clock = clock
        self.metadata = dict(METADATA)
        self.posts = []
        self.answer = self.grant  # form -> (status, body dict) or raises
        self.lifetime = 300

    async def get(self, url):
        if url == f"{ISSUER}/.well-known/oauth-authorization-server":
            return 200, json.dumps(self.metadata).encode()
        return 404, b""

    async def post(self, url, form, headers):
        self.posts.append((url, dict(form), dict(headers)))
        status, body = self.answer(form)
        return status, json.dumps(body).encode()

    def grant(self, form, subject="alice", client_id=OWNER):
        access = self.verifier.mint(self.clock[0] + self.lifetime, client_id=client_id, subject=subject)
        return 200, {"access_token": access, "token_type": "Bearer", "expires_in": self.lifetime, "refresh_token": f"ref-{len(self.posts)}"}

    def token_posts(self):
        return [p for p in self.posts if p[0] == METADATA["token_endpoint"]]


@pytest_asyncio.fixture
async def db(monkeypatch, tmp_path):
    conn = await get_db()
    for table in ("memories", "episodes", "entities", "entity_aliases", "entity_mentions", "relations", "record_nodes", "record_blocks"):
        await conn.execute(f"DELETE FROM {table}")
    for agent, text in (("a", "alpha note"), ("b", "bravo secret")):
        await conn.execute(
            "INSERT INTO memories (agent_id, content, timestamp) VALUES (?, ?, '2026-10-01T00:00:00+00:00')", (agent, text)
        )
    await conn.commit()
    remote.clear()
    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(config, "DASHBOARD_SESSION_KEY", "key-for-tests")
    yield conn
    acl.activate(None)
    remote.clear()


@pytest.fixture
def clock(monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(sign_in.time, "time", lambda: now[0])
    monkeypatch.setattr(remote.time, "time", lambda: now[0])
    return now


def _table(grants=None, per_subject=False, static_token=None):
    """An access table with the sign-in client's row (agent a only, unless told) and a
    static client ``s``."""
    rows = {OWNER: grants or {"a": acl.PERM_READ}, "s": {"*": acl.PERM_READ}}
    entries = [("tok-s", "s")] + ([(static_token, OWNER)] if static_token else [])
    return acl.AclConfig(
        grants_by_client=rows,
        token_entries=tuple(entries),
        per_subject_clients=frozenset({OWNER}) if per_subject else frozenset(),
        dashboard_sign_in=acl.DashboardSignIn(issuer=ISSUER, client_id=CLIENT_ID, secret=SECRET),
    )


@pytest.fixture
def signing(db, clock, tmp_path):
    verifier = Verifier()
    idp = Idp(verifier, clock)
    acl.activate(_table())
    client = acl.active_config().dashboard_sign_in
    provider = sign_in.Provider(client, RESOURCE, [], get=idp.get, post=idp.post, now=lambda: clock[0])
    s = sign_in.SignIn(str(tmp_path / "store.db"), client, verifier, RESOURCE, [], PUBLIC, remote.PREFIX, provider=provider)
    app = remote.make_app(database.DB_PATH, signing_in=s, origins=frozenset({PUBLIC}))
    yield SimpleNamespace(app=app, sign_in=s, idp=idp, verifier=verifier, clock=clock, path=str(tmp_path / "store.db"))
    s.sessions.close()


async def _call(app, path, query=b"", headers=(), method="GET"):
    messages = []
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "https",
        "path": path, "raw_path": path.encode(), "root_path": "", "query_string": query,
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8402),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        messages.append(m)

    await app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    cookies = [v.decode() for k, v in start.get("headers", []) if k == b"set-cookie"]
    return start["status"], {k.decode(): v.decode() for k, v in start.get("headers", [])}, body, cookies


def _named(cookies, name):
    return next(c for c in cookies if c.startswith(name + "="))


async def _begin(t):
    status, headers, _, cookies = await _call(t.app, "/dashboard/login")
    assert status == 302
    login = _named(cookies, sign_in.LOGIN_COOKIE)
    return urlsplit(headers["location"]), login.split(";")[0].split("=", 1)[1], login


async def _sign_in(t):
    """Sign in through the app; the session cookie header."""
    where, state, _ = await _begin(t)
    status, headers, _, cookies = await _call(
        t.app,
        "/dashboard/callback",
        query=f"code=the-code&state={state}".encode(),
        headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")],
    )
    assert status == 303 and headers["location"] == f"{PUBLIC}/dashboard/", headers
    return _named(cookies, remote.COOKIE).split(";")[0]


async def _overview(t, cookie):
    status, _, body, _ = await _call(t.app, "/dashboard/api/overview", headers=[("cookie", cookie)])
    return status, json.loads(body)


# ---- The access table's section


def _write_table(tmp_path, section, rows=None):
    path = tmp_path / "acl.json"
    rows = rows if rows is not None else [{"client_id": OWNER, "token": None, "grants": {"a": "read"}}]
    body = {"clients": rows}
    if section is not None:
        body["dashboard_sign_in"] = section
    path.write_text(json.dumps(body))
    path.chmod(0o600)
    return str(path)


def test_the_section_names_the_client_and_takes_its_secret_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DASH_SECRET", SECRET)
    loaded = acl.load_config(_write_table(tmp_path, {"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": "${DASH_SECRET}"}))
    assert loaded.dashboard_sign_in.owner == OWNER
    assert loaded.dashboard_sign_in.secret == SECRET
    assert SECRET not in repr(loaded) and SECRET not in repr(loaded.dashboard_sign_in)
    assert acl.load_config(_write_table(tmp_path, None)).dashboard_sign_in is None


@pytest.mark.parametrize(
    "section, rows, said",
    [
        ({"issuer": ISSUER, "client_id": "other", "client_secret": SECRET}, None, "no client row"),
        ({"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": SECRET}, [{"client_id": OWNER, "token": "tok-x-0123456789abcdef", "grants": {"a": "read"}}], "token\": null"),
        ({"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": SECRET}, [{"client_id": OWNER, "token": None, "grants": {"a": "read"}, "per_subject": True}], "per_subject"),
        ({"issuer": ISSUER, "client_id": CLIENT_ID}, None, "exactly"),
        ({"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": SECRET, "extra": 1}, None, "exactly"),
        ({"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": ""}, None, "non-empty"),
        ({"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": SECRET + "\n"}, None, "whitespace"),
        ({"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": SECRET}, [{"client_id": OWNER, "token": None, "grants": {"a": "read", "*": "read-write"}}], "more than read on ['*']"),
        ({"issuer": 5, "client_id": CLIENT_ID, "client_secret": SECRET}, None, "issuer must be a non-empty string"),
        ({"issuer": "  ", "client_id": CLIENT_ID, "client_secret": SECRET}, None, "issuer must be a non-empty string"),
    ],
)
def test_a_section_that_cannot_sign_anyone_in_stops_the_start(tmp_path, section, rows, said):
    with pytest.raises(acl.AclConfigError) as raised:
        acl.load_config(_write_table(tmp_path, section, rows))
    assert said in str(raised.value)
    assert SECRET not in str(raised.value)


def test_another_top_level_key_is_still_refused(tmp_path):
    path = tmp_path / "acl.json"
    path.write_text(json.dumps({"clients": [{"client_id": "s", "token": "tok-s-0123456789abcd", "grants": {}}], "other": {}}))
    with pytest.raises(acl.AclConfigError):
        acl.load_config(str(path))


def test_a_table_with_the_section_and_no_clients_is_refused(tmp_path):
    path = tmp_path / "acl.json"
    path.write_text(json.dumps({"dashboard_sign_in": {"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": SECRET}}))
    with pytest.raises(acl.AclConfigError):
        acl.load_config(str(path))


def test_a_sign_in_row_may_also_name_agents_it_does_not_read(tmp_path):
    # "none" is below read: only grants above read are refused.
    rows = [{"client_id": OWNER, "token": None, "grants": {"a": "read", "b": "none"}}]
    loaded = acl.load_config(_write_table(tmp_path, {"issuer": ISSUER, "client_id": CLIENT_ID, "client_secret": SECRET}, rows))
    assert loaded.dashboard_sign_in.owner == OWNER


# ---- Signing in


@pytest.mark.asyncio
async def test_a_sign_in_runs_the_code_flow_with_pkce_and_opens_a_session_for_the_clients_row(signing):
    where, state, login = await _begin(signing)
    assert f"{where.scheme}://{where.netloc}{where.path}" == METADATA["authorization_endpoint"]
    q = {k: v[0] for k, v in parse_qs(where.query).items()}
    assert q["response_type"] == "code" and q["client_id"] == CLIENT_ID and q["state"] == state
    assert q["redirect_uri"] == f"{PUBLIC}/dashboard/callback" and q["resource"] == RESOURCE
    assert q["code_challenge_method"] == "S256" and "client_secret" not in q
    for flag in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/dashboard/callback", f"Max-Age={sign_in.LOGIN_SECONDS}"):
        assert flag in login

    status, headers, _, cookies = await _call(
        signing.app, "/dashboard/callback", query=f"code=the-code&state={state}".encode(),
        headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")],
    )
    assert status == 303 and headers["location"] == f"{PUBLIC}/dashboard/"
    session = _named(cookies, remote.COOKIE)
    for flag in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/dashboard/", f"Max-Age={sign_in.ABSOLUTE_SECONDS}"):
        assert flag in session
    assert "Max-Age=0" in _named(cookies, sign_in.LOGIN_COOKIE)  # the sign-in's cookie is dropped

    # The code went to the token endpoint with the verifier whose S256 is the challenge.
    [(url, form, auth)] = signing.idp.token_posts()
    assert form["grant_type"] == "authorization_code" and form["code"] == "the-code"
    assert form["redirect_uri"] == f"{PUBLIC}/dashboard/callback" and form["resource"] == RESOURCE
    digest = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).decode().rstrip("=")
    assert digest == q["code_challenge"]
    assert len(form["code_verifier"]) >= 43 and form["code_verifier"] not in login + where.geturl()
    assert auth["Authorization"] == "Basic " + base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()

    # The session reads what the client's row grants: agent a, not b.
    status, overview = await _overview(signing, session.split(";")[0])
    assert status == 200 and overview["counts"]["memories"] == 1


@pytest.mark.asyncio
async def test_the_session_file_holds_a_hash_of_the_id_and_no_access_token(signing):
    cookie = await _sign_in(signing)
    sid = cookie.split("=", 1)[1][len(sign_in.SESSION_PREFIX):]
    raw = open(signing.sign_in.sessions.path, "rb").read()
    assert sid.encode() not in raw
    rows = sqlite3.connect(signing.sign_in.sessions.path).execute("SELECT id_hash, owner, subject, refresh FROM sessions").fetchall()
    assert rows == [(hashlib.sha256(sid.encode()).hexdigest(), OWNER, "alice", "ref-1")]
    for access in signing.verifier.tokens:
        assert access.encode() not in raw


@pytest.mark.asyncio
async def test_a_callback_from_another_browser_or_a_used_state_opens_nothing(signing):
    _, state, _ = await _begin(signing)
    failed = f"{PUBLIC}/dashboard/#signin=failed"
    for query, cookie in (
        (f"code=c&state={state}", ""),  # no cookie: not the browser that left
        (f"code=c&state={state}", f"{sign_in.LOGIN_COOKIE}=another"),
        ("code=c&state=another", f"{sign_in.LOGIN_COOKIE}=another"),  # a state this server never made
    ):
        status, headers, _, cookies = await _call(
            signing.app, "/dashboard/callback", query=query.encode(), headers=[("cookie", cookie)] if cookie else []
        )
        assert status == 303 and headers["location"] == failed, query
        assert not any(c.startswith(remote.COOKIE + "=") for c in cookies)
    assert signing.idp.token_posts() == []
    # The right browser still finishes; the same state a second time does not.
    ok = await _call(signing.app, "/dashboard/callback", query=f"code=c&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")])
    assert ok[1]["location"] == f"{PUBLIC}/dashboard/"
    again = await _call(signing.app, "/dashboard/callback", query=f"code=c&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")])
    assert again[1]["location"] == failed and len(signing.idp.token_posts()) == 1


@pytest.mark.asyncio
async def test_a_sign_in_the_provider_refused_or_that_took_too_long_opens_nothing(signing):
    failed = f"{PUBLIC}/dashboard/#signin=failed"
    _, state, _ = await _begin(signing)
    denied = await _call(signing.app, "/dashboard/callback", query=f"error=access_denied&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")])
    assert denied[1]["location"] == failed and signing.idp.token_posts() == []
    _, state, _ = await _begin(signing)
    signing.clock[0] += sign_in.LOGIN_SECONDS
    late = await _call(signing.app, "/dashboard/callback", query=f"code=c&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")])
    assert late[1]["location"] == failed and signing.idp.token_posts() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client_id, subject",
    # Clients whose names sort before and after the sign-in client's.
    [("oauth:https://idp.example:another-client", "alice"), ("oauth:https://idp.example:zz-client", "alice"), (OWNER, "")],
)
async def test_a_token_for_another_client_opens_no_session(signing, client_id, subject):
    signing.idp.answer = lambda form: signing.idp.grant(form, client_id=client_id, subject=subject)
    _, state, _ = await _begin(signing)
    status, headers, _, cookies = await _call(
        signing.app, "/dashboard/callback", query=f"code=c&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")]
    )
    if client_id == OWNER:
        # No subject is still the sign-in client: the session opens, for "".
        assert headers["location"] == f"{PUBLIC}/dashboard/"
        return
    assert headers["location"] == f"{PUBLIC}/dashboard/#signin=failed"
    assert signing.sign_in.sessions.count() == 0


@pytest.mark.asyncio
async def test_a_sign_in_finishes_only_within_its_time(signing):
    async def finish_after(seconds):
        started = signing.clock[0]
        _, state, _ = await _begin(signing)
        signing.clock[0] = started + seconds
        _, headers, _, _ = await _call(
            signing.app, "/dashboard/callback", query=f"code=c&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")]
        )
        return headers["location"]

    assert await finish_after(sign_in.LOGIN_SECONDS - 1) == f"{PUBLIC}/dashboard/"
    assert (await finish_after(sign_in.LOGIN_SECONDS)).endswith("#signin=failed")
    assert (await finish_after(sign_in.LOGIN_SECONDS + 100)).endswith("#signin=failed")


@pytest.mark.asyncio
async def test_used_states_are_forgotten_once_their_sign_in_would_have_ended(signing):
    started = signing.clock[0]
    first = (await signing.sign_in.begin())[1]
    signing.clock[0] = started + 1
    second = (await signing.sign_in.begin())[1]
    assert signing.sign_in._spend(first) and signing.sign_in._spend(second)
    # The first ends exactly now; the second a second later.
    signing.clock[0] = started + sign_in.LOGIN_SECONDS
    assert signing.sign_in._spend((await signing.sign_in.begin())[1])
    assert first not in signing.sign_in._spent and len(signing.sign_in._spent) == 2
    signing.clock[0] = started + sign_in.LOGIN_SECONDS + 100
    assert signing.sign_in._spend((await signing.sign_in.begin())[1])
    assert second not in signing.sign_in._spent and len(signing.sign_in._spent) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/dashboard/login", "/dashboard/callback"])
@pytest.mark.parametrize("method", ["POST", "HEAD", "DELETE"])
async def test_the_sign_in_pages_answer_only_get(signing, path, method):
    status, headers, _, cookies = await _call(signing.app, path, method=method)
    assert status == 405 and headers["allow"] == "GET"
    assert cookies == [] and signing.idp.posts == []


@pytest.mark.asyncio
async def test_a_get_whose_method_was_read_from_the_request_is_served(signing):
    # A server decodes the method from the request line: equal to "GET", not the
    # same object as the literal.
    method = "".join(("G", "E", "T"))
    assert (await _call(signing.app, "/dashboard/login", method=method))[0] == 302


@pytest.mark.asyncio
@pytest.mark.parametrize("scopes, said", [(["openid", "offline_access"], "openid offline_access"), ([], None)])
async def test_the_scopes_asked_for_are_the_ones_configured(signing, scopes, said):
    provider = sign_in.Provider(signing.sign_in.client, RESOURCE, scopes, get=signing.idp.get, post=signing.idp.post, now=lambda: signing.clock[0])
    url = await provider.authorize_url("st", "ch", f"{PUBLIC}/dashboard/callback")
    q = {k: v[0] for k, v in parse_qs(urlsplit(url).query, keep_blank_values=True).items()}
    assert q.get("scope") == said


@pytest.mark.asyncio
async def test_a_refused_code_opens_nothing(signing):
    signing.idp.answer = lambda form: (400, {"error": "invalid_grant"})
    _, state, _ = await _begin(signing)
    _, headers, _, _ = await _call(signing.app, "/dashboard/callback", query=f"code=c&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")])
    assert headers["location"] == f"{PUBLIC}/dashboard/#signin=failed"
    assert signing.sign_in.sessions.count() == 0


# ---- Renewing, and the provider ending a session (bug-961)


@pytest.mark.asyncio
async def test_an_ended_access_token_is_renewed_and_a_refusal_ends_the_session(signing):
    cookie = await _sign_in(signing)
    signing.clock[0] += 60
    assert (await _overview(signing, cookie))[0] == 200
    assert len(signing.idp.token_posts()) == 1  # still within the access token's life
    signing.clock[0] += 300 - 60 - sign_in.RENEW_MARGIN_SECONDS
    assert (await _overview(signing, cookie))[0] == 200
    url, form, _ = signing.idp.token_posts()[-1]
    assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "ref-1" and form["resource"] == RESOURCE
    # The provider stops letting the person in: the next renewal is refused.
    signing.clock[0] += 300
    signing.idp.answer = lambda form: (400, {"error": "invalid_grant"})
    status, body = await _overview(signing, cookie)
    assert status == 401 and body["sign_in"] == "login"
    assert signing.sign_in.sessions.count() == 0
    posts = len(signing.idp.posts)
    assert (await _overview(signing, cookie))[0] == 401
    assert len(signing.idp.posts) == posts  # a session that is gone asks nothing


@pytest.mark.asyncio
async def test_a_provider_out_of_reach_refuses_the_request_and_keeps_the_session(signing):
    cookie = await _sign_in(signing)
    signing.clock[0] += 300

    def down(form):
        raise httpx.ConnectError("down")

    signing.idp.answer = down
    status, body = await _overview(signing, cookie)
    assert status == 503
    assert signing.sign_in.sessions.count() == 1
    signing.idp.answer = signing.idp.grant
    assert (await _overview(signing, cookie))[0] == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client_id, subject",
    # People whose names sort after and before the one signed in.
    [(OWNER, "mallory"), (OWNER, "aaron"), ("oauth:https://idp.example:another-client", "alice")],
)
async def test_a_renewal_that_names_another_person_or_client_ends_the_session(signing, client_id, subject):
    cookie = await _sign_in(signing)
    signing.clock[0] += 300
    signing.idp.answer = lambda form: signing.idp.grant(form, client_id=client_id, subject=subject)
    assert (await _overview(signing, cookie))[0] == 401
    assert signing.sign_in.sessions.count() == 0
    # Neither the kept refresh token nor the one the renewal answered stays usable.
    assert sorted(await _revoked(signing)) == ["ref-1", "ref-2"]


@pytest.mark.asyncio
async def test_a_refresh_token_the_provider_replaces_is_kept(signing):
    cookie = await _sign_in(signing)
    signing.clock[0] += 300
    assert (await _overview(signing, cookie))[0] == 200  # renewal answers ref-2
    signing.clock[0] += 300
    assert (await _overview(signing, cookie))[0] == 200
    assert signing.idp.token_posts()[-1][1]["refresh_token"] == "ref-2"


@pytest.mark.asyncio
async def test_two_requests_at_once_renew_once(signing):
    import asyncio

    cookie = await _sign_in(signing)
    signing.clock[0] += 300
    results = await asyncio.gather(*(_overview(signing, cookie) for _ in range(5)))
    assert [r[0] for r in results] == [200] * 5
    assert len(signing.idp.token_posts()) == 2
    assert signing.sign_in._renewing == {}


@pytest.mark.asyncio
async def test_an_access_token_is_renewed_from_the_margin_before_it_ends(signing):
    cookie = await _sign_in(signing)
    access_until = signing.clock[0] + signing.idp.lifetime
    signing.clock[0] = access_until - sign_in.RENEW_MARGIN_SECONDS - 1
    assert (await _overview(signing, cookie))[0] == 200
    assert len(signing.idp.token_posts()) == 1
    signing.clock[0] = access_until - sign_in.RENEW_MARGIN_SECONDS
    assert (await _overview(signing, cookie))[0] == 200
    assert len(signing.idp.token_posts()) == 2
    # A renewal alone leaves no lock behind it.
    assert signing.sign_in._renewing == {}


@pytest.mark.asyncio
async def test_renewals_of_one_session_never_overlap(signing):
    cookie = await _sign_in(signing)
    signing.idp.lifetime = sign_in.RENEW_MARGIN_SECONDS  # every renewal is due again at once
    signing.clock[0] += 300
    [id_hash] = [h for (h,) in signing.sign_in.sessions._db().execute("SELECT id_hash FROM sessions")]
    gates, in_flight, most = [], [0], [0]
    real = signing.idp.post

    async def held_post(url, form, headers):
        if url == METADATA["token_endpoint"]:
            gate = asyncio.Event()
            gates.append(gate)
            in_flight[0] += 1
            most[0] = max(most[0], in_flight[0])
            await gate.wait()
            in_flight[0] -= 1
        return await real(url, form, headers)

    async def until(done):
        for _ in range(2000):
            if done():
                return
            await asyncio.sleep(0.001)
        raise AssertionError("the requests did not get there")

    signing.sign_in.provider._post = held_post
    first = asyncio.create_task(_overview(signing, cookie))
    second = asyncio.create_task(_overview(signing, cookie))
    await until(lambda: len(gates) == 1 and signing.sign_in._renewing.get(id_hash, [None, 0])[1] == 2)
    gates[0].set()
    # One is done and the other renews (which one goes first is the event loop's
    # choice); a third that comes now waits for it.
    await until(lambda: (first.done() or second.done()) and len(gates) == 2)
    third = asyncio.create_task(_overview(signing, cookie))
    await until(lambda: len(gates) == 3 or signing.sign_in._renewing.get(id_hash, [None, 0])[1] == 2)
    assert most[0] == 1
    while not third.done():
        for gate in gates:
            gate.set()
        await asyncio.sleep(0.001)
    assert [(await t)[0] for t in (first, second, third)] == [200] * 3
    assert most[0] == 1 and signing.sign_in._renewing == {}


# ---- The session's own limits


async def _swept_just_before(t, when):
    """Have the store sweep its ended sessions 30 seconds before ``when`` (another
    person signs in), so at ``when`` only the session's own check can end it."""
    t.clock[0] = when - 30
    await _sign_in_as(t, "bob")
    t.clock[0] = when


@pytest.mark.asyncio
async def test_a_session_unused_for_the_idle_time_ends(signing):
    signing.idp.lifetime = 30 * 86400  # no renewal in the way
    cookie = await _sign_in(signing)
    signing.clock[0] += sign_in.IDLE_SECONDS - 1
    assert (await _overview(signing, cookie))[0] == 200
    await _swept_just_before(signing, signing.clock[0] + sign_in.IDLE_SECONDS)
    assert (await _overview(signing, cookie))[0] == 401


@pytest.mark.asyncio
async def test_a_session_used_all_along_still_ends_at_the_absolute_time(signing):
    signing.idp.lifetime = 30 * 86400
    cookie = await _sign_in(signing)
    started = signing.clock[0]
    while signing.clock[0] + 3600 < started + sign_in.ABSOLUTE_SECONDS:
        signing.clock[0] += 3600
        assert (await _overview(signing, cookie))[0] == 200
    await _swept_just_before(signing, started + sign_in.ABSOLUTE_SECONDS)
    assert (await _overview(signing, cookie))[0] == 401


def test_the_limits_are_the_documented_ones():
    # The docs say a session ends after eight hours unused and seven days in all, a
    # sign-in has ten minutes, and a person's 21st session pushes out their oldest.
    assert sign_in.IDLE_SECONDS == 8 * 3600
    assert sign_in.ABSOLUTE_SECONDS == 7 * 86400
    assert sign_in.LOGIN_SECONDS == 600
    assert sign_in.MAX_PER_SUBJECT == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["idle", "absolute"])
async def test_a_session_past_its_limit_ends_between_sweeps_not_only_at_the_limit(signing, limit):
    signing.idp.lifetime = 30 * 86400
    cookie = await _sign_in(signing)
    started = signing.clock[0]
    if limit == "idle":
        boundary = started + sign_in.IDLE_SECONDS
    else:
        while signing.clock[0] + 3600 < started + sign_in.ABSOLUTE_SECONDS:
            signing.clock[0] += 3600
            assert (await _overview(signing, cookie))[0] == 200
        boundary = started + sign_in.ABSOLUTE_SECONDS
    await _swept_just_before(signing, boundary + 10)
    assert (await _overview(signing, cookie))[0] == 401


def _used(t):
    [(used,)] = t.sign_in.sessions._db().execute("SELECT used FROM sessions").fetchall()
    return used


@pytest.mark.asyncio
async def test_when_a_session_was_used_is_written_at_most_once_a_minute(signing):
    signing.idp.lifetime = 30 * 86400
    cookie = await _sign_in(signing)
    started = signing.clock[0]
    signing.clock[0] = started + sign_in.TOUCH_SECONDS - 1
    assert (await _overview(signing, cookie))[0] == 200
    assert _used(signing) == started
    signing.clock[0] = started + sign_in.TOUCH_SECONDS
    assert (await _overview(signing, cookie))[0] == 200
    assert _used(signing) == started + sign_in.TOUCH_SECONDS


def test_a_session_used_all_along_that_no_one_comes_back_to_is_swept_at_the_absolute_time(tmp_path):
    sessions = sign_in.Sessions(str(tmp_path / "store.db"))
    try:
        t0 = 1_800_000_000.0
        value = sessions.create(OWNER, "alice", t0 + 1, "the-refresh", t0)
        sid = value[len(sign_in.SESSION_PREFIX):]
        held = sign_in.Held(sign_in._hash(sid), OWNER, "alice", t0, t0, t0 + 1, "the-refresh")
        sessions.touch(held, t0 + sign_in.ABSOLUTE_SECONDS - 100)  # not idle when the sweep comes
        # Another session's lookup sweeps the store.
        assert sessions.get(sign_in.SESSION_PREFIX + "b" * 43, t0 + sign_in.ABSOLUTE_SECONDS + 1) is None
        assert sessions.count() == 0
        assert sessions.take_ended() == ["the-refresh"]
    finally:
        sessions.close()


@pytest.mark.asyncio
async def test_an_in_memory_store_serves_requests_on_any_thread():
    sessions = sign_in.Sessions(":memory:")
    try:
        value = sessions.create(OWNER, "alice", 2.0, "r", 1.0)
        held = await asyncio.to_thread(sessions.get, value, 1.0)
        assert held is not None and held.subject == "alice"
    finally:
        sessions.close()


def test_the_refresh_and_access_tokens_are_not_in_a_representation():
    held = sign_in.Held("h", OWNER, "alice", 1.0, 1.0, 2.0, "the-refresh-token")
    tokens = sign_in.Tokens("the-access-token", "the-other-refresh-token")
    assert "the-refresh-token" not in repr(held)
    assert "the-access-token" not in repr(tokens) and "the-other-refresh-token" not in repr(tokens)


_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


@pytest.mark.parametrize(
    "value, sid",
    [
        ("s1." + "a" * 39, None),
        ("s1." + "a" * 40, "a" * 40),
        ("s1." + "a" * 64, "a" * 64),
        ("s1." + "a" * 65, None),
        ("s1." + "a" * 42 + "!", None),
        ("s1." + _ALPHABET, _ALPHABET),  # every character it may hold
        ("s2." + "a" * 43, None),
    ],
)
def test_a_session_id_is_40_to_64_characters_of_its_alphabet(value, sid):
    assert sign_in._session_id(value) == sid


def test_the_sessions_file_is_beside_the_store_and_none_for_one_in_memory(tmp_path):
    # A path read from the environment is equal to ":memory:", not the same object.
    assert sign_in.path_for("".join((":memory", ":"))) is None
    assert sign_in.path_for(":memory:") is None and sign_in.path_for("") is None
    assert sign_in.path_for(str(tmp_path / "store.db")) == f"{tmp_path / 'store.db'}.dashboard-sessions.db"
    # A relative path sorts after ":memory:"; it is still a file.
    assert sign_in.path_for("store.db") == "store.db.dashboard-sessions.db"


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="posix modes only")
@pytest.mark.parametrize("mode, private", [(0o600, True), (0o400, True), (0o601, False), (0o610, False), (0o604, False), (0o640, False)])
def test_a_file_any_other_account_can_reach_is_not_private(tmp_path, mode, private):
    path = tmp_path / "f"
    path.write_bytes(b"")
    os.chmod(path, mode)
    if private:
        sign_in._require_private(str(path))
    else:
        with pytest.raises(PermissionError):
            sign_in._require_private(str(path))


@pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="posix modes only")
@pytest.mark.parametrize("other", [1, -1])
def test_a_file_another_account_owns_is_not_private(tmp_path, monkeypatch, other):
    path = tmp_path / "f"
    path.write_bytes(b"")
    os.chmod(path, 0o600)
    # This process runs as an account whose id sorts either side of the owner's.
    owner = os.lstat(path).st_uid
    monkeypatch.setattr(sign_in.os, "geteuid", lambda: owner + other)
    with pytest.raises(PermissionError):
        sign_in._require_private(str(path))


@pytest.mark.parametrize(
    "url, https",
    [(None, False), ("", False), (5, False), ("http://h", False), ("wss://h", False), ("https://", False), ("https://[bad", False), ("https://h", True)],
)
def test_only_an_https_address_with_a_host_is_https(url, https):
    assert sign_in._https(url) is https


@pytest.mark.asyncio
@pytest.mark.parametrize("client_id", ["aa-client", "zz-client"])
async def test_a_table_whose_sign_in_names_another_client_ends_the_session(signing, client_id):
    cookie = await _sign_in(signing)
    acl.activate(_table_for(client_id))
    assert (await _overview(signing, cookie))[0] == 401
    assert signing.sign_in.sessions.count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("table", ["none", "no-section"])
async def test_a_table_without_the_sign_in_ends_the_session(signing, table):
    cookie = await _sign_in(signing)
    acl.activate(None if table == "none" else dataclasses.replace(_table(), dashboard_sign_in=None))
    assert (await _overview(signing, cookie))[0] == 401
    assert signing.sign_in.sessions.count() == 0


@pytest.mark.asyncio
async def test_a_static_token_of_another_client_does_not_end_the_session(signing):
    # Client "a" sorts before the sign-in client.
    cookie = await _sign_in(signing)
    base = _table()
    acl.activate(
        dataclasses.replace(
            base,
            grants_by_client={**base.grants_by_client, "a": {"a": acl.PERM_READ}},
            token_entries=(("tok-a-0123456789abcdef", "a"), *base.token_entries),
        )
    )
    assert (await _overview(signing, cookie))[0] == 200


def _table_for(client_id):
    """The access table, with its sign-in section naming ``client_id`` and a row for it."""
    base = _table()
    owner = f"oauth:{ISSUER}:{client_id}"
    return dataclasses.replace(
        base,
        grants_by_client={**base.grants_by_client, owner: {"a": acl.PERM_READ}},
        dashboard_sign_in=acl.DashboardSignIn(issuer=ISSUER, client_id=client_id, secret=SECRET),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("client_id", ["aa-client", "zz-client"])
async def test_a_session_another_sign_in_client_opened_ends_when_this_one_reads_it(signing, client_id):
    cookie = await _sign_in(signing)
    acl.activate(_table_for(client_id))
    client = acl.active_config().dashboard_sign_in
    provider = sign_in.Provider(client, RESOURCE, [], get=signing.idp.get, post=signing.idp.post, now=lambda: signing.clock[0])
    other = sign_in.SignIn(signing.path, client, signing.verifier, RESOURCE, [], PUBLIC, remote.PREFIX, provider=provider)
    try:
        assert await other.session(cookie.split("=", 1)[1]) is None
        assert other.sessions.count() == 0
        while other._revoking:
            await asyncio.gather(*list(other._revoking))
    finally:
        other.sessions.close()
    assert [p[1]["token"] for p in signing.idp.posts if p[0] == METADATA["revocation_endpoint"]] == ["ref-1"]


@pytest.mark.asyncio
async def test_removing_or_narrowing_the_clients_row_ends_its_sessions(signing):
    cookie = await _sign_in(signing)
    acl.activate(_table(grants={"*": acl.PERM_READ}))
    status, overview = await _overview(signing, cookie)
    assert status == 200 and overview["counts"]["memories"] == 2  # grants read again
    acl.activate(_table(static_token="tok-owner-0123456789"))  # a static token would open it another way
    assert (await _overview(signing, cookie))[0] == 401
    cookie = await _sign_in_after(signing, _table())
    acl.activate(_table(per_subject=True))
    assert (await _overview(signing, cookie))[0] == 401


async def _sign_in_after(t, table):
    acl.activate(table)
    return await _sign_in(t)


@pytest.mark.asyncio
async def test_one_persons_sessions_past_the_cap_push_out_only_their_oldest(signing):
    first = await _sign_in(signing)
    signing.clock[0] += 1
    other = await _sign_in_as(signing, "bob")
    for _ in range(sign_in.MAX_PER_SUBJECT):
        signing.clock[0] += 1
        await _sign_in(signing)
    assert (await _overview(signing, first))[0] == 401
    assert (await _overview(signing, other))[0] == 200


async def _sign_in_as(t, subject):
    t.idp.answer = lambda form: t.idp.grant(form, subject=subject)
    try:
        return await _sign_in(t)
    finally:
        t.idp.answer = t.idp.grant


@pytest.mark.asyncio
async def test_sign_ins_others_start_do_not_push_out_one_under_way(signing):
    # Starting one needs no credential, so the server keeps nothing for it.
    _, state, _ = await _begin(signing)
    for _ in range(sign_in.MAX_SPENT * 2):
        await _begin(signing)
    _, headers, _, _ = await _call(signing.app, "/dashboard/callback", query=f"code=c&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")])
    assert headers["location"] == f"{PUBLIC}/dashboard/"


@pytest.mark.asyncio
async def test_a_state_this_server_did_not_sign_opens_nothing(signing):
    _, state, _ = await _begin(signing)
    nonce, until, mac = state.split(".")
    for bad in (
        f"{nonce}.{int(until) + 3600}.{mac}",  # a later end under the first one's signature
        f"{nonce}.{until}.{mac[:-1]}{'B' if mac[-1] == 'A' else 'A'}",
        f"{secrets.token_urlsafe(32)}.{until}.{mac}",
        nonce,
    ):
        _, headers, _, _ = await _call(signing.app, "/dashboard/callback", query=f"code=c&state={bad}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={bad}")])
        assert headers["location"].endswith("#signin=failed"), bad
    assert signing.idp.token_posts() == []


@pytest.mark.asyncio
async def test_the_used_states_remembered_are_held_to_a_number(signing):
    states = [(await signing.sign_in.begin())[1] for _ in range(sign_in.MAX_SPENT + 1)]
    assert all(signing.sign_in._spend(state) for state in states)
    assert len(signing.sign_in._spent) == sign_in.MAX_SPENT
    assert not signing.sign_in._spend(states[-1])


# ---- Whatever ends a session revokes its refresh token


async def _revoked(t):
    """The refresh tokens revoked at the provider, once the ones sent in the background are done."""
    while t.sign_in._revoking:
        await asyncio.gather(*list(t.sign_in._revoking))
    return [p[1]["token"] for p in t.idp.posts if p[0] == METADATA["revocation_endpoint"]]


def _kept(t):
    return [r for (r,) in t.sign_in.sessions._db().execute("SELECT refresh FROM sessions ORDER BY started")]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["idle", "row", "cap", "unvisited-on-sign-in", "unvisited-on-use"])
async def test_a_session_the_server_ends_has_its_refresh_token_revoked(signing, how):
    signing.idp.lifetime = 30 * 86400  # no renewal in the way
    cookie = await _sign_in(signing)
    [refresh] = _kept(signing)
    if how == "idle":
        signing.clock[0] += sign_in.IDLE_SECONDS
        assert (await _overview(signing, cookie))[0] == 401
    elif how == "row":
        acl.activate(_table(static_token="tok-owner-0123456789"))
        assert (await _overview(signing, cookie))[0] == 401
    elif how == "cap":
        for _ in range(sign_in.MAX_PER_SUBJECT):
            signing.clock[0] += 1
            await _sign_in(signing)
    elif how == "unvisited-on-sign-in":  # no one comes back to it
        signing.clock[0] += sign_in.IDLE_SECONDS
        await _sign_in_as(signing, "bob")
    else:
        signing.clock[0] += sign_in.IDLE_SECONDS - 100
        other = await _sign_in_as(signing, "bob")
        signing.clock[0] += 100
        assert (await _overview(signing, other))[0] == 200
    assert refresh in await _revoked(signing)
    assert refresh not in _kept(signing)


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["row", "client"])
async def test_a_sign_in_that_opens_no_session_revokes_the_refresh_token_it_got(signing, why):
    if why == "row":
        acl.activate(_table(static_token="tok-owner-0123456789"))
    else:
        signing.idp.answer = lambda form: signing.idp.grant(form, client_id="oauth:https://idp.example:another-client")
    _, state, _ = await _begin(signing)
    _, headers, _, _ = await _call(signing.app, "/dashboard/callback", query=f"code=c&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")])
    assert headers["location"].endswith("#signin=failed")
    assert await _revoked(signing) == ["ref-1"]


@pytest.mark.asyncio
async def test_a_deleted_sessions_refresh_token_does_not_stay_in_the_file(signing):
    signing.idp.lifetime = 30 * 86400
    unique = "refresh-" + secrets.token_hex(16)
    signing.idp.answer = lambda form: (lambda r: (r[0], {**r[1], "refresh_token": unique}))(signing.idp.grant(form))
    cookie = await _sign_in(signing)
    signing.clock[0] += sign_in.IDLE_SECONDS
    assert (await _overview(signing, cookie))[0] == 401
    with open(sign_in.path_for(signing.path), "rb") as f:
        assert unique.encode() not in f.read()


@pytest.mark.asyncio
async def test_an_access_token_without_an_end_opens_no_session(signing):
    def no_end(form):
        status, body = signing.idp.grant(form)
        signing.verifier.tokens[body["access_token"]].expires_at = None
        return status, body

    signing.idp.answer = no_end
    _, state, _ = await _begin(signing)
    _, headers, _, _ = await _call(signing.app, "/dashboard/callback", query=f"code=c&state={state}".encode(), headers=[("cookie", f"{sign_in.LOGIN_COOKIE}={state}")])
    assert headers["location"].endswith("#signin=failed") and signing.sign_in.sessions.count() == 0


@pytest.mark.asyncio
async def test_failed_sign_ins_reach_the_log_at_warning_once_a_minute(signing, caplog, monkeypatch):
    monkeypatch.setattr(remote, "_sign_in_warned", [float("-inf")])
    with caplog.at_level(logging.DEBUG, logger="cpersona.dashboard.remote"):
        for _ in range(5):
            await _call(signing.app, "/dashboard/callback", query=b"code=c&state=x")
    failures = [r for r in caplog.records if "did not finish" in r.getMessage()]
    assert len(failures) == 5 and [r.levelno for r in failures].count(logging.WARNING) == 1


@pytest.mark.asyncio
async def test_signing_out_deletes_the_session_and_revokes_its_refresh_token(signing):
    cookie = await _sign_in(signing)
    head = await _call(signing.app, "/dashboard/api/logout", headers=[("cookie", cookie)], method="HEAD")
    assert head[0] == 204 and signing.sign_in.sessions.count() == 1  # a HEAD ends nothing
    status, _, _, cookies = await _call(signing.app, "/dashboard/api/logout", headers=[("cookie", cookie)])
    assert status == 204 and "Max-Age=0" in _named(cookies, remote.COOKIE)
    assert signing.sign_in.sessions.count() == 0
    url, form, auth = signing.idp.posts[-1]
    assert url == METADATA["revocation_endpoint"] and form["token"] == "ref-1" and form["token_type_hint"] == "refresh_token"
    assert auth["Authorization"].startswith("Basic ")
    assert (await _overview(signing, cookie))[0] == 401


@pytest.mark.asyncio
# The random value gets a fixed id: an id made from it differs in every process that
# collects the suite, and parallel workers must all collect the same tests.
@pytest.mark.parametrize(
    "value",
    ["s1.", "s1." + "A" * 39, "s1." + "!" * 43, pytest.param("s1." + secrets.token_urlsafe(32), id="s1.random"), "v1.x.y.z"],
)
async def test_a_value_this_server_did_not_make_opens_nothing(signing, value):
    status, body = await _overview(signing, f"{remote.COOKIE}={value}")
    assert status == 401 and body["sign_in"] == "login"


@pytest.mark.asyncio
async def test_without_a_sign_in_the_refusal_offers_none(db, monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", PUBLIC)
    app = remote.make_app(database.DB_PATH, origins=frozenset({PUBLIC}))
    status, _, body, _ = await _call(app, "/dashboard/api/overview")
    assert status == 401 and "sign_in" not in json.loads(body)
    assert (await _call(app, "/dashboard/login"))[0] == 404


@pytest.mark.asyncio
async def test_without_a_sign_in_a_session_value_of_its_shape_is_refused(db, monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", PUBLIC)
    app = remote.make_app(database.DB_PATH, origins=frozenset({PUBLIC}))
    status, _, body, _ = await _call(app, "/dashboard/api/overview", headers=[("cookie", f"{remote.COOKIE}={sign_in.SESSION_PREFIX}{'a' * 43}")])
    assert status == 401 and "sign_in" not in json.loads(body)


@pytest.mark.asyncio
async def test_a_plain_http_page_offers_no_sign_in(signing):
    door = remote.HeaderDoor(database.DB_PATH)
    app = remote.make_app(database.DB_PATH, door=door, signing_in=signing.sign_in)
    status, _, body, _ = await _call(app, "/dashboard/api/overview")
    assert status == 401 and "sign_in" not in json.loads(body)
    assert (await _call(app, "/dashboard/login"))[0] == 404


# ---- The provider's metadata


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"issuer": "https://elsewhere.example"},
        {"token_endpoint": "http://idp.example/oauth2/token"},
        {"authorization_endpoint": None},
        {"token_endpoint_auth_methods_supported": ["private_key_jwt"]},
    ],
)
async def test_metadata_that_is_not_this_issuers_or_not_usable_starts_no_sign_in(signing, change):
    signing.idp.metadata.update(change)
    status, headers, _, cookies = await _call(signing.app, "/dashboard/login")
    assert status == 303 and headers["location"].endswith("#signin=failed")
    assert not any(c.startswith(sign_in.LOGIN_COOKIE + "=") for c in cookies)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first", ["unreachable", "status", "not-found", "too-large", "not-json", "other-issuer", "later-issuer", "plain-http"]
)
async def test_a_first_spelling_that_does_not_serve_the_metadata_leaves_the_next_one_to_try(signing, first):
    # RFC 8414 and OpenID Connect name the metadata at two addresses; the second is
    # asked whatever went wrong with the first. What the first answers names another
    # authorization endpoint, so a sign-in that used it would go there.
    good = json.dumps(signing.idp.metadata).encode()
    elsewhere = {**signing.idp.metadata, "authorization_endpoint": f"{ISSUER}/first/authorize"}
    usable = json.dumps(elsewhere).encode()
    bad = {
        "status": (500, usable),
        "not-found": (404, usable),
        "too-large": (200, usable + b" " * (sign_in.MAX_ANSWER_BYTES + 1 - len(usable))),
        "not-json": (200, b"<html>"),
        "other-issuer": (200, json.dumps({**elsewhere, "issuer": "https://elsewhere.example"}).encode()),
        "later-issuer": (200, json.dumps({**elsewhere, "issuer": "https://zz.example"}).encode()),
        "plain-http": (200, json.dumps({**elsewhere, "token_endpoint": "http://idp.example/token"}).encode()),
    }

    async def get(url):
        if url == f"{ISSUER}/.well-known/oauth-authorization-server":
            if first == "unreachable":
                raise httpx.ConnectError("refused")
            return bad[first]
        return 200, good

    signing.sign_in.provider._get = get
    status, headers, _, _ = await _call(signing.app, "/dashboard/login")
    assert status == 302 and headers["location"].startswith(METADATA["authorization_endpoint"] + "?")


@pytest.mark.asyncio
async def test_metadata_of_exactly_the_size_read_is_used(signing):
    elsewhere = json.dumps({**signing.idp.metadata, "authorization_endpoint": f"{ISSUER}/first/authorize"}).encode()
    exact = elsewhere + b" " * (sign_in.MAX_ANSWER_BYTES - len(elsewhere))

    async def get(url):
        return (200, exact) if url == f"{ISSUER}/.well-known/oauth-authorization-server" else await signing.idp.get(url)

    signing.sign_in.provider._get = get
    status, headers, _, _ = await _call(signing.app, "/dashboard/login")
    assert status == 302 and headers["location"].startswith(f"{ISSUER}/first/authorize?")


@pytest.mark.asyncio
async def test_metadata_that_could_not_be_read_is_not_asked_for_again_at_once(signing):
    asked = []

    async def down(url):
        asked.append(url)
        return 503, b""

    signing.sign_in.provider._get = down
    for _ in range(5):
        assert (await _call(signing.app, "/dashboard/login"))[1]["location"].endswith("#signin=failed")
    once = len(asked)
    assert once >= 1 and len(asked) == once  # one reading for all five
    signing.sign_in.provider._get = signing.idp.get
    assert (await _call(signing.app, "/dashboard/login"))[0] == 303  # still remembered
    signing.clock[0] += sign_in.METADATA_RETRY_SECONDS
    assert (await _call(signing.app, "/dashboard/login"))[0] == 302


@pytest.mark.asyncio
async def test_metadata_that_could_not_be_read_is_asked_for_again_only_after_the_wait(signing):
    failed_at = signing.clock[0]

    async def down(url):
        return 503, b""

    signing.sign_in.provider._get = down
    assert (await _call(signing.app, "/dashboard/login"))[0] == 303
    signing.sign_in.provider._get = signing.idp.get
    signing.clock[0] = failed_at + sign_in.METADATA_RETRY_SECONDS - 1
    assert (await _call(signing.app, "/dashboard/login"))[0] == 303
    signing.clock[0] = failed_at + sign_in.METADATA_RETRY_SECONDS + 1
    assert (await _call(signing.app, "/dashboard/login"))[0] == 302


@pytest.mark.asyncio
async def test_the_metadata_is_read_once_for_requests_at_once_and_again_when_it_is_old(signing):
    asked = []

    async def get(url):
        asked.append(url)
        await asyncio.sleep(0)  # the other requests come while this one reads
        return await signing.idp.get(url)

    signing.sign_in.provider._get = get
    read_at = signing.clock[0]
    answers = await asyncio.gather(*(_call(signing.app, "/dashboard/login") for _ in range(3)))
    assert [a[0] for a in answers] == [302] * 3 and len(asked) == 1
    signing.clock[0] = read_at + sign_in.METADATA_SECONDS - 1
    assert (await _call(signing.app, "/dashboard/login"))[0] == 302 and len(asked) == 1
    signing.clock[0] = read_at + sign_in.METADATA_SECONDS
    assert (await _call(signing.app, "/dashboard/login"))[0] == 302 and len(asked) == 2
    signing.clock[0] += sign_in.METADATA_SECONDS + 100
    assert (await _call(signing.app, "/dashboard/login"))[0] == 302 and len(asked) == 3


@pytest.mark.asyncio
async def test_a_provider_that_takes_only_the_secret_in_the_form_gets_it_there(signing):
    signing.idp.metadata["token_endpoint_auth_methods_supported"] = ["client_secret_post"]
    await _sign_in(signing)
    _, form, headers = signing.idp.token_posts()[0]
    assert form["client_id"] == CLIENT_ID and form["client_secret"] == SECRET and "Authorization" not in headers


def test_the_basic_credentials_are_form_encoded_first():
    client = acl.DashboardSignIn(issuer=ISSUER, client_id="a:b", secret="p w&+")
    provider = sign_in.Provider(client, RESOURCE, [])
    _, headers = provider._signed(sign_in.Endpoints("https://x/a", "https://x/t", "", "client_secret_basic"), {})
    assert base64.b64decode(headers["Authorization"].split()[1]).decode() == "a%3Ab:p+w%26%2B"


def _provider_answering(clock, status, body: bytes):
    """A provider whose token endpoint answers ``status`` with ``body`` as it is."""
    idp = Idp(Verifier(), clock)

    async def post(url, form, headers):
        return status, body

    return sign_in.Provider(acl.DashboardSignIn(issuer=ISSUER, client_id=CLIENT_ID, secret=SECRET), RESOURCE, [], get=idp.get, post=post, now=lambda: clock[0])


def _exactly(doc: dict, size: int) -> bytes:
    raw = json.dumps(doc).encode()
    return raw + b" " * (size - len(raw))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, body",
    [
        (401, json.dumps({"error": 5}).encode()),  # an error that is not a code
        (403, json.dumps({"error": "invalid_grant"}).encode()),  # not a status RFC 6749 refuses with
        (400, _exactly({"error": "invalid_grant"}, sign_in.MAX_ANSWER_BYTES + 1)),
        (400, b"<html>"),
        (200, json.dumps([{"access_token": "a"}]).encode()),
        (200, json.dumps({"access_token": "", "refresh_token": "r"}).encode()),
        (200, json.dumps({"access_token": 5, "refresh_token": "r"}).encode()),
        (200, json.dumps({"access_token": "a", "refresh_token": 5}).encode()),
        (201, json.dumps({"access_token": "a", "refresh_token": "r"}).encode()),
    ],
)
async def test_an_answer_that_is_not_a_grant_or_a_refusal_leaves_the_provider_unavailable(clock, status, body):
    with pytest.raises(sign_in.ProviderUnavailable):
        await _provider_answering(clock, status, body).token({"grant_type": "refresh_token", "refresh_token": "r"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, body, said",
    [
        (400, json.dumps({"error": "invalid_grant"}).encode(), "invalid_grant"),
        (401, json.dumps({"error": "invalid_client"}).encode(), "invalid_client"),
        (400, _exactly({"error": "invalid_grant"}, sign_in.MAX_ANSWER_BYTES), "invalid_grant"),
        (400, json.dumps({"error": "x" * 100}).encode(), "x" * 64),  # held to 64 characters
    ],
)
async def test_an_error_the_protocol_defines_is_a_refusal(clock, status, body, said):
    with pytest.raises(sign_in.Refused) as raised:
        await _provider_answering(clock, status, body).token({"grant_type": "refresh_token", "refresh_token": "r"})
    assert str(raised.value) == said


@pytest.mark.asyncio
async def test_a_grant_is_read_from_a_good_answer(clock):
    body = json.dumps({"access_token": "the-access", "refresh_token": "the-refresh"}).encode()
    tokens = await _provider_answering(clock, 200, body).token({"grant_type": "refresh_token", "refresh_token": "r"})
    assert (tokens.access, tokens.refresh) == ("the-access", "the-refresh")


@pytest.mark.asyncio
async def test_revoking_a_token_at_a_provider_out_of_reach_raises_nothing(clock):
    idp = Idp(Verifier(), clock)

    async def down(url, form, headers):
        raise httpx.ConnectError("down")

    provider = sign_in.Provider(acl.DashboardSignIn(issuer=ISSUER, client_id=CLIENT_ID, secret=SECRET), RESOURCE, [], get=idp.get, post=down, now=lambda: clock[0])
    assert await provider.revoke("r") is None


def _post_transport(monkeypatch, handler):
    seen = []

    def wrapped(request):
        seen.append(request)
        return handler(request)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(wrapped), **kw))
    return seen


@pytest.mark.asyncio
async def test_a_post_to_the_provider_does_not_follow_a_redirect(monkeypatch):
    seen = _post_transport(
        monkeypatch,
        lambda r: httpx.Response(307, headers={"location": "https://elsewhere.example/token"})
        if r.url.host == "idp.example"
        else httpx.Response(200, content=b"followed"),
    )
    status, body = await sign_in._http_post(METADATA["token_endpoint"], {"a": "b"}, {})
    assert status == 307 and body != b"followed" and len(seen) == 1


@pytest.mark.asyncio
async def test_a_post_reads_the_answer_until_it_is_past_the_cap(monkeypatch):
    chunk, chunks = 1024, 100

    async def stream():
        for _ in range(chunks):
            yield b"x" * chunk

    _post_transport(
        monkeypatch,
        lambda r: httpx.Response(200, content=stream()) if r.url.path == "/large" else httpx.Response(200, content=b'{"access_token": "a"}'),
    )
    status, body = await sign_in._http_post(f"{ISSUER}/large", {}, {})
    # Read just far enough to know the answer is too large, not all of it.
    assert status == 200 and sign_in.MAX_ANSWER_BYTES < len(body) < chunk * chunks
    assert await sign_in._http_post(f"{ISSUER}/small", {}, {}) == (200, b'{"access_token": "a"}')


# ---- bug-961: a link no longer opens a session for a client a provider asserts


def test_a_link_opens_no_session_for_a_client_without_a_static_token(db):
    acl.activate(_table())
    assert not remote.link_opens(OWNER) and remote.link_opens("s")
    assert remote.redeem(remote.issue_link(OWNER), database.DB_PATH) is None
    # A cookie such a link opened before this fix, bound to nothing but its name.
    until = 1_900_000_000
    mac = remote._mac(remote._signing_key(database.DB_PATH), OWNER, until, b"")
    old = f"{remote._VERSION}.{remote._b64(OWNER.encode())}.{until}.{mac}"
    assert remote.session(old, database.DB_PATH) is None
    # A static client's link still opens one.
    assert remote.session(remote.redeem(remote.issue_link("s"), database.DB_PATH), database.DB_PATH) is not None


def _as(principal_id):
    return acl.set_principal(acl.Principal(client_id=principal_id))


def test_open_dashboard_sends_a_provider_signed_caller_to_the_sign_in_page(db, monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", PUBLIC)
    acl.activate(_table())
    token = _as(OWNER)
    try:
        monkeypatch.setattr(server, "_dashboard_signing_in", None)
        refused = server._open_remote_dashboard()
        assert refused["ok"] is False and "dashboard_sign_in" in refused["error"]
        monkeypatch.setattr(server, "_dashboard_signing_in", object())
        out = server._open_remote_dashboard()
        assert out["ok"] is True and out["sign_in"] is True and out["url"] == f"{PUBLIC}/dashboard/login"
        assert out["read_only"] is True
        assert remote._links == {}  # no link was made
    finally:
        acl.reset_principal(token)
    token = _as("s")
    try:
        assert "#c=" in server._open_remote_dashboard()["url"]
    finally:
        acl.reset_principal(token)


def test_without_an_access_table_any_caller_gets_the_servers_link(db, monkeypatch):
    # Without an ACL the server serves one operator, whoever the connection says it is.
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", PUBLIC)
    acl.activate(None)
    token = _as(OWNER)
    try:
        out = server._open_remote_dashboard()
    finally:
        acl.reset_principal(token)
    assert out["ok"] is True and "#c=" in out["url"]
    code = out["url"].rsplit("#c=", 1)[1]
    assert remote._links[code][1] == ""


@pytest.mark.asyncio
async def test_a_link_the_server_cannot_give_is_refused_as_a_conflict(db, monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "")
    answer = await server._remote_dashboard_link(None)
    assert answer.status_code == 409 and json.loads(answer.body)["error"]


# ---- Wiring through the server's app


def _oauth_server(monkeypatch, public=PUBLIC):
    monkeypatch.setattr(config, "DASHBOARD", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", True)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", public)
    monkeypatch.setattr(config, "OAUTH_RESOURCE", RESOURCE)
    monkeypatch.setattr(config, "OAUTH_AUTHORIZATION_SERVERS", ISSUER)

    async def endpoint(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"mcp"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    return lambda table: server._build_http_app("", endpoint, lifespan, acl_config=table)


@pytest.mark.asyncio
async def test_the_server_offers_the_sign_in_when_everything_it_needs_is_there(db, monkeypatch, clock):
    build = _oauth_server(monkeypatch)
    acl.activate(_table())
    idp = Idp(Verifier(), clock)
    monkeypatch.setattr(sign_in, "_http_get", idp.get)
    made = []
    real = server._oauth_verifier
    monkeypatch.setattr(server, "_oauth_verifier", lambda *a: made.append(real(*a)) or made[-1])
    app = build(_table())
    assert isinstance(server._dashboard_signing_in, sign_in.SignIn)
    # The sign-in verifies its tokens with the verifier the bearer check uses.
    assert len(made) == 1 and server._dashboard_signing_in.verifier is made[0] is not None
    # Through the bearer check, which lets the dashboard's prefix through.
    status, headers, _, _ = await _call(app, "/dashboard/login")
    assert status == 302 and headers["location"].startswith(METADATA["authorization_endpoint"] + "?")


@pytest.mark.parametrize(
    "setting, value, said",
    [
        ("DASHBOARD_REMOTE", False, "remote dashboard is off"),
        ("DASHBOARD_PUBLIC_URL", "http://127.0.0.1:8402", "not an https address"),
        ("DASHBOARD_PUBLIC_URL", "wss://memory.example.com", "not an https address"),  # a scheme that sorts after https
        ("OAUTH_RESOURCE", "", "verification is off"),
        ("OAUTH_AUTHORIZATION_SERVERS", "https://other-idp.example", "is not one of"),
    ],
)
def test_a_sign_in_that_cannot_work_is_not_offered_and_the_log_says_why(db, monkeypatch, caplog, setting, value, said):
    build = _oauth_server(monkeypatch)
    monkeypatch.setattr(config, setting, value)
    with caplog.at_level(logging.WARNING):
        build(_table())
    assert server._dashboard_signing_in is None
    assert any("dashboard_sign_in is not used" in r.getMessage() and said in r.getMessage() for r in caplog.records)
    caplog.clear()
    build(acl.AclConfig(grants_by_client={"s": {}}, token_entries=(("tok-s", "s"),)))
    assert not any("dashboard_sign_in" in r.getMessage() for r in caplog.records)


def test_a_sign_in_without_a_token_verifier_is_not_offered(db, monkeypatch, caplog):
    # Discovery can be on while verification is off (the access table can turn it
    # off); a sign-in then has nothing to check the provider's tokens with.
    build = _oauth_server(monkeypatch)
    monkeypatch.setattr(server, "_oauth_verifier", lambda *a: None)
    with caplog.at_level(logging.WARNING):
        build(_table())
    assert server._dashboard_signing_in is None
    assert any("dashboard_sign_in is not used" in r.getMessage() and "verification is off" in r.getMessage() for r in caplog.records)


# ---- The command line's sign-in to a remote server (`cpersona dashboard --remote`)


@pytest.mark.asyncio
async def test_the_server_gives_its_link_to_a_caller_with_its_token(db, monkeypatch):
    monkeypatch.setattr(config, "DASHBOARD", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", True)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", PUBLIC)

    async def endpoint(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"mcp"})

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    app = server._build_http_app("server-token", endpoint, lifespan)
    status, _, body, _ = await _call(app, "/api/v1/dashboard/link", method="POST", headers=[("authorization", "Bearer server-token")])
    assert status == 200
    link = json.loads(body)
    assert dashboard_cli._REMOTE_LINK.fullmatch(link["url"]) and link["expires_in_seconds"] == remote.LINK_SECONDS
    code = link["url"].rsplit("#c=", 1)[1]
    assert remote.redeem(code, database.DB_PATH, "server-token") is not None
    assert (await _call(app, "/api/v1/dashboard/link", method="POST"))[0] == 401
    assert (await _call(app, "/api/v1/dashboard/link", headers=[("authorization", "Bearer server-token")]))[0] == 405


def _cli_transport(monkeypatch, handler):
    seen = []

    def wrapped(request):
        seen.append(request)
        return handler(request)

    real = httpx.Client
    monkeypatch.setattr(dashboard_cli.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(wrapped), **kw))
    return seen


def test_the_command_asks_the_server_for_a_link_with_its_token(monkeypatch):
    url = f"{PUBLIC}/dashboard/#c=" + "a" * 32
    seen = _cli_transport(monkeypatch, lambda r: httpx.Response(200, json={"url": url, "expires_in_seconds": 600}))
    assert dashboard_cli._remote_link("https://memory.example.com/mcp", "tok") == url
    [request] = seen
    assert request.method == "POST" and str(request.url) == "https://memory.example.com/api/v1/dashboard/link"
    assert request.headers["authorization"] == "Bearer tok"
    dashboard_cli._remote_link("https://memory.example.com/base/mcp/", "tok")
    assert str(seen[-1].url) == "https://memory.example.com/base/api/v1/dashboard/link"


@pytest.mark.parametrize("remote_url, token", [("http://memory.example.com/mcp", "tok"), ("https:///mcp", "tok"), ("", "tok"), ("https://memory.example.com/mcp", "")])
def test_the_command_sends_its_token_only_to_an_https_server(monkeypatch, remote_url, token):
    seen = _cli_transport(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(RuntimeError):
        dashboard_cli._remote_link(remote_url, token)
    assert seen == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(307, headers={"location": "https://elsewhere.example/api/v1/dashboard/link"}),
        httpx.Response(200, json={"url": "https://memory.example.com/elsewhere#c=" + "a" * 32}),
        httpx.Response(200, json={"url": "http://memory.example.com/dashboard/#c=" + "a" * 32}),
        httpx.Response(200, json={"url": "https://memory.example.com/dashboard/login"}),  # a sign-in page not said to be one
        # A host a terminal would read as a control sequence, not an address.
        httpx.Response(200, json={"url": "https://a\x1b]0;pwned\x07b/dashboard/#c=" + "a" * 32}),
        httpx.Response(200, json={"url": "https://a\"b/dashboard/#c=" + "a" * 32}),
        httpx.Response(409, json={"error": "This connection signs in through an identity provider."}),
    ],
)
def test_the_command_opens_only_a_dashboard_link_it_was_given(monkeypatch, response):
    seen = _cli_transport(monkeypatch, lambda r: response)
    with pytest.raises(RuntimeError):
        dashboard_cli._remote_link("https://memory.example.com/mcp", "tok")
    assert len(seen) == 1  # the redirect was not followed


@pytest.mark.parametrize("body", [{"error": ""}, {"error": {"nested": "x"}}, {}])
def test_a_refusal_without_a_reason_in_words_is_named_by_its_status(monkeypatch, body):
    # The server's reason is shown only when it is text; otherwise the status is.
    _cli_transport(monkeypatch, lambda r: httpx.Response(409, json=body))
    with pytest.raises(RuntimeError, match=r"^HTTP 409$"):
        dashboard_cli._remote_link("https://memory.example.com/mcp", "tok")


@pytest.mark.parametrize("remote_url", ["https://memory.example.com:x/mcp", "wss://memory.example.com/mcp"])
def test_the_command_sends_nothing_to_an_address_that_is_not_https(monkeypatch, remote_url):
    seen = _cli_transport(monkeypatch, lambda r: httpx.Response(200, json={}))
    with pytest.raises(RuntimeError, match="https"):
        dashboard_cli._remote_link(remote_url, "tok")
    assert seen == []


def test_a_server_out_of_reach_is_said_as_such(monkeypatch):
    def down(request):
        raise httpx.ConnectError("refused")

    _cli_transport(monkeypatch, down)
    with pytest.raises(RuntimeError, match="did not answer"):
        dashboard_cli._remote_link("https://memory.example.com/mcp", "tok")


def test_a_server_without_the_dashboard_is_named_by_the_setting_it_lacks(monkeypatch):
    _cli_transport(monkeypatch, lambda r: httpx.Response(404, json={"error": "not found"}))
    with pytest.raises(RuntimeError, match="CPERSONA_DASHBOARD_REMOTE"):
        dashboard_cli._remote_link("https://memory.example.com/mcp", "tok")


def test_the_command_opens_the_sign_in_page_the_server_names(monkeypatch):
    _cli_transport(monkeypatch, lambda r: httpx.Response(200, json={"url": f"{PUBLIC}/dashboard/login", "sign_in": True}))
    assert dashboard_cli._remote_link("https://memory.example.com/mcp", "tok") == f"{PUBLIC}/dashboard/login"


def test_dashboard_remote_reads_the_proxys_settings_and_opens_the_browser(monkeypatch, capsys):
    url = f"{PUBLIC}/dashboard/#c=" + "a" * 32
    _cli_transport(monkeypatch, lambda r: httpx.Response(200, json={"url": url}))
    monkeypatch.setenv("CPERSONA_REMOTE_URL", "https://memory.example.com/mcp")
    monkeypatch.setenv("CPERSONA_AUTH_TOKEN", "tok")
    opened = []
    monkeypatch.setattr(dashboard_cli, "_open", lambda u, no_browser: opened.append((u, no_browser)))
    assert dashboard_cli.main(["--remote", "--no-browser"]) == 0
    assert opened == [(url, True)]
    monkeypatch.setenv("CPERSONA_REMOTE_URL", "http://memory.example.com/mcp")
    assert dashboard_cli.main(["--remote"]) == 2
    assert "https" in capsys.readouterr().err


def test_only_the_named_cookie_is_read_whatever_else_the_browser_sends():
    # Other cookies on the host, whatever their names sort as, are not this one.
    header = f"a=1; {remote.COOKIE}=mine; {remote.COOKIE}x=2; zz=3; {sign_in.LOGIN_COOKIE}=state"
    headers = [(b"cookie", header.encode())]
    assert remote._cookie(headers) == "mine"
    assert remote._cookie(headers, sign_in.LOGIN_COOKIE) == "state"
    # Only the cookie header carries cookies, whatever other headers sort as.
    others = [(b"accept", f"{remote.COOKIE}=evil".encode()), *headers, (b"user-agent", f"{remote.COOKIE}=evil".encode())]
    assert remote._cookie(others) == "mine"
    assert remote._cookie([(b"user-agent", f"{remote.COOKIE}=evil".encode())]) == ""


def test_the_session_file_is_one_of_the_files_whose_permissions_are_checked(db, monkeypatch, tmp_path):

    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "store.db"))
    owned = {p.path for p in checks.owned_paths()}
    assert sign_in.path_for(str(tmp_path / "store.db")) in owned


def test_a_session_file_another_account_could_write_is_not_used(tmp_path):
    path = sign_in.path_for(str(tmp_path / "store.db"))
    open(path, "w").close()
    import os

    os.chmod(path, 0o666)
    sessions = sign_in.Sessions(str(tmp_path / "store.db"))
    with pytest.raises(PermissionError):
        sessions.create(OWNER, "alice", 1.0, "r", 0.0)


def test_a_journal_another_account_could_write_is_not_played_back(tmp_path):
    journal = sign_in.path_for(str(tmp_path / "store.db")) + "-journal"
    with open(journal, "wb"):
        pass
    os.chmod(journal, 0o666)
    with pytest.raises(PermissionError):
        sign_in.Sessions(str(tmp_path / "store.db")).count()

