"""Maintenance and deep-check handlers for CPersona.

Tools: do_check_health / do_deep_check — thin dispatch wrappers over the
check registry in ``cpersona.checks`` (v2.4.37). The registry is the single
implementation shared by the MCP tools, the pytest fixtures, and the
``python -m cpersona.checkup`` CLI; check semantics, severities and fix
behaviour live there, response envelopes live here.
"""

import contextlib
import logging

from cpersona import __version__
from cpersona import acl
from cpersona import associations
from cpersona import checks as checks_registry
from cpersona import config
from cpersona import findings as findings_seam
from cpersona import generation
from cpersona import session
from cpersona import update_check
from cpersona import vector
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


async def do_check_health(
    agent_id: str = "", fix: bool = False, checks: list | None = None, session_key: str = ""
) -> dict:
    """Check and optionally fix memory database health issues.

    Runs the full check registry (or the subset named in ``checks``); every
    issue carries ``severity`` (critical / warn / info) and ``check``. The
    ``severity_summary`` counts feed the checkup CLI's gate exit code.
    """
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
        token = checks_registry.repair_effects.set(effects)
        try:
            async with (transaction() if fix else connection()) as db:
                issues, severity_summary = await checks_registry.run_health_checks(
                    db, agent_id=agent_id, fix=fix, checks=locked_checks, embedding_cache=embedding_cache
                )
        finally:
            checks_registry.repair_effects.reset(token)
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


# Discord bridge session_id = "{channel_id}:{user_id}:{chunk}" (bridge.rs) or
# "{channel_id}:shared" (thread, main.rs). channel_id is a numeric snowflake, so
# the concrete channel is the substring before the first ':'. The kernel stores
# it at metadata.session_id (system.rs), persisted into the memories.metadata
# JSON column, so json_extract recovers it deterministically.
# bug-239: the json_extract is guarded by json_valid(metadata), the bug-144
# hazard checks.py already documents — json_extract RAISES 'malformed JSON' (it
# does not return NULL) on a non-JSON metadata value, so a single
# channel='discord' row with unparseable metadata (one check_invalid_json can
# leave behind forever when the row is locked) aborted every statement in this
# tool, including the dry run whose whole purpose is to report before mutating.
#
# The guard is a CASE rather than checks.py's leading `json_valid(x) AND …`
# because it must hold in EVERY position, not only as a top-level WHERE
# conjunct: measured on SQLite 3.50, `SELECT json_valid(m) AND json_extract(m,
# '$.k')` still raises (the AND short-circuit is a WHERE-clause property), while
# CASE is defined to evaluate only the selected branch. A malformed row
# therefore reads as "no session_id", which is exactly what it is.
_SESSION_ID_EXPR = "CASE WHEN json_valid(metadata) THEN json_extract(metadata, '$.session_id') END"
_SNOWFLAKE_SESSION_GLOB = "[0-9]*:*"

_RECOVERABLE_WHERE = f"channel = 'discord' AND {_SESSION_ID_EXPR} GLOB ?"
# The complement: no session_id at all (including the malformed rows, which are
# unrecoverable by definition) or one that is not a snowflake.
_UNRECOVERABLE_WHERE = (
    f"channel = 'discord' AND ({_SESSION_ID_EXPR} IS NULL OR NOT ({_SESSION_ID_EXPR} GLOB ?))"
)
_INVALID_METADATA_WHERE = (
    "channel = 'discord' AND metadata IS NOT NULL AND json_valid(metadata) = 0"
)
_INVALID_METADATA_SAMPLE_LIMIT = 10


async def do_migrate_channel_axis(
    agent_id: str = "",
    dry_run: bool = True,
    globalize_unrecoverable: bool = False,
    session_key: str = "",
) -> dict:
    """Re-channel bridge-type memories to their concrete channel (knob2 v2).

    Prepares the knob2 v2 default flip. Under the historical default
    the kernel filed PerUser memories under the bridge *type* ("discord") rather
    than the concrete channel, so once recall starts filtering by the concrete
    channel those memories can no longer be matched. This tool recovers the
    concrete channel from the stored session_id
    (metadata.session_id = "{channel_id}:{user_id}:{chunk}" | "{channel_id}:shared")
    and rewrites each affected memory's channel in place.

    Non-destructive: only the `channel` column changes; content, embedding,
    source and metadata are untouched. Idempotent: once a row's channel is the
    concrete id it no longer matches the channel='discord' scope, so re-running
    is a no-op. dry_run (default True) reports the counts and the channels that
    would be recovered without mutating anything.

    Two buckets are reported:
      - recoverable:   channel='discord' rows whose session_id is a snowflake
                       (channel_id deterministically recoverable).
      - unrecoverable: channel='discord' rows with no snowflake session_id
                       (e.g. session_id missing). These cannot be re-channelled.
                       With globalize_unrecoverable=True they are instead moved
                       to channel='' (global), which the v2 recall change makes
                       match every channel-scoped recall, so they are not
                       orphaned by the flip. Default False (report only).

    Rows whose metadata is not valid JSON are unrecoverable by definition and
    are additionally reported on their own (`invalid_metadata_total` /
    `invalid_metadata_ids`, bug-239) — they used to abort the whole tool.

    The declarations filed in channel 'discord' about a re-channelled memory go
    with it to its new channel (``associations.follow_rechannelled``): a reader
    sees its own channel and the global one, so left in 'discord' they would be
    invisible to every reader of the memory.
    """
    # Under no-persist, force a report-only run so nothing mutates.
    key, _declared = resolve_session_key(session_key)
    paused = session.is_paused_for(key)
    effective_dry_run = dry_run or paused

    iso = isolation_where(agent_id=agent_id or None)

    sid = _SESSION_ID_EXPR
    recovered_expr = f"substr({sid}, 1, instr({sid}, ':') - 1)"

    async with connection() as db:
        # Recoverable rows, grouped by the channel they would be moved to.
        recoverable_rows = await db.execute_fetchall(
            f"""SELECT {recovered_expr} AS recovered_channel, COUNT(*) AS n
               FROM memories
               WHERE {_RECOVERABLE_WHERE}{iso.and_clause}
               GROUP BY recovered_channel
               ORDER BY n DESC""",
            (_SNOWFLAKE_SESSION_GLOB, *iso.params),
        )
        recoverable_total = sum(r[1] for r in recoverable_rows)
        by_channel = [{"channel": r[0], "count": r[1]} for r in recoverable_rows]

        # Total bridge-type rows; unrecoverable = total − recoverable (this captures
        # NULL session_id rows too, which a `NOT (sid GLOB ?)` filter would drop).
        total_row = await db.execute_fetchall(
            f"SELECT COUNT(*) FROM memories WHERE channel = 'discord'{iso.and_clause}",
            iso.params,
        )
        total_discord = total_row[0][0] if total_row else 0
        unrecoverable_total = total_discord - recoverable_total

        # A few samples for inspection in dry-run.
        sample_rows = await db.execute_fetchall(
            f"""SELECT id, {recovered_expr}, {sid}
               FROM memories
               WHERE {_RECOVERABLE_WHERE}{iso.and_clause}
               LIMIT 5""",
            (_SNOWFLAKE_SESSION_GLOB, *iso.params),
        )
        samples = [{"id": r[0], "recovered_channel": r[1], "session_id": r[2]} for r in sample_rows]

        # bug-239: the malformed-metadata rows are reported as their own counted,
        # listed remainder (they are inside `unrecoverable_total` too). Naming
        # them is the difference between "this tool cannot run, find the row by
        # hand" and "these ids need an operator".
        invalid_metadata_total = (
            await db.execute_fetchall(
                f"SELECT COUNT(*) FROM memories WHERE {_INVALID_METADATA_WHERE}{iso.and_clause}",
                iso.params,
            )
        )[0][0]
        invalid_metadata_ids = [
            r[0]
            for r in await db.execute_fetchall(
                f"""SELECT id FROM memories
                   WHERE {_INVALID_METADATA_WHERE}{iso.and_clause}
                   ORDER BY id LIMIT {_INVALID_METADATA_SAMPLE_LIMIT}""",
                iso.params,
            )
        ]

    migrated = 0
    globalized = 0
    if not effective_dry_run:
        # bug-042/043: transaction() serialises the whole migrate behind the shared
        # lock so its commit cannot flush a concurrent import/merge's partial rows.
        # bug-068: its auto-rollback discards a partial migrate on failure, so a later
        # committer on the shared connection cannot flush half-written rows.
        async with transaction() as db:
            # The memories something declares about, read before they move so the
            # declarations can follow (a row the OR IGNORE below skips does not move).
            declared = await db.execute_fetchall(
                f"""SELECT id FROM memories
                   WHERE channel = 'discord'{iso.and_clause}
                     AND {associations.names_memory_sql("memories.id")}""",
                iso.params,
            )
            # bug-021: OR IGNORE — a recovered (agent_id, project_id, channel, content)
            # can collide with an existing row on the v12 idx_memories_dedup_content
            # UNIQUE index. A bare UPDATE would ABORT+rollback the whole statement
            # (migrated=0), and because the collision is data-deterministic every
            # re-run re-collides, so the migration could never complete. OR IGNORE
            # skips the colliding row (its target content already exists) and lets the
            # rest migrate; the docstring's idempotency claim is only true with it.
            cur = await db.execute(
                f"""UPDATE OR IGNORE memories
                   SET channel = {recovered_expr}
                   WHERE {_RECOVERABLE_WHERE}{iso.and_clause}""",
                (_SNOWFLAKE_SESSION_GLOB, *iso.params),
            )
            # UPDATE OR IGNORE's changes() counts only rows actually updated, so a full
            # collision (every recovered row's target content already exists → all
            # skipped) legitimately reports 0 — that is NOT a "rowcount unavailable"
            # signal. Only fall back to the recoverable estimate when the driver gives
            # no count at all (None / negative); a genuine 0 must be reported as 0,
            # otherwise the full-collision case over-reports recoverable_total migrated.
            migrated = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else recoverable_total
            if globalize_unrecoverable and unrecoverable_total:
                # bug-037: globalize ONLY genuinely-unrecoverable rows (NULL session_id
                # or a non-snowflake session_id). The earlier "whatever is still
                # 'discord' is the unrecoverable bucket" assumption breaks across the
                # await boundary: a do_store landing a fresh snowflake 'discord' row in
                # the window would be swept to channel='' (a silent scope-broadening
                # leak). Excluding snowflake rows leaves such a row on 'discord' for the
                # next migration pass instead. (OR IGNORE for symmetry with the above.)
                cur2 = await db.execute(
                    f"UPDATE OR IGNORE memories SET channel = '' "
                    f"WHERE {_UNRECOVERABLE_WHERE}{iso.and_clause}",
                    (_SNOWFLAKE_SESSION_GLOB, *iso.params),
                )
                # Same rowcount semantics as `migrated` above: a real 0 (full collision)
                # is authoritative; only None/negative means "count unavailable".
                globalized = cur2.rowcount if cur2.rowcount is not None and cur2.rowcount >= 0 else unrecoverable_total
            moved: dict[int, tuple[str, str]] = {}
            ids = [r[0] for r in declared]
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                marks = ",".join("?" for _ in batch)
                for row_id, row_agent, channel in await db.execute_fetchall(
                    f"SELECT id, agent_id, channel FROM memories WHERE id IN ({marks})", batch
                ):
                    if channel != "discord":
                        moved[row_id] = (row_agent, channel)
            await associations.follow_rechannelled(db, moved, from_channel="discord")

    out = {
        "agent_id": agent_id,
        "dry_run": effective_dry_run,
        "recoverable_total": recoverable_total,
        "recoverable_by_channel": by_channel,
        "unrecoverable_total": unrecoverable_total,
        "invalid_metadata_total": invalid_metadata_total,
        "invalid_metadata_ids": invalid_metadata_ids,
        "globalize_unrecoverable": globalize_unrecoverable,
        "migrated": migrated,
        "globalized": globalized,
        "samples": samples,
    }
    if paused and not dry_run:
        out["repairs_skipped"] = True
        out["repairs_skip_reason"] = "no-persist mode active — dry_run forced"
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
      ``update_check.apply`` refuses otherwise and starts nothing). Never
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
                "reason": "update checking is disabled (CPERSONA_UPDATE_CHECK=false), so "
                "there is no verdict to act on",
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
