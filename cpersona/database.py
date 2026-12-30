"""Database connection, schema, and migrations for CPersona."""

import asyncio
import contextlib
import logging
import os
import sqlite3
import stat
import threading
import weakref

import aiosqlite

from cpersona._vendored_mcp_common import fileperms
from cpersona.config import DB_PATH, FTS_ENABLED

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 21

# bug-042/043: all four data tables share a single aiosqlite connection, and
# aiosqlite has no per-coroutine transaction isolation — any coroutine's
# db.commit() flushes the shared connection's pending transaction, including a
# DIFFERENT coroutine's half-written multi-statement work (import/merge). This
# module-level lock serialises the commit/rollback boundary across every write
# handler + the background queue drain, so no coroutine can commit between
# another's first write and its own commit. Acquired at the LEAF committer only
# (a locked handler must never call another locked handler → asyncio.Lock is not
# reentrant); the queue drain holds it inside do_archive_episode / _delete_task,
# never across the dispatch, so there is no nesting. Uncontended in the common
# single-writer case (only import/merge hold it for a whole loop).
_write_lock = asyncio.Lock()


def write_lock() -> asyncio.Lock:
    """The shared write-serialisation lock (bug-042/043).

    2.5.0 C-seam: production code MUST NOT acquire this directly — use
    ``transaction()`` instead, which owns the [lock … commit/rollback] boundary.
    Exported for tests only (the behavioural harnesses hold it to prove
    serialisation, e.g. test_harness_2500 [17])."""
    _follow_running_loop()
    return _write_lock


# Bumped on every committed write (unless the committer declares itself
# scope_stats_neutral, see transaction()) and on every re-point of the connection
# singletons. Read by cpersona.scope_stats to decide whether a cached per-scope
# aggregate is still current. It only sees writes THIS process commits through
# the seam; a writer in another process is bounded by that module's TTL instead.
# A plain int rather than a per-table or per-scope counter: the cache it serves
# is wholesale-invalidated, which is the only scheme that cannot be defeated by a
# write site nobody remembered to annotate.
_write_generation = 0


def write_generation() -> int:
    """The current write generation (see ``_write_generation``)."""
    return _write_generation


# --------------------------------------------------------------------------------------
# 2.5.0 C-seam: the connection context managers every DB access goes through.
#
# The seam exists so the storage backend can evolve without touching call sites:
# a future connection pool swaps the internals of these functions only
# (acquire/release per scope) while every handler keeps its
# `async with connection()/transaction() as db:` shape.
# That is the whole point — no second migration when the backend changes.
#
# 2.5.0b1 (bug-086): reads moved off the writer's connection. WAL snapshot
# isolation only exists *across* connections — on the old shared connection a
# SELECT executed inside another coroutine's open transaction and observed its
# uncommitted rows (dirty read: a dedup probe could match an import row that was
# later rolled back, acknowledging a store as duplicate of a row that ended up
# existing nowhere). The read seam now owns a dedicated read connection.
# --------------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def connection():
    """Read seam: yield the dedicated read connection for SELECT use.

    Reads run on their own connection, so WAL gives them snapshot isolation
    from the serialised writer: a reader never observes another coroutine's
    uncommitted transaction (bug-086 dirty-read class). Writing under
    ``connection()`` is a structural-gate violation — a write belongs in
    ``transaction()`` so its commit/rollback boundary is owned.

    Not ``PRAGMA query_only``: FTS5's integrity-check command is spelled as an
    INSERT (``INSERT INTO fts(fts, rank) VALUES('integrity-check', 1)``), so the
    read-only health checks legitimately execute write-shaped statements here.
    Any implicit transaction such a statement opens (sqlite3 BEGINs before DML)
    is rolled back on scope exit below — without that, the connection would
    keep the read transaction open and pin its WAL snapshot forever, serving
    stale rows to every later read in the process.

    Known limitation (accepted): scopes are per-coroutine but in_transaction is
    per-connection, so one scope's exit can roll back a transaction another
    in-flight read scope opened (the FTS integrity-check). Reads carry no
    writes, every fetch is atomic inside the aiosqlite worker, and the sole
    consequence is a report-only run aggregating across two WAL snapshots —
    verified non-destructive in the 2.5.0b1 regression hunt."""
    db = await _get_read_db()
    try:
        yield db
    finally:
        if db is not _db and db._conn is not None and db._conn.in_transaction:
            with contextlib.suppress(Exception):
                await db.rollback()


@contextlib.asynccontextmanager
async def background_connection():
    """Read seam for long background reads, on a connection of their own.

    aiosqlite gives each connection one worker thread and runs its statements in
    the order they arrive, so every read sharing ``connection()`` waits for the
    statement ahead of it. A calibration's simulate-query recalls and the block
    sweep's pages of whole records are statements of seconds each, issued for
    minutes on end; a search arriving behind them waited for them. Measured on a
    23,867-record store: searches took 24 s during a startup calibration and 19 s
    during the boot sweep, against 0.6 s with neither, and returned the same
    rows. This seam keeps that work off the connection the requests use. Same
    contract as ``connection()``: reads only, and an implicit transaction is
    rolled back on scope exit.

    Background reads share this one connection, so they still queue behind each
    other, which costs no one a wait they would notice."""
    db = await _get_background_read_db()
    try:
        yield db
    finally:
        if db is not _db and db._conn is not None and db._conn.in_transaction:
            with contextlib.suppress(Exception):
                await db.rollback()


@contextlib.asynccontextmanager
async def side_connection():
    """Read seam for a recall arm that runs beside the request's own reads.

    The same reason as ``background_connection``, at the scale of one request:
    aiosqlite runs a connection's statements one after another on its one
    worker thread, so the arms of a recall that share ``connection()`` take the
    sum of their times even when none of them needs another's result. The
    lexical arms read only the query text, so they run here while the vector
    arm embeds the query and scans on the request's connection, and the two
    worker threads overlap: SQLite releases the interpreter lock while a
    statement steps. Same contract as ``connection()``: reads only, and an
    implicit transaction is rolled back on scope exit.

    Every recall's side arms share this one connection, so concurrent recalls
    queue their side arms behind each other, as they queue on the request
    connection today."""
    db = await _get_side_read_db()
    try:
        yield db
    finally:
        if db is not _db and db._conn is not None and db._conn.in_transaction:
            with contextlib.suppress(Exception):
                await db.rollback()


@contextlib.asynccontextmanager
async def beside(db):
    """The connection an arm runs on beside the reads of ``db``.

    The side connection when ``db`` is the request connection that
    ``connection()`` yields, and ``db`` itself for any other: the background
    seam, a pinned snapshot, the writer, or the one connection of an in-memory
    database. On ``db`` itself the arm's statements take their turns with the
    caller's, as they did when the arms ran in line. That is the point for the
    background seam: a calibration's simulate queries are whole records whose
    keyword searches take seconds, and moving them to the side connection would
    queue every request's side arms behind them, the wait the background seam
    exists to remove."""
    if db is _read_db and db is not _db:
        async with side_connection() as side:
            yield side
    else:
        yield db


async def release_read_probe_transaction(db) -> bool:
    """End a transaction a read-seam probe implicitly opened. Owner-side helper.

    FTS5's integrity-check is spelled ``INSERT INTO fts(fts, rank) VALUES(...)``,
    so sqlite3 BEGINs before it and SQLite takes the write lock — on the read
    connection, where the caller wrote nothing. ``connection()`` above ends that
    transaction, but only when its scope exits, which for a health run is the end
    of the whole run: concurrent writers waited out busy_timeout and failed with
    "database is locked" while the run reported healthy (bug-314).

    Lives here because the commit/rollback boundary on the shared connection is
    this module's to own (bug-042/043/068), and a probe that needs its lock back
    early should ask the owner rather than reach past it. Returns whether there
    was a transaction to end, so a caller can tell "released" from "nothing to
    release" without inspecting the connection itself.

    MUST NOT be called from inside ``transaction()``: that scope owns a boundary
    holding real writes, and ending it here would discard them.
    """
    try:
        if db._conn is None or not db._conn.in_transaction:
            return False
        # An in-memory database's read seam is the write connection itself.
        # While a transaction() holds the write lock, the open transaction
        # belongs to that writer, and rolling it back would discard the
        # statements the writer has already run while it goes on to commit the
        # rest and report success. The writer's commit ends the probe's
        # statement along with its own. With the lock free, the open
        # transaction is the probe's own and is released as on any reader.
        if db is _db and _write_lock.locked():
            return False
        await db.rollback()
        return True
    except Exception as exc:  # noqa: BLE001 - reclaiming a lock must not fail the caller
        logger.debug("read probe transaction could not be released: %s", exc)
        return False


@contextlib.asynccontextmanager
async def read_snapshot():
    """Dedicated private read connection pinned to ONE consistent WAL snapshot
    for the whole scope — for long streaming reads (bug-073 export) that must
    see a stable row set across a COUNT header + the streamed body.

    An in-memory database, and one whose file is gone, gets the same guarantee a
    different way; see ``_in_memory_snapshot``.

    Why not connection(): that yields the shared _read_db singleton. A long
    explicit transaction there (a) is rolled back by any other read scope's exit
    (the documented shared-connection limitation) and (b) pins the WAL snapshot
    process-wide, serving stale rows to every other reader and blocking
    checkpointing. A private connection isolates both. isolation_level=None puts
    the driver in autocommit so the explicit BEGIN below is the sole transaction
    boundary; the DEFERRED snapshot is established at the first read (the COUNT)
    and held until rollback. Read-only, so exit always rolls back. The connection
    is closed on exit so its worker thread is joined (bug-124)."""
    if _only_reached_through_the_writer():
        async with _in_memory_snapshot() as snap:
            yield snap
        return
    db = await aiosqlite.connect(DB_PATH, isolation_level=None)
    try:
        await db.execute("PRAGMA busy_timeout=5000")
        await db.execute("BEGIN")
        yield db
    finally:
        with contextlib.suppress(Exception):
            await db.execute("ROLLBACK")
        await db.close()


@contextlib.asynccontextmanager
async def _in_memory_snapshot():
    """``read_snapshot`` for ``DB_PATH == ":memory:"``: a private copy of the live
    database, taken once at scope entry.

    bug-235: a second ``connect(":memory:")`` opens a DIFFERENT, empty database, so
    this branch used to yield the shared write connection itself. bug-356: that
    connection has no snapshot to give. A commit landing mid-scope was visible to
    the rest of it -- measured end to end as an export whose header claimed one
    memory while its body carried two, the inconsistency the import path refuses.
    A BEGIN on the shared connection is not the fix: its commit boundary belongs
    to the write seam, so a reader's BEGIN would either nest inside a writer's
    transaction or let the reader commit the writer's work. Holding the write lock
    for the whole scope is not the fix either: an export streams to disk for as
    long as the corpus takes, and every writer would wait on it.

    So the snapshot is a copy. SQLite's online backup copies the whole database
    into a second in-memory connection in one step (``pages`` <= 0), and the scope
    reads the copy, which nothing else can write. The copy is taken inside
    ``transaction()`` so that no writer is between its first write and its commit:
    the backup reads through the shared connection, which sees its own
    uncommitted rows, and without the lock a writer's half-done work -- work a
    rollback may still undo -- would be copied as if it had been committed. The
    lock is held for the copy only, not for the scope. The transaction writes
    nothing, so it is ``scope_stats_neutral`` and its commit is empty. A write
    that bypassed the seam would make the backup wait on it forever, so the copy
    refuses to wait instead (``_refuse_to_wait``).

    The cost is a second copy of the database for the life of the scope. An
    in-memory deployment already holds the whole database in memory, and it is
    not the shipped default.

    ``check_same_thread=False`` because the backup runs on the source
    connection's worker thread and writes into the copy's ``sqlite3`` object,
    which aiosqlite created on the copy's own thread. Nothing else touches the copy
    until the backup has returned. The copy is closed on exit so its worker thread
    is joined (bug-124)."""
    snap = await aiosqlite.connect(":memory:", check_same_thread=False)
    try:
        if DB_PATH == ":memory:":
            async with transaction(scope_stats_neutral=True) as db:
                await _copy_database(db, snap)
        else:
            # The file is gone. The read connection still has it open, and in WAL mode it
            # reads the last commit whatever the writer is doing.
            await _copy_database(await _get_read_db(), snap)
        yield snap
    finally:
        await snap.close()


class SnapshotUnavailable(RuntimeError):
    """The database could not be copied without waiting on an uncommitted write."""


def _refuse_to_wait(status: int, remaining: int, total: int) -> None:
    """Backup progress callback: abort a step that could not read the source.

    Measured: a backup whose source connection holds an uncommitted WRITE gets
    SQLITE_BUSY on every step, and the driver's loop sleeps and retries it for as
    long as that write stays open. In an in-memory deployment the source is the
    process's only connection, and its worker thread is the one the backup is
    running on, so nothing can ever commit that write and the loop never ends:
    every later read and write queues behind it. An open read transaction, or a
    cursor part-way through its rows, completes normally.

    ``transaction()`` makes that state unreachable through the write seam, which
    commits or rolls back before it lets the next caller in. This is for a write
    that bypassed the seam: the snapshot fails at once, naming the reason, rather
    than stopping the database for good. Raising from the callback is how the
    driver is told to abandon the backup; the source connection is untouched.
    """
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise SnapshotUnavailable(
            "the database has an uncommitted write outside the write seam, so it "
            f"cannot be copied without waiting on it (backup step status {status}, "
            f"{remaining} of {total} pages left)"
        )


async def _copy_database(source: aiosqlite.Connection, target: aiosqlite.Connection) -> None:
    """Copy ``source`` into ``target`` in one backup step, refusing to wait."""
    await source.backup(target, progress=_refuse_to_wait)


@contextlib.asynccontextmanager
async def transaction(scope_stats_neutral: bool = False):
    """Write seam: write_lock + BEGIN IMMEDIATE + [writes] + commit, rollback on any exception.

    The single owner of the commit/rollback boundary on the shared connection
    (bug-042/043 serialisation + the bug-068 class: a failed multi-statement
    write must not leave uncommitted rows for the next committer to flush).
    The lock is acquired at the LEAF committer only — a transaction() body must
    never call another transaction()-holding handler (asyncio.Lock is not
    reentrant), and must never perform network I/O (the bug-072 class: an
    embedding HTTP round-trip under the lock stalls every writer; both enforced
    by test_structural_gates).

    ``scope_stats_neutral`` withholds the write-generation bump for a body whose
    statements provably cannot move the per-scope aggregates cpersona.scope_stats
    caches — i.e. they touch no row count (no INSERT, no DELETE) and no
    ``timestamp`` column. Default False, because "this write changes nothing that
    is cached" is a claim about the statements, and the safe answer for an
    unexamined body is to invalidate. Passing True for a body that does not hold
    the invariant makes the cache serve numbers the database has moved past, with
    no error anywhere."""
    global _write_generation
    db = await get_db()
    _follow_running_loop()
    async with _write_lock:
        try:
            # Take SQLite's write lock before the body runs. _write_lock only
            # serialises this process; on its own, the connection BEGINs at the
            # body's first DML, so a read at the top of a body ran outside any
            # transaction and another process sharing the file could commit
            # between that read and the body's first write. A body that then
            # wrote by id (merge's move, the short-content repair) destroyed
            # the other process's committed edit or lock. BEGIN IMMEDIATE waits
            # out busy_timeout like a first DML would. Not for an in-memory
            # database: it is private to this one connection, so there is no
            # other writer to exclude, and an open write transaction makes the
            # backup behind _in_memory_snapshot refuse to copy it.
            if DB_PATH != ":memory:" and not db.in_transaction:
                await db.execute("BEGIN IMMEDIATE")
            yield db
            await db.commit()
            # After the commit, never on the rollback path: a generation bumped
            # for work that was undone only costs a recomputation, but a commit
            # that does not bump it serves a stale aggregate for the rest of the
            # process's life.
            if not scope_stats_neutral:
                _write_generation += 1
        except BaseException:
            await db.rollback()
            raise


async def hold_write_lock(db) -> None:
    """Inside ``transaction()``: take SQLite's write lock before the next read.

    The shared connection runs in sqlite3's deferred mode, which BEGINs only
    before the first INSERT/UPDATE/DELETE. A body that reads a row and then
    writes on the strength of that read (a compare-and-swap) therefore reads in
    autocommit, and another process can commit between the read and the write;
    the write then starts a fresh transaction on the new state without noticing.
    BEGIN IMMEDIATE makes the read part of the write's transaction and holds the
    lock across both, so the other process waits or is refused instead.

    A no-op when the body has already written: that transaction holds the lock
    already, and SQLite refuses a nested BEGIN. ``transaction()`` still owns the
    commit/rollback that ends it.
    """
    if not db.in_transaction:
        await db.execute("BEGIN IMMEDIATE")


async def init_db() -> None:
    """Boot-time initialisation: open the connection, run schema + migrations.

    The explicit boot entry point (server startup / test fixtures). Runtime code
    never calls get_db() directly — it goes through connection()/transaction()."""
    await get_db()

# v2.4.17: project_id is a second isolation axis layered on top of agent_id,
# giving agent_id × project_id two-tier γ semantics.
#   - write: omitted → stored as '' (= global pool)
#   - read:  project_id='X' matches the union of 'X' and '' (global pool)
# Existing rows get project_id='' via the v9 migration, so the change is
# backward compatible (legacy data behaves as the shared global pool).
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS memories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id   TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    msg_id     TEXT NOT NULL DEFAULT '',
    content    TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT '{}',
    timestamp  TEXT NOT NULL,
    metadata   TEXT NOT NULL DEFAULT '{}',
    embedding  BLOB,
    channel    TEXT NOT NULL DEFAULT '',
    recall_count INTEGER NOT NULL DEFAULT 0,
    last_recalled_at TEXT,
    locked     INTEGER NOT NULL DEFAULT 0,
    -- v18: what produced `embedding`, as declared when it was written -- a backend
    -- fingerprint, else the model name this process sends or was configured with,
    -- else '' (unknown). A declaration, never verified: read it as a label.
    embedding_model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_memories_agent
    ON memories(agent_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_memories_msg_id
    ON memories(agent_id, msg_id);

CREATE TABLE IF NOT EXISTS profiles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id   TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    user_id    TEXT NOT NULL DEFAULT '',
    content    TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(agent_id, user_id)
);

CREATE TABLE IF NOT EXISTS episodes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id   TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    summary    TEXT NOT NULL,
    keywords   TEXT NOT NULL DEFAULT '',
    embedding  BLOB,
    start_time TEXT,
    end_time   TEXT,
    resolved   INTEGER NOT NULL DEFAULT 0,
    channel    TEXT NOT NULL DEFAULT '',
    -- v18: what produced `embedding`, as declared when it was written -- a backend
    -- fingerprint, else the model name this process sends or was configured with,
    -- else '' (unknown). A declaration, never verified: read it as a label.
    embedding_model TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_episodes_agent
    ON episodes(agent_id, created_at DESC);

CREATE TABLE IF NOT EXISTS pending_memory_tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_type  TEXT NOT NULL,
    agent_id   TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    payload    TEXT NOT NULL,
    retries    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

# v2.4.17: the project_id isolation index depends on a column that CREATE
# TABLE IF NOT EXISTS will not add to an existing table. It is kept out of
# SCHEMA_SQL so a v8 DB does not fail on "no such column" at boot, and is
# run after the v9 ALTER TABLE migration instead. CREATE INDEX IF NOT
# EXISTS makes it idempotent for fresh DBs and v9+ boots alike.
ISOLATION_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_memories_isolation
    ON memories(agent_id, project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_isolation
    ON episodes(agent_id, project_id, created_at DESC);
"""

# The contiguous vector index hands a selection of ids back to the scan whenever
# any of them has lost its embedding since the index was built. That question is
# asked on every index-served recall, and without an index SQLite answers it by
# walking the rows in the id range to test each one — 29 ms at 100,000 rows on
# the reference machine, which was 38% of the index-served arm and larger than
# the matmul it exists to protect (benchmarks/measurements/results-contiguous-index.md).
#
# A partial index holds exactly the rows the probe is looking for, which is
# normally none, so the same statement is answered from an empty (or tiny)
# B-tree instead of from the table: 25.4 ms -> 0.003 ms at 50,000 rows.
#
# Kept out of the migration ladder for the same reason as the isolation index
# above, and because it needs no version of its own: an index is neither a
# column, a row, nor a read contract, so a build that knows nothing about it
# opens the database, answers identically, and leaves it in place (measured
# against the shipped build before this was added).
PROBE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_memories_lost_embedding
    ON memories(id) WHERE embedding IS NULL;
CREATE INDEX IF NOT EXISTS idx_episodes_lost_embedding
    ON episodes(id) WHERE embedding IS NULL;
"""

# The confidence path reads MIN/MAX(timestamp) over the isolation scope on every
# recall that returns a row, to place each row inside the corpus's own temporal
# span (bug-107 / bug-207). The isolation index cannot serve it — it carries
# (agent_id, project_id, created_at) and so has neither the channel axis nor the
# column being aggregated, leaving SQLite to read row bodies: 72 ms at 100,000
# rows on the reference machine (benchmarks/measurements/results-recall-path-profile.md).
#
# The column order is the whole design, and it is not the isolation order. A seek
# to one end needs the aggregated column to be what orders the entries, so
# `timestamp` sits directly after the one axis every read constrains, and the two
# axes a read MAY leave open ride along as payload — present, so the filter is
# testable without touching a row, but not between the seek and its target.
#
# Measured at 100,000 rows against the four scope shapes recall actually produces
# (agent only / global pool only / a project's gamma union / that plus a channel),
# comparing this order against (agent, project, channel, timestamp) and two others:
#
#   shape                    isolation idx   a,p,c,ts   a,ts    a,p,ts   THIS
#   agent only                     25.9        12.7     0.002    13.3    0.001
#   project '' (global only)       16.8         9.2     2.761     0.002  0.727
#   project 'X' (gamma union)      21.2        11.6     0.002     0.004  0.002
#   project 'X' + channel          24.5         0.007   0.002     0.004  0.002
#
# The isolation order seeks only when all three axes are narrowed, which is the
# rarest shape: `channel=''` means "every channel" (knob2 v2), so the ordinary
# recall leaves that axis open and an index that puts it before `timestamp` is
# left walking. This order has the best worst case of the four.
#
# Both halves are needed. The index without the split in scope_stats.py is still a
# walk — SQLite's MIN/MAX optimisation wants a single aggregate — and the split
# without the index is worse than what it replaces (15.4 ms against 10.6).
#
# Kept out of the migration ladder for the same reasons as the two above, and
# memories-only because the span is read from memories alone.
SPAN_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_memories_span
    ON memories(agent_id, timestamp, project_id, channel);
"""

# bug-326: the two virtual-table statements, addressable on their own. A health
# repair that finds one index table absent has to recreate exactly that table
# while it is inside the fix run's transaction — executescript(FTS_SQL) would
# commit the repairs made before it. FTS_SQL below is composed from these, so
# the DDL still has one definition.
FTS_TABLE_SQL: dict[str, str] = {
    "episodes_fts": """CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
    summary,
    keywords,
    content=episodes,
    content_rowid=id,
    tokenize='trigram'
);""",
    "memories_fts": """CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content,
    content=memories,
    content_rowid=id,
    tokenize='trigram'
);""",
}

FTS_SQL = f"""
{FTS_TABLE_SQL["episodes_fts"]}

CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
    INSERT INTO episodes_fts(rowid, summary, keywords)
    VALUES (new.id, new.summary, new.keywords);
END;

CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
    INSERT INTO episodes_fts(episodes_fts, rowid, summary, keywords)
    VALUES ('delete', old.id, old.summary, old.keywords);
END;

CREATE TRIGGER IF NOT EXISTS episodes_au AFTER UPDATE OF summary, keywords ON episodes
WHEN old.summary <> new.summary OR old.keywords <> new.keywords BEGIN
    INSERT INTO episodes_fts(episodes_fts, rowid, summary, keywords)
    VALUES ('delete', old.id, old.summary, old.keywords);
    INSERT INTO episodes_fts(rowid, summary, keywords)
    VALUES (new.id, new.summary, new.keywords);
END;

{FTS_TABLE_SQL["memories_fts"]}

CREATE TRIGGER IF NOT EXISTS memories_fts_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS memories_fts_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
END;

CREATE TRIGGER IF NOT EXISTS memories_fts_au AFTER UPDATE OF content ON memories
WHEN old.content <> new.content BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content)
    VALUES ('delete', old.id, old.content);
    INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
END;
"""

# v14 (docs/OVERFLOW_TREE_DESIGN.md §1, §4): the spans a long record is divided
# into so each can be embedded whole. A node stores offsets into its parent's
# text, never text, and lives in its own table so none of the queries that read
# `memories` or `episodes` has to learn to exclude it.
#
# The triggers are what keep a node true to its parent. The package has a dozen
# statements that delete a memory or an episode and two that rewrite a memory's
# text; a trigger covers all of them, and every one written later,
# where a call-site cleanup covers only the sites someone remembered. The package
# declares no foreign keys, so ON DELETE CASCADE would not fire either.
#
# The UPDATE triggers are column-scoped and guarded on a real change for the
# same reason as the FTS triggers (bug-012): an update that rewrites the text
# with itself leaves every node valid. Queueing the rebuild belongs to the
# write path, not here — a trigger cannot reach the embedding server.
#
# Run on every boot, not only on the step to v14: CREATE ... IF NOT EXISTS is a
# no-op once the objects exist, and a version-gated CREATE is the shape that
# left FTS triggers permanently missing on a database stamped past its step
# (bug-118). check_schema_objects watches the four triggers.
RECORD_NODES_SQL = """
CREATE TABLE IF NOT EXISTS record_nodes (
    parent_kind     TEXT    NOT NULL,
    parent_id       INTEGER NOT NULL,
    node_index      INTEGER NOT NULL,
    start_char      INTEGER NOT NULL,
    end_char        INTEGER NOT NULL,
    token_count     INTEGER NOT NULL,
    window          INTEGER NOT NULL,
    embedding       BLOB,
    embedding_model TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (parent_kind, parent_id, node_index)
);

CREATE TRIGGER IF NOT EXISTS record_nodes_memories_ad AFTER DELETE ON memories BEGIN
    DELETE FROM record_nodes WHERE parent_kind = 'mem' AND parent_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS record_nodes_memories_au AFTER UPDATE OF content ON memories
WHEN old.content <> new.content BEGIN
    DELETE FROM record_nodes WHERE parent_kind = 'mem' AND parent_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS record_nodes_episodes_ad AFTER DELETE ON episodes BEGIN
    DELETE FROM record_nodes WHERE parent_kind = 'ep' AND parent_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS record_nodes_episodes_au AFTER UPDATE OF summary ON episodes
WHEN old.summary <> new.summary BEGIN
    DELETE FROM record_nodes WHERE parent_kind = 'ep' AND parent_id = old.id;
END;
"""

# v16: the blocks of docs/BLOCK_REACH_DESIGN.md — clause-sized spans of a
# record's own text, each carrying a sign-quantised vector, so the tail of a
# long record can be reached by search rather than only quoted.
#
# Shaped like record_nodes above, and for the same reasons: offsets rather than
# copied text, a derived set that is rebuilt rather than repaired, and triggers
# rather than call-site cleanup because the package declares no foreign keys.
#
# Two things differ from the node table, and both follow from blocks being
# READ by a retrieval path where nodes are not:
#
# 1. The isolation axes are carried on the row. A coarse pass that ranked the
#    whole corpus and filtered afterwards would spend its top-k on rows the
#    authority then drops, and the loss grows as a bucket shrinks relative to
#    the corpus — at one per cent of it, a post-filter leaves almost nothing.
#    The axes are here so the cut happens after the filter, not before it. This
#    is not a second authority: isolation_where() remains the only one, and the
#    hydrate re-applies it fail-closed (bug-100). The obligation here is
#    one-directional — the rows this table offers must be a superset of the rows
#    the authority admits.
#
# 2. A retag therefore has to reach the blocks, but it must not destroy them: a
#    record that moves to another project keeps its text, so its vectors stay
#    valid. The axis triggers UPDATE the copies instead of deleting the set,
#    which is why they are separate from the content triggers. A text change
#    still deletes, because then the spans themselves are wrong.
#
# `embedding_bits` is a bit string, not a float32 vector: one bit per dimension,
# 128 bytes at 1,024 dimensions against 4,096. The design's section 3 has the
# measurement that settles it.
#
# There is deliberately no token_count or window here, though the node table has
# both. The block divider is offline by design (§2) — it asks no model and
# fetches no token report — so it has no honest value for either, and a column
# that can only be filled by breaking that property is an invitation to break
# it. A block's length in characters is end_char - start_char.
#
# Run on every boot, not only on the step to v16 (bug-118). check_schema_objects
# watches the six triggers and the axis index.
RECORD_BLOCKS_SQL = """
CREATE TABLE IF NOT EXISTS record_blocks (
    parent_kind     TEXT    NOT NULL,
    parent_id       INTEGER NOT NULL,
    block_index     INTEGER NOT NULL,
    agent_id        TEXT    NOT NULL,
    project_id      TEXT    NOT NULL DEFAULT '',
    channel         TEXT    NOT NULL DEFAULT '',
    start_char      INTEGER NOT NULL,
    end_char        INTEGER NOT NULL,
    forced_boundary INTEGER NOT NULL DEFAULT 0,
    embedding_bits  BLOB,
    embedding_model TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (parent_kind, parent_id, block_index)
);

CREATE INDEX IF NOT EXISTS idx_record_blocks_axes
    ON record_blocks(agent_id, project_id, channel);

CREATE TRIGGER IF NOT EXISTS record_blocks_memories_ad AFTER DELETE ON memories BEGIN
    DELETE FROM record_blocks WHERE parent_kind = 'mem' AND parent_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS record_blocks_memories_au AFTER UPDATE OF content ON memories
WHEN old.content <> new.content BEGIN
    DELETE FROM record_blocks WHERE parent_kind = 'mem' AND parent_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS record_blocks_memories_ax AFTER UPDATE OF agent_id, project_id, channel
ON memories
WHEN old.agent_id <> new.agent_id OR old.project_id <> new.project_id OR old.channel <> new.channel
BEGIN
    UPDATE record_blocks
       SET agent_id = new.agent_id, project_id = new.project_id, channel = new.channel
     WHERE parent_kind = 'mem' AND parent_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS record_blocks_episodes_ad AFTER DELETE ON episodes BEGIN
    DELETE FROM record_blocks WHERE parent_kind = 'ep' AND parent_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS record_blocks_episodes_au AFTER UPDATE OF summary ON episodes
WHEN old.summary <> new.summary BEGIN
    DELETE FROM record_blocks WHERE parent_kind = 'ep' AND parent_id = old.id;
END;

CREATE TRIGGER IF NOT EXISTS record_blocks_episodes_ax AFTER UPDATE OF agent_id, project_id, channel
ON episodes
WHEN old.agent_id <> new.agent_id OR old.project_id <> new.project_id OR old.channel <> new.channel
BEGIN
    UPDATE record_blocks
       SET agent_id = new.agent_id, project_id = new.project_id, channel = new.channel
     WHERE parent_kind = 'ep' AND parent_id = old.id;
END;
"""

# v17: the stored vector of each block (docs/BLOCK_REACH_DESIGN.md §4b), which the
# block arm reads to re-rank the rows its Hamming pass ranked highest.
#
# A table of its own rather than a column on record_blocks, because the two are
# read in opposite ways. The Hamming pass reads every row of record_blocks on
# every recall; a 1,024-byte column beside a 128-byte bit string would make that
# scan read about eight times the pages to use none of the extra bytes. This
# table is read only by primary key, for the few hundred rows the pass ranked
# highest, so its size costs disk rather than scan time.
#
# int8, one byte per dimension, with no scale kept. Each vector is scaled so its
# largest component is 127 before rounding, and the scale is dropped because the
# only thing ever computed from the row is a cosine, which the scale cancels out
# of. The vector is written in the same statement as its block and deleted with
# it: the trigger below keys on the block row, so every path that already drops
# a record's blocks — a delete, a rewrite, delete_agent_data — drops these too
# without being told about them.
#
# Run on every boot, like the two tables above (bug-118). check_schema_objects
# watches the trigger.
RECORD_BLOCK_VECTORS_SQL = """
CREATE TABLE IF NOT EXISTS record_block_vectors (
    parent_kind     TEXT    NOT NULL,
    parent_id       INTEGER NOT NULL,
    block_index     INTEGER NOT NULL,
    embedding_i8    BLOB    NOT NULL,
    PRIMARY KEY (parent_kind, parent_id, block_index)
) WITHOUT ROWID;

CREATE TRIGGER IF NOT EXISTS record_block_vectors_ad AFTER DELETE ON record_blocks BEGIN
    DELETE FROM record_block_vectors
     WHERE parent_kind = old.parent_kind AND parent_id = old.parent_id
       AND block_index = old.block_index;
END;
"""

# v19: the change log the block index file is read through
# (docs/BLOCK_CANDIDATES_CONTRACT.md §3.1, cpersona/block_index.py). The file
# holds the block rows as they were at its build; a recall takes the records
# changed since then from SQLite, and every other record from the file. This is
# how it knows which records changed.
#
# Every write to record_blocks is per record (write_blocks replaces a record's
# set, and the triggers above delete or retag one record's rows), so a log of
# (kind, parent) is enough. Triggers rather than calls in the writers, so a write
# from an older build or the sqlite3 shell is logged too.
#
# The numbers come from a clock of our own, not AUTOINCREMENT: sqlite_sequence
# may be edited or cleared, after which AUTOINCREMENT hands out a number a file
# already claims to include, and that change is never seen. `head` is also the
# high-water mark a reader checks a file against; MAX(seq) over a pruned log is
# not one. An UPDATE logs the record a row leaves, and the one it moves to when
# the key changes: the server never moves a row's key, but another writer could.
#
# Nothing is logged unless `logging` is 1, which a build sets and a deployment
# that turns the file off clears. The file is off by default, and a log nobody
# reads would charge every write a row and grow without anything to prune it.
# `generation` is raised each time logging is turned on, so a file built before
# a gap in the log is refused rather than trusted.
#
# Run on every boot (bug-118). check_schema_objects watches the four triggers.
BLOCK_LOG_SQL = """
CREATE TABLE IF NOT EXISTS block_log_clock (
    id             INTEGER PRIMARY KEY CHECK (id = 0),
    logging        INTEGER NOT NULL DEFAULT 0,
    generation     INTEGER NOT NULL DEFAULT 0,
    head           INTEGER NOT NULL DEFAULT 0,
    pruned_through INTEGER NOT NULL DEFAULT 0
);

INSERT OR IGNORE INTO block_log_clock (id) VALUES (0);

CREATE TABLE IF NOT EXISTS record_block_changes (
    seq         INTEGER PRIMARY KEY,
    parent_kind TEXT    NOT NULL,
    parent_id   INTEGER NOT NULL
);

CREATE TRIGGER IF NOT EXISTS record_block_log_ai AFTER INSERT ON record_blocks
WHEN (SELECT logging FROM block_log_clock WHERE id = 0) = 1 BEGIN
    UPDATE block_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_block_changes (seq, parent_kind, parent_id)
    VALUES ((SELECT head FROM block_log_clock WHERE id = 0), new.parent_kind, new.parent_id);
END;

CREATE TRIGGER IF NOT EXISTS record_block_log_ad AFTER DELETE ON record_blocks
WHEN (SELECT logging FROM block_log_clock WHERE id = 0) = 1 BEGIN
    UPDATE block_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_block_changes (seq, parent_kind, parent_id)
    VALUES ((SELECT head FROM block_log_clock WHERE id = 0), old.parent_kind, old.parent_id);
END;

CREATE TRIGGER IF NOT EXISTS record_block_log_au AFTER UPDATE ON record_blocks
WHEN (SELECT logging FROM block_log_clock WHERE id = 0) = 1 BEGIN
    UPDATE block_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_block_changes (seq, parent_kind, parent_id)
    VALUES ((SELECT head FROM block_log_clock WHERE id = 0), old.parent_kind, old.parent_id);
END;

CREATE TRIGGER IF NOT EXISTS record_block_log_ak AFTER UPDATE OF parent_kind, parent_id ON record_blocks
WHEN (SELECT logging FROM block_log_clock WHERE id = 0) = 1
 AND (new.parent_kind IS NOT old.parent_kind OR new.parent_id IS NOT old.parent_id) BEGIN
    UPDATE block_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_block_changes (seq, parent_kind, parent_id)
    VALUES ((SELECT head FROM block_log_clock WHERE id = 0), new.parent_kind, new.parent_id);
END;
"""

# v20: the change log the vector index files are read through
# (docs/CONTIGUOUS_INDEX_DESIGN.md §5, cpersona/vector_index.py). The contiguous
# index of each table and the coarse index of records hold every row's vector and
# axes as they were at the build. The watermark sends the rows written since to
# the live table; this log names the rows at or below it that changed in a way
# the files copy -- a vector replaced or cleared, an axis or a time rewritten, the
# row deleted -- so a read takes those from the live table too (bug-514).
#
# The same clock, the same `logging` switch and the same reasons as BLOCK_LOG_SQL
# above, with one clock for the three files: each file records the generation and
# the head it was built at, and a build prunes only what every file present holds.
# An INSERT is not logged: ids come from AUTOINCREMENT, so a new row is above every
# file's watermark and the live table already answers for it. An UPDATE is logged
# only when a column a file copies changed (`UPDATE OF` keeps the recall counters,
# written on every recall, out of it), and an id change logs both ids.
#
# Run on every boot (bug-118). check_schema_objects watches the six triggers.
VECTOR_LOG_SQL = """
CREATE TABLE IF NOT EXISTS vector_log_clock (
    id             INTEGER PRIMARY KEY CHECK (id = 0),
    logging        INTEGER NOT NULL DEFAULT 0,
    generation     INTEGER NOT NULL DEFAULT 0,
    head           INTEGER NOT NULL DEFAULT 0,
    pruned_through INTEGER NOT NULL DEFAULT 0
);

INSERT OR IGNORE INTO vector_log_clock (id) VALUES (0);

CREATE TABLE IF NOT EXISTS record_vector_changes (
    seq       INTEGER PRIMARY KEY,
    kind      TEXT    NOT NULL,
    record_id INTEGER NOT NULL
);

CREATE TRIGGER IF NOT EXISTS memories_vector_log_au
AFTER UPDATE OF embedding, agent_id, project_id, channel, source, timestamp, created_at ON memories
WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1
 AND (new.embedding IS NOT old.embedding OR new.agent_id IS NOT old.agent_id
      OR new.project_id IS NOT old.project_id OR new.channel IS NOT old.channel
      OR new.source IS NOT old.source OR new.timestamp IS NOT old.timestamp
      OR new.created_at IS NOT old.created_at) BEGIN
    UPDATE vector_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_vector_changes (seq, kind, record_id)
    VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'mem', old.id);
END;

CREATE TRIGGER IF NOT EXISTS memories_vector_log_ak AFTER UPDATE OF id ON memories
WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 AND new.id IS NOT old.id BEGIN
    UPDATE vector_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_vector_changes (seq, kind, record_id)
    VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'mem', old.id);
    UPDATE vector_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_vector_changes (seq, kind, record_id)
    VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'mem', new.id);
END;

CREATE TRIGGER IF NOT EXISTS memories_vector_log_ad AFTER DELETE ON memories
WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 BEGIN
    UPDATE vector_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_vector_changes (seq, kind, record_id)
    VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'mem', old.id);
END;

CREATE TRIGGER IF NOT EXISTS episodes_vector_log_au
AFTER UPDATE OF embedding, agent_id, project_id, channel, created_at ON episodes
WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1
 AND (new.embedding IS NOT old.embedding OR new.agent_id IS NOT old.agent_id
      OR new.project_id IS NOT old.project_id OR new.channel IS NOT old.channel
      OR new.created_at IS NOT old.created_at) BEGIN
    UPDATE vector_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_vector_changes (seq, kind, record_id)
    VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'ep', old.id);
END;

CREATE TRIGGER IF NOT EXISTS episodes_vector_log_ak AFTER UPDATE OF id ON episodes
WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 AND new.id IS NOT old.id BEGIN
    UPDATE vector_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_vector_changes (seq, kind, record_id)
    VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'ep', old.id);
    UPDATE vector_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_vector_changes (seq, kind, record_id)
    VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'ep', new.id);
END;

CREATE TRIGGER IF NOT EXISTS episodes_vector_log_ad AFTER DELETE ON episodes
WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 BEGIN
    UPDATE vector_log_clock SET head = head + 1 WHERE id = 0;
    INSERT INTO record_vector_changes (seq, kind, record_id)
    VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'ep', old.id);
END;
"""

# v15: the declared graph of docs/ASSOCIATIVE_MEMORY_DESIGN.md §1 — entities
# with aliases, the records that mention them, and subject–predicate–object
# relations. Nothing in `memories` or `episodes` changes, and nothing here is
# read on the `recall` path (design invariant 1).
#
# The same trigger discipline as the nodes above (invariant 8: no declaration
# outlives its endpoints). Deleting an entity takes its aliases, mentions and
# relations; deleting a memory or episode takes its mentions and every
# relation that names it as an endpoint or as its anchor. A relation whose
# evidence is gone is gone with it — the alternative, keeping the assertion
# with the anchor cleared, was considered and not taken (design §7).
#
# A text change does NOT touch the graph: a mention is a declaration about the
# record, not a derivation from its wording, so a rewrite leaves it true.
#
# Run on every boot, like RECORD_NODES_SQL (bug-118). check_schema_objects
# watches the three triggers.
#
# Uniqueness of a normalized alias within a scope cannot be a table constraint
# here — entity_aliases carries no scope columns — so the declare handler
# enforces it, and the index only serves the lookup.
ASSOCIATIONS_SQL = """
CREATE TABLE IF NOT EXISTS entities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id    TEXT    NOT NULL,
    project_id  TEXT    NOT NULL DEFAULT '',
    channel     TEXT    NOT NULL DEFAULT '',
    name        TEXT    NOT NULL,
    normalized  TEXT    NOT NULL,
    declared_by TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    UNIQUE (agent_id, project_id, channel, normalized)
);

CREATE TABLE IF NOT EXISTS entity_aliases (
    entity_id   INTEGER NOT NULL,
    alias       TEXT    NOT NULL,
    normalized  TEXT    NOT NULL,
    PRIMARY KEY (entity_id, normalized)
);

CREATE INDEX IF NOT EXISTS idx_entity_aliases_normalized ON entity_aliases(normalized);

CREATE TABLE IF NOT EXISTS entity_mentions (
    entity_id   INTEGER NOT NULL,
    ref         TEXT    NOT NULL,
    declared_by TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    PRIMARY KEY (entity_id, ref)
);

CREATE INDEX IF NOT EXISTS idx_entity_mentions_ref ON entity_mentions(ref);

CREATE TABLE IF NOT EXISTS relations (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id     TEXT    NOT NULL,
    project_id   TEXT    NOT NULL DEFAULT '',
    channel      TEXT    NOT NULL DEFAULT '',
    subject_kind TEXT    NOT NULL,
    subject_id   INTEGER NOT NULL,
    predicate    TEXT    NOT NULL,
    object_kind  TEXT    NOT NULL,
    object_id    INTEGER NOT NULL,
    anchor_ref   TEXT    NOT NULL DEFAULT '',
    declared_by  TEXT    NOT NULL,
    declared_at  TEXT    NOT NULL,
    UNIQUE (agent_id, project_id, channel,
            subject_kind, subject_id, predicate, object_kind, object_id, anchor_ref)
);

CREATE INDEX IF NOT EXISTS idx_relations_subject ON relations(subject_kind, subject_id);
CREATE INDEX IF NOT EXISTS idx_relations_object ON relations(object_kind, object_id);
CREATE INDEX IF NOT EXISTS idx_relations_anchor ON relations(anchor_ref);

CREATE TRIGGER IF NOT EXISTS associations_entities_ad AFTER DELETE ON entities BEGIN
    DELETE FROM entity_aliases WHERE entity_id = old.id;
    DELETE FROM entity_mentions WHERE entity_id = old.id;
    DELETE FROM relations WHERE (subject_kind = 'entity' AND subject_id = old.id)
                            OR (object_kind = 'entity' AND object_id = old.id);
END;

CREATE TRIGGER IF NOT EXISTS associations_memories_ad AFTER DELETE ON memories BEGIN
    DELETE FROM entity_mentions WHERE ref = 'mem:' || old.id;
    DELETE FROM relations WHERE (subject_kind = 'mem' AND subject_id = old.id)
                            OR (object_kind = 'mem' AND object_id = old.id)
                            OR anchor_ref = 'mem:' || old.id;
END;

CREATE TRIGGER IF NOT EXISTS associations_episodes_ad AFTER DELETE ON episodes BEGIN
    DELETE FROM entity_mentions WHERE ref = 'ep:' || old.id;
    DELETE FROM relations WHERE (subject_kind = 'ep' AND subject_id = old.id)
                            OR (object_kind = 'ep' AND object_id = old.id)
                            OR anchor_ref = 'ep:' || old.id;
END;
"""

# v21: declared folders (cpersona/folders.py). An agent files a record into a
# folder it declared under a project; a folder has at most one parent, a record at
# most one folder (the primary key of folder_members). Nothing in `memories` or
# `episodes` changes, so a locked record can be filed, and nothing here is read on
# the recall path: filing a record changes no search result.
#
# The same trigger discipline as the associations above: deleting a memory or an
# episode takes its membership, and deleting a folder takes the memberships that
# point at it (the organize handler deletes empty folders only, so this guards the
# bulk paths such as delete_agent_data).
#
# Run on every boot, like ASSOCIATIONS_SQL (bug-118), whether or not the tools are
# enabled: the tables are empty until something is filed. check_schema_objects
# watches the three triggers.
FOLDERS_SQL = """
CREATE TABLE IF NOT EXISTS folders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id    TEXT    NOT NULL,
    project_id  TEXT    NOT NULL DEFAULT '',
    parent_id   INTEGER NOT NULL DEFAULT 0,
    name        TEXT    NOT NULL,
    normalized  TEXT    NOT NULL,
    declared_by TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    UNIQUE (agent_id, project_id, parent_id, normalized)
);

CREATE TABLE IF NOT EXISTS folder_members (
    ref         TEXT    PRIMARY KEY,
    folder_id   INTEGER NOT NULL,
    declared_by TEXT    NOT NULL,
    declared_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_folder_members_folder ON folder_members(folder_id);

CREATE TRIGGER IF NOT EXISTS folders_memories_ad AFTER DELETE ON memories BEGIN
    DELETE FROM folder_members WHERE ref = 'mem:' || old.id;
END;

CREATE TRIGGER IF NOT EXISTS folders_episodes_ad AFTER DELETE ON episodes BEGIN
    DELETE FROM folder_members WHERE ref = 'ep:' || old.id;
END;

CREATE TRIGGER IF NOT EXISTS folders_folders_ad AFTER DELETE ON folders BEGIN
    DELETE FROM folder_members WHERE folder_id = old.id;
END;
"""

_db: aiosqlite.Connection | None = None
_read_db: aiosqlite.Connection | None = None
# bug-105: maintenance CLIs (checkup without --fix) set this before first DB
# touch so a report-only run performs no boot-time writes — the old behaviour
# silently migrated a version-stale DB from a monitoring cron and failed
# outright on a read-only file/filesystem. A stale schema then surfaces through
# check_schema_version instead of being repaired as a side effect.
SKIP_BOOT_MIGRATIONS = False
# The write connection _read_db was opened alongside. When the write connection
# is swapped out underneath us (a fresh boot in the test harnesses, close_db +
# re-init), the read connection would otherwise keep serving the OLD database
# file — so _get_read_db() re-keys itself on the current write connection.
_read_db_owner: aiosqlite.Connection | None = None
# The connection background_connection() yields, and the write connection it was
# opened alongside (the same re-keying as _read_db_owner).
_bg_read_db: aiosqlite.Connection | None = None
_bg_read_db_owner: aiosqlite.Connection | None = None
# The connection side_connection() yields, re-keyed the same way.
_side_read_db: aiosqlite.Connection | None = None
_side_read_db_owner: aiosqlite.Connection | None = None
# Serialises first-touch initialisation: without it two coroutines racing into
# get_db() would both run the (idempotent but committing) migration ladder
# concurrently — the exact contender-commit interleaving the write seam exists
# to prevent (bug-087).
_init_lock = asyncio.Lock()
# The read seam holds its own lock (bug-108): _get_read_db calls get_db() while
# locked, and get_db() acquires _init_lock when _db is unset — a shared lock
# self-deadlocked whenever a close_db raced first-touch (asyncio.Lock is not
# reentrant). Ordering is always _read_lock → _init_lock, never the reverse.
_read_lock = asyncio.Lock()

# The loop the three locks above were made for. An asyncio.Lock binds to the
# loop of the first acquire that has to wait and raises "is bound to a different
# event loop" on every other loop, so a process that runs this module on one
# loop after another (a script calling asyncio.run() more than once, a host that
# closes the store and opens it again, a test suite) broke on the second loop's
# first contended acquire. _follow_running_loop() makes new locks when the loop
# changes. A weak reference, so a closed loop is not kept alive by it.
_lock_loop: "weakref.ref[asyncio.AbstractEventLoop] | None" = None


def _follow_running_loop() -> None:
    """Make fresh locks when the running loop is not the one they were made for.

    Called before every acquire of the module's locks. Two loops using the store
    at the same time are not supported: a lock still held when the loop changes,
    while the loop that took it is open, is an error rather than a fresh lock
    that would let both in.

    A loop that closed while it held the write lock left a transaction() body
    that never reached its commit or rollback, so the shared write connection
    may still carry its statements; a fresh lock would let the next writer
    commit them with its own. That is an error too, until close_db() closes the
    connection (which discards them) and makes new locks. The init and read
    locks guard opening a connection, which publishes nothing until it is done,
    so a closed loop's hold on them is simply replaced.
    """
    global _lock_loop, _write_lock, _init_lock, _read_lock
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    previous = _lock_loop() if _lock_loop is not None else None
    if previous is loop:
        return
    held = [name for name, lock in (("write", _write_lock), ("init", _init_lock), ("read", _read_lock))
            if lock.locked()]
    if held and previous is not None and not previous.is_closed():
        raise RuntimeError(
            f"cpersona's database {', '.join(held)} lock is held by another event loop that is still "
            "open: the store cannot be used from two event loops at the same time"
        )
    if _write_lock.locked() and _lock_loop is not None:
        raise RuntimeError(
            "an event loop closed while it held cpersona's database write lock, so the write "
            "connection may still carry that loop's unfinished statements: call close_db() before "
            "using the store again"
        )
    _write_lock, _init_lock, _read_lock = asyncio.Lock(), asyncio.Lock(), asyncio.Lock()
    _lock_loop = weakref.ref(loop)


def _serving(conn: aiosqlite.Connection) -> bool:
    """Whether ``conn`` still has the worker thread that answers its calls (bug-923).

    aiosqlite answers each call on the loop that made it. When that loop has closed
    before the answer arrives, the worker raises while answering and its thread ends,
    yet the connection still reads as open: every later call is queued to no one and
    waits forever. A cached reader in that state is replaced, never awaited.
    """
    # aiosqlite 0.22 keeps the worker in ``_thread``; before it, the connection
    # was itself the Thread. Reading only ``_thread`` found nothing on those
    # versions and called every connection serving.
    thread = getattr(conn, "_thread", None)
    if thread is None and isinstance(conn, threading.Thread):
        thread = conn
    return thread is None or thread.is_alive()


def _only_reached_through_the_writer() -> bool:
    """Whether a connection opened now would not be to this database: it is in memory,
    or its file was moved or deleted since the write connection opened it. SQLite would
    then make an empty file under the name, and throw away the -wal left beside it with
    the commits that are in it alone."""
    return DB_PATH == ":memory:" or not (DB_PATH.startswith("file:") or os.path.exists(DB_PATH))


async def _get_read_db() -> aiosqlite.Connection:
    """Get or create the dedicated read-only connection (bug-086).

    Opened only after get_db() has completed schema + migrations, so the read
    connection never observes a half-initialised database, and re-keyed on the
    current write connection so a rebooted DB (close_db + re-init, or the test
    harnesses' boot simulations) never leaves reads pointed at the old file."""
    global _read_db, _read_db_owner
    write_db = await get_db()
    if _read_db is not None and _read_db_owner is write_db and _serving(_read_db):
        return _read_db
    _follow_running_loop()
    async with _read_lock:
        write_db = await get_db()
        if _read_db is not None and _read_db_owner is write_db and _serving(_read_db):
            return _read_db
        stale, _read_db, _read_db_owner = _read_db, None, None
        if stale is not None and stale is not write_db and _serving(stale):
            with contextlib.suppress(Exception):
                await stale.close()
        if _only_reached_through_the_writer():
            # A second connection to it would open a different, empty DB;
            # fall back to shared-connection semantics. Kept only for in-memory use:
            # a file that is gone can be put back, and its reads get this again.
            if DB_PATH == ":memory:":
                _read_db, _read_db_owner = write_db, write_db
            return write_db
        _read_db, _read_db_owner = await _open_reader(), write_db
    return _read_db


async def _get_background_read_db() -> aiosqlite.Connection:
    """Get or create the background read connection (see ``background_connection``).

    The same lifecycle as ``_get_read_db``: opened after get_db() has migrated,
    re-keyed on the current write connection, and the write connection itself
    for an in-memory database."""
    global _bg_read_db, _bg_read_db_owner
    write_db = await get_db()
    if _bg_read_db is not None and _bg_read_db_owner is write_db and _serving(_bg_read_db):
        return _bg_read_db
    _follow_running_loop()
    async with _read_lock:
        write_db = await get_db()
        if _bg_read_db is not None and _bg_read_db_owner is write_db and _serving(_bg_read_db):
            return _bg_read_db
        stale, _bg_read_db, _bg_read_db_owner = _bg_read_db, None, None
        if stale is not None and stale is not write_db and _serving(stale):
            with contextlib.suppress(Exception):
                await stale.close()
        if _only_reached_through_the_writer():
            if DB_PATH == ":memory:":
                _bg_read_db, _bg_read_db_owner = write_db, write_db
            return write_db
        _bg_read_db, _bg_read_db_owner = await _open_reader(), write_db
    return _bg_read_db


async def _get_side_read_db() -> aiosqlite.Connection:
    """Get or create the side read connection (see ``side_connection``).

    The same lifecycle as ``_get_read_db``: opened after get_db() has migrated,
    re-keyed on the current write connection, and the write connection itself
    for an in-memory database, where the side arms then run on the one
    connection there is, in turn, as they did before this seam existed."""
    global _side_read_db, _side_read_db_owner
    write_db = await get_db()
    if _side_read_db is not None and _side_read_db_owner is write_db and _serving(_side_read_db):
        return _side_read_db
    _follow_running_loop()
    async with _read_lock:
        write_db = await get_db()
        if _side_read_db is not None and _side_read_db_owner is write_db and _serving(_side_read_db):
            return _side_read_db
        stale, _side_read_db, _side_read_db_owner = _side_read_db, None, None
        if stale is not None and stale is not write_db and _serving(stale):
            with contextlib.suppress(Exception):
                await stale.close()
        if _only_reached_through_the_writer():
            if DB_PATH == ":memory:":
                _side_read_db, _side_read_db_owner = write_db, write_db
            return write_db
        _side_read_db, _side_read_db_owner = await _open_reader(), write_db
    return _side_read_db


async def _open_reader() -> aiosqlite.Connection:
    rdb = await aiosqlite.connect(DB_PATH)
    try:
        await rdb.execute("PRAGMA busy_timeout=5000")
    except BaseException:
        await rdb.close()
        raise
    return rdb


async def _ensure_dedup_indexes(db) -> None:
    """Create the two dedup UNIQUE indexes, best effort (bug-010, retried per bug-349).

    Each is attempted on its own: they guard different axes, and a locked pair colliding
    on content must not stop the message-id index from being created. A failure is
    non-fatal -- ``do_store``, import and merge all probe with a SELECT before they
    insert, so the index is the second line of defence rather than the only one -- and it
    is retried on the next boot, so clearing the collision is enough to get the index.
    """
    for index_sql in (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_dedup_content "
        "ON memories(agent_id, project_id, channel, content)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_dedup_msg_id "
        "ON memories(agent_id, project_id, msg_id) WHERE msg_id != ''",
    ):
        try:
            await db.execute(index_sql)
        except Exception as e:
            logger.warning(
                "dedup unique index creation failed (non-fatal, the SELECT probes on the "
                "store/import/merge paths still deduplicate; retried on the next boot): %s",
                e,
            )


async def _ensure_column(db: aiosqlite.Connection, table: str, column: str, coldef: str) -> None:
    """Idempotently add a column via an existence check (not a swallowed error).

    The previous migrations wrapped each ALTER in a bare ``except Exception: pass``
    to tolerate the "duplicate column" case on re-run, but that also swallowed
    genuine failures (database is locked / disk I/O), leaving the column missing
    while the migration was still stamped complete (bug-004). Checking
    PRAGMA table_info first means the normal "already applied" path never raises,
    so any exception that does propagate is a real failure the caller must act on.
    """
    cols = await db.execute_fetchall(f"PRAGMA table_info({table})")
    if column not in {c[1] for c in cols}:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coldef}")


async def _set_fts_backfill_pending(db: aiosqlite.Connection, pending: bool) -> None:
    """Persist the FTS-backfill-pending flag in PRAGMA user_version bit 0 (bug-060).

    Durable across boots and independent of table presence: set when the FTS
    tables are (re)created or a rebuild fails, cleared only after a rebuild
    succeeds, so a failed backfill is retried on the next boot instead of being
    lost forever once the tables exist. PRAGMA cannot bind params, so the value
    is int-cast and interpolated (never caller-controlled)."""
    row = await db.execute_fetchall("PRAGMA user_version")
    uv = row[0][0] if row else 0
    uv = (uv | 1) if pending else (uv & ~1)
    await db.execute(f"PRAGMA user_version = {int(uv)}")


async def get_db() -> aiosqlite.Connection:
    """Get or create the write connection (schema + migrations complete).

    The global is published only after initialisation succeeds (bug-087): the
    old code assigned ``_db`` right after connect, so a failed migration left
    every later caller on the memoised fast path with a half-initialised
    connection. A failed boot now leaves ``_db`` unset and the connection
    closed; a retried call re-runs the idempotent ladder."""
    global _db, _write_generation
    if _db is not None:
        if not _serving(_db):
            # The readers are replaced when this happens (bug-923); the writer is
            # not. Opening a second write connection beside the dead one would
            # leave whatever transaction the dead one had open, and SQLite's write
            # lock with it, held by a connection nothing can close any more
            # (sqlite3 refuses close() from another thread), and an in-memory
            # store would come back empty. Every call waited forever instead.
            raise RuntimeError(
                "cpersona's database write connection stopped answering: its worker thread "
                "ended, which happens when an event loop closes while one of its calls is in "
                "flight. Restart the process."
            )
        return _db
    _follow_running_loop()
    async with _init_lock:
        if _db is not None:
            return _db
        # bug-112: a report-only boot (SKIP_BOOT_MIGRATIONS) must not create
        # anything — connecting to a missing path would leave a 0-byte,
        # schema-less DB behind a mistyped monitoring-cron path.
        if SKIP_BOOT_MIGRATIONS and DB_PATH != ":memory:" and not os.path.exists(DB_PATH):
            raise FileNotFoundError(
                f"database not found: {DB_PATH} (report-only mode does not create databases)"
            )
        _refuse_to_lose_a_wal(DB_PATH)
        db_dir = os.path.dirname(DB_PATH)
        if db_dir:
            fileperms.makedirs_private(db_dir)
        # bug-289: SQLite creates the database at 0o666 & ~umask -- 0o644 under the
        # default umask -- and copies that mode onto the -wal and -shm sidecars
        # it derives from it, so the whole corpus ends up readable by every
        # local account. Handing it a file that is already 0600 settles all
        # three, and doing it here rather than chmod-ing afterwards leaves no
        # window in which the corpus exists world-readable. An existing
        # database keeps the mode its operator gave it.
        if DB_PATH != ":memory:":
            fileperms.create_private(DB_PATH)
        # A zero-length file is a database nothing has initialised: the one
        # created just above, or one some other code touched into place.
        created = DB_PATH != ":memory:" and os.path.getsize(DB_PATH) == 0
        db = await aiosqlite.connect(DB_PATH)
        try:
            await _init_schema(db)
        except BaseException:
            with contextlib.suppress(Exception):
                await db.close()
            raise
        _db = db
        if created:
            from cpersona import tool_surface

            tool_surface.store_was_created()
        _warn_if_corpus_is_readable(DB_PATH)
        # A newly opened connection may be a DIFFERENT database (the test
        # harnesses re-point DB_PATH, and a bare `database._db = None` re-point
        # never reaches close_db) — anything cached against the old one has to
        # miss.
        _write_generation += 1
    return _db


def _size(path: str) -> int:
    """The size of the file at ``path``; 0 where there is none."""
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _refuse_to_lose_a_wal(path: str) -> None:
    """Raise where a new database at ``path`` would destroy what is left of another.

    bug-1097: SQLite throws away a -wal it finds beside an empty database, with the
    commits in it that were not yet written into the file it belongs to. The -wal is
    looked at first: a process that is making the store now has written the file's
    first page before its -wal, so its store is never refused. A -journal is not
    looked at, as that process has one while the file is still empty.
    """
    if path == ":memory:":
        return
    left = os.path.realpath(path) + "-wal"
    if _size(left) and not _size(path):
        raise RuntimeError(
            f"{left} is there, but {path} is {'an empty file' if os.path.exists(path) else 'not there'}. It is left "
            "from a store that was moved or deleted, and can hold memories that are nowhere else. A new store here "
            "would destroy it, so none was made. Put the store's file back beside it, or move the -wal file away to "
            "start with an empty store."
        )


def _warn_if_corpus_is_readable(path: str) -> None:
    """Say so, once per boot, when the database is not private (bug-289).

    Pre-creation only protects a database this version created. An install that
    upgrades keeps the 0644 file it already has, and the fix deliberately does
    not chmod it -- an existing file's mode is the operator's. That leaves a
    state nothing would otherwise report, so it is reported: this is the same
    thing ``acl.py`` already does for the ACL file, applied to the surface that
    holds strictly more (every memory, and via the -wal the ones not yet
    checkpointed).

    A warning rather than a repair, and never a refusal to start: an operator
    who widened the mode on purpose -- a backup reader in the same group, say --
    must not have that decision reverted by a version bump, and must certainly
    not lose the service over it.
    """
    if path == ":memory:" or not fileperms.mode_bits_are_enforced():
        # Where the bits are not the access control, they are not a finding
        # either: the mode os.stat reports on such a platform is synthesised
        # from the file attributes, so this would warn on every boot and advise
        # a chmod that changes nothing. See fileperms.mode_bits_are_enforced.
        return
    with contextlib.suppress(OSError):
        mode = os.stat(path).st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            logger.warning(
                "Database %s is group/world-accessible (mode %o); it holds every "
                "stored memory, and its -wal sidecar holds the most recent ones. "
                "New files are created private, but this one predates that and is "
                "not modified automatically: chmod 600 %s* (and 700 its directory) "
                "if other accounts exist on this host.",
                path,
                stat.S_IMODE(mode),
                path,
            )

async def _init_schema(db: aiosqlite.Connection) -> None:
    """Run pragmas, schema, and the migration ladder on a fresh connection."""
    if SKIP_BOOT_MIGRATIONS:
        # bug-105: session pragma only (per-connection, no file write); schema,
        # FTS bootstrap and the migration ladder are all write paths.
        with contextlib.suppress(Exception):
            await db.execute("PRAGMA busy_timeout=5000")
        return
    await db.execute("PRAGMA journal_mode=WAL")
    await db.execute("PRAGMA synchronous=NORMAL")
    # bug-060: a concurrent writer / concurrent boot yields an immediate SQLITE_BUSY
    # under WAL without a busy handler, which would fail the FTS rebuild (and any
    # write) on its first attempt. A short busy_timeout lets SQLite retry-wait
    # instead of erroring out on transient contention.
    await db.execute("PRAGMA busy_timeout=5000")

    await db.executescript(SCHEMA_SQL)
    await db.executescript(RECORD_NODES_SQL)
    await db.executescript(RECORD_BLOCKS_SQL)
    await db.executescript(RECORD_BLOCK_VECTORS_SQL)
    await db.executescript(BLOCK_LOG_SQL)
    await db.executescript(VECTOR_LOG_SQL)
    await db.executescript(ASSOCIATIONS_SQL)
    await db.executescript(FOLDERS_SQL)

    # bug-026: detect whether the FTS index is being created for the first time on
    # THIS boot (a DB originally created with CPERSONA_FTS_ENABLED=false, now
    # re-enabled). Such a DB was stamped at the current schema with every
    # `current < N and FTS_ENABLED` backfill step skipped, so once the tables are
    # (re)created here they would stay empty for all pre-existing rows and the
    # keyword retriever would silently return zero hits for historical data. The
    # sentinel must be sampled BEFORE executescript(FTS_SQL) creates the tables.
    # External-content FTS5 makes COUNT(*) mirror the content table even when the
    # index is empty, so table-absence is the only reliable "needs backfill" probe.
    fts_created_this_boot = False
    fts_backfill_pending = False
    if FTS_ENABLED:
        existing_fts = await db.execute_fetchall(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='memories_fts'"
        )
        fts_created_this_boot = not existing_fts
        # bug-060: durable retry flag — a prior boot's rebuild may have failed
        # (transient BUSY/I/O) and set this even though the tables now exist.
        uv_row = await db.execute_fetchall("PRAGMA user_version")
        fts_backfill_pending = bool((uv_row[0][0] if uv_row else 0) & 1)
        # bug-118: version-gated FTS migrations (v11 rebuild, v13 trigger narrowing)
        # are permanently skipped when the schema version advances while
        # FTS_ENABLED=false — the stamp records them as done, so re-enabling FTS
        # later leaves the OLD trigger bodies in place (FTS_SQL's CREATE TRIGGER
        # IF NOT EXISTS keeps an existing trigger, whatever its body) and never
        # runs the v11 contamination rebuild. Probe the trigger DDL itself instead
        # of the version stamp: the current memories_fts_au is column-scoped
        # ("AFTER UPDATE OF content"); an absent or unscoped body means a skipped
        # FTS-gated migration. Drop the update triggers so FTS_SQL below recreates
        # the current bodies, and arm the durable backfill bit so the rebuild
        # clears any stale trigrams. Any future migration that changes FTS_SQL
        # must keep this probe pointed at the newest trigger shape.
        fts_triggers_stale = False
        if not fts_created_this_boot:
            au_row = await db.execute_fetchall(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='memories_fts_au'"
            )
            au_sql = (au_row[0][0] or "") if au_row else ""
            if "AFTER UPDATE OF content" not in au_sql:
                fts_triggers_stale = True
                await db.execute("DROP TRIGGER IF EXISTS memories_fts_au")
                await db.execute("DROP TRIGGER IF EXISTS episodes_au")
        # bug-067: ARM the durable pending bit BEFORE creating the (empty) FTS tables and
        # commit it now, whenever a backfill will be needed. executescript(FTS_SQL) does an
        # implicit COMMIT that durably persists the empty tables; if the process is then
        # killed (OOM/redeploy) before the rebuild+commit at the end of get_db(), the old
        # code — which armed the bit only reactively, inside the rebuild's `except` — lost
        # the flag, so the next boot saw tables-present + bit-clear and never re-indexed the
        # historical rows (permanent silent FTS desync). Arming first makes the retry
        # crash-durable: a killed boot leaves bit=1, so the next boot rebuilds regardless.
        if fts_created_this_boot or fts_backfill_pending or fts_triggers_stale:
            await _set_fts_backfill_pending(db, True)
            await db.commit()
        try:
            await db.executescript(FTS_SQL)
        except sqlite3.OperationalError as exc:
            # bug-837: an SQLite before 3.34 has no trigram tokenizer; say what to do.
            if "trigram" not in str(exc):
                raise
            raise sqlite3.OperationalError(
                f"{exc}. The full-text index needs SQLite 3.34 or later (FTS5 trigram "
                f"tokenizer); this Python links SQLite {sqlite3.sqlite_version}. Use a Python "
                "built with a newer SQLite, or set CPERSONA_FTS_ENABLED=false to start "
                "without the full-text index."
            ) from exc

    row = await db.execute_fetchall("SELECT version FROM schema_version ORDER BY version DESC LIMIT 1")
    current = row[0][0] if row else 0
    # bug-138: preserve downgrade behavior, but make the compatibility risk loud.
    if current > SCHEMA_VERSION:
        logger.warning(
            "Database schema version %d is NEWER than this build's SCHEMA_VERSION %d; "
            "the database was written by a newer cpersona and this older build may "
            "misread it; upgrade cpersona",
            current,
            SCHEMA_VERSION,
        )

    # Run the migration ladder. Any unexpected failure (locked DB, disk I/O)
    # withholds the version stamp below so the ladder is retried on the next
    # boot rather than being marked complete with a column missing (bug-004).
    # The idempotent existence checks make every step safe to re-run.
    migration_error: Exception | None = None
    try:
        if current < 3:
            await _ensure_column(db, "episodes", "resolved", "INTEGER NOT NULL DEFAULT 0")

        if current < 4 and FTS_ENABLED:
            await db.execute("INSERT OR IGNORE INTO memories_fts(rowid, content) SELECT id, content FROM memories")

        if current < 5 and FTS_ENABLED:
            await db.executescript(
                """
                DROP TRIGGER IF EXISTS episodes_ai;
                DROP TRIGGER IF EXISTS episodes_ad;
                DROP TRIGGER IF EXISTS episodes_au;
                DROP TRIGGER IF EXISTS memories_fts_ai;
                DROP TRIGGER IF EXISTS memories_fts_ad;
                DROP TABLE IF EXISTS episodes_fts;
                DROP TABLE IF EXISTS memories_fts;
                """
            )
            await db.executescript(FTS_SQL)
            await db.execute(
                "INSERT OR IGNORE INTO episodes_fts(rowid, summary, keywords) "
                "SELECT id, summary, keywords FROM episodes"
            )
            await db.execute("INSERT OR IGNORE INTO memories_fts(rowid, content) SELECT id, content FROM memories")

        if current < 6:
            await _ensure_column(db, "memories", "channel", "TEXT NOT NULL DEFAULT ''")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_agent_channel ON memories(agent_id, channel, created_at DESC)"
            )

        if current < 7:
            await _ensure_column(db, "memories", "recall_count", "INTEGER NOT NULL DEFAULT 0")
            await _ensure_column(db, "memories", "last_recalled_at", "TEXT")

        if current < 8:
            await _ensure_column(db, "memories", "locked", "INTEGER NOT NULL DEFAULT 0")

        # v2.4.17: add the project_id γ-semantics axis to all four data tables.
        if current < 9:
            for table in ("memories", "episodes", "profiles", "pending_memory_tasks"):
                await _ensure_column(db, table, "project_id", "TEXT NOT NULL DEFAULT ''")

        # v2.4.22: per-channel episodic loop. Episodes gain a `channel` column so
        # archived sessions can be scoped to one conversation channel. Existing
        # episodes default to '' (= unscoped / shared).
        if current < 10:
            await _ensure_column(db, "episodes", "channel", "TEXT NOT NULL DEFAULT ''")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_episodes_agent_channel "
                "ON episodes(agent_id, channel, created_at DESC)"
            )

        # v2.4.35 (bug-008): memories_fts lacked an AFTER UPDATE trigger, so
        # in-place content edits (do_update_memory, check_health content fixes)
        # left stale trigrams in the FTS index — old wording kept matching new
        # content (recall contamination). Add the trigger (idempotent via FTS_SQL)
        # and rebuild the index once to clear any contamination already present.
        if current < 11 and FTS_ENABLED:
            await db.executescript(FTS_SQL)
            await db.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')")

        # v2.4.36 (bug-010): do_store's SELECT-probe dedup and post-commit
        # `SELECT id ... ORDER BY id DESC` id lookup both race concurrent
        # stores on the shared connection. The store path now uses
        # INSERT OR IGNORE + cursor.lastrowid; these UNIQUE indexes are the
        # constraint OR IGNORE resolves against. Unlocked exact duplicates are
        # collapsed first with the same survivor and never-touch-locked policy
        # as check_health's duplicate_content repair: a locked row when the group
        # has one, else the oldest. Keeping the oldest beside a locked newer copy
        # left both standing and the index skipped, though deleting the unlocked
        # one was all it took (bug-787). Only two locked duplicates still block
        # index creation; the index is then skipped non-fatally below
        # (SELECT-based dedup stays as the fallback), same doctrine as the
        # isolation index.
        if current < 12:
            await db.execute(
                """DELETE FROM memories
                   WHERE locked = 0
                     AND id NOT IN (
                         SELECT COALESCE(MIN(CASE WHEN locked != 0 THEN id END), MIN(id))
                         FROM memories
                         GROUP BY agent_id, project_id, channel, content
                     )"""
            )
            # bug-145: the content-grouped DELETE above collapses only exact
            # content duplicates, never msg_id collisions. A pre-v12 DB can hold
            # two rows sharing a non-empty (agent_id, project_id, msg_id) with
            # DIFFERENT content — the exact TOCTOU race the msg_id UNIQUE index
            # was added to close (concurrent stores both pass the SELECT-probe
            # dedup and INSERT). Their content differs, so the DELETE leaves them
            # and the partial UNIQUE index CREATE below fails permanently (the
            # per-index try/except swallows it as a warning and no remediation
            # path exists). Resolve non-destructively BEFORE creating the index:
            # keep one colliding row's msg_id -- a locked row's when the group has
            # one, else the newest's, as check_dedup_msg_id_index chooses (bug-638,
            # bug-787) -- and blank the unlocked others' ('' is excluded by the
            # index's WHERE msg_id != ''). Never delete a row, never touch content,
            # and honour the locked invariant (bug-098) — only two locked colliders
            # still block the index.
            await db.execute(
                """UPDATE memories
                   SET msg_id = ''
                   WHERE locked = 0
                     AND msg_id != ''
                     AND id NOT IN (
                         SELECT COALESCE(MAX(CASE WHEN locked != 0 THEN id END), MAX(id))
                         FROM memories
                         WHERE msg_id != ''
                         GROUP BY agent_id, project_id, msg_id
                     )"""
            )
            await _ensure_dedup_indexes(db)

        # bug-012: the v11 AFTER UPDATE triggers fired on every column update,
        # so the recall hot path's recall_count/last_recalled_at bump rewrote
        # each hit's full trigram posting (~20x slower UPDATE, unbounded FTS
        # index bloat). Replace them with column-scoped, content-guarded
        # triggers; the index itself is untouched (identical content), so no
        # rebuild is needed.
        if current < 13 and FTS_ENABLED:
            await db.execute("DROP TRIGGER IF EXISTS memories_fts_au")
            await db.execute("DROP TRIGGER IF EXISTS episodes_au")
            await db.executescript(FTS_SQL)

        # v18: the label of the backend that produced each record's vector, in the
        # shape record_nodes and record_blocks already use, so the three can be
        # compared without one of them meaning something else. Existing rows take
        # '' -- nobody recorded what embedded them, and inventing a value would be
        # the mislabel the column exists to prevent.
        if current < 18:
            for table in ("memories", "episodes"):
                await _ensure_column(db, table, "embedding_model", "TEXT NOT NULL DEFAULT ''")
    except Exception as e:
        migration_error = e
        logger.error(
            "schema migration failed at current=%d (version stamp withheld, will retry next boot): %s",
            current,
            e,
        )

    # bug-026 / bug-060: backfill the FTS index when it was created for the first
    # time this boot (a DB re-enabling FTS) OR when a prior boot's backfill failed
    # and left the durable pending flag set. 'rebuild' repopulates each
    # external-content FTS5 table from its content table, so pre-existing
    # memories/episodes become searchable by the keyword retriever again.
    #
    # bug-060: completion is tracked by the durable user_version bit, NOT by table
    # presence. The old table-absence sentinel fired only the boot the tables were
    # first created, so a swallowed rebuild failure (transient BUSY/I/O) left the
    # historical rows permanently unindexed — the migration ladder still stamped
    # the version and no later boot re-backfilled (tables now existed). Now a
    # failure sets the pending flag so the next boot retries regardless of table
    # presence; success clears it. Still non-fatal so a hiccup never blocks startup
    # (recall degrades to vector/keyword-less RRF, same as a disabled index).
    # bug-123: the arm block above includes fts_triggers_stale, but this execution
    # block didn't — a stale-trigger boot armed the durable bit yet deferred the
    # actual rebuild to the NEXT boot, leaving the bit set (and the index
    # potentially contaminated) for the rest of the current process lifetime.
    if FTS_ENABLED and (fts_created_this_boot or fts_backfill_pending or fts_triggers_stale):
        try:
            await db.execute("INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')")
            await db.execute("INSERT INTO episodes_fts(episodes_fts) VALUES ('rebuild')")
            # bug-067: clear the pending bit AND commit it promptly, so the rebuild's
            # durability and the cleared flag land together. The bit was armed+committed
            # before the tables were created; a crash between here and the final commit
            # would at worst leave it armed → one harmless redundant rebuild next boot.
            await _set_fts_backfill_pending(db, False)
            await db.commit()
        except Exception as e:
            # Belt-and-suspenders: the bit was already durably armed before table creation
            # (bug-067), so it stays 1 for the next-boot retry even if this write is lost.
            await _set_fts_backfill_pending(db, True)
            logger.warning("FTS first-boot backfill failed (non-fatal, will retry next boot): %s", e)

    # bug-349: retry the v12 dedup indexes on every boot, not only on the upgrade that
    # introduced them. A locked pair colliding on the dedup key blocks the CREATE, the
    # failure is non-fatal by design, and the ladder still stamps the newer version -- so
    # the step never ran again and the index stayed missing for the life of the database,
    # even after an operator cleared the collision that blocked it. Placed with the other
    # best-effort indexes because that is what it is: CREATE ... IF NOT EXISTS is a no-op
    # once the index is there, so the cost of the retry is a statement that finds its work
    # already done. The blocker itself is not resolved here -- the collapse and the msg_id
    # blanking are upgrade steps that ran once, deliberately -- this only stops the
    # absence from being permanent.
    await _ensure_dedup_indexes(db)

    # The isolation index depends on the v2.4.17 project_id column. Run it
    # after the migration so v8 boots get the index once the columns exist;
    # CREATE INDEX IF NOT EXISTS keeps it idempotent. Non-fatal on its own.
    try:
        await db.executescript(ISOLATION_INDEX_SQL)
    except Exception as e:
        logger.warning("isolation index creation failed (non-fatal): %s", e)

    # Same placement and the same non-fatal contract: losing this index costs
    # latency on the index-served arm, never an answer.
    try:
        await db.executescript(PROBE_INDEX_SQL)
    except Exception as e:
        logger.warning("lost-embedding probe index creation failed (non-fatal): %s", e)

    # Same placement and the same non-fatal contract again: without it the span
    # statements walk the scope instead of seeking, which costs latency on every
    # recall that returns a row, and nothing else.
    try:
        await db.executescript(SPAN_INDEX_SQL)
    except Exception as e:
        logger.warning("span index creation failed (non-fatal): %s", e)

    # Only advance the recorded version if the ladder completed cleanly. A
    # withheld stamp leaves `current` unchanged so the next boot re-runs the
    # idempotent steps rather than skipping a step that never applied.
    if migration_error is None and current < SCHEMA_VERSION:
        await db.execute(
            "INSERT OR REPLACE INTO schema_version (version) VALUES (?)",
            (SCHEMA_VERSION,),
        )
    await db.commit()



async def close_db():
    """Close the write and read connections.

    bug-124: every aiosqlite connection owns a NON-daemon worker thread, so an
    orphaned connection (``database._db = None`` without a ``close()``) keeps
    the interpreter alive forever after main() returns — the test suite printed
    its summary and then hung until CI's 6-hour job limit. Anything that
    re-points the module globals (test reboot harnesses, embedded re-init)
    must go through this helper instead of assigning ``None`` directly.
    """
    global _db, _read_db, _read_db_owner, _bg_read_db, _bg_read_db_owner, _side_read_db, _side_read_db_owner
    global _write_generation, _lock_loop, _write_lock, _init_lock, _read_lock
    # The connections are going away; whatever was cached against them describes
    # a database this process may never see again.
    _write_generation += 1
    # bug-923: a connection whose worker thread has ended would wait forever on close();
    # it holds no thread to keep the process alive, so it is dropped instead.
    if _read_db is not None:
        if _read_db is not _db and _serving(_read_db):
            await _read_db.close()
        _read_db = None
    _read_db_owner = None
    if _bg_read_db is not None:
        if _bg_read_db is not _db and _serving(_bg_read_db):
            await _bg_read_db.close()
        _bg_read_db = None
    _bg_read_db_owner = None
    if _side_read_db is not None:
        if _side_read_db is not _db and _serving(_side_read_db):
            await _side_read_db.close()
        _side_read_db = None
    _side_read_db_owner = None
    if _db is not None:
        if _serving(_db):
            await _db.close()
        _db = None
    # Locks made for a loop that has closed go with the connection: a write lock
    # that loop's abandoned writer still holds refuses the store until here
    # (see _follow_running_loop), and closing the connection has just discarded
    # the statements it was guarding.
    previous = _lock_loop() if _lock_loop is not None else None
    if _lock_loop is not None and (previous is None or previous.is_closed()):
        _write_lock, _init_lock, _read_lock = asyncio.Lock(), asyncio.Lock(), asyncio.Lock()
        _lock_loop = None
