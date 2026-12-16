"""The mutation-diff lane derives each mutant's timeout from the tests it times.

A test command stopped at its timeout is recorded as KILLED, and a surviving
mutant runs its whole command, so with a fixed limit the suite grows into,
survivors are counted as caught -- and the baseline, which ran under the same
fixed limit, failed outright once the suite passed it, so the lane stopped
measuring anything. The lane now runs the unmutated suite once, bounded by the
budget (that run is the baseline and draws the map of which tests see which
line), gives each mutant three times what its own tests took with the
configured value as a floor, and counts the mutants the clock stopped apart from
the ones a test failed on.

The flow-level checks run ``plan()`` with git, cosmic-ray and the suite run
replaced by fakes, so they pin the order of the steps and what each step is
given, not what the tools do.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_lane():
    spec = importlib.util.spec_from_file_location("mutation_diff_timeout", REPO / "scripts" / "mutation-diff.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lane = _load_lane()
CONFIG = REPO / "cosmic-ray.toml"


def _toml(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def test_the_timeout_is_three_times_the_measured_suite_above_the_floor():
    assert lane.mutant_timeout(120.0, 100.0) == 300.0
    assert lane.mutant_timeout(120.0, 41.0) == 123.0
    assert lane.mutant_timeout(120.0, 40.0) == 120.0
    assert lane.mutant_timeout(120.0, 2.0) == 120.0, "a short suite is not cut off by start-up noise"


def test_the_floor_is_the_value_the_config_names():
    assert lane.config_timeout(CONFIG) == _toml(CONFIG)["cosmic-ray"]["timeout"]


def test_a_new_base_is_rewritten_and_nothing_else(tmp_path):
    out = lane.effective_config(CONFIG, "origin/some-base", tmp_path)
    assert out != CONFIG
    original, effective = _toml(CONFIG), _toml(out)
    assert effective["cosmic-ray"]["filters"]["git-filter"]["branch"] == "origin/some-base"
    original["cosmic-ray"]["filters"]["git-filter"].pop("branch")
    effective["cosmic-ray"]["filters"]["git-filter"].pop("branch")
    assert effective == original


def test_with_nothing_to_rewrite_the_config_is_used_as_is(tmp_path):
    assert lane.effective_config(CONFIG, lane.config_git_branch(CONFIG), tmp_path) == CONFIG


def test_a_config_whose_base_cannot_be_found_is_refused(tmp_path):
    """Diffing against a ref other than the one scanned would publish a number that
    looks measured and is not, so the lane stops instead."""
    config = tmp_path / "cosmic-ray.toml"
    config.write_text(CONFIG.read_text().replace("[cosmic-ray.filters.git-filter]", "[cosmic-ray.filters.other]"))
    with pytest.raises(SystemExit, match="could not rewrite git-filter branch"):
        lane.effective_config(config, "origin/some-base", tmp_path)


def _session_rows(tmp_path, rows):
    """rows: (line, worker, test, output) — one mutant each, on cpersona/x.py."""
    path = tmp_path / "session"
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE mutation_specs (job_id TEXT, module_path TEXT, "
        "start_pos_row INTEGER, operator_name TEXT, definition_name TEXT)"
    )
    con.execute("CREATE TABLE work_results (job_id TEXT, worker_outcome TEXT, test_outcome TEXT, output TEXT)")
    for i, (line, worker, test, output) in enumerate(rows):
        con.execute("INSERT INTO mutation_specs VALUES (?,?,?,?,?)", (str(i), "cpersona/x.py", line, "op/A", "f"))
        con.execute("INSERT INTO work_results VALUES (?,?,?,?)", (str(i), worker, test, output))
    con.commit()
    con.close()
    return path


def test_a_mutant_the_clock_stopped_is_counted_apart_from_one_a_test_failed_on(tmp_path):
    rows = [
        (1, "NORMAL", "KILLED", lane.TIMEOUT_OUTPUT),
        (2, "NORMAL", "KILLED", "FAILED tests/test_x.py::test_y"),
        (3, "NORMAL", "SURVIVED", ""),
    ]
    result = lane.classify(_session_rows(tmp_path, rows), REPO, {})
    assert result["counts"]["killed"] == 2, "the verdict of the run is kept as it is"
    assert result["killed_by_timeout"] == 1


def test_the_summary_says_how_many_kills_were_the_clock(tmp_path):
    report = {
        "status": "ok",
        "in_scope": 3,
        "counts": {"killed": 2, "survived": 1},
        "survival_rate": 1 / 3,
        "killed_by_timeout": 2,
        "survivors": [],
    }
    out = tmp_path / "summary.md"
    lane.write_summary(report, str(out))
    assert "**killed by the timeout:** 2 of the killed mutants were stopped at their time limit" in out.read_text(
        encoding="utf-8"
    )

    quiet = tmp_path / "quiet.md"
    lane.write_summary({**report, "killed_by_timeout": 0}, str(quiet))
    assert "killed by the timeout" not in quiet.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# plan(), with its edges faked
# ---------------------------------------------------------------------------

MODULE = "cpersona/x.py"
FIRST = "tests/test_a.py::test_runs_the_line"
READER = "tests/test_r.py::test_reads_the_text"
SLOW_FIRST = "tests/test_b.py::test_slow"

# The file is read by one test, slower than the one that executes row 2 and quicker
# than the one that executes row 3. The two rows tell "the larger of the two lists"
# apart from "the first list" and "the readers", and from "the two added together".
LINE_MAP = {
    "lines": {MODULE: {"1": ["<import>"], "2": [FIRST], "3": [SLOW_FIRST]}},
    "readers": {MODULE: [READER]},
    "durations": {FIRST: 10.0, READER: 60.0, SLOW_FIRST: 80.0},
}
STARTUP = 1.0


class _Edges:
    """The git, cosmic-ray and suite edges of plan(), replaced and recorded."""

    def __init__(self, monkeypatch, tmp_path, *, changed=(MODULE,), line_map=LINE_MAP, rows=None):
        self.events: list[str] = []
        self.calls: list[list[str]] = []
        self.limits: list[float | None] = []
        self.sample_args: list[tuple] = []
        repo = tmp_path / "repo"
        (repo / "cpersona").mkdir(parents=True)
        (repo / MODULE).write_text("A = 1\nB = 2\nC = 3\n", encoding="utf-8")
        rows = [("j-first", MODULE, 2, 2), ("j-slow", MODULE, 3, 3)] if rows is None else rows

        def fake_run(cmd, **kw):
            self.calls.append(list(cmd))
            self.events.append(cmd[0] if cmd[0] != "cosmic-ray" else f"cosmic-ray {cmd[1]}")

        def fake_draw(files, out, limit_seconds):
            self.events.append("unmutated run")
            self.limits.append(limit_seconds)
            if line_map is None:
                return None, 3.0, "the unmutated suite exited 1 in 3s (1 failed)"
            return line_map, 12.0, "measured the unmutated suite at 12s"

        def fake_rows(session):
            self.events.append("pending rows")
            return rows

        def fake_limit(session, items, capacity, cap, seed):
            self.events.append("sample")
            self.sample_args.append((dict(items), capacity, cap, seed))
            return None

        monkeypatch.setattr(lane, "REPO", repo)
        monkeypatch.setattr(lane, "production_diff_files", lambda base: list(changed))
        monkeypatch.setattr(lane, "run", fake_run)
        monkeypatch.setattr(lane, "draw_line_map", fake_draw)
        monkeypatch.setattr(lane, "pending_rows", fake_rows)
        monkeypatch.setattr(lane, "measure_startup", lambda node_id: STARTUP)
        monkeypatch.setattr(
            lane, "mark_unevaluated_annotations", lambda session, repo: self.events.append("annotations") or 0
        )
        monkeypatch.setattr(
            lane,
            "mark_equivalence_prone",
            lambda session, repo: self.events.append("equivalence-prone")
            or {kind: 0 for kind in lane.EQUIVALENCE_PRONE_KINDS},
        )
        monkeypatch.setattr(lane, "apply_limit", fake_limit)
        monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
        self.session_dir = tmp_path / "s"

    def plan(self, budget_seconds=777, max_shards=4):
        args = argparse.Namespace(
            config=str(CONFIG),
            base=lane.config_git_branch(CONFIG),
            session_dir=str(self.session_dir),
            budget_seconds=budget_seconds,
            max_shards=max_shards,
            cap=5000,
            seed=lane.DEFAULT_SEED,
        )
        return lane.plan(args, {"waivers": []}, {})


def test_a_red_unmutated_suite_ends_the_plan_before_any_cosmic_ray_step(monkeypatch, tmp_path):
    edges = _Edges(monkeypatch, tmp_path, line_map=None)
    planned = edges.plan()
    assert planned["report"]["status"] == "baseline-failed"
    assert "exited 1" in planned["report"]["reason"]
    assert planned["items"] == {} and planned["shards"] == 0
    assert edges.calls == [], "a mutant over a red suite reads as killed; nothing may be run"
    assert edges.events == ["unmutated run"]
    written = json.loads((edges.session_dir / lane.PLAN_FILE).read_text(encoding="utf-8"))
    assert written["report"]["status"] == "baseline-failed", "the report step reads the verdict from the plan"


def test_the_unmutated_run_is_bounded_by_the_budget_and_runs_once(monkeypatch, tmp_path):
    edges = _Edges(monkeypatch, tmp_path)
    planned = edges.plan(budget_seconds=777)
    assert edges.limits == [777]
    assert edges.events.count("unmutated run") == 1, "the run that draws the map is the baseline"
    assert planned["report"]["suite_seconds"] == 12.0


def test_mutants_in_unevaluated_annotations_are_left_out_after_the_filters_and_before_the_sample(monkeypatch, tmp_path):
    edges = _Edges(monkeypatch, tmp_path)
    edges.plan()
    events = edges.events
    # After the session holds the filtered mutants, and before the sample is drawn
    # from them, so the budget is spent on mutants a test could kill.
    assert events.index("cr-filter-operators") < events.index("annotations") < events.index("sample")


def test_equivalence_prone_mutants_are_left_out_after_the_filters_and_before_the_sample(monkeypatch, tmp_path):
    edges = _Edges(monkeypatch, tmp_path)
    planned = edges.plan()
    events = edges.events
    assert events.index("cr-filter-operators") < events.index("equivalence-prone") < events.index("sample")
    # Tests are chosen and priced only for the mutants that are still pending.
    assert events.index("equivalence-prone") < events.index("pending rows")
    assert planned["report"]["equivalence_prone"] == {kind: 0 for kind in lane.EQUIVALENCE_PRONE_KINDS}


def test_every_cosmic_ray_step_reads_the_effective_config(monkeypatch, tmp_path):
    edges = _Edges(monkeypatch, tmp_path)
    edges.plan()
    steps = [cmd[0] if cmd[0] != "cosmic-ray" else f"cosmic-ray {cmd[1]}" for cmd in edges.calls]
    assert steps == ["cosmic-ray init", "cr-filter-git", "cr-filter-pragma", "cr-filter-operators"]
    assert "cosmic-ray exec" not in steps, "mutants run in the lane's own runner, not cosmic-ray's"


def test_each_mutant_is_timed_on_the_larger_of_its_two_lists(monkeypatch, tmp_path):
    edges = _Edges(monkeypatch, tmp_path)
    items = edges.plan()["items"]
    floor = lane.config_timeout(CONFIG)
    assert floor == 120.0, "the cases below are chosen around this floor"

    quick = items["j-first"]
    assert quick["tests"] == [FIRST] and quick["readers"] == [READER]
    # Priced on the first list: the readers run only for a mutant it did not kill.
    assert quick["estimate"] == STARTUP + 10.0
    # Timed on the readers, which are the longer run: 3 x (1 + 60).
    assert quick["timeout"] == lane.mutant_timeout(floor, STARTUP + 60.0) == 183.0

    slow = items["j-slow"]
    assert slow["tests"] == [SLOW_FIRST] and slow["readers"] == [READER]
    assert slow["estimate"] == STARTUP + 80.0
    # Timed on the first list, which is the longer run here: 3 x (1 + 80).
    assert slow["timeout"] == lane.mutant_timeout(floor, STARTUP + 80.0) == 243.0


def test_the_sample_is_offered_the_budget_of_every_shard(monkeypatch, tmp_path):
    edges = _Edges(monkeypatch, tmp_path)
    edges.plan(budget_seconds=500, max_shards=3)
    ((items, capacity, cap, seed),) = edges.sample_args
    assert capacity == 1500
    assert set(items) == {"j-first", "j-slow"}
    assert (cap, seed) == (5000, lane.DEFAULT_SEED)


def test_without_a_production_diff_the_plan_is_skipped_with_no_shards(monkeypatch, tmp_path):
    output = tmp_path / "github-output"
    edges = _Edges(monkeypatch, tmp_path, changed=())
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    planned = edges.plan()
    assert planned["report"]["status"] == "skipped"
    assert planned["shards"] == 0 and planned["items"] == {}
    assert edges.events == [], "nothing runs, not even the unmutated suite"
    # The workflow fans out one job per listed shard; an empty list starts none.
    assert output.read_text(encoding="utf-8") == "shards=[]\n"


def test_the_shards_are_listed_for_the_workflow(monkeypatch, tmp_path):
    output = tmp_path / "github-output"
    edges = _Edges(monkeypatch, tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    # 11 + 81 seconds over a 50-second budget: two shards.
    planned = edges.plan(budget_seconds=50, max_shards=4)
    assert planned["shards"] == 2
    assert output.read_text(encoding="utf-8") == "shards=[0, 1]\n"
    assert {item["shard"] for item in planned["items"].values()} == {0, 1}
