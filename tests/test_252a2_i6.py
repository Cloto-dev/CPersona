"""Regression tests for the 252-a2 audit item I6 (verify-issues gate).

bug-152: scripts/verify-issues.sh serialized the 7 registry fields joined with '|'
and re-read them with `IFS='|'`. Any field containing a literal pipe shifted
every following field, so bug-012's pattern
``AFTER UPDATE ON (memories|episodes) BEGIN`` was mis-parsed: its verdict
silently evaporated (no branch matched the shifted ``expected`` token) while the
gate still exited 0. The fix switches the record separator to an ASCII unit
separator (\\x1f) in both the Python emitter and the bash reader, asserts no
field contains the separator, and reconciles the emitted vs. parsed record count
so a dropped row fails the gate loudly instead of passing green.

These tests run the actual script (never a reimplementation) so they exercise
the real serialization/parse hand-off.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "verify-issues.sh"
REGISTRY = REPO_ROOT / "qa" / "issue-registry.json"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def _run(script: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script)],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _make_root(
    tmp_path: Path,
    issues: list[dict],
    files: dict[str, str],
    schema: str | None = "qa/issue-registry.schema.md",
) -> Path:
    """Build a throwaway project root: a copy of the real script plus a crafted
    registry and any pattern-target files. The script derives its project root
    from its own location, so a copy under tmp/scripts sees tmp/qa/registry.

    The registry it writes is VALID by default, schema pointer included, so that
    every case below breaks exactly the one thing it names. Pass schema=None to
    omit the pointer, or a string to point it somewhere of your choosing."""
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "qa").mkdir(parents=True, exist_ok=True)
    shutil.copy(SCRIPT, tmp_path / "scripts" / "verify-issues.sh")
    (tmp_path / "qa" / "issue-registry.schema.md").write_text(
        "# schema stand-in\n", encoding="utf-8"
    )
    registry: dict = {}
    if schema is not None:
        registry["$schema"] = schema
    registry["issues"] = issues
    (tmp_path / "qa" / "issue-registry.json").write_text(
        json.dumps(registry), encoding="utf-8"
    )
    for rel, content in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return tmp_path


def _parse_summary(output: str) -> dict[str, int]:
    plain = _strip_ansi(output)
    counts: dict[str, int] = {}
    for key, label in (
        ("total", "Total issues"),
        ("verified", "Verified"),
        ("stale", "Stale"),
        ("fixed", "Fixed"),
        ("errors", "Errors"),
    ):
        m = re.search(rf"^{re.escape(label)}:\s+(\d+)\s*$", plain, re.MULTILINE)
        assert m is not None, f"missing summary line {label!r} in output:\n{plain}"
        counts[key] = int(m.group(1))
    return counts


def test_real_gate_checks_bug012_and_no_row_is_dropped() -> None:
    """The gate must evaluate bug-012 (whose pattern embeds a '|') and its
    Total must equal the sum of the four verdict counters — i.e. no registry
    row silently evaporates. On the pre-fix script bug-012 was dropped, so the
    counters summed to Total-1 and 'bug-012' never appeared."""
    result = _run(SCRIPT, REPO_ROOT)
    assert result.returncode == 0, (
        f"gate exited {result.returncode}\nSTDOUT:\n{result.stdout}\n"
        f"STDERR:\n{result.stderr}"
    )

    output = result.stdout
    assert "bug-012" in _strip_ansi(output), (
        "bug-012 has no verdict line — the pipe in its pattern shifted the "
        "fields and its check evaporated"
    )

    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    non_obsolete = sum(
        1 for i in registry.get("issues", []) if i.get("status") != "obsolete"
    )

    counts = _parse_summary(output)
    assert counts["total"] == non_obsolete, (
        f"Total={counts['total']} but registry has {non_obsolete} non-obsolete "
        "issues"
    )
    counter_sum = (
        counts["verified"] + counts["stale"] + counts["fixed"] + counts["errors"]
    )
    assert counter_sum == counts["total"], (
        f"verdict counters sum to {counter_sum} but Total={counts['total']} — "
        "a registry row was silently dropped by the field parser"
    )


def test_pipe_bearing_pattern_is_not_dropped(tmp_path: Path) -> None:
    """A single issue whose pattern contains a literal '|' must still receive a
    verdict. Pre-fix, the '|' join shifted its fields (expected became a stray
    token that matched neither 'present' nor 'absent'), so the row was counted
    in Total but produced no verdict — Total (1) exceeded the counter sum (0)."""
    root = _make_root(
        tmp_path,
        issues=[
            {
                "id": "bug-pipe",
                "severity": "MEDIUM",
                "file": "target.py",
                "pattern": "FOO|BAR",
                "expected": "absent",
                "status": "fixed",
                "summary": "pattern with an embedded pipe",
            }
        ],
        files={"target.py": "nothing to see here\n"},
    )
    result = _run(root / "scripts" / "verify-issues.sh", root)
    assert result.returncode == 0, (
        f"exit {result.returncode}\n{result.stdout}\n{result.stderr}"
    )
    assert "bug-pipe" in _strip_ansi(result.stdout), (
        "the pipe-bearing issue produced no verdict — its fields were shifted"
    )
    counts = _parse_summary(result.stdout)
    assert counts["total"] == 1
    counter_sum = (
        counts["verified"] + counts["stale"] + counts["fixed"] + counts["errors"]
    )
    assert counter_sum == 1, "the pipe-bearing row was dropped from the verdicts"


def test_emitter_rejects_separator_char_in_field(tmp_path: Path) -> None:
    """A field carrying the reserved record separator (unit separator) must
    abort the gate non-zero with a FATAL message, not silently corrupt the
    stream. Pre-fix (no assertion, '|' transport) such a field passed through
    and the gate exited 0."""
    root = _make_root(
        tmp_path,
        issues=[
            {
                "id": "bug-us",
                "severity": "LOW",
                "file": "target.py",
                "pattern": "present-marker",
                "expected": "present",
                "status": "fixed",
                "summary": "summary with a \x1f unit separator inside",
            }
        ],
        files={"target.py": "present-marker\n"},
    )
    result = _run(root / "scripts" / "verify-issues.sh", root)
    combined = _strip_ansi(result.stdout + result.stderr)
    assert result.returncode != 0, (
        f"gate exited 0 despite a reserved separator in a field:\n{combined}"
    )
    assert "FATAL" in combined, (
        f"expected a FATAL diagnostic for the corrupt field, got:\n{combined}"
    )


# ---------------------------------------------------------------------------
# bug-309 — a registry the gate cannot read must not read as a clean one.
#
# Malformed JSON already aborted (json.load raises inside a command substitution
# under `set -e`). What did not was a file that PARSES and carries the wrong
# shape: `data.get('issues', [])` answered the same empty list for a missing key,
# a mistyped key and a wrong type, and the run printed a no-issues summary and
# exited 0. A registry of 298 entries silently becoming 0 is the exact shape of
# a truncated or half-written file, and it is the one input on which a
# verification gate must never report success.
#
# Each case is asserted on the exit code rather than on the message: the message
# is for a human, the exit code is what CI reads.
# ---------------------------------------------------------------------------


def _root_with_raw_registry(tmp_path: Path, raw: str) -> Path:
    (tmp_path / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "qa").mkdir(parents=True, exist_ok=True)
    shutil.copy(SCRIPT, tmp_path / "scripts" / "verify-issues.sh")
    (tmp_path / "qa" / "issue-registry.json").write_text(raw, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "raw,why",
    [
        ("{}", "no issues key at all"),
        ('{"isues": [{"id": "bug-001"}]}', "the key is mistyped, so the entries are invisible"),
        ('{"issues": {}}', "issues is an object, and iterating it yields no records"),
        ("[]", "the root is a list, so .get would not even exist"),
        ('{"issues": []}', "the registry parses and declares nothing"),
        ('{"issues": [ truncated', "the file was cut mid-write"),
    ],
)
def test_unreadable_registry_never_exits_zero(tmp_path: Path, raw: str, why: str) -> None:
    root = _root_with_raw_registry(tmp_path, raw)
    result = _run(root / "scripts" / "verify-issues.sh", root)
    assert result.returncode != 0, (
        f"the gate exited 0 on a registry that {why}; combined output:\n"
        + _strip_ansi(result.stdout + result.stderr)
    )
    assert "All issues verified successfully" not in _strip_ansi(result.stdout)


def test_a_filter_matching_nothing_is_still_a_pass(tmp_path: Path) -> None:
    """The counterpart, so the guard above cannot be satisfied by refusing every
    empty answer: `--filter` selecting none of a registry that WAS read is a real
    passing result, and must stay one. Without this, the fix for bug-309 would
    make `--filter open` fail the day the last open issue is closed.
    """
    root = _make_root(
        tmp_path,
        [
            {
                "id": "bug-001",
                "severity": "LOW",
                "file": "src/a.py",
                "pattern": "needle",
                "expected": "present",
                "status": "fixed",
                "summary": "already fixed",
            }
        ],
        {"src/a.py": "needle\n"},
    )
    result = subprocess.run(
        ["bash", str(root / "scripts" / "verify-issues.sh"), "--filter", "open"],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, _strip_ansi(result.stdout + result.stderr)
    assert "No issues matched" in _strip_ansi(result.stdout)


# ---------------------------------------------------------------------------
# bug-400 — a row with an unrecognised `expected` got no verdict, and passed.
# ---------------------------------------------------------------------------
#
# The verdict block was an `if present` / `elif absent` with no else, so a row
# spelled any other way incremented `total` and touched none of the four
# counters. A gate whose whole purpose is to prove that every entry still
# describes the tree therefore had a row class it said nothing about, and a typo
# in one field was enough to remove that entry from the check with the run green.
# The same shape as bug-012: a verdict that evaporates while the gate exits 0.


def _row(**over) -> dict:
    row = {
        "id": "bug-999",
        "severity": "LOW",
        "file": "src/thing.py",
        "pattern": "needle",
        "expected": "present",
        "status": "open",
        "summary": "a crafted row",
    }
    row.update(over)
    return row


def test_an_unrecognised_expected_value_fails_the_gate(tmp_path) -> None:
    root = _make_root(
        tmp_path, [_row(expected="bogus")], {"src/thing.py": "needle\n"}
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)

    assert result.returncode != 0, (
        "a row the gate cannot classify exited 0:\n" + _strip_ansi(result.stdout)
    )
    assert "bug-999" in _strip_ansi(result.stdout), (
        "the unclassifiable row left no trace in the output"
    )


def test_every_row_reaches_one_of_the_four_counters(tmp_path) -> None:
    """Total must equal the counters, whatever the rows say -- the bug-012 property."""
    root = _make_root(
        tmp_path,
        [
            _row(id="bug-901", expected="present"),
            _row(id="bug-902", expected="absent", pattern="nowhere"),
            _row(id="bug-903", expected="bogus"),
        ],
        {"src/thing.py": "needle\n"},
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)
    counts = _parse_summary(result.stdout)

    assert counts["total"] == 3
    assert counts["verified"] + counts["stale"] + counts["fixed"] + counts["errors"] == 3


def test_the_two_recognised_values_still_classify(tmp_path) -> None:
    """The control: the else branch must not have eaten the branches beside it."""
    root = _make_root(
        tmp_path,
        [
            _row(id="bug-901", expected="present"),
            _row(id="bug-902", expected="absent", pattern="nowhere"),
        ],
        {"src/thing.py": "needle\n"},
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)
    counts = _parse_summary(result.stdout)

    assert result.returncode == 0, _strip_ansi(result.stdout)
    assert counts["verified"] == 1 and counts["fixed"] == 1 and counts["errors"] == 0


# ---------------------------------------------------------------------------
# bug-431 — an empty pattern read as a verdict the entry had not earned.
# ---------------------------------------------------------------------------
#
# `grep -c "" file` matches every line, so a row whose pattern was the empty
# string arrived at the `expected: present` branch with match_count set to the
# file's line count and was reported [VERIFIED] -- against a file whose contents
# were never consulted. The same shape as bug-012, bug-309 and bug-400: a row
# that leaves the gate with a verdict nothing produced. A registry reaches it by
# losing the pattern field in an edit, or by keeping the pattern under a nested
# key the extractor does not read.


def test_an_empty_pattern_fails_the_gate(tmp_path) -> None:
    root = _make_root(tmp_path, [_row(pattern="")], {"src/thing.py": "needle\n"})

    result = _run(root / "scripts" / "verify-issues.sh", root)
    plain = _strip_ansi(result.stdout)

    assert result.returncode != 0, "an entry that checks nothing exited 0:\n" + plain
    assert "bug-999" in plain, "the unusable row left no trace in the output"
    assert "VERIFIED" not in plain, (
        "an empty pattern was still counted as proof:\n" + plain
    )


def test_an_empty_pattern_is_counted_as_an_error_not_a_pass(tmp_path) -> None:
    """It must land in `errors`, so the counters still reconcile against total."""
    root = _make_root(
        tmp_path,
        [_row(id="bug-901", pattern=""), _row(id="bug-902")],
        {"src/thing.py": "needle\n"},
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)
    counts = _parse_summary(result.stdout)

    assert counts["total"] == 2
    assert counts["errors"] == 1 and counts["verified"] == 1
    assert counts["verified"] + counts["stale"] + counts["fixed"] + counts["errors"] == 2


def test_an_empty_pattern_is_refused_before_the_file_is_opened(tmp_path) -> None:
    """Pins where the guard sits, not just that it exists.

    A missing file with `expected: absent` is a legitimate [FIXED] -- the pattern
    is trivially gone. Put the guard after that branch and this row passes, so an
    entry that checks nothing keeps a green verdict by naming a file that is not
    there. The empty pattern has to be refused first: no file content can make it
    meaningful, and that includes the absence of the file.
    """
    root = _make_root(
        tmp_path,
        [_row(pattern="", expected="absent", file="src/deleted.py")],
        {},
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)
    plain = _strip_ansi(result.stdout)

    assert result.returncode != 0, "an entry that checks nothing exited 0:\n" + plain
    assert "FIXED" not in plain, "the empty pattern was excused by the missing file:\n" + plain


# ---------------------------------------------------------------------------
# Bucket reconciliation — the backstop for row classes not yet found.
# ---------------------------------------------------------------------------
#
# bug-309, bug-400 and bug-431 each close one route by which a row reached no
# verdict. The reconciliation closes the class: Total must equal the sum of the
# four counters, so a row that touches none of them fails the run whatever the
# route was. It is the check that made bug-012 visible in the first place --
# `Total: 344` against `149 + 0 + 192 + 0 = 341` -- and it is deliberately not
# reachable through the front door, since every known route is now guarded.
# These cases therefore reach it the only honest way: by breaking the script.


def _root_with_broken_script(tmp_path: Path, issues: list[dict], old: str, new: str) -> Path:
    """A project root whose copy of the script has had one substitution applied.

    Injecting the defect is the point. A guard that no input can trigger cannot
    be shown to work by feeding it input, and asserting only that it stays
    quiet on healthy runs would pass just as well if it were deleted.
    """
    root = _make_root(tmp_path, issues, {"src/thing.py": "needle\n"})
    script = root / "scripts" / "verify-issues.sh"
    text = script.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"anchor {old!r} appears {text.count(old)} times"
    script.write_text(text.replace(old, new), encoding="utf-8")
    return root


def test_a_row_that_reaches_no_counter_fails_the_gate(tmp_path) -> None:
    root = _root_with_broken_script(
        tmp_path,
        [_row(id="bug-901"), _row(id="bug-902")],
        "verified=$((verified + 1))",
        ":  # counter dropped on purpose",
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)
    plain = _strip_ansi(result.stdout)

    assert result.returncode != 0, (
        "two rows were counted in Total and none in any bucket, and the run "
        "still exited 0:\n" + plain
    )
    assert "reached no check" in plain, plain


def test_the_reconciliation_reports_the_arithmetic(tmp_path) -> None:
    """The message has to say which numbers disagreed, or it cannot be acted on."""
    root = _root_with_broken_script(
        tmp_path,
        [_row(id="bug-901")],
        "verified=$((verified + 1))",
        ":  # counter dropped on purpose",
    )

    plain = _strip_ansi(_run(root / "scripts" / "verify-issues.sh", root).stdout)

    assert "= 0, against a total of 1" in plain, plain


def test_the_reconciliation_stays_quiet_on_a_healthy_run(tmp_path) -> None:
    """The control: it must not fire on rows that did reach a verdict."""
    root = _make_root(
        tmp_path,
        [
            _row(id="bug-901", expected="present"),
            _row(id="bug-902", expected="absent", pattern="nowhere"),
            _row(id="bug-903", expected="bogus"),
            _row(id="bug-904", pattern=""),
        ],
        {"src/thing.py": "needle\n"},
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)
    plain = _strip_ansi(result.stdout)

    assert "reached no check" not in plain, (
        "the reconciliation fired on rows that all reached a verdict:\n" + plain
    )
    counts = _parse_summary(result.stdout)
    assert counts["total"] == 4 and counts["errors"] == 2


# ---------------------------------------------------------------------------
# bug-433 — the pointer to the schema, followed by nobody.
# ---------------------------------------------------------------------------
#
# `$schema` is the only link from the data to the document saying what its shape
# is, and nothing read it. In a sibling registry the field held a URL that had
# rotted into a 404 while that gate stayed green, which is what a pointer no one
# follows always eventually becomes. It is checked as a repo-relative path
# because that is the only form a gate that must work offline can follow.


@pytest.mark.parametrize(
    "schema,why",
    [
        (None, "the registry names no schema at all"),
        ("qa/not-a-file.md", "the path names nothing in the repository"),
        ("https://example.invalid/schema.md", "a URL cannot be followed from here"),
        ("/etc/passwd", "an absolute path is not repo-relative"),
        ("../../../etc/passwd", "the path escapes the repository"),
        ("../outside.md", "the path escapes the repository to a file that exists"),
        (
            "../repo-sibling/schema.md",
            "the path lands in a sibling directory whose name extends the root's",
        ),
    ],
)
def test_a_schema_pointer_that_leads_nowhere_fails(tmp_path, schema, why) -> None:
    # The root sits one level down so that real files can exist just outside it.
    # Without them every escaping path fails only because nothing is there, and a
    # gate that stopped confining the pointer to the repository would still pass:
    # it would accept any readable file the pointer can reach from the root.
    (tmp_path / "outside.md").write_text("# not this repo's schema\n", encoding="utf-8")
    sibling = tmp_path / "repo-sibling"
    sibling.mkdir()
    (sibling / "schema.md").write_text("# not this repo's schema\n", encoding="utf-8")
    root = _make_root(
        tmp_path / "repo", [_row()], {"src/thing.py": "needle\n"}, schema=schema
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)

    assert result.returncode != 0, (
        f"the gate exited 0 although {why}:\n"
        + _strip_ansi(result.stdout + result.stderr)
    )
    assert "All issues verified successfully" not in _strip_ansi(result.stdout)


def test_a_schema_pointer_that_resolves_is_accepted(tmp_path) -> None:
    """The control: the check must not reject the shape the registry actually has."""
    root = _make_root(tmp_path, [_row()], {"src/thing.py": "needle\n"})

    result = _run(root / "scripts" / "verify-issues.sh", root)

    assert result.returncode == 0, _strip_ansi(result.stdout + result.stderr)


# ---------------------------------------------------------------------------
# bug-761 — a grep error read as a count of zero.
# ---------------------------------------------------------------------------
#
# The count fell back to 0 whatever grep's exit was, so a pattern that does not
# compile, or one starting with "-" that grep took for an option, read as "no
# match": an `absent` entry was reported FIXED without its pattern ever being
# evaluated, and the run exited 0.


def test_an_absent_row_whose_pattern_grep_cannot_evaluate_fails_the_gate(tmp_path) -> None:
    root = _make_root(
        tmp_path,
        [_row(expected="absent", pattern="fts_query = build(query")],
        {"src/thing.py": "fts_query = build(query)\n"},
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)
    out = _strip_ansi(result.stdout)

    assert result.returncode != 0, "an entry whose pattern grep could not evaluate passed:\n" + out
    assert "[FIXED] bug-999" not in out, "the unevaluated absent entry was reported fixed:\n" + out
    assert "[INVALID] bug-999" in out, "the unevaluated entry left no verdict of its own:\n" + out


def test_a_pattern_that_starts_with_a_dash_is_matched_as_text(tmp_path) -> None:
    root = _make_root(tmp_path, [_row(pattern="-v flag")], {"src/thing.py": "run it with -v flag\n"})

    result = _run(root / "scripts" / "verify-issues.sh", root)
    out = _strip_ansi(result.stdout)

    assert result.returncode == 0, "a pattern starting with '-' was read as an option:\n" + out
    assert "[VERIFIED] bug-999" in out


def test_a_pattern_that_matches_nothing_is_still_a_count_of_zero(tmp_path) -> None:
    """The control: grep's own "no match" (exit 1) keeps meaning 0."""
    root = _make_root(
        tmp_path, [_row(expected="absent", pattern="nowhere")], {"src/thing.py": "needle\n"}
    )

    result = _run(root / "scripts" / "verify-issues.sh", root)
    out = _strip_ansi(result.stdout)

    assert result.returncode == 0, out
    assert "[FIXED] bug-999" in out
