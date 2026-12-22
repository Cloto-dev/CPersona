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

Three things come before it:

- A recall. A local embedding backend runs one request at a time and finishes
  every text in it before it takes the next, so a recall that arrives behind a
  backfill request waits for all of that request. The requests here carry at most
  ``EMBED_BATCH`` texts, and each waits until no recall in this process is waiting
  on the backend and the last one ended ``QUIET_SECS`` ago.
- A repair in this process that fills the same rows (``check_health`` with
  ``fix``, through :func:`repairing`). The sweep stops for it rather than
  embedding the same rows a second time, and carries on when it ends.
- An embedding backend that is away. The sweep then stops without failing its
  queue task, keeps its cursor in memory and tries again after a back-off, or as
  soon as a recall reaches the backend again. A store that gets its vector does not
  end the wait: that vector may have come from the embedding client's cache. A sweep
  that failed instead would be retried in place and discarded after
  ``CPERSONA_TASK_MAX_RETRIES``, and would hold the queue for the retry delay each
  time. A record the backend refuses fails the same way, so a record is passed over
  only once the backend has answered something since its request failed; where no
  other record does that, the sweep asks the backend a question of its own.
- A record that takes the backend away with it: one too large for the machine, or
  one that keeps the backend busy for longer than the client waits. After it the
  backend answers nothing either, so it looks like an outage that begins at that
  record. After a wait the sweep therefore asks the backend its own question first,
  and a record that is the last thing the backend was sent, twice in a row right
  after an answer, is passed over.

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
from dataclasses import dataclass, fields
from datetime import datetime, timezone

from cpersona import config, generation, health, tasks, vector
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

#: Consecutive failed requests after which the backend is taken to be away, and how
#: long the sweep then waits before it asks again: each wait in turn, the last one
#: repeated. The texts of a failed request of several go again one to a request, so a
#: record the backend refuses is passed over alone; the request of several is not
#: counted, because its records decide. Records refused one after another fail as an
#: absent backend does, so the last request counted carries ``_PROBE`` instead of
#: records: an answer to it says the first failure was that record's own, and the count
#: starts again with the second record, which failed behind the first one and may have
#: failed for it. A run that ends (at the last record or at a bound) before the count
#: is reached, with a failure nothing has answered since, asks ``_PROBE`` then: a
#: backlog of one record behind an absent backend is not passed over, and one refused
#: record does not leave the sweep waiting for a backend that is up. A recall that
#: reaches the backend ends the wait early. Each new sweep and each new round starts at
#: the first wait, as the sweep does after any answer but the one that ends a wait: a
#: backend that answers its question and no record is asked ever more rarely.
MAX_CONSECUTIVE_FAILURES = 3
BACKOFF_SECS: tuple[float, ...] = (30.0, 60.0, 120.0, 300.0)

#: What the sweep asks when it has to tell a backend that is away from records it
#: refuses. Two texts, because the embedding client answers a request of one text it
#: has embedded before from its cache, and that says nothing about the backend.
_PROBE = ("test", "test")

#: Triggers that carry on a sweep already under way, rather than start one. A run
#: under one of these sends its request even while the health state says the
#: backend is away: that state is only cleared by a recall, so a sweep that waited
#: for it would wait for as long as nobody recalls, and the resumed run is the one
#: that asks whether the backend is back.
_CARRIED_ON = frozenset({"continue", "rescan", "retry", "recovery"})

#: Those of them that end a wait for the backend. Such a run asks ``_PROBE`` in front of
#: its first record. While the backend is still away that is all it sends, and once it
#: is not, a record that fails next was sent to a backend that was up.
_AFTER_A_WAIT = frozenset({"retry", "recovery"})

# Why a run stopped before the end of its pass, where the reason decides what
# happens next.
_BACKEND = "the embedding backend"
_REPAIR = "a repair filling the same rows"
_RECALL = "a recall holding the embedding backend"


@dataclass
class BackfillProgress:
    """Where the current sweep is, in this process. None of it names a record's text or agent.

    ``done_written`` counts the rows this sweep wrote a vector to (a refused
    compare-and-swap is not counted), and ``failed`` the rows its present round passed
    without one, which the next round asks for again. Both are carried in the queued
    cursor, so a restart keeps them.
    """

    state: str = "idle"  # idle | queued | running | paused_backend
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
# Repairs that fill missing vectors in this process, from the moment one asks for the
# lock until it ends. The lock cannot say whether a repair is running: the sweep holds
# it too, while it writes a chunk.
_repairs = 0

# The cursor of a sweep that stopped for the backend or for a repair, and which of
# the two. It has no queue row while it waits: a row would be drained at once and
# stop again.
_parked: dict | None = None
_parked_for: str | None = None
_resume_task: asyncio.Task | None = None
_backoff_step = 0
# A record may lie behind the cursor of the sweep that exists: go round once more.
_rescan_wanted = False
# How many are putting a sweep on the queue now: callers, and a parked sweep on its way
# back. Of several, one queues a sweep.
_claimed = 0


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


@dataclass(frozen=True)
class _Point:
    """Where a run starts, and what the sweep has done before it."""

    kind_index: int
    after_id: int
    alone_through: int
    suspect: int
    pass_num: int
    done: int
    failed: int
    trigger: str


@dataclass(frozen=True)
class _Doubt:
    """A failed request the backend has answered nothing after, so that the failure may be
    the backend's or its records': the sweep goes back to where it stood before it."""

    cursor: tuple[str, int]
    passed: int
    alone_through: int
    #: The record of that request, where it was one and the backend was up in front of it;
    #: else 0. What the backend answers nothing after may be that record's doing.
    suspect: int


def _resume_point(payload: object) -> _Point | None:
    """The run a queued payload asks for, or None for one this module did not write.

    None is discarded by the caller rather than read as the start of the corpus, for
    the block sweep's reason: a sweep that quietly restarted on a cursor it could not
    read would report a resumption it did not make. The counters are carried
    information, not the cursor, so a counter that cannot be read starts again from
    nothing instead.
    """
    if not isinstance(payload, dict):
        return None
    kind = payload.get("kind")
    after_id = payload.get("after_id")
    if kind not in KINDS or not _is_count(after_id) or payload.get("scope") not in SCOPES:
        return None
    alone_through = payload.get("alone_through")
    suspect = payload.get("suspect")
    pass_num = payload.get("pass_num")
    done = payload.get("done_written")
    failed = payload.get("failed")
    trigger = payload.get("trigger")
    return _Point(
        kind_index=KINDS.index(kind),
        after_id=after_id,
        alone_through=alone_through if _is_count(alone_through) else 0,
        suspect=suspect if _is_count(suspect) else 0,
        pass_num=pass_num if _is_count(pass_num) and pass_num >= 1 else 1,
        done=done if _is_count(done) else 0,
        failed=failed if _is_count(failed) else 0,
        trigger=trigger if isinstance(trigger, str) else "",
    )


def _payload(
    kind: str, after_id: int, pass_num: int, trigger: str, alone_through: int = 0, suspect: int = 0
) -> dict:
    """``alone_through``: the last record of a failed request of several whose records
    the run did not get to one by one. The next run starts with them, one to a request.
    ``suspect``: the record the backend was sent last, right after an answer, before it
    answered nothing more. Where the same happens again, it is passed over."""
    return {
        "kind": kind,
        "after_id": after_id,
        "alone_through": alone_through,
        "suspect": suspect,
        "scope": "null",
        "pass_num": pass_num,
        "done_written": progress.done_written,
        "failed": progress.failed,
        "trigger": trigger,
    }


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

    ``trigger`` names what asked, for the log and the queued payload: ``startup``,
    ``store_fallback``, ``import``, ``merge``, ``repair``, or ``requeue`` for a
    sweep asked for while the last run was ending (:func:`after_run`).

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
                if progress.state == "idle":
                    _set_progress(state="queued")
                return False
            if not await _missing(db, kinds):
                return False
        payload = {
            "kind": kinds[0],
            "after_id": 0,
            "scope": "null",
            "pass_num": 1,
            "done_written": 0,
            "failed": 0,
            "trigger": trigger,
        }
        if not await _enqueue(payload):
            return False
        # A new sweep starts at the beginning, so it visits whatever a round from
        # the start was wanted for, and at the first wait of the back-off.
        _rescan_wanted = False
        _backoff_step = 0
        _set_progress(
            state="queued", cursor_kind=kinds[0], cursor_after_id=0, done_written=0, failed=0, last_error=None
        )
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
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return reembed_lock
    if _reembed_lock_loop is None or _reembed_lock_loop() is not loop:
        reembed_lock = asyncio.Lock()
        _reembed_lock_loop = weakref.ref(loop)
    return reembed_lock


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
    global _repairs
    _repairs += 1
    try:
        async with _lock_for_this_loop():
            yield
    finally:
        _repairs -= 1
        if _parked_for == "repair":
            _schedule_resume(0.0, "continue")


def wake_after_recovery() -> None:
    """A recall reached the embedding backend: a sweep waiting for it carries on now, and
    an outage it meets after this answer is a new one, asked about from the first wait."""
    global _backoff_step
    if _parked_for == "backend":
        _backoff_step = 0
        _schedule_resume(0.0, "recovery")


def _park(payload: dict, why: str, error: str | None = None) -> None:
    """Stop the sweep without a queue row, keeping here the run it would have queued."""
    global _parked, _parked_for, _backoff_step
    _parked = payload
    _parked_for = "backend" if why == _BACKEND else "repair"
    _set_progress(cursor_kind=payload["kind"], cursor_after_id=payload["after_id"])
    if _parked_for == "backend":
        _set_progress(state="paused_backend", last_error=error)
        delay = BACKOFF_SECS[min(_backoff_step, len(BACKOFF_SECS) - 1)]
        _backoff_step += 1
        logger.info("vector backfill: the embedding backend is away, trying again in %.0f s (%s)", delay, error)
        _schedule_resume(delay, "retry")
    else:
        _set_progress(state="queued")


def _cancel_resume() -> None:
    """Drop the scheduled resume, if any. One resume exists at a time: the newest wins."""
    global _resume_task
    task, _resume_task = _resume_task, None
    if task is not None and not task.done():
        # A task left on a loop that has closed cannot be cancelled; it is dropped.
        with contextlib.suppress(RuntimeError):
            task.cancel()


def _schedule_resume(delay: float, trigger: str) -> None:
    global _resume_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _cancel_resume()
    _resume_task = loop.create_task(_resume_after(delay, trigger))


async def _resume_after(delay: float, trigger: str) -> None:
    """Put a parked sweep back on the queue after ``delay`` seconds."""
    global _parked, _parked_for, _claimed
    await asyncio.sleep(delay)
    payload = _parked
    if payload is None:
        return
    _parked = _parked_for = None
    _claimed += 1
    try:
        queued = await _enqueue({**payload, "trigger": trigger})
    finally:
        _claimed -= 1
    # Without a queue (the server is stopping) the cursor is let go: the next start
    # queues a sweep from the beginning, which reads only rows without a vector.
    _set_progress(state="queued" if queued else "idle")


def stop() -> None:
    """Let go of a sweep waiting in memory; for the server's shutdown, once the queue
    has stopped. Its queue row, if it has one, stays for the next start and carries
    the counts the progress needs. The parked sweep, the back-off and the progress
    go back to a fresh process's, so the next start in the same process neither
    finds a sweep that no longer exists nor resumes a back-off the last one reached.
    The count of repairs is left alone (each repair takes itself off it when it
    ends, cancelled or not), and the lock follows the running loop by itself."""
    global _parked, _parked_for, _backoff_step
    _parked = _parked_for = None
    _cancel_resume()
    _backoff_step = 0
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


def _chunk(page: list[tuple[int, str]], start: int, room: int) -> list[tuple[int, str]]:
    """The rows of one request, from ``start``: at most EMBED_BATCH and ``room`` rows
    and CHUNK_CHARS characters, the first row always, and no row without text."""
    chunk: list[tuple[int, str]] = []
    characters = 0
    for row in page[start:]:
        if len(chunk) >= min(EMBED_BATCH, room) or not row[1]:
            break
        if chunk and characters + len(row[1]) > CHUNK_CHARS:
            break
        chunk.append(row)
        characters += len(row[1])
    return chunk


async def _in_the_way(deadline: float) -> str | None:
    """What the next request gives way to, or None once it may go out."""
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
    if vector._embedding_client is None:
        return [], "no embedding client", False
    try:
        embeddings, outcome = await vector._embedding_client.embed_with_outcome(texts)
    except Exception as e:
        return [], f"the embedding request raised {type(e).__name__}", False
    if outcome.error is not None:
        return [], outcome.error, False
    if not embeddings or len(embeddings) != len(texts):
        return [], "the embedding request returned no usable vectors", False
    return embeddings, None, outcome.attempted


async def _fill(kind: str, chunk: list[tuple[int, str]]) -> tuple[int, int, str | None, bool]:
    """Embed one chunk and write its vectors. Returns (written, unusable, error, answered).

    ``error`` says the request failed, and then nothing was written; ``answered`` is
    :func:`_embed`'s. ``unusable`` counts vectors the backend returned that cannot be
    stored (``pack_for_storage`` refuses them). The write is the null-embedding
    repair's (bug-077): only a row that still has no vector and still holds the text
    the vector was computed from takes it, so a record edited, deleted or filled by
    another path while the request was out is left as it is now, and is not counted.
    """
    table, column = _TABLES[kind]
    # Learned before the request, as every write path learns it, and written with the vector.
    label = await generation.record_label()
    embeddings, error, answered = await _embed([text for _, text in chunk])
    if error is not None:
        return 0, 0, error, False
    writes = []
    unusable = 0
    for (row_id, text), embedding in zip(chunk, embeddings):
        blob = vector.pack_for_storage(embedding)
        if blob is None:
            unusable += 1
        else:
            writes.append((blob, label, row_id, text))
    written = 0
    if writes:
        async with transaction() as db:
            for params in writes:
                cur = await db.execute(
                    f"UPDATE {table} SET embedding = ?, embedding_model = ?"
                    f" WHERE id = ? AND embedding IS NULL AND {column} = ?",
                    params,
                )
                if cur.rowcount == 1:
                    written += 1
    return written, unusable, None, answered


async def backfill(payload: object) -> str:
    """Fill the missing vectors of one bounded run of the sweep. Returns what happened, for the log.

    Ends in one of four ways. It reaches the end of the corpus: the sweep goes round
    once more from the start if records are still without a vector and either a
    round was asked for or this was the first round (a backend that came up between a
    record's request and the question that followed it looks as if it had refused the
    record, so a record is asked for in two rounds before the sweep leaves it); otherwise
    it is done. A bound stops it, or a recall holds the backend too long: it queues
    its continuation. A repair holds the rows, or the backend is away: it waits in
    memory without a queue row (see the module docstring). Only an unexpected error
    raises, into the queue's retry path.
    """
    point = _resume_point(payload)
    if point is None:
        return "malformed payload, discarded"
    kinds = _target_kinds()
    if not kinds:
        _set_progress(state="idle", cursor_kind=None, cursor_after_id=0)
        return "nothing to fill: there is no embedding backend to fill from"
    try:
        return await _run(point, kinds)
    except Exception as e:
        _set_progress(state="queued", last_error=f"{type(e).__name__}: {e}")
        raise


async def _run(point: _Point, kinds: tuple[str, ...]) -> str:
    global _rescan_wanted, _backoff_step
    start_kind = KINDS[point.kind_index]
    _set_progress(
        state="running",
        cursor_kind=start_kind,
        cursor_after_id=point.after_id,
        done_written=point.done,
        failed=point.failed,
    )
    unmoved = _payload(
        start_kind, point.after_id, point.pass_num, "continue", point.alone_through, point.suspect
    )
    if point.trigger not in _CARRIED_ON and health.is_faulted():
        # A recall has already found the backend away; a new sweep sends nothing
        # until it answers again or the back-off asks.
        _park(unmoved, _BACKEND, health.observed_state().get("evidence"))
        return "the embedding backend is away; the sweep waits for it"
    if _lock_for_this_loop().locked():
        _park(unmoved, _REPAIR)
        return "a repair is filling the same rows; the sweep carries on after it"

    deadline = time.monotonic() + SECONDS
    # sent / characters / requests are what the bounds read. written counts the rows
    # that took a vector, passed the rows the cursor went past without one.
    written = passed = sent = characters = requests = 0
    cursor = (start_kind, point.after_id)
    # The last record of a failed request of several, whose records go again one to a
    # request; in the kind the cursor is in.
    alone_through = 0
    # Whether the backend has answered in this run. With no doubt open its answer is the
    # last thing known of it: it is up.
    up = False
    # Set while a request has failed and the backend has answered nothing since.
    doubt: _Doubt | None = None
    # The failed requests of one record in that time.
    streak = 0
    # Of the run before, until this one meets an error of its own.
    last_error = progress.last_error
    stopped_by: str | None = None

    def answered() -> None:
        """The backend answered: what failed before was about its records."""
        nonlocal doubt, streak, up
        global _backoff_step
        doubt = None
        streak = _backoff_step = 0
        up = True

    async def ask() -> str | None:
        """Ask the backend whether it is up. None if it answers, else what stops the run.
        Not cut short by the run's clock, which a slow failure uses up."""
        nonlocal requests, last_error, up
        first = await _in_the_way(math.inf)
        if first is not None:
            # Behind a recall the question stays open: the sweep waits for the backend,
            # and the recall ends that wait if it is answered.
            return _BACKEND if first == _RECALL else first
        async with _lock_for_this_loop():
            _, error, _ = await _embed(list(_PROBE))
        requests += 1
        if error is not None:
            last_error = error
            return _BACKEND
        up = True
        if doubt is not None:
            # Asked in front of the first record it settles nothing, and leaves the
            # back-off where it is.
            answered()
        return None

    for kind in KINDS[point.kind_index :]:
        if kind not in kinds:
            continue
        page_after = point.after_id if kind == start_kind else 0
        cursor = (kind, page_after)
        alone_through = point.alone_through if kind == start_kind else 0
        while stopped_by is None:
            async with background_connection() as db:
                page = await _page(db, kind, page_after)
            if not page:
                break
            index = 0
            while index < len(page):
                row_id, text = page[index]
                if not text:
                    # Nothing to embed: passed over, and counted as not filled.
                    passed += 1
                    index += 1
                    cursor = (kind, row_id)
                    continue
                if sent:
                    stopped_by = _bound_reached(sent, characters, requests, deadline)
                    if stopped_by is not None:
                        # Before the chunk, so the cursor names the last row this
                        # run finished and the continuation starts after it.
                        break
                # What a later round asks for has failed before, and nothing asks for it
                # after that round: one to a request, so that a failure is one record's.
                alone = row_id <= alone_through or point.pass_num > 1
                chunk = _chunk(page, index, 1 if alone else RECORD_CAP - sent)
                if not requests and point.trigger in _AFTER_A_WAIT:
                    stopped_by = await ask()
                    if stopped_by is not None:
                        break
                stopped_by = await _in_the_way(deadline)
                if stopped_by is not None:
                    break
                async with _lock_for_this_loop():
                    wrote, unusable, error, from_backend = await _fill(kind, chunk)
                sent += len(chunk)
                requests += 1
                characters += sum(len(chunk_text) for _, chunk_text in chunk)
                if error is None:
                    if from_backend:
                        answered()
                    written += wrote
                    passed += unusable
                else:
                    last_error = error
                    if doubt is None:
                        # Where the backend was not known to be up, the failure says nothing
                        # about the records, and they go again as they went.
                        doubt = _Doubt(
                            cursor,
                            passed,
                            alone_through=max(alone_through, chunk[-1][0]) if up else alone_through,
                            suspect=row_id if up and len(chunk) == 1 else 0,
                        )
                    if len(chunk) > 1:
                        # Its records go again one to a request, not passed over: a
                        # record the backend refuses then takes no other with it. Not
                        # counted: a backend that is away fails those requests as well.
                        alone_through = chunk[-1][0]
                        continue
                    streak += 1
                    if streak == MAX_CONSECUTIVE_FAILURES - 1:
                        # One more failure and the backend is taken to be away. Records it
                        # refuses fail the same way, so what it is asked now is not a
                        # record's. If it answers, the record before this one was refused,
                        # and this one, sent behind it, goes again.
                        stopped_by = await ask()
                        if stopped_by is not None:
                            break
                        continue
                    passed += 1
                index += len(chunk)
                cursor = (kind, chunk[-1][0])
                _set_progress(
                    cursor_kind=cursor[0],
                    cursor_after_id=cursor[1],
                    done_written=point.done + written,
                    failed=point.failed + passed,
                )
            page_after = cursor[1]
            if stopped_by is None and time.monotonic() >= deadline:
                stopped_by = "the time limit"
        if stopped_by is not None:
            break

    if doubt is not None and stopped_by not in (_BACKEND, _REPAIR):
        # The run ends with a failure nothing was answered after: too few records were
        # left to tell, or a slow failure used up the clock. Passed over unasked, the
        # records of an absent backend would have nothing come back for them; waited for
        # unasked, a refused record would hold up the records after it.
        stopped_by = await ask() or stopped_by
    if doubt is not None:
        # Still open: the sweep asks for those records again when it carries on, so they
        # are neither passed over nor counted as failures.
        cursor, passed, alone_through = doubt.cursor, doubt.passed, doubt.alone_through
    # What the run before suspected. A memory and an episode may share an id.
    suspect = point.suspect if cursor[0] == start_kind else 0
    if stopped_by == _BACKEND and doubt is not None and doubt.suspect:
        if doubt.suspect == suspect:
            # Twice in a row the backend answered, was sent this record and answered nothing
            # more: the record's doing, or the sweep would come back to it after every wait.
            cursor, passed, suspect = (cursor[0], suspect), passed + 1, 0
        else:
            suspect = doubt.suspect
    _set_progress(failed=point.failed + passed)
    carried_on = _payload(cursor[0], cursor[1], point.pass_num, "continue", alone_through, suspect)
    report = f"filled {written} of {sent} records in {requests} embedding requests, {passed} passed over"
    if stopped_by == _BACKEND:
        _park(carried_on, _BACKEND, last_error)
        return f"stopped: {stopped_by} did not answer ({last_error}); {report}"
    if stopped_by == _REPAIR:
        _park(carried_on, _REPAIR)
        return f"stopped for {stopped_by} after {cursor[0]}:{cursor[1]}; {report}"
    if stopped_by is not None:
        await _enqueue(carried_on)
        _set_progress(state="queued")
        return f"stopped at {stopped_by} after {cursor[0]}:{cursor[1]}; {report}"

    async with background_connection() as db:
        remaining = await _missing(db, kinds)
    if remaining and (_rescan_wanted or point.pass_num == 1):
        # A round that was asked for is the first one for the record it was asked for.
        next_round = 1 if _rescan_wanted else point.pass_num + 1
        _rescan_wanted = False
        _backoff_step = 0
        # The round asks again for every record this one passed over, and counts its own.
        await _enqueue({**_payload(kinds[0], 0, next_round, "rescan"), "failed": 0})
        _set_progress(state="queued", cursor_kind=kinds[0], cursor_after_id=0)
        return f"round {point.pass_num} done with {remaining} records still without a vector, going round again; {report}"
    # A round still asked for is not forgotten here, although no record was left when
    # they were counted: a caller may have asked during the count, about a record it did
    # not see. The queue looks again once this run's row is gone (after_run).
    _set_progress(state="idle", cursor_kind=None, cursor_after_id=0)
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
    away, and ``idle`` otherwise. ``repair_busy`` is whether such a repair is running.
    """
    kinds = _target_kinds()
    async with connection() as db:
        remaining = await _missing(db, kinds)
        pending = await _pending(db)
    if vector._embedding_client is None or tasks._task_queue is None:
        reported = "disabled"
    elif _parked_for == "backend":
        reported = "paused_backend"
    elif _parked_for == "repair" or _claimed:
        reported = "queued"
    elif pending:
        reported = "running" if progress.state == "running" else "queued"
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
        "repair_busy": _repairs > 0,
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
