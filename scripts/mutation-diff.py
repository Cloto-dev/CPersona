#!/usr/bin/env python3
"""Advisory mutation-diff lane (L1).

NON-BLOCKING. This scopes a cosmic-ray mutation run to the production lines a PR
actually changed, classifies the outcomes, and writes a JSON artifact plus a
human-readable summary. The lane exists to MEASURE, not to gate: its numbers
(survivor counts, noise rate, added CI time) are the input to the later,
deliberate blocking-flip decision (#299 / L6). Turning it into a hard gate
before those measurements exist would be exactly the "institutionalise a number
nobody validated" failure this goal was created to avoid.

bug-303: this used to claim it ALWAYS exits 0, and it does not. Every MEASURED
outcome exits 0 -- survivors are a finding to report, never a failure -- but a
config this script cannot honour aborts non-zero on purpose (see the two
SystemExit sites below: a git-filter branch it cannot rewrite, and a config with
no test-command). Failing loud there is correct; diffing against the wrong ref
would publish a number that looks measured and is not. What keeps the lane
non-blocking is the job's `continue-on-error`, NOT this exit code, and the two
must not be conflated: an invariant that is merely asserted in a docstring is
the kind a reader trusts and a maintainer then quietly breaks. The non-zero
abort writes no report, which the workflow's "did the measurement happen" step
reads as `did-not-complete` rather than as clean.

Three mutation surfaces coexist in this repo; keep them distinct:
  * scripts/mutation-proof.py   — hand-authored sentinel mutants pinning the
    refactor-critical invariants (the L5 lane; always blocking).
  * tests/test_equivalence_252.py — the behaviour-golden differential (gated by
    the ordinary `test` job).
  * THIS lane                   — automatically generated mutants over the PR
    diff; advisory only.

What this lane deliberately does NOT do:
  * It does not run mutants inside annotations Python never evaluates: no test
    can kill them, so they are left out before the sample is drawn and counted
    apart (UNEVALUATED_ANNOTATION_OUTPUT).
  * It is not a mutation-adequacy score. Survivors are recorded, never required
    to be killed. Triage vocabulary and waivers are L2 (#295).
  * It does not catch test-only regressions. A diff that only touches tests
    produces zero production mutants and is reported as "skipped (no production
    diff)". Detecting assertion-weakening / test-deletion is the test-only
    lane's job (#296 / L3), structurally invisible here — by design, not by
    oversight.

Ground truth for the cosmic-ray plumbing was verified against 8.4.6 on
2026-07-24 (config schema, the `[work_item, result]` dump shape, the
worker/test outcome taxonomy, and that generated mutants actually reach
cpersona's tested code — 21/55 killed on isolation.py in a live run).

Usage:
    uv run --group dev --group mutation python scripts/mutation-diff.py
    uv run ... python scripts/mutation-diff.py --base origin/master \\
        --json-out mutation-diff-report.json
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import time
import sqlite3
import subprocess
import sys
import tomllib
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mutation_waivers  # noqa: E402  — sibling script, not an installable package

REPO = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO / "cosmic-ray.toml"

# git pathspecs for the production diff scan. In DEFAULT (non-:(glob)) pathspec
# syntax `*` matches across `/`, so `cpersona/*.py` is recursive and reaches
# top-level modules too — `cpersona/**/*.py` would (wrongly) require a
# subdirectory and miss cpersona/isolation.py while matching vendored files.
# The excludes mirror cosmic-ray.toml so a vendored-only PR reads as "no
# production diff" instead of scoping mutants cosmic-ray would then skip.
INCLUDE_PATHSPEC = "cpersona/*.py"
EXCLUDED_PATHSPECS = (
    ":(exclude)cpersona/_vendored_mcp_common/*",
    ":(exclude)cpersona/skills/*",
)

# Triage vocabulary for survivors — single source in mutation_waivers so the
# producer (this lane) and the waiver registry cannot drift apart. An un-waived
# survivor leaves here with classification=None; a waived one carries its
# waiver's classification.
SURVIVOR_CLASSIFICATIONS = mutation_waivers.CLASSIFICATIONS

ENGINE_VERSION = "8.4.6"

# Over the limit, the lane runs a deterministic sample instead of nothing
# (#383). Mutants left out are recorded as SKIPPED results carrying this output,
# so `cosmic-ray exec` never starts them and `classify` can tell them from the
# ones a filter removed. The seed only breaks ties; the same diff yields the
# same sample, so a re-run of the same commit measures the same mutants.
NOT_SAMPLED_OUTPUT = "mutation-diff: not sampled (over the mutant limit)"
DEFAULT_SEED = "cpersona-mutation-diff"

# A mutant inside an annotation that Python never evaluates changes text that
# nothing runs, so no test can kill it, and the waiver registry, which takes one
# operator on one line at a time, chased the same annotation through one
# operator after another as the sample moved with the diff. Such mutants are left
# out before the sample is drawn and counted apart, like the other filters.
# Which annotations are never evaluated (measured on Python 3.11 and 3.13): in a
# module with `from __future__ import annotations` (PEP 563), every one; without
# it, those of local variables inside a function. Every other annotation is
# evaluated when its definition runs, so a mutant there fails on import and is
# no noise: it is left in.
UNEVALUATED_ANNOTATION_OUTPUT = "mutation-diff: inside an annotation that is never evaluated"

# cosmic-ray records a test command it stopped at the timeout as KILLED, with this
# as its output. A surviving mutant runs the whole command, so a survivor cut off
# by the clock is counted as caught. The `timeout` in cosmic-ray.toml is
# therefore only a floor: each run raises it to this multiple of the unmutated
# command it has just timed, so the limit grows with the suite instead of the
# suite growing into the limit.
TIMEOUT_OUTPUT = "timeout"
TIMEOUT_FACTOR = 3.0


def run(cmd: list[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    """Run a subprocess from the repo root. cosmic-ray tools are console scripts
    on PATH inside the uv env this script is launched from."""
    return subprocess.run(
        cmd,
        cwd=REPO,
        check=check,
        text=True,
        capture_output=capture,
    )


def resolve_base(args_base: str | None, config_branch: str) -> str:
    """Precedence: --base > $MUTATION_DIFF_BASE > the config's git-filter branch.
    The value returned is used BOTH for the diff scan and the git filter, so the
    two can never disagree."""
    return args_base or os.environ.get("MUTATION_DIFF_BASE") or config_branch


def config_git_branch(config_path: Path) -> str:
    with config_path.open("rb") as fh:
        cfg = tomllib.load(fh)
    return (
        cfg.get("cosmic-ray", {})
        .get("filters", {})
        .get("git-filter", {})
        .get("branch", "master")
    )


def effective_config(config_path: Path, base: str, session_dir: Path, timeout: float | None = None) -> Path:
    """cr-filter-git reads the base branch ONLY from the config, and `cosmic-ray
    exec` reads the per-mutant timeout from it. When the runtime base differs
    from the file's value, or a timeout is given, emit a copy with just those
    lines rewritten so the filter diffs against the same ref this script scanned
    and every mutant runs under the timeout this run derived. Each rewrite is a
    single controlled substitution on our own file — not a TOML round-trip — so
    it cannot perturb any other field."""
    text = config_path.read_text()
    new_text = text
    if base != config_git_branch(config_path):
        pattern = re.compile(
            r'(\[cosmic-ray\.filters\.git-filter\](?:[^\[]*?)\bbranch\s*=\s*)"[^"]*"',
            re.DOTALL,
        )
        new_text, n = pattern.subn(rf'\1"{base}"', new_text)
        if n != 1:
            # Fail loud rather than silently diff against the wrong ref.
            raise SystemExit(
                f"could not rewrite git-filter branch in {config_path} "
                f"(expected exactly one match, got {n})"
            )
    if timeout is not None:
        new_text, n = re.subn(r"(?m)^(timeout\s*=\s*)[0-9]+(?:\.[0-9]+)?[ \t]*$", rf"\g<1>{timeout:.1f}", new_text)
        if n != 1:
            # Fail loud rather than run every mutant under a limit nobody chose.
            raise SystemExit(
                f"could not rewrite timeout in {config_path} (expected exactly one match, got {n})"
            )
    if new_text == text:
        return config_path
    out = session_dir / "cosmic-ray.effective.toml"
    out.write_text(new_text)
    return out


def production_diff_files(base: str) -> list[str]:
    """Changed *.py under cpersona/, minus the vendored/skills exclusions."""
    cp = run(
        ["git", "diff", "--name-only", base, "--", INCLUDE_PATHSPEC, *EXCLUDED_PATHSPECS],
        capture=True,
    )
    return [line for line in cp.stdout.splitlines() if line.strip()]


def _read_session(session: Path) -> list[tuple]:
    """(module_path, line, operator, function, worker_outcome, test_outcome, output) per
    mutant, read straight from the cosmic-ray session SQLite.

    We bypass `cosmic-ray dump` on purpose: in 8.4.6 it raises AttributeError on
    any filter-skipped result (its test_outcome is None), and the git filter
    always produces thousands of those, so dump is unusable for this lane.
    Reading the db directly is also a single query instead of parsing N JSON
    lines. Outcomes are stored as the StrEnum *names* (e.g. 'SKIPPED',
    'KILLED'); callers upper-case before comparing so the parser is immune to
    whether a build stores the name or the value."""
    con = sqlite3.connect(str(session))
    try:
        return con.execute(
            "SELECT ms.module_path, ms.start_pos_row, ms.operator_name, "
            "       ms.definition_name, wr.worker_outcome, wr.test_outcome, wr.output "
            "FROM mutation_specs ms "
            "LEFT JOIN work_results wr ON wr.job_id = ms.job_id"
        ).fetchall()
    finally:
        con.close()


def config_test_command(config_path: Path) -> str:
    """The command cosmic-ray runs once per mutant, read from its own config."""
    for line in config_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("test-command"):
            return stripped.split("=", 1)[1].strip().strip('"')
    raise SystemExit(f"{config_path}: no test-command; cannot price a mutant")


def config_timeout(config_path: Path) -> float:
    """The per-mutant timeout cosmic-ray.toml names: the floor of the one a run uses."""
    with config_path.open("rb") as fh:
        return float(tomllib.load(fh)["cosmic-ray"]["timeout"])


def mutant_timeout(floor: float, unit_seconds: float) -> float:
    """The per-mutant timeout for a run whose unmutated command took `unit_seconds`.

    It must sit well above what a surviving mutant takes, which is the whole
    command: a survivor stopped by the clock is recorded as KILLED. The same
    command varies between runs (70-102 s on CI across two days), so the margin
    is a multiple rather than a constant. It never goes below the configured
    floor, which keeps a short command from being cut off by start-up noise.
    """
    return max(floor, TIMEOUT_FACTOR * unit_seconds)


def measure_mutant_cost(config_path: Path, limit_seconds: float | None = None) -> tuple[float | None, str]:
    """Seconds one mutant can cost, measured rather than assumed.

    cosmic-ray runs the test command once per mutant, and the command carries
    `-x`, so a KILLED mutant returns at the first failing test while a SURVIVING
    one pays for the whole suite. The worst case is therefore one full suite per
    mutant, and the worst case is what a bound has to be built on: an estimate
    that assumes mutants die early is an estimate that stops bounding exactly
    when the diff is weakly tested, which is when this lane has something to say.

    This run is also the baseline: a mutation run over a suite that is red
    without any mutant would count every mutant as killed.

    Returns (seconds, note). Seconds is None when the baseline run does not pass,
    because then the number would price a broken suite rather than a mutant, and
    when it does not finish within `limit_seconds`, because no mutant that costs
    more than the whole budget can be afforded anyway.
    """
    command = config_test_command(config_path)
    start = time.monotonic()
    try:
        proc = subprocess.run(command, shell=True, cwd=REPO, capture_output=True, text=True, timeout=limit_seconds)
    except subprocess.TimeoutExpired:
        return None, f"baseline `{command}` did not finish within {limit_seconds:.0f}s"
    elapsed = time.monotonic() - start
    if proc.returncode != 0:
        return None, f"baseline `{command}` exited {proc.returncode} in {elapsed:.0f}s"
    return elapsed, f"measured `{command}` at {elapsed:.0f}s"


def count_pending(session: Path) -> int:
    """In-scope mutants awaiting exec = mutants with no result row yet.
    Filter-skipped mutants already carry a (SKIPPED) result row and so are
    excluded here."""
    con = sqlite3.connect(str(session))
    try:
        (n,) = con.execute(
            "SELECT COUNT(*) FROM work_items wi "
            "LEFT JOIN work_results wr ON wr.job_id = wi.job_id "
            "WHERE wr.job_id IS NULL"
        ).fetchone()
        return int(n)
    finally:
        con.close()


def pending_specs(session: Path) -> list[tuple[str, str, int, str]]:
    """(job_id, module_path, line, operator) for every work item with no result yet."""
    con = sqlite3.connect(str(session))
    try:
        return con.execute(
            "SELECT ms.job_id, ms.module_path, ms.start_pos_row, ms.operator_name "
            "FROM mutation_specs ms "
            "LEFT JOIN work_results wr ON wr.job_id = ms.job_id "
            "WHERE wr.job_id IS NULL"
        ).fetchall()
    finally:
        con.close()


def unevaluated_annotations(source: str) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """The spans of the annotations in ``source`` that Python never evaluates, as
    ``((row, col), (end_row, end_col))``: rows from 1 and columns in characters from
    0, the positions cosmic-ray records for a mutant (``ast`` counts columns in
    UTF-8 bytes, so they are converted)."""
    tree = ast.parse(source)
    postponed = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )
    lines = source.splitlines()

    def column(row: int, offset: int) -> int:
        return len(lines[row - 1].encode("utf-8")[:offset].decode("utf-8", errors="replace"))

    spans: list[tuple[tuple[int, int], tuple[int, int]]] = []

    def add(node: ast.expr) -> None:
        spans.append(
            (
                (node.lineno, column(node.lineno, node.col_offset)),
                (node.end_lineno, column(node.end_lineno, node.end_col_offset)),
            )
        )

    def walk(node: ast.AST, in_function: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and postponed:
            arguments = node.args
            for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg):
                if arg is not None and arg.annotation is not None:
                    add(arg.annotation)
            if node.returns is not None:
                add(node.returns)
        if isinstance(node, ast.AnnAssign) and (postponed or in_function):
            add(node.annotation)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inside = True
        elif isinstance(node, ast.ClassDef):
            inside = False  # a class body is its own scope; its annotations are evaluated
        else:
            inside = in_function
        for child in ast.iter_child_nodes(node):
            walk(child, inside)

    walk(tree, False)
    return spans


def mark_unevaluated_annotations(session: Path, repo: Path) -> int:
    """Record each pending mutant that lies wholly inside an annotation Python never
    evaluates as SKIPPED, so it is neither sampled nor run. Returns how many."""
    con = sqlite3.connect(str(session))
    try:
        pending = con.execute(
            "SELECT ms.job_id, ms.module_path, ms.start_pos_row, ms.start_pos_col, "
            "       ms.end_pos_row, ms.end_pos_col "
            "FROM mutation_specs ms "
            "LEFT JOIN work_results wr ON wr.job_id = ms.job_id "
            "WHERE wr.job_id IS NULL"
        ).fetchall()
        spans_of: dict[str, list] = {}
        left_out = []
        for job_id, module_path, row, col, end_row, end_col in pending:
            if module_path not in spans_of:
                try:
                    spans_of[module_path] = unevaluated_annotations((repo / module_path).read_text(encoding="utf-8"))
                except (OSError, SyntaxError, UnicodeDecodeError):
                    spans_of[module_path] = []  # unreadable: leave its mutants to run
            start, end = (row, col), (end_row, end_col)
            if any(first <= start and end <= last for first, last in spans_of[module_path]):
                left_out.append(job_id)
        con.executemany(
            "INSERT INTO work_results (job_id, worker_outcome, output) VALUES (?, 'SKIPPED', ?)",
            [(job_id, UNEVALUATED_ANNOTATION_OUTPUT) for job_id in left_out],
        )
        con.commit()
        return len(left_out)
    finally:
        con.close()


def _tiebreak(seed: str, *parts: object) -> str:
    return hashlib.sha256("\x1f".join([seed, *map(str, parts)]).encode("utf-8")).hexdigest()


def choose_sample(specs: list[tuple[str, str, int, str]], limit: int, seed: str) -> list[str]:
    """The job ids to execute when there are more mutants than the lane can run.

    Breadth first: every changed line gets one mutant before any line gets a
    second, so a large diff is measured across its whole surface rather than
    spent on the first file's lines. Within a line, the operator used least so
    far is taken next, so one operator family cannot fill the sample. Everything
    else is ordered by a hash of the seed, which makes the choice deterministic
    without favouring files by name or position.
    """
    if limit <= 0:
        return []
    if len(specs) <= limit:
        return [job_id for job_id, *_ in specs]
    by_line: dict[tuple[str, int], list[tuple[str, str]]] = {}
    for job_id, module_path, line, operator in specs:
        by_line.setdefault((module_path, line), []).append((job_id, operator))
    lines = sorted(by_line, key=lambda key: _tiebreak(seed, *key))
    operator_use: dict[str, int] = {}
    chosen: list[str] = []
    while len(chosen) < limit:
        progressed = False
        for key in lines:
            queue = by_line[key]
            if not queue:
                continue
            pick = min(queue, key=lambda item: (operator_use.get(item[1], 0), _tiebreak(seed, item[0])))
            queue.remove(pick)
            operator_use[pick[1]] = operator_use.get(pick[1], 0) + 1
            chosen.append(pick[0])
            progressed = True
            if len(chosen) == limit:
                break
        if not progressed:
            break
    return chosen


def mark_not_sampled(session: Path, job_ids: list[str]) -> None:
    """Record the left-out mutants as SKIPPED so `cosmic-ray exec` never runs them."""
    con = sqlite3.connect(str(session))
    try:
        con.executemany(
            "INSERT INTO work_results (job_id, worker_outcome, output) VALUES (?, 'SKIPPED', ?)",
            [(job_id, NOT_SAMPLED_OUTPUT) for job_id in job_ids],
        )
        con.commit()
    finally:
        con.close()


def apply_limit(session: Path, limit: int, seed: str) -> dict | None:
    """Reduce the pending work to at most `limit` mutants. Returns the sampling
    record when anything was left out, None when everything fits."""
    specs = pending_specs(session)
    if len(specs) <= limit:
        return None
    keep = set(choose_sample(specs, limit, seed))
    mark_not_sampled(session, [job_id for job_id, *_ in specs if job_id not in keep])
    return {
        "in_scope_total": len(specs),
        "executed": len(keep),
        "mutable_lines": len({(module_path, line) for _, module_path, line, _ in specs}),
        "rule": "one mutant per changed line first, least-used operator within a line, seeded hash for ties",
        "seed": seed,
    }


def classify(session: Path, repo: Path, active: dict[str, dict]) -> dict:
    counts = {
        "skipped_by_filter": 0,
        "skipped_unevaluated_annotation": 0,
        "not_sampled": 0,
        "killed": 0,
        "survived": 0,
        "survived_waived": 0,
        "survived_unwaived": 0,
        "incompetent": 0,
        "worker_error": 0,
        "not_executed": 0,
    }
    survivors: list[dict] = []
    # #1531: how much of the diff a run actually measured. A mutable line is a
    # changed line carrying at least one in-scope mutant (filtered mutants never
    # were in scope); a measured line is one with a mutant that ran to a test
    # verdict. Read after execution, so a mutant that was planned but produced no
    # result does not count as measurement.
    mutable_lines: set[tuple[str, int]] = set()
    measured_lines: set[tuple[str, int]] = set()
    killed_by_timeout = 0
    for module_path, line, operator, function, worker, test, output in _read_session(session):
        w = (worker or "").upper()
        t = (test or "").upper()
        if not (w == "SKIPPED" and output != NOT_SAMPLED_OUTPUT):
            mutable_lines.add((module_path, line))
        if w == "NORMAL":
            measured_lines.add((module_path, line))
        if worker is None:
            counts["not_executed"] += 1
        elif w == "SKIPPED" and output == NOT_SAMPLED_OUTPUT:
            counts["not_sampled"] += 1
        elif w == "SKIPPED" and output == UNEVALUATED_ANNOTATION_OUTPUT:
            counts["skipped_unevaluated_annotation"] += 1
        elif w == "SKIPPED":
            counts["skipped_by_filter"] += 1
        elif w != "NORMAL":
            # exception / abnormal / no-test — an unusable run, NOT a kill.
            counts["worker_error"] += 1
        elif t == "KILLED":
            counts["killed"] += 1
            if output == TIMEOUT_OUTPUT:
                killed_by_timeout += 1
        elif t == "SURVIVED":
            counts["survived"] += 1
            # Match the live survivor against approved waivers by content
            # fingerprint (L2, #295). A waived survivor carries its waiver's
            # classification; an un-waived one is the actionable set that L6
            # (#299) will eventually gate on.
            line_text = mutation_waivers.line_at(repo, module_path, line)
            fp = (
                mutation_waivers.fingerprint(module_path, function, operator, line_text)
                if line_text is not None
                else None
            )
            waiver = active.get(fp) if fp else None
            counts["survived_waived" if waiver else "survived_unwaived"] += 1
            survivors.append(
                {
                    "file": module_path,
                    "line": line,
                    "operator": operator,
                    "function": function,
                    "fingerprint": fp,
                    "waived": waiver is not None,
                    "waiver_id": waiver["id"] if waiver else None,
                    "classification": waiver["classification"] if waiver else None,
                }
            )
        elif t == "INCOMPETENT":
            counts["incompetent"] += 1
        else:  # pragma: no cover - defensive
            counts["worker_error"] += 1
    valid = counts["killed"] + counts["survived"]
    survival_rate = (counts["survived"] / valid) if valid else None
    return {
        "counts": counts,
        # bug-415: not_executed was counted and then left out of the denominator,
        # so a work item that produced no result vanished from the generated
        # count -- the run reported on fewer mutants than it had, and said
        # nothing about the difference. It belongs in the total precisely
        # because it is not in survival_rate: the rate is over what was
        # classified, the total is over what the lane took on.
        "in_scope": (
            valid
            + counts["incompetent"]
            + counts["worker_error"]
            + counts["not_executed"]
        ),
        "survival_rate": survival_rate,
        # Among the killed: the mutants stopped by the per-mutant timeout rather
        # than by a failing test. cosmic-ray counts both as killed; only the
        # second is evidence that a test noticed the change.
        "killed_by_timeout": killed_by_timeout,
        "line_coverage": {
            "mutable_lines": len(mutable_lines),
            "measured_lines": len(measured_lines),
            "ratio": (len(measured_lines) / len(mutable_lines)) if mutable_lines else None,
        },
        "survivors": survivors,
    }


def write_summary(report: dict, path: str | None) -> None:
    """Append a markdown summary to $GITHUB_STEP_SUMMARY (or the given path)."""
    if not path:
        return
    lines = ["## Mutation-diff (advisory)", ""]
    status = report["status"]
    if status != "ok":
        lines += [f"**status:** `{status}` — {report.get('reason', '')}", ""]
    sampling = report.get("sampling")
    if sampling:
        lines += [
            f"**sampled:** {sampling['executed']} of {sampling['in_scope_total']} in-scope mutants executed "
            f"across {sampling['mutable_lines']} mutable lines ({sampling['rule']}).",
            "",
            "_A sample: the survivors below are a lower bound, and mutants that were not run say nothing._",
            "",
        ]
    if report.get("changed_files"):
        lines += [f"**base:** `{report['base']}` · **changed files:** {len(report['changed_files'])}", ""]
    if status == "capped" and report.get("mutant_seconds"):
        lines += [
            f"**price:** {report['in_scope']} mutants × {report['mutant_seconds']}s measured = up to "
            f"{report['in_scope'] * report['mutant_seconds'] / 60:.0f} min · **budget:** "
            f"{report['budget_seconds'] / 60:.0f} min · **affords:** {report.get('affordable')} mutants",
            "",
            "_Not executed. A priced refusal is a measurement; a run killed by the job ceiling is not._",
            "",
        ]
    if status in ("ok", "sampled", "capped", "incomplete"):
        c = report.get("counts", {})
        rate = report.get("survival_rate")
        rate_s = f"{rate:.1%}" if isinstance(rate, float) else "n/a"
        lines += [
            "| generated | killed | survived | survived (un-waived) | incompetent | worker-err | survival-rate |",
            "|---|---|---|---|---|---|---|",
            f"| {report.get('in_scope', 0)} | {c.get('killed', 0)} | {c.get('survived', 0)} "
            f"| {c.get('survived_unwaived', c.get('survived', 0))} | {c.get('incompetent', 0)} "
            f"| {c.get('worker_error', 0)} | {rate_s} |",
            "",
        ]
        if report.get("killed_by_timeout"):
            lines += [
                f"**killed by the timeout:** {report['killed_by_timeout']} of the killed mutants were stopped at the "
                f"{report.get('timeout_seconds')}s limit, not by a failing test — cosmic-ray counts them as killed, "
                "but no test was seen to notice them.",
                "",
            ]
        if c.get("skipped_unevaluated_annotation"):
            lines += [
                f"**left out:** {c['skipped_unevaluated_annotation']} mutants inside annotations Python never "
                "evaluates (no test can kill them), before the sample was drawn.",
                "",
            ]
        cov = report.get("line_coverage") or {}
        if cov.get("mutable_lines"):
            lines += [
                f"**lines measured:** {cov['measured_lines']} of {cov['mutable_lines']} changed lines that carry a "
                f"mutant ({cov['ratio']:.0%})",
                "",
            ]
        wv = report.get("waivers", {})
        if wv:
            lines += [f"_waivers: {wv.get('active', 0)} active of {wv.get('registry_waivers', 0)} in registry_", ""]
        # Un-waived survivors first — those are the actionable set L6 will gate on.
        survivors = sorted(report.get("survivors", []), key=lambda s: s.get("waived", False))
        if survivors:
            lines += ["<details><summary>Survivors (advisory — triage at L2)</summary>", ""]
            lines += ["| file | line | operator | function | waived |", "|---|---|---|---|---|"]
            for s in survivors[:50]:
                mark = f"✅ {s.get('waiver_id')}" if s.get("waived") else "—"
                lines.append(f"| `{s['file']}` | {s['line']} | `{s['operator']}` | {s['function'] or ''} | {mark} |")
            if len(survivors) > 50:
                lines.append(f"| … | | | | _{len(survivors) - 50} more_ |")
            lines += ["", "</details>"]
    lines += ["", "_This lane never fails the build; it measures. Blocking is a later decision (#299)._"]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def emit(report: dict, json_out: str | None, summary_path: str | None) -> None:
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if json_out:
        Path(json_out).write_text(text + "\n", encoding="utf-8")
    print(text)
    write_summary(report, summary_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="Diff base ref (default: $MUTATION_DIFF_BASE or config git-filter branch)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--json-out", default=os.environ.get("MUTATION_DIFF_JSON"))
    parser.add_argument(
        "--cap",
        type=int,
        default=int(os.environ.get("MUTATION_DIFF_CAP", "60")),
        help="Absolute ceiling on in-scope mutants, independent of timing. The budget below is the bound that normally binds.",
    )
    parser.add_argument(
        "--budget-seconds",
        type=int,
        default=int(os.environ.get("MUTATION_DIFF_BUDGET_SECONDS", "900")),
        help=(
            "Wall-clock seconds the mutant execution may occupy. The run prices one mutant by timing an "
            "unmutated suite, converts the budget into a mutant count, and reports 'capped' rather than "
            "starting work it cannot finish. Default 900 leaves headroom under the job's 20-minute ceiling."
        ),
    )
    parser.add_argument(
        "--seed",
        default=os.environ.get("MUTATION_DIFF_SEED", DEFAULT_SEED),
        help="Tie-break seed for the sample taken when the in-scope mutants exceed the limit.",
    )
    parser.add_argument(
        "--session-dir",
        default=os.environ.get("MUTATION_DIFF_SESSION_DIR", str(REPO / ".mutation-diff")),
        help="Scratch dir for the cosmic-ray session (kept off the *.sqlite name so a local db-guard hook does not flag it).",
    )
    parser.add_argument("--waivers", default=str(mutation_waivers.DEFAULT_REGISTRY))
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    base = resolve_base(args.base, config_git_branch(config_path))
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")

    # Approved waivers that currently suppress a survivor (L2, #295). Missing
    # registry -> no waivers; this lane must never fall over because the file is
    # absent.
    waiver_path = Path(args.waivers)
    if waiver_path.exists():
        registry = mutation_waivers.load_registry(waiver_path)
        # bug-419: active_waivers indexes each entry by whatever fingerprint it
        # declares, and the check that a declared fingerprint matches the one the
        # entry's own file / definition / operator / line produce lives in
        # verify() -- which this lane never called. An approved, unexpired,
        # code-present waiver carrying another survivor's fingerprint was
        # therefore applied to that other survivor, understating
        # survived_unwaived in the report that is read as the result. The hard
        # problems are malformed-registry findings that do not heal by waiting,
        # so they stop the lane; the soft ones (expiry, tool drift) stay
        # advisory, which is what they were designed to be.
        problems = mutation_waivers.verify(REPO, registry, date.today())
        hard = [p for p in problems if p.get("severity") == "hard"]
        if hard:
            raise SystemExit(
                "waiver registry is malformed; refusing to apply it:\n"
                + "\n".join(f"  {p['id']}: {p['kind']} — {p['detail']}" for p in hard)
            )
        active = mutation_waivers.active_waivers(REPO, registry, date.today())
    else:
        registry, active = {"waivers": []}, {}

    session_dir = Path(args.session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    session = session_dir / "session"

    base_report = {
        "lane": "mutation-diff-advisory",
        "task": "advisory mutation-diff lane (L1)",
        "base": base,
        "cap": args.cap,
        "tool": {"engine": "cosmic-ray", "version": ENGINE_VERSION},
        "classification_vocabulary": list(SURVIVOR_CLASSIFICATIONS),
        "waivers": {"registry_waivers": len(registry.get("waivers", [])), "active": len(active)},
    }

    changed = production_diff_files(base)
    base_report["changed_files"] = changed
    if not changed:
        emit(
            {**base_report, "status": "skipped", "reason": "no production diff under cpersona/ (test-only or vendored changes are the L3 lane's job)"},
            args.json_out,
            summary_path,
        )
        return 0

    # One unmutated run answers two questions: whether mutation results would be
    # interpretable at all (a red suite counts every mutant as killed), and what
    # one mutant can cost. It used to be two runs, and the first was
    # `cosmic-ray baseline` under the fixed per-mutant timeout, so once the suite
    # outgrew that limit every run stopped here and measured nothing. Flag a red
    # suite loudly, but still exit 0 — this lane never blocks.
    #
    # bug-284: price the work before starting it. A count that fits a limit can
    # still exceed the job's ceiling — on 2026-09-01 a run inside the count cap
    # was killed at 20 minutes and reported nothing at all, so "the measurement
    # did not happen" and "nothing to report" looked the same to the reader.
    unit_seconds, unit_note = measure_mutant_cost(config_path, limit_seconds=args.budget_seconds)
    if unit_seconds is None:
        emit(
            {
                **base_report,
                "status": "baseline-failed",
                "reason": f"{unit_note}; without a passing unmutated suite, mutation results would be uninterpretable",
            },
            args.json_out,
            summary_path,
        )
        return 0
    timeout = mutant_timeout(config_timeout(config_path), unit_seconds)
    run_config = effective_config(config_path, base, session_dir, timeout=timeout)

    run(["cosmic-ray", "init", "--force", str(run_config), str(session)])
    run(["cr-filter-git", "--config", str(run_config), str(session)])
    run(["cr-filter-pragma", str(session)])
    # operators-filter is a no-op while exclude-operators is empty; run it anyway
    # so enabling exclusions later needs no wiring change. Note the positional
    # arg order (session then config) — unlike cr-filter-git's --config flag.
    run(["cr-filter-operators", str(session), str(run_config)], check=False)
    # Before the limit, so the sample is drawn from mutants a test could kill.
    mark_unevaluated_annotations(session, REPO)

    pending = count_pending(session)

    affordable = int(args.budget_seconds // unit_seconds) if unit_seconds > 0 else pending
    limit = min(args.cap, affordable)
    base_report = {
        **base_report,
        "budget_seconds": args.budget_seconds,
        "mutant_seconds": round(unit_seconds, 1),
        "timeout_seconds": round(timeout, 1),
        "affordable": affordable,
    }
    if pending and limit <= 0:
        emit(
            {
                **base_report,
                "status": "capped",
                "reason": (
                    f"{pending} in-scope mutants, but one mutant costs up to {unit_seconds / 60:.0f} min "
                    f"({unit_note}) and the budget is {args.budget_seconds / 60:.0f} min. Not executed."
                ),
                "in_scope": pending,
                "counts": {},
                "survivors": [],
            },
            args.json_out,
            summary_path,
        )
        return 0

    # #383: over the limit, run a deterministic sample rather than nothing. The
    # old behaviour skipped every mutant, so the larger the diff the less it was
    # measured, while the check still read as green.
    sampling = apply_limit(session, limit, args.seed)
    if sampling:
        base_report = {**base_report, "sampling": sampling}

    run(["cosmic-ray", "exec", str(run_config), str(session)])
    result = classify(session, REPO, active)
    # bug-415: "ok" over a run that left work items unexecuted reads as a
    # complete measurement. The counts table is still worth printing -- what is
    # wrong is only the word on top of it.
    unexecuted = result["counts"]["not_executed"]
    if unexecuted:
        status = {
            "status": "incomplete",
            "reason": (
                f"{unexecuted} mutant(s) produced no worker result, so this run measured "
                "less than it took on; treat the figures below as a lower bound"
            ),
        }
    elif sampling:
        status = {
            "status": "sampled",
            "reason": (
                f"{sampling['in_scope_total']} in-scope mutants exceed the limit of {limit} "
                f"(cap={args.cap}, budget affords {affordable}); executed {sampling['executed']}"
            ),
        }
    else:
        status = {"status": "ok"}
    emit({**base_report, **status, **result}, args.json_out, summary_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
