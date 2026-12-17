#!/usr/bin/env python3
"""The checks a push runs before it leaves: the fast, deterministic ones that CI
would otherwise be the first to fail.

Every push runs ruff at the version CI pins, the bug ledger, the facts the docs
claim, and an anchor count over the whole mutation catalog. A push to a branch
also runs the catalog mutations it wrote: those that differ both from where the
branch left master and from what the remote branch already has. A new mutation
that no test catches is found here instead of on CI. The mutations the push did
not write are judged by the pull request's CI, and the test suite and the diff
mutation lane stay there too: a hook that takes many minutes on every push is a
hook people skip.

The mutations are judged against a time limit (`JUDGING_SECONDS`), because git
holds its connection to the remote open and silent while the hook runs, and a
push whose hook ran for about five minutes was dropped: git exited 141 and the
branch never arrived. The hook runs no whole suite, and starts no mutation once
the limit has passed. A mutation it did not reach, or one only the whole suite
can judge (an equivalent mutant, or one its own test files do not catch), is
named with the command that judges it; once that passes, the same commit is
pushed again with PUSH_CHECKS=off.

It is a git pre-push hook. It reads the ref lines git passes on stdin and checks
the working tree, so it refuses a push whose commit is not the one checked out,
or whose tracked files have changes that are not committed: the tree would not
be what is pushed. PUSH_CHECKS=off skips it. To use it in a clone:

    ln -s ../../scripts/pre-push-checks.py .git/hooks/pre-push
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

ZERO = "0" * 40
DEFAULT_BRANCH = "master"
# A push whose hook took 98 seconds went through, and one that took about five
# minutes did not. The limit is when the last mutation may start; that one still
# runs its own test files, with and without the mutant.
JUDGING_SECONDS = 90
# mutation-proof.py's exit code when it stopped with mutations left (NOT_ALL_JUDGED).
NOT_ALL_JUDGED = 3


def git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def say(line: str) -> None:
    print(f"pre-push-checks: {line}", file=sys.stderr)


def ruff_version(ci_text: str) -> str:
    """The ruff version CI lints with: another version checks other rules."""
    found = re.search(r"uvx ruff@(\S+) check", ci_text)
    if not found:
        raise SystemExit("pre-push-checks: .github/workflows/ci.yml pins no `uvx ruff@<version> check`")
    return found.group(1)


def branch_updates(lines: list[str]) -> list[tuple[str, str, str]]:
    """(local sha, remote branch, remote sha) for each branch the push updates.

    A tag or a deletion carries no tree to check."""
    updates = []
    for line in lines:
        parts = line.split()
        if len(parts) != 4:
            continue
        _, local_sha, remote_ref, remote_sha = parts
        if not remote_ref.startswith("refs/heads/") or local_sha == ZERO:
            continue
        updates.append((local_sha, remote_ref[len("refs/heads/") :], remote_sha))
    return updates


def catalog_bases(local_sha: str, branch: str, remote_sha: str, repo: Path) -> list[str]:
    """The commits whose mutation catalogs the pushed one is compared with.

    A catalog mutation is judged when it differs from every one of them. A push
    to the default branch is a merge whose pull request's CI judged what it
    wrote, so it compares with itself and judges none. A push to a branch
    compares with where the branch left master, so what master brought in by a
    rebase or a merge is not judged again, and with what the remote branch has,
    when that commit is here, so each push judges only what it changed."""
    if branch == DEFAULT_BRANCH:
        return [local_sha]
    left = git("merge-base", local_sha, f"origin/{DEFAULT_BRANCH}", cwd=repo)
    if left.returncode != 0:
        raise SystemExit(
            f"pre-push-checks: cannot tell where {local_sha[:12]} left origin/{DEFAULT_BRANCH}; fetch it first"
        )
    bases = [left.stdout.strip()]
    if remote_sha != ZERO and git("cat-file", "-e", f"{remote_sha}^{{commit}}", cwd=repo).returncode == 0:
        bases.append(remote_sha)
    return bases


def fast_checks(repo: Path) -> list[tuple[str, list[str]]]:
    ci = (repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    return [
        ("lint", ["uvx", f"ruff@{ruff_version(ci)}", "check", "."]),
        ("bug ledger", ["bash", "scripts/verify-issues.sh"]),
        ("docs facts", ["uv", "run", "--frozen", "python", "scripts/check-docs-facts.py"]),
    ]


def run_check(name: str, cmd: list[str], repo: Path) -> bool:
    started = time.monotonic()
    done = subprocess.run(cmd, cwd=repo, capture_output=True, text=True)
    took = time.monotonic() - started
    if done.returncode == 0:
        say(f"{name} ok ({took:.0f}s)")
        return True
    say(f"{name} FAILED ({took:.0f}s): {' '.join(cmd)}")
    print((done.stdout + done.stderr)[-3000:], file=sys.stderr)
    return False


def run_mutations(bases: list[str], repo: Path) -> int:
    """Count every anchor, then judge the catalog mutations that differ from every base."""
    say(f"mutation anchors, and the catalog mutations this push wrote (against {', '.join(b[:12] for b in bases)})")
    cmd = ["uv", "run", "--frozen", "python", "scripts/mutation-proof.py", "--time-limit", str(JUDGING_SECONDS)]
    for base in bases:
        cmd += ["--written-since", base]
    return subprocess.run(cmd, cwd=repo).returncode


def main(stdin=sys.stdin) -> int:
    if os.environ.get("PUSH_CHECKS", "on") == "off":
        say("skipped (PUSH_CHECKS=off)")
        return 0
    updates = branch_updates(stdin.read().splitlines())
    if not updates:
        return 0
    repo = Path(git("rev-parse", "--show-toplevel").stdout.strip())
    head = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    elsewhere = [branch for sha, branch, _ in updates if sha != head]
    if elsewhere:
        say(
            f"the push sends {', '.join(elsewhere)} at a commit that is not checked out, and the checks"
            " read the working tree. Check it out first, or push with PUSH_CHECKS=off."
        )
        return 1
    dirty = git("status", "--porcelain", "--untracked-files=no", cwd=repo).stdout.strip()
    if dirty:
        say(
            "tracked files have changes that are not committed, so the working tree is not what is pushed."
            " Commit them or set them aside first, or push with PUSH_CHECKS=off."
        )
        return 1
    # Every check runs, so one push reports every failure instead of the first.
    passed = [run_check(name, cmd, repo) for name, cmd in fast_checks(repo)]
    if not all(passed):
        return 1
    judged = run_mutations(catalog_bases(*updates[0], repo), repo)
    if judged == NOT_ALL_JUDGED:
        say(
            "the push stopped before judging every mutation it wrote (above: which, and why)."
            " Run the command printed there; when every verdict is as expected, push this same"
            " commit again with PUSH_CHECKS=off. The other checks passed for it."
        )
        return 1
    return 0 if judged == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
