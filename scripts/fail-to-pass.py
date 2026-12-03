#!/usr/bin/env python3
"""Fail-to-pass check for pull requests that fix a registered defect.

A pull request that adds a fixed entry to qa/issue-registry.json claims that its
tests catch the defect: with the fix reverted, they fail. That claim was
self-reported. This script checks it: it runs the test functions the pull
request added or changed against the code from before the fix (the base
commit's tree with the pull request's tests/ directory laid over it), and fails
when every test attributed to an entry passes there. Such tests would have been
green with the defect still present, so they do not pin the fix.

Only that case fails. A test that cannot run on the old code (an import of a
name the fix introduced, a fixture the old tree lacks) says nothing either way
and is reported as inconclusive, not as a failure; a test that fails there for
something other than an assertion is reported as caught, marked weak, because
the failure may come from the missing name rather than from the defect. The
check answers "do these tests fail without the fix", which is necessary for
pinning a fix and not sufficient: mutation testing answers the rest.

Attribution: a fixed entry's fix_note names the tests that fail when the fix is
reverted (the registry's convention). The changed tests it names are that
entry's tests. Changed tests no entry names form one shared pool for the
entries that name none. An entry whose fix lives in tests/ (a test-isolation or
test-teeth defect) is out of scope: the overlay keeps the fixed tests, so
reverting the code does not revert the fix.

The old tree must be the code that runs. The tests are executed from the old
tree's root, which puts that tree first on sys.path, and a probe plugin records
every module the run loaded. A module loaded from the pull request's checkout,
outside the interpreter's own prefix, means the run measured the new code; that
is reported as an error (exit 2), never as a pass.

Exit codes: 0 = no entry missed (or nothing to check), 1 = an entry's tests all
passed on the old code, 2 = the check could not measure what it claims to.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
REGISTRY = "qa/issue-registry.json"
TESTS_DIR = "tests"

# Outcome classes for one test function run on the old code.
RED = "red"            # failed on an assertion (or an expected exception that never came)
RED_OTHER = "red-other"  # failed on another exception: caught, but possibly by a missing name
GREEN = "green"        # passed: with the defect present, this test does not notice it
ERROR = "error"        # setup, teardown or collection failed: says nothing
SKIPPED = "skipped"    # skipped or xfailed: says nothing
NOT_RUN = "not-run"    # pytest reported nothing for it: says nothing

# Per-entry verdicts.
CAUGHT = "caught"
CAUGHT_WEAK = "caught-weak"
MISSED = "missed"
INCONCLUSIVE = "inconclusive"
NO_TESTS = "no-tests"

_TEST_NAME = re.compile(r"\btest_\w+")
# Exception type names that mean the test's own check failed. `Failed` is what
# pytest raises for pytest.fail() and for pytest.raises() that saw no exception.
_ASSERTION_TYPES = frozenset({"AssertionError", "Failed"})


# --------------------------------------------------------------------------
# What the pull request registered
# --------------------------------------------------------------------------

def newly_fixed_entries(base_issues: list[dict], head_issues: list[dict]) -> list[dict]:
    """Entries fixed at head that were absent, or not yet fixed, at base."""
    base_status = {e.get("id"): e.get("status") for e in base_issues}
    return [
        e for e in head_issues
        if e.get("status") == "fixed" and base_status.get(e.get("id")) != "fixed"
    ]


def fix_lives_in_tests(entry: dict) -> bool:
    return str(entry.get("file", "")).replace("\\", "/").startswith(TESTS_DIR + "/")


def named_tests(entry: dict) -> set[str]:
    return set(_TEST_NAME.findall(str(entry.get("fix_note", ""))))


# --------------------------------------------------------------------------
# Which tests the pull request added or changed
# --------------------------------------------------------------------------

def _test_functions(source: str) -> dict[str, str]:
    """Map qualname -> AST dump for every test function in a module.

    Module-level `test_*` functions and `test_*` methods of `Test*` classes, the
    way pytest collects them by default. The dump includes decorators (a new
    parametrize case is a changed test) and leaves out positions and comments
    (a reformatted or re-commented test is not a changed one).
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    out: dict[str, str] = {}
    funcs = (ast.FunctionDef, ast.AsyncFunctionDef)
    for node in tree.body:
        if isinstance(node, funcs) and node.name.startswith("test"):
            out[node.name] = ast.dump(node, include_attributes=False)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for sub in node.body:
                if isinstance(sub, funcs) and sub.name.startswith("test"):
                    out[f"{node.name}.{sub.name}"] = ast.dump(sub, include_attributes=False)
    return out


def changed_tests(base_sources: dict[str, str], head_sources: dict[str, str]) -> list[tuple[str, str]]:
    """(path, qualname) of every test function new at head or different from base."""
    found: list[tuple[str, str]] = []
    for path in sorted(head_sources):
        before = _test_functions(base_sources.get(path, ""))
        for qualname, dump in _test_functions(head_sources[path]).items():
            if before.get(qualname) != dump:
                found.append((path, qualname))
    return found


def is_test_file(basename: str) -> bool:
    """pytest's default python_files: test_*.py and *_test.py.

    A helper module under tests/ is not collected, and naming one of its
    functions on the command line would run it as a test anyway.
    """
    return basename.endswith(".py") and (basename.startswith("test_") or basename.endswith("_test.py"))


def node_id(path: str, qualname: str) -> str:
    return path + "::" + qualname.replace(".", "::")


# --------------------------------------------------------------------------
# Reading what the run on the old code did
# --------------------------------------------------------------------------

def classify(records: list[dict], tests: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Outcome class for each test function from the probe's records.

    A parametrized function is red when any of its cases is red, and green only
    when every case that ran passed. A setup or teardown error on any case, or a
    failure to collect its file, makes it an error unless another case was red.
    """
    by_node = {node_id(p, q): (p, q) for p, q in tests}
    per_case: dict[tuple[str, str], list[str]] = {t: [] for t in tests}
    broken_files = {r["nodeid"] for r in records if r.get("kind") == "collect"}

    cases: dict[str, dict] = {}
    for r in records:
        if r.get("kind") != "test":
            continue
        case = cases.setdefault(r["nodeid"], {"call": None, "error": False})
        if r["when"] == "call":
            case["call"] = r
        elif r["outcome"] != "passed":
            case["error"] = case["error"] or r["outcome"] == "failed"
            if r["outcome"] == "skipped":
                case["call"] = case["call"] or r

    for case_id, case in cases.items():
        base_id = case_id.split("[", 1)[0]
        test = by_node.get(base_id)
        if test is None:
            continue
        call = case["call"]
        if call is not None and call["outcome"] == "failed":
            per_case[test].append(_failure_class(call))
        elif case["error"]:
            per_case[test].append(ERROR)
        elif call is None:
            per_case[test].append(NOT_RUN)
        elif call["outcome"] == "skipped":
            per_case[test].append(SKIPPED)
        else:
            per_case[test].append(GREEN)

    result: dict[tuple[str, str], str] = {}
    for test, outcomes in per_case.items():
        if RED in outcomes:
            result[test] = RED
        elif RED_OTHER in outcomes:
            result[test] = RED_OTHER
        elif not outcomes:
            result[test] = ERROR if test[0] in broken_files else NOT_RUN
        elif all(o == GREEN for o in outcomes):
            result[test] = GREEN
        elif ERROR in outcomes:
            result[test] = ERROR
        elif SKIPPED in outcomes:
            result[test] = SKIPPED
        else:
            result[test] = NOT_RUN
    return result


def _failure_class(call: dict) -> str:
    exc = call.get("exc") or ""
    message = call.get("message") or ""
    # pytest-timeout raises Failed("Timeout ..."): the test did not finish, which
    # is not its own check failing.
    if exc in _ASSERTION_TYPES and not message.startswith("Failed: Timeout"):
        return RED
    return RED_OTHER


def entry_verdict(outcomes: list[str]) -> str:
    """Verdict for one entry from the outcome classes of its tests.

    MISSED needs every one of its tests to have run and passed: one test that
    could not run makes the entry inconclusive, never missed, so a gap in the
    old tree cannot turn into a failure.
    """
    if not outcomes:
        return NO_TESTS
    if RED in outcomes:
        return CAUGHT
    if RED_OTHER in outcomes:
        return CAUGHT_WEAK
    if all(o == GREEN for o in outcomes):
        return MISSED
    return INCONCLUSIVE


def attribute(entries: list[dict], tests: list[tuple[str, str]]) -> dict[str, list[tuple[str, str]]]:
    """Tests per entry id: the changed tests its fix_note names, else the unnamed pool."""
    by_name: dict[str, list[tuple[str, str]]] = {}
    for t in tests:
        by_name.setdefault(t[1].rsplit(".", 1)[-1], []).append(t)
    named: dict[str, list[tuple[str, str]]] = {}
    claimed: set[tuple[str, str]] = set()
    for e in entries:
        mine = [t for name in sorted(named_tests(e)) for t in by_name.get(name, [])]
        named[e["id"]] = mine
        claimed.update(mine)
    pool = [t for t in tests if t not in claimed]
    return {eid: (mine if mine else pool) for eid, mine in named.items()}


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def contaminating_modules(record: dict, head_root: str, local_names: set[str]) -> list[str]:
    """Modules the run loaded from somewhere other than the old tree.

    Two ways to load the new code instead of the old: a module whose top-level
    name exists in the old tree (cpersona, benchmarks, scripts, ...) loaded from
    elsewhere, as an editable install pointing at another checkout does; or any
    module loaded from the pull request's checkout outside the interpreter's
    prefix (a top-level module the fix added, found through that install).
    `record` is the probe's "modules" record; its paths are already resolved.
    """
    old = record["root"]
    prefixes = [p for p in record.get("prefixes", []) if p]
    bad: list[str] = []
    for name, path in sorted(record.get("files", {}).items()):
        if _under(path, old):
            continue
        top = name.split(".", 1)[0]
        from_head = _under(path, head_root) and not any(_under(path, x) for x in prefixes)
        if top in local_names or from_head:
            bad.append(f"{name} ({path})")
    return bad


# --------------------------------------------------------------------------
# Running the tests on the old code
# --------------------------------------------------------------------------

PROBE = '''
import json, os, sys
import pytest

_OUT = os.environ["F2P_PROBE_OUT"]


def _write(record):
    with open(_OUT, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\\n")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if rep.when == "call" or rep.outcome != "passed":
        exc = call.excinfo
        _write({
            "kind": "test", "nodeid": item.nodeid, "when": rep.when, "outcome": rep.outcome,
            "exc": exc.typename if exc else None,
            "message": exc.exconly()[:300] if exc else None,
        })


def pytest_collectreport(report):
    if report.failed:
        _write({"kind": "collect", "nodeid": report.nodeid, "message": str(report.longrepr)[-300:]})


def pytest_sessionfinish(session):
    files = {}
    for name, mod in list(sys.modules.items()):
        path = getattr(mod, "__file__", None)
        if isinstance(path, str):
            files[name] = os.path.realpath(path)
    prefixes = sorted({os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix) if p})
    _write({"kind": "modules", "root": os.path.realpath(os.getcwd()), "files": files, "prefixes": prefixes})
'''


@dataclass
class Run:
    records: list[dict] = field(default_factory=list)
    returncode: int = 0
    output_tail: str = ""
    local_names: set[str] = field(default_factory=set)


def top_level_names(root: Path) -> set[str]:
    """Names a module in this tree could be imported under at the top level."""
    # A directory counts only when it holds Python files of its own: docs/ or
    # qa/ is never imported, and a stdlib module that shared its name would be
    # flagged for loading from the standard library.
    names = set()
    for p in root.iterdir():
        if p.name.startswith("."):
            continue
        if p.is_file() and p.suffix == ".py":
            names.add(p.stem)
        elif p.is_dir() and any(c.suffix == ".py" for c in p.iterdir()):
            names.add(p.name)
    return names


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def read_at(repo: Path, rev: str, path: str) -> str | None:
    cp = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{path}"], capture_output=True, text=True)
    return cp.stdout if cp.returncode == 0 else None


def test_sources(repo: Path, rev: str | None) -> dict[str, str]:
    """tests/**/*.py at a revision (None = the working tree)."""
    if rev is None:
        return {
            p.relative_to(repo).as_posix(): p.read_text(encoding="utf-8")
            for p in (repo / TESTS_DIR).rglob("*.py")
            if is_test_file(p.name)
        }
    names = git(repo, "ls-tree", "-r", "--name-only", rev, "--", TESTS_DIR).splitlines()
    out = {}
    for name in names:
        if is_test_file(name.rsplit("/", 1)[-1]):
            text = read_at(repo, rev, name)
            if text is not None:
                out[name] = text
    return out


def run_on_old_code(repo: Path, base: str, tests: list[tuple[str, str]], python: str, timeout: float) -> Run:
    """Run the tests with base's tree under them."""
    work = Path(tempfile.mkdtemp(prefix="f2p-"))
    old = work / "old"
    probe_dir = work / "probe"
    probe_dir.mkdir()
    (probe_dir / "f2p_probe.py").write_text(PROBE, encoding="utf-8")
    out = work / "records.jsonl"
    git(repo, "worktree", "add", "--detach", "--quiet", str(old), base)
    try:
        shutil.rmtree(old / TESTS_DIR, ignore_errors=True)
        shutil.copytree(repo / TESTS_DIR, old / TESTS_DIR, ignore=shutil.ignore_patterns("__pycache__"))
        env = {**os.environ, "F2P_PROBE_OUT": str(out)}
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(probe_dir), env.get("PYTHONPATH")]))
        cmd = [
            python, "-m", "pytest", "-p", "f2p_probe", "-p", "no:cacheprovider",
            "--continue-on-collection-errors", "-q", "--no-header",
            *[node_id(p, q) for p, q in tests],
        ]
        cp = subprocess.run(cmd, cwd=old, env=env, capture_output=True, text=True, timeout=timeout)
        records = []
        if out.exists():
            records = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line.strip()]
        tail = (cp.stdout + cp.stderr)[-2000:]
        return Run(records=records, returncode=cp.returncode, output_tail=tail, local_names=top_level_names(old))
    finally:
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(old)], capture_output=True)
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def build_report(base: str, entries: list[dict], skipped_entries: list[dict],
                 tests: list[tuple[str, str]], outcomes: dict[tuple[str, str], str],
                 attribution: dict[str, list[tuple[str, str]]], named: dict[str, bool]) -> dict:
    rows = []
    for e in entries:
        mine = attribution.get(e["id"], [])
        verdict = entry_verdict([outcomes.get(t, NOT_RUN) for t in mine])
        rows.append({
            "id": e["id"],
            "verdict": verdict,
            "attribution": "named" if named.get(e["id"]) else "pool",
            "tests": [{"test": node_id(*t), "outcome": outcomes.get(t, NOT_RUN)} for t in mine],
        })
    missed = [r["id"] for r in rows if r["verdict"] == MISSED]
    return {
        "status": "failed" if missed else "ok",
        "base": base,
        "missed": missed,
        "entries": rows,
        "out_of_scope": [e["id"] for e in skipped_entries],
        "changed_tests": len(tests),
    }


def write_summary(report: dict, path: str | None) -> None:
    if not path:
        return
    lines = ["## Fail-to-pass", ""]
    status = report["status"]
    reason = report.get("reason")
    lines += [f"**status:** `{status}`" + (f" — {reason}" if reason else ""), ""]
    if report.get("out_of_scope"):
        lines += ["_Out of scope (the fix lives in tests/): " + ", ".join(report["out_of_scope"]) + "_", ""]
    for row in report.get("entries", []):
        lines += [f"**{row['id']}**: `{row['verdict']}` ({row['attribution']} tests)", ""]
        if row["tests"]:
            lines += ["| test | on the code before the fix |", "|---|---|"]
            lines += [f"| `{t['test']}` | {t['outcome']} |" for t in row["tests"]]
            lines.append("")
    if report.get("contamination"):
        lines += ["**Loaded from the new checkout:**", ""] + [f"- `{m}`" for m in report["contamination"]] + [""]
    lines += [
        "_`missed` = every test attributed to the entry passed on the code before the fix. "
        "`caught-weak` = failed there, but not on an assertion. Only `missed` fails this check._",
    ]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def emit(report: dict, json_out: str | None, summary: str | None) -> None:
    text = json.dumps(report, indent=2, ensure_ascii=False)
    print(text)
    if json_out:
        Path(json_out).write_text(text + "\n", encoding="utf-8")
    write_summary(report, summary)


def default_base(repo: Path) -> str:
    return git(repo, "merge-base", "origin/master", "HEAD").strip()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", help="revision holding the code before the fix (default: merge-base with origin/master)")
    ap.add_argument("--repo", type=Path, default=REPO, help="checkout of the pull request (default: this one)")
    ap.add_argument("--python", default=sys.executable, help="interpreter that runs the tests")
    ap.add_argument("--timeout", type=float, default=900.0, help="ceiling for the whole test run, in seconds")
    ap.add_argument("--json-out")
    ap.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    args = ap.parse_args(argv)

    repo = args.repo.resolve()
    base = args.base or default_base(repo)
    base_registry = read_at(repo, base, REGISTRY)
    base_issues = json.loads(base_registry)["issues"] if base_registry else []
    head_issues = json.loads((repo / REGISTRY).read_text(encoding="utf-8"))["issues"]

    fixed = newly_fixed_entries(base_issues, head_issues)
    entries = [e for e in fixed if not fix_lives_in_tests(e)]
    skipped_entries = [e for e in fixed if fix_lives_in_tests(e)]
    if not entries:
        report = {"status": "skipped", "base": base, "out_of_scope": [e["id"] for e in skipped_entries],
                  "reason": "no newly fixed registry entry whose fix lives outside tests/"}
        emit(report, args.json_out, args.summary)
        return 0

    tests = changed_tests(test_sources(repo, base), test_sources(repo, None))
    if not tests:
        report = {"status": "no-tests", "base": base, "out_of_scope": [e["id"] for e in skipped_entries],
                  "entries": [{"id": e["id"], "verdict": NO_TESTS, "attribution": "pool", "tests": []} for e in entries],
                  "reason": "the pull request fixes a registered defect but adds or changes no test function"}
        emit(report, args.json_out, args.summary)
        return 0

    try:
        run = run_on_old_code(repo, base, tests, args.python, args.timeout)
    except subprocess.TimeoutExpired:
        report = {"status": "error", "base": base, "reason": f"the test run on the old code passed {args.timeout:.0f}s"}
        emit(report, args.json_out, args.summary)
        return 2
    module_records = [r for r in run.records if r.get("kind") == "modules"]
    if not module_records:
        report = {"status": "error", "base": base, "reason": "the test run on the old code left no probe record",
                  "pytest_exit": run.returncode, "output_tail": run.output_tail}
        emit(report, args.json_out, args.summary)
        return 2
    bad = contaminating_modules(module_records[-1], os.path.realpath(repo), run.local_names)
    if bad:
        report = {"status": "error", "base": base, "contamination": bad,
                  "reason": "the run loaded modules from the pull request's checkout, so it did not measure the old code"}
        emit(report, args.json_out, args.summary)
        return 2

    outcomes = classify(run.records, tests)
    attribution = attribute(entries, tests)
    names = {e["id"]: bool(named_tests(e) & {q.rsplit(".", 1)[-1] for _, q in tests}) for e in entries}
    report = build_report(base, entries, skipped_entries, tests, outcomes, attribution, names)
    report["pytest_exit"] = run.returncode
    emit(report, args.json_out, args.summary)
    return 1 if report["status"] == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
