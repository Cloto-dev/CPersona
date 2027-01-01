"""The background fill of record vectors that are missing.

A memory or an episode is written without a vector whenever the embedding backend
did not give one at the moment of the write: a store or an edit while the backend
was starting or down, an import of an export written without its embeddings, a
merge that copied a row that had none, a repair that cleared a vector of the wrong
width. Such a row is still found by keyword, never by meaning, until something
writes its vector. Before this module that something was ``check_health`` with
``fix``, which an operator had to run, and which fills at most
``CPERSONA_REEMBED_ROW_CAP`` rows a run.

This is the same work done from the background queue, in the shape of the block
sweep (``blocks.backfill``):

- one sweep at a time, its cursor kept in ``pending_memory_tasks`` so that a
  restart resumes it rather than starting again;
- four bounds per run, fixed here rather than configured;
- pages read on the background connection, vectors computed outside any lock, and
  each chunk written with a compare-and-swap that leaves alone a row that already
  has a vector or whose text changed while its vector was being computed.

It fills only rows whose ``embedding`` is NULL. It never replaces a vector, never
changes a record's text or metadata, and writes no history row: what it writes is
derived from the record, as a block or a node is.

It gives way to three things:

- A recall. A local embedding backend runs one request at a time and finishes
  every text in it before it takes the next, so a recall that arrives behind a
  backfill request waits for all of that request. The requests here carry at most
  ``EMBED_BATCH`` texts, and each waits until no recall in this process is waiting
  on the backend and the last one ended ``QUIET_SECS`` ago.
- A repair in this process that fills the same rows (``check_health`` with
  ``fix``, through :func:`repairing`). The sweep stops for it rather than
  embedding the same rows a second time, and carries on when it ends.
- The user, who can keep the local embedding service stopped (``cpersona embedding
  hold``). The sweep sends nothing and counts no failure meanwhile, and carries on within
  seconds of the start, which it looks for itself.

A failed request looks the same whether the backend is away, refuses a record, or was
taken down (or kept busy for longer than the client waits) by one. One rule tells the
three apart:

- After a failed request the sweep sends a question of its own (``_PROBE``), and no
  record until the backend has answered something. An answer says that the failure was
  about the records of that request. No answer says that the backend is away: the sweep
  waits, without failing its queue task, with its cursor in front of those records, and
  asks again after a back-off or as soon as a recall is answered. A sweep that failed
  instead would be retried in place, hold the queue for the retry delay each time, and
  be discarded after ``CPERSONA_TASK_MAX_RETRIES``. A store that gets its vector does
  not end the wait: that vector may have come from the embedding client's cache.
- A record of a failed request is sent alone from then on, so that the next failure is
  its own, and is passed over once ``MAX_ATTEMPTS`` requests of its own have failed. So
  it takes no other record with it, and one that takes the backend down does so at most
  once beside others and ``MAX_ATTEMPTS`` times alone.

What failed is remembered in this process until a new sweep is queued (``_failed``). A
restarted process learns it again, at the cost of a few requests.

A sweep is queued when the service starts, after a write that stored a record
without its vector, after an import or a merge, and after a repair. Where a sweep
already exists a new one is not queued: the existing one is asked to go round once
more from the start when it reaches the end, because the record it was queued for
may lie behind its cursor.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
import weakref
from contextvars import ContextVar
from dataclasses import dataclass, fields
from datetime import datetime, timezone

from cpersona import config, embedding_service, generation, health, tasks, vector
from cpersona.database import background_connection, connection, transaction
from cpersona.isolation import isolation_where

logger = logging.getLogger(__name__)

#: The queue task type of the sweep.
TASK_TYPE = "backfill_vectors"

#: The record kinds the sweep walks, in the order it walks them. Written out for
#: the reason ``blocks.BACKFILL_KINDS`` is: the cursor names one of them, and a run
#: that walked them in another order than its continuation would resume inside a
#: kind it had never started.
KINDS: tuple[str, ...] = ("mem", "ep")

#: The table and the text column of each kind.
_TABLES: dict[str, tuple[str, str]] = {"mem": ("memories", "content"), "ep": ("episodes", "summary")}

#: Which rows a sweep fills. Only rows without a vector; a sweep that also
#: re-embeds rows another model wrote would add a second scope here and keep the
#: loop, the cursor and the write as they are.
SCOPES: tuple[str, ...] = ("null",)

#: What one run may spend before it stops and queues its continuation, as in the
#: block sweep: a corpus of many short records exhausts the record count, one of
#: few long records the characters, a slow backend the clock. Fixed here and
#: derived from nothing a caller asks for. Checked before a chunk is sent, never
#: inside one, and a run that has sent nothing sends the chunk in front of it
#: whatever its size, so a record larger than a bound cannot stop every run at the
#: same place. The clock is shorter than the block sweep's because a run holds the
#: one queue the other background work waits in. What a run sends past a bound is the
#: request it was in when it reached one, and ``_PROBE`` if that request failed.
RECORD_CAP = 500
CHAR_CAP = 500_000
REQUEST_CAP = 125
SECONDS = 60.0

#: Records read from a table in one statement; bounds what a page costs to hold.
PAGE = 500

#: Texts in one embedding request, and the characters they may add up to (a first
#: text longer than that goes alone). Small, so a recall that arrives while one is
#: being embedded waits for a few texts rather than a page of them.
EMBED_BATCH = 4
CHUNK_CHARS = 8_000

#: How the sweep gives way to recalls. Before each request it waits until no recall
#: in this process is waiting on the backend and the last one ended QUIET_SECS ago,
#: and it always returns to the event loop for at least YIELD_SECS. A recall that is
#: still waiting after RECALL_WAIT_SECS (or past the run's own clock) ends the run,
#: which queues its continuation rather than holding the queue.
QUIET_SECS = 0.2
YIELD_SECS = 0.02
RECALL_WAIT_SECS = 5.0

#: Requests of its own that may fail before a record is passed over.
MAX_ATTEMPTS = 3

#: How long the sweep waits before it asks an absent backend again: each wait in turn,
#: the last one repeated. The waits start again from the first for a new sweep and once
#: the backend has answered a record or a recall. The answer to ``_PROBE`` does not
#: start them again: a backend that answers it and no record is asked ever more rarely.
BACKOFF_SECS: tuple[float, ...] = (30.0, 60.0, 120.0, 300.0)

#: What the sweep asks to learn whether the backend is up. Two texts, because the
#: embedding client answers a request of one text it has embedded before from its cache,
#: and that says nothing about the backend.
_PROBE = ("test", "test")

# Why a run stopped before the end of its pass, where the reason decides what
# happens next.
_BACKEND = "the embedding backend"
_REPAIR = "a repair filling the same rows"
_RECALL = "a recall holding the embedding backend"
_HELD = "the user keeping the local embedding service stopped"


@dataclass
class BackfillProgress:
    """Where the current sweep is, in this process. None of it names a record's text or agent.

    ``done_written`` counts the rows this sweep wrote a vector to (a refused
    compare-and-swap is not counted), and ``failed`` the rows its present round passed
    without one. Both are carried in the queued cursor, so a restart keeps them.
    """

    running: bool = False
    scope: str = "null"
    cursor_kind: str | None = None
    cursor_after_id: int = 0
    done_written: int = 0
    failed: int = 0
    last_error: str | None = None
    updated_at: str | None = None


#: The progress of the sweep in this process. Read by :func:`state`; changed only here.
progress = BackfillProgress()

#: Held by a repair that fills missing vectors in this process (:func:`repairing`),
#: and by the sweep while it writes one chunk. Read through :func:`_lock_for_this_loop`.
reembed_lock = asyncio.Lock()
_reembed_lock_loop: weakref.ref[asyncio.AbstractEventLoop] | None = None
# Repairs in this process (repair_running), from the moment one is asked for until it
# ends. The lock cannot say whether a repair is running: the sweep holds it too, while
# it writes a chunk.
_repairs = 0

#: Whether a repair queues a sweep for the vectors it leaves missing. The repair route of
#: the versioned API sets it for the ``check_health`` call it makes; no tool argument does.
REPAIR_CONTINUES: ContextVar[bool] = ContextVar("cpersona_repair_continues", default=True)

# The cursor of a sweep that stopped for the backend, for a repair or for the user, and
# which of the three. It has no queue row while it waits: a row would be drained at once and
# stop again.
_parked: dict | None = None
_parked_for: str | None = None
_resume_task: asyncio.Task | None = None
_backoff_step = 0
# This process has seen the user keep the local embedding service stopped, and has not
# done yet what waits for the start (_after_start).
_after_hold = False
# A record may lie behind the cursor of the sweep that exists: go round once more.
_rescan_wanted = False
# How many are putting a sweep on the queue now: callers, and a parked sweep on its way
# back. Of several, one queues a sweep.
_claimed = 0

# The records that were in a failed request, by kind, id and the hash of the text (an
# edited record is a new one), with the number of requests of their own that failed. A
# record that takes its vector is dropped from it, and a new sweep starts without any.
_failed: dict[tuple[str, int, int], int] = {}
# A request of the sweep failed, and the backend has answered nothing since.
_unanswered = False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _set_progress(**changes) -> None:
    for name, value in changes.items():
        setattr(progress, name, value)
    progress.updated_at = _now()


def _target_kinds() -> tuple[str, ...]:
    """The kinds whose missing vectors this configuration fills. Empty: none.

    None without an embedding client. Memories only where a memory keeps a local
    vector: with remote search and ``CPERSONA_STORE_BLOB=false`` a memory's NULL is
    its resting state (bug-182), and filling it would grow the database against the
    setting. Episodes in every configuration, because an episode is written with a
    vector whatever the storage setting.
    """
    if vector._embedding_client is None:
        return ()
    if config.local_blobs_stored(config.VECTOR_SEARCH_MODE, config.STORE_BLOB):
        return KINDS
    return tuple(kind for kind in KINDS if kind != "mem")


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _payload(kind: str, after_id: int, done: int = 0, failed: int = 0) -> dict:
    """The queued form of a run: where it starts, and what the sweep has done before it."""
    return {"kind": kind, "after_id": after_id, "scope": "null", "done_written": done, "failed": failed}


def _resume_point(payload: object) -> dict | None:
    """The run a queued payload asks for, or None for one this module did not write.

    None is discarded by the caller rather than read as the start of the corpus, for
    the block sweep's reason: a sweep that quietly restarted on a cursor it could not
    read would report a resumption it did not make. The counts are carried
    information, not the cursor, so one that cannot be read starts again from
    nothing instead.
    """
    if not isinstance(payload, dict):
        return None
    kind = payload.get("kind")
    after_id = payload.get("after_id")
    if kind not in KINDS or not _is_count(after_id) or payload.get("scope") not in SCOPES:
        return None
    done = payload.get("done_written")
    failed = payload.get("failed")
    return _payload(kind, after_id, done if _is_count(done) else 0, failed if _is_count(failed) else 0)


async def _pending(db) -> bool:
    """Whether a sweep is on the queue. Global: a sweep belongs to no agent."""
    iso = isolation_where(agent_id=None)
    rows = await db.execute_fetchall(
        f"SELECT 1 FROM pending_memory_tasks WHERE task_type = ?{iso.and_clause} LIMIT 1",
        (TASK_TYPE, *iso.params),
    )
    return bool(rows)


async def _missing(db, kinds: tuple[str, ...]) -> int:
    """Rows of ``kinds`` without a vector. Answered from the partial index on
    ``embedding IS NULL``, so it costs the rows it counts rather than the table."""
    iso = isolation_where(agent_id=None)
    total = 0
    for kind in kinds:
        table, _ = _TABLES[kind]
        rows = await db.execute_fetchall(
            f"SELECT COUNT(*) FROM {table} WHERE embedding IS NULL{iso.and_clause}", iso.params
        )
        total += rows[0][0]
    return total


async def _enqueue(payload: dict) -> bool:
    """Put one sweep run on the queue. False when there is no queue to put it on."""
    queue = tasks._task_queue
    if queue is None:
        return False
    try:
        await queue.enqueue(TASK_TYPE, "", payload)
    except Exception as e:
        # As for the block sweep: the records are stored and every recall still
        # answers, so failing to schedule derived work is logged, not raised at a
        # writer that happened to fall back.
        logger.warning("could not queue the vector backfill: %s", e)
        return False
    return True


async def queue_vector_backfill(trigger: str) -> bool:
    """Make sure a sweep will visit every record that has no vector now.

    True when a new sweep was queued. When one already exists (queued, running, or
    waiting for the backend or a repair) none is queued: that one is asked to go
    round once more from the start when it reaches the end, because the record this
    call is about may be behind its cursor. Nothing is queued when no record lacks a
    vector, without an embedding client, or without a queue. Never raises.

    ``trigger`` names what asked: ``startup``, ``store_fallback``, ``import``,
    ``merge``, ``repair``, or ``requeue`` for a sweep asked for while the last run was
    ending (:func:`after_run`). The last one carries that sweep on, so it alone keeps
    what is known of the records that failed; any other starts without it.

    Whether a sweep exists, and whether a record lacks a vector, are read under the
    write lock, which every write of a record and every deletion of a queue row takes
    as well. Read outside it, a row could be gone (its sweep having looked for a
    request and found none), or a record could have lost its vector, between the read
    and what is done about it here, and nothing would visit the record.
    """
    global _rescan_wanted, _claimed, _backoff_step
    kinds = _target_kinds()
    if tasks._task_queue is None or not kinds:
        return False
    _claimed += 1
    try:
        async with transaction(scope_stats_neutral=True) as db:
            if await _pending(db) or _parked is not None or _claimed > 1:
                # Possibly a sweep a restart interrupted, with a cursor past records
                # that lost their vector since; the round from the start covers them.
                # A parked sweep has no row, on its way back to the queue either, and
                # another caller may be about to queue one.
                _rescan_wanted = True
                return False
            if not await _missing(db, kinds):
                return False
        if not await _enqueue(_payload(kinds[0], 0)):
            return False
        # A new sweep starts at the beginning, so it visits whatever a round from
        # the start was wanted for, and at the first wait of the back-off.
        _rescan_wanted = False
        _backoff_step = 0
        if trigger != "requeue":
            _failed.clear()
        _set_progress(cursor_kind=kinds[0], cursor_after_id=0, done_written=0, failed=0, last_error=None)
        logger.info("vector backfill: a sweep is queued (%s)", trigger)
        return True
    except Exception as e:
        # Whether a sweep exists was not learned; one that does goes round once more.
        _rescan_wanted = True
        logger.warning("could not queue the vector backfill: %s", e)
        return False
    finally:
        _claimed -= 1


async def after_run() -> None:
    """Queue the sweep a caller asked for while the run that just ended still had its row.

    The queue deletes a run's row after the run returns. A caller before that (a
    store that fell back, say) found the row, asked that sweep to go round once
    more, and queued nothing. A run that queued its continuation, or that waits in
    memory, carries the request on; one that reached the end may have looked for
    requests before this one came, and one the queue gave up on looks no more. With
    the row gone nothing would visit the record the caller was about until the next
    trigger. Called by the queue once it has deleted the row of a run that ended or
    that it gave up on. Never raises.
    """
    if _rescan_wanted:
        await queue_vector_backfill("requeue")


# --------------------------------------------------------------------------------------
# giving way: to recalls, to a repair, to a backend that is away
# --------------------------------------------------------------------------------------


async def wait_for_recall_quiet(deadline: float) -> bool:
    """Wait until the embedding backend is free of this process's recalls.

    True once no recall is waiting on the backend and the last one ended QUIET_SECS
    ago. False when that has not happened within RECALL_WAIT_SECS, or by ``deadline``
    where that is sooner: a recall still waiting, or recalls that keep coming, each over
    before a poll sees it. The run then stops and queues its continuation. Polls
    rather than waits on an event, so it holds nothing bound to an event loop.
    """
    give_up = min(time.monotonic() + RECALL_WAIT_SECS, deadline)
    while True:
        await asyncio.sleep(YIELD_SECS)
        now = time.monotonic()
        if vector._active_recalls:
            if now >= give_up:
                return False
            continue
        quiet_left = QUIET_SECS - (now - vector._last_recall_ended)
        if quiet_left <= 0:
            return True
        if now >= give_up:
            # Recalls closer together than QUIET_SECS keep the backend as busy as
            # one recall that does not end, though no poll finds one waiting.
            return False
        await asyncio.sleep(quiet_left)


def _lock_for_this_loop() -> asyncio.Lock:
    """The lock between a repair and the sweep, made for the running event loop.

    An asyncio.Lock binds to the loop of the first acquire that has to wait and
    raises on any other, so a process that runs the server on one loop after
    another (a host that restarts it, a script, a test suite) failed the first
    repair that met the sweep on the second loop. A new loop gets a new lock, as
    the store's own locks do (``database._follow_running_loop``); whoever held the
    old one ran on a loop that is gone.
    """
    global reembed_lock, _reembed_lock_loop
    loop = asyncio.get_running_loop()
    if _reembed_lock_loop is None or _reembed_lock_loop() is not loop:
        reembed_lock = asyncio.Lock()
        _reembed_lock_loop = weakref.ref(loop)
    return reembed_lock


@contextlib.contextmanager
def repair_running():
    """Count a repair (``check_health`` with ``fix``) for as long as it runs."""
    global _repairs
    _repairs += 1
    try:
        yield
    finally:
        _repairs -= 1


def repair_busy() -> bool:
    """Whether a repair is running in this process, or waiting for its turn to.

    While one is, ``GET /api/v1/state`` says so, the repair route starts no other,
    and the local service does not count as idle, whoever asked for the repair and
    whether or not they are still there.
    """
    return _repairs > 0


@contextlib.asynccontextmanager
async def repairing():
    """Hold the sweep off while a repair fills missing vectors in this process.

    The repair embeds the rows it is about to fill before it takes the write lock,
    so a sweep running beside it would embed the same rows again and lose every
    compare-and-swap. A sweep that reaches a request while this is held stops
    without failing and carries on when the repair ends. A repair waits at most for
    the one chunk the sweep is writing, and counts as running while it waits. A
    repair in another process (the checkup command) is not seen here; the
    compare-and-swap still keeps either side from writing over the other.
    """
    try:
        with repair_running():
            async with _lock_for_this_loop():
                yield
    finally:
        if _parked_for == _REPAIR:
            _schedule_resume(0.0)


def wake_after_recovery() -> None:
    """A recall reached the embedding backend: that answers what the sweep had asked, a
    sweep waiting for it carries on now, and its next wait is the first one again."""
    global _backoff_step, _unanswered
    _unanswered = False
    _backoff_step = 0
    if _parked_for == _BACKEND:
        _schedule_resume(0.0)


def _park(payload: dict, why: str, error: str | None = None) -> None:
    """Stop the sweep without a queue row, keeping here the run it would have queued."""
    global _parked, _parked_for, _backoff_step
    _parked = payload
    _parked_for = why
    if why == _BACKEND:
        _set_progress(last_error=error)
        delay = BACKOFF_SECS[min(_backoff_step, len(BACKOFF_SECS) - 1)]
        _backoff_step += 1
        logger.info("vector backfill: the embedding backend is away, trying again in %.0f s (%s)", delay, error)
        _schedule_resume(delay)
    elif why == _HELD:
        _schedule_resume(0.0)  # which waits for the user


def _cancel_resume() -> None:
    """Drop the scheduled resume, if any. One resume exists at a time: the newest wins."""
    global _resume_task
    task, _resume_task = _resume_task, None
    if task is not None and not task.done():
        # A task left on a loop that has closed cannot be cancelled; it is dropped.
        with contextlib.suppress(RuntimeError):
            task.cancel()


def _schedule_resume(delay: float) -> None:
    global _resume_task
    _cancel_resume()
    _resume_task = asyncio.get_running_loop().create_task(_resume_after(delay))


def awaits_start() -> bool:
    """Whether the user keeps the local embedding service stopped, or has started it again
    and this process has not found it since; for work that is left undone until then
    (blocks, nodes) and has no sweep here waiting. Asking makes sure that the start is
    noticed (:func:`_after_start`), however short the hold was."""
    global _after_hold
    _after_hold = _after_hold or embedding_service.held()
    if _after_hold and (_resume_task is None or _resume_task.done()):
        _schedule_resume(0.0)
    return _after_hold


async def _resume_after(delay: float) -> None:
    """Put a parked sweep back on the queue after ``delay`` seconds, or as soon as another
    process has started the local embedding service; if the user keeps that service
    stopped, once they have started it, and with it what else waited for that."""
    global _parked, _parked_for, _claimed, _backoff_step
    give_up = time.monotonic() + delay
    while not (_after_hold or embedding_service.held() or embedding_service.started_elsewhere()):
        if (left := give_up - time.monotonic()) <= 0:
            break
        await asyncio.sleep(min(left, embedding_service.AGREEMENT_CHECK_SECS))
    if _after_hold or embedding_service.held() or embedding_service.started_elsewhere():
        if _parked_for == _BACKEND:
            _parked_for = _HELD  # so that no recall that is answered replaces this wait
        await _after_start()
        _backoff_step = 0
    payload = _parked
    if payload is None:
        return
    _parked = _parked_for = None
    _claimed += 1
    try:
        # Without a queue (the server is stopping) the cursor is let go: the next start
        # queues a sweep from the beginning, which reads only rows without a vector.
        await _enqueue(payload)
    finally:
        _claimed -= 1


async def _after_start() -> None:
    """Wait until the local embedding service has been started again and found. If this
    process saw it held, let the node builds that waited for it run then, and queue a sweep
    for the blocks that were not built meanwhile."""
    global _after_hold
    from cpersona import blocks  # it imports this module

    while True:
        _after_hold = _after_hold or embedding_service.held()
        await embedding_service.started_again()
        if embedding_service.held():
            continue  # again, by the time it was found
        if not _after_hold:
            break
        # Before the sweep is queued: a block ends where a node does, so the builds of
        # nodes, which are ahead of the sweep in the queue, must not be passed over once more.
        _after_hold = False
        try:
            await blocks.queue_backfill()  # which sets it again if the service is held again
        except asyncio.CancelledError:
            _after_hold = True  # for the wait that replaces this one
            raise
        except Exception as e:
            logger.warning("could not queue the block backfill: %s", e)
        if tasks._task_queue is not None:
            tasks._task_queue.wake()


def stop() -> None:
    """Let go of a sweep waiting in memory; for the server's shutdown, once the queue
    has stopped. Its queue row, if it has one, stays for the next start and carries
    the counts the progress needs. The parked sweep, the back-off, the progress and what
    is known of the records that failed go back to a fresh process's, so the next start
    in the same process neither finds a sweep that no longer exists nor resumes a
    back-off the last one reached. The count of repairs is left alone (each repair takes
    itself off it when it ends, cancelled or not), and the lock follows the running loop
    by itself."""
    global _parked, _parked_for, _backoff_step, _unanswered, _after_hold
    _parked = _parked_for = None
    _after_hold = False
    _cancel_resume()
    _backoff_step = 0
    _failed.clear()
    _unanswered = False
    for field in fields(BackfillProgress):
        setattr(progress, field.name, field.default)


# --------------------------------------------------------------------------------------
# one run
# --------------------------------------------------------------------------------------


async def _page(db, kind: str, after_id: int) -> list[tuple[int, str]]:
    """The next rows without a vector after the cursor, in the order it advances."""
    table, column = _TABLES[kind]
    iso = isolation_where(agent_id=None)
    rows = await db.execute_fetchall(
        f"SELECT id, {column} FROM {table} WHERE id > ? AND embedding IS NULL{iso.and_clause} ORDER BY id LIMIT ?",
        (after_id, *iso.params, PAGE),
    )
    return [(row[0], row[1] or "") for row in rows]


def _bound_reached(sent: int, characters: int, requests: int, deadline: float) -> str | None:
    """Which bound stopped this run, or None while it may send another chunk."""
    if sent >= RECORD_CAP:
        return "the record cap"
    if characters >= CHAR_CAP:
        return "the character cap"
    if requests >= REQUEST_CAP:
        return "the embedding-request cap"
    if time.monotonic() >= deadline:
        return "the time limit"
    return None


def _key(kind: str, row: tuple[int, str]) -> tuple[str, int, int]:
    """What :data:`_failed` knows the record by."""
    return kind, row[0], hash(row[1])


def _chunk(kind: str, page: list[tuple[int, str]], room: int) -> list[tuple[int, str]]:
    """The rows of one request, from the front of ``page``: a row that failed before
    alone, else at most EMBED_BATCH and ``room`` rows and CHUNK_CHARS characters, the
    first row always, and none that has no text or failed before."""
    if _key(kind, page[0]) in _failed:
        return page[:1]
    chunk: list[tuple[int, str]] = []
    characters = 0
    for row in page:
        if len(chunk) >= min(EMBED_BATCH, room) or not row[1] or _key(kind, row) in _failed:
            break
        if chunk and characters + len(row[1]) > CHUNK_CHARS:
            break
        chunk.append(row)
        characters += len(row[1])
    return chunk


async def _in_the_way(deadline: float) -> str | None:
    """What the next request gives way to, or None once it may go out."""
    if embedding_service.held():
        return _HELD
    if _lock_for_this_loop().locked():
        return _REPAIR
    if not await wait_for_recall_quiet(deadline):
        return _RECALL
    # A repair may have begun during the wait.
    return _REPAIR if _lock_for_this_loop().locked() else None


async def _embed(texts: list[str]) -> tuple[list[list[float]], str | None, bool]:
    """Embed ``texts`` in one request. Returns (vectors, error, answered): one of the
    first two is empty, and ``answered`` says the vectors came from the backend. The
    client answers one text it embedded before from its cache, with the backend away too."""
    global _unanswered
    try:
        embeddings, outcome = await vector.call_embed_with_outcome(vector._embedding_client, texts, input_type="document")
        error, answered = outcome.error, outcome.attempted
    except Exception as e:
        embeddings, error, answered = None, f"the embedding request raised {type(e).__name__}", False
    if error is None and (not embeddings or len(embeddings) != len(texts)):
        error = "the embedding request returned no usable vectors"
    if error is not None:
        _unanswered = True
        return [], error, False
    if answered:
        _unanswered = False
    return embeddings, None, answered


async def _fill(kind: str, chunk: list[tuple[int, str]]) -> tuple[int, int, str | None]:
    """Embed one chunk and write its vectors. Returns (written, unusable, error).

    ``error`` says the request failed, and then nothing was written and its records are
    remembered in ``_failed``. ``unusable`` counts vectors the backend returned that
    cannot be stored (``pack_for_storage`` refuses them). The write is the null-embedding
    repair's (bug-077): only a row that still has no vector and still holds the text
    the vector was computed from takes it, so a record edited, deleted or filled by
    another path while the request was out is left as it is now, and is not counted.
    """
    global _backoff_step
    table, column = _TABLES[kind]
    # Learned before the request, as every write path learns it, and written with the vector.
    label = await generation.record_label()
    embeddings, error, answered = await _embed([text for _, text in chunk])
    if error is not None:
        if embedding_service.held():
            return 0, 0, error  # nobody's fault: the user stopped the service
        # Whose fault it was is known only where the request carried one record.
        own = 1 if len(chunk) == 1 else 0
        for row in chunk:
            _failed[_key(kind, row)] = _failed.get(_key(kind, row), 0) + own
        return 0, 0, error
    if answered:
        _backoff_step = 0
    writes = []
    unusable = 0
    for row, embedding in zip(chunk, embeddings):
        blob = vector.pack_for_storage(embedding)
        if blob is None:
            unusable += 1
        else:
            writes.append((blob, row))
    written = 0
    if writes:
        async with transaction() as db:
            for blob, row in writes:
                cur = await db.execute(
                    f"UPDATE {table} SET embedding = ?, embedding_model = ?"
                    f" WHERE id = ? AND embedding IS NULL AND {column} = ?",
                    (blob, label, *row),
                )
                if cur.rowcount == 1:
                    written += 1
                    _failed.pop(_key(kind, row), None)
    return written, unusable, None


async def backfill(payload: object) -> str:
    """Fill the missing vectors of one bounded run of the sweep. Returns what happened, for the log.

    Ends in one of four ways. It reaches the end of the corpus: the sweep goes round
    once more from the start if a round was asked for and records are still without a
    vector; otherwise it is done. A bound stops it, or a recall holds the backend too
    long: it queues its continuation. A repair holds the rows, or the backend is away: it
    waits in memory without a queue row (see the module docstring), as it does while the
    user keeps the service stopped. Only an unexpected
    error raises, into the queue's retry path.
    """
    point = _resume_point(payload)
    if point is None:
        return "malformed payload, discarded"
    kinds = _target_kinds()
    if not kinds:
        _set_progress(cursor_kind=None)
        return "nothing to fill: there is no embedding backend to fill from"
    _set_progress(running=True)
    try:
        return await _run(point, kinds)
    except Exception as e:
        _set_progress(last_error=f"{type(e).__name__}: {e}")
        raise
    finally:
        _set_progress(running=False)


async def _run(point: dict, kinds: tuple[str, ...]) -> str:
    global _rescan_wanted
    # Where the sweep is. It moves only past records that are finished with: filled,
    # changed meanwhile, or counted as failed (no text, no usable vector, or given up).
    cursor = (point["kind"], point["after_id"])
    done, failed = point["done_written"], point["failed"]
    # What the bounds read.
    sent = characters = requests = 0
    deadline = time.monotonic() + SECONDS
    # Of the run before, until this one meets an error of its own.
    last_error = progress.last_error
    stopped_by: str | None = None

    def show() -> None:
        _set_progress(cursor_kind=cursor[0], cursor_after_id=cursor[1], done_written=done, failed=failed)

    async def ask() -> str | None:
        """Ask the backend whether it is up. None if it answers, else what stops the run.
        Not cut short by the run's clock, which a slow failure uses up."""
        nonlocal requests, last_error
        first = await _in_the_way(math.inf)
        if first is not None:
            # Behind a recall the question stays open: the sweep waits for the backend,
            # and the recall ends that wait if it is answered.
            return _BACKEND if first == _RECALL else first
        async with _lock_for_this_loop():
            _, error, _ = await _embed(list(_PROBE))
        requests += 1
        if error is None:
            return None
        last_error = error
        return _BACKEND

    show()
    for kind in KINDS[KINDS.index(cursor[0]) :]:
        if kind not in kinds or stopped_by is not None:
            continue
        if kind != cursor[0]:
            cursor = (kind, 0)
        while stopped_by is None:
            async with background_connection() as db:
                page = await _page(db, *cursor)
            if not page:
                break
            while page and stopped_by is None:
                row_id, text = page[0]
                if text and not requests and (_unanswered or health.is_faulted()):
                    # In front of a record given up as well. A sweep that ended during the
                    # outage such a record caused would leave the next store that falls
                    # back to start a new one, which sends the record again.
                    stopped_by = await ask()
                    continue
                if not text or _failed.get(_key(kind, page[0]), 0) >= MAX_ATTEMPTS:
                    failed += 1
                    cursor = (kind, row_id)
                    del page[0]
                    continue
                # Before the chunk, so the cursor names the last row this run finished and
                # the continuation starts after it.
                if sent:
                    stopped_by = _bound_reached(sent, characters, requests, deadline)
                if stopped_by is None:
                    stopped_by = await _in_the_way(deadline)
                if stopped_by is not None:
                    break
                chunk = _chunk(kind, page, RECORD_CAP - sent)
                async with _lock_for_this_loop():
                    written, unusable, error = await _fill(kind, chunk)
                sent += len(chunk)
                requests += 1
                characters += sum(len(chunk_text) for _, chunk_text in chunk)
                if error is not None:
                    last_error = error
                    stopped_by = await ask()
                    # The page is read again from the cursor: a record may have been edited
                    # or deleted while the requests were out.
                    break
                done += written
                failed += unusable
                cursor = (kind, chunk[-1][0])
                del page[: len(chunk)]
                show()
            if stopped_by is None and time.monotonic() >= deadline:
                stopped_by = "the time limit"

    show()
    where = f"{cursor[0]}:{cursor[1]}"
    report = (
        f"filled {done - point['done_written']} of {sent} records in {requests} embedding requests,"
        f" {failed - point['failed']} passed over"
    )
    carried_on = _payload(*cursor, done, failed)
    if stopped_by == _BACKEND:
        _park(carried_on, _BACKEND, last_error)
        return f"stopped: {stopped_by} did not answer ({last_error}); {report}"
    if stopped_by in (_REPAIR, _HELD):
        _park(carried_on, stopped_by)
        return f"stopped for {stopped_by} after {where}, carries on after it; {report}"
    if stopped_by is not None:
        await _enqueue(carried_on)
        return f"stopped at {stopped_by} after {where}; {report}"

    async with background_connection() as db:
        remaining = await _missing(db, kinds)
    if remaining and _rescan_wanted:
        _rescan_wanted = False
        # The round passes over again what this one did, and counts it itself.
        await _enqueue(_payload(kinds[0], 0, done))
        _set_progress(cursor_kind=kinds[0], cursor_after_id=0, failed=0)
        return f"{remaining} records still without a vector, going round again; {report}"
    # A round still asked for is not forgotten here, although no record was left when
    # they were counted: a caller may have asked during the count, about a record it did
    # not see. The queue looks again once this run's row is gone (after_run).
    _set_progress(cursor_kind=None)
    return f"swept: {report}; {remaining} records left without a vector"


# --------------------------------------------------------------------------------------
# what the state route reports
# --------------------------------------------------------------------------------------


async def state() -> dict:
    """The fill's state, for ``GET /api/v1/state`` to report under ``vectors``.

    For a caller who reads every agent only: the counts and the sweep are the whole
    store's. ``remaining`` is counted from the database each time, over the tables
    this configuration fills (memories are left out where a memory keeps no local
    vector, and both where there is no embedding client), so a record stored, deleted
    or filled by another path since the sweep began moves it at once. ``done`` is
    the rows the current sweep wrote, never the rows that disappeared, and ``total``
    is their sum.

    ``backfill.state`` is ``disabled`` without an embedding client or a queue,
    ``running`` while a run is filling, ``queued`` while a run is waiting on the
    queue or for a repair in this process, ``paused_backend`` while the backend is
    away or kept stopped by the user, and ``idle`` otherwise. ``repair_busy`` is whether a
    repair is running in this process, one that fills vectors or any other
    (:func:`repair_busy`).
    """
    kinds = _target_kinds()
    async with connection() as db:
        remaining = await _missing(db, kinds)
        pending = await _pending(db)
    if vector._embedding_client is None or tasks._task_queue is None:
        reported = "disabled"
    elif _parked_for in (_BACKEND, _HELD):
        reported = "paused_backend"
    elif _parked_for == _REPAIR or _claimed:
        reported = "queued"
    elif pending:
        reported = "running" if progress.running else "queued"
    else:
        # No row and nothing waiting: whatever the last run left in memory, there
        # is no sweep (one discarded by the queue's retry limit ends here too).
        reported = "idle"
    done = progress.done_written
    cursor = (
        {"kind": progress.cursor_kind, "after_id": progress.cursor_after_id}
        if progress.cursor_kind is not None and reported != "idle"
        else None
    )
    return {
        "repair_busy": repair_busy(),
        "backfill": {
            "state": reported,
            "scope": progress.scope,
            "done": done,
            "total": done + remaining,
            "remaining": remaining,
            "cursor": cursor,
            "failed": progress.failed,
            "last_error": progress.last_error,
            "updated_at": progress.updated_at,
        },
    }


def _reset() -> None:
    """Test-only: the state of a fresh process."""
    global reembed_lock, _reembed_lock_loop, _rescan_wanted, _claimed, _repairs
    stop()
    _rescan_wanted = False
    reembed_lock = asyncio.Lock()
    _reembed_lock_loop = None
    _claimed = 0
    _repairs = 0
