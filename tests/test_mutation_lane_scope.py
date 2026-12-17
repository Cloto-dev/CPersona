"""Which files the mutation-diff lane mutates.

The shared helpers in cpersona/_vendored_mcp_common/ are maintained in this
repository, so the lane mutates them like the rest of cpersona/. The exceptions are
the modules the wheel leaves out: nothing in CPersona runs them, so no test here
can kill their mutants. Three lists name those modules -- the wheel's exclude list,
cosmic-ray.toml's excluded-modules and the lane's git pathspecs -- and these tests
keep them in agreement.
"""

from __future__ import annotations

import glob
import importlib.util
import subprocess
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SHARED = "cpersona/_vendored_mcp_common/"


def _load_lane():
    spec = importlib.util.spec_from_file_location("mutation_lane_scope", REPO / "scripts" / "mutation-diff.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lane = _load_lane()


def _wheel_excludes() -> list[str]:
    with open(REPO / "pyproject.toml", "rb") as fh:
        return tomllib.load(fh)["tool"]["hatch"]["build"]["targets"]["wheel"]["exclude"]


def _engine_excludes() -> list[str]:
    with open(REPO / "cosmic-ray.toml", "rb") as fh:
        return tomllib.load(fh)["cosmic-ray"]["excluded-modules"]


def test_the_lane_leaves_out_exactly_the_shared_helpers_the_wheel_leaves_out():
    wheel = _wheel_excludes()
    assert wheel and all(p.startswith(SHARED) for p in wheel)
    assert sorted(_engine_excludes()) == sorted(wheel)
    assert sorted(lane.EXCLUDED_PATHSPECS) == sorted(f":(exclude){p}" for p in wheel)


def test_every_excluded_module_names_a_file_that_exists():
    # A misspelt pattern excludes nothing, silently.
    for pattern in _engine_excludes():
        assert glob.glob(pattern, root_dir=REPO, recursive=True), pattern


def test_a_changed_shared_helper_is_in_the_production_diff(tmp_path, monkeypatch):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    files = [
        "cpersona/server.py",
        "cpersona/_vendored_mcp_common/identity.py",
        "cpersona/_vendored_mcp_common/search.py",
    ]
    git("init", "-q")
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("A = 1\n")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    for name in files:
        (tmp_path / name).write_text("A = 2\n")

    monkeypatch.setattr(lane, "REPO", tmp_path)
    assert sorted(lane.production_diff_files("HEAD")) == [
        "cpersona/_vendored_mcp_common/identity.py",
        "cpersona/server.py",
    ]
