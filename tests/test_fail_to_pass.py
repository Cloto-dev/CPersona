"""The fail-to-pass check (scripts/fail-to-pass.py).

The check runs the tests a bug-fix pull request added or changed against the
code from before the fix, and fails only when every test attributed to a
registered entry passes there. These tests pin its pure parts (which entries,
which tests, how outcomes are read) and drive it end to end on a throwaway git
repository, including the run that must refuse to report when it loaded the
new code instead of the old.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location("fail_to_pass", REPO / "scripts" / "fail-to-pass.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


f2p = _load()


# --------------------------------------------------------------------------
# Which entries
# --------------------------------------------------------------------------

def test_an_entry_new_and_fixed_at_head_is_checked():
    head = [{"id": "bug-1", "status": "fixed"}]
    assert [e["id"] for e in f2p.newly_fixed_entries([], head)] == ["bug-1"]


def test_an_entry_already_fixed_at_base_is_not_checked_again():
    # A pull request that edits an old entry's note did not fix that defect.
    base = [{"id": "bug-1", "status": "fixed"}]
    head = [{"id": "bug-1", "status": "fixed", "note": "edited"}]
    assert f2p.newly_fixed_entries(base, head) == []


def test_an_entry_that_turns_from_open_to_fixed_is_checked():
    base = [{"id": "bug-1", "status": "open"}]
    head = [{"id": "bug-1", "status": "fixed"}]
    assert [e["id"] for e in f2p.newly_fixed_entries(base, head)] == ["bug-1"]


def test_a_new_entry_that_is_not_fixed_is_not_checked():
    assert f2p.newly_fixed_entries([], [{"id": "bug-1", "status": "open"}]) == []


@pytest.mark.parametrize(
    "file, inside",
    [("tests/conftest.py", True), ("tests\\test_x.py", True), ("cpersona/x.py", False), ("testsuite/x.py", False)],
)
def test_an_entry_whose_fix_lives_in_tests_is_out_of_scope(file, inside):
    assert f2p.fix_lives_in_tests({"file": file}) is inside


def test_the_tests_an_entry_names_are_read_from_its_fix_note():
    entry = {"fix_note": "Reverting it fails test_a and test_b_2; test_ is not a name.", "note": "test_c"}
    assert f2p.named_tests(entry) == {"test_a", "test_b_2"}


# --------------------------------------------------------------------------
# Which tests
# --------------------------------------------------------------------------

_BASE = textwrap.dedent('''
    import pytest

    def helper():
        return 1

    def test_same():
        assert helper() == 1

    def test_body():
        assert 1 == 1

    @pytest.mark.parametrize("x", [1])
    def test_params(x):
        assert x

    def test_comment():
        assert True

    class TestGroup:
        def test_method(self):
            assert True

    class Helper:
        def test_not_collected(self):
            assert True
''')

_HEAD = textwrap.dedent('''
    import pytest

    def helper():
        return 2

    def test_same():
        assert helper() == 1

    def test_body():
        assert 1 == 2

    @pytest.mark.parametrize("x", [1, 2])
    def test_params(x):
        assert x

    def test_comment():
        # a new comment, and a blank line

        assert True

    class TestGroup:
        def test_method(self):
            assert False

        async def test_new_async(self):
            assert True

    class Helper:
        def test_not_collected(self):
            assert False

    def test_new():
        assert True
''')


def test_new_and_changed_test_functions_are_found_and_nothing_else():
    found = f2p.changed_tests({"tests/test_m.py": _BASE}, {"tests/test_m.py": _HEAD})
    assert found == [
        ("tests/test_m.py", "test_body"),
        ("tests/test_m.py", "test_params"),          # a new parametrize case changes the test
        ("tests/test_m.py", "TestGroup.test_method"),
        ("tests/test_m.py", "TestGroup.test_new_async"),
        ("tests/test_m.py", "test_new"),
    ]
    # Not found: test_same (only a helper it calls changed), test_comment
    # (comments and blank lines only), Helper.test_not_collected (not a Test* class).


def test_every_test_in_a_new_file_is_found():
    found = f2p.changed_tests({}, {"tests/test_new.py": "def test_a():\n    pass\n\ndef test_b():\n    pass\n"})
    assert found == [("tests/test_new.py", "test_a"), ("tests/test_new.py", "test_b")]


@pytest.mark.parametrize(
    "name, collected",
    [("test_x.py", True), ("x_test.py", True), ("conftest.py", False), ("behaviour_252.py", False), ("test_x.txt", False)],
)
def test_only_files_pytest_collects_are_read(name, collected):
    assert f2p.is_test_file(name) is collected


def test_a_class_method_becomes_a_node_id_with_its_class():
    assert f2p.node_id("tests/test_m.py", "TestGroup.test_method") == "tests/test_m.py::TestGroup::test_method"


# --------------------------------------------------------------------------
# Reading the run
# --------------------------------------------------------------------------

_T = ("tests/test_m.py", "test_x")


def _call(outcome, exc=None, message=None, nodeid="tests/test_m.py::test_x"):
    return {"kind": "test", "nodeid": nodeid, "when": "call", "outcome": outcome, "exc": exc, "message": message}


def _phase(when, outcome, nodeid="tests/test_m.py::test_x"):
    return {"kind": "test", "nodeid": nodeid, "when": when, "outcome": outcome, "exc": None, "message": None}


@pytest.mark.parametrize(
    "records, want",
    [
        ([_call("passed")], f2p.GREEN),
        ([_call("failed", "AssertionError", "AssertionError: 1 == 2")], f2p.RED),
        ([_call("failed", "Failed", "Failed: DID NOT RAISE <class 'ValueError'>")], f2p.RED),
        ([_call("failed", "Failed", "Failed: Timeout (>60.0s) from pytest-timeout.")], f2p.RED_OTHER),
        ([_call("failed", "AttributeError", "AttributeError: no attribute 'new'")], f2p.RED_OTHER),
        ([_phase("setup", "failed")], f2p.ERROR),
        ([_call("passed"), _phase("teardown", "failed")], f2p.ERROR),
        ([_phase("setup", "skipped")], f2p.SKIPPED),
        ([], f2p.NOT_RUN),
    ],
)
def test_one_case_is_classed_by_what_the_run_did(records, want):
    assert f2p.classify(records, [_T]) == {_T: want}


def test_a_parametrized_test_is_red_when_any_case_is_red():
    records = [
        _call("passed", nodeid="tests/test_m.py::test_x[1]"),
        _call("failed", "AssertionError", nodeid="tests/test_m.py::test_x[2]"),
    ]
    assert f2p.classify(records, [_T]) == {_T: f2p.RED}


def test_a_parametrized_test_is_green_only_when_every_case_passed():
    green = [_call("passed", nodeid=f"tests/test_m.py::test_x[{i}]") for i in (1, 2)]
    assert f2p.classify(green, [_T]) == {_T: f2p.GREEN}
    mixed = [green[0], _phase("setup", "failed", nodeid="tests/test_m.py::test_x[2]")]
    assert f2p.classify(mixed, [_T]) == {_T: f2p.ERROR}


def test_a_test_in_a_file_that_did_not_collect_is_an_error_not_unrun():
    records = [{"kind": "collect", "nodeid": "tests/test_m.py", "message": "ImportError"}]
    assert f2p.classify(records, [_T]) == {_T: f2p.ERROR}


@pytest.mark.parametrize(
    "outcomes, want",
    [
        ([], f2p.NO_TESTS),
        ([f2p.GREEN, f2p.RED], f2p.CAUGHT),
        ([f2p.GREEN, f2p.RED_OTHER], f2p.CAUGHT_WEAK),
        ([f2p.RED_OTHER, f2p.RED], f2p.CAUGHT),
        ([f2p.GREEN], f2p.MISSED),
        ([f2p.GREEN, f2p.GREEN], f2p.MISSED),
        ([f2p.GREEN, f2p.ERROR], f2p.INCONCLUSIVE),   # one test that could not run is not a miss
        ([f2p.GREEN, f2p.SKIPPED], f2p.INCONCLUSIVE),
        ([f2p.NOT_RUN], f2p.INCONCLUSIVE),
    ],
)
def test_an_entry_is_missed_only_when_every_one_of_its_tests_ran_green(outcomes, want):
    assert f2p.entry_verdict(outcomes) == want


def test_an_entry_takes_the_changed_tests_its_note_names_and_others_share_the_rest():
    tests = [("tests/a.py", "test_one"), ("tests/a.py", "TestG.test_two"), ("tests/b.py", "test_three")]
    entries = [
        {"id": "bug-1", "fix_note": "fails test_one and test_two"},
        {"id": "bug-2", "fix_note": "no names here"},
        {"id": "bug-3", "fix_note": "names test_unchanged, which the pull request did not touch"},
    ]
    got = f2p.attribute(entries, tests)
    assert got["bug-1"] == [("tests/a.py", "test_one"), ("tests/a.py", "TestG.test_two")]
    assert got["bug-2"] == [("tests/b.py", "test_three")]
    assert got["bug-3"] == [("tests/b.py", "test_three")]


def test_modules_loaded_from_outside_the_old_tree_are_reported():
    record = {
        "root": "/w/old",
        "prefixes": ["/head/.venv", "/usr/lib/python3"],
        "files": {
            "cpersona.config": "/w/old/cpersona/config.py",       # the old tree: fine
            "pytest": "/head/.venv/lib/site-packages/pytest/__init__.py",  # the interpreter's own: fine
            "json": "/usr/lib/python3/json/__init__.py",          # stdlib: fine
            "cpersona": "/other/checkout/cpersona/__init__.py",   # a local name from elsewhere
            "newtop": "/head/newtop.py",                          # the new checkout, outside the prefix
        },
    }
    got = f2p.contaminating_modules(record, "/head", {"cpersona", "tests"})
    assert got == ["cpersona (/other/checkout/cpersona/__init__.py)", "newtop (/head/newtop.py)"]


def test_a_sibling_directory_sharing_the_old_trees_prefix_is_not_inside_it():
    record = {"root": "/w/old", "prefixes": [], "files": {"cpersona": "/w/old2/cpersona/__init__.py"}}
    assert f2p.contaminating_modules(record, "/head", {"cpersona"}) == ["cpersona (/w/old2/cpersona/__init__.py)"]


def test_a_directory_without_python_files_is_not_a_local_module_name(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("")
    (tmp_path / "server.py").write_text("")
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "x.py").write_text("")
    assert f2p.top_level_names(tmp_path) == {"pkg", "server"}


# --------------------------------------------------------------------------
# End to end, on a throwaway repository
# --------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _commit(repo: Path, files: dict[str, str], message: str) -> None:
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(text))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", message)


def _registry(*entries: dict) -> str:
    return json.dumps({"issues": list(entries)})


_BUGGY = "def add(a, b):\n    return a - b\n"
_FIXED = "def add(a, b):\n    return a + b\n"
_ENTRY = {"id": "bug-1", "status": "fixed", "file": "pkg/calc.py", "fix_note": "Reverting the fix fails test_add_two."}


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _commit(root, {
        "pkg/__init__.py": "",
        "pkg/calc.py": _BUGGY,
        "qa/issue-registry.json": _registry(),
        "tests/test_calc.py": "from pkg.calc import add\n\ndef test_zero():\n    assert add(0, 0) == 0\n",
    }, "base")
    return root


def _check(repo: Path, tmp_path: Path) -> tuple[int, dict]:
    out = tmp_path / "report.json"
    code = f2p.main(["--repo", str(repo), "--base", "HEAD~1", "--json-out", str(out), "--summary", ""])
    return code, json.loads(out.read_text())


def test_a_fix_whose_test_fails_on_the_old_code_passes(repo, tmp_path):
    _commit(repo, {
        "pkg/calc.py": _FIXED,
        "qa/issue-registry.json": _registry(_ENTRY),
        "tests/test_calc.py": """\
            from pkg.calc import add

            def test_zero():
                assert add(0, 0) == 0

            def test_add_two():
                assert add(2, 3) == 5
            """,
    }, "fix")
    code, report = _check(repo, tmp_path)
    assert code == 0
    assert report["status"] == "ok"
    assert report["entries"] == [{
        "id": "bug-1", "verdict": "caught", "attribution": "named",
        "tests": [{"test": "tests/test_calc.py::test_add_two", "outcome": "red"}],
    }]


def test_a_fix_whose_test_passes_on_the_old_code_fails_the_check(repo, tmp_path):
    _commit(repo, {
        "pkg/calc.py": _FIXED,
        "qa/issue-registry.json": _registry({**_ENTRY, "fix_note": "Pinned by test_add_zero."}),
        "tests/test_calc.py": """\
            from pkg.calc import add

            def test_zero():
                assert add(0, 0) == 0

            def test_add_zero():
                assert add(5, 0) == 5
            """,
    }, "fix with a test that cannot see the defect")
    code, report = _check(repo, tmp_path)
    assert code == 1
    assert report["status"] == "failed"
    assert report["missed"] == ["bug-1"]


def test_a_test_that_cannot_import_on_the_old_code_is_inconclusive_not_missed(repo, tmp_path):
    _commit(repo, {
        "pkg/calc.py": _FIXED + "\ndef mul(a, b):\n    return a * b\n",
        "qa/issue-registry.json": _registry({**_ENTRY, "fix_note": "Pinned by test_mul."}),
        "tests/test_mul.py": "from pkg.calc import mul\n\ndef test_mul():\n    assert mul(2, 3) == 6\n",
    }, "fix that adds a name")
    code, report = _check(repo, tmp_path)
    assert code == 0
    assert report["entries"][0]["verdict"] == "inconclusive"
    assert report["entries"][0]["tests"] == [{"test": "tests/test_mul.py::test_mul", "outcome": "error"}]


def test_a_run_that_loads_the_new_code_is_an_error_not_a_verdict(repo, tmp_path, monkeypatch):
    # A top-level module the fix adds, reachable from the new checkout the way
    # an editable install makes it reachable. Without the module check this test
    # passes on the "old" run and the entry reads as missed.
    _commit(repo, {
        "newtop.py": "VALUE = 1\n",
        "qa/issue-registry.json": _registry({**_ENTRY, "file": "newtop.py", "fix_note": "Pinned by test_newtop."}),
        "tests/test_newtop.py": "import newtop\n\ndef test_newtop():\n    assert newtop.VALUE == 1\n",
    }, "fix in a new top-level module")
    monkeypatch.setenv("PYTHONPATH", str(repo))
    code, report = _check(repo, tmp_path)
    assert code == 2
    assert report["status"] == "error"
    assert any(m.startswith("newtop (") for m in report["contamination"])


def test_a_pull_request_without_a_newly_fixed_entry_is_skipped(repo, tmp_path):
    _commit(repo, {"tests/test_calc.py": "def test_other():\n    assert True\n"}, "tests only")
    code, report = _check(repo, tmp_path)
    assert (code, report["status"]) == (0, "skipped")


def test_an_entry_whose_fix_lives_in_tests_is_skipped(repo, tmp_path):
    _commit(repo, {
        "qa/issue-registry.json": _registry({**_ENTRY, "file": "tests/test_calc.py"}),
        "tests/test_calc.py": "def test_zero():\n    assert True\n",
    }, "test isolation fix")
    code, report = _check(repo, tmp_path)
    assert (code, report["status"], report["out_of_scope"]) == (0, "skipped", ["bug-1"])


def test_a_fix_without_a_changed_test_is_reported_as_such(repo, tmp_path):
    _commit(repo, {"pkg/calc.py": _FIXED, "qa/issue-registry.json": _registry(_ENTRY)}, "fix without a test")
    code, report = _check(repo, tmp_path)
    assert (code, report["status"]) == (0, "no-tests")
