# Checking the claims

> **Applies to: CPersona {{ version_line }}.** Each claim CPersona makes about
> itself is listed here with what it rests on, how to check it yourself, and
> what it does not show. None of it needs to be taken on trust.

---

## No generative model stores or recalls

**The claim.** The server never calls a generative model. It does not
summarize, extract, rewrite or judge: the calling agent does that and hands
CPersona the result. Its only model traffic is to the embedding server, for
vector search.

**What it rests on.**

- [Architecture: Zero LLM dependency](architecture.md#zero-llm-dependency)
  states the design and what it trades.
- The source tree carries a snapshot of a shared MCP library, and that snapshot
  includes an LLM client. The wheel leaves it out, and
  `test_excluded_vendored_modules_are_unreachable` in
  [tests/test_structural_gates.py](https://github.com/Cloto-dev/cpersona/blob/master/tests/test_structural_gates.py)
  fails CI if any CPersona module could import a module the wheel leaves out.

**Check it yourself.** Download the wheel (`pip download cpersona --no-deps`)
and list its files (`python -m zipfile -l cpersona-*.whl`): there is no
`llm_provider.py` in it.

**What it does not show.** An embedding model is still a model. Vector search
depends on the one you run, and its quality limits what recall can find.
Without an embedding server, recall falls back to keyword search and says so
on every call.

## 89.60% on LongMemEval-S and 84.03% on LoCoMo, on a shared pipeline

**The claim.** On [OmniMemEval](https://github.com/MemTensor/OmniMemEval)'s
shared pipeline (answers by `gpt-4.1-mini`, judged by `gpt-4o-mini`),
CPersona 2.6.11 in `pro` mode answered 89.60% of the 500 LongMemEval-S
questions and 84.03% of LoCoMo. In `lite` mode it answered 82.20% of
LongMemEval-S, handing the answer model 993 tokens a question, under a
quarter of `pro`'s 4,262.

**What it rests on.**

- [OmniMemEval's results](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/results.md)
  list the `pro` row beside every other system run on the same pipeline, as
  a contributor run, and
  [its page on CPersona](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/cpersona.md)
  gives the provenance. The `lite` row is in the published-reference part of
  [the LongMemEval table](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/benchmark_results/longmemeval.md).
- [The run records](https://github.com/Cloto-dev/cpersona-omnimemeval-2.6.11)
  hold every question's retrieval, answer and judgment.
- [The results page](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/measurements/results-omnimemeval-2_6_11.md)
  gives the settings, the rules registered before the runs, and every
  departure from a clean run.

**Check it yourself.**

- Recompute every published number from the records: in the run records
  repository, `python verify/recompute.py`.
- Run it again: OmniMemEval carries a CPersona adapter, so the whole run can
  be repeated with your own API keys.

**What it does not show.**

- These are this project's own runs on the shared pipeline, not an
  independent rerun.
- The response modes were developed on LongMemEval-S. The shape of `pro` was
  chosen on 100 of the 500 questions; `pro` answers 93.00% of those 100 and
  88.75% of the other 400. Every question was used for development or a
  release check at some point. LoCoMo's answers were not used to choose any
  setting.
- The judge was called by its alias, and the model behind it was not recorded
  for each call.
- One run's sampling error is about ±3 points. Among the results reproduced
  on the shared pipeline, one system answers more of LongMemEval-S (91.20%)
  and four answer more of LoCoMo. The published-reference part of the tables
  lists higher scores that were not run on the shared pipeline.
- These are 2.6.11's numbers. 2.6.13 changed what `pro` returns
  ([release notes](https://github.com/Cloto-dev/cpersona/releases/tag/v2.6.13));
  `lite` returns what it did.
- Scores that vendors publish from their own pipelines are measured
  differently and cannot be compared with these tables.

## A change meant to improve recall is judged before it ships

**The claim.** A change meant to improve recall is measured against a rule
written down before the run, and the result is published when it shows no
gain as well as when it does.

**What it rests on.** [Progress of 2.6](PROGRESS_2_6.md) gives each item of
the line with its evidence, and keeps the items that were measured and
rejected on the page. The measurement records are in
[benchmarks/measurements](https://github.com/Cloto-dev/cpersona/tree/master/benchmarks/measurements).
For example, 2.6.13's release notes report that its change to `pro` answered
347 of 400 LongMemEval-S questions against 352 before it: not clearly worse,
and not a gain.

**What it does not show.** The rules and the runs are this project's own.
How a release is gated beyond these measurements, by audits, the bug ledger,
structural CI gates and mutation proofs, is in
[Quality Assurance](quality-assurance.md).
