# Behavior Contracts

> **Applies to: CPersona {{ version_line }}.** Statements here are verified against the
> source of the current release line. The behaviours on this page are
> **contracts**: callers may rely on them, and any change goes through the
> pre-release ladder and the release notes (see
> [RELEASE_LIFECYCLE_STANDARD](RELEASE_LIFECYCLE_STANDARD.md)). Nothing here
> changes silently.

This page collects the behaviours that are easy to guess wrong from the tool
names alone. Several of them were found by production operators measuring
CPersona from the outside. Where a behaviour looks surprising, the reason for
it is stated next to it.

---

## 1. Recall return order: **last is best**

`recall` sorts candidates best-to-worst internally, cuts to `limit`, then
**reverses** the slice. The response is ordered by ascending score — **the
final element is the strongest match**.

A recall with an empty query is a listing rather than a ranking: its memories
run from the oldest of them to the newest, and the profile row, when it passes
the gate ([section 7](#7-profile-rows-carry-no-score)), comes after them.

This is deliberate. LLMs attend most strongly to the end of their context
("lost in the middle"), so the strongest memory is placed on the near side of
the injection point.

Consequences:

- **Evaluation**: if you measure hit@k against a recall response, index from
  the **tail**. Measuring from the head inverts the result.
- **`recall_with_context` has a different contract.** It merges recalled
  memories with the conversation history you pass in, and returns a
  **chronological** merge rather than a score ordering.

  Chronological means the **instant** each timestamp names, not the text it is
  written in. A stamp in any UTC offset lands where it belongs against every
  other stamp, whichever side of the merge wrote it. A naive stamp is read as
  UTC and treated the same way.

  A message whose timestamp is missing or unparseable names no instant. Those
  are placed **ahead of every dated message**, in the order they were merged
  in, so that the end of the list is reserved for what is genuinely most
  recent.

## 2. Confidence is returned beside each row; it does not rank { #2-confidence-scoring-overrides-the-fusion-mode }

`CPERSONA_CONFIDENCE_ENABLED` (default `false`) adds a `confidence` value to
every returned row. From 2.6.0a7 that is all it does. Under the default
`CPERSONA_CONFIDENCE_ORDERING=fusion`, the value neither orders the result nor
keys the quality gate: a recall with confidence on returns the same rows in the
same order as with it off, plus the `confidence` field. The reasons are in
[one prior function](PRIOR_FUNCTION_DESIGN.md#5-confidence).

`CPERSONA_CONFIDENCE_ORDERING=legacy` restores the behaviour of earlier
releases. With confidence on under `legacy`:

- the result set is **re-sorted by the confidence score**, and
- the quality gate keys on confidence instead of the fused score.

The fusion mode then still selects *which candidates enter* the result set,
but no longer decides the order you get back. Measured on a 1,545-document
corpus with 394 queries: with confidence on under that behaviour, `rsf` and
`rrf` returned identical rows in identical order for all 394 queries; with it
off, they agreed on fewer than 10%.

Upgrading a deployment that had confidence on changes which score the gate
compares, so the stored gate is recalibrated at startup (the scoring version
changed).

The gate signal follows a priority chain: **rsf > cosine > rrf**, with
**confidence** first only under `legacy`. A scored row's
`match_reason.signal` reports which branch actually keyed for it. When the age
weight of the prior is set, `match_reason.prior` reports the weight that
ordered the row.

Rows that were never scored omit the key entirely. Those are the FTS and
keyword rows a `cascade` recall fills with, and the injected profile row.

Under `legacy` with confidence on, the profile row is scored like any other and
carries `match_reason` too. Treat `match_reason` as present-or-absent, not as a
field on every row.

Note that confidence is **not match strength**. It blends cosine similarity,
time decay, resolved status, and recall count into a separate quantity. An
exact-match row can legitimately score below a paraphrase row on this scale.

## 3. Episode boundary penalty

**Off by default from 2.6.0a7.** Opt in with
`CPERSONA_EPISODE_PENALTY_ENABLED=true`. An agent that archives an episode at
the end of every session puts nearly its whole history behind the boundary, so
with the penalty on, every earlier memory is halved and unrelated rows can
outrank the one that holds the answer. The rest of this section describes the
behaviour when it is enabled.

When episodes exist, memories older than the **latest episode boundary** are
multiplied by a decay factor:

```
factor = max(exp(-RATE × hours_before_boundary), FLOOR)
```

| Knob | Env var | Default |
|------|---------|---------|
| Enabled | `CPERSONA_EPISODE_PENALTY_ENABLED` | `false` |
| Rate | `CPERSONA_EPISODE_DECAY_RATE` | `0.01` |
| Floor | `CPERSONA_EPISODE_DECAY_FLOOR` | `0.5` |

- The **boundary is the latest episode's `created_at`**, scoped to the same
  isolation axes (agent / project / channel) as the query. An unrelated
  bucket's episode does not move your boundary.
- Memories at or after the boundary (the current session) are untouched
  (factor 1.0).
- With the defaults, the factor reaches the floor after **~69 hours**
  (`ln 2 / 0.01`), so everything older than ~3 days is uniformly halved. The
  mechanism is a *soft preference for the current session*, not a fine-grained
  recency ranking: ordering decisions *within* the last few days are below its
  resolution. Set `RATE=0.002` to stretch the ramp to ~2 weeks.

**Bulk-import hazard (penalty enabled).** The boundary is simply the newest
episode row. If you backfill historical conversations with `archive_episode`,
the *import time* becomes the boundary, and every pre-existing memory falls into
the penalized region. Either do not backfill episodes, or keep the penalty off
(`CPERSONA_EPISODE_PENALTY_ENABLED=false`, the default) for the import.

## 4. The vector scan window (`CPERSONA_MAX_MEMORIES`)

`CPERSONA_MAX_MEMORIES` (default `10000`) is **not a storage cap**. It is the
**vector retriever's scan window**: vector search considers the most recent N
rows, and memories and episodes are each scanned under the window. Rows older
than the window are invisible to vector search. They remain reachable through
the FTS and keyword channels, which are not window-limited.

**The window is also a recency prior.** By keeping only the newest rows, it
hands every recent memory a candidate field of N instead of the whole corpus.
That buys accuracy rather than costing it.

Measured on 237,654 stored documents, widening the window from 10,000 to
200,000 gained 4.93 NDCG@10 where the answer lay below the window, and lost
20.19 where it lay inside it, with no result truncated.

The loss is rank displacement. The vector retriever hands the fusion its top
`limit` rows. A recent answer that ranked third among 10,000 candidates and
thirtieth among 200,000 is not lower on that list — it is *off* it, and its
vote is gone. **So raising this number is not a pure relaxation.** It extends
the reach by removing the prior.

`CPERSONA_VECTOR_REACH` (default `0`) separates the two. It must be set
**above** `CPERSONA_MAX_MEMORIES` to do anything; at or below it, nothing
changes and no extra work runs.

Above it, the rows between the window and the reach are ranked as a **second
list** — same threshold, same cut, same tie-break — and handed to the fusion
as one more ranked list. The window keeps its width, so every row that places
today keeps the vote it has today, and older rows can only be added.

Two limits apply to where it works. It is **fusion only**
(`CPERSONA_RECALL_MODE=rrf` or `rsf`; `cascade` concatenates stages rather
than fusing lists, so it ignores the setting), and it is **local vector search
only** (with `CPERSONA_VECTOR_SEARCH_MODE=remote` the service ranks under its
own window).

Under `rsf` the far list is fused as a fourth channel. That lowers every fused
score against the cosine-scale `min_score`, because the sum is divided by the
number of active channels. The setting's measurement is registered for `rrf`,
and no claim is made about `rsf`.

`CPERSONA_VECTOR_FAR_LIMIT` (default `0`) bounds how many rows of that second
list are handed to the fusion. At the default, the bound is the response
`limit`, which is the list the reach produces on its own. Above `0`, it is the
smaller of that and the number you gave, taken from the head of the same list.
It therefore decides how many far rows may vote, and nothing about how any row
is scored.

**Raising the window extends the reach and removes the prior in the same
motion.** Measured, it cost 20 NDCG@10 points on recent answers to gain 5 on
old ones (`REACH_AND_RECENCY_PLAN.md`). It is a knob with a price, not the
supported answer for a larger corpus, and the default will not move until the
far vote is priced.

The cost in I/O: a 768-dimension float32 embedding is ~3 KB per row, so a
10,000-row window reads up to ~60 MB per recall in the worst case (memories
plus episodes). Turning the reach on costs the same way, per row — a recall
reads `CPERSONA_VECTOR_REACH` minus `CPERSONA_MAX_MEMORIES` more embedding
rows than it does today.

With the contiguous vector index built, that read is the index's fast path.
Without one, it is the chunked table scan, whose latency at a reach of 200,000
on a 237,654-row corpus was roughly double the default's, with the keyword
channel as the floor in both cases. The embeddings a recall holds in memory do
not grow with either number beyond one chunk and the index file it maps; what
grows is an id and a score per row. (Before 2.6.0b2, an index window that had to
be copied, because a row had been written since the build or the selection had
a gap, was held whole.)

No archival or thinning routine is required. The long-term model is *no
physical deletion — old rows sink via windows and decay*.

## 5. Dedup semantics: skip, not upsert

`store` deduplicates two ways, and the two are scoped differently:

- **`msg_id` dedup.** A `store` carrying a `msg_id` that already exists is
  **skipped** (`result: "skipped"`, echoing the existing row's id). This probe
  spans agent and project but **not `channel`**: the same `msg_id` written to
  a second channel is skipped against the first channel's row.
- **Content dedup.** An identical content string is likewise skipped, scoped
  to agent, project and channel. A unique index backs it, but only within an
  exact bucket (`agent_id, project_id, channel, content`), while the probe
  that runs first also sees the global pool. Two writers racing into
  *different* project buckets can therefore both land.
  The skip applies only to a copy stored under the **same `source.id`**. A copy
  under a different source id belongs to another principal, and answering with
  it would leave the caller's text unreachable from its own `source_id`-scoped
  recall. Where that copy sits in the same exact bucket, the store is
  **rejected** (`ok: false`, no id), because the unique index keeps one copy per
  bucket. Where it is only visible through the global pool, the caller's copy is
  written.

The critical consequence: **there is no upsert.** Re-storing *changed*
content under the *same* `msg_id` does **not** update the stored row — it is
skipped. To change a stored memory, use `update_memory` (which re-embeds
automatically), or `delete_memory` followed by `store`.

That cuts the other way, and gives you a guarantee to lean on: re-submitting
**unchanged** content is harmless by construction, which makes naive full
re-submission of a corpus safe. The
[corpus indexing patterns](operations.md#corpus-indexing-and-sync-patterns)
show how to run a document index on top of these semantics.

A `store` that reaches the handler carries `result`: `stored` (row written),
`skipped` (dedup hit or persistence paused — nothing wrong), or `rejected`
(refused, with `reason`).

One layer sits above that. With an ACL configured, a call the client is not
permitted to make returns
`{ok: false, error: "permission_denied", tool, client_id}`. A denied `store` or
`declare_associations` also carries `result: "rejected"`, and a denied `store`
sent with `lock: true` carries `locked: false`, because those tools promise
`result` on every response and `store` promises `locked` under `lock: true`.
Branch on `ok is false` first, and tell a denial from a handler's refusal by
`error: "permission_denied"`, not by a missing `result`.

## 6. Autocut fires only on similarity-scale signals

Autocut (largest-score-gap truncation) assumes score gaps encode relevance
breaks. That is only true of similarity-scale signals:

- **Fires** under confidence ordering (`CPERSONA_CONFIDENCE_ORDERING=legacy`
  with confidence on), or on a homogeneous raw-cosine list where every row
  carries the signal.
- **Deliberately inert** under `rsf` and `rrf` ordering. Rank-fusion scores
  decay hyperbolically by construction, so their gaps encode retriever
  overlap, not relevance breaks. Fusion-ordered results rely on the fused
  quality gate for contamination control instead.

So in the default configuration (confidence off, `rrf` or `rsf`), tuning
`CPERSONA_AUTOCUT_MIN_RESULTS` **has no effect on recall size**. The knob that
does move the gate under fusion modes is `set_recall_precision`. See the
[tuning runbook](operations.md#tuning-recall).

## 7. Profile rows carry no score

The `update_profile` row is appended to recall responses as an injection row:
it does not participate in scoring. There is at most one. `profiles` is unique
on `(agent_id, user_id)` and every write path binds `user_id` to `''`, so a
second `update_profile` replaces the first rather than accumulating.

- The row is dropped **before any scoring branch** on a pool of fewer than 50
  rows, with confidence on or off. The pool is the summed memories + episodes
  count for the recall's isolation scope, so a small or narrowly scoped corpus
  gets no profile row however the rest of the recall is configured. Measured
  on a 30-row pool with a query no stored row answers — so `limit` cuts
  nothing — a confidence-on recall returned no messages at all, while the
  50-row control in the same run returned the profile.
- Above that threshold, with **confidence off** (the default), profile rows
  have no score, sort last, and are **cut by `limit`** when the scored results
  already fill it. Measured under `rsf` with `limit=10` on a full corpus:
  **0 profile rows survived**.
- Above that threshold, with **confidence on under
  `CPERSONA_CONFIDENCE_ORDERING=legacy`**, profile rows receive a high
  confidence score and reliably surface near the top. Under the default
  `fusion` ordering (2.6.0a7 onward), confidence on behaves like confidence off
  here: the profile row sorts last.
- In a recall with an empty query, a profile row above the threshold keeps the
  last place of the listing instead of being cut, so the listing holds
  `limit - 1` memories and the profile. Below the threshold it takes no place,
  and the listing holds `limit` memories.

Do not treat the profile as a guaranteed always-injected channel. For facts that *must always be present*, the
correct mechanism is deterministic injection — your `CLAUDE.md` or system
prompt — not probabilistic recall. See
[When not to use recall](operations.md#when-not-to-rely-on-recall).

## 8. `gate_fallback` responses are low-confidence

A recall response carrying `gate_fallback: true` (absent otherwise) means
**every candidate fell below the quality gate**, and the below-gate lexical
matches were returned instead of an empty result. Treat these rows as
low-confidence. They are typical of identifier and hash lookups, where the
exact match is semantically distant from the query text.

**The rescue path exists only under confidence ordering.** The rows it returns
are marked by the same backfill that runs when `CPERSONA_CONFIDENCE_ENABLED`
is on and `CPERSONA_CONFIDENCE_ORDERING=legacy`. Under the default
configuration, and under confidence on with the default `fusion` ordering,
`gate_fallback` can therefore never appear: an all-below-gate recall simply
returns nothing.

## 9. `lock_memory` protects; it does not boost

`lock_memory` makes `delete_memory` and `update_memory` refuse a row. It does
**not** affect ranking, so a locked memory can still lose a recall. If the
requirement is "must never be *lost*", lock it. If the requirement is "must
always be *in context*", use deterministic injection — and see §7 for the
profile caveat.

A lock freezes a row's content and blocks its deletion; it does not pin the
row's agent or channel. The operator tools that re-scope rows move locked rows
like any other and keep the lock on them: `migrate_channel_axis` re-channels
them (with `globalize_unrecoverable=true`, onto channel `''`, which every
channel-scoped recall matches), and `merge_memories` with `mode="move"` carries
them to the target agent. Leaving them behind would strand exactly the rows
that must not be lost on a channel or agent nothing reads any more.
`delete_agent_data` removes an agent outright, locked rows included.

## 10. Response shapes: how to tell success from failure

Since **v2.5.2** the rule is uniform: **branch on `ok is false`, and treat any
response carrying `error` as a failure whether or not `ok` is present.**

Three things changed in that release, each because the previous shape made a
failure readable as a success:

- **`store` reports its outcome in `result`** — `stored` / `skipped` /
  `rejected` — instead of an always-true `ok`. A rejected write used to look
  like a successful one (see [§5](#5-dedup-semantics-skip-not-upsert)).
- **`check_health` reports the single `status` verdict**, without the former
  `healthy` boolean.
- **Every tool-level failure a handler returns now carries `ok: false`.** Most
  used to return `error` alone, with no `ok` to branch on. The explanation
  still travels in `error`, except on `store`, which puts it in `reason`.

Two shapes stay outside that rule, and always did:

- **The outermost MCP dispatch** answers an unknown tool name, or an exception
  escaping a handler, with a bare `error` and no `ok`. That layer is vendored
  from a library shared with the other Cloto servers, so aligning it is an
  upstream change rather than a local edit.
- **A successful read** (`get_contents`, `list_memories`, `list_episodes`,
  `get_profile`) returns its payload with no `ok` either.

Both are covered by the rule above. That is why the rule is phrased as "treat
a response carrying `error` as a failure" rather than "check `ok`".

## 11. Declared associations are read by `reconstruct` and `traverse` only

What an agent declares — entities, aliases, relations — changes no `recall`
response, and with nothing declared it changes no `reconstruct` response
either: both are byte-identical to a store without the tables. Where
`reconstruct` does read it:

- **An alias adds a keyword vote.** When the query names a declared entity,
  its other names are added to the keyword search only; the embedding search
  still sees the query as written. A record the alias finds is fused and gated
  like any other keyword match, so a record found only through the alias comes
  back when that match clears the gate (under `rsf`, whose fused score is
  relative to the query's own candidates, a lone keyword match can), and in a
  `reconstruct` call it can take the keyword seat. Such a record names the declared entity,
  which is what the alias is for.
- **A relation between two records bundles them** into one item when both are
  candidates, and a role word as predicate labels the subject as that role. A
  shared entity never bundles.
- **A relation between entities adds evidence, never items.** Records that
  mention an entity reached from an item's candidates are added inside that
  item with `why: "relation:<predicate>"` and `hops`, fewest hops first. They do
  not become items, do not change which items are returned or their order, and
  do not appear twice in one response. The walk is followed only under
  `mode: "full"`: under `lite` and `pro` its evidence would take the mode's
  token cap from the items, and from 2.7 a call that names no mode is answered
  as `lite`. `traverse` reads the same relations on request.

Coverage is exactly what was declared: the server extracts nothing and infers
nothing, and a wrong declaration stays until it is retracted. See the
[associative memory design](ASSOCIATIVE_MEMORY_DESIGN.md), §9 for the rules the
implementation fixed.

## 12. Scores order one response; they do not say whether an answer exists

`match_reason.score` is the value the quality gate compared for that row, and
`match_reason.signal` names which one it is (§2). What kind of number it is
depends on the signal:

- **`rsf`** (the signal under `CPERSONA_RECALL_MODE=rsf`): each retrieval
  channel's scores are min-max normalised within the query, summed, and divided
  by the number of channels that returned anything. With two active channels, a
  row that one channel ranks first and the other does not find scores exactly
  0.5, however weak the match; a row both rank first scores 1.0. With one active
  channel its top row scores 1.0; with three, a row one channel ranks first
  scores 0.333. The number is relative to the query.
- **`cosine`** (under `rrf`, for a row that has one): the raw cosine
  similarity between the query and the row. This is absolute.
- **`rrf`** (under `rrf`, for a row with no cosine): a sum of reciprocal ranks,
  which depends on positions, not on how close the match is.

A relative score orders the rows of one response. It cannot be compared across
queries, and a threshold on it cannot tell a real answer from the best of
nothing: under `rsf`, queries about topics a store cannot hold return 0.5 just
as known hits do.

`match_reason.cosine`, where present, is that cosine whatever the signal —
the one absolute number on a row — unless the episode-boundary penalty is on
(§3; off by default since 2.6.0a7), which scales it and the `rsf` score by as
little as half for memories older than the latest episode. How well it separates
questions that have an answer from questions that do not has not been measured;
check its distribution on your own queries before putting a threshold on it.
`confidence` (§2) is a blend and not a match strength either.

What does say "nothing" — though in practice an empty recall mostly means that
no retriever returned anything:

- Under the default configuration, a recall whose every candidate falls below
  the quality gate returns no rows (§8).
- A `reconstruct` with no candidates carries `shortfall_reason`:
  `no_relevant_evidence`, or `below_quality_threshold` when only below-gate
  rows were found (§8).

Under `rsf`, the gate compares the relative fused score with an absolute
threshold, so a pool of weak candidates still passes, and an `rsf` recall is
rarely empty. This is an open defect (bug-247). One fix, a fixed-scale gate
score, was tried and withdrawn: under the calibration a server runs at startup,
on a pack of real agent memories it emptied 52 of 250 questions that had an
answer and 11 of 50 that had none, because rows found by several channels sum
above 1.0 and the calibrated threshold landed where a row found by one channel
rarely reaches
([results](https://github.com/Cloto-dev/CPersona/blob/master/benchmarks/measurements/results-rsf-gate-scale.md)).
Other fixes remain open.

A caller that must say "there is no such record" should corroborate it with an
exact search for a term the record would have to contain — a keyword search,
or a `grep` over the source files the memory was built from — not with the
score of the top row.
