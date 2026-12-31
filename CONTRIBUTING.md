# Contributing

Thanks for looking. cpersona is a small project with a single maintainer, so
this document exists to save you from guessing what the gates are — not to put
a process between you and a fix.

Bug reports and questions do not need any of this: see
[SUPPORT.md](SUPPORT.md). Security issues have their own channel and must not
go in a public issue — see [SECURITY.md](SECURITY.md).

## Before you write code

Open an issue first if the change touches any of these. Not because they are
unwelcome, but because they have constraints that are cheaper to discuss than
to discover in review:

- **The database schema.** The schema is preserved across a release line, so a
  migration is a release-planning decision, not a patch.
- **MCP tool contracts** — tool names, argument shapes, or response shapes.
  Agents branch on these, so a change has to be staged through the
  pre-release ladder described in [SUPPORT.md](SUPPORT.md).
- **New tools.** The tool count is already above what directory reviewers
  consider focused; adding one needs a reason that consolidation cannot serve.

Everything else — bug fixes, tests, documentation, internal refactors — you can
just send.

## Development setup

Python 3.11 or newer (see `requires-python` in `pyproject.toml`) and
[uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Cloto-dev/cpersona.git
cd cpersona
uv sync --frozen
```

`.python-version` pins the checkout to Python 3.13, the version of every CI job
that runs one version, so `uv sync` and `uv run` use it: uv downloads it when it
is missing and rebuilds a `.venv` made with another version. A test that fails
only on 3.13 then fails on your machine before it reaches CI. CI also runs the
suite on 3.11; `UV_PYTHON=3.11 uv run --frozen pytest` does the same, rebuilding
`.venv` on 3.11 until the next plain `uv run` rebuilds it on 3.13.

No embedding server is needed to develop or to run the suite: the tests are
hermetic and bounded, and the embedding path is exercised through fakes.

A test shares its process with the tests that run before it: locally that is
the whole suite, and in CI's test job the files are split over four worker
processes that each run their files one after another (`uv run --frozen pytest
-n 4 --dist loadfile` does the same locally). So a test must leave shared state
as it found it. `tests/conftest.py` errors a test that changes the environment, the
`config` module, the database path or its flags, the task queue, the ACL
configuration, the embedding client or the update check's test transport and
does not put it back (use `monkeypatch`), then puts it back so the tests after
it are not affected. Caches the server changes as it works (embedding health,
no-persist pauses, calibration, the update check's verdict and notices) are
reset before and after every test instead. It also errors a test that leaves
the shared write connection without its worker thread, and stops the run when a
test module writes the environment while it is imported. To check that your
tests do not depend on the order they run in, run the suite backwards or
shuffled, and run your test file alone. CI runs the suite backwards on every
pull request; weekly it runs it backwards, in three shuffled orders, and file by
file with each file in a process of its own:

```bash
CPERSONA_TEST_ORDER=reverse uv run --frozen pytest
CPERSONA_TEST_ORDER=shuffle:42 uv run --frozen pytest   # any seed; the same seed gives the same order
uv run --frozen pytest tests/test_<your_file>.py          # one file alone
```

## The gates

Run these three before opening a PR. CI runs the same checks, so a green local
run is a good predictor of a green PR:

```bash
uvx ruff@0.15.21 check .      # lint — pinned version, same as CI
uv run --frozen pytest        # the test suite
bash scripts/verify-issues.sh # the bug ledger must still verify
```

`scripts/pre-push-checks.py` runs the fast ones before a push leaves: ruff at
CI's version, the bug ledger, the facts the docs claim, and an anchor count over
the mutation catalog, plus the catalog mutations the push itself added or
altered, each by its own test files. It does not run the suite, and starts no
mutation after 90 seconds: git holds the push's connection open while the hook
runs, and a long hook gets the push dropped. A mutation it cannot judge that
way (an equivalent mutant, one its own test files do not catch, or one past the
limit) stops the push with the command that judges it; once that passes, push
the same commit again with `PUSH_CHECKS=off`. Use it as the clone's pre-push
hook:

```bash
ln -s ../../scripts/pre-push-checks.py .git/hooks/pre-push
```

CI additionally builds the wheel and imports it from a clean environment, and
runs a mutation proof over the seams that carry it. If one of those fails on
your PR and you cannot reproduce it locally, say so in the PR — it is more
likely a gap in the gate than something you did.

## The bug ledger

`qa/issue-registry.json` is the record of every known defect: what it was, the
pattern that reproduces it, and what closed it. Two rules:

- **Number the bug before you fix it.** Add the entry first, then write the
  fix, so the commit and the ledger agree on what `bug-NNN` refers to. Fixing
  first and numbering afterwards is how entries end up pointing at the wrong
  change.
- **`scripts/verify-issues.sh` is read-only infrastructure.** It verifies the
  ledger against the tree; do not edit it to make a check pass.

When you fix a registered bug, update its entry (`status`, `fix_note`, and the
`pattern`/`expected` fields if the reproduction moved) as part of the same
change, then make `verify-issues.sh` pass.

A fixed entry claims that its tests catch the defect, and CI checks that
claim on the pull request: `scripts/fail-to-pass.py` runs the test functions
the PR adds or changes against the base commit's code, with the PR's `tests/`
laid over it, and fails the `verify-issues` job when every test attributed to
a newly fixed entry passes there. Name those tests in the entry's `fix_note`
(for example, "reverting the fix fails `test_x`") so they are attributed to
it; changed tests that no entry names are shared by the entries that name
none. A test that cannot run on the old code, such as one that imports a name
the fix introduces, is reported as inconclusive rather than as a failure, and
an entry whose fix lives in `tests/` is not checked.

## Commits and PRs

- Write commit messages and code comments in **English**. This is a public
  repository and English is its working language.
- Keep your own authorship. Do not set the author to the project identity.
- One reviewable change per PR. If a fix and a refactor are separable, they are
  two PRs.
- Tests belong with the change. A bug fix without a test that fails before it
  is a fix that can come back.

## License of what you send

CPersona is under the [MIT license](LICENSE), and what you send is contributed
under the same license, as [GitHub's terms](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service#6-contributions-under-repository-license)
already say. Please make sure that you have the right to send it: that it is
your own work, or that its license allows it and you say where it comes from.
There is no contributor agreement to sign.

## Release lines

Which line your change lands on, what a pre-release means, and how a line is
promoted are all defined in [SUPPORT.md](SUPPORT.md), which is the operative
instance of [docs/RELEASE_LIFECYCLE_STANDARD.md](docs/RELEASE_LIFECYCLE_STANDARD.md).
You do not need to pick a version — the maintainer does that at release time.
