"""What a push checks before it leaves, and what it compares the catalog with.

`scripts/pre-push-checks.py` runs the fast checks CI would otherwise be the
first to fail, and the catalog mutations the push itself wrote. These tests pin
which refs it reads, which commit the catalog is compared with, that it refuses
to check a tree that is not the one being pushed, and that one push reports
every failing check instead of the first.
"""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ZERO = "0" * 40


def _load():
    path = ROOT / "scripts" / "pre-push-checks.py"
    spec = importlib.util.spec_from_file_location("pre_push_checks", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


P = _load()


# ---------------------------------------------------------------------------
# ruff_version
# ---------------------------------------------------------------------------


def test_lint_runs_the_ruff_version_ci_pins():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    lint = dict(P.fast_checks(ROOT))["lint"]
    assert lint[:2] == ["uvx", f"ruff@{P.ruff_version(ci)}"]
    assert f"uvx ruff@{P.ruff_version(ci)} check ." in ci


def test_the_version_is_read_from_the_check_line():
    assert P.ruff_version("steps:\n  - run: uvx ruff@1.2.3 check .\n") == "1.2.3"


def test_a_workflow_that_pins_no_ruff_stops_the_push():
    with pytest.raises(SystemExit):
        P.ruff_version("steps:\n  - run: uvx ruff check .\n")


# ---------------------------------------------------------------------------
# branch_updates
# ---------------------------------------------------------------------------


def test_only_branch_updates_carry_a_tree_to_check():
    lines = [
        f"refs/heads/fix {'a' * 40} refs/heads/fix {'b' * 40}",
        f"refs/tags/v1 {'c' * 40} refs/tags/v1 {ZERO}",
        f"(delete) {ZERO} refs/heads/old {'d' * 40}",
        "",
        "not a ref line",
    ]
    assert P.branch_updates(lines) == [("a" * 40, "fix", "b" * 40)]


# ---------------------------------------------------------------------------
# catalog_bases, against a real repository
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """master at commit 1 (also origin/master), a branch two commits past it."""
    _git(tmp_path, "init", "-q", "-b", "master")
    for n in range(1, 4):
        (tmp_path / "f").write_text(str(n), encoding="utf-8")
        _git(tmp_path, "add", "f")
        _git(tmp_path, "commit", "-q", "-m", str(n))
        if n == 1:
            _git(tmp_path, "update-ref", "refs/remotes/origin/master", "HEAD")
    shas = _git(tmp_path, "rev-list", "--reverse", "HEAD").split()
    return tmp_path, shas


def test_a_push_to_master_compares_the_catalog_with_itself(repo):
    path, (c1, c2, c3) = repo
    assert P.catalog_bases(c3, "master", c1, path) == [c3]


def test_a_branch_the_remote_has_compares_with_where_it_left_master_and_what_the_remote_has(repo):
    path, (c1, c2, c3) = repo
    # Where it left master keeps out what a rebase brought in; the remote keeps
    # out what an earlier push already judged.
    assert P.catalog_bases(c3, "fix", c2, path) == [c1, c2]


def test_a_new_branch_compares_with_where_it_left_master(repo):
    path, (c1, c2, c3) = repo
    assert P.catalog_bases(c3, "fix", ZERO, path) == [c1]


def test_a_remote_commit_not_fetched_is_left_out(repo):
    path, (c1, c2, c3) = repo
    assert P.catalog_bases(c3, "fix", "e" * 40, path) == [c1]


def test_without_origin_master_the_push_stops(repo):
    path, (c1, c2, c3) = repo
    _git(path, "update-ref", "-d", "refs/remotes/origin/master")
    with pytest.raises(SystemExit):
        P.catalog_bases(c3, "fix", ZERO, path)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


@pytest.fixture
def hook(repo, monkeypatch):
    """main() run from the repository, with each check recorded instead of run."""
    path, shas = repo
    ran: list = []
    outcome = {"lint": True, "bug ledger": True, "docs facts": True, "mutations": 0}

    def fake_check(name, cmd, where):
        ran.append(name)
        return outcome[name]

    def fake_mutations(bases, where):
        ran.append(("mutations", bases))
        return outcome["mutations"]

    monkeypatch.chdir(path)
    monkeypatch.delenv("PUSH_CHECKS", raising=False)
    monkeypatch.setattr(P, "fast_checks", lambda where: [(n, [n]) for n in ("lint", "bug ledger", "docs facts")])
    monkeypatch.setattr(P, "run_check", fake_check)
    monkeypatch.setattr(P, "run_mutations", fake_mutations)
    return path, shas, ran, outcome


def _push(local_sha: str, branch: str = "fix", remote_sha: str = ZERO) -> io.StringIO:
    return io.StringIO(f"refs/heads/{branch} {local_sha} refs/heads/{branch} {remote_sha}\n")


def test_a_clean_push_runs_every_check_then_the_mutations_it_wrote(hook):
    path, (c1, c2, c3), ran, _ = hook
    assert P.main(_push(c3, remote_sha=c2)) == 0
    assert ran == ["lint", "bug ledger", "docs facts", ("mutations", [c1, c2])]


def test_a_failing_check_is_reported_with_the_others_and_stops_the_push(hook):
    path, (c1, c2, c3), ran, outcome = hook
    outcome["lint"] = False
    assert P.main(_push(c3)) == 1
    # The other checks still ran, so one push names every failure.
    assert ran == ["lint", "bug ledger", "docs facts"]


def test_a_mutation_no_test_catches_stops_the_push(hook):
    path, (c1, c2, c3), ran, outcome = hook
    outcome["mutations"] = 1
    assert P.main(_push(c3)) == 1


def test_a_push_of_a_commit_that_is_not_checked_out_is_refused_unchecked(hook):
    path, (c1, c2, c3), ran, _ = hook
    assert P.main(_push(c2)) == 1
    assert ran == []


def test_uncommitted_changes_to_tracked_files_refuse_the_push_unchecked(hook):
    path, (c1, c2, c3), ran, _ = hook
    (path / "f").write_text("edited", encoding="utf-8")
    assert P.main(_push(c3)) == 1
    assert ran == []


def test_an_untracked_file_does_not_refuse_the_push(hook):
    path, (c1, c2, c3), ran, _ = hook
    (path / "scratch.txt").write_text("notes", encoding="utf-8")
    assert P.main(_push(c3)) == 0


def test_a_tag_or_a_deletion_alone_runs_nothing(hook):
    path, (c1, c2, c3), ran, _ = hook
    assert P.main(io.StringIO(f"refs/tags/v1 {c3} refs/tags/v1 {ZERO}\n(delete) {ZERO} refs/heads/old {c2}\n")) == 0
    assert ran == []


def test_push_checks_off_runs_nothing(hook, monkeypatch):
    path, (c1, c2, c3), ran, _ = hook
    monkeypatch.setenv("PUSH_CHECKS", "off")
    assert P.main(_push(c2)) == 0
    assert ran == []


# ---------------------------------------------------------------------------
# the time limit on judging
# ---------------------------------------------------------------------------


def test_the_mutations_are_judged_against_the_time_limit(monkeypatch, tmp_path):
    seen: list = []

    def fake_run(cmd, cwd=None, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(P.subprocess, "run", fake_run)
    assert P.run_mutations(["b1", "b2"], tmp_path) == 0
    assert seen == [
        [
            "uv", "run", "--frozen", "python", "scripts/mutation-proof.py",
            "--time-limit", str(P.JUDGING_SECONDS),
            "--written-since", "b1", "--written-since", "b2",
        ]
    ]


def test_the_limit_is_below_the_longest_hook_known_to_have_pushed():
    # A hook that took 98 seconds went through; one of about five minutes was
    # dropped. The last mutation starts at the limit and still runs its files.
    assert P.JUDGING_SECONDS < 98


def test_the_hook_reads_the_harness_exit_code_for_mutations_left_unjudged():
    harness = (ROOT / "scripts" / "mutation-proof.py").read_text(encoding="utf-8")
    assert f"\nNOT_ALL_JUDGED = {P.NOT_ALL_JUDGED}\n" in harness


def test_a_push_that_stopped_before_judging_every_mutation_says_how_to_finish(hook, capsys):
    path, (c1, c2, c3), ran, outcome = hook
    outcome["mutations"] = P.NOT_ALL_JUDGED
    assert P.main(_push(c3)) == 1
    err = capsys.readouterr().err
    assert "stopped before judging every mutation it wrote" in err
    assert "push this same commit again with PUSH_CHECKS=off" in err


def test_a_mutation_that_fails_is_not_read_as_one_left_unjudged(hook, capsys):
    path, (c1, c2, c3), ran, outcome = hook
    outcome["mutations"] = 1
    assert P.main(_push(c3)) == 1
    assert "PUSH_CHECKS=off" not in capsys.readouterr().err
