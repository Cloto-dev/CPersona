"""The suite's scratch root (tests/conftest.py).

Every directory and file the suite makes through `tempfile` lands under one root
per process, and the root is removed when the process exits, so a run leaves
nothing behind in the system's temporary directory. pytest's own tmp_path
directories are not moved: they keep their usual home, where pytest keeps the
last runs for inspection.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_PROBE = "CPERSONA_TEST_SCRATCH_PROBE"
_EXPECTED_TEMPROOT = "CPERSONA_TEST_EXPECTED_TEMPROOT"


def test_tempfile_writes_under_the_suites_own_root():
    root = Path(tempfile.gettempdir())
    assert root.name.startswith("cpersona-tests-")
    # Child processes the suite starts find the same root.
    assert os.environ["TMPDIR"] == str(root)
    made = Path(tempfile.mkdtemp())
    assert made.parent == root


def test_pytests_own_temporary_directories_keep_their_home(tmp_path):
    scratch = Path(tempfile.gettempdir()).resolve()
    assert not tmp_path.resolve().is_relative_to(scratch)


@pytest.mark.skipif(
    os.environ.get(_PROBE) != "1",
    reason="runs only as the child of test_a_finished_run_leaves_nothing_in_the_temporary_directory",
)
def test_probe_makes_scratch_the_way_the_suite_does(tmp_path):
    made = tempfile.mkdtemp()
    Path(made, "probe.db").write_bytes(b"not a database")
    # A PYTEST_DEBUG_TEMPROOT the caller chose is kept, not replaced by the
    # original temporary directory.
    assert tmp_path.resolve().is_relative_to(Path(os.environ[_EXPECTED_TEMPROOT]).resolve())


def test_a_finished_run_leaves_nothing_in_the_temporary_directory(tmp_path):
    temp = tmp_path / "temp"
    temp.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_DEBUG_TEMPROOT"}
    chosen = tmp_path / "pytest-root"
    chosen.mkdir()
    env.update({"TMPDIR": str(temp), "PYTEST_DEBUG_TEMPROOT": str(chosen), _EXPECTED_TEMPROOT: str(chosen), _PROBE: "1"})
    cp = subprocess.run(
        [
            sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-header",
            "tests/test_suite_scratch_root.py::test_probe_makes_scratch_the_way_the_suite_does",
        ],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=180,
    )
    assert cp.returncode == 0, cp.stdout + cp.stderr
    assert "1 passed" in cp.stdout
    # The probe's directory, conftest's scratch database and every other file the
    # run made were under the root, and the root went with the process.
    assert sorted(os.listdir(temp)) == []
