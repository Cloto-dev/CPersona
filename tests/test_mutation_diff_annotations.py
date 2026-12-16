"""The mutation-diff lane leaves out mutants inside annotations Python never evaluates.

Such a mutant changes text that nothing runs, so no test can kill it, and the
waiver registry, which takes one operator on one line at a time, chased the same
annotation through one operator after another as the sample moved with the
diff. Which annotations are never evaluated: every one in a module with
``from __future__ import annotations``; without it, those of local variables. An
annotation that is evaluated is left in: a mutant there fails on import.

Positions are cosmic-ray's: rows from 1, columns in characters from 0. The four
on line 4 of ``POSTPONED`` are the ones ``cosmic-ray init`` (8.4.6) recorded for
its ``|`` mutants when run on this text.
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _load_lane():
    spec = importlib.util.spec_from_file_location("mutation_diff_annotations", REPO / "scripts" / "mutation-diff.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lane = _load_lane()

POSTPONED = (
    "from __future__ import annotations\n"
    "\n"
    "\n"
    "def f(x: dict[str, str] | None = None, y=1 | 2, *, é: int | None = 3) -> int | None:\n"
    "    return {**x} | {'a': 1}\n"
)

PLAIN = (
    "def f(x: int | None = None) -> int | None:\n"
    "    z: int | None = 4 | 5\n"
    "    return z\n"
    "\n"
    "\n"
    "class C:\n"
    "    y: int | None = 1\n"
    "\n"
    "    def g(self):\n"
    "        w: int | None = 2\n"
    "\n"
    "        class D:\n"
    "            v: int | None = 3\n"
    "\n"
    "        return w, D\n"
)


def _bars(source: str, row: int) -> list[int]:
    """The character columns of each ``|`` on ``row``."""
    line = source.splitlines()[row - 1]
    return [col for col, char in enumerate(line) if char == "|"]


def _session(tmp_path: Path, source: str, positions: dict[str, tuple[int, int]], name="cpersona/m.py") -> Path:
    """A cosmic-ray session holding one ``|`` mutant at each position, none run yet."""
    (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(source, encoding="utf-8")
    session = tmp_path / "session.sqlite"
    con = sqlite3.connect(session)
    con.execute(
        "CREATE TABLE mutation_specs (job_id TEXT, module_path TEXT, operator_name TEXT, start_pos_row INTEGER, "
        "start_pos_col INTEGER, end_pos_row INTEGER, end_pos_col INTEGER, definition_name TEXT)"
    )
    con.execute("CREATE TABLE work_items (job_id TEXT)")
    con.execute("CREATE TABLE work_results (job_id TEXT, worker_outcome TEXT, test_outcome TEXT, output TEXT)")
    for job, (row, col) in positions.items():
        con.execute(
            "INSERT INTO mutation_specs VALUES (?,?,?,?,?,?,?,?)",
            (job, name, "core/ReplaceBinaryOperator_BitOr_Mul", row, col, row, col + 1, "f"),
        )
        con.execute("INSERT INTO work_items VALUES (?)", (job,))
    con.commit()
    con.close()
    return session


def _left_out(session: Path) -> set[str]:
    con = sqlite3.connect(session)
    try:
        return {
            job
            for (job,) in con.execute(
                "SELECT job_id FROM work_results WHERE worker_outcome = 'SKIPPED' AND output = ?",
                (lane.UNEVALUATED_ANNOTATION_OUTPUT,),
            )
        }
    finally:
        con.close()


def test_in_a_module_that_postpones_annotations_every_annotation_mutant_is_left_out(tmp_path):
    x, default, e, returns = _bars(POSTPONED, 4)
    assert (x, default, e, returns) == (24, 43, 58, 77)  # as cosmic-ray recorded them
    (union,) = _bars(POSTPONED, 5)
    session = _session(
        tmp_path,
        POSTPONED,
        {"x": (4, x), "default": (4, default), "e": (4, e), "returns": (4, returns), "union": (5, union)},
    )
    assert lane.mark_unevaluated_annotations(session, tmp_path) == 3
    # A default value and a dict union in the body are run: their mutants stay.
    assert _left_out(session) == {"x", "e", "returns"}
    assert len(lane.pending_specs(session)) == 2
    counts = lane.classify(session, tmp_path, {})["counts"]
    assert counts["skipped_unevaluated_annotation"] == 3 and counts["skipped_by_filter"] == 0


def test_without_postponed_annotations_only_those_of_local_variables_are_left_out(tmp_path):
    param, returns = _bars(PLAIN, 1)
    local_annotation, local_value = _bars(PLAIN, 2)
    positions = {
        "param": (1, param),
        "returns": (1, returns),
        "local": (2, local_annotation),
        "value": (2, local_value),
        "class": (7, _bars(PLAIN, 7)[0]),
        "method local": (10, _bars(PLAIN, 10)[0]),
        "class in a method": (13, _bars(PLAIN, 13)[0]),
    }
    session = _session(tmp_path, PLAIN, positions)
    lane.mark_unevaluated_annotations(session, tmp_path)
    # Parameter, return and class annotations are evaluated when their definition
    # runs, and so is the value an annotated name is given.
    assert _left_out(session) == {"local", "method local"}


def test_columns_are_counted_in_characters_as_cosmic_ray_counts_them():
    line = POSTPONED.splitlines()[3]
    spans = lane.unevaluated_annotations(POSTPONED)
    # The annotation of é starts one character, but two bytes, after the é.
    start = line.index("int | None = 3")
    assert ((4, start), (4, start + len("int | None"))) in spans


def test_a_module_that_cannot_be_read_keeps_all_its_mutants(tmp_path):
    session = _session(tmp_path, POSTPONED, {"x": (4, 24)})
    (tmp_path / "cpersona" / "m.py").unlink()
    assert lane.mark_unevaluated_annotations(session, tmp_path) == 0
    assert len(lane.pending_specs(session)) == 1


def test_the_summary_says_how_many_were_left_out(tmp_path):
    out = tmp_path / "summary.md"
    lane.write_summary(
        {"status": "ok", "counts": {"skipped_unevaluated_annotation": 3}, "in_scope": 0, "survivors": []},
        str(out),
    )
    assert "**left out:** 3 mutants inside annotations Python never evaluates" in out.read_text(encoding="utf-8")
