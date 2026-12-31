"""Standalone health-checkup CLI: ``python -m cpersona.checkup``.

Runs the same check registry as the ``check_health`` / ``deep_check`` MCP
tools against a database file, without needing an MCP session — built for
cron / systemd timers and CI.

Exit codes (gate semantics; see cpersona.checks.exit_code):
  0  no issues, or warn/info only without ``--strict``
  1  warn issues present and ``--strict`` was passed
  2  critical issues present (always gates)

Defaults are deliberately safe for unattended runs: read-only (no ``--fix``)
and non-strict (only critical failures flip the exit code). Automatic repair
is intentionally not meant for timers — detect unattended, repair deliberately.

What ``status: healthy`` and exit 0 mean, and what they do not (bug-428): the
verdict scores what is IN the database, not whether the pipeline that fills it
works. A corpus where every embedding is NULL is internally consistent, so it
reports healthy while semantic recall is dead. The run installs the embedding
client the server would build from the same environment, so the client-dependent
checks (dimension drift, the NULL-embedding backlog, ``--fix`` re-embedding) judge
the same backend ``check_health`` does; the dimension check embeds one probe text
on every run, as it does there. Liveness is only probed under ``--fix``, so the
liveness findings cannot appear on a report-only run and their absence says
nothing about the backend. When rows are
missing embeddings the ``null_embedding`` finding carries the reason its repair
cannot run — that line, not the exit code, is what says whether an install is
actually working.

Note on no-persist: the MCP server's no-persist pause is per-process state and
does not extend to this CLI. That is by design — the pause guards against
agent-driven write contamination, while a CLI ``--fix`` is an operator's
explicit maintenance action.
"""

import argparse
import asyncio
import json
import os
import sys


#: The keys a deep check reports its finding COUNT on. Declared rather than
#: written inline, because bug-381 was a check whose counts had names nobody had
#: added to the inline list: the anonymous-source check reports ``recoverable`` /
#: ``unrecoverable``, so a row it found was filtered out of the human-readable
#: run entirely. Not "any non-zero number in the result" — the same results carry
#: ``threshold``, ``tolerance``, ``rows_scanned`` and ``age_days``, and reading
#: those as findings would print every check on every run. A structural gate
#: asserts every registered deep check reports on one of these (or on ``status``),
#: so a new check cannot ship invisible to the operator reading plain output.
DEEP_FINDING_KEYS = frozenset({"count", "pairs", "recoverable", "unrecoverable"})


def _deep_findings(results: dict) -> dict:
    """Filter one agent's deep-check results down to what is worth printing.

    bug-227 (residual): a deep check that crashes is recorded by do_deep_check
    as ``{"error": ...}`` — a dict with none of the keys the old inline filter
    looked at, so the non-``--json`` output rendered exactly the failure this
    monitoring CLI exists to catch as silence. An ``error`` key is a finding.
    """
    return {
        name: res
        for name, res in results.items()
        if any(res.get(key) for key in DEEP_FINDING_KEYS)
        or "error" in res
        or res.get("status") not in (None, "ok", "not_applicable")
    }


#: The tables the deep checks read. bug-327: the sweep discovered its population
#: from ``memories`` alone, although two of the deep checks inspect profiles and
#: episodes -- so an agent represented only by those tables was never swept, and
#: the operator read a clean run where findings existed. Measured with a stale
#: profile and an orphaned episode seeded for an agent holding zero memories: the
#: deep handler called directly found each of them, the sweep reported nothing.
_DEEP_SWEEP_TABLES = ("memories", "profiles", "episodes")


async def _deep_sweep_agents(agent: str | None) -> list[str]:
    """The agent ids the deep sweep must visit (all of them, unless one was named)."""
    if agent:
        return [agent]

    from cpersona.database import connection
    from cpersona.isolation import isolation_where

    iso_all = isolation_where(agent_id=None)  # deliberate corpus-wide scan
    sql = " UNION ".join(
        f"SELECT DISTINCT agent_id FROM {table}{iso_all.where}"
        for table in _DEEP_SWEEP_TABLES
    )
    async with connection() as db:
        return [r[0] for r in await db.execute_fetchall(sql, iso_all.params * len(_DEEP_SWEEP_TABLES))]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cpersona.checkup",
        description="Run CPersona health checks against a database file.",
    )
    parser.add_argument(
        "--db",
        help=(
            "Path to the cpersona SQLite database. Resolution order: the --db "
            "value, else $CPERSONA_DB_PATH, else the relative 'data/cpersona.db' "
            "from the current working directory (the cpersona.config default). "
            "When neither --db nor $CPERSONA_DB_PATH is set, the resolved "
            "absolute path is printed to stderr before the run."
        ),
    )
    parser.add_argument(
        "--agent", default="", help="Restrict agent-scoped checks to one agent_id (default: all)"
    )
    parser.add_argument(
        "--fix", action="store_true", help="Apply automatic repairs (default: read-only report)"
    )
    parser.add_argument(
        "--strict", action="store_true", help="Also gate on warn-severity issues (exit 1)"
    )
    parser.add_argument(
        "--deep",
        action="store_true",
        help="Additionally run deep checks per agent (heuristic analysis; slower)",
    )
    parser.add_argument("--json", action="store_true", help="Emit the full report as JSON")
    return parser


async def _run(args) -> int:
    # Imported here, after --db has been exported, because cpersona.config
    # resolves CPERSONA_DB_PATH at import time.
    from cpersona import config, database, embedding_service, vector
    from cpersona.checks import exit_code
    from cpersona.database import close_db
    from cpersona.maintenance_handlers import do_check_health, do_deep_check
    from cpersona.recall_log import recording

    # The server refuses to start on a mode the embedding client cannot act on
    # (bug-275), so a gate that passed the same configuration would be passing a
    # deployment that does not run.
    try:
        config.assert_embedding_mode_supported()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not args.fix:
        # bug-105: a report-only run must not write — without this, get_db()'s
        # boot path silently migrated a version-stale DB from a monitoring cron
        # and crashed outright on a read-only file/filesystem.
        database.SKIP_BOOT_MIGRATIONS = True

    # The client the server would build. Without it every client-dependent check
    # ran as if the mode were none: dimension drift went unchecked, a NULL-embedding
    # backlog was demoted to info, and --fix had nothing to re-embed through, so
    # this gate passed what check_health calls unhealthy. The previous singleton is
    # put back afterwards for an in-process caller.
    previous_client = vector._embedding_client
    client = None
    try:
        client = vector.build_embedding_client()
        vector._embedding_client = client
        if client is not None:
            await client.initialize()
        if isinstance(client, embedding_service.LocalClient):
            # Waited for here, as nobody waits for this process's answer. A report uses
            # the service if one runs and starts none: a check that runs on a timer
            # would otherwise load the model each time.
            await asyncio.to_thread(client.finder.find, args.fix)
            if not args.fix:
                client.finder.close()
        # A repair made here is kept in the store's history as one the tools made is.
        kept = {"via": "checkup", "actor": {"type": "System", "id": "checkup", "name": ""}}
        async with recording("check_health", **kept):
            report = await do_check_health(agent_id=args.agent, fix=args.fix)

        if args.deep:
            agents = await _deep_sweep_agents(args.agent)
            report["deep"] = {}
            for agent in agents:
                async with recording("deep_check", **kept):
                    report["deep"][agent] = await do_deep_check(agent, fix=args.fix)
    except Exception as exc:
        # C9: a corrupt DB, or one missing the `memories` table, is exactly the
        # failure class this monitoring CLI exists to catch. Without this guard
        # the exception propagated out of _run, the close_db() below was skipped,
        # and aiosqlite's non-daemon worker thread (see database.close_db,
        # bug-124) kept the interpreter alive so the process hung forever instead
        # of emitting a nonzero exit. Report a readable error and gate as critical.
        print(f"error: checkup failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        # Always release the read/write connections; each owns a non-daemon
        # worker thread that would otherwise block interpreter shutdown.
        await close_db()
        if client is not None:
            await client.close()
        vector._embedding_client = previous_client

    code = exit_code(report["severity_summary"], strict=args.strict)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        summary = report["severity_summary"]
        print(
            f"cpersona checkup: {report['total_memories']} memories, "
            f"{summary['critical']} critical / {summary['warn']} warn / {summary['info']} info"
            + (" (fix applied)" if args.fix else "")
        )
        for issue in report["issues"]:
            extras = {
                k: v for k, v in issue.items() if k not in ("type", "severity", "check")
            }
            print(f"  [{issue['severity']:<8}] {issue['type']}: {extras}")
        if args.deep:
            for agent, deep in report["deep"].items():
                findings = _deep_findings(deep["results"])
                if findings:
                    print(f"  deep[{agent}]: {json.dumps(findings, ensure_ascii=False)[:400]}")
        print(f"exit={code} ({'strict' if args.strict else 'non-strict'} gate)")
    return code


def main(argv: list | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.db:
        if not os.path.exists(args.db):
            print(f"error: database not found: {args.db}", file=sys.stderr)
            return 2
        os.environ["CPERSONA_DB_PATH"] = args.db
    elif not os.environ.get("CPERSONA_DB_PATH"):
        # C8: the help text no longer advertises a phantom '~/.claude/cpersona.db'
        # default the code never implements. The real fallback is the relative
        # 'data/cpersona.db' from cpersona.config, resolved against the current
        # working directory. Announce the resolved absolute path so an unattended
        # cron/systemd run cannot silently monitor (or, under --fix, create) a
        # database other than the one the operator intended. This only reports the
        # already-resolved path; it does not change the resolution behaviour.
        from cpersona.config import DB_PATH

        print(
            "cpersona checkup: neither --db nor CPERSONA_DB_PATH is set; "
            f"using default database {os.path.abspath(DB_PATH)}",
            file=sys.stderr,
        )
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
