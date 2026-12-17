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
import difflib
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib
import traceback
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mutation_waivers  # noqa: E402  — sibling script, not an installable package
from mutation_lines import IMPORT as IMPORT_NODE  # noqa: E402  — the plugin's name for import time

REPO = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO / "cosmic-ray.toml"

# git pathspecs for the production diff scan. In DEFAULT (non-:(glob)) pathspec
# syntax `*` matches across `/`, so `cpersona/*.py` is recursive and reaches
# top-level modules too — `cpersona/**/*.py` would (wrongly) require a
# subdirectory and miss cpersona/isolation.py while matching vendored files.
# The excludes mirror cosmic-ray.toml so a PR that changes only excluded files
# reads as "no production diff" instead of scoping mutants cosmic-ray would then
# skip. The shared helpers are mutated except the modules the wheel leaves out.
INCLUDE_PATHSPEC = "cpersona/*.py"
EXCLUDED_PATHSPECS = (
    ":(exclude)cpersona/_vendored_mcp_common/llm_provider.py",
    ":(exclude)cpersona/_vendored_mcp_common/mcp_stream_interceptor.py",
    ":(exclude)cpersona/_vendored_mcp_common/mgp_utils.py",
    ":(exclude)cpersona/_vendored_mcp_common/search.py",
    ":(exclude)cpersona/_vendored_mcp_common/semantic_cache.py",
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

# Some places in the code take generated mutants whose survival is nothing a test
# should be written for. They are left out before anything runs and counted
# apart, like the annotations above:
#   initial_value  a number an __init__ gives an attribute before first use,
#                  nudged by one; typically "never" for a timestamp, which the
#                  first real write replaces.
#   frozen_marker  the frozen= flag of a dataclass-style decorator. Only a test
#                  that assigns to the instance can see it, and that would be a
#                  test of the decorator.
#   log_message    anything inside a logging call. The message is for a person
#                  reading a log, not a behaviour: a survivor there is nothing a
#                  test should pin, and a kill says only that the line ran (all
#                  11 kills in the run below were a type error from swapping `+`
#                  on a string).
# Measured on a full run over one sign-in change (1,111 mutants, 80 survivors):
# these kinds held 8 survivors and 11 kills, all of the kills of the last kind.
# Module-level constants are NOT left out, though they looked like the same
# case: nudging one by one was caught by the tests 12 times out of 32 in that
# run (session lifetimes, which tests pin through behaviour), and no rule read
# off the code told the two groups apart, not even whether tests name the
# constant. A surviving constant can be a parameter nobody pinned.
EQUIVALENCE_PRONE_OUTPUT = "mutation-diff: equivalence-prone: "
EQUIVALENCE_PRONE_KINDS = ("initial_value", "frozen_marker", "log_message")
LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "log"})
# The kinds that cover only a nudged number, and the operator that nudges it.
NUMBER_ONLY_KINDS = frozenset({"initial_value"})
NUMBER_OPERATOR = "core/NumberReplacer"

# cosmic-ray records a test command it stopped at the timeout as KILLED, with this
# as its output. A surviving mutant runs the whole command, so a survivor cut off
# by the clock is counted as caught. The `timeout` in cosmic-ray.toml is
# therefore only a floor: each run raises it to this multiple of the unmutated
# command it has just timed, so the limit grows with the suite instead of the
# suite growing into the limit.
TIMEOUT_OUTPUT = "timeout"
TIMEOUT_FACTOR = 3.0

# The pytest plugin (scripts/mutation_lines.py) that maps changed lines to the
# tests that can see them, the file the plan is written to, how much of a test
# run's output a result keeps, and what start-up is assumed to cost when it
# cannot be measured.
LINES_PLUGIN = "mutation_lines"
# What pytest prints when a test file fails to import, and what a mutant that
# does not compile is recorded with.
COLLECTION_ERROR = "ERROR collecting"
NOT_CODE_OUTPUT = "mutation-diff: the mutated code does not compile"
PLAN_FILE = "plan.json"
OUTPUT_TAIL_CHARS = 4000
DEFAULT_STARTUP_SECONDS = 3.0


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


def effective_config(config_path: Path, base: str, session_dir: Path) -> Path:
    """cr-filter-git reads the base branch ONLY from the config. When the runtime
    base differs from the file's value, emit a copy with just that line
    rewritten so the filter diffs against the same ref this script scanned. The
    rewrite is a single controlled substitution on our own file — not a TOML
    round-trip — so it cannot perturb any other field. (The per-mutant timeout
    is no longer cosmic-ray's: each mutant carries its own, see plan().)"""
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
    if new_text == text:
        return config_path
    out = session_dir / "cosmic-ray.effective.toml"
    out.write_text(new_text)
    return out


def production_diff_files(base: str) -> list[str]:
    """Changed *.py under cpersona/, minus the files in EXCLUDED_PATHSPECS."""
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


def config_timeout(config_path: Path) -> float:
    """The per-mutant timeout cosmic-ray.toml names: the floor of the one a run uses."""
    with config_path.open("rb") as fh:
        return float(tomllib.load(fh)["cosmic-ray"]["timeout"])


def mutant_timeout(floor: float, unit_seconds: float) -> float:
    """The per-mutant timeout for a mutant whose tests take `unit_seconds` unmutated.

    It must sit well above what a surviving mutant takes, which is its whole
    command: a survivor stopped by the clock is recorded as KILLED. The same
    command varies between runs (70-102 s on CI across two days), so the margin
    is a multiple rather than a constant. It never goes below the configured
    floor, which keeps a short command from being cut off by start-up noise.
    """
    return max(floor, TIMEOUT_FACTOR * unit_seconds)


def pytest_command(node_ids: list[str] | None) -> list[str]:
    """The command one mutant runs: the tests that can see it, or the whole suite.

    `-x` stops at the first failing test, so a killed mutant returns early; a
    surviving one pays for every test it was given."""
    return [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *(node_ids or [])]


def draw_line_map(files: list[str], out: Path, limit_seconds: float | None) -> tuple[dict | None, float, str]:
    """Run the whole suite once, unmutated, recording which tests can see each
    changed file (scripts/mutation_lines.py). Returns (map, seconds, note).

    This run is also the baseline: over a suite that is red without any mutant,
    every mutant would read as killed. The map is None when the run does not
    pass, or does not finish within `limit_seconds`."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO / "scripts"), env.get("PYTHONPATH", "")) if p)
    env["MUTATION_LINES_FILES"] = os.pathsep.join(files)
    env["MUTATION_LINES_OUT"] = str(out)
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", LINES_PLUGIN]
    shown = "the unmutated suite"
    start = time.monotonic()
    try:
        proc = subprocess.run(command, cwd=REPO, env=env, capture_output=True, text=True, timeout=limit_seconds)
    except subprocess.TimeoutExpired:
        return None, time.monotonic() - start, f"{shown} did not finish within {limit_seconds:.0f}s"
    elapsed = time.monotonic() - start
    if proc.returncode != 0:
        tail = " | ".join(proc.stdout.strip().splitlines()[-3:])
        return None, elapsed, f"{shown} exited {proc.returncode} in {elapsed:.0f}s ({tail})"
    return json.loads(out.read_text(encoding="utf-8")), elapsed, f"measured {shown} at {elapsed:.0f}s"


def _address(node_id: str) -> str:
    """The test function a node id belongs to, without its parameters. Ids of
    parametrized cases are not always valid on a command line; the function is,
    and running all its cases only adds tests."""
    return node_id.split("[", 1)[0]


def names_defined_at(source: str, row: int) -> set[str]:
    """The names the module-level statement covering ``row`` binds: assignment
    targets, or the function or class a decorator or default value belongs to."""
    names: set[str] = set()
    for node in ast.parse(source).body:
        first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
        if not first <= row <= node.end_lineno:
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
    return names


class MentionIndex:
    """Which test functions mention a name in their own body. Built lazily from
    the test files the map ran, so only files that matter are parsed."""

    def __init__(self, addresses: list[str]) -> None:
        self.by_file: dict[str, list[str]] = {}
        for address in addresses:
            self.by_file.setdefault(address.split("::", 1)[0], []).append(address)
        self._bodies: dict[str, dict[str, str]] = {}

    def _functions(self, path: str) -> dict[str, str]:
        if path not in self._bodies:
            bodies: dict[str, str] = {}
            try:
                source = (REPO / path).read_text(encoding="utf-8")
                tree = ast.parse(source)
            except (OSError, SyntaxError, UnicodeDecodeError):
                tree, source = None, ""
            lines = source.splitlines()

            def visit(nodes, prefix: str) -> None:
                for node in nodes:
                    if isinstance(node, ast.ClassDef):
                        visit(node.body, f"{prefix}{node.name}::")
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        bodies[f"{path}::{prefix}{node.name}"] = "\n".join(lines[node.lineno - 1 : node.end_lineno])

            if tree is not None:
                visit(tree.body, "")
            self._bodies[path] = bodies
        return self._bodies[path]

    def mentioning(self, names: set[str]) -> set[str]:
        if not names:
            return set()
        pattern = re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(names))) + r")\b")
        found: set[str] = set()
        for path, addresses in self.by_file.items():
            bodies = self._functions(path)
            found.update(a for a in addresses if pattern.search(bodies.get(a, "")))
        return found


def select_tests(
    line_map: dict,
    module_path: str,
    first_row: int,
    last_row: int,
    index: MentionIndex | None = None,
    source: str | None = None,
) -> tuple[str, list[str] | None, list[str]]:
    """How the tests for a mutant on rows first_row..last_row were chosen, the
    test functions to run first (None = the whole suite), and the ones to run
    only if the mutant survives those.

    "line"   the tests that executed one of those rows.
    "module" the row ran only when the module was imported (a constant, a
             decorator, a default value). Its effect reaches whatever uses the
             module, so: every test that executed any row of it, and every test
             function that names what the row defines (a test can read
             `module.LIMIT`, or call code elsewhere that reads it, without
             executing a row of this module).
    "suite"  no test executed the row; the whole suite runs, as it always did.
    The second list is the tests that read the file's text without executing
    it (structural checks, `inspect.getsource`). They see a mutant only through
    its text, so they run only when the first list did not kill it: on a large
    change they doubled the price of every mutant to decide a few."""
    by_line = line_map.get("lines", {}).get(module_path, {})
    durations = line_map.get("durations", {})
    seen: set[str] = set()
    imported = False
    for row in range(first_row, last_row + 1):
        for node_id in by_line.get(str(row), ()):
            if node_id == IMPORT_NODE:
                imported = True
            else:
                seen.add(node_id)
    if seen:
        how = "line"
    elif imported:
        how = "module"
        for node_ids in by_line.values():
            seen.update(n for n in node_ids if n != IMPORT_NODE)
    else:
        return "suite", None, []

    def by_cost(node_ids) -> list[str]:
        cost: dict[str, float] = {}
        for node_id in node_ids:
            cost[_address(node_id)] = cost.get(_address(node_id), 0.0) + durations.get(node_id, 0.0)
        # Quickest first: under -x a killed mutant returns at its first failing test.
        return sorted(cost, key=lambda f: (cost[f], f))

    first = by_cost(seen)
    if how == "module" and index is not None and source is not None:
        named = index.mentioning(names_defined_at(source, first_row)) - set(first)
        first = by_cost({n for n in durations if _address(n) in set(first) | named})
    readers = [r for r in by_cost(line_map.get("readers", {}).get(module_path, ())) if r not in set(first)]
    return how, first, readers


def estimate_seconds(line_map: dict, node_ids: list[str] | None, startup: float) -> float:
    """What a surviving mutant costs: start-up plus every test it runs."""
    durations = line_map.get("durations", {})
    if node_ids is None:
        return startup + sum(durations.values())
    wanted = set(node_ids)
    return startup + sum(s for n, s in durations.items() if _address(n) in wanted)


def run_tests(command: list[str], timeout: float) -> tuple[str, str]:
    """Run one mutant's tests. Returns (test outcome name, output).

    Unlike cosmic-ray's runner, which counts every non-zero exit as a kill, only
    a test that failed counts: pytest's "tests failed" (1), "interrupted" (2, a
    collection error over the whole suite), and a usage error (4) whose output
    shows a test file failing to import, which is what a named test's module
    does when the mutant breaks its import. An internal error (3), any other
    usage error (4) or no tests collected (5) measured nothing, so they are
    INCOMPETENT. A run cut off by the timeout is
    KILLED, with TIMEOUT_OUTPUT as its output so the report can tell it apart.
    The tests run in their own process group so a timeout also stops whatever
    they started; otherwise a child holding the output pipe keeps this waiting."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.Popen(
        command, cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True
    )
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        return "KILLED", TIMEOUT_OUTPUT
    tail = output[-OUTPUT_TAIL_CHARS:]
    if proc.returncode == 0:
        return "SURVIVED", tail
    if proc.returncode in (1, 2) or (proc.returncode == 4 and COLLECTION_ERROR in output):
        return "KILLED", tail
    return "INCOMPETENT", tail


def run_mutant(mutation, node_ids: list[str] | None, timeout: float, readers: list[str] | None = None) -> dict:
    """Apply one cosmic-ray mutation to its file, run its tests (then, if it
    survived them, the tests that read the file's text), put the file back."""
    import cosmic_ray.plugins
    from cosmic_ray.mutating import use_mutation

    try:
        operator = cosmic_ray.plugins.get_operator(mutation.operator_name)(**(mutation.operator_args or {}))
        # cosmic-ray records module paths from the repository root; the tests run
        # there too (run_tests), so nothing needs the process to change directory.
        with use_mutation(REPO / mutation.module_path, operator, mutation.occurrence) as (original, mutated):
            if mutated is None:
                return {"worker_outcome": "NO_TEST", "test_outcome": None, "output": None, "diff": None}
            try:
                compile(mutated, mutation.module_path, "exec")
            except SyntaxError as exc:
                # cosmic-ray can produce code that does not parse (8.4.6 reads the
                # `**` of `{**d}` as the power operator). Such a mutant is no
                # change to behaviour at all, so it is not a kill either.
                return {"worker_outcome": "NORMAL", "test_outcome": "INCOMPETENT", "output": f"{NOT_CODE_OUTPUT}: {exc}", "diff": None}
            outcome, output = run_tests(pytest_command(node_ids), timeout)
            if outcome == "SURVIVED" and readers:
                outcome, output = run_tests(pytest_command(readers), timeout)
            diff = "".join(
                difflib.unified_diff(
                    original.splitlines(keepends=True),
                    mutated.splitlines(keepends=True),
                    fromfile=f"{mutation.module_path} [original]",
                    tofile=f"{mutation.module_path} [mutated]",
                    n=0,
                )
            )
        return {"worker_outcome": "NORMAL", "test_outcome": outcome, "output": output, "diff": diff}
    except Exception:  # noqa: BLE001 - one broken mutant must not end the shard
        return {
            "worker_outcome": "EXCEPTION",
            "test_outcome": "INCOMPETENT",
            "output": traceback.format_exc()[-OUTPUT_TAIL_CHARS:],
            "diff": None,
        }


def assign_shards(items: list[dict], shard_seconds: float, max_shards: int) -> int:
    """Spread the mutants over as few shards as keep each under `shard_seconds`
    (at most `max_shards`), longest first onto the least loaded shard. Sets each
    item's "shard" and returns the number of shards. Deterministic: ties go by
    job id, then by shard number."""
    total = sum(item["estimate"] for item in items)
    shards = max(1, min(max_shards, math.ceil(total / shard_seconds) if shard_seconds > 0 else max_shards))
    loads = [0.0] * shards
    for item in sorted(items, key=lambda i: (-i["estimate"], i["job_id"])):
        shard = min(range(shards), key=lambda s: (loads[s], s))
        item["shard"] = shard
        loads[shard] += item["estimate"]
    return shards


def pending_rows(session: Path) -> list[tuple[str, str, int, int]]:
    """(job_id, module_path, first row, last row) for every work item with no result yet."""
    con = sqlite3.connect(str(session))
    try:
        return con.execute(
            "SELECT ms.job_id, ms.module_path, ms.start_pos_row, ms.end_pos_row "
            "FROM mutation_specs ms "
            "LEFT JOIN work_results wr ON wr.job_id = ms.job_id "
            "WHERE wr.job_id IS NULL"
        ).fetchall()
    finally:
        con.close()


def measure_startup(node_id: str | None) -> float:
    """Seconds a mutant's command spends before its first test: interpreter,
    conftest and collection. Timed on one quick test, unmutated."""
    if node_id is None:
        return DEFAULT_STARTUP_SECONDS
    start = time.monotonic()
    proc = subprocess.run(pytest_command([node_id]), cwd=REPO, capture_output=True, text=True)
    elapsed = time.monotonic() - start
    return elapsed if proc.returncode == 0 else DEFAULT_STARTUP_SECONDS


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


def char_column(lines: list[str], row: int, offset: int) -> int:
    """The character column of a UTF-8 byte offset on ``row`` (from 1): ``ast``
    counts columns in bytes, cosmic-ray in characters."""
    return len(lines[row - 1].encode("utf-8")[:offset].decode("utf-8", errors="replace"))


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
        return char_column(lines, row, offset)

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


def _is_number_expression(node: ast.expr) -> bool:
    """A literal number, or one built only from literal numbers: ``30``, ``-1.0``,
    ``64 * 1024``, ``[0.0]``. Booleans are not numbers here (``True`` is a flag)."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float)) and not isinstance(node.value, bool)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        return _is_number_expression(node.operand)
    if isinstance(node, ast.BinOp):
        return _is_number_expression(node.left) and _is_number_expression(node.right)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return bool(node.elts) and all(_is_number_expression(e) for e in node.elts)
    return False


def _is_logging_call(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    owner = node.func.value
    return (
        node.func.attr in LOG_METHODS
        and isinstance(owner, ast.Name)
        and (owner.id == "logging" or owner.id.lower().endswith("logger"))
    )


def equivalence_prone_spans(source: str) -> list[tuple[str, tuple[int, int], tuple[int, int]]]:
    """The places in ``source`` where a generated mutant almost never changes what a
    test can observe, as ``(kind, (row, col), (end_row, end_col))`` in the positions
    cosmic-ray records (see ``unevaluated_annotations``). The kinds are in
    EQUIVALENCE_PRONE_KINDS, with the reason each is left out."""
    tree = ast.parse(source)
    lines = source.splitlines()

    def column(row: int, offset: int) -> int:
        return char_column(lines, row, offset)

    spans: list[tuple[str, tuple[int, int], tuple[int, int]]] = []

    def add(kind: str, node: ast.AST) -> None:
        spans.append(
            (
                kind,
                (node.lineno, column(node.lineno, node.col_offset)),
                (node.end_lineno, column(node.end_lineno, node.end_col_offset)),
            )
        )

    def assigned_value(node: ast.AST) -> ast.expr | None:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            return node.value
        return None

    def walk(node: ast.AST, scope: str) -> None:
        # scope: "module" / "class" for the bodies that run once at definition,
        # "init" inside an __init__, "function" inside any other function.
        value = assigned_value(node)
        if value is not None and scope == "init" and _is_number_expression(value):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if all(
                isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == "self"
                for t in targets
            ):
                add("initial_value", value)
        if isinstance(node, ast.ClassDef):
            for decorator in node.decorator_list:
                if isinstance(decorator, ast.Call):
                    for keyword in decorator.keywords:
                        if keyword.arg == "frozen":
                            add("frozen_marker", keyword.value)
        if _is_logging_call(node):
            add("log_message", node)
            return  # everything inside is the message
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inner = "init" if node.name == "__init__" and scope == "class" else "function"
        elif isinstance(node, ast.ClassDef):
            inner = "class"
        else:
            inner = scope
        for child in ast.iter_child_nodes(node):
            walk(child, inner)

    walk(tree, "module")
    return spans


def mark_equivalence_prone(session: Path, repo: Path) -> dict[str, int]:
    """Record each pending mutant that lies wholly inside an equivalence-prone place
    as SKIPPED, with its kind in the output. Returns how many of each kind."""
    con = sqlite3.connect(str(session))
    try:
        pending = con.execute(
            "SELECT ms.job_id, ms.module_path, ms.start_pos_row, ms.start_pos_col, "
            "       ms.end_pos_row, ms.end_pos_col, ms.operator_name "
            "FROM mutation_specs ms "
            "LEFT JOIN work_results wr ON wr.job_id = ms.job_id "
            "WHERE wr.job_id IS NULL"
        ).fetchall()
        spans_of: dict[str, list] = {}
        left_out: list[tuple[str, str]] = []
        for job_id, module_path, row, col, end_row, end_col, operator in pending:
            if module_path not in spans_of:
                try:
                    spans_of[module_path] = equivalence_prone_spans((repo / module_path).read_text(encoding="utf-8"))
                except (OSError, SyntaxError, UnicodeDecodeError):
                    spans_of[module_path] = []  # unreadable: leave its mutants to run
            start, end = (row, col), (end_row, end_col)
            for kind, first, last in spans_of[module_path]:
                if kind in NUMBER_ONLY_KINDS and operator != NUMBER_OPERATOR:
                    continue
                if first <= start and end <= last:
                    left_out.append((job_id, kind))
                    break
        con.executemany(
            "INSERT INTO work_results (job_id, worker_outcome, output) VALUES (?, 'SKIPPED', ?)",
            [(job_id, EQUIVALENCE_PRONE_OUTPUT + kind) for job_id, kind in left_out],
        )
        con.commit()
        counts = {kind: 0 for kind in EQUIVALENCE_PRONE_KINDS}
        for _, kind in left_out:
            counts[kind] += 1
        return counts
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
    return sample_order(specs, seed)[:limit]


def sample_order(specs: list[tuple[str, str, int, str]], seed: str) -> list[str]:
    """Every job id, in the order choose_sample takes them."""
    by_line: dict[tuple[str, int], list[tuple[str, str]]] = {}
    for job_id, module_path, line, operator in specs:
        by_line.setdefault((module_path, line), []).append((job_id, operator))
    lines = sorted(by_line, key=lambda key: _tiebreak(seed, *key))
    operator_use: dict[str, int] = {}
    chosen: list[str] = []
    while True:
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
        if not progressed:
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


def apply_limit(session: Path, items: dict[str, dict], capacity: float, cap: int, seed: str) -> dict | None:
    """Reduce the pending work to what `capacity` seconds (and `cap` mutants)
    afford, taking mutants in sample order and passing over any that no longer
    fit. Returns the sampling record (with the kept ids under "kept") when
    anything was left out, None when everything fits."""
    specs = pending_specs(session)
    total = sum(items[job_id]["estimate"] for job_id, *_ in specs)
    if len(specs) <= cap and total <= capacity:
        return None
    kept: list[str] = []
    spent = 0.0
    for job_id in sample_order(specs, seed):
        if len(kept) >= cap:
            break
        cost = items[job_id]["estimate"]
        if spent + cost > capacity:
            continue
        kept.append(job_id)
        spent += cost
    keep = set(kept)
    mark_not_sampled(session, [job_id for job_id, *_ in specs if job_id not in keep])
    return {
        "in_scope_total": len(specs),
        "executed": len(keep),
        "mutable_lines": len({(module_path, line) for _, module_path, line, _ in specs}),
        "rule": "one mutant per changed line first, least-used operator within a line, seeded hash for ties; "
        "a mutant that no longer fits the budget is passed over",
        "seed": seed,
        "kept": keep,
    }


def classify(session: Path, repo: Path, active: dict[str, dict]) -> dict:
    counts = {
        "skipped_by_filter": 0,
        "skipped_unevaluated_annotation": 0,
        "skipped_equivalence_prone": 0,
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
        elif w == "SKIPPED" and (output or "").startswith(EQUIVALENCE_PRONE_OUTPUT):
            counts["skipped_equivalence_prone"] += 1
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
    selection = report.get("selection")
    if selection:
        lines += [
            f"**tests per mutant:** the tests that executed its line for {selection.get('line', 0)}, every test "
            f"of its module for {selection.get('module', 0)} (lines that run only on import), the whole suite "
            f"for {selection.get('suite', 0)} · **shards:** {report.get('shards', 0)} · **priced at:** "
            f"{report.get('estimate_seconds', 0) / 60:.0f} min if every mutant survived "
            f"(start-up {report.get('startup_seconds')}s each)",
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
                f"**killed by the timeout:** {report['killed_by_timeout']} of the killed mutants were stopped at "
                "their time limit, not by a failing test — counted as killed, but no test was seen to notice them.",
                "",
            ]
        prone = report.get("equivalence_prone") or {}
        if any(prone.values()):
            lines += [
                "**left out as equivalence-prone:** "
                + ", ".join(f"{n} {kind.replace('_', ' ')}" for kind, n in prone.items() if n)
                + " (survivors there are nothing a test should pin).",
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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "step",
        nargs="?",
        default="all",
        choices=("all", "plan", "run", "report"),
        help="plan, run one shard, or report; 'all' does the three in this process (one shard)",
    )
    parser.add_argument("--base", help="Diff base ref (default: $MUTATION_DIFF_BASE or config git-filter branch)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--json-out", default=os.environ.get("MUTATION_DIFF_JSON"))
    parser.add_argument(
        "--cap",
        type=int,
        default=int(os.environ.get("MUTATION_DIFF_CAP", "5000")),
        help="Absolute ceiling on in-scope mutants, independent of timing. The budget below is the bound that normally binds.",
    )
    parser.add_argument(
        "--budget-seconds",
        type=int,
        default=int(os.environ.get("MUTATION_DIFF_BUDGET_SECONDS", "900")),
        help=(
            "Seconds one shard's mutants may take if every one survives (each mutant is priced at "
            "start-up plus the measured time of the tests it runs). Also bounds the unmutated run. "
            "Default 900 leaves headroom under a shard job's 30-minute ceiling."
        ),
    )
    parser.add_argument(
        "--max-shards",
        type=int,
        default=int(os.environ.get("MUTATION_DIFF_MAX_SHARDS", "8")),
        help="How many shards the plan may spread the mutants over. Past that, a deterministic sample runs.",
    )
    parser.add_argument("--shard", type=int, default=0, help="The shard 'run' executes.")
    parser.add_argument(
        "--seed",
        default=os.environ.get("MUTATION_DIFF_SEED", DEFAULT_SEED),
        help="Tie-break seed for the sample taken when the in-scope mutants exceed the limit.",
    )
    parser.add_argument(
        "--session-dir",
        default=os.environ.get("MUTATION_DIFF_SESSION_DIR", str(REPO / ".mutation-diff")),
        help=(
            "Where the plan, the cosmic-ray session and the shard results live (kept off the *.sqlite "
            "name so a local db-guard hook does not flag it). The run and report steps read the plan from here."
        ),
    )
    parser.add_argument("--waivers", default=str(mutation_waivers.DEFAULT_REGISTRY))
    return parser


def _active_waivers(path: Path) -> tuple[dict, dict]:
    """The registry and its approved waivers, verified first (bug-419).

    active_waivers indexes each entry by whatever fingerprint it declares, and
    the check that a declared fingerprint matches the one the entry's own file /
    definition / operator / line produce lives in verify(). An approved,
    unexpired, code-present waiver carrying another survivor's fingerprint would
    otherwise be applied to that other survivor, understating survived_unwaived
    in the report that is read as the result. The hard problems are
    malformed-registry findings that do not heal by waiting, so they stop the
    lane; the soft ones (expiry, tool drift) stay advisory. A missing registry
    means no waivers; this lane must never fall over because the file is absent."""
    if not path.exists():
        return {"waivers": []}, {}
    registry = mutation_waivers.load_registry(path)
    problems = mutation_waivers.verify(REPO, registry, date.today())
    hard = [p for p in problems if p.get("severity") == "hard"]
    if hard:
        raise SystemExit(
            "waiver registry is malformed; refusing to apply it:\n"
            + "\n".join(f"  {p['id']}: {p['kind']} — {p['detail']}" for p in hard)
        )
    return registry, mutation_waivers.active_waivers(REPO, registry, date.today())


def _write_github_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")


def plan(args, registry: dict, active: dict) -> dict:
    """Build the session, draw the map, and decide each mutant's tests, timeout
    and shard. Writes PLAN_FILE into the session dir and returns the plan. A plan
    with a "status" ended the lane early (nothing to run, or nothing it could)."""
    config_path = Path(args.config)
    base = resolve_base(args.base, config_git_branch(config_path))
    session_dir = Path(args.session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    session = session_dir / "session"
    report = {
        "lane": "mutation-diff-advisory",
        "task": "advisory mutation-diff lane (L1)",
        "base": base,
        "cap": args.cap,
        "tool": {"engine": "cosmic-ray", "version": ENGINE_VERSION},
        "classification_vocabulary": list(SURVIVOR_CLASSIFICATIONS),
        "waivers": {"registry_waivers": len(registry.get("waivers", [])), "active": len(active)},
    }

    def finish(result: dict) -> dict:
        (session_dir / PLAN_FILE).write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _write_github_output("shards", json.dumps(list(range(result.get("shards", 0)))))
        return result

    changed = production_diff_files(base)
    report["changed_files"] = changed
    if not changed:
        return finish(
            {
                "report": {
                    **report,
                    "status": "skipped",
                    "reason": "no production diff under cpersona/ (test-only changes, and changes to modules the wheel leaves out, are the L3 lane's job)",
                },
                "items": {},
                "shards": 0,
            }
        )

    # bug-284: price the work before starting it, and run nothing over a suite
    # that is red unmutated. One run does both, and draws the map besides.
    line_map, suite_seconds, note = draw_line_map(changed, session_dir / "lines.json", args.budget_seconds)
    if line_map is None:
        return finish(
            {
                "report": {
                    **report,
                    "status": "baseline-failed",
                    "reason": f"{note}; without a passing unmutated suite, mutation results would be uninterpretable",
                },
                "items": {},
                "shards": 0,
            }
        )
    report["suite_seconds"] = round(suite_seconds, 1)

    run_config = effective_config(config_path, base, session_dir)
    run(["cosmic-ray", "init", "--force", str(run_config), str(session)])
    run(["cr-filter-git", "--config", str(run_config), str(session)])
    run(["cr-filter-pragma", str(session)])
    # operators-filter is a no-op while exclude-operators is empty; run it anyway
    # so enabling exclusions later needs no wiring change. Note the positional
    # arg order (session then config) — unlike cr-filter-git's --config flag.
    run(["cr-filter-operators", str(session), str(run_config)], check=False)
    # Before the limit, so the sample is drawn from mutants a test could kill.
    mark_unevaluated_annotations(session, REPO)
    report["equivalence_prone"] = mark_equivalence_prone(session, REPO)

    floor = config_timeout(config_path)
    index = MentionIndex(sorted({_address(n) for n in line_map.get("durations", {})}))
    sources: dict[str, str] = {}
    chosen = {}
    for job_id, module_path, first_row, last_row in pending_rows(session):
        if module_path not in sources:
            sources[module_path] = (REPO / module_path).read_text(encoding="utf-8")
        chosen[job_id] = select_tests(line_map, module_path, first_row, last_row, index, sources[module_path])
    # Each list starts with its quickest test; the quickest of those prices start-up.
    firsts = [node_ids[0] for _, node_ids, _ in chosen.values() if node_ids]
    quickest = min(firsts, key=lambda f: (estimate_seconds(line_map, [f], 0.0), f)) if firsts else None
    startup = measure_startup(quickest) if chosen else 0.0
    items: dict[str, dict] = {}
    for job_id, (how, node_ids, readers) in chosen.items():
        # Priced on the first list: the readers run only for the few the first
        # list does not kill, and the shard job's ceiling is twice the budget.
        estimate = estimate_seconds(line_map, node_ids, startup)
        items[job_id] = {
            "how": how,
            "tests": node_ids,
            "readers": readers,
            "estimate": round(estimate, 2),
            "timeout": round(mutant_timeout(floor, max(estimate, estimate_seconds(line_map, readers, startup))), 1),
        }

    capacity = args.budget_seconds * args.max_shards
    sampling = apply_limit(session, items, capacity, args.cap, args.seed)
    if sampling:
        report["sampling"] = sampling
        items = {job_id: item for job_id, item in items.items() if job_id in sampling["kept"]}
        del sampling["kept"]
    listed = [{"job_id": job_id, **item} for job_id, item in items.items()]
    shards = assign_shards(listed, args.budget_seconds, args.max_shards) if listed else 0
    for item in listed:
        items[item["job_id"]]["shard"] = item["shard"]
    report.update(
        {
            "budget_seconds": args.budget_seconds,
            "startup_seconds": round(startup, 2),
            "selection": {how: sum(1 for i in items.values() if i["how"] == how) for how in ("line", "module", "suite")},
            "estimate_seconds": round(sum(i["estimate"] for i in items.values()), 1),
            "shards": shards,
        }
    )
    if not items and sampling:
        report.update(
            {
                "status": "capped",
                "reason": f"the budget ({args.budget_seconds}s x {args.max_shards} shards) affords no mutant",
            }
        )
    return finish({"report": report, "items": items, "shards": shards})


def run_shard(session_dir: Path, shard: int) -> int:
    """Execute this shard's mutants, appending one JSON line per result as it goes,
    so a shard stopped by the job's ceiling still leaves what it measured."""
    from cosmic_ray.work_db import WorkDB, use_db

    planned = json.loads((session_dir / PLAN_FILE).read_text(encoding="utf-8"))
    mine = {job_id: item for job_id, item in planned["items"].items() if item.get("shard") == shard}
    out = session_dir / f"results-{shard}.jsonl"
    done = 0
    with use_db(str(session_dir / "session"), WorkDB.Mode.open) as db, out.open("a", encoding="utf-8") as fh:
        for work_item in db.pending_work_items:
            item = mine.get(work_item.job_id)
            if item is None:
                continue
            (mutation,) = work_item.mutations
            result = run_mutant(mutation, item["tests"], item["timeout"], item.get("readers"))
            fh.write(json.dumps({"job_id": work_item.job_id, **result}) + "\n")
            fh.flush()
            done += 1
    print(f"mutation-diff: shard {shard} ran {done} of {len(mine)} mutants")
    return done


def store_results(session: Path, session_dir: Path) -> int:
    """Write every shard's results into the session. Returns how many."""
    rows = []
    for path in sorted(session_dir.glob("results-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                rows.append((r["job_id"], r["worker_outcome"], r["test_outcome"], r["output"], r["diff"]))
    con = sqlite3.connect(str(session))
    try:
        con.executemany(
            "INSERT INTO work_results (job_id, worker_outcome, test_outcome, output, diff) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()
    finally:
        con.close()
    return len(rows)


def report(session_dir: Path, active: dict) -> dict:
    planned = json.loads((session_dir / PLAN_FILE).read_text(encoding="utf-8"))
    base_report = planned["report"]
    if "status" in base_report:
        return base_report
    session = session_dir / "session"
    store_results(session, session_dir)
    result = classify(session, REPO, active)
    # bug-415: "ok" over a run that left work items unexecuted reads as a
    # complete measurement. The counts table is still worth printing -- what is
    # wrong is only the word on top of it.
    unexecuted = result["counts"]["not_executed"]
    sampling = base_report.get("sampling")
    if unexecuted:
        status = {
            "status": "incomplete",
            "reason": (
                f"{unexecuted} mutant(s) produced no result (a shard did not finish), so this run "
                "measured less than it took on; treat the figures below as a lower bound"
            ),
        }
    elif sampling:
        status = {
            "status": "sampled",
            "reason": (
                f"{sampling['in_scope_total']} in-scope mutants exceed what {base_report['shards']} shard(s) "
                f"of {base_report['budget_seconds']}s afford; executed {sampling['executed']}"
            ),
        }
    else:
        status = {"status": "ok"}
    return {**base_report, **status, **result}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    session_dir = Path(args.session_dir)
    if args.step == "run":
        run_shard(session_dir, args.shard)
        return 0
    registry, active = _active_waivers(Path(args.waivers))
    if args.step in ("plan", "all"):
        if args.step == "all":
            args.max_shards = 1  # one process: there is one shard
        planned = plan(args, registry, active)
        print(f"mutation-diff: planned {len(planned['items'])} mutants over {planned['shards']} shard(s)")
        if args.step == "plan":
            return 0
        if planned["items"]:
            run_shard(session_dir, 0)
    emit(report(session_dir, active), args.json_out, summary_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
