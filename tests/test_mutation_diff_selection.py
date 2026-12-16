"""The mutation-diff lane runs each mutant against the tests that can see it.

Pricing every mutant at a full suite run bought two or three mutants per budget,
so the lane draws, in one unmutated run, which tests execute each changed line
and which read the file's text, and runs each mutant against those only. A test
that neither executes nor reads a line cannot tell its mutant from the original,
so the narrower command reports the same survivors as the whole suite. These
tests pin how the tests are chosen and priced, how a run's exit code becomes a
verdict, how the mutants are spread over shards and sampled when they do not
fit, which places are left out as equivalence-prone, and how the report reads
the shards' results.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import sqlite3
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_lane():
    spec = importlib.util.spec_from_file_location("mutation_diff_selection", REPO / "scripts" / "mutation-diff.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lane = _load_lane()
SEED = lane.DEFAULT_SEED
IMPORT = lane.IMPORT_NODE

# ---------------------------------------------------------------------------
# select_tests
# ---------------------------------------------------------------------------

MODULE = "cpersona/m.py"
SOURCE = (
    "LIMIT = 3\n"  # 1: runs on import only
    "\n"
    "\n"
    "def f(x):\n"  # 4: runs on import only
    "    return x + LIMIT\n"  # 5
    "\n"
    "\n"
    "def g():\n"  # 8: runs on import only
    "    return 1\n"  # 9
    "\n"
    "\n"
    "def h():\n"  # 12: runs on import only
    "    return 2\n"  # 13: nobody runs it
)
T_SLOW = "tests/test_a.py::test_slow"
T_PARAM = "tests/test_a.py::test_param"
T_OTHER = "tests/test_b.py::test_other"
T_NAMES = "tests/test_c.py::test_names_the_limit"
T_NESTED = "tests/test_c.py::TestGroup::test_names_it_too"
T_UNRELATED = "tests/test_c.py::test_unrelated"
T_READER = "tests/test_r.py::test_reads_the_text"

LINE_MAP = {
    "lines": {
        MODULE: {
            "1": [IMPORT],
            "4": [IMPORT],
            "5": [T_SLOW, f"{T_PARAM}[1]", f"{T_PARAM}[2]"],
            "8": [IMPORT],
            "9": [T_OTHER],
            "12": [IMPORT],
        }
    },
    "readers": {MODULE: [T_READER, T_SLOW]},
    # test_param's two cases add up to 4 s, more than test_slow's 3 s: only a sum
    # over the cases puts it after test_slow.
    "durations": {
        T_SLOW: 3.0,
        f"{T_PARAM}[1]": 2.0,
        f"{T_PARAM}[2]": 2.0,
        T_OTHER: 0.5,
        T_NAMES: 0.25,
        T_NESTED: 0.75,
        T_UNRELATED: 0.1,
        T_READER: 0.2,
    },
}

TEST_C = (
    "from cpersona import m\n"
    "\n"
    "\n"
    "def test_names_the_limit():\n"
    "    assert m.LIMIT == 3\n"
    "\n"
    "\n"
    "class TestGroup:\n"
    "    def test_names_it_too(self):\n"
    "        assert m.LIMIT\n"
    "\n"
    "\n"
    "def test_unrelated():\n"
    "    assert m.f(0) == 3  # mentions f, not the name row 1 defines\n"
)


@pytest.fixture
def tests_repo(tmp_path, monkeypatch):
    """A repo whose tests/test_c.py is what MentionIndex reads."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_c.py").write_text(TEST_C, encoding="utf-8")
    monkeypatch.setattr(lane, "REPO", tmp_path)
    return tmp_path


def _index():
    return lane.MentionIndex(sorted({lane._address(n) for n in LINE_MAP["durations"]}))


def test_a_row_tests_executed_runs_exactly_those_tests_quickest_first():
    how, first, readers = lane.select_tests(LINE_MAP, MODULE, 5, 5)
    assert how == "line"
    # Function addresses, the parameters stripped; ordered by the summed time of
    # each function's cases, so under -x a kill returns at the quickest test.
    assert first == [T_SLOW, T_PARAM]
    # A test already in the first list is not run again as a reader.
    assert readers == [T_READER]


def test_a_mutant_over_several_rows_runs_every_test_of_any_of_them():
    how, first, _ = lane.select_tests(LINE_MAP, MODULE, 5, 9)
    assert how == "line"
    assert first == [T_OTHER, T_SLOW, T_PARAM]


def test_equal_costs_are_ordered_by_name():
    line_map = {
        "lines": {MODULE: {"1": ["tests/t.py::test_b", "tests/t.py::test_a"]}},
        "durations": {"tests/t.py::test_b": 1.0, "tests/t.py::test_a": 1.0},
    }
    assert lane.select_tests(line_map, MODULE, 1, 1)[1] == ["tests/t.py::test_a", "tests/t.py::test_b"]


def test_a_row_run_only_on_import_runs_the_module_tests_and_those_naming_what_it_defines(tests_repo):
    how, first, readers = lane.select_tests(LINE_MAP, MODULE, 1, 1, _index(), SOURCE)
    assert how == "module"
    # Every test that executed a row of the module, plus the test functions whose
    # own body names LIMIT, which row 1 defines; test_unrelated names neither.
    assert first == [T_NAMES, T_OTHER, T_NESTED, T_SLOW, T_PARAM]
    assert readers == [T_READER]


def test_without_an_index_a_module_row_runs_the_tests_that_executed_the_module():
    how, first, _ = lane.select_tests(LINE_MAP, MODULE, 1, 1)
    assert how == "module"
    assert first == [T_OTHER, T_SLOW, T_PARAM]


def test_a_decorator_or_def_row_brings_the_tests_naming_the_function(tests_repo):
    _, first, _ = lane.select_tests(LINE_MAP, MODULE, 4, 4, _index(), SOURCE)
    assert T_UNRELATED in first, "test_unrelated calls m.f, which row 4 defines"
    assert T_NAMES not in first and T_NESTED not in first


def test_a_row_nobody_executed_runs_the_whole_suite():
    assert lane.select_tests(LINE_MAP, MODULE, 13, 13) == ("suite", None, [])
    assert lane.select_tests(LINE_MAP, "cpersona/other.py", 1, 1) == ("suite", None, [])


def test_the_mention_index_reads_nested_test_functions(tests_repo):
    index = lane.MentionIndex([T_NAMES, T_NESTED, T_UNRELATED, "tests/missing.py::test_gone"])
    assert index.mentioning({"LIMIT"}) == {T_NAMES, T_NESTED}
    assert index.mentioning(set()) == set()
    assert index.mentioning({"LIM"}) == set(), "a name matches as a whole word"


# ---------------------------------------------------------------------------
# names_defined_at
# ---------------------------------------------------------------------------

DEFINITIONS = (
    "import os\n"  # 1
    "A, (B, C) = 1, (2, 3)\n"  # 2
    "D: int = 4\n"  # 3
    "E += 1\n"  # 4
    "@decorator(\n"  # 5
    "    arg=1,\n"  # 6
    ")\n"  # 7
    "def func(x=LIMIT):\n"  # 8
    "    return x\n"  # 9
    "@dataclass\n"  # 10
    "class K:\n"  # 11
    "    y = 1\n"  # 12
    "async def co():\n"  # 13
    "    pass\n"  # 14
)


@pytest.mark.parametrize(
    ("row", "names"),
    [
        (1, set()),
        (2, {"A", "B", "C"}),
        (3, {"D"}),
        (4, {"E"}),
        (5, {"func"}),
        (6, {"func"}),
        (8, {"func"}),
        (9, {"func"}),
        (10, {"K"}),
        (12, {"K"}),
        (14, {"co"}),
    ],
)
def test_names_defined_at_a_row(row, names):
    assert lane.names_defined_at(DEFINITIONS, row) == names


# ---------------------------------------------------------------------------
# estimate_seconds
# ---------------------------------------------------------------------------

DURATIONS = {"durations": {"a.py::t[1]": 1.0, "a.py::t[2]": 2.0, "a.py::u": 4.0, "b.py::v": 8.0}}


def test_a_mutant_is_priced_at_start_up_plus_every_test_it_runs():
    assert lane.estimate_seconds(DURATIONS, ["a.py::t"], 0.5) == 3.5, "every parametrized case counts"
    assert lane.estimate_seconds(DURATIONS, ["a.py::t", "b.py::v"], 0.5) == 11.5
    assert lane.estimate_seconds(DURATIONS, [], 0.5) == 0.5


def test_the_whole_suite_is_priced_at_every_test():
    assert lane.estimate_seconds(DURATIONS, None, 0.5) == 15.5


# ---------------------------------------------------------------------------
# run_tests
# ---------------------------------------------------------------------------


def _exits(code: int, printed: str = "") -> list[str]:
    return [sys.executable, "-c", f"import sys; print({printed!r}); sys.exit({code})"]


@pytest.mark.parametrize(
    ("code", "printed", "outcome"),
    [
        (0, "1 passed", "SURVIVED"),
        (1, "1 failed", "KILLED"),
        (2, "Interrupted: 1 error during collection", "KILLED"),
        (4, "ERROR collecting tests/test_x.py", "KILLED"),
        (4, "ERROR: file or directory not found: tests/test_x.py", "INCOMPETENT"),
        (3, "INTERNALERROR", "INCOMPETENT"),
        (5, "no tests ran", "INCOMPETENT"),
    ],
)
def test_only_a_failing_test_counts_as_a_kill(code, printed, outcome):
    got, output = lane.run_tests(_exits(code, printed), timeout=30)
    assert got == outcome
    assert printed in output


def test_the_output_kept_is_the_tail():
    _, output = lane.run_tests([sys.executable, "-c", "print('x' * 9000 + 'END')"], timeout=30)
    assert len(output) == lane.OUTPUT_TAIL_CHARS
    assert output.rstrip().endswith("END")


def test_a_run_cut_off_by_the_timeout_is_killed_and_says_so():
    start = time.monotonic()
    got = lane.run_tests([sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.5)
    assert got == ("KILLED", lane.TIMEOUT_OUTPUT)
    assert time.monotonic() - start < 20


def test_a_timeout_also_stops_a_child_holding_the_output(tmp_path):
    """A grandchild inherits the output pipe: killing only the direct child would
    leave the call waiting for the grandchild to close it."""
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    start = time.monotonic()
    got = lane.run_tests([sys.executable, "-c", script], timeout=2)
    assert got == ("KILLED", lane.TIMEOUT_OUTPUT)
    assert time.monotonic() - start < 20, "the call waited on the grandchild"
    grandchild = int(pid_file.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(grandchild, 9)
        pytest.fail("the grandchild outlived the timeout")


# ---------------------------------------------------------------------------
# run_mutant
# ---------------------------------------------------------------------------

ADDING = "def f(x):\n    return x + 1\n"
UNPACKING = "def f(d):\n    return {**d}\n"


def _spec(path: Path, operator: str, start: tuple[int, int], end: tuple[int, int], occurrence: int = 0):
    """A real cosmic-ray mutation. cosmic-ray is in the mutation dependency group,
    which the plain test environment does not install."""
    work_item = pytest.importorskip("cosmic_ray.work_item")
    return work_item.MutationSpec(
        module_path=path, operator_name=operator, occurrence=occurrence, start_pos=start, end_pos=end
    )


@pytest.fixture
def stand_in_engine(monkeypatch):
    """cosmic-ray's two entry points run_mutant uses, replaced by ones that write a
    given text over the file and put the original back, so run_mutant's own logic is
    checked where cosmic-ray is not installed. Set ``.mutated`` to the text."""
    engine = SimpleNamespace(mutated=None)

    @contextlib.contextmanager
    def use_mutation(path, operator, occurrence):
        original = Path(path).read_text(encoding="utf-8")
        Path(path).write_text(engine.mutated, encoding="utf-8")
        try:
            yield original, engine.mutated
        finally:
            Path(path).write_text(original, encoding="utf-8")

    package = types.ModuleType("cosmic_ray")
    package.plugins = types.ModuleType("cosmic_ray.plugins")
    package.plugins.get_operator = lambda name: lambda **kwargs: name
    package.mutating = types.ModuleType("cosmic_ray.mutating")
    package.mutating.use_mutation = use_mutation
    monkeypatch.setitem(sys.modules, "cosmic_ray", package)
    monkeypatch.setitem(sys.modules, "cosmic_ray.plugins", package.plugins)
    monkeypatch.setitem(sys.modules, "cosmic_ray.mutating", package.mutating)
    return engine


def _stand_in_spec(path: Path):
    return SimpleNamespace(module_path=str(path), operator_name="op/Any", operator_args={}, occurrence=0)


@pytest.fixture
def recorded(monkeypatch):
    """run_tests replaced: each call records (command, the file's text at that moment, timeout)."""
    state = SimpleNamespace(path=None, calls=[], outcomes=[])

    def fake(command, timeout):
        state.calls.append((command, state.path.read_text(encoding="utf-8"), timeout))
        return state.outcomes.pop(0)

    monkeypatch.setattr(lane, "run_tests", fake)
    return state


def test_a_mutant_runs_on_the_mutated_file_and_the_file_is_put_back(tmp_path, recorded):
    path = tmp_path / "m.py"
    path.write_text(ADDING, encoding="utf-8")
    recorded.path = path
    recorded.outcomes.append(("KILLED", "1 failed"))
    result = lane.run_mutant(
        _spec(path, "core/ReplaceBinaryOperator_Add_Sub", (2, 13), (2, 14)), ["tests/t.py::test_f"], 42.0, ["r"]
    )
    assert result["worker_outcome"] == "NORMAL" and result["test_outcome"] == "KILLED"
    ((command, seen, timeout),) = recorded.calls
    assert seen == "def f(x):\n    return x - 1\n", "the tests ran against the mutant"
    assert command == lane.pytest_command(["tests/t.py::test_f"]) and timeout == 42.0
    assert "-    return x + 1" in result["diff"] and "+    return x - 1" in result["diff"]
    assert path.read_text(encoding="utf-8") == ADDING


def test_the_readers_run_only_when_the_first_list_survives(tmp_path, recorded, stand_in_engine):
    path = tmp_path / "m.py"
    path.write_text(ADDING, encoding="utf-8")
    recorded.path = path
    stand_in_engine.mutated = "def f(x):\n    return x - 1\n"
    spec = _stand_in_spec(path)

    recorded.outcomes.append(("SURVIVED", "1 passed"))
    recorded.outcomes.append(("KILLED", "reader failed"))
    result = lane.run_mutant(spec, ["tests/t.py::test_f"], 10.0, ["tests/r.py::test_reads"])
    assert [c[0] for c in recorded.calls] == [
        lane.pytest_command(["tests/t.py::test_f"]),
        lane.pytest_command(["tests/r.py::test_reads"]),
    ]
    assert (result["test_outcome"], result["output"]) == ("KILLED", "reader failed")

    recorded.calls.clear()
    recorded.outcomes.append(("KILLED", "1 failed"))
    lane.run_mutant(spec, ["tests/t.py::test_f"], 10.0, ["tests/r.py::test_reads"])
    assert len(recorded.calls) == 1, "a mutant the first list killed is not run again"

    recorded.calls.clear()
    recorded.outcomes.append(("SURVIVED", "1 passed"))
    result = lane.run_mutant(spec, ["tests/t.py::test_f"], 10.0, [])
    assert len(recorded.calls) == 1 and result["test_outcome"] == "SURVIVED"
    assert path.read_text(encoding="utf-8") == ADDING


def test_a_mutant_that_does_not_compile_is_not_run_and_not_a_kill(tmp_path, recorded, stand_in_engine):
    path = tmp_path / "m.py"
    path.write_text(UNPACKING, encoding="utf-8")
    recorded.path = path
    stand_in_engine.mutated = "def f(d):\n    return {/d}\n"
    result = lane.run_mutant(_stand_in_spec(path), None, 10.0)
    assert (result["worker_outcome"], result["test_outcome"]) == ("NORMAL", "INCOMPETENT")
    assert result["output"].startswith(lane.NOT_CODE_OUTPUT)
    assert recorded.calls == []
    assert path.read_text(encoding="utf-8") == UNPACKING


def test_cosmic_ray_does_produce_code_that_does_not_compile(tmp_path, recorded):
    path = tmp_path / "m.py"
    path.write_text(UNPACKING, encoding="utf-8")
    recorded.path = path
    # cosmic-ray 8.4.6 reads the ** of {**d} as the power operator: {/d} does not parse.
    result = lane.run_mutant(_spec(path, "core/ReplaceBinaryOperator_Pow_Div", (2, 12), (2, 14)), None, 10.0)
    assert (result["worker_outcome"], result["test_outcome"]) == ("NORMAL", "INCOMPETENT")
    assert result["output"].startswith(lane.NOT_CODE_OUTPUT)
    assert recorded.calls == []
    assert path.read_text(encoding="utf-8") == UNPACKING


def test_a_mutation_that_finds_nothing_to_change_is_no_test(tmp_path, recorded):
    path = tmp_path / "m.py"
    path.write_text(ADDING, encoding="utf-8")
    recorded.path = path
    result = lane.run_mutant(_spec(path, "core/ReplaceBinaryOperator_Add_Sub", (2, 13), (2, 14), occurrence=5), None, 10.0)
    assert result["worker_outcome"] == "NO_TEST"
    assert recorded.calls == []


def test_a_runner_that_raises_is_an_error_and_the_file_is_still_put_back(tmp_path, monkeypatch):
    path = tmp_path / "m.py"
    path.write_text(ADDING, encoding="utf-8")

    def broken(command, timeout):
        raise RuntimeError("runner fell over")

    monkeypatch.setattr(lane, "run_tests", broken)
    result = lane.run_mutant(_spec(path, "core/ReplaceBinaryOperator_Add_Sub", (2, 13), (2, 14)), None, 10.0)
    assert (result["worker_outcome"], result["test_outcome"]) == ("EXCEPTION", "INCOMPETENT")
    assert "runner fell over" in result["output"]
    assert path.read_text(encoding="utf-8") == ADDING


def test_a_mutant_path_is_read_from_the_repository_root_wherever_the_process_runs(
    tmp_path, monkeypatch, recorded, stand_in_engine
):
    """cosmic-ray records module paths from the repository root. A shard job, or
    a test, may run from anywhere; the mutant must still land on the repository's
    file, not on a path resolved against the current directory."""
    repo = tmp_path / "repo"
    (repo / "cpersona").mkdir(parents=True)
    path = repo / "cpersona" / "m.py"
    path.write_text(ADDING, encoding="utf-8")
    monkeypatch.setattr(lane, "REPO", repo)
    monkeypatch.chdir(tmp_path)
    recorded.path = path
    stand_in_engine.mutated = "def f(x):\n    return x - 1\n"
    recorded.outcomes.append(("KILLED", "1 failed"))
    spec = SimpleNamespace(module_path="cpersona/m.py", operator_name="op/Any", operator_args={}, occurrence=0)
    result = lane.run_mutant(spec, ["tests/t.py::test_f"], 10.0)
    assert (result["worker_outcome"], result["test_outcome"]) == ("NORMAL", "KILLED")
    ((_, seen, _),) = recorded.calls
    assert seen == stand_in_engine.mutated
    assert path.read_text(encoding="utf-8") == ADDING


# ---------------------------------------------------------------------------
# assign_shards
# ---------------------------------------------------------------------------


def _jobs(*estimates: float) -> list[dict]:
    return [{"job_id": f"j{i}", "estimate": e} for i, e in enumerate(estimates)]


@pytest.mark.parametrize(
    ("estimates", "budget", "max_shards", "shards"),
    [
        ((100.0, 100.0, 50.0), 100.0, 8, 3),  # 250 / 100, rounded up
        ((100.0, 100.0), 100.0, 8, 2),  # exactly two budgets: no third shard
        ((500.0, 500.0), 100.0, 4, 4),  # clamped to the most the plan may use
        ((0.0,), 100.0, 8, 1),  # at least one
        ((10.0,), 0.0, 3, 3),  # no budget to divide by: as many as allowed
    ],
)
def test_the_shard_count_covers_the_total_within_the_bounds(estimates, budget, max_shards, shards):
    assert lane.assign_shards(_jobs(*estimates), budget, max_shards) == shards


def test_the_longest_mutant_goes_first_onto_the_least_loaded_shard():
    jobs = _jobs(10.0, 50.0, 30.0, 40.0, 20.0)
    assert lane.assign_shards(jobs, 75.0, 8) == 2
    by_id = {j["job_id"]: j["shard"] for j in jobs}
    # 50 -> 0, 40 -> 1, 30 -> 1 (40 < 50), 20 -> 0 (50 < 70), 10 -> 0 (70 = 70, lower shard).
    assert by_id == {"j1": 0, "j3": 1, "j2": 1, "j4": 0, "j0": 0}


def test_the_assignment_is_deterministic_and_ties_go_by_job_id():
    jobs = [{"job_id": "b", "estimate": 5.0}, {"job_id": "a", "estimate": 5.0}]
    lane.assign_shards(jobs, 5.0, 2)
    assert {j["job_id"]: j["shard"] for j in jobs} == {"a": 0, "b": 1}

    forward = _jobs(*(float(n % 7) for n in range(30)))
    backward = [dict(j) for j in reversed(forward)]
    lane.assign_shards(forward, 20.0, 5)
    lane.assign_shards(backward, 20.0, 5)
    assert {j["job_id"]: j["shard"] for j in forward} == {j["job_id"]: j["shard"] for j in backward}


# ---------------------------------------------------------------------------
# apply_limit
# ---------------------------------------------------------------------------


def _pending_session(tmp_path: Path, n: int) -> Path:
    """n pending mutants, one per line of cpersona/x.py."""
    path = tmp_path / "session"
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE mutation_specs (job_id TEXT, module_path TEXT, "
        "start_pos_row INTEGER, operator_name TEXT, definition_name TEXT)"
    )
    con.execute("CREATE TABLE work_results (job_id TEXT, worker_outcome TEXT, test_outcome TEXT, output TEXT)")
    for i in range(n):
        con.execute("INSERT INTO mutation_specs VALUES (?,?,?,?,?)", (f"j{i}", "cpersona/x.py", 1 + i, "op/A", "f"))
    con.commit()
    con.close()
    return path


def _order(session: Path) -> list[str]:
    return lane.sample_order(lane.pending_specs(session), SEED)


def test_when_everything_fits_nothing_is_left_out(tmp_path):
    session = _pending_session(tmp_path, 3)
    items = {f"j{i}": {"estimate": 2.0} for i in range(3)}
    # Exactly the budget and exactly the cap still fit.
    assert lane.apply_limit(session, items, capacity=6.0, cap=3, seed=SEED) is None
    assert len(lane.pending_specs(session)) == 3


def test_over_the_budget_the_sample_order_is_kept_and_what_no_longer_fits_is_passed_over(tmp_path):
    session = _pending_session(tmp_path, 4)
    order = _order(session)
    # In sample order: 4 s fits, 5 s no longer does, 1 s does, 2 s no longer does.
    items = {order[0]: {"estimate": 4.0}, order[1]: {"estimate": 5.0}, order[2]: {"estimate": 1.0}, order[3]: {"estimate": 2.0}}
    sampling = lane.apply_limit(session, items, capacity=6.0, cap=100, seed=SEED)
    assert sampling["kept"] == {order[0], order[2]}
    assert (sampling["in_scope_total"], sampling["executed"], sampling["mutable_lines"]) == (4, 2, 4)
    assert {job for job, *_ in lane.pending_specs(session)} == {order[0], order[2]}
    counts = lane.classify(session, REPO, {})["counts"]
    assert counts["not_sampled"] == 2


def test_the_cap_bounds_the_sample_whatever_the_budget(tmp_path):
    session = _pending_session(tmp_path, 5)
    order = _order(session)
    items = {job: {"estimate": 1.0} for job in order}
    sampling = lane.apply_limit(session, items, capacity=1000.0, cap=2, seed=SEED)
    assert sampling["kept"] == set(order[:2])
    assert sampling["executed"] == 2


# ---------------------------------------------------------------------------
# Equivalence-prone places
# ---------------------------------------------------------------------------

PRONE = (
    "import logging\n"  # 1
    "from dataclasses import dataclass\n"  # 2
    "\n"  # 3
    "logger = logging.getLogger(__name__)\n"  # 4
    "\n"  # 5
    "TIMEOUT = 30\n"  # 6
    "\n"  # 7
    "\n"  # 8
    "@dataclass(frozen=True)\n"  # 9
    "class Point:\n"  # 10
    "    x: int = 0\n"  # 11
    "\n"  # 12
    "\n"  # 13
    "class Clock:\n"  # 14
    "    def __init__(self):\n"  # 15
    "        self.last = -1\n"  # 16
    "        count = 5\n"  # 17
    "        self.count = count\n"  # 18
    "\n"  # 19
    "    def tick(self):\n"  # 20
    "        self.last = 7\n"  # 21
    '        logger.info("tick %d", self.last + 1)\n'  # 22
    '        logging.warning("x" + "y")\n'  # 23
    '        print("tick", 1 + 1)\n'  # 24
    '        warnings.warn("a" + "b")\n'  # 25: a log method's name, but not a logger
)
NUMBER = lane.NUMBER_OPERATOR
ADD = "core/ReplaceBinaryOperator_Add_Sub"


def _at(row: int, token: str, nth: int = 0) -> tuple[int, int]:
    """The character column of the nth ``token`` on ``row``: where cosmic-ray puts
    the mutant of that token."""
    line = PRONE.splitlines()[row - 1]
    col = -1
    for _ in range(nth + 1):
        col = line.index(token, col + 1)
    return row, col


def _prone_session(tmp_path: Path, mutants: dict[str, tuple[str, tuple[int, int], str]]) -> Path:
    """mutants: job -> (operator, (row, col), token), one pending mutant each."""
    name = "cpersona/m.py"
    (tmp_path / "cpersona").mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(PRONE, encoding="utf-8")
    session = tmp_path / "session.sqlite"
    con = sqlite3.connect(session)
    con.execute(
        "CREATE TABLE mutation_specs (job_id TEXT, module_path TEXT, operator_name TEXT, start_pos_row INTEGER, "
        "start_pos_col INTEGER, end_pos_row INTEGER, end_pos_col INTEGER, definition_name TEXT)"
    )
    con.execute("CREATE TABLE work_results (job_id TEXT, worker_outcome TEXT, test_outcome TEXT, output TEXT)")
    for job, (operator, (row, col), token) in mutants.items():
        con.execute(
            "INSERT INTO mutation_specs VALUES (?,?,?,?,?,?,?,?)",
            (job, name, operator, row, col, row, col + len(token), "f"),
        )
    con.commit()
    con.close()
    return session


def _left_out(session: Path) -> dict[str, str]:
    con = sqlite3.connect(session)
    try:
        return {
            job: output[len(lane.EQUIVALENCE_PRONE_OUTPUT) :]
            for job, output in con.execute(
                "SELECT job_id, output FROM work_results WHERE worker_outcome = 'SKIPPED' AND output LIKE ?",
                (lane.EQUIVALENCE_PRONE_OUTPUT + "%",),
            )
        }
    finally:
        con.close()


MUTANTS = {
    # Left out.
    "init number": (NUMBER, _at(16, "1"), "1"),
    "frozen flag": ("core/ReplaceTrueWithFalse", _at(9, "True"), "True"),
    "logger call": (ADD, _at(22, "+"), "+"),
    "logger call number": (NUMBER, _at(22, "1"), "1"),
    "logging call": (ADD, _at(23, "+"), "+"),
    # Kept.
    "init sign": ("core/ReplaceUnaryOperator_USub_UAdd", _at(16, "-"), "-"),
    "init local": (NUMBER, _at(17, "5"), "5"),
    "later assignment": (NUMBER, _at(21, "7"), "7"),
    "module constant": (NUMBER, _at(6, "30"), "30"),
    "class field": (NUMBER, _at(11, "0"), "0"),
    "print call": (ADD, _at(24, "+"), "+"),
    "warn call": (ADD, _at(25, "+"), "+"),
}


def test_the_positions_are_the_ones_cosmic_ray_records():
    # As `cosmic-ray init` (8.4.6) recorded them for this text.
    assert MUTANTS["init number"][1] == (16, 21)
    assert MUTANTS["init sign"][1] == (16, 20)
    assert MUTANTS["frozen flag"][1] == (9, 18)
    assert MUTANTS["logger call"][1] == (22, 41)
    assert MUTANTS["logging call"][1] == (23, 28)
    assert MUTANTS["module constant"][1] == (6, 10)


def test_each_equivalence_prone_kind_is_left_out_and_counted(tmp_path):
    session = _prone_session(tmp_path, MUTANTS)
    counts = lane.mark_equivalence_prone(session, tmp_path)
    assert counts == {"initial_value": 1, "frozen_marker": 1, "log_message": 3}
    assert _left_out(session) == {
        "init number": "initial_value",
        "frozen flag": "frozen_marker",
        "logger call": "log_message",
        "logger call number": "log_message",
        "logging call": "log_message",
    }
    # An initial value is a nudged number: another operator on it stays. A local in
    # __init__, a later assignment, a module constant, a class field and calls
    # that are not logging (even one named like a log method) all stay too.
    assert {job for job, *_ in lane.pending_specs(session)} == {
        "init sign",
        "init local",
        "later assignment",
        "module constant",
        "class field",
        "print call",
        "warn call",
    }
    result = lane.classify(session, tmp_path, {})
    assert result["counts"]["skipped_equivalence_prone"] == 5
    assert result["counts"]["skipped_by_filter"] == 0
    # Like a filtered mutant, a left-out one is out of scope: rows 9, 22 and 23 carry
    # nothing else and do not count; row 16 counts through the sign mutant.
    assert result["line_coverage"]["mutable_lines"] == 7


def test_the_spans_name_their_kind():
    spans = lane.equivalence_prone_spans(PRONE)
    assert ("initial_value", (16, 20), (16, 22)) in spans
    assert ("frozen_marker", (9, 18), (9, 22)) in spans
    assert [kind for kind, (row, _), _ in spans if row == 6] == [], "a module constant is not left out"


def test_a_module_that_cannot_be_read_keeps_all_its_mutants(tmp_path):
    session = _prone_session(tmp_path, {"init number": MUTANTS["init number"]})
    (tmp_path / "cpersona" / "m.py").write_text("def (:\n", encoding="utf-8")
    assert lane.mark_equivalence_prone(session, tmp_path) == {kind: 0 for kind in lane.EQUIVALENCE_PRONE_KINDS}
    assert len(lane.pending_specs(session)) == 1


def test_the_summary_names_the_left_out_kinds(tmp_path):
    out = tmp_path / "summary.md"
    lane.write_summary(
        {
            "status": "ok",
            "counts": {},
            "in_scope": 0,
            "survivors": [],
            "equivalence_prone": {"initial_value": 2, "frozen_marker": 0, "log_message": 5},
        },
        str(out),
    )
    assert "**left out as equivalence-prone:** 2 initial value, 5 log message" in out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def _shard_dir(tmp_path: Path, jobs: list[str], results: dict[int, list[dict]], **report_fields) -> Path:
    """A session dir as the plan and the shards leave it: plan.json, the cosmic-ray
    session, and one results-<shard>.jsonl per shard that ran."""
    session_dir = tmp_path / "s"
    session_dir.mkdir()
    con = sqlite3.connect(str(session_dir / "session"))
    con.execute(
        "CREATE TABLE mutation_specs (job_id TEXT, module_path TEXT, "
        "start_pos_row INTEGER, operator_name TEXT, definition_name TEXT)"
    )
    con.execute(
        "CREATE TABLE work_results (job_id TEXT, worker_outcome TEXT, test_outcome TEXT, output TEXT, diff TEXT)"
    )
    for i, job in enumerate(jobs):
        con.execute("INSERT INTO mutation_specs VALUES (?,?,?,?,?)", (job, "cpersona/x.py", 1 + i, "op/A", "f"))
    con.commit()
    con.close()
    base = {"lane": "mutation-diff-advisory", "shards": 2, "budget_seconds": 900, **report_fields}
    plan = {"report": base, "items": {job: {"shard": 0} for job in jobs}, "shards": 2}
    (session_dir / lane.PLAN_FILE).write_text(json.dumps(plan), encoding="utf-8")
    for shard, rows in results.items():
        lines = [json.dumps(r) for r in rows]
        (session_dir / f"results-{shard}.jsonl").write_text("\n".join(lines) + "\n\n", encoding="utf-8")
    return session_dir


def _killed(job: str) -> dict:
    return {"job_id": job, "worker_outcome": "NORMAL", "test_outcome": "KILLED", "output": "1 failed", "diff": "-a\n+b\n"}


@pytest.fixture
def stand_in_session(monkeypatch):
    """cosmic-ray's session reader, replaced: run_shard reads the pending work items
    through it and nothing else. Set ``.items`` to (job_id, mutation) pairs."""
    state = SimpleNamespace(items=[], opened=[])

    @contextlib.contextmanager
    def use_db(path, mode):
        state.opened.append((path, mode))
        yield SimpleNamespace(
            pending_work_items=[SimpleNamespace(job_id=job, mutations=[m]) for job, m in state.items]
        )

    work_db = types.ModuleType("cosmic_ray.work_db")
    work_db.WorkDB = SimpleNamespace(Mode=SimpleNamespace(open="open"))
    work_db.use_db = use_db
    monkeypatch.setitem(sys.modules, "cosmic_ray", sys.modules.get("cosmic_ray") or types.ModuleType("cosmic_ray"))
    monkeypatch.setitem(sys.modules, "cosmic_ray.work_db", work_db)
    return state


def test_a_shard_runs_its_own_mutants_and_writes_each_result_before_the_next(
    tmp_path, monkeypatch, stand_in_session
):
    """A shard stopped by the job's ceiling keeps what it measured only if every
    result is on disk before the next mutant starts; a mutant of another shard, or
    one the plan left out, is not run twice or at all."""
    session_dir = tmp_path / "s"
    session_dir.mkdir()
    items = {
        "a": {"shard": 1, "tests": ["tests/t.py::test_a"], "timeout": 11.0, "readers": ["tests/r.py::test_r"]},
        "b": {"shard": 0, "tests": ["tests/t.py::test_b"], "timeout": 12.0, "readers": []},
        "c": {"shard": 1, "tests": None, "timeout": 13.0},
    }
    (session_dir / lane.PLAN_FILE).write_text(json.dumps({"report": {}, "shards": 2, "items": items}), encoding="utf-8")
    results = session_dir / "results-1.jsonl"
    # What an earlier, stopped attempt of this shard wrote is kept.
    results.write_text('{"job_id": "earlier"}\n', encoding="utf-8")
    stand_in_session.items = [("a", "spec-a"), ("b", "spec-b"), ("c", "spec-c"), ("unplanned", "spec-u")]
    calls = []

    def fake_run_mutant(mutation, node_ids, timeout, readers=None):
        on_disk = results.read_text(encoding="utf-8").splitlines()
        assert len(on_disk) == 1 + len(calls), "a result was still buffered when the next mutant started"
        calls.append((mutation, node_ids, timeout, readers))
        return {"worker_outcome": "NORMAL", "test_outcome": "KILLED", "output": mutation, "diff": ""}

    monkeypatch.setattr(lane, "run_mutant", fake_run_mutant)
    monkeypatch.chdir(tmp_path)

    assert lane.run_shard(session_dir, 1) == 2
    assert calls == [
        ("spec-a", ["tests/t.py::test_a"], 11.0, ["tests/r.py::test_r"]),
        ("spec-c", None, 13.0, None),
    ]
    written = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines()]
    assert [r["job_id"] for r in written] == ["earlier", "a", "c"]
    assert written[1] == {"job_id": "a", "worker_outcome": "NORMAL", "test_outcome": "KILLED", "output": "spec-a", "diff": ""}
    assert stand_in_session.opened == [(str(session_dir / "session"), "open")]
    assert not (session_dir / "results-0.jsonl").exists()
    assert Path.cwd() == tmp_path.resolve(), "the shard changed the process's directory"


def test_store_results_reads_every_shard(tmp_path):
    session_dir = _shard_dir(tmp_path, ["a", "b", "c"], {0: [_killed("a"), _killed("b")], 1: [_killed("c")]})
    assert lane.store_results(session_dir / "session", session_dir) == 3


def test_a_result_for_every_planned_mutant_is_ok(tmp_path):
    session_dir = _shard_dir(tmp_path, ["a", "b", "c"], {0: [_killed("a"), _killed("b")], 1: [_killed("c")]})
    result = lane.report(session_dir, {})
    assert result["status"] == "ok"
    assert result["counts"]["killed"] == 3 and result["counts"]["not_executed"] == 0


def test_a_planned_mutant_with_no_result_makes_the_run_incomplete(tmp_path):
    # Shard 1 was stopped before it wrote anything.
    session_dir = _shard_dir(tmp_path, ["a", "b", "c"], {0: [_killed("a"), _killed("b")]})
    result = lane.report(session_dir, {})
    assert result["status"] == "incomplete"
    assert "1 mutant(s) produced no result" in result["reason"]
    assert result["counts"]["not_executed"] == 1


def test_a_sampled_plan_reports_as_a_sample(tmp_path):
    sampling = {"in_scope_total": 9, "executed": 2, "mutable_lines": 9, "rule": "r", "seed": SEED}
    session_dir = _shard_dir(tmp_path, ["a", "b"], {0: [_killed("a"), _killed("b")]}, sampling=sampling)
    result = lane.report(session_dir, {})
    assert result["status"] == "sampled"
    assert "executed 2" in result["reason"]


def test_a_missing_result_outranks_the_sample(tmp_path):
    sampling = {"in_scope_total": 9, "executed": 2, "mutable_lines": 9, "rule": "r", "seed": SEED}
    session_dir = _shard_dir(tmp_path, ["a", "b"], {0: [_killed("a")]}, sampling=sampling)
    assert lane.report(session_dir, {})["status"] == "incomplete"


@pytest.mark.parametrize("status", ["skipped", "baseline-failed", "capped"])
def test_a_plan_that_ended_early_is_reported_as_it_ended(tmp_path, status):
    session_dir = _shard_dir(tmp_path, ["a"], {0: [_killed("a")]}, status=status, reason="why")
    planned = json.loads((session_dir / lane.PLAN_FILE).read_text(encoding="utf-8"))
    assert lane.report(session_dir, {}) == planned["report"]
