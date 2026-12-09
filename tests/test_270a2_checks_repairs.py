"""check_health under a grant on one agent: shared files, the write lock and crash text.

What these tests pin:

* the two timestamp repairs (invalid_timestamp, future_timestamp) rewrite rows of
  the agent they name and nothing else. The coarse index file beside the database
  holds every agent's records, so under a grant on one agent the repairs leave it
  in place, and the vector change log, which names a retimed row, keeps a period
  search through the kept file answering what the live store answers. So does a
  signed-in subject of a per-subject client, whose row grants every agent but
  whose boundary confines it to its own alias. Under a grant on every agent the
  file is still removed (bug-954, bug-955, bug-1006);
* a check that raises carries the exception's text, and an OS error names the
  file it failed on, through repr. An agent-scoped report does not get the
  server's directory that way, in either spelling, nor the folder's name beside
  a file in it, while the whole-database report keeps it (bug-1001).
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pytest

from cpersona import acl, aliases, coarse_index, coarse_search, config, database, server, vector_index

TENANT = "u03-tenant"
NEIGHBOUR = "u03-neighbour"
DIM = 16
_MARCH = ("2026-03-01 00:00:00", "2026-04-01 00:00:00")
# A signed-in subject of a per-subject client, in place of a grant table.
_PER_SUBJECT = "per-subject"
_ISSUER = "https://auth.example.com"
_OAUTH_CLIENT = f"oauth:{_ISSUER}:u03-client"
_SUBJECT = "u03-subject"


@contextlib.asynccontextmanager
async def _database(folder: str = ""):
    """A fresh database in a directory of its own, so the files beside it are ours.

    ``folder`` names a directory inside that one to hold the database instead.
    """
    saved = (database._db, database.DB_PATH, config.DB_PATH)
    directory = tempfile.mkdtemp()
    home = os.path.join(directory, folder)
    os.makedirs(home, exist_ok=True)
    database._db = None
    database.DB_PATH = config.DB_PATH = os.path.join(home, "u03.db")
    coarse_index._cache.clear()
    vector_index._cache.clear()
    try:
        yield await database.get_db()
    finally:
        await database.close_db()
        database._db, database.DB_PATH, config.DB_PATH = saved
        coarse_index._cache.clear()
        vector_index._cache.clear()
        shutil.rmtree(directory, ignore_errors=True)


def _subject_ledger() -> aliases.AliasLedger:
    """The alias ledger beside the database, where the package places it by default."""
    return aliases.AliasLedger(os.path.join(os.path.dirname(config.DB_PATH), "alias_ledger.json"))


@contextlib.contextmanager
def _acting_as(grants):
    """Activate an ACL holding exactly ``grants`` for one client, and act as that client.

    With ``grants`` = _PER_SUBJECT, act instead as a signed-in subject of a
    per-subject client whose row grants read-write on every agent: the boundary
    confines that subject to its own alias, so it holds that one agent only.
    """
    if grants == _PER_SUBJECT:
        acl.activate(
            acl.AclConfig(
                grants_by_client={_OAUTH_CLIENT: {"*": acl.PERM_WRITE}},
                token_entries=(),
                per_subject_clients=frozenset({_OAUTH_CLIENT}),
            )
        )
        acl.activate_ledger(_subject_ledger())
        principal = acl.Principal(client_id=_OAUTH_CLIENT, issuer=_ISSUER, subject=_SUBJECT)
    else:
        acl.activate(acl.AclConfig(grants_by_client={"u03": grants}, token_entries=(("token-u03", "u03"),)))
        principal = acl.Principal("u03")
    token = acl.set_principal(principal)
    try:
        yield
    finally:
        acl.reset_principal(token)
        acl.activate(None)
        acl.activate_ledger(None)


def _tenant(grants) -> tuple[str, str]:
    """The agent the caller's own rows live under, and the agent_id it names in a call."""
    if grants == _PER_SUBJECT:
        alias, _ = _subject_ledger().resolve_or_issue(_ISSUER, _SUBJECT)
        return alias, "@me"
    return TENANT, TENANT


def _vector(seed: int) -> np.ndarray:
    return np.random.default_rng(seed).standard_normal(DIM).astype(np.float32)


async def _insert(db, agent: str, seed: int, timestamp: str) -> int:
    cursor = await db.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp, created_at, embedding)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            agent,
            f"u03 row {seed}",
            json.dumps({"type": "User", "id": f"discord:{agent}"}),
            timestamp,
            "2026-03-01 00:00:%02d" % seed,
            _vector(seed).tobytes(),
        ),
    )
    return cursor.lastrowid


async def _built_with(db, stamp: str, tenant: str = TENANT) -> int:
    """Rows of two agents, one of the tenant's with ``stamp``, all held by a built coarse index."""
    for seed in range(1, 4):
        await _insert(db, tenant, seed, "2026-03-02T00:00:00+00:00")
        await _insert(db, NEIGHBOUR, seed + 10, "2026-03-02T00:00:00+00:00")
    target = await _insert(db, tenant, 6, stamp)
    await db.commit()
    await vector_index.start_logging()
    assert (await coarse_index.build_coarse_index(db, "memories"))["built"]
    index = coarse_index.cached_coarse_index()
    assert index is not None and target in set(index.ids.tolist()), "the file must hold the row to repair"
    return target


async def _period_answers(db, target: int, tenant: str):
    """The live store's answer and the coarse path's, for the tenant's March."""
    kw = dict(agent_id=tenant, period=_MARCH, k=10)
    live = await coarse_search.coarse_candidates(
        db, _vector(6), path=coarse_index.index_path() + ".absent", **kw
    )
    assert live.source == "live" and target in live.ids, live
    through_file = await coarse_search.coarse_candidates(db, _vector(6), **kw)
    return live, through_file


# Grants that admit a repair on the tenant's agent but not a change every agent
# shares, which takes write on '*'. Read on every agent beside write on one is
# such a grant: a sweep is held at the lowest level any row of the grant allows.
# So is a per-subject client's: its row grants write on '*', yet the boundary
# admits its subject to nothing but its own alias.
_NARROW_GRANTS = pytest.mark.parametrize(
    "grants",
    [{TENANT: acl.PERM_WRITE}, {"*": acl.PERM_READ, TENANT: acl.PERM_WRITE}, _PER_SUBJECT],
    ids=["write-on-one-agent", "read-on-every-agent-write-on-one", "per-subject-subject"],
)


async def _repair_as_tenant(db, stamp: str, check: str, grants):
    tenant, named = _tenant(grants)
    target = await _built_with(db, stamp, tenant)
    path = coarse_index.index_path()
    before = Path(path).read_bytes()
    guarded = server.registry._handlers["check_health"]
    with _acting_as(grants):
        result = await guarded({"agent_id": named, "fix": True, "checks": [check]})
    assert result.get("error") != "permission_denied", result
    found = [i for i in result["issues"] if i.get("check") == check]
    assert found and found[0]["repairable"] == 1, result
    # The repair itself ran: the row now carries its created_at, a March stamp.
    stamp_now = (
        await db.execute_fetchall("SELECT datetime(timestamp) FROM memories WHERE id = ?", (target,))
    )[0][0]
    assert stamp_now == "2026-03-01 00:00:06", stamp_now
    return target, path, before, tenant


# --------------------------------------------------------------------------------------
# bug-954 / bug-955 / bug-1006: the timestamp repairs and the shared coarse index
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
@_NARROW_GRANTS
async def test_bug_954_an_invalid_timestamp_repair_on_one_agent_keeps_the_shared_coarse_index(grants):
    async with _database() as db:
        target, path, before, tenant = await _repair_as_tenant(db, "not a time", "invalid_timestamp", grants)
        assert os.path.exists(path), (
            "a repair authorised on one agent removed the coarse index every agent shares"
        )
        assert Path(path).read_bytes() == before
        # What makes keeping it safe: the change log names the retimed row, so the
        # path through the kept file answers what the live store answers.
        live, through_file = await _period_answers(db, target, tenant)
        assert through_file.source == "index", through_file
        assert through_file.rows() == live.rows()


@pytest.mark.asyncio
@_NARROW_GRANTS
async def test_bug_955_a_future_timestamp_repair_on_one_agent_keeps_the_shared_coarse_index(grants):
    async with _database() as db:
        target, path, before, tenant = await _repair_as_tenant(
            db, "2099-01-01T00:00:00+00:00", "future_timestamp", grants
        )
        assert os.path.exists(path), (
            "a repair authorised on one agent removed the coarse index every agent shares"
        )
        assert Path(path).read_bytes() == before
        live, through_file = await _period_answers(db, target, tenant)
        assert through_file.source == "index", through_file
        assert through_file.rows() == live.rows()


@pytest.mark.asyncio
@_NARROW_GRANTS
async def test_bug_1006_the_discard_keeps_the_file_for_a_caller_holding_one_agent(grants):
    async with _database() as db:
        target = await _built_with(db, "2099-01-01T00:00:00+00:00", _tenant(grants)[0])
        with _acting_as(grants):
            dropped = coarse_index.discard_if_holding([target])
        assert os.path.exists(coarse_index.index_path()), (
            "the coarse index every agent shares was removed under a grant on one agent"
        )
        assert dropped is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "grants",
    [{"*": acl.PERM_WRITE}, None],
    ids=["grant-on-every-agent", "no-acl"],
)
async def test_bug_1006_the_discard_still_removes_the_file_for_a_caller_holding_every_agent(grants):
    """The gate is sized to the grant, not a refusal: the second guard stays where it may."""
    async with _database() as db:
        target = await _built_with(db, "2099-01-01T00:00:00+00:00")
        with _acting_as(grants) if grants is not None else contextlib.nullcontext():
            dropped = coarse_index.discard_if_holding([target])
        assert dropped is True
        assert not os.path.exists(coarse_index.index_path())


# --------------------------------------------------------------------------------------
# bug-1001: a crashed check's text in an agent-scoped report
# --------------------------------------------------------------------------------------


def _unopenable_index_file() -> None:
    """Put something the loader cannot open where the index file goes.

    The OS error it raises names the path it was given, through repr.
    """
    os.mkdir(vector_index.index_path("memories"))


async def _crashed_vector_index_check(db, grants: dict, agent_id: str) -> str:
    await _insert(db, TENANT, 1, "2026-03-02T00:00:00+00:00")
    await db.commit()
    guarded = server.registry._handlers["check_health"]
    with _acting_as(grants):
        result = await guarded({"agent_id": agent_id, "checks": ["vector_index"]})
    crashed = [i for i in result["issues"] if i.get("type") == "check_crashed"]
    assert crashed and crashed[0]["check_name"] == "vector_index", result
    return crashed[0]["detail"]


def _assert_no_server_folder(detail: str) -> None:
    folder = os.path.dirname(os.path.abspath(config.DB_PATH))
    # As the path is written, and as repr writes it into an OS error's text,
    # with every backslash doubled (each separator on Windows).
    for spelling in (folder, repr(folder)[1:-1]):
        assert spelling not in detail, f"an agent-scoped report carried the server's directory: {detail}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "folder",
    ["", "u03\\data"],
    ids=["plain-folder", "folder-with-a-backslash"],
)
async def test_bug_1001_an_agent_scoped_crash_names_no_server_path(folder):
    async with _database(folder) as db:
        _unopenable_index_file()
        detail = await _crashed_vector_index_check(db, {TENANT: acl.PERM_READ}, TENANT)
        _assert_no_server_folder(detail)
        # What is left of the path is the file's name and nothing more.
        assert detail.endswith(": " + repr(os.path.basename(vector_index.index_path("memories")))), detail


@pytest.mark.asyncio
async def test_bug_1001_a_crash_on_another_file_of_the_folder_names_no_server_path(monkeypatch):
    """Not only the files named after the database: any file in its folder.

    Nor the folder's own name, which is the account's where the database sits
    in a home directory, as it does in a folder named like one here.
    """
    async with _database("u03-account") as db:
        folder = os.path.dirname(os.path.abspath(config.DB_PATH))
        elsewhere = os.path.join(folder, "alias_ledger.json")

        def unreadable(*_args, **_kwargs):
            raise PermissionError(13, "Permission denied", elsewhere)

        monkeypatch.setattr(vector_index, "cached_index", unreadable)
        detail = await _crashed_vector_index_check(db, {TENANT: acl.PERM_READ}, TENANT)
        _assert_no_server_folder(detail)
        assert "u03-account" not in detail, f"an agent-scoped report named the database's folder: {detail}"
        assert detail.endswith(": " + repr("alias_ledger.json")), detail


@pytest.mark.asyncio
async def test_bug_1001_the_whole_database_report_keeps_the_path():
    """The operator's view is unchanged: the unscoped report takes read on every agent."""
    async with _database() as db:
        _unopenable_index_file()
        detail = await _crashed_vector_index_check(db, {"*": acl.PERM_READ}, "")
        assert vector_index.index_path("memories") in detail, detail
