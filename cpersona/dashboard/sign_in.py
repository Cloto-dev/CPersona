"""Signing in to the remote dashboard on its own page, through the identity provider.

A person who reaches this server through an identity provider (OAuth) has no token
on their machine to ask for a link with, so the page signs them in itself, in the
shape RFC 10017 calls a backend for frontend. The server is a confidential client of
the provider, with a client id and secret of its own (the access table's
``dashboard_sign_in`` section), and runs the authorization code flow with PKCE:

- ``GET /dashboard/login`` sends the browser to the provider with a ``state`` the
  browser also holds in a short-lived cookie, so a sign-in finishes only in the
  browser that started it. The server signs the state and derives the PKCE
  verifier from it with a key it makes at start, so it keeps nothing for a
  sign-in under way: anyone may start one, and none of theirs can push out
  another person's.
- ``GET /dashboard/callback`` trades the code for tokens and verifies the access
  token as every bearer token of this server is verified (issuer, audience,
  signature). The token has to name the sign-in client, whose row in the access
  table says what the person may read. The session is then kept here, and the
  browser is given only an opaque id, in a cookie.
- The tokens never reach the browser. The access token is not kept, only when it
  ends; the refresh token is kept to get the next one. When the access token ends,
  the session asks the provider for another, and a refusal ends the session
  (bug-961): a person the provider no longer lets in loses the dashboard within the
  life of one access token.
- A session also ends ``IDLE_SECONDS`` after it was last used and
  ``ABSOLUTE_SECONDS`` after it began, whatever the provider says, since a
  provider's refresh tokens may never expire. Whatever ends a session (signing
  out, those limits, the row's change, a cap) deletes it here and revokes its
  refresh token at the provider; the file is written with ``secure_delete`` on, so
  a deleted token does not stay in it.

The sessions are kept in a SQLite file beside the store
(``<db>.dashboard-sessions.db``), owner-only. It holds a hash of each session id,
not the id, so reading the file opens no session. The refresh tokens in it belong
to a confidential client: they get nothing from the provider without the client's
secret, which is not in the file.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import stat
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import quote_plus, urlencode, urlsplit

from cpersona import acl
from cpersona._vendored_mcp_common import fileperms
from cpersona.dashboard.scope import Scope

logger = logging.getLogger(__name__)

#: A session ends this long after it was last used.
IDLE_SECONDS = 8 * 3600
#: A session ends this long after it began, however it is used.
ABSOLUTE_SECONDS = 7 * 86400
#: How long a sign-in may take at the provider.
LOGIN_SECONDS = 600
#: Finished sign-ins remembered, so the same ``state`` is not used twice; past it
#: the oldest is forgotten, which only lets that state be tried once more (its code
#: has been used at the provider). No one else's sign-in depends on it.
MAX_SPENT = 256
#: Sessions one person keeps at most; past it their oldest goes first.
MAX_PER_SUBJECT = 20
#: An access token is replaced this long before it ends.
RENEW_MARGIN_SECONDS = 30
#: How long the provider's metadata is used before it is read again.
METADATA_SECONDS = 3600
#: How long metadata that could not be read is not asked for again.
METADATA_RETRY_SECONDS = 30
#: How much of one answer from the provider is read.
MAX_ANSWER_BYTES = 64 * 1024
HTTP_TIMEOUT_SECONDS = 10.0
#: How often the time a session was last used is written, at most.
TOUCH_SECONDS = 60

#: The cookie that holds a sign-in's ``state`` while the browser is at the provider.
LOGIN_COOKIE = "cp_dash_login"
#: What starts the value of a session this module keeps. A session a link opens is
#: signed instead, and starts with its version (``remote._VERSION``).
SESSION_PREFIX = "s1."
_ID_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id_hash TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    subject TEXT NOT NULL,
    started REAL NOT NULL,
    used REAL NOT NULL,
    access_until REAL NOT NULL,
    refresh TEXT NOT NULL
)
"""


class SignInFailed(Exception):
    """A sign-in that did not finish. The message is for the server's log only."""


class ProviderUnavailable(Exception):
    """The provider could not be asked, or did not answer as the protocol says."""


class Refused(Exception):
    """The provider refused a grant (RFC 6749 section 5.2), so the session cannot go on."""


def path_for(db_path: str) -> str | None:
    """Where the sessions of the store at ``db_path`` are kept, or None for an
    in-memory store (they are then kept in memory)."""
    if not db_path or db_path == ":memory:":
        return None
    return f"{db_path}.dashboard-sessions.db"


def _hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()


def _session_id(value: str) -> str | None:
    """The id in a session cookie's value, or None for a value this module did not make."""
    if not value.startswith(SESSION_PREFIX):
        return None
    sid = value[len(SESSION_PREFIX):]
    if not 40 <= len(sid) <= 64 or not set(sid) <= _ID_CHARS:
        return None
    return sid


@dataclass(frozen=True)
class Held:
    """A session as it is kept."""

    id_hash: str
    owner: str
    subject: str
    started: float
    used: float
    access_until: float
    refresh: str = field(repr=False)


class Sessions:
    """The sign-in sessions of one store."""

    def __init__(self, db_path: str):
        self.path = path_for(db_path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        # The refresh tokens of sessions this store removed, for the caller to revoke.
        self._ended: list[str] = []
        self._pruned_at = 0.0

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            if self.path is None:
                conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            else:
                # Owner-only before SQLite opens it, and refused when it is not this
                # user's own private file: a file another account placed or can write
                # would let them add a session of their choosing.
                fileperms.create_private(self.path)
                _require_private(self.path)
                # A journal left beside it is played back when SQLite opens the file,
                # so it is held to the same rule.
                if os.path.lexists(self.path + "-journal"):
                    _require_private(self.path + "-journal")
                conn = sqlite3.connect(self.path, timeout=5, check_same_thread=False, isolation_level=None)
            # A deleted session's refresh token is overwritten, not left in the file.
            conn.execute("PRAGMA secure_delete = ON")
            conn.execute(_SCHEMA)
            self._conn = conn
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def create(self, owner: str, subject: str, access_until: float, refresh: str, now: float) -> str:
        """Keep a new session and return the cookie value that names it."""
        sid = secrets.token_urlsafe(32)
        with self._lock:
            db = self._db()
            self._prune(db, now)
            db.execute(
                "INSERT INTO sessions (id_hash, owner, subject, started, used, access_until, refresh) VALUES (?,?,?,?,?,?,?)",
                (_hash(sid), owner, subject, now, now, access_until, refresh),
            )
            # One person's oldest sessions go first past the cap, never another's.
            past_cap = db.execute(
                "SELECT id_hash, refresh FROM sessions WHERE owner = ? AND subject = ? "
                "ORDER BY started DESC, rowid DESC LIMIT -1 OFFSET ?",
                (owner, subject, MAX_PER_SUBJECT),
            ).fetchall()
            self._drop(db, past_cap)
        return SESSION_PREFIX + sid

    def get(self, value: str, now: float) -> Held | None:
        """The session a cookie value names, or None for one unknown or ended."""
        sid = _session_id(value)
        if sid is None:
            return None
        with self._lock:
            db = self._db()
            # Sessions no one comes back to are ended too, not only the one asked for.
            if now - self._pruned_at >= TOUCH_SECONDS:
                self._prune(db, now)
            row = db.execute(
                "SELECT id_hash, owner, subject, started, used, access_until, refresh FROM sessions WHERE id_hash = ?",
                (_hash(sid),),
            ).fetchone()
            if row is None:
                return None
            held = Held(*row)
            if now >= held.started + ABSOLUTE_SECONDS or now >= held.used + IDLE_SECONDS:
                self._drop(db, [(held.id_hash, held.refresh)])
                return None
        return held

    def touch(self, held: Held, now: float) -> None:
        if now - held.used < TOUCH_SECONDS:
            return
        with self._lock:
            self._db().execute("UPDATE sessions SET used = ? WHERE id_hash = ?", (now, held.id_hash))

    def renewed(self, held: Held, access_until: float, refresh: str) -> None:
        with self._lock:
            self._db().execute(
                "UPDATE sessions SET access_until = ?, refresh = ? WHERE id_hash = ?", (access_until, refresh, held.id_hash)
            )

    def take_ended(self) -> list[str]:
        """The refresh tokens of the sessions this store removed since the last call."""
        with self._lock:
            ended, self._ended = self._ended, []
        return ended

    def end(self, id_hash: str) -> str | None:
        """Delete a session; its refresh token, to revoke, or None when there was none."""
        with self._lock:
            db = self._db()
            row = db.execute("SELECT refresh FROM sessions WHERE id_hash = ?", (id_hash,)).fetchone()
            db.execute("DELETE FROM sessions WHERE id_hash = ?", (id_hash,))
        return row[0] if row else None

    def count(self) -> int:
        with self._lock:
            return self._db().execute("SELECT count(*) FROM sessions").fetchone()[0]

    def _prune(self, db: sqlite3.Connection, now: float) -> None:
        over = db.execute(
            "SELECT id_hash, refresh FROM sessions WHERE started <= ? OR used <= ?",
            (now - ABSOLUTE_SECONDS, now - IDLE_SECONDS),
        ).fetchall()
        self._drop(db, over)
        self._pruned_at = now

    def _drop(self, db: sqlite3.Connection, rows: list[tuple[str, str]]) -> None:
        """Delete these ``(id_hash, refresh)`` sessions, keeping their refresh tokens to revoke."""
        db.executemany("DELETE FROM sessions WHERE id_hash = ?", [(h,) for h, _r in rows])
        self._ended.extend(r for _h, r in rows if r)


def _require_private(path: str) -> None:
    """Raise unless ``path`` is a regular file this user owns that no one else can reach."""
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError(f"{path} is not a regular file")
    if fileperms.mode_bits_are_enforced() and (st.st_uid != os.geteuid() or st.st_mode & 0o077):
        raise PermissionError(f"{path} is not owner-only")


@dataclass(frozen=True)
class Endpoints:
    """What the provider's metadata (RFC 8414) says to talk to."""

    authorize: str
    token: str
    revoke: str
    #: How the client proves itself at the token endpoint: ``client_secret_basic``
    #: or ``client_secret_post``.
    auth_method: str


def _https(url) -> bool:
    if not isinstance(url, str) or not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname)


async def _http_post(url: str, form: dict, headers: dict) -> tuple[int, bytes]:
    """One POST of a form, no redirects, bounded in time and in what is read."""
    import httpx

    async with asyncio.timeout(HTTP_TIMEOUT_SECONDS):
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False) as client:
            async with client.stream(
                "POST", url, data=form, headers={"Accept": "application/json", **headers}
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_ANSWER_BYTES:
                        break
                return response.status_code, bytes(body)


async def _http_get(url: str) -> tuple[int, bytes]:
    from cpersona import oauth

    return await oauth._http_get(url)


@dataclass(frozen=True)
class Tokens:
    access: str = field(repr=False)
    refresh: str = field(repr=False)


class Provider:
    """The identity provider, as the sign-in client talks to it.

    ``get`` and ``post`` are the seams it reaches the network through, so tests
    drive real answers through the code that ships.
    """

    def __init__(self, client: "acl.DashboardSignIn", resource: str, scopes: list[str], get=None, post=None, now=time.monotonic):
        self.client = client
        self.resource = resource
        self.scopes = list(scopes)
        self._get = get or _http_get
        self._post = post or _http_post
        self._now = now
        self._endpoints: Endpoints | None = None
        self._read_at = 0.0
        # When the metadata last could not be read, and why.
        self._failed: tuple[float, str] | None = None
        self._lock = asyncio.Lock()

    async def endpoints(self) -> Endpoints:
        if self._endpoints is not None and self._now() - self._read_at < METADATA_SECONDS:
            return self._endpoints
        async with self._lock:
            if self._endpoints is not None and self._now() - self._read_at < METADATA_SECONDS:
                return self._endpoints
            # Starting a sign-in needs no credential: while the provider cannot be
            # read, a request does not send the server to read it again.
            if self._failed is not None and self._now() - self._failed[0] < METADATA_RETRY_SECONDS:
                raise ProviderUnavailable(self._failed[1])
            try:
                found = await self._read_metadata()
            except ProviderUnavailable as e:
                self._failed = (self._now(), str(e))
                raise
            self._failed = None
            self._endpoints, self._read_at = found, self._now()
            return found

    async def _read_metadata(self) -> Endpoints:
        from cpersona import oauth

        issuer = self.client.issuer
        for url in oauth._metadata_urls(issuer):
            try:
                status, body = await self._get(url)
            except Exception as e:  # noqa: BLE001 - the next spelling may answer
                logger.debug("the provider's metadata at %s could not be read: %s", url, e)
                continue
            if status != 200 or len(body) > MAX_ANSWER_BYTES:
                continue
            try:
                doc = json.loads(body)
            except ValueError:
                continue
            # RFC 8414 section 3.3: metadata that names another issuer is not this one's.
            if not isinstance(doc, dict) or doc.get("issuer") != issuer:
                continue
            authorize, token = doc.get("authorization_endpoint"), doc.get("token_endpoint")
            if not (_https(authorize) and _https(token)):
                continue
            revoke = doc.get("revocation_endpoint")
            methods = doc.get("token_endpoint_auth_methods_supported")
            if methods is None:
                # RFC 8414 section 2: absent means client_secret_basic.
                method = "client_secret_basic"
            elif isinstance(methods, list) and "client_secret_basic" in methods:
                method = "client_secret_basic"
            elif isinstance(methods, list) and "client_secret_post" in methods:
                method = "client_secret_post"
            else:
                raise ProviderUnavailable(f"{issuer} offers no way for a client with a secret to sign its requests")
            return Endpoints(authorize, token, revoke if _https(revoke) else "", method)
        raise ProviderUnavailable(f"the metadata of {issuer} could not be read")

    def _signed(self, endpoints: Endpoints, form: dict) -> tuple[dict, dict]:
        """The form and headers with the client's credentials, as the provider takes them."""
        client_id, secret = self.client.client_id, self.client.secret
        if endpoints.auth_method == "client_secret_post":
            return {**form, "client_id": client_id, "client_secret": secret}, {}
        # RFC 6749 section 2.3.1: each part form-encoded (Appendix B: a space is
        # "+") before it is joined.
        pair = f"{quote_plus(client_id, safe='')}:{quote_plus(secret, safe='')}".encode()
        return form, {"Authorization": "Basic " + base64.b64encode(pair).decode()}

    async def authorize_url(self, state: str, challenge: str, redirect_uri: str) -> str:
        endpoints = await self.endpoints()
        query = {
            "response_type": "code",
            "client_id": self.client.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": self.resource,
        }
        if self.scopes:
            query["scope"] = " ".join(self.scopes)
        sep = "&" if urlsplit(endpoints.authorize).query else "?"
        return endpoints.authorize + sep + urlencode(query)

    async def token(self, grant: dict) -> Tokens:
        """Ask the token endpoint for tokens with ``grant``.

        Raises ``Refused`` when the provider answers with an error the protocol
        defines (the grant is not good any more), ``ProviderUnavailable`` when it
        cannot be asked or answers with anything else.
        """
        endpoints = await self.endpoints()
        form, headers = self._signed(endpoints, {**grant, "resource": self.resource})
        try:
            status, body = await self._post(endpoints.token, form, headers)
        except Exception as e:  # noqa: BLE001 - a network failure is not a refusal
            raise ProviderUnavailable(f"the token endpoint could not be reached: {type(e).__name__}") from e
        try:
            doc = json.loads(body) if len(body) <= MAX_ANSWER_BYTES else None
        except ValueError:
            doc = None
        if status in (400, 401) and isinstance(doc, dict) and isinstance(doc.get("error"), str):
            raise Refused(doc["error"][:64])
        if status != 200 or not isinstance(doc, dict):
            raise ProviderUnavailable(f"the token endpoint answered {status}")
        access, refresh = doc.get("access_token"), doc.get("refresh_token", "")
        if not isinstance(access, str) or not access or not isinstance(refresh, str):
            raise ProviderUnavailable("the token endpoint's answer holds no access token")
        return Tokens(access, refresh)

    async def revoke(self, refresh: str) -> None:
        """Revoke a refresh token (RFC 7009), as far as the provider allows; never raises."""
        try:
            endpoints = await self.endpoints()
            if not endpoints.revoke:
                return
            form, headers = self._signed(endpoints, {"token": refresh, "token_type_hint": "refresh_token"})
            await self._post(endpoints.revoke, form, headers)
        except Exception as e:  # noqa: BLE001 - the session is gone here whatever the provider says
            logger.info("the dashboard could not revoke a signed-out session's refresh token: %s", type(e).__name__)


class SignIn:
    """Sign-in on the remote dashboard's page, and the sessions it opens."""

    def __init__(
        self,
        db_path: str,
        client: "acl.DashboardSignIn",
        verifier,
        resource: str,
        scopes: list[str],
        public_url: str,
        prefix: str,
        provider: Provider | None = None,
    ):
        self.client = client
        self.verifier = verifier
        self.provider = provider or Provider(client, resource, scopes)
        self.redirect_uri = f"{public_url}{prefix}/callback"
        self.home = f"{public_url}{prefix}/"
        self.sessions = Sessions(db_path)
        # Signs each sign-in's state; made at start, so a restart ends sign-ins under way.
        self._key = secrets.token_bytes(32)
        # state -> when it would have ended, for the sign-ins already finished
        self._spent: dict[str, float] = {}
        self._spent_lock = threading.Lock()
        # session id hash -> [its renewal lock, the requests holding or waiting for it]
        self._renewing: dict[str, list] = {}
        # Revocations sent without holding up the request that ended the session.
        self._revoking: set[asyncio.Task] = set()

    @property
    def owner(self) -> str:
        return self.client.owner

    # ---- starting and finishing a sign-in

    def _mac(self, label: bytes, text: str) -> str:
        digest = hmac.new(self._key, label + b"\0" + text.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    def _verifier(self, state: str) -> str:
        # PKCE (RFC 7636 section 4.1): 43 characters, and never sent to the browser.
        return self._mac(b"cpersona-dashboard-pkce", state)

    async def begin(self) -> tuple[str, str]:
        """The provider's address to send the browser to, and the ``state`` it carries.

        The state is ``<nonce>.<until>.<mac>``: the server can tell its own from
        any other, and when it ends, without keeping it.
        """
        signed = f"{secrets.token_urlsafe(32)}.{int(time.time()) + LOGIN_SECONDS}"
        state = f"{signed}.{self._mac(b'cpersona-dashboard-login', signed)}"
        verifier = self._verifier(state)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        url = await self.provider.authorize_url(state, challenge, self.redirect_uri)
        return url, state

    def _spend(self, state: str) -> bool:
        """Whether ``state`` is this server's, not yet ended and not used before; it is
        used from here on."""
        signed, _, mac = state.rpartition(".")
        _nonce, _, until = signed.partition(".")
        if not signed or not hmac.compare_digest(mac.encode(), self._mac(b"cpersona-dashboard-login", signed).encode()):
            return False
        now = time.time()
        if not until.isdigit() or int(until) <= now:
            return False
        with self._spent_lock:
            if state in self._spent:
                return False
            for k in [k for k, ends in self._spent.items() if ends <= now]:
                del self._spent[k]
            while len(self._spent) >= MAX_SPENT:
                del self._spent[next(iter(self._spent))]
            self._spent[state] = float(until)
        return True

    async def finish(self, query: dict, held_state: str) -> str:
        """The value of the session a provider's answer opens.

        Raises ``SignInFailed`` (or ``ProviderUnavailable``) when it opens none.
        """
        state = query.get("state", "")
        # The browser that comes back has to be the one that left: the state in the
        # address and in its cookie are the same.
        if not state or not held_state or not hmac.compare_digest(state.encode(), held_state.encode()):
            raise SignInFailed("the sign-in's state is not this browser's")
        if not self._spend(state):
            raise SignInFailed("the sign-in is not this server's, took too long or was used before")
        if "error" in query:
            raise SignInFailed("the provider did not sign the person in")
        code = query.get("code", "")
        if not code:
            raise SignInFailed("the provider's answer holds no code")
        try:
            tokens = await self.provider.token(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.redirect_uri,
                    "code_verifier": self._verifier(state),
                }
            )
        except Refused as e:
            raise SignInFailed(f"the provider refused the code: {e}") from e
        principal = await self._verified(tokens.access)
        if principal is None or not self._row_allows():
            # No session keeps the refresh token, so no one should hold it.
            self._revoke_later([tokens.refresh])
            if principal is None:
                raise SignInFailed("the provider's access token was not accepted for the dashboard's sign-in client")
            raise SignInFailed("the access table gives the dashboard's sign-in client no row it may open")
        return await self._sessions(
            self.sessions.create, self.owner, principal.subject or "", float(principal.expires_at), tokens.refresh, time.time()
        )

    def _revoke_later(self, refresh_tokens) -> None:
        """Revoke refresh tokens at the provider without holding up the request."""
        for refresh in refresh_tokens:
            if refresh:
                task = asyncio.get_running_loop().create_task(self.provider.revoke(refresh))
                self._revoking.add(task)
                task.add_done_callback(self._revoking.discard)

    async def _sessions(self, method, *args):
        """Call the session store off the event loop, and revoke what it removed."""
        out = await asyncio.to_thread(method, *args)
        self._revoke_later(self.sessions.take_ended())
        return out

    async def _end(self, id_hash: str, *also: str) -> None:
        """End a session the server no longer serves, and revoke its refresh token."""
        refresh = await self._sessions(self.sessions.end, id_hash)
        self._revoke_later([refresh, *also])

    async def _verified(self, access: str):
        """The identity in an access token, when it is one this server accepts and it
        names the sign-in client; else None."""
        principal = await self.verifier.verify_token(access)
        if principal is None or principal.client_id != self.owner or principal.expires_at is None:
            return None
        return principal

    def _row_allows(self) -> bool:
        """Whether the sign-in client's row may open the dashboard now (read on every use)."""
        config = acl.active_config()
        if config is None or config.dashboard_sign_in is None or config.dashboard_sign_in.owner != self.owner:
            return False
        if self.owner not in config.grants_by_client or self.owner in config.per_subject_clients:
            return False
        return not any(c == self.owner for _t, c in config.token_entries)

    # ---- using and ending a session

    async def session(self, value: str) -> tuple[Scope, None] | None:
        """The viewer a session cookie stands for, or None for a session that is over.

        Raises ``ProviderUnavailable`` when the session's access token has ended and
        the provider could not be asked for another: the request is refused, and the
        session is kept for the next one.
        """
        now = time.time()
        held = await self._sessions(self.sessions.get, value, now)
        if held is None:
            return None
        if held.owner != self.owner or not self._row_allows():
            await self._end(held.id_hash)
            return None
        if held.access_until - RENEW_MARGIN_SECONDS <= now:
            held = await self._renew(held, value)
            if held is None:
                return None
        await self._sessions(self.sessions.touch, held, now)
        return Scope(acl.active_config().grants_by_client.get(self.owner, {})), None

    async def _renew(self, held: Held, value: str) -> Held | None:
        # One renewal of a session at a time: a provider that replaces the refresh
        # token on each use would refuse the second of two sent at once, and the
        # session would end for no reason. The lock goes when no request holds or
        # waits for it (all of this runs on the server's one event loop).
        entry = self._renewing.setdefault(held.id_hash, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                # Another request may have renewed it while this one waited.
                again = await self._sessions(self.sessions.get, value, time.time())
                if again is None:
                    return None
                if again.access_until - RENEW_MARGIN_SECONDS > time.time():
                    return again
                if not again.refresh:
                    await self._end(again.id_hash)
                    return None
                try:
                    tokens = await self.provider.token({"grant_type": "refresh_token", "refresh_token": again.refresh})
                except Refused as e:
                    # bug-961: the provider no longer lets this person in.
                    logger.info("a dashboard session ended: the provider refused to renew it (%s)", e)
                    # The provider refused the token already: nothing to revoke.
                    await self._sessions(self.sessions.end, again.id_hash)
                    return None
                principal = await self._verified(tokens.access)
                if principal is None or (principal.subject or "") != again.subject:
                    await self._end(again.id_hash, tokens.refresh)
                    return None
                refresh = tokens.refresh or again.refresh
                await self._sessions(self.sessions.renewed, again, float(principal.expires_at), refresh)
                return Held(
                    again.id_hash, again.owner, again.subject, again.started, again.used, float(principal.expires_at), refresh
                )
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                self._renewing.pop(held.id_hash, None)

    async def end(self, value: str) -> None:
        """Sign a session out: delete it here and revoke its refresh token."""
        sid = _session_id(value)
        if sid is None:
            return
        refresh = await asyncio.to_thread(self.sessions.end, _hash(sid))
        if refresh:
            await self.provider.revoke(refresh)
