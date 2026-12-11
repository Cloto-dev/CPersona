# FAQ

> **Applies to: CPersona {{ version_line }}.** Seeded from real questions asked by
> production operators (anonymized). The answers here are short; the canonical
> detail lives in [Behavior Contracts](behavior-contracts.md) and the
> [Operations Runbook](operations.md).

---

### Why does `recall` return the best match *last*?

This is a deliberate contract. Results are ordered by ascending score, so the
strongest memory sits at the end of the injected context, where LLMs attend
most strongly ("lost in the middle"). If you evaluate hit@k, index from the
tail: measuring from the head inverts your numbers. `recall_with_context` is
different — it returns a chronological merge.
→ [Contract §1](behavior-contracts.md#1-recall-return-order-last-is-best)

### My newest decisions keep losing to older ones. How do I make recency win?

In priority order:

1. **Do not rely on recall for facts that must not be missed.** Put the current decision in
   a deterministically injected surface (`CLAUDE.md` or a system prompt), and
   use memory for what is *asked for*, not for what must *always fire*.
2. **Overwrite, do not append.** `update_memory` the superseded decision. A
   stale decision that no longer exists cannot win.
3. Then, optionally, set `CPERSONA_PRIOR_AGE_RATE`, the age weight of the
   [prior](PRIOR_FUNCTION_DESIGN.md), which lets newer memories rank higher
   among the rows the quality gate admitted without ever removing an older
   one. Its default is off until the measurement that chooses a rate is done.
   `CPERSONA_CONFIDENCE_ENABLED=true` no longer blends time into the ranking
   from 2.6.0a7: it only returns a `confidence` value beside each row.

→ [When not to rely on recall](operations.md#when-not-to-rely-on-recall)

### Is `CPERSONA_CONFIDENCE_ENABLED=false` a "temporarily disabled" feature?

No. It is a conservative shipping default, not a flag disabled because
something is broken. Confidence changes ranking semantics, so it ships opt-in.
It is used in production: the maintainer's own instance runs `rsf` with
confidence on. From 2.6.0a7 enabling it only adds a `confidence` value to each
row; `CPERSONA_CONFIDENCE_ORDERING=legacy` restores the re-sort and the
confidence gate of earlier releases.
→ [Contract §2](behavior-contracts.md#2-confidence-scoring-overrides-the-fusion-mode)

### How do I keep an index of Markdown files in sync with CPersona?

There is no built-in file watcher and no upsert: CPersona is a passive server,
and ingestion is caller-driven. Two patterns are supported. (A) A dedicated
`agent_id` for the index, rebuilt wholesale on change — recommended first,
because it is provably in sync and needs no diff logic. (B) A caller-side
content-hash ledger, with `update_memory` for changed chunks. The one trap:
re-storing *changed* content under the same `msg_id` is **skipped**, not
updated, and nothing says so.
→ [Corpus indexing patterns](operations.md#corpus-indexing-and-sync-patterns)

### What should I tune for a Japanese (or other CJK) corpus?

Set `CPERSONA_RECALL_MODE=rsf`, and that is all. The rsf mode exists largely
to compensate for FTS5's weak CJK tokenization. Expect the default embedding
model to be strong when query and memory share a proper-noun or identifier
anchor, and weaker on pure concept matches. Phrasing queries with a concrete
anchor term is the right adaptation.
→ [Japanese / CJK corpora](operations.md#japanese-and-cjk-corpora)

### Recall returns too few results. Which setting widens the gate? { #recall-returns-too-few-results-which-knob-actually-widens-the-gate }

`set_recall_precision(agent_id, "lenient")`. Under the default fusion modes it
is effectively the *only* policy setting. `CPERSONA_AUTOCUT_MIN_RESULTS` does
nothing under `rsf` or `rrf`, because autocut is deliberately inert on
rank-fusion scores, and disabling the fused gate entirely is a last resort.
→ [Tuning recall](operations.md#tuning-recall)

### What happens when the corpus grows past `CPERSONA_MAX_MEMORIES`?

Nothing is deleted and nothing breaks. The constant is the *vector scan
window*, not a storage cap. Rows older than the window stay reachable through
the FTS and keyword channels, and no archival routine is needed. To reach
them by meaning as well, set `CPERSONA_VECTOR_REACH` above the window or turn
on the far seats (`CPERSONA_FAR_SEATS_ENABLED`). Raising the window itself is a setting with a cost: measured,
it cost 20 NDCG@10 points on recent answers to gain 5 on old ones.
→ [Contract §4](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)

### How often should `archive_episode` run, and does bulk backfill hurt?

The intended cadence is one episode per session, at session end.

Backfilling is harmless under the defaults. It matters only if you have
turned on the episode boundary penalty (off by default from 2.6.0a7), which
softly prefers current-session memories by halving older ones at the floor.
Its boundary is the newest episode's timestamp, so with the penalty on,
**bulk-importing historical conversations moves the boundary to import time and
penalizes everything older**. Either do not backfill episodes, or keep the
penalty off (`CPERSONA_EPISODE_PENALTY_ENABLED=false`) while you do.
→ [Contract §3](behavior-contracts.md#3-episode-boundary-penalty)

### Does `lock_memory` make a memory rank higher?

No. Lock protects against deletion and editing. Ranking is unaffected, and a
locked memory can still lose a recall. "Must never be lost" → lock. "Must
always be in context" → deterministic injection.

The profile (`update_profile`) is not a channel that always surfaces. It
reliably surfaces near the top only with confidence scoring on under
`CPERSONA_CONFIDENCE_ORDERING=legacy`. Under the default ordering it carries no
score, sorts last and is cut by `limit` on a full corpus, and a pool of fewer
than 50 rows returns no profile row at all.
→ [Contract §7](behavior-contracts.md#7-profile-rows-carry-no-score) /
[§9](behavior-contracts.md#9-lock_memory-protects-it-does-not-boost)

### Do I need to configure the operating context?

Not for single-client, single-agent setups. Leaving it unconfigured is the
correct state, not a gap. `operating-context.toml` exists for operators who
run *several* MCP clients against one server and want to distribute shared
operating instructions and a project-id registry to all of them.
→ [OPERATING_CONTEXT_DESIGN](OPERATING_CONTEXT_DESIGN.md)

### How do I back up the database safely?

Not with a plain `cp` while the server runs, because of WAL. Use
`sqlite3 ... ".backup ..."` or `VACUUM INTO`, or stop the server and copy the
`.db` with its `-wal` and `-shm` siblings. Complement that with a monthly
`export_memories` JSONL. Keep the live database out of cloud-sync folders.
→ [Backup & restore](operations.md#backup-and-restore)

### How do I notice that the embedding server has stopped? { #how-do-i-notice-the-embedding-server-died }

You do not have to catch it yourself. Degraded recalls carry an `advisory`
field (instruct your agent to surface it), a `store` that writes a row reports
`embedded: true|false`, and `check_health(fix=true)` repairs rows written
during the outage.

Do not poll `embedded` alone. A `skipped` or `rejected` store omits the key, so
re-storing content the corpus already has tells you nothing about the encoder.
A green `check_health` on its own does not prove that the endpoint is up.
→ [Detecting a dead embedding server](operations.md#detecting-a-dead-embedding-server)

### Which SQLite does CPersona need?

SQLite 3.34 or later, as linked by the Python that runs the server: the
full-text index uses the FTS5 trigram tokenizer, which first shipped in 3.34.
Check with `python3 -c "import sqlite3; print(sqlite3.sqlite_version)"`. On an
older SQLite the first start stops with `no such tokenizer: trigram`. Run the
server on a Python built with a newer SQLite, or set
`CPERSONA_FTS_ENABLED=false` to skip that index; keyword search over memories
then falls back to a `LIKE` scan, and episodes get no keyword search.
→ [Getting Started: prerequisites](getting-started.md#prerequisites)

### Does working without a language model make CPersona weaker?

Not on the shared benchmark it has been measured on. On OmniMemEval's
LongMemEval-S pipeline, CPersona 2.6.11 in `pro` mode answered 89.60% of 500
questions; systems that build their memory with a language model are in the
same table, and the system at the top of it (91.20%) also made no
language-model calls in its runs. What CPersona leaves out is work only a model
can do on the stored text, such as rewriting memories or merging them into
facts; the calling agent does that. The numbers' limits, starting with the
fact that the modes were developed on LongMemEval-S, are listed with them.
→ [Checking the claims](claims.md)

### Will CPersona ever merge or summarize memories with an LLM?

No. *The server never calls a generative model* is a core, unchanging
invariant. Embedding calls are the only model traffic, so memory itself adds no
API cost and stays deterministic.

Retrieval-side features planned for future lines stay within deterministic SQL
and pure-function processing, return reference-traceable results rather than
generated text, and never modify or replace the underlying memories. Semantic
summarization remains the calling agent's job, and `archive_episode` is where
its results land.

### Do I have to sponsor anything to use CPersona?

No. It is MIT-licensed, and nothing is withheld from anyone who does not
sponsor: no paid tier, no sponsor-only build, and no effect on how issues are
triaged. [Sponsorship](sponsorship.md) says what it does and does not buy, and
lists the ways to help that cost nothing.