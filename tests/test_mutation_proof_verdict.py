"""The mutation harness runs a mutant's own test files before the full suite.

The shortcut must only ever shorten a verdict the full suite would reach. A red
subset is a red suite, so a failing targeted run may decide CAUGHT; every other
outcome has to fall through to the full suite: a green subset (the `tests` list
went stale), a run that collected nothing, and any equivalent mutant, which is
only correct if it survives the WHOLE suite.

The runner is a stub that records which runs were asked for, so each case pins
both the verdict and the runs that produced it.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _harness():
    path = ROOT / "scripts" / "mutation-proof.py"
    spec = importlib.util.spec_from_file_location("mutation_proof_verdict", path)
    module = importlib.util.module_from_spec(spec)
    # Dataclass annotations are resolved through the module's registered name.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


H = _harness()


def _mutant(**overrides):
    fields = dict(id="MX", target="t", file="f.py", find="a", replace="b", breaks="x", expect="e",
                  tests=("tests/test_one.py",))
    fields.update(overrides)
    return H.Mutation(**fields)


def _runner(targeted_code: int, full_code: int):
    calls: list[list[str]] = []

    def run_tests(paths, deselect=(), stop_at_first=True):
        calls.append(list(paths))
        return targeted_code if paths else full_code

    return run_tests, calls


# The mutant's own files, run with no mutant applied, were green.
GREEN_ALONE = H.Unmutated(H.Run(0))


def test_a_red_targeted_run_decides_caught_without_the_full_suite():
    run_tests, calls = _runner(targeted_code=1, full_code=0)
    assert H.verdict(_mutant(), run_tests, alone=GREEN_ALONE) == (True, "targeted")
    assert calls == [["tests/test_one.py"]]


def test_a_green_targeted_run_falls_through_to_the_full_suite():
    run_tests, calls = _runner(targeted_code=0, full_code=1)
    assert H.verdict(_mutant(), run_tests, alone=GREEN_ALONE) == (True, "full")
    assert calls == [["tests/test_one.py"], []]


def test_a_mutant_green_everywhere_survives():
    run_tests, calls = _runner(targeted_code=0, full_code=0)
    assert H.verdict(_mutant(), run_tests, alone=GREEN_ALONE) == (False, "full")
    assert calls == [["tests/test_one.py"], []]


@pytest.mark.parametrize("code", [3, 4, 5])
def test_a_targeted_run_that_says_nothing_about_the_mutant_is_not_caught(code):
    """No tests collected, internal and usage errors must not become CAUGHT."""
    run_tests, calls = _runner(targeted_code=code, full_code=0)
    assert H.verdict(_mutant(), run_tests, alone=GREEN_ALONE) == (False, "full")
    assert calls == [["tests/test_one.py"], []]


def test_an_interrupted_targeted_run_counts_as_caught():
    """A mutant that breaks an import interrupts collection (exit 2)."""
    run_tests, _ = _runner(targeted_code=2, full_code=0)
    assert H.verdict(_mutant(), run_tests, alone=GREEN_ALONE) == (True, "targeted")


def test_an_equivalent_mutant_never_takes_the_shortcut():
    run_tests, calls = _runner(targeted_code=1, full_code=0)
    assert H.verdict(_mutant(equivalent=True), run_tests) == (False, "full")
    assert calls == [[]]


BRITTLE = "tests/test_one.py::test_needs_an_earlier_test"
FILES = ["tests/test_one.py"]


def test_a_red_alone_test_is_set_aside_and_the_rest_of_the_files_decide():
    """bug-933: a test that fails on its own no longer reads as catching the mutant."""
    run_tests, calls = _scripted(H.Run(1, ("tests/test_one.py::test_the_pin",)))
    report: list = []
    alone = H.Unmutated(H.Run(1, (BRITTLE,)), rest=H.Run(0))
    assert H.verdict(_mutant(), run_tests, report, alone=alone) == (True, "targeted")
    assert calls == [(FILES, (BRITTLE,))]
    assert report == [("red-alone", (BRITTLE,))]


def test_when_only_the_red_alone_test_was_red_the_full_suite_decides():
    # The rest of the files stay green with the mutant: only the brittle test
    # failed, and it fails without the mutant too. That is not a catch.
    run_tests, calls = _scripted(H.Run(0), H.Run(0))
    alone = H.Unmutated(H.Run(1, (BRITTLE,)), rest=H.Run(0))
    assert H.verdict(_mutant(), run_tests, alone=alone) == (False, "full")
    assert calls == [(FILES, (BRITTLE,)), ([], ())]


@pytest.mark.parametrize("rest", [H.Run(1, ("tests/test_one.py::test_victim",)), H.Run(5), None])
def test_without_a_green_rest_the_files_do_not_decide(rest):
    """Setting the red tests aside can break the ones after them, or leave nothing to run."""
    # Two answers, so a run that wrongly takes the shortcut fails on the calls,
    # not on an empty script.
    run_tests, calls = _scripted(H.Run(0), H.Run(0))
    alone = H.Unmutated(H.Run(1, (BRITTLE,)), rest=rest)
    assert H.verdict(_mutant(), run_tests, alone=alone) == (False, "full")
    assert calls == [([], ())]


def test_a_mutant_whose_files_are_red_alone_is_still_caught_by_the_full_suite():
    real = "tests/test_two.py::test_x"
    run_tests, calls = _scripted(H.Run(1, (real,)), H.Run(1, (real,)))
    alone = H.Unmutated(H.Run(5))
    assert H.verdict(_mutant(), run_tests, alone=alone) == (True, "full")
    assert calls[0] == ([], ())


def test_judging_a_mutant_with_test_files_needs_the_unmutated_run():
    run_tests, calls = _runner(targeted_code=1, full_code=0)
    with pytest.raises(ValueError, match="MX: judged without the unmutated run"):
        H.verdict(_mutant(), run_tests)
    assert calls == []


def _recording(*answers):
    calls: list[tuple] = []
    queue = list(answers)

    def run_tests(paths, deselect=(), stop_at_first=True):
        calls.append((list(paths), tuple(deselect), stop_at_first))
        return queue.pop(0)

    return run_tests, calls


def test_the_unmutated_run_goes_to_the_end_and_is_taken_once_per_set_of_files():
    run_tests, calls = _recording(H.Run(0), H.Run(0))
    cache: dict = {}
    first = H.unmutated_run(_mutant(id="M1"), run_tests, cache)
    again = H.unmutated_run(_mutant(id="M2"), run_tests, cache)
    other = H.unmutated_run(_mutant(id="M3", tests=("tests/test_two.py",)), run_tests, cache)
    assert first == again == other == H.Unmutated(H.Run(0))
    assert calls == [(FILES, (), False), (["tests/test_two.py"], (), False)]


def test_a_red_unmutated_run_is_followed_by_one_without_its_failures():
    run_tests, calls = _recording(H.Run(1, (BRITTLE,)), H.Run(0))
    got = H.unmutated_run(_mutant(), run_tests, {})
    assert got == H.Unmutated(H.Run(1, (BRITTLE,)), rest=H.Run(0))
    assert calls == [(FILES, (), False), (FILES, (BRITTLE,), False)]


def test_a_red_unmutated_run_that_names_no_test_has_no_rest():
    run_tests, calls = _recording(H.Run(5))
    assert H.unmutated_run(_mutant(), run_tests, {}) == H.Unmutated(H.Run(5))
    assert len(calls) == 1


def test_no_unmutated_run_for_a_mutant_that_takes_no_shortcut():
    run_tests, calls = _recording(H.Run(0), H.Run(0))
    cache: dict = {}
    assert H.unmutated_run(_mutant(equivalent=True), run_tests, cache) is None
    assert H.unmutated_run(_mutant(tests=()), run_tests, cache) is None
    assert calls == []


def _drive_main(
    monkeypatch,
    *,
    alone: H.Run,
    targeted: H.Run,
    full: H.Run,
    ci: bool = False,
    baseline: int = 0,
    mutants: tuple = (),
    argv: tuple = (),
):
    """Run main() over stub mutants (one by default), recording what ran with a mutant in or out.

    The unmutated whole suite is recorded as ("baseline", applied); `baseline` is its exit code.
    """
    events: list[tuple] = []
    state = {"applied": False}
    stubs = list(mutants) or [_mutant(tests=("tests/test_mutation_proof_verdict.py",))]

    class Done:
        def __init__(self, returncode: int = 0):
            self.returncode = returncode
            self.stdout = ""

    def fake_run(cmd, **kw):
        if cmd == ["uv", "run", "pytest", "-q", "-x"]:
            events.append(("baseline", state["applied"]))
            return Done(baseline)
        return Done()

    def fake_run_pytest(paths, deselect=(), stop_at_first=True):
        events.append(("pytest", tuple(paths), tuple(deselect), state["applied"]))
        if not paths:
            return full
        if state["applied"]:
            return targeted
        return H.Run(0) if deselect else alone

    def fake_apply(m):
        state["applied"] = True
        events.append(("apply",))
        return "original"

    def fake_restore(m, original):
        state["applied"] = False
        events.append(("restore",))

    monkeypatch.setattr(H, "MUTATIONS", stubs)
    # The stub names no real file: its anchors, and whether the mutant compiles, are
    # as fake as its apply and restore.
    monkeypatch.setattr(H, "anchors_off", lambda mutations: [])
    monkeypatch.setattr(H, "uncompilable", lambda selected: [])
    monkeypatch.setattr(H, "tree_is_clean", lambda files: True)
    monkeypatch.setattr(H, "run", fake_run)
    monkeypatch.setattr(H, "run_pytest", fake_run_pytest)
    monkeypatch.setattr(H, "apply_mutation", fake_apply)
    monkeypatch.setattr(H, "restore_mutation", fake_restore)
    monkeypatch.setattr(sys, "argv", ["mutation-proof.py", *([] if mutants else ["--id", stubs[0].id]), *argv])
    if ci:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return H.main(), events


def test_main_runs_the_mutants_files_unmutated_before_it_applies_the_mutant(monkeypatch, capsys):
    code, events = _drive_main(monkeypatch, alone=H.Run(0), targeted=H.Run(1, ("x",)), full=H.Run(0))
    assert code == 0
    files = ("tests/test_mutation_proof_verdict.py",)
    # Its own files decided it, against their own unmutated run, so the whole
    # suite never ran, unmutated or not.
    assert events == [("pytest", files, (), False), ("apply",), ("pytest", files, (), True), ("restore",)]
    out = capsys.readouterr().out
    assert "[CAUGHT     ] MX" in out
    assert "Caught only by the whole suite" not in out


def test_main_runs_the_suite_unmutated_before_the_first_whole_suite_verdict(monkeypatch, capsys):
    code, events = _drive_main(monkeypatch, alone=H.Run(0), targeted=H.Run(0), full=H.Run(0))
    assert code == 1
    files = ("tests/test_mutation_proof_verdict.py",)
    assert events == [
        ("pytest", files, (), False),
        ("apply",),
        ("pytest", files, (), True),
        # The files did not catch it, so the whole suite decides: the mutant comes
        # out for the unmutated run and goes back in for the verdict.
        ("restore",),
        ("baseline", False),
        ("apply",),
        ("pytest", (), (), True),
        ("restore",),
    ]
    out = capsys.readouterr().out
    assert "[SURVIVED   ] MX" in out
    # Nothing caught it, so it is a survivor, not a catch its own files missed.
    assert "Caught only by the whole suite" not in out


def test_main_runs_the_unmutated_suite_once_for_every_whole_suite_verdict(monkeypatch):
    equivalents = (_mutant(id="MX", tests=(), equivalent=True), _mutant(id="MY", tests=(), equivalent=True))
    code, events = _drive_main(
        monkeypatch, alone=H.Run(0), targeted=H.Run(0), full=H.Run(0), mutants=equivalents
    )
    assert code == 0
    assert events.count(("baseline", False)) == 1
    assert [e for e in events if e[0] in ("baseline", "pytest")] == [
        ("baseline", False),
        ("pytest", (), (), True),
        ("pytest", (), (), True),
    ]


def test_main_stops_on_a_red_unmutated_suite_with_the_mutant_taken_out(monkeypatch, capsys):
    code, events = _drive_main(monkeypatch, alone=H.Run(0), targeted=H.Run(0), full=H.Run(0), baseline=1)
    assert code == 2
    assert events[-3:] == [("restore",), ("baseline", False), ("restore",)]
    assert not any(e[0] == "pytest" and e[1] == () for e in events), "a whole-suite verdict ran on a red suite"
    out = capsys.readouterr().out
    assert "the suite is already failing" in out
    assert "MX" not in out.split("the suite is already failing")[1], "a verdict was printed after a red baseline"


def test_main_names_the_test_that_fails_on_its_own(monkeypatch, capsys):
    code, events = _drive_main(monkeypatch, alone=H.Run(1, (BRITTLE,)), targeted=H.Run(0), full=H.Run(0))
    # Only the brittle test was red, and it is red without the mutant: it survives.
    assert code == 1
    files = ("tests/test_mutation_proof_verdict.py",)
    assert events[:3] == [("pytest", files, (), False), ("pytest", files, (BRITTLE,), False), ("apply",)]
    out = capsys.readouterr().out
    assert "[SURVIVED   ] MX" in out
    assert f"red alone: {BRITTLE}" in out
    assert f"  {BRITTLE}  (named by MX)" in out
    assert "::warning" not in out


def test_main_reports_a_red_alone_run_that_names_no_test(monkeypatch, capsys):
    code, _ = _drive_main(monkeypatch, alone=H.Run(5), targeted=H.Run(0), full=H.Run(0))
    assert code == 1
    assert "  (no node id named)  (named by MX)" in capsys.readouterr().out


def test_main_annotates_a_test_that_fails_on_its_own_on_ci(monkeypatch, capsys):
    _drive_main(monkeypatch, alone=H.Run(1, (BRITTLE,)), targeted=H.Run(0), full=H.Run(0), ci=True)
    out = capsys.readouterr().out
    assert (
        f"::warning title=mutation-proof: test fails on its own::{BRITTLE} fails with no mutant "
        "when the files MX names run alone"
    ) in out


OWN_FILES = "tests/test_mutation_proof_verdict.py"
FELL_THROUGH = "its own test files did not catch it; the whole suite did"


def test_main_names_a_mutant_its_own_files_missed_and_the_whole_suite_caught(monkeypatch, capsys):
    # A red whole suite that names no test is caught without a rerun.
    code, _ = _drive_main(monkeypatch, alone=H.Run(0), targeted=H.Run(0), full=H.Run(1))
    assert code == 0
    out = capsys.readouterr().out
    assert "[CAUGHT     ] MX" in out
    assert FELL_THROUGH in out
    assert "Caught only by the whole suite" in out
    assert f"  MX  {OWN_FILES}" in out
    assert "::warning" not in out


def test_main_annotates_a_mutant_only_the_whole_suite_caught_on_ci(monkeypatch, capsys):
    _drive_main(monkeypatch, alone=H.Run(0), targeted=H.Run(0), full=H.Run(1), ci=True)
    assert (
        f"::warning title=mutation-proof: caught only by the whole suite::MX was not caught by {OWN_FILES}; "
        "the whole suite caught it."
    ) in capsys.readouterr().out


@pytest.mark.parametrize(
    "stub",
    [
        # An equivalent mutant never takes the shortcut: the whole suite is its verdict.
        _mutant(tests=(OWN_FILES,), equivalent=True),
        # With no files of its own, there were none to miss it.
        _mutant(tests=()),
    ],
    ids=["equivalent", "no-own-files"],
)
def test_a_mutant_the_whole_suite_was_meant_to_decide_is_not_named(monkeypatch, capsys, stub):
    _drive_main(monkeypatch, alone=H.Run(0), targeted=H.Run(0), full=H.Run(1), mutants=(stub,), ci=True)
    out = capsys.readouterr().out
    assert FELL_THROUGH not in out and "caught only by the whole suite" not in out


def test_a_mutant_whose_files_fail_on_their_own_is_named_once_not_twice(monkeypatch, capsys):
    # Its files failed with no mutant, so they could not decide; that is already
    # reported as a test that fails on its own.
    code, _ = _drive_main(monkeypatch, alone=H.Run(1, (BRITTLE,)), targeted=H.Run(0), full=H.Run(1))
    assert code == 0
    out = capsys.readouterr().out
    assert f"red alone: {BRITTLE}" in out
    assert FELL_THROUGH not in out


def test_a_mutant_without_test_files_runs_the_full_suite_only():
    run_tests, calls = _runner(targeted_code=1, full_code=1)
    assert H.verdict(_mutant(tests=()), run_tests) == (True, "full")
    assert calls == [[]]


def test_every_listed_test_file_exists():
    """A misspelt path collects nothing and would silently cost a full run."""
    assert H.missing_test_files(H.MUTATIONS) == []
    assert H.missing_test_files([_mutant(tests=("tests/no_such_file.py",))]) == ["MX: tests/no_such_file.py"]


def test_every_behavioural_mutant_names_its_test_files():
    unnamed = [m.id for m in H.MUTATIONS if not m.equivalent and not m.tests]
    assert unnamed == []


# A red full run decides only when it reproduces. The scripted runner answers each
# call in turn and records the paths and deselections it was asked for.

FLAKY = "tests/test_other.py::test_sometimes"


def _scripted(*answers):
    calls: list[tuple[list[str], tuple[str, ...]]] = []
    queue = list(answers)

    def run_tests(paths, deselect=(), stop_at_first=True):
        calls.append((list(paths), tuple(deselect)))
        return queue.pop(0)

    return run_tests, calls


def test_a_failure_that_reproduces_with_the_mutant_decides_caught():
    run_tests, calls = _scripted(H.Run(1, (FLAKY,)), H.Run(1, (FLAKY,)))
    report: list = []
    assert H.verdict(_mutant(equivalent=True), run_tests, report) == (True, "full")
    assert calls == [([], ()), ([FLAKY], ())]
    assert report == [("failed", (FLAKY,))]


def test_a_failure_that_does_not_reproduce_is_set_aside_and_the_rest_decides():
    """The equivalent mutant this was written for: one flaky test read as OVER-PINNED."""
    run_tests, calls = _scripted(H.Run(1, (FLAKY,)), H.Run(0), H.Run(0))
    report: list = []
    assert H.verdict(_mutant(equivalent=True), run_tests, report) == (False, "full")
    assert calls == [([], ()), ([FLAKY], ()), ([], (FLAKY,))]
    assert report == [("failed", (FLAKY,)), ("flaky", (FLAKY,))]


def test_a_flaky_failure_does_not_hide_a_behavioural_survivor():
    """The dangerous direction: a flake must not turn a surviving mutant into CAUGHT."""
    run_tests, calls = _scripted(H.Run(0), H.Run(1, (FLAKY,)), H.Run(0), H.Run(0))
    assert H.verdict(_mutant(), run_tests, alone=GREEN_ALONE) == (False, "full")
    assert calls[-1] == ([], (FLAKY,))


def test_the_rest_of_the_suite_still_catches_after_a_flake_is_set_aside():
    real = "tests/test_one.py::test_the_pin"
    run_tests, _ = _scripted(H.Run(1, (FLAKY,)), H.Run(0), H.Run(1, (real,)))
    report: list = []
    assert H.verdict(_mutant(equivalent=True), run_tests, report) == (True, "full")
    assert report[-1] == ("failed", (real,))


def test_a_red_run_that_names_no_test_stays_caught_without_a_rerun():
    run_tests, calls = _scripted(H.Run(1))
    assert H.verdict(_mutant(tests=()), run_tests) == (True, "full")
    assert calls == [([], ())]


@pytest.mark.parametrize("code", [2, 3, 4, 5])
def test_a_rerun_that_cannot_answer_keeps_the_conservative_verdict(code):
    """A node id the rerun cannot collect or run says nothing: the mutant stays caught."""
    run_tests, calls = _scripted(H.Run(1, (FLAKY,)), H.Run(code))
    assert H.verdict(_mutant(tests=()), run_tests) == (True, "full")
    assert len(calls) == 2


@pytest.mark.parametrize("code", [2, 3, 4, 5])
def test_a_full_run_that_cannot_answer_keeps_the_conservative_verdict(code):
    """An interrupted, internal, usage or empty full run names no failure: the mutant stays caught."""
    run_tests, calls = _scripted(H.Run(code))
    report: list = []
    # A full run that broke collection or stopped early is not a green suite; reading
    # it as one would report a mutant that broke an import as surviving.
    assert H.verdict(_mutant(tests=()), run_tests, report) == (True, "full")
    # With no failed node id there is nothing to rerun or set aside, so the first
    # answer decides and nothing is reported as failed or flaky.
    assert calls == [([], ())]
    assert report == []


def test_failed_node_ids_reads_the_short_summary():
    output = "\n".join([
        "..........F",
        "=========================== short test summary info ============================",
        "FAILED tests/test_a.py::test_x - AssertionError: 1 == 2",
        "FAILED tests/test_b.py::test_y[m1 - recall cue] - assert False",
        "ERROR tests/test_c.py::test_z",
        "SKIPPED [1] tests/test_d.py:3: reason",
        "1 failed, 10 passed in 0.10s",
    ])
    assert H.failed_node_ids(output) == (
        "tests/test_a.py::test_x",
        "tests/test_b.py::test_y[m1 - recall cue]",
        "tests/test_c.py::test_z",
    )


def test_run_pytest_deselects_what_it_is_given_and_names_what_failed(monkeypatch):
    seen: list[list[str]] = []

    class Done:
        returncode = 1
        stdout = f"F\nFAILED {FLAKY} - AssertionError\n1 failed in 0.01s\n"

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return Done()

    monkeypatch.setattr(H, "run", fake_run)
    got = H.run_pytest([], deselect=(FLAKY, "tests/test_x.py::test_y"))
    assert got == H.Run(1, (FLAKY,))
    cmd = seen[0]
    assert cmd[:6] == ["uv", "run", "pytest", "-q", "-x", "-rfE"]
    assert cmd[6:] == ["--deselect", FLAKY, "--deselect", "tests/test_x.py::test_y"]


def test_an_unmutated_run_does_not_stop_at_the_first_failure(monkeypatch):
    seen: list[list[str]] = []

    class Done:
        returncode = 0
        stdout = ""

    monkeypatch.setattr(H, "run", lambda cmd, **kw: seen.append(cmd) or Done())
    H.run_pytest(["tests/test_one.py"], stop_at_first=False)
    assert seen[0] == ["uv", "run", "pytest", "-q", "-rfE", "tests/test_one.py"]


# ---------------------------------------------------------------------------
# --time-limit: what the push gate runs
# ---------------------------------------------------------------------------

LIMIT = ("--time-limit", "90")


@pytest.mark.parametrize(
    "stub",
    [
        _mutant(tests=(OWN_FILES,)),  # its own files do not catch it
        _mutant(tests=(OWN_FILES,), equivalent=True),
        _mutant(tests=()),
    ],
    ids=["its-files-miss-it", "equivalent", "no-own-files"],
)
def test_a_time_limited_run_stops_where_a_verdict_needs_the_whole_suite(monkeypatch, capsys, stub):
    code, events = _drive_main(
        monkeypatch, alone=H.Run(0), targeted=H.Run(0), full=H.Run(1), mutants=(stub,), argv=LIMIT
    )
    assert code == H.NOT_ALL_JUDGED == 3
    # The whole suite never ran, with the mutant in or out.
    assert not [e for e in events if e[0] == "baseline" or (e[0] == "pytest" and e[1] == ())]
    # The mutant went in once and came out again.
    assert events.count(("apply",)) == events.count(("restore",)) == 1
    assert events[-1] == ("restore",)
    out = capsys.readouterr().out
    assert "Stopped before judging every mutation: MX needs the whole suite, which takes minutes." in out
    assert "  Not judged: MX\n" in out
    assert "Every seam is pinned" not in out


def test_a_time_limited_run_starts_no_mutation_once_the_limit_has_passed(monkeypatch, capsys):
    first = _mutant(id="M1", tests=(OWN_FILES,))
    second = _mutant(id="M2", tests=(OWN_FILES,))
    ticks = iter([0.0, 10.0, 91.0])  # the start, before M1, before M2
    monkeypatch.setattr(H, "time", types.SimpleNamespace(monotonic=lambda: next(ticks)))
    code, events = _drive_main(
        monkeypatch,
        alone=H.Run(0),
        targeted=H.Run(1, ("x",)),
        full=H.Run(0),
        mutants=(first, second),
        argv=LIMIT,
    )
    assert code == 3
    assert events.count(("apply",)) == 1  # M2 never went in
    out = capsys.readouterr().out
    assert "[CAUGHT     ] M1" in out
    assert "M2  " not in out.split("Stopped before")[0]
    assert "Stopped before judging every mutation: 90 seconds have passed." in out
    assert "  Not judged: M2\n" in out
    # The summary counts what was judged, not what was queued.
    assert "1/1 behavioural mutations caught" in out
    assert "  uv run --frozen python scripts/mutation-proof.py \n" in out


def test_without_a_time_limit_a_verdict_that_needs_the_whole_suite_runs_it(monkeypatch, capsys):
    code, events = _drive_main(
        monkeypatch, alone=H.Run(0), targeted=H.Run(0), full=H.Run(1), mutants=(_mutant(tests=(OWN_FILES,)),)
    )
    assert code == 0
    assert ("pytest", (), (), True) in events
    assert "Stopped before" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv, kept",
    [
        (
            ["--written-since", "abc", "--time-limit", "90", "--written-since", "def"],
            ["--written-since", "abc", "--written-since", "def"],
        ),
        (["--time-limit=90", "--id", "M1"], ["--id", "M1"]),
        (["--id", "M1"], ["--id", "M1"]),
    ],
)
def test_the_command_for_what_a_limited_run_left_drops_only_the_limit(argv, kept):
    assert H.without_time_limit(argv) == kept
