"""Background task queue (Phase 5: crash-recoverable async processing).

Ported from KS2.1 (ai_karin) MemoryWorker — adapted from Rust/tokio to Python/asyncio.

Holds the module-level `_task_queue` singleton, set by `server.main()` at startup.
"""

import asyncio
import json
import logging

from cpersona import session
from cpersona.config import TASK_MAX_RETRIES, TASK_RETRY_DELAY
from cpersona.database import connection, transaction
from cpersona.isolation import isolation_where

logger = logging.getLogger(__name__)


#: Ids per reconcile statement. The same 500 the other id lists in this package
#: use, which stays well under SQLite's bound-variable ceiling (999 on older
#: builds) with room for anything riding along.
_RECONCILE_READ_CHUNK = 500


class MemoryTaskQueue:
    """DB-persisted background task queue with crash recovery.

    Tasks (update_profile, archive_episode) are serialized to SQLite on enqueue,
    processed asynchronously in FIFO order, and deleted on success.
    On startup, any pending tasks from a previous crash are automatically recovered.
    """

    #: task_id -> the session_key that enqueued it. In-process only: the queue row
    #: carries no session column (adding one is a schema change and a retention
    #: question, deliberately out of scope), so attribution lives beside the queue
    #: object that owns the row. Bounded because the key space is client-supplied
    #: and the map must not outlive the rows it describes — every delete/complete
    #: path drops its entry, and the cap is the backstop for a path that does not.
    #:
    #: A row that survives a process restart loses its attribution and falls back
    #: to TRANSPORT_KEY. That is correct rather than lossy: a restart ends every
    #: session, so no key from the previous process still names a live caller, and
    #: the shared bucket is the honest place for work nobody is left to own.
    _MAX_ATTRIBUTED_TASKS = 4096

    def __init__(self):
        self._event = asyncio.Event()
        self._running = False
        self._task: asyncio.Task | None = None
        self._task_sessions: dict[int, str] = {}

    async def start(self):
        """Start the background processing loop."""
        self._running = True
        self._task = asyncio.create_task(self._loop())
        # Without a done-callback an unhandled exception in _loop dies silently
        # (the exception is only surfaced when the Task is GC'd) — the queue
        # would appear alive while no longer draining (bug-005).
        self._task.add_done_callback(self._on_loop_done)
        self._event.set()
        logger.info("MemoryTaskQueue: started (max_retries=%d, retry_delay=%ds)", TASK_MAX_RETRIES, TASK_RETRY_DELAY)

    @staticmethod
    def _on_loop_done(task: asyncio.Task):
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("MemoryTaskQueue: processing loop exited abnormally: %s", exc, exc_info=exc)

    async def stop(self):
        """Stop the background loop gracefully."""
        self._running = False
        self._event.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except asyncio.TimeoutError:
                self._task.cancel()
                logger.warning("MemoryTaskQueue: forced shutdown after timeout")

    async def enqueue(
        self,
        task_type: str,
        agent_id: str,
        payload: list[dict],
        session_key: str = session.TRANSPORT_KEY,
    ) -> int:
        """Enqueue a task. Returns task ID.

        ``session_key`` is the ALREADY-RESOLVED key of the caller that enqueued the
        work, recorded so the drain can consult the right pause (see ``_drain``).
        It defaults to the shared bucket, which is what an unattributed enqueue
        means and what every caller got before the parameter existed.
        """
        # bug-042/043: transaction() serialises write+commit on the shared connection
        # so this enqueue cannot flush a concurrent import/merge's partial transaction.
        async with transaction() as db:
            cursor = await db.execute(
                "INSERT INTO pending_memory_tasks (task_type, agent_id, payload) VALUES (?, ?, ?)",
                (task_type, agent_id, json.dumps(payload)),
            )
        task_id = cursor.lastrowid
        self._remember_session(task_id, session_key)
        logger.info("MemoryTaskQueue: enqueued %s for agent %s (task_id=%d)", task_type, agent_id, task_id)
        self._event.set()
        return task_id

    def wake(self) -> None:
        """Look at the queue again, for rows that were passed over (:meth:`_fetch_next`)."""
        self._event.set()

    def _remember_session(self, task_id: int, session_key: str) -> None:
        """Attribute a queued row to the session that enqueued it (bounded)."""
        if session_key == session.TRANSPORT_KEY:
            # The fallback is what an absent entry already means, so storing it
            # would spend the cap to record nothing.
            self._forget_session(task_id)
            return
        if task_id not in self._task_sessions and len(self._task_sessions) >= self._MAX_ATTRIBUTED_TASKS:
            # Oldest task id first: the queue is FIFO, so the lowest id is the row
            # closest to being drained (and to dropping its entry anyway).
            del self._task_sessions[min(self._task_sessions)]
        self._task_sessions[task_id] = session_key

    def _forget_session(self, task_id: int) -> None:
        """Drop a row's attribution, on the paths this queue owns.

        Those are not the only ways a row goes away, which is what
        :meth:`_forget_vanished_rows` is for.
        """
        self._task_sessions.pop(task_id, None)

    async def _forget_vanished_rows(self) -> None:
        """Drop attributions whose queue rows are gone (bug-270).

        Rows disappear underneath this queue as well as through it: agent-data
        deletion, a move-mode merge and the stale-queue repair each delete from
        ``pending_memory_tasks`` without going through the queue at all, and the
        drain already knows it (the archive_episode block reads its own DELETE's
        rowcount for exactly that reason). Calling _forget_session from those three
        sites would be correct only until the fourth one is written, and would make
        a health probe and two admin handlers reach into in-process queue state to
        do it. Reconciling against the rows that exist covers any path, including
        ones not yet written.

        The query is bounded by the attribution cap, not by the queue: it asks only
        about ids this map holds. Ids attributed after the snapshot are not in it,
        so a row enqueued while this runs cannot be forgotten by it.
        """
        held = list(self._task_sessions)
        if not held:
            return
        # bug-366: one host parameter per held attribution, against a map capped at
        # 4096 -- four times SQLite's older 999-variable ceiling, which every other
        # id list in this package is deliberately split at. Measured by lowering the
        # limit on the connection the queue actually uses: at 4096 attributions the
        # statement raised too-many-SQL-variables and left every attribution in
        # place, and the drain's own handler swallows it, so on a host with the
        # older ceiling the reconcile never ran again for as long as the map stayed
        # large. Splitting here is what stops the map's cap from being a
        # statement-width decision.
        live: set[int] = set()
        async with connection() as db:
            for start in range(0, len(held), _RECONCILE_READ_CHUNK):
                chunk = held[start : start + _RECONCILE_READ_CHUNK]
                rows = await db.execute_fetchall(
                    "SELECT id FROM pending_memory_tasks WHERE id IN "
                    f"({','.join('?' * len(chunk))})",
                    chunk,
                )
                live.update(row[0] for row in rows)
        for task_id in held:
            if task_id not in live:
                self._forget_session(task_id)

    def _session_for(self, task_id: int) -> str:
        """The key whose pause governs this row; the shared bucket if unattributed."""
        return self._task_sessions.get(task_id, session.TRANSPORT_KEY)

    async def get_status(self) -> dict:
        """Get queue status for monitoring."""
        # Queue depth is a global system resource, not agent-partitioned — the typed
        # no-filter helper call replaces the old waiver comment.
        iso = isolation_where(agent_id=None)
        async with connection() as db:
            rows = await db.execute_fetchall(f"SELECT COUNT(*) FROM pending_memory_tasks{iso.where}")
        pending = rows[0][0] if rows else 0
        return {
            "enabled": True,
            "pending": pending,
            "max_retries": TASK_MAX_RETRIES,
            "retry_delay": TASK_RETRY_DELAY,
        }

    async def _loop(self):
        """Main processing loop — waits for signal, drains all pending tasks."""
        # Lazy module-import to break circular dependency: handler modules import
        # `tasks` (this module) for _task_queue access, while _loop dispatches
        # back into the handlers. Attribute access via module ensures runtime
        # patching of admin_handlers.do_update_profile / memory_handlers.do_archive_episode
        # propagates (preserves v2.4.10 monolith-era test patchability).
        from cpersona import admin_handlers
        from cpersona import memory_handlers
        from cpersona import nodes

        while self._running:
            await self._event.wait()
            self._event.clear()

            try:
                await self._drain(admin_handlers, memory_handlers, nodes)
            except Exception as e:
                # Never let an unexpected error (e.g. a transient DB fault in
                # _fetch_next) terminate the loop — that would silently stop all
                # future processing (bug-005). Log and wait for the next signal.
                logger.error("MemoryTaskQueue: drain aborted, re-arming: %s", e, exc_info=e)

    async def _drain(self, admin_handlers, memory_handlers, nodes=None):
        """Drain all currently-pending tasks in FIFO order."""
        # Lazy, for the reason _loop gives: nodes and blocks both import this module
        # for _task_queue. Both are resolved here, once (bug-488 -- blocks was imported
        # inside each of its branches). `nodes` stays a parameter so a caller can hand
        # in the module it patched.
        from cpersona import block_index, blocks, vector_backfill

        if nodes is None:
            from cpersona import nodes
        derived = {nodes.TASK_TYPE, blocks.TASK_TYPE, blocks.BACKFILL_TASK_TYPE}
        # The block index file is derived work as well: its retries wait behind
        # other work like the builds above (bug-463).
        derived.add(block_index.TASK_TYPE)
        # So is the fill of missing record vectors: it writes a vector beside a
        # record that already exists, so a pause has nothing to drop, and its
        # retries wait behind other work like the builds.
        derived.add(vector_backfill.TASK_TYPE)
        # What needs the embedding service for itself, and looks for a hold before it
        # asks anything: a hold that cuts one short is no failure of the task.
        embeds = {nodes.TASK_TYPE, blocks.TASK_TYPE, blocks.BACKFILL_TASK_TYPE}
        try:
            while self._running:
                task = await self._fetch_next()
                if task is None:
                    break

                task_id, task_type, agent_id, payload, retries = task
                # If the session re-enters no-persist after this task was
                # enqueued, drop it instead of writing late — the user's
                # ephemeral intent overrides queued work that pre-dates it.
                # WHOSE pause: the session that enqueued the row, not whichever one
                # happens to be paused while the worker runs. A parallel session's
                # pause must not discard work it never asked for, which is exactly
                # what a single global flag did.
                #
                # Derived work is not a queued write, so no pause drops it. The
                # backfill sweep and the block index build belong to no session:
                # they are queued keyless, so the shared bucket's pause deleted
                # them, and the sweep is queued once per process start. A node or
                # block build follows a record that was stored before the pause;
                # dropping it protects nothing and leaves that record without its
                # derived layers until an operator repairs it.
                task_session_key = self._session_for(task_id)
                if task_type not in derived and session.is_paused_for(task_session_key):
                    logger.info(
                        "MemoryTaskQueue: skipping task %d (%s) under no-persist mode",
                        task_id,
                        task_type,
                    )
                    await self._delete_task(task_id)
                    continue
                logger.info(
                    "MemoryTaskQueue: processing %s (task_id=%d, agent=%s, retry=%d/%d)",
                    task_type,
                    task_id,
                    agent_id,
                    retries,
                    TASK_MAX_RETRIES,
                )
                try:
                    if task_type == "update_profile":
                        # bug-090: a handler-returned failure dict is a FAILURE, not a
                        # success to delete-and-log-completed — route it into the retry
                        # path like a raise. (The upsert itself is idempotent, so the
                        # separate delete transaction below is redo-safe.)
                        # Same key the gate above consulted: the handler re-checks its
                        # own pause, and defaulting there would make it ask about the
                        # shared bucket instead of this row's session.
                        result = await admin_handlers.do_update_profile(
                            agent_id, payload, session_key=task_session_key
                        )
                        if isinstance(result, dict) and (result.get("error") or result.get("ok") is False):
                            raise RuntimeError(f"handler returned failure: {result.get('error') or result}")
                        await self._delete_task(task_id)
                    elif task_type == "archive_episode":
                        # bug-089: prepare (embedding HTTP) outside the lock, then run
                        # the episode INSERT and the task-row delete in ONE transaction.
                        # As two commits, a crash between them replayed the bare INSERT
                        # on the next boot and duplicated the episode; a failure of the
                        # delete alone had the same effect (at-least-once redo against a
                        # non-idempotent insert). A legacy history-only payload (no
                        # summary) raises here and lands in the retry/discard path below
                        # — visible, instead of a silent bogus "completed".
                        row = await memory_handlers._prepare_episode_row(agent_id, payload, summary="")
                        async with transaction() as db:
                            # bug-109: the task-row DELETE doubles as the claim token.
                            # rowcount 0 means the row vanished during the unlocked
                            # prepare window — a delete_agent_data / merge move wiped
                            # the agent (bug-093 purge) — so inserting now would
                            # resurrect data for a deleted agent. Delete-first makes
                            # the whole unit self-cancelling in that case.
                            cur = await db.execute(
                                "DELETE FROM pending_memory_tasks WHERE id = ?", (task_id,)
                            )
                            # The attribution is NOT dropped here. This block is a
                            # transaction: an insert that raises rolls the DELETE back and
                            # the task row survives to be retried — but a dict mutation
                            # does not roll back, so forgetting here would strand the
                            # retry in the shared keyless bucket. A session that armed a
                            # no-persist pause in the meantime would then have its episode
                            # written anyway. Dropping it belongs on the paths that end the
                            # task: the completion below, and _delete_task.
                            if cur.rowcount:
                                await memory_handlers._insert_episode_row(db, row)
                            else:
                                logger.info(
                                    "MemoryTaskQueue: task %d vanished during prepare "
                                    "(agent wiped) — skipping insert",
                                    task_id,
                                )
                    elif task_type == nodes.TASK_TYPE:
                        # Idempotent: build_nodes replaces a record's nodes whole and
                        # re-checks the parent's text inside its own transaction, so a
                        # crash between that commit and this delete only repeats a
                        # build that then finds the nodes current.
                        outcome = await nodes.build_nodes(payload)
                        logger.info("MemoryTaskQueue: task %d: %s", task_id, outcome)
                        await self._delete_task(task_id)
                    elif task_type == blocks.TASK_TYPE:
                        # Same shape and the same idempotence as the nodes above.
                        outcome = await blocks.build_blocks(payload)
                        logger.info("MemoryTaskQueue: task %d: %s", task_id, outcome)
                        await self._delete_task(task_id)
                        # A write of blocks is when the block index file falls
                        # behind; a no-op unless that file is turned on.
                        await block_index.queue_build_if_needed()
                    elif task_type == blocks.BACKFILL_TASK_TYPE:
                        # The sweep that gives an opted-in deployment the corpus it
                        # already had. It is bounded, and it queues its own
                        # continuation when a bound stops it — which lands here
                        # before this row is deleted, so two sweep rows exist for
                        # that moment. Harmless: they hold different cursors, and a
                        # sweep passes over a record whose blocks are current.
                        outcome = await blocks.backfill(payload)
                        logger.info("MemoryTaskQueue: task %d: %s", task_id, outcome)
                        await self._delete_task(task_id)
                        await block_index.queue_build_if_needed()
                    elif task_type == block_index.TASK_TYPE:
                        # The block index file (docs/BLOCK_CANDIDATES_CONTRACT.md §3).
                        # Idempotent: a build replaces the file whole, and one that
                        # runs twice writes the same bytes.
                        outcome = await block_index.build_task(payload)
                        logger.info("MemoryTaskQueue: task %d: %s", task_id, outcome)
                        await self._delete_task(task_id)
                    elif task_type == vector_backfill.TASK_TYPE:
                        # The fill of missing record vectors. Bounded like the block
                        # sweep, and it queues its own continuation the same way. A
                        # run that stops for an absent backend or for a repair returns
                        # normally and keeps its cursor in memory instead, so its row
                        # is deleted here rather than retried and discarded.
                        outcome = await vector_backfill.backfill(payload)
                        logger.info("MemoryTaskQueue: task %d: %s", task_id, outcome)
                        await self._delete_task(task_id)
                        # A caller that found this row while the run was ending asked
                        # it for one more round and queued nothing; with the row gone,
                        # that sweep is queued now.
                        await vector_backfill.after_run()
                    else:
                        logger.error("MemoryTaskQueue: unknown task type %s, discarding", task_type)
                        await self._delete_task(task_id)

                    self._forget_session(task_id)
                    logger.info("MemoryTaskQueue: completed %s (task_id=%d)", task_type, task_id)
                except Exception as e:
                    if task_type in embeds and vector_backfill.awaits_start():
                        logger.info(
                            "MemoryTaskQueue: task %d (%s) waits until the embedding service is started again",
                            task_id,
                            task_type,
                        )
                        continue
                    logger.error("MemoryTaskQueue: task %d (%s) failed: %s", task_id, task_type, e)
                    if retries + 1 >= TASK_MAX_RETRIES:
                        logger.error("MemoryTaskQueue: task %d exceeded max retries, discarding", task_id)
                        await self._delete_task(task_id)
                        if task_type == vector_backfill.TASK_TYPE:
                            # A caller that found the row while the sweep was being
                            # retried asked it for one more round, as above. One new
                            # sweep per such request: a sweep that keeps failing with
                            # nobody asking is not queued again.
                            await vector_backfill.after_run()
                    elif task_type in derived and await self._other_work_waits(task_id, derived):
                        # bug-463: a derived build retried in place held every task behind
                        # it -- profile updates and episode archives included -- for the
                        # retry delay, about 90 s per failing build through an embedding
                        # outage. With such work waiting, the build goes to the back of
                        # the queue with its retry counted, and the waiting work runs.
                        # Builds waiting only behind other builds keep the delay: rotating
                        # among themselves would spend their retries in a second.
                        await self._requeue_at_tail(task_id)
                    else:
                        await self._increment_retry(task_id)
                        await asyncio.sleep(TASK_RETRY_DELAY)
        finally:
            # bug-277: on every way a pass can end, not only the one that ends by
            # finding the queue empty. The earlier placement rested on an aborted
            # pass being re-armed, but re-arming means the loop survived — it goes
            # back to waiting on the event, and with no later enqueue no further
            # pass ever runs. The map then keeps entries whose rows are gone, which
            # is the state bug-270 was fixed to prevent.
            #
            # Swallowed and logged rather than allowed to propagate, which is the
            # constraint the original placement was right about: a reconciliation
            # that raised in here would turn a drain that succeeded into a drain
            # that aborted.
            try:
                await self._forget_vanished_rows()
            except Exception as e:
                logger.warning(
                    "MemoryTaskQueue: attribution reconcile failed, entries may be stale: %s",
                    e,
                )

    async def _fetch_next(self) -> tuple | None:
        """The oldest task to run now; None when there is none.

        A node build is passed over while the user keeps the local embedding service
        stopped, and stays queued: its row is what remembers, across a restart too, that
        the record is still to be measured. The start wakes the queue for it
        (``vector_backfill._after_start``). A block build needs no such row, as a sweep
        finds what it left out.
        """
        from cpersona import nodes, vector_backfill  # as in _drain

        # The queue is a global FIFO by design — typed no-filter helper (the
        # structural gate's sanctioned spelling for a deliberate global scan).
        iso_all = isolation_where(agent_id=None)
        passed_over = ""
        while True:
            async with connection() as db:
                rows = await db.execute_fetchall(
                    "SELECT id, task_type, agent_id, payload, retries FROM pending_memory_tasks"
                    f" WHERE task_type != ?{iso_all.and_clause} ORDER BY id ASC LIMIT 1",
                    (passed_over, *iso_all.params),
                )
            if not rows:
                return None
            task_id, task_type, agent_id, payload_json, retries = rows[0]
            if task_type == nodes.TASK_TYPE and vector_backfill.awaits_start():
                passed_over = task_type
                continue
            try:
                payload = json.loads(payload_json)
            except (ValueError, TypeError) as e:
                # A single malformed payload row must not wedge the queue: the
                # head row would re-raise on every drain (including after
                # restart) and stall all following tasks forever (bug-005).
                # Discard the poison row and advance to the next one instead.
                logger.error(
                    "MemoryTaskQueue: task %d (%s) has an unparseable payload, discarding: %s",
                    task_id,
                    task_type,
                    e,
                )
                await self._delete_task(task_id)
                continue
            return (task_id, task_type, agent_id, payload, retries)

    async def _delete_task(self, task_id: int):
        # bug-042/043: transaction() serialises write+commit on the shared connection.
        async with transaction() as db:
            await db.execute("DELETE FROM pending_memory_tasks WHERE id = ?", (task_id,))
        # The row is gone, so its attribution has nothing left to describe.
        self._forget_session(task_id)

    async def _other_work_waits(self, task_id: int, derived: set[str]) -> bool:
        """Whether a task that is not a derived build is queued besides ``task_id``."""
        iso_all = isolation_where(agent_id=None)
        marks = ",".join("?" for _ in derived)
        async with connection() as db:
            rows = await db.execute_fetchall(
                f"SELECT 1 FROM pending_memory_tasks WHERE id != ? AND task_type NOT IN ({marks})"
                f"{iso_all.and_clause} LIMIT 1",
                (task_id, *derived, *iso_all.params),
            )
        return bool(rows)

    async def _requeue_at_tail(self, task_id: int) -> None:
        """Move a row behind every other queued row, counting the retry.

        The row keeps its payload, its type and its retry count plus one; only its
        place changes, by taking the next id. Its session attribution moves with it,
        so the pause that governed it still does.

        The row may be gone already: agent-data deletion, a move-mode merge and the
        stale-queue repair delete queue rows without going through the queue. Then
        nothing moved, and the tail row is some other task; its id is never read
        as this one's, or this row's session would govern that task.
        """
        # The queue is one global FIFO, so the tail is read across every agent.
        iso_all = isolation_where(agent_id=None)
        async with transaction() as db:
            cursor = await db.execute(
                "UPDATE pending_memory_tasks SET retries = retries + 1, "
                "id = (SELECT MAX(id) + 1 FROM pending_memory_tasks) WHERE id = ?",
                (task_id,),
            )
            moved = cursor.rowcount > 0
            rows = await db.execute_fetchall(
                f"SELECT MAX(id) FROM pending_memory_tasks{iso_all.where}", iso_all.params
            )
        new_id = rows[0][0]
        key = self._task_sessions.pop(task_id, None)
        if moved and key is not None and new_id is not None:
            self._remember_session(new_id, key)

    async def _increment_retry(self, task_id: int):
        # bug-042/043: transaction() serialises write+commit on the shared connection.
        async with transaction() as db:
            await db.execute(
                "UPDATE pending_memory_tasks SET retries = retries + 1 WHERE id = ?",
                (task_id,),
            )


_task_queue: MemoryTaskQueue | None = None
