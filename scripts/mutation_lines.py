"""A pytest plugin that records which tests can see a change to chosen files.

mutation-diff runs each mutant against the tests that can see it instead of the
whole suite. A test sees a mutant in two ways: it executes the mutated line, or
it reads the file's text (``inspect.getsource``, opening the file to check what
it says). A test that does neither cannot tell the mutant from the original, so
the narrower command reports the same survivors as the whole suite while costing
a fraction of it. This plugin draws that map in one unmutated run.

Lines are watched with ``sys.monitoring`` (Python 3.12+), not a coverage tool,
because what is needed is the test that was running when a line executed, and
coverage.py does not support dynamic contexts with its ``sys.monitoring`` core.
Only the files named in ``MUTATION_LINES_FILES`` are watched: line events are
switched on per code object, for code objects of those files only, so the rest
of the suite runs at full speed. Reads are seen through the ``open`` audit event
and through ``linecache``, which ``inspect`` reads source from and which can
serve a file without opening it again.

Environment:
    MUTATION_LINES_FILES  os.pathsep-separated paths of the source files to watch
    MUTATION_LINES_OUT    where to write the JSON map

Output::

    {"lines": {path: {line: [nodeid, ...]}},
     "readers": {path: [nodeid, ...]},
     "durations": {nodeid: seconds}}

Paths are relative to the rootdir when they are inside it. Lines executed while
no test was running (module import during collection) are recorded under the
node id ``IMPORT``.
"""

from __future__ import annotations

import json
import linecache
import os
import sys
from collections import defaultdict
from pathlib import Path

import pytest

IMPORT = "<import>"
COLLECTING = "<collecting>"

_TOOL_NAME = "mutation-lines"


_IMPORT_LOADER = "<frozen importlib._bootstrap_external>"


class _Recorder:
    def __init__(self, files: set[str], out: Path, rootdir: Path) -> None:
        self.files = files
        self.out = out
        self.rootdir = rootdir
        self.current = IMPORT
        # The test file being imported during collection, if any. Its reads count
        # for all of its tests; its lines stay under IMPORT, because importing a
        # test file is what imports the code under test, and those module-level
        # lines belong to no one test.
        self.collecting: str | None = None
        self.active = True
        self._watched: dict[str, bool] = {}
        self.lines: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
        self.readers: dict[str, set[str]] = defaultdict(set)
        self.durations: dict[str, float] = defaultdict(float)
        self.tool = self._claim_tool_id()
        mon = sys.monitoring
        mon.use_tool_id(self.tool, _TOOL_NAME)
        mon.register_callback(self.tool, mon.events.PY_START, self._on_start)
        mon.register_callback(self.tool, mon.events.LINE, self._on_line)
        mon.set_events(self.tool, mon.events.PY_START)
        # An audit hook cannot be removed, so it checks `active` instead.
        sys.addaudithook(self._on_audit)
        self._getlines = linecache.getlines
        linecache.getlines = self._on_getlines

    @staticmethod
    def _claim_tool_id() -> int:
        # Ids 0-5 are the documented free range; coverage and profilers take the
        # named ones. Take the first that nobody holds.
        for tool in range(6):
            if sys.monitoring.get_tool(tool) is None:
                return tool
        raise RuntimeError("no free sys.monitoring tool id")

    def _watches(self, filename: str) -> bool:
        known = self._watched.get(filename)
        if known is None:
            known = self._watched[filename] = os.path.realpath(filename) in self.files
        return known

    def _on_start(self, code, _offset):
        if self._watches(code.co_filename):
            sys.monitoring.set_local_events(self.tool, code, sys.monitoring.events.LINE)
        # Whether or not the code object is watched, its start needs no second
        # look until the next test re-arms the events.
        return sys.monitoring.DISABLE

    def _on_line(self, code, line):
        self.lines[os.path.realpath(code.co_filename)][line].add(self.current)
        # One sighting per test is enough; the next test re-arms the location.
        return sys.monitoring.DISABLE

    def _read(self, path) -> None:
        if self.current != IMPORT:
            reader = self.current
        elif self.collecting is not None:
            reader = COLLECTING + self.collecting
        else:
            return  # the interpreter loading a module is not a test reading it
        try:
            resolved = os.path.realpath(os.fsdecode(path))
        except (TypeError, ValueError):
            return
        if resolved in self.files:
            self.readers[resolved].add(reader)

    def _on_audit(self, event, args):
        if event == "open" and self.active and args and not isinstance(args[0], int):
            # The import system opening the source to compile it is the module
            # being loaded, not a test reading its text: whatever runs from it is
            # in `lines` already. Without this, a test file that imports the
            # module made all its tests readers, but only when no bytecode was
            # cached, as on a fresh checkout. The caller of the C-level open is
            # the loader's get_data on every supported version.
            if sys._getframe(1).f_code.co_filename == _IMPORT_LOADER:
                return
            self._read(args[0])

    def _on_getlines(self, filename, module_globals=None):
        if self.active:
            self._read(filename)
        return self._getlines(filename, module_globals)

    def enter(self, nodeid: str) -> None:
        self.current = nodeid
        sys.monitoring.restart_events()

    def leave(self) -> None:
        self.current = IMPORT

    def _key(self, path: str) -> str:
        try:
            return str(Path(path).relative_to(self.rootdir))
        except ValueError:
            return path

    def close(self) -> None:
        self.active = False
        linecache.getlines = self._getlines
        mon = sys.monitoring
        mon.set_events(self.tool, mon.events.NO_EVENTS)
        mon.register_callback(self.tool, mon.events.PY_START, None)
        mon.register_callback(self.tool, mon.events.LINE, None)
        mon.free_tool_id(self.tool)
        lines = {
            self._key(path): {str(n): sorted(ids) for n, ids in sorted(by_line.items())}
            for path, by_line in self.lines.items()
        }
        readers = {}
        for path, ids in self.readers.items():
            expanded = set()
            for reader in ids:
                if reader.startswith(COLLECTING):
                    prefix = reader[len(COLLECTING):] + "::"
                    expanded.update(n for n in self.durations if n.startswith(prefix))
                else:
                    expanded.add(reader)
            readers[self._key(path)] = sorted(expanded)
        self.out.write_text(json.dumps({"lines": lines, "readers": readers, "durations": dict(self.durations)}))


_recorder: _Recorder | None = None


def pytest_configure(config):
    global _recorder
    raw = os.environ.get("MUTATION_LINES_FILES", "")
    out = os.environ.get("MUTATION_LINES_OUT")
    if not raw or not out:
        return
    rootdir = Path(str(config.rootpath)).resolve()
    files = {os.path.realpath(rootdir / f) for f in raw.split(os.pathsep) if f}
    _recorder = _Recorder(files, Path(out), rootdir)


# tryfirst: the setup hook that runs the test's fixtures must already see the
# test's id, or lines its fixtures execute would be filed under no test.
@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if _recorder is not None:
        _recorder.enter(item.nodeid)


def pytest_collectstart(collector):
    if _recorder is not None and isinstance(collector, pytest.Module):
        _recorder.collecting = collector.nodeid


def pytest_collectreport(report):
    if _recorder is not None:
        _recorder.collecting = None


def pytest_runtest_logreport(report):
    if _recorder is not None:
        _recorder.durations[report.nodeid] += report.duration
        if report.when == "teardown":
            _recorder.leave()


def pytest_unconfigure(config):
    global _recorder
    if _recorder is not None:
        _recorder.close()
        _recorder = None
