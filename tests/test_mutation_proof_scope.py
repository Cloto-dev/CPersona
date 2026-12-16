"""A pull request runs only the mutations its change can have moved.

The whole catalog took eight shards about twenty minutes on every pull request,
and decided how long CI took. Most of those mutations name files the change
never touched, so their verdict could not have moved. A pull request now runs
the mutations whose file or test files it touched, and the ones it added or
altered; the push to master still runs them all. These tests pin which ones a
change selects, when it must fall back to all of them, and that the anchors of
the whole catalog are still counted on every run.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _harness():
    path = ROOT / "scripts" / "mutation-proof.py"
    spec = importlib.util.spec_from_file_location("mutation_proof_scope", path)
    module = importlib.util.module_from_spec(spec)
    # Dataclass annotations are resolved through the module's registered name.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


H = _harness()


def _m(id_: str, file: str = "cpersona/a.py", tests: tuple[str, ...] = (), equivalent: bool = False):
    return H.Mutation(
        id=id_,
        target="t",
        file=file,
        find="x = 1\n",
        replace="x = 2\n",
        breaks="b",
        expect="e",
        tests=tests,
        equivalent=equivalent,
    )


# ---------------------------------------------------------------------------
# touches_everything
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["pyproject.toml", "uv.lock", "tests/conftest.py", "tests/behaviour_252.py", "tests/golden/behaviour_252.json"],
)
def test_a_shared_file_moves_every_verdict(path):
    assert H.touches_everything(path)


@pytest.mark.parametrize(
    "path",
    ["tests/test_recall.py", "tests/sub/test_a.py", "cpersona/server.py", "scripts/mutation-proof.py", "docs/index.md"],
)
def test_a_test_file_or_package_file_moves_only_its_own(path):
    assert not H.touches_everything(path)


# ---------------------------------------------------------------------------
# scope_to_change
# ---------------------------------------------------------------------------

BY_FILE = _m("M1", file="cpersona/a.py", tests=("tests/test_a.py",))
BY_TEST = _m("M2", file="cpersona/b.py", tests=("tests/test_shared.py", "tests/test_b.py"))
UNTOUCHED = _m("M3", file="cpersona/c.py", tests=("tests/test_c.py",))
NO_TESTS = _m("M4", file="cpersona/a.py")
EQUIVALENT = _m("M5", file="cpersona/a.py", tests=("tests/test_a.py",), equivalent=True)
CATALOG = [BY_FILE, BY_TEST, UNTOUCHED, NO_TESTS, EQUIVALENT]
BASE = {m.id: asdict(m) for m in CATALOG}
CHANGE = ["cpersona/a.py", "tests/test_b.py", "docs/index.md"]


def _ids(mutations):
    return [m.id for m in mutations]


def test_a_change_runs_the_mutations_of_the_files_it_touched():
    # M1 and M4 mutate a changed file, M2 is pinned by a changed test file.
    assert _ids(H.scope_to_change(CATALOG, CHANGE, BASE)) == ["M1", "M2", "M4"]


def test_a_change_that_touches_neither_file_nor_tests_runs_nothing():
    assert H.scope_to_change(CATALOG, ["docs/index.md", "README.md"], BASE) == []


def test_an_equivalent_mutant_waits_for_master_even_in_a_changed_file():
    """It runs the whole suite, the slowest thing a shard does."""
    assert "M5" not in _ids(H.scope_to_change(CATALOG, CHANGE, BASE))


def test_a_mutation_the_change_added_or_altered_runs_wherever_it_points():
    added = _m("M6", file="cpersona/z.py", equivalent=True)
    altered = replace(UNTOUCHED, find="x = 3\n")
    head = [BY_FILE, BY_TEST, altered, NO_TESTS, EQUIVALENT, added]
    # Neither names a changed file; the change wrote them, so they are its claims.
    assert _ids(H.scope_to_change(head, ["docs/index.md"], BASE)) == ["M3", "M6"]


def test_without_a_base_catalog_every_mutation_runs_equivalents_included():
    assert H.scope_to_change(CATALOG, ["docs/index.md"], None) == CATALOG


# ---------------------------------------------------------------------------
# runner_text and load_catalog, on the real harness
# ---------------------------------------------------------------------------

SOURCE = (ROOT / "scripts" / "mutation-proof.py").read_text(encoding="utf-8")


def test_the_runner_text_leaves_the_catalog_out():
    runner = H.runner_text(SOURCE)
    assert runner is not None
    assert "def verdict(" in runner and "def main(" in runner and "class Mutation:" in runner
    assert 'id="M01"' not in runner
    # The constant that names the catalog's first line is runner code; the line is not.
    assert "\n" + H.CATALOG_START + "\n" not in runner


def test_editing_an_entry_leaves_the_runner_text_and_editing_the_harness_does_not():
    entry = '        id="M01",\n'
    assert SOURCE.count(entry) == 1
    assert H.runner_text(SOURCE.replace(entry, '        id="M01x",\n')) == H.runner_text(SOURCE)
    harness = "TARGETED_CAUGHT_CODES = frozenset({1, 2})\n"
    assert SOURCE.count(harness) == 1
    assert H.runner_text(SOURCE.replace(harness, "TARGETED_CAUGHT_CODES = frozenset({1})\n")) != H.runner_text(SOURCE)


def test_a_file_without_the_catalog_shape_reads_as_a_changed_harness():
    assert H.runner_text("def run(cmd):\n    pass\n") is None
    assert H.runner_text(SOURCE.replace(H.CATALOG_START, "MUTATIONS = [", 1)) is None


def test_a_catalog_loaded_from_text_is_the_catalog():
    loaded = H.load_catalog(SOURCE)
    assert list(loaded) == [m.id for m in H.MUTATIONS]
    assert loaded == {m.id: asdict(m) for m in H.MUTATIONS}
    assert "mutation_proof_base" not in sys.modules


# ---------------------------------------------------------------------------
# change_scope, against a real repository
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository whose `base` branch holds the real harness and one package file."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "mutation-proof.py", tmp_path / "scripts" / "mutation-proof.py")
    (tmp_path / "cpersona").mkdir()
    (tmp_path / "cpersona" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text("", encoding="utf-8")
    _git(tmp_path, "init", "-q", "-b", "base")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "add", ".")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    _git(tmp_path, "switch", "-q", "-c", "change")
    monkeypatch.setattr(H, "REPO", tmp_path)
    return tmp_path


def _commit(repo: Path, path: str, text: str) -> None:
    (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "change")


def test_a_package_change_is_scoped_against_the_catalog_at_the_base(repo):
    _commit(repo, "cpersona/a.py", "x = 2\n")
    files, base, why = H.change_scope("base")
    assert files == ["cpersona/a.py"]
    assert why == ""
    assert base == {m.id: asdict(m) for m in H.MUTATIONS}


def test_a_shared_file_in_the_change_runs_everything(repo):
    _commit(repo, "tests/conftest.py", "import os\n")
    files, base, why = H.change_scope("base")
    assert base is None and "tests/conftest.py" in why


def test_a_change_to_the_harness_runs_everything(repo):
    harness = repo / "scripts" / "mutation-proof.py"
    _commit(repo, "scripts/mutation-proof.py", harness.read_text().replace(
        "TARGETED_CAUGHT_CODES = frozenset({1, 2})\n", "TARGETED_CAUGHT_CODES = frozenset({1})\n"
    ))
    assert H.change_scope("base")[1:] == (None, "the harness itself changed")


def test_a_change_that_only_adds_to_the_catalog_keeps_the_scope(repo):
    harness = repo / "scripts" / "mutation-proof.py"
    _commit(repo, "scripts/mutation-proof.py", harness.read_text().replace('        id="M01",\n', '        id="M01x",\n'))
    files, base, why = H.change_scope("base")
    assert files == ["scripts/mutation-proof.py"] and base is not None and why == ""


def test_a_base_that_cannot_be_read_runs_everything(repo):
    files, base, why = H.change_scope("no-such-ref")
    assert base is None and why.startswith("could not diff against no-such-ref")


# ---------------------------------------------------------------------------
# written_since and catalog_at: what a push judges before it leaves
# ---------------------------------------------------------------------------


def test_a_push_judges_the_mutations_it_added_or_altered_equivalents_included():
    added = _m("M6", file="cpersona/z.py", equivalent=True)
    altered = replace(UNTOUCHED, find="x = 3\n")
    head = [BY_FILE, BY_TEST, altered, NO_TESTS, EQUIVALENT, added]
    # Unlike a pull request's scope, a touched file selects nothing here.
    assert _ids(H.written_since(head, BASE)) == ["M3", "M6"]
    assert H.written_since(CATALOG, BASE) == []


def test_the_catalog_at_a_ref_is_read_from_that_commit(repo):
    harness = repo / "scripts" / "mutation-proof.py"
    _commit(repo, "scripts/mutation-proof.py", harness.read_text().replace('        id="M01",\n', '        id="M01x",\n'))
    at_base = H.catalog_at("base")
    assert "M01" in at_base and "M01x" not in at_base
    assert "M01x" in H.catalog_at("HEAD")
    assert H.catalog_at("no-such-ref") is None


# ---------------------------------------------------------------------------
# anchors_off
# ---------------------------------------------------------------------------


def test_every_anchor_of_the_catalog_is_counted(tmp_path, monkeypatch):
    (tmp_path / "cpersona").mkdir()
    (tmp_path / "cpersona" / "a.py").write_text("x = 1\ny = 1\ny = 1\n", encoding="utf-8")
    monkeypatch.setattr(H, "REPO", tmp_path)
    once = _m("M1")
    missing = replace(_m("M2"), find="z = 1\n")
    twice = replace(_m("M3"), find="y = 1\n")
    second_pair = replace(_m("M4"), also=(("y = 1\n", "y = 2\n"),))
    no_file = _m("M5", file="cpersona/gone.py")
    off = H.anchors_off([once, missing, twice, second_pair, no_file])
    assert [line.split(":")[0] for line in off] == ["M2", "M3", "M4", "M5"]
    assert H.anchors_off([once]) == []


# ---------------------------------------------------------------------------
# uncompilable
# ---------------------------------------------------------------------------

# A block whose lines were indented after the anchors below were written: each
# anchor still occurs once, at the end of an indented line.
_INDENTED = "if x:\n    a = 1\n    b = 2\n    c = 3\n"


def _repo_with(tmp_path, monkeypatch, files: dict[str, str]):
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(H, "REPO", tmp_path)


def test_a_deletion_that_leaves_an_indentation_behind_does_not_compile(tmp_path, monkeypatch):
    _repo_with(tmp_path, monkeypatch, {"cpersona/a.py": _INDENTED})
    unindented = replace(_m("M1"), find="b = 2\n", replace="")
    whole_line = replace(_m("M2"), find="    b = 2\n", replace="")
    changed_value = replace(_m("M3"), find="b = 2\n", replace="b = 3\n")
    broken = H.uncompilable([unindented, whole_line, changed_value])
    assert [line.split(":")[0] for line in broken] == ["M1"]
    assert "cpersona/a.py:" in broken[0]


def test_the_second_pair_of_a_mutation_is_compiled_with_the_first(tmp_path, monkeypatch):
    _repo_with(tmp_path, monkeypatch, {"cpersona/a.py": _INDENTED})
    pair = replace(_m("M1"), find="    a = 1\n", replace="    a = 2\n", also=(("b = 2\n", ""),))
    assert [line.split(":")[0] for line in H.uncompilable([pair])] == ["M1"]


def test_a_mutation_of_a_file_that_is_not_python_is_not_compiled(tmp_path, monkeypatch):
    _repo_with(tmp_path, monkeypatch, {".github/workflows/ci.yml": "jobs:\n  test:\n    env:\n      A: 1\n"})
    workflow = replace(_m("M1", file=".github/workflows/ci.yml"), find="    env:\n", replace="")
    assert H.uncompilable([workflow]) == []


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


@pytest.fixture
def runner(monkeypatch):
    """main() with git and pytest replaced: records each command it runs."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        # Every run is red, so main() stops at the unmutated suite, the first
        # time a verdict needs the whole suite.
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr(H, "run", fake_run)
    # A mutant goes in before its verdict; here it must never reach a real file.
    monkeypatch.setattr(H, "apply_mutation", lambda m: "")
    monkeypatch.setattr(H, "restore_mutation", lambda m, original: None)
    monkeypatch.setattr(H, "tree_is_clean", lambda files: True)
    monkeypatch.setattr(H, "missing_test_files", lambda selected: [])
    # The harness runs this file with a mutant applied, and every mutant moves its
    # own anchor: counting the real tree here would fail under every mutant and
    # report each equivalent one as caught.
    monkeypatch.setattr(H, "anchors_off", lambda mutations: [])
    # Compiling every mutant of the catalog takes seconds; these tests are about
    # which mutations a run selects, so whether they compile is answered here.
    monkeypatch.setattr(H, "uncompilable", lambda selected: [])
    return calls


def _main(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["mutation-proof.py", *argv])
    return H.main()


def test_a_share_the_change_left_empty_passes_without_running_the_suite(monkeypatch, runner):
    monkeypatch.setattr(H, "change_scope", lambda ref: (["docs/index.md"], {m.id: asdict(m) for m in H.MUTATIONS}, ""))
    assert _main(monkeypatch, "--changed-since", "origin/master", "--shard", "1/8") == 0
    assert not any("pytest" in cmd for cmd in runner), "an empty share ran the suite"


def test_a_share_with_work_runs_the_suite(monkeypatch, runner):
    first = H.MUTATIONS[0]
    base = {m.id: asdict(m) for m in H.MUTATIONS}
    monkeypatch.setattr(H, "change_scope", lambda ref: ([first.file], base, ""))
    # The red fake runs stop the run: what matters is that pytest was asked for.
    assert _main(monkeypatch, "--changed-since", "origin/master", "--shard", "1/8") == 2
    assert any("pytest" in cmd for cmd in runner)


def test_a_mutation_that_does_not_compile_stops_the_run_before_any_suite(monkeypatch, runner, capsys):
    first = H.MUTATIONS[0]
    monkeypatch.setattr(H, "uncompilable", lambda selected: [f"{m.id}: f.py:1: invalid syntax" for m in selected])
    assert _main(monkeypatch, "--id", first.id) == 2
    assert runner == []
    out = capsys.readouterr().out
    assert "unable to compile" in out and f"{first.id}: f.py:1: invalid syntax" in out


def test_a_moved_anchor_stops_the_run_whatever_the_change_selects(monkeypatch, runner):
    monkeypatch.setattr(H, "anchors_off", lambda mutations: ["M01: 0 matches"])
    monkeypatch.setattr(H, "change_scope", lambda ref: pytest.fail("the scope was read before the anchors"))
    assert _main(monkeypatch, "--changed-since", "origin/master") == 2
    assert runner == []


def test_a_push_that_wrote_no_mutation_counts_the_anchors_and_runs_no_suite(monkeypatch, runner):
    monkeypatch.setattr(H, "catalog_at", lambda ref: {m.id: asdict(m) for m in H.MUTATIONS})
    assert _main(monkeypatch, "--written-since", "origin/master") == 0
    assert not any("pytest" in cmd for cmd in runner), "a push that wrote no mutation ran the suite"


def test_a_push_that_wrote_a_mutation_runs_the_suite(monkeypatch, runner):
    base = {m.id: asdict(m) for m in H.MUTATIONS[1:]}
    monkeypatch.setattr(H, "catalog_at", lambda ref: base)
    # The red fake runs stop the run: what matters is that pytest was asked for.
    assert _main(monkeypatch, "--written-since", "origin/master") == 2
    assert any("pytest" in cmd for cmd in runner)


def test_a_push_judges_what_differs_from_every_base(monkeypatch, runner, capsys):
    full = {m.id: asdict(m) for m in H.MUTATIONS}
    new, from_master, judged_before = (m.id for m in H.MUTATIONS[:3])
    # Where the branch left master lacks what the branch wrote; the remote branch,
    # pushed before a rebase, lacks what master brought in since.
    left = {k: v for k, v in full.items() if k not in (new, judged_before)}
    remote = {k: v for k, v in full.items() if k not in (new, from_master)}
    monkeypatch.setattr(H, "catalog_at", {"left": left, "remote": remote}.get)
    assert _main(monkeypatch, "--written-since", "left", "--written-since", "remote") == 2
    assert "Catalog: 1 of" in capsys.readouterr().out


def _dealt(monkeypatch) -> list[list]:
    """Record the list main() hands to `shard`: what a run selected, before sharing it out."""
    seen: list[list] = []
    real = H.shard

    def recording(mutations, spec):
        seen.append(list(mutations))
        return real(mutations, spec)

    monkeypatch.setattr(H, "shard", recording)
    return seen


def test_the_push_run_leaves_every_equivalent_mutant_out_and_nothing_else(monkeypatch, runner, capsys):
    seen = _dealt(monkeypatch)
    _main(monkeypatch, "--equivalents", "skip", "--shard", "1/8")
    assert [m.id for m in seen[0]] == [m.id for m in H.MUTATIONS if not m.equivalent]
    assert "Equivalent mutants: left out" in capsys.readouterr().out


def test_the_daily_run_judges_the_equivalent_mutants_and_nothing_else(monkeypatch, runner, capsys):
    seen = _dealt(monkeypatch)
    _main(monkeypatch, "--equivalents", "only", "--shard", "1/3")
    assert [m.id for m in seen[0]] == [m.id for m in H.MUTATIONS if m.equivalent]
    assert seen[0], "the catalog has no equivalent mutant left for the daily run to judge"
    assert "Equivalent mutants: only these run" in capsys.readouterr().out


def test_a_daily_run_with_no_equivalent_mutant_passes_without_a_suite(monkeypatch, runner, capsys):
    monkeypatch.setattr(H, "MUTATIONS", [m for m in H.MUTATIONS if not m.equivalent])
    assert _main(monkeypatch, "--equivalents", "only", "--shard", "1/3") == 0
    assert runner == []
    assert "No mutation in this share" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# workflows
# ---------------------------------------------------------------------------

WORKFLOWS = ROOT / ".github" / "workflows"


def test_the_push_to_master_skips_the_equivalent_mutants_and_a_daily_run_judges_them():
    ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    scope = re.search(r"^ +SCOPE: \$\{\{ (.*) \}\}$", ci, re.M)
    assert scope, "ci.yml no longer sets SCOPE for the mutation proof"
    # A pull request runs its scope; every other event that runs the job is a push.
    assert scope.group(1) == (
        "github.event_name == 'pull_request' && "
        "format('--changed-since=origin/{0}', github.base_ref) || '--equivalents=skip'"
    )
    daily = (WORKFLOWS / "mutation-equivalents.yml").read_text(encoding="utf-8")
    assert re.search(r'^  schedule:\n    - cron: "[0-9]+ [0-9]+ \* \* \*"$', daily, re.M), "the run is not daily"
    assert (
        "scripts/mutation-proof.py --equivalents only --shard ${{ matrix.shard }}/${{ strategy.job-total }}"
        in daily
    )


def test_a_base_without_a_harness_stops_the_push(monkeypatch, runner):
    monkeypatch.setattr(H, "catalog_at", lambda ref: None)
    with pytest.raises(SystemExit):
        _main(monkeypatch, "--written-since", "no-such-ref")


def test_without_a_scope_every_mutation_is_queued(monkeypatch, runner, capsys):
    assert _main(monkeypatch, "--shard", "1/1") == 2
    assert f"({len(H.MUTATIONS)} mutations queued of {len(H.MUTATIONS)}, shard 1/1)" in capsys.readouterr().out
