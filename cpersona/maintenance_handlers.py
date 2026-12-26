"""Maintenance and deep-check handlers for CPersona.

Tools: do_check_health / do_deep_check — thin dispatch wrappers over the
check registry in ``cpersona.checks`` (v2.4.37). The registry is the single
implementation shared by the MCP tools, the pytest fixtures, and the
``python -m cpersona.checkup`` CLI; check semantics, severities and fix
behaviour live there, response envelopes live here.
"""

import contextlib
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from cpersona import __version__
from cpersona import acl
from cpersona import checks as checks_registry
from cpersona import config
from cpersona import findings as findings_seam
from cpersona import generation
from cpersona import recall_log
from cpersona import session
from cpersona import update_check
from cpersona import vector
from cpersona import vector_backfill
from cpersona.database import background_connection, connection, transaction
from cpersona.isolation import isolation_where
from cpersona.session import resolve_session_key
from cpersona.utils import error_response

logger = logging.getLogger(__name__)

# Rows per remote /remove or /index request, the width the other bulk remote posts use.
_REMOTE_SYNC_CHUNK = 128

# The two NULL-embedding checks and the table each one repairs.
_NULL_EMBEDDING_TABLES = (("null_embedding", "memories"), ("null_episode_embedding", "episodes"))


def _final_states(effects: list) -> dict[tuple[str, int], str | None]:
    """Each row's state after a committed repair run: its new text, or None when deleted.

    ``effects`` is what the repairs recorded in ``checks.repair_effects``, in the
    order they wrote it, so the last entry for a row is the one that holds.
    """
    final: dict[tuple[str, int], str | None] = {}
    for owner, row_id, text in effects:
        final[(owner, row_id)] = text
    return final


async def _after_repairs_commit(effects: list, session_key: str) -> None:
    """What a committed repair run still owes for the rows it deleted and rewrote.

    The remote index is told about both when remote search is armed (bug-539). A
    rewritten row also gets its node and block builds queued, under the caller's
    session (bug-782): the content triggers dropped the sets built from the old
    text, as they do for update_memory, which queues the new ones the same way.
    """
    if not effects:
        return
    if checks_registry._remote_vector_arm_armed():
        await _sync_remote_index(effects)
    from cpersona.admin_handlers import _queue_derived_builds

    rewritten: dict[str, list[dict]] = {}
    for (owner, row_id), text in _final_states(effects).items():
        if text is not None:
            rewritten.setdefault(owner, []).append({"id": f"mem:{row_id}", "text": text})
    for owner, items in rewritten.items():
        await _queue_derived_builds(owner, items, session_key)


async def _sync_remote_index(effects: list) -> None:
    """Post a committed repair run's deletes and rewrites to the remote index (bug-539).

    Posted through the same helper the delete and update handlers use, so a refusal
    or a connection failure is non-fatal and said once at WARNING, as there.

    bug-779: a post that runs out the index deadline ends the sync. Every post goes
    to the one service, so asking it for the next chunk would spend the same
    deadline again for each remaining chunk of every namespace, as the merge's
    removals stop after a timeout. A refusal or a refused connection answers at
    once, so those keep going.
    """
    from cpersona.admin_handlers import _post_remote_side_effect

    by_namespace: dict[str, tuple[list, list]] = {}
    for (owner, row_id), text in _final_states(effects).items():
        removed, indexed = by_namespace.setdefault(f"cpersona:{owner}", ([], []))
        if text is None:
            removed.append(f"mem:{row_id}")
        else:
            indexed.append({"id": f"mem:{row_id}", "text": text})
    # (route, payload, action, namespace, rows) for each post, in the order they go.
    posts: list[tuple[str, dict, str, str, int]] = []
    for namespace, (removed, indexed) in by_namespace.items():
        for start in range(0, len(removed), _REMOTE_SYNC_CHUNK):
            chunk = removed[start : start + _REMOTE_SYNC_CHUNK]
            posts.append(("remove", {"namespace": namespace, "ids": chunk}, "removal", namespace, len(chunk)))
        for start in range(0, len(indexed), _REMOTE_SYNC_CHUNK):
            chunk = indexed[start : start + _REMOTE_SYNC_CHUNK]
            posts.append(("index", {"namespace": namespace, "items": chunk}, "update", namespace, len(chunk)))
    for n, (route, payload, action, namespace, _rows) in enumerate(posts):
        timed_out = await _post_remote_side_effect(route, payload, action=action, namespace=namespace)
        if timed_out:
            skipped = sum(post[4] for post in posts[n + 1 :])
            if skipped:
                logger.warning(
                    "Skipped the remaining remote index posts after a timeout; %d more repaired "
                    "row(s) stay out of step with the remote index",
                    skipped,
                )
            break


@dataclass
class _Repairs:
    """What the committed repairs of one check_health run found and wrote."""

    issues: list = field(default_factory=list)
    noted: dict = field(default_factory=dict)  # check -> its entries of checks.repair_effects


#: Where a finding of a fix run says what its repair did, in the order they are asked.
_OUTCOMES = ("fixed", "rebuilt", "re_embedded", "normalized", "mapped", "built")


def _repaired(issue: dict) -> int:
    """How much the repair behind a fix run's finding put right.

    A repair that reports no outcome of its own ran in the transaction that committed,
    so it wrote what it had declared it could (``repairable``).
    """
    if not checks_registry.is_fix_capable(issue["check"]):
        return 0
    for key in _OUTCOMES:
        if key in issue:
            return int(issue[key])
    return issue.get("repairable") or 0


def _record_repairs(agent_id: str, repairs: _Repairs) -> None:
    """Tell the history what a run repaired: for each agent whose records a repair named,
    and for the rest (a time, a source, a file: repairs that only count) under the
    agent the run was for."""
    checks: dict[str, Counter] = defaultdict(Counter)
    refs: dict[str, dict] = defaultdict(dict)
    for check, effects in repairs.noted.items():
        for owner, row_id, _text in effects:
            checks[owner][check] += 1
            refs[owner][f"mem:{row_id}"] = None
    uncounted: Counter = Counter()
    for issue in repairs.issues:
        if issue["check"] not in repairs.noted:
            uncounted[issue["check"]] += _repaired(issue)
    if uncounted.total():
        checks[agent_id] += uncounted
    for owner, counts in checks.items():
        named = refs.get(owner, {})
        rest = uncounted.total() if owner == agent_id else 0
        recall_log.changed(owner, named, n=len(named) + rest, checks=counts)


async def do_check_health(
    agent_id: str = "", fix: bool = False, checks: list | None = None, session_key: str = ""
) -> dict:
    """Check and optionally fix memory database health issues.

    Runs the full check registry (or the subset named in ``checks``); every
    issue carries ``severity`` (critical / warn / info) and ``check``. The
    ``severity_summary`` counts feed the checkup CLI's gate exit code.

    A fix run that fills missing vectors holds the background fill of vectors off
    for as long as it runs (``vector_backfill.repairing``): it embeds the rows it is
    about to fill before it takes the write lock, and the fill would otherwise embed
    the same rows beside it. Any fix run counts as a repair while it runs
    (``vector_backfill.repair_running``), and whether it answers or raises, the fill goes
    on with what it left without a vector (:func:`_fill_the_rest`).
    """
    repairs = _Repairs()
    if not fix:
        return await _check_health(agent_id, fix, checks, session_key, repairs)
    selected = checks or checks_registry.HEALTH_CHECK_NAMES
    with vector_backfill.repair_running():
        try:
            if any(check in selected for check, _ in _NULL_EMBEDDING_TABLES):
                async with vector_backfill.repairing():
                    return await _check_health(agent_id, fix, checks, session_key, repairs)
            return await _check_health(agent_id, fix, checks, session_key, repairs)
        except Exception:
            # The step that raised was undone; one before it, committed, may have cleared
            # vectors. A paused session's run repaired nothing, so it owes no fill.
            if not session.is_paused_for(resolve_session_key(session_key)[0]):
                await _fill_the_rest()
            raise
        finally:
            # Also of a run that raised: what it had committed by then stays.
            _record_repairs(agent_id, repairs)


async def _fill_the_rest() -> None:
    """Leave what a repair left without a vector to the background fill, unless the
    repair's caller said not to."""
    if vector_backfill.REPAIR_CONTINUES.get():
        await vector_backfill.queue_vector_backfill("repair")


async def _check_health(
    agent_id: str, fix: bool, checks: list | None, session_key: str, repairs: _Repairs
) -> dict:
    """The body of :func:`do_check_health`. ``repairs`` is given what it committed."""
    # bug-230: an unrecognised name selects NOTHING, so the run used to answer
    # status='healthy' with an empty issues list after executing zero checks —
    # a typo ('empty_contnet') read as a clean bill of health, and the response
    # carried no record of what actually ran. Reject the call instead, and echo
    # `checks_run` the way deep_check does so a caller can always tell.
    unknown = [name for name in (checks or []) if name not in checks_registry.HEALTH_CHECK_NAMES]
    if unknown:
        return error_response(
            f"unknown check name(s): {', '.join(unknown)}. Valid names: "
            f"{', '.join(checks_registry.HEALTH_CHECK_NAMES)}",
            unknown_checks=unknown,
            valid_checks=list(checks_registry.HEALTH_CHECK_NAMES),
            # bug-363: the one path the sentence was written for was the one
            # path without the field — a caller following the documented
            # contract either raised on the missing key or recorded an empty
            # run, indistinguishable from a subset that legitimately executed
            # nothing. Nothing ran here, and saying so is both true and what
            # the description promises.
            checks_run=[],
        )
    # bug-382: the runner deduplicates into a set, so echoing the caller's list
    # verbatim reported a repeated name as two runs of one execution -- the echoed
    # list disagreed with the counts printed beside it. dict.fromkeys keeps the
    # caller's order while collapsing the repeat, so the list and the counts
    # describe the same run.
    checks_run = (
        list(dict.fromkeys(checks)) if checks else list(checks_registry.HEALTH_CHECK_NAMES)
    )
    # bug-962: the two whole-store scans read every agent's rows whatever agent the
    # call names, and the FTS integrity-check takes the database's write lock for as
    # long as it reads both indexes, so a connection granted one agent could stop
    # every other agent's writes by asking for its own health. They run only for a
    # connection that may read every agent, as get_session_findings demands; any
    # other connection gets the rest of the run and is told which checks it did not
    # get. Withheld here, before anything is split or re-run, so no later phase of
    # this run (the unlocked scan, the locked run, the residual re-run) reaches them.
    checks_withheld = []
    if not acl.caller_holds_every_agent(acl.PERM_READ):
        checks_withheld = [name for name in checks_run if name in checks_registry.WHOLE_DB_SCAN_CHECKS]
        checks_run = [name for name in checks_run if name not in checks_registry.WHOLE_DB_SCAN_CHECKS]

    # Under no-persist, downgrade fix=True to fix=False so the diagnostic
    # still runs but no rows are mutated. Clear no-persist and re-run to repair.
    key, _declared = resolve_session_key(session_key)
    repairs_skipped = bool(fix and session.is_paused_for(key))
    if repairs_skipped:
        fix = False

    # bug-072: pre-compute the null-embedding re-embeddings OUTSIDE the write seam. Those
    # two checks do up to ~1000 sequential embedding HTTP calls; holding the shared write
    # lock across them stalled every other writer — do_store, the queue drain,
    # import/merge — for the entire re-embed. The transaction below covers only the DB
    # writes+commit; the network I/O happens here, unlocked.
    # bug-083: the dimension probe embed rides in the same unlocked phase (as
    # embedding_cache["expected_dim"]) so check_embedding_dimension no longer embeds
    # under the lock either.
    # The embedding_model check compares stored labels with the backend's identity.
    # Learned here, unlocked, so the check reads it without a request under the lock.
    if "embedding_model" in checks_run:
        await generation.refresh()

    # The NULL-embedding repair embeds and writes only the tables whose check the caller
    # selected. `checks` runs a subset, and a run scoped to one unrelated check used to
    # send up to REEMBED_ROW_CAP rows per table to the backend (twice, with the second
    # pass below) and write their vectors without a word in its issues.
    reembed_tables = [table for check, table in _NULL_EMBEDDING_TABLES if check in checks_run]

    embedding_cache = None
    backend_answered = False
    if fix:
        # The probe goes first so the prefetch can act on it: a probe that reached the
        # backend and got a vector back outranks a fault latched earlier, and without it
        # the prefetch skipped every NULL row of a backend that had just been restarted.
        expected_dim, reached_backend = await checks_registry.probe_embedding_dim()
        backend_answered = bool(reached_backend and expected_dim)
        if reembed_tables:
            async with connection() as db:
                embedding_cache = await checks_registry.prefetch_null_embeddings(
                    db,
                    agent_id,
                    caps={table: checks_registry.REEMBED_ROW_CAP for table in reembed_tables},
                    backend_answered=backend_answered,
                )
        else:
            embedding_cache = {"memories": {}, "episodes": {}}
        embedding_cache["expected_dim"] = expected_dim
        # bug-248: the dimension and the liveness it used to imply are separate facts. A
        # probe served from the embedding client's cache returns the right dimension
        # without a request leaving the process, so check_embedding_backend reads this
        # flag rather than the presence of a number before it says "connected".
        embedding_cache["dim_probe_reached_backend"] = reached_backend
        if "missing_nodes" in checks_run:
            # Divided and embedded here, unlocked; the runner only writes (see
            # checks.prefetch_missing_nodes).
            embedding_cache["nodes"] = await checks_registry.prefetch_missing_nodes(agent_id)
        if "missing_blocks" in checks_run:
            # Divided and embedded here, unlocked, for the same reason as the nodes.
            embedding_cache["blocks"] = await checks_registry.prefetch_missing_blocks(agent_id)

    # bug-254: the REPORT-ONLY whole-database scan leaves the write seam for the
    # same reason the embedding round-trips did. check_sqlite_integrity runs
    # PRAGMA quick_check over the whole file — O(database), fix_capable=False,
    # it can never write — yet under fix=True it executed inside transaction(),
    # so every other writer — do_store, the queue drain, import/merge — waited
    # on a scan that could not have needed the lock.
    #
    # check_fts_integrity, the other whole-database scan, deliberately STAYS in
    # the locked run: it is fix-capable, and its detection must be atomic with
    # its repair. Deciding "needs no repair" from an unlocked pre-scan opens a
    # window the fix run itself then falls into — the content-rewriting repairs
    # (memory_annotation, oversized_content, ...) run before fts_integrity in
    # registry order, and on a database whose FTS triggers are missing they
    # CREATE the drift after a clean pre-scan said there was nothing to repair;
    # the corruption would then be counted by the residual severity re-run but
    # repaired by nothing and named by no issue. One always-locked scan is the
    # price of never shipping that contradiction.
    scan_issues: list[dict] = []
    locked_checks = checks_run
    post_commit_names: list[str] = []
    if fix:
        scan_names = [
            n
            for n in checks_run
            if n in checks_registry.WHOLE_DB_SCAN_CHECKS and not checks_registry.is_fix_capable(n)
        ]
        if scan_names:
            async with connection() as db:
                scan_issues, _ = await checks_registry.run_health_checks(
                    db, agent_id=agent_id, fix=False, checks=scan_names
                )
            locked_checks = [n for n in checks_run if n not in scan_names]
        # bug-550: a repair that builds a file from the whole store leaves the locked
        # run too, for the reason the scan above does, and runs after the commit
        # below (see there).
        post_commit_names = [n for n in checks_run if n in checks_registry.POST_COMMIT_REPAIRS]
        locked_checks = [n for n in locked_checks if n not in post_commit_names]

    # bug-042/043: a fix run's writes + commit are serialised by transaction() so a
    # concurrent import/merge cannot flush check_health's partial repairs (and vice
    # versa). The read-only (fix=False) path goes through the plain read seam.
    issues: list[dict] = []
    # Same key order run_health_checks emits, so a caller reading the serialised
    # response sees one shape whichever branch produced it.
    severity_summary = {"critical": 0, "warn": 0, "info": 0}
    # Empty only when every requested check was a scan already settled above; an
    # empty `checks` list means "everything" to run_health_checks, so this must
    # not reach it as one.
    if locked_checks:
        # bug-539 / bug-782: the repairs record the rows they delete or rewrite, and
        # what that owes is done after the commit -- never under the write lock, and
        # never for a run that rolled back.
        effects = [] if fix else None
        noted: dict[str, list] = {}
        token = checks_registry.repair_effects.set(effects)
        try:
            async with (transaction() if fix else connection()) as db:
                issues, severity_summary = await checks_registry.run_health_checks(
                    db, agent_id=agent_id, fix=fix, checks=locked_checks, embedding_cache=embedding_cache,
                    noted=noted,
                )
        finally:
            checks_registry.repair_effects.reset(token)
        if fix:
            repairs.issues += issues
            repairs.noted = noted
        await _after_repairs_commit(effects, key)
    if scan_issues:
        # Registry order, as if one run had produced them. The scan findings are
        # NOT added to severity_summary here: the split only happens under
        # fix=True, and the residual re-run below unconditionally rebinds the
        # summary before anything can observe it — a report-only finding is by
        # definition still true then, so the residual count includes it.
        issues = checks_registry.merge_issues(issues, scan_issues)

    # bug-083 second pass: rows NULLed DURING the locked run (embedding_dimension NULLs
    # mismatched blobs; memory_annotation / discord_mention / oversized_content rewrite
    # content and NULL the embedding) are absent from the round-1 prefetch, and the
    # locked re-embed deliberately no longer live-embeds on a cache miss. Repair them
    # here: embed the CURRENT (post-rewrite) text outside the write seam, then write
    # under a short transaction with the text revalidated inside the UPDATE itself
    # (bug-077), so a single fix run still converges without ever holding the lock
    # across HTTP.
    #
    # Only the selected tables, and only what the locked run left of the per-run cap:
    # a fresh REEMBED_ROW_CAP here doubled the documented bound on a large backlog. What
    # this pass writes is added to the finding's `re_embedded`, which is the repair's
    # reported outcome; left out, these writes were reported nowhere.
    if fix and vector._embedding_client and reembed_tables:
        findings_by_table = {
            table: next((i for i in issues if i.get("check") == check), None)
            for check, table in _NULL_EMBEDDING_TABLES
            if table in reembed_tables
        }
        caps = {
            table: max(0, checks_registry.REEMBED_ROW_CAP - ((finding or {}).get("re_embedded") or 0))
            for table, finding in findings_by_table.items()
        }
        async with connection() as db:
            second_pass = await checks_registry.prefetch_null_embeddings(
                db, agent_id, caps=caps, backend_answered=backend_answered
            )
        if second_pass["memories"] or second_pass["episodes"]:
            async with transaction() as db:
                for table, finding in findings_by_table.items():
                    if not second_pass[table]:
                        continue
                    applied = await checks_registry.apply_embedding_cache(
                        db, {"label": second_pass.get("label", ""), table: second_pass[table]}
                    )
                    if finding is not None and "re_embedded" in finding:
                        finding["re_embedded"] += applied
        # The finding's `remaining` was counted inside the locked run, before this
        # pass wrote; counted again now that it has.
        async with connection() as db:
            for table, finding in findings_by_table.items():
                if finding is not None and "remaining" in finding:
                    finding["remaining"] = await checks_registry.null_embedding_count(db, table, agent_id)

    # bug-550: the coarse index's repair reads every embedded record to build a file
    # and writes no row. Inside the locked run it held the write lock for that
    # whole read, stalling every writer in every process on the file, and it
    # published a file built from rows the run had not committed, which a rollback
    # then put back without the file knowing. It runs here instead, after every
    # write above has committed, with no lock held: detected on the committed rows,
    # then built on a snapshot of its own with the change log turned on first.
    if post_commit_names:
        async with connection() as db:
            post_issues, _ = await checks_registry.run_health_checks(
                db, agent_id=agent_id, fix=True, checks=post_commit_names, after_commit=True
            )
        repairs.issues += post_issues
        issues = checks_registry.merge_issues(issues, post_issues)

    # bug-059: after a fix run, re-derive status/severity_summary from the RESIDUAL
    # state (read-only, post-commit) rather than from the issues that were FOUND.
    # Runners are inconsistent about stamping issue['fixed'] (schema_object_drift
    # does, stale_pending_tasks deletes without a marker), so filtering on 'fixed'
    # is unreliable; a fix=False re-run reports true residual uniformly, so a clean
    # auto-repair is no longer reported as unhealthy (and the checkup CLI no longer
    # exits nonzero after a successful fix).
    # bug-225: only the SEVERITY comes from that residual run. Rebinding `issues`
    # to it as well discarded every field a runner emits only under fix=True —
    # `fixed` / `fix_error`, `mapped` / `unmapped` / `remaining` (bug-210's
    # non-convergence signal), `re_embedded`, `normalized` — so the MCP tool and
    # the checkup CLI, the only surfaces operators use, could not tell a failed
    # repair from one that was never attempted, nor a capped run from a converged
    # one. Tests that pin those fields call the runner directly and never saw it.
    #
    # bug-254: this re-run repeats the sqlite_integrity scan the unlocked
    # pre-phase already did, and that is not redundancy — the two answer
    # different questions. The pre-phase says what is broken going in; this one
    # says what is still true after the repairs committed, which is the only
    # thing the verdict may be derived from — including damage the fix run's own
    # writes introduced. Both copies run on the read seam; the locked copy of
    # this report-only scan is the one bug-254 removed. (fts_integrity is not
    # part of the split at all: detection and repair stay atomic under the lock,
    # see the dispatch above.)
    #
    # The residual run is handed this run's probe result and nothing else. Without it,
    # check_embedding_backend could see a dead backend only through a latched fault, and
    # one failed probe does not latch one: the issues listed the unreachable warn while
    # the verdict counted no warn and said healthy. The rest of the prefetch stays out:
    # the node and block scans were taken before the repairs, so they are not the residue.
    # The residue of the checks that ran, not of the caller's list: that list may
    # name a check withheld above (bug-962), and an empty list means every check to
    # run_health_checks, so a run left with nothing to re-run does not re-run.
    if fix and checks_run:
        residual_cache = {
            "expected_dim": embedding_cache["expected_dim"],
            "dim_probe_reached_backend": embedding_cache["dim_probe_reached_backend"],
        }
        async with connection() as db:
            _residual_issues, severity_summary = await checks_registry.run_health_checks(
                db, agent_id=agent_id, fix=False, checks=checks_run, embedding_cache=residual_cache
            )

    iso = isolation_where(agent_id=agent_id or None)
    async with connection() as db:
        total = (
            await db.execute_fetchall(
                f"SELECT COUNT(*) FROM memories{iso.where}", iso.params
            )
        )[0][0]

        try:
            page_info = await db.execute_fetchall("PRAGMA page_count")
            page_size_info = await db.execute_fetchall("PRAGMA page_size")
            db_size_bytes = page_info[0][0] * page_size_info[0][0]
        except Exception:
            db_size_bytes = 0

        # bug-058: scope episodes / profiles / pending_tasks to the requested agent
        # when agent_id is set, so every count under an unprefixed stats key is
        # consistent with `memories` (which is agent-scoped via `total`). Before this,
        # check_health(agent_id='A') returned agent-scoped memories but corpus-wide
        # episodes/profiles, so a dashboard reading stats.episodes saw every agent's
        # episodes. Empty agent_id keeps the corpus-wide totals.
        stats = {
            # bug-992: the file holds every agent's records, so its size is given to
            # the whole-store call only (the bug-062 rule, as for changes_since_build).
            **({"db_size_bytes": db_size_bytes} if not agent_id else {}),
            "memories": total,
            "episodes": (
                await db.execute_fetchall(
                    f"SELECT COUNT(*) FROM episodes{iso.where}", iso.params
                )
            )[0][0],
            "profiles": (
                await db.execute_fetchall(
                    f"SELECT COUNT(*) FROM profiles{iso.where}", iso.params
                )
            )[0][0],
            "pending_tasks": (
                await db.execute_fetchall(
                    f"SELECT COUNT(*) FROM pending_memory_tasks{iso.where}", iso.params
                )
            )[0][0],
            # Axis distributions are observations, not issues (rare != wrong).
            # bug-062: pass agent_id so a per-agent run does not leak other agents' buckets.
            "axes": await checks_registry.axis_distribution(db, agent_id),
        }
        if agent_id:
            stats["agent_memories"] = total
            stats["agent_episodes"] = (
                await db.execute_fetchall(
                    "SELECT COUNT(*) FROM episodes WHERE agent_id = ?", (agent_id,)
                )
            )[0][0]

    # 2.5.2b1: ``status`` is the only verdict. The legacy
    # ``healthy`` boolean was ``len(issues) == 0``, which reported False for an
    # info-only database — an observation, not a defect (the bug-009 lesson) —
    # while ``status`` already said 'healthy' for the same run. Two verdicts
    # disagreeing by construction is worse than one, and a caller wanting the
    # old meaning still has ``issues`` and ``severity_summary`` verbatim.
    #
    # bug-225: the two halves of a fix run's response answer different questions
    # and come from different runs. ``issues`` is what the FIX run did (its
    # fix-only fields intact); ``severity_summary`` / ``status`` are the RESIDUAL
    # verdict measured after the commit (bug-059), so a repaired database is not
    # reported unhealthy for the issues it just fixed. On a fix=False run the two
    # are the same run.
    # The one finding on this surface that is not about the database (2.5.11).
    # It reads the verdict the startup check left in memory — no fetch, no file,
    # no repair — so it costs a check_health run nothing and cannot fail one.
    # Appended after the residual re-run because it is not a residue of anything:
    # a fix run cannot install software, and re-deriving it would only invite the
    # summary and the issue list to disagree.
    #
    # Counted in severity_summary like every other issue, because a list whose
    # entries are not all counted makes both numbers unreadable. What that costs
    # is bounded and deliberate: `update_available` is info, which never moves
    # `status`; only a running version whose files were ALL withdrawn is warn, and
    # `degraded` is the honest verdict for a server running a release its
    # publisher retracted.
    # bug-1002: a whole-store call already demands read on every agent, so it keeps
    # the install command (the dashboard runs it with no principal).
    for issue in update_check.health_issues(whole_store=not agent_id):
        issues.append(issue)
        severity_summary[issue["severity"]] += 1

    if fix:
        # What a repair left without a vector -- past the per-run cap, cleared by a
        # repair of a vector's width, or behind a sweep's cursor -- and a sweep the
        # stale-queue repair deleted, are the background fill's to finish. Queued only
        # if some row has none; a sweep that exists goes round once more instead.
        # After the stats, which describe the store as the repair left it.
        await _fill_the_rest()

    result = {
        "total_memories": total,
        "issues": issues,
        "severity_summary": severity_summary,
        "status": checks_registry.health_status(severity_summary),
        "fixed": fix,
        "checks_run": checks_run,
        "stats": stats,
    }
    if repairs_skipped:
        result["repairs_skipped"] = True
        result["repairs_skip_reason"] = "no-persist mode active — fix downgraded to fix=False"
    if checks_withheld:
        result["checks_withheld"] = checks_withheld
        result["checks_withheld_reason"] = (
            "these checks read the whole store, every agent's rows included, so they run only "
            "for a connection that may read every agent; this connection's grants name fewer"
        )
    return result


_REPAIR_KEYS = frozenset({"checks", "dry_run", "continue_backfill"})


def read_repair(payload) -> tuple[dict | None, str]:
    """The body of a repair request (``POST /api/v1/repair``) with its defaults filled
    in, or None and what is wrong with it.

    A repair names its checks. ``check_health`` with ``fix`` and no ``checks`` runs every
    repair there is, some of which shorten or delete records, so a body that left
    ``checks`` out, or sent an empty list, would lose data that nobody named. A dry run
    writes nothing, so without ``checks`` it looks at every check that has a repair.
    """
    if not isinstance(payload, dict):
        return None, "the request body must be a JSON object"
    strangers = sorted(set(payload) - _REPAIR_KEYS)
    if strangers:
        return None, f"the request does not take {', '.join(strangers)}"
    request = {"checks": None, "dry_run": False, "continue_backfill": True, **payload}
    for key in ("dry_run", "continue_backfill"):
        if not isinstance(request[key], bool):
            return None, f"{key} must be true or false"
    if request["checks"] is None:
        if not request["dry_run"]:
            return None, (
                "checks must name what to repair, because some repairs shorten or delete records "
                "(a dry run without checks says what each would repair)"
            )
        request["checks"] = [name for name in checks_registry.HEALTH_CHECK_NAMES if checks_registry.is_fix_capable(name)]
    if not isinstance(request["checks"], list) or not request["checks"]:
        return None, "checks must be a list of at least one check"
    for name in request["checks"]:
        if name not in checks_registry.HEALTH_CHECK_NAMES:
            return None, f"there is no check {name!r}"
        if not checks_registry.is_fix_capable(name):
            return None, f"{name} only reports, and has no repair"
    return request, ""


def failed_repairs(result: dict) -> list[str]:
    """The checks whose repair failed, from the answer of ``check_health``.

    The run goes on past a repair that fails, and reports it among its findings: a
    check that raised, whose own writes were undone, as ``check_crashed``; one whose
    attempt did not take, as a finding with ``fixed`` false, or ``rebuilt`` false for a
    file it builds. Rows a repair may not touch, or has yet to reach, are findings of a
    repair that ran. A run that repaired nothing (without ``fix``, or in a paused
    session) has none that failed, whatever its checks met.
    """
    if not result.get("fixed"):
        return []
    failed = [
        issue["check"]
        for issue in result["issues"]
        if issue["type"] == "check_crashed" or issue.get("fixed") is False or issue.get("rebuilt") is False
    ]
    return list(dict.fromkeys(failed))


async def do_deep_check(
    agent_id: str, fix: bool = False, checks: list | None = None, session_key: str = ""
) -> dict:
    """Deep heuristic analysis of memory data quality for a specific agent."""
    key, _declared = resolve_session_key(session_key)
    repairs_skipped = bool(fix and session.is_paused_for(key))
    if repairs_skipped:
        fix = False
    # bug-325: an unrecognised name used to be dropped mid-loop, so a single typo
    # answered checks_run: [], results: {}, fixed: true -- which reads as a deep
    # pass that ran, repaired and found nothing. The sibling health tool has
    # refused the same input since bug-230, and the two disagreed on a documented
    # point; the schema enumerates the legal values in prose and nothing validated
    # them. A caller who asked for a probe that does not exist has learned nothing
    # from an empty result.
    unknown = [name for name in (checks or []) if name not in checks_registry.DEEP_CHECKS]
    if unknown:
        return error_response(
            f"unknown check name(s): {', '.join(unknown)}. Valid names: "
            f"{', '.join(checks_registry.DEEP_CHECK_NAMES)}",
            unknown_checks=unknown,
            valid_checks=list(checks_registry.DEEP_CHECK_NAMES),
            checks_run=[],
        )
    selected = list(dict.fromkeys(checks)) if checks else list(checks_registry.DEEP_CHECK_NAMES)
    results: dict[str, dict] = {}

    async def _run(db, names: list[str], *, savepoints: bool = False) -> None:
        if savepoints:
            # The loop below turns a check's exception into an error entry, so
            # nothing escapes to transaction()'s rollback, and a repair that raised
            # part way (short_content deletes in chunks, anonymous_source updates
            # row by row) used to commit the statements that ran before the fault
            # under a response that reported only the error. Each check gets its
            # own savepoint instead, as run_health_checks does since bug-361: one
            # failed repair is undone while the others in the run still commit.
            # The outer savepoint is never released -- RELEASE of an outermost
            # savepoint commits -- so transaction() still owns the end of the run.
            await db.execute("SAVEPOINT deep_run")
        for name in names:
            savepoint = f"deep_check_{name}" if savepoints else None
            if savepoint:
                await db.execute(f'SAVEPOINT "{savepoint}"')
            effects = checks_registry.repair_effects.get()
            effects_mark = len(effects) if effects is not None else 0
            try:
                results[name] = await checks_registry.DEEP_CHECKS[name](db, agent_id, fix)
            except Exception as e:
                if savepoint:
                    with contextlib.suppress(Exception):
                        await db.execute(f'ROLLBACK TO "{savepoint}"')
                    # The rows this check noted are back as they were, so its notes
                    # go too (bug-539), as in run_health_checks.
                    if effects is not None:
                        del effects[effects_mark:]
                logger.warning("deep check %s crashed: %s", name, e)
                results[name] = {"error": str(e)}
            finally:
                if savepoint:
                    # ROLLBACK TO keeps the savepoint open; RELEASE pops it on both
                    # paths. Never the outermost one, so this never commits.
                    with contextlib.suppress(Exception):
                        await db.execute(f'RELEASE "{savepoint}"')

    # bug-324: only the checks declared fix-capable can write, and the whole
    # registry used to run inside the transaction anyway -- so a fix run held the
    # shared write lock across a dense pairwise similarity matrix, thousands of row
    # fetches, Unicode normalisation of row content and a blocking read of the
    # calibration sidecar, with every concurrent writer waiting on all of it. The
    # sibling health handler was split on that ground earlier in this file (bug-072)
    # and the split was not carried across. The declaration of which checks write
    # already exists and is asserted against the AST, so this reads it rather than
    # restating it.
    #
    # bug-042/043 still holds for the half that can write: its writes + commit are
    # serialised by transaction() so a concurrent import/merge cannot flush this
    # run's partial repairs.
    writing = [n for n in selected if fix and n in checks_registry.DEEP_FIX_CAPABLE]
    reporting = [n for n in selected if n not in writing]

    if reporting:
        # On the background seam, not the request connection: a deep pass is whole
        # corpus reads and a pairwise matrix per agent, and every recall, list and
        # get_contents on the request connection would otherwise wait for each of
        # its statements to finish before its own could start.
        async with background_connection() as db:
            await _run(db, reporting)
    if writing:
        # bug-539: as in do_check_health, what the repairs deleted or rewrote is
        # settled after the commit.
        effects: list = []
        token = checks_registry.repair_effects.set(effects)
        try:
            async with transaction() as db:
                await _run(db, writing, savepoints=True)
        finally:
            checks_registry.repair_effects.reset(token)
        repaired = {name: results[name].get("fixed", 0) for name in writing}
        if any(repaired.values()):
            recall_log.changed(
                agent_id, [f"mem:{row_id}" for _owner, row_id, _text in effects],
                n=sum(repaired.values()), checks=repaired,
            )
        await _after_repairs_commit(effects, key)

    out = {
        "agent_id": agent_id,
        "checks_run": selected,
        # Assembled in the requested order rather than in the order the two seams
        # ran, so splitting the loop did not reorder the response.
        "results": {name: results[name] for name in selected if name in results},
        "fixed": fix,
    }
    if repairs_skipped:
        out["repairs_skipped"] = True
        out["repairs_skip_reason"] = "no-persist mode active — fix downgraded to fix=False"
    return out


async def do_get_session_findings(
    session_key: str = "", per_kind_limit: int = findings_seam.DEFAULT_PER_KIND_LIMIT, include_summary: bool = True
) -> dict:
    """Pull the storage-integrity findings on demand (SuperAuditor v1 seam).

    The same detector ``check_health`` runs — ``checks.run_health_checks`` over
    the whole database with ``fix=False`` — delivered as findings with the
    static per-kind ``severity`` and honest per-kind caps that
    ``docs/SUPERAUDITOR_STANDARD.md`` specifies. Read-only: nothing is
    repaired, nothing is written, and the call cannot corrupt anything.

    It is not free, though, and "read-only" is easy to read as "cheap". The
    registry is run unfiltered, which includes the two probes it names itself
    as whole-database reads (``checks.WHOLE_DB_SCAN_CHECKS``): ``fts_integrity``
    runs the FTS5 integrity-check over both indexes and ``sqlite_integrity``
    runs ``PRAGMA quick_check`` over the file. Both are O(database) on every
    pull, and this is a channel meant to be pulled once a session. There is
    deliberately no cheap subset: a caller that could ask for one would be
    choosing which forgotten state stays forgotten, which is the opposite of
    what the channel is for (standard §7). Scope by cost with call frequency,
    not by narrowing the probe set.

    Findings are NOT scoped to an agent or a project (standard §7): the
    channel exists to surface forgotten state, and slicing it by the bucket
    the caller happens to be reading would hide exactly the rows that were
    forgotten. Scope a repair with ``check_health(agent_id=...)`` instead.

    ``session_key`` is an opaque partition hint, accepted so a caller can
    declare itself; this server carries no session-scoped probes, so the key
    changes nothing but the honesty flag: on a shared transport with no key
    declared the response carries ``identity_shared: true`` rather than
    pretending it can tell sessions apart.
    """
    if per_kind_limit < 1:
        return error_response(
            f"per_kind_limit must be at least 1 (got {per_kind_limit})", per_kind_limit=per_kind_limit
        )
    async with connection() as db:
        issues, _ = await checks_registry.run_health_checks(db, agent_id="", fix=False)
    delivered = findings_seam.deliver_issues(issues, per_kind_limit)
    if include_summary:
        delivered["summary"] = findings_seam.render_summary(delivered)
    # The flag answers "did this call land in the shared bucket?", which is what
    # resolve_session_key decides — not whether the argument was a non-empty string.
    # A whitespace-only value (a client template rendering an unset variable) and the
    # literal TRANSPORT_KEY both resolve as undeclared precisely so they cannot mint a
    # bucket of their own; reading the raw argument here let both of them suppress the
    # honesty flag while sharing the bucket with every keyless caller (bug-272).
    key, declared = resolve_session_key(session_key)
    if config.transport() != "stdio" and key == session.TRANSPORT_KEY:
        delivered["identity_shared"] = True
    delivered["_meta"] = {"server_version": _server_version(), "superauditor": findings_seam.SUPERAUDITOR_VERSION}
    return delivered


async def do_check_update(refresh: bool = False, apply: bool = False) -> dict:
    """Report whether a newer release of this server exists, and optionally install it.

    Three modes, and only one of them touches anything:

    - default — answers from the verdict the startup check left in memory (or
      says ``unknown`` if none completed). No network, no disk, no delay.
    - ``refresh=true`` — performs the fetch now, bounded by
      ``update_check.TIMEOUT_SECONDS``, and updates both the cache and the
      in-memory verdict.
    - ``apply=true`` — runs the detected update command as an argv list, and
      only where the operator allowed it (``CPERSONA_UPDATE_CHECK=apply``;
      ``update_check.apply`` refuses otherwise, and in an install another
      program manages, and starts nothing). Never
      implicit, never a shell string, and never enough on its own: the process
      that answered this call keeps running the old code until it is restarted.

    ``apply`` is deliberately NOT gated on the no-persist pause. The pause
    exists so a benchmark or throwaway session leaves no trace in the corpus,
    and installing a package writes no memory row — refusing here would extend
    a data-hygiene switch into an unrelated operation and leave an operator
    unable to repair a yanked install without first clearing it.
    """
    if refresh:
        # Its result is not read here: refresh() stores what it fetched, and
        # current() is the one reader of that state. Two ways to obtain the same
        # verdict is how the two start to disagree.
        await update_check.refresh()
    current = update_check.current()
    install = update_check.detect_install(current.get("available"))
    result = {
        "enabled": current["enabled"],
        "state": current["state"],
        "kind": current.get("kind"),
        "running": current["running"],
        "available": current.get("available"),
        "reason": current.get("reason"),
        "checked_at": current.get("checked_at"),
        "refreshed": bool(refresh),
        "install": update_check._public_install(install),
        "_meta": {"server_version": _server_version()},
    }
    if current.get("kind"):
        result["message"] = update_check.describe(current, install)
        notes = update_check.release_notes_url(current.get("available"))
        if notes:
            result["release_notes"] = notes
    if apply:
        if not current["enabled"]:
            result["apply_result"] = {
                "applied": False,
                "reason": f"{update_check.disabled_reason()}, so there is no verdict to act on",
            }
        else:
            result["apply_result"] = await update_check.apply()
    return result


def _server_version() -> str:
    """The version of the code answering this request — not of any install beside it.

    Reads the package's own ``__version__`` rather than the installed
    distribution's metadata. The two are the same string by construction in a
    wheel (hatch derives the metadata from it), and they can differ by any
    amount on the clone path the root ``server.py`` shim exists to support: that
    launcher puts the repository root first on ``sys.path``, so the checkout
    serves every request while an older distribution can still sit in
    site-packages. Asking ``importlib.metadata`` there answers for the install,
    which is the one thing this field promises it is not — measured on a
    production instance quoting a version four releases behind the code it was
    running. ``wheel-smoke`` asserts the two agree in an installed environment,
    so the derivation cannot rot unnoticed."""
    return __version__
