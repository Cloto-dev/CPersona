"""The pytest plugin that maps changed lines to the tests that can see them.

mutation-diff runs each mutant against the tests that execute its line, then,
if it survived, against the tests that read the file's text. A line credited to
the wrong test sends its mutant to tests that cannot see it, and the mutant
survives where the whole suite would have killed it; a reader that is missed
does the same to a mutant only a structural check can see. So the map is checked
end to end: pytest runs a tiny project in a subprocess with the plugin loaded,
and the tests read the map it writes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
from mutation_lines import IMPORT  # noqa: E402  — sibling script, not an installable package

# The plugin watches lines with sys.monitoring, which Python 3.12 introduced; the
# lane runs on 3.13.
pytestmark = pytest.mark.skipif(sys.version_info < (3, 12), reason="sys.monitoring needs Python 3.12+")

MODULE = "pkg/mod.py"
SOURCE = (
    "CONST = 1\n"  # 1
    "\n"  # 2
    "\n"  # 3
    "def used(x):\n"  # 4
    "    return x + CONST\n"  # 5
    "\n"  # 6
    "\n"  # 7
    "def by_fixture():\n"  # 8
    "    return 7\n"  # 9
    "\n"  # 10
    "\n"  # 11
    "def unused():\n"  # 12
    "    return 0\n"  # 13
)
TEST_MOD = '''\
import inspect
import time

import pytest

from pkg import mod


@pytest.fixture
def fx():
    return mod.by_fixture()


@pytest.fixture
def slow():
    time.sleep(0.3)


def test_calls():
    assert mod.used(1) == 2


def test_calls_again():
    assert mod.used(2) == 3


def test_idle():
    assert True


def test_fixture(fx):
    assert fx == 7


def test_slow_setup(slow):
    assert True


def test_getsource():
    assert "def used" in inspect.getsource(mod)


def test_getsource_again():
    # linecache already holds the text: this read opens nothing.
    assert "def used" in inspect.getsource(mod)


def test_opens():
    with open(mod.__file__, encoding="utf-8") as fh:
        assert "CONST" in fh.read()
'''
# Collected first and holding no test, it imports the module, so the import is
# credited to no test whatever the plugin does with it. The map drawn without it,
# where a test file imports the module, must come out the same (see the test of
# that below). A conftest would not do: pytest imports it before the plugin
# starts, so the module-level rows would be in no map at all.
FIRST_IMPORTER = "import pkg.mod  # noqa: F401\n"
# Reads the module's text while pytest imports it, before any of its tests runs.
TEST_COLLECT_READER = '''\
from pathlib import Path

TEXT = (Path(__file__).resolve().parent.parent / "pkg" / "mod.py").read_text(encoding="utf-8")


def test_one():
    assert TEXT


def test_two():
    assert "CONST" in TEXT
'''


def _node(name: str, file: str = "tests/test_mod.py") -> str:
    return f"{file}::{name}"


def _draw(project: Path, import_first: bool) -> dict:
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (project / "pkg").mkdir()
    (project / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (project / MODULE).write_text(SOURCE, encoding="utf-8")
    (project / "tests").mkdir()
    (project / "tests" / "test_mod.py").write_text(TEST_MOD, encoding="utf-8")
    (project / "tests" / "test_collect_reader.py").write_text(TEST_COLLECT_READER, encoding="utf-8")
    if import_first:
        (project / "tests" / "test_00_import.py").write_text(FIRST_IMPORTER, encoding="utf-8")
    out = project / "lines.json"
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env.update(
        {
            "PYTHONPATH": os.pathsep.join((str(REPO / "scripts"), str(project))),
            "MUTATION_LINES_FILES": MODULE,
            "MUTATION_LINES_OUT": str(out),
            # No bytecode cache, so every run imports the module from its source
            # as a fresh checkout does.
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "mutation_lines"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(out.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def line_map(tmp_path_factory) -> dict:
    return _draw(tmp_path_factory.mktemp("project"), import_first=True)


@pytest.fixture(scope="module")
def imported_by_a_test_file(tmp_path_factory) -> dict:
    """The map when a test file is the first to import the module."""
    return _draw(tmp_path_factory.mktemp("project"), import_first=False)


def test_a_function_body_is_credited_to_each_test_that_called_it(line_map):
    lines = line_map["lines"][MODULE]
    # Each test re-arms the line, so a second caller is credited too; a test that
    # did not call the function is not.
    assert lines["5"] == [_node("test_calls"), _node("test_calls_again")]
    assert "13" not in lines, "a body nobody called is credited to nobody"


def test_a_module_level_row_is_credited_to_import_only(line_map):
    lines = line_map["lines"][MODULE]
    assert lines["1"] == [IMPORT]
    assert lines["4"] == [IMPORT] and lines["12"] == [IMPORT]


def test_a_fixture_is_credited_to_the_test_using_it(line_map):
    assert line_map["lines"][MODULE]["9"] == [_node("test_fixture")]


def test_tests_that_read_the_text_are_readers(line_map):
    readers = set(line_map["readers"][MODULE])
    assert _node("test_getsource") in readers, "inspect.getsource reads through linecache"
    assert _node("test_getsource_again") in readers, "a read served from linecache is a read"
    assert _node("test_opens") in readers, "opening the file reads it"


def test_a_test_that_only_executes_the_module_is_not_a_reader(line_map):
    # Exactly the tests that read the text: none that only executed the module, and
    # no entry for the interpreter loading it.
    assert line_map["readers"] == {
        MODULE: sorted(
            [
                _node("test_getsource"),
                _node("test_getsource_again"),
                _node("test_opens"),
                _node("test_one", "tests/test_collect_reader.py"),
                _node("test_two", "tests/test_collect_reader.py"),
            ]
        )
    }


def test_only_the_named_files_are_watched(line_map):
    assert set(line_map["lines"]) == {MODULE}, "lines of other files cost time and select nothing"


def test_a_file_that_reads_the_text_at_import_makes_all_its_tests_readers(line_map):
    readers = set(line_map["readers"][MODULE])
    assert {_node("test_one", "tests/test_collect_reader.py"), _node("test_two", "tests/test_collect_reader.py")} <= readers


def test_importing_the_module_while_collecting_a_test_file_is_not_a_read(imported_by_a_test_file, line_map):
    """With no bytecode cached, as on a fresh checkout, the import system opens
    the source to compile it while pytest collects the file that imports it.
    That is the module being loaded, not a test reading its text: counting it made
    every test of the importing file a reader, so the readers ran for mutants they
    cannot see and the list depended on the cache."""
    readers = set(imported_by_a_test_file["readers"][MODULE])
    assert _node("test_idle") not in readers
    assert _node("test_calls") not in readers
    # Which file imports the module first does not change who reads it.
    assert imported_by_a_test_file["readers"] == line_map["readers"]


def test_durations_are_recorded_per_node_id_over_every_phase(line_map):
    durations = line_map["durations"]
    names = (
        "test_calls",
        "test_calls_again",
        "test_idle",
        "test_fixture",
        "test_slow_setup",
        "test_getsource",
        "test_getsource_again",
        "test_opens",
    )
    assert set(durations) == {_node(n) for n in names} | {
        _node("test_one", "tests/test_collect_reader.py"),
        _node("test_two", "tests/test_collect_reader.py"),
    }
    # The 0.3 s is spent in the fixture's setup, not in the test's call: a duration
    # that kept only one phase would price this test at nothing.
    assert durations[_node("test_slow_setup")] >= 0.3
    assert durations[_node("test_idle")] < 0.3
