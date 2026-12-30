# Architecture

> **Applies to: CPersona {{ version_line }}.** This page explains how the pieces fit
> together and why. Where a mechanism has a guarantee the caller can rely on,
> that guarantee lives in [Behavior Contracts](behavior-contracts.md) and is
> linked from here rather than repeated.

## The pieces

```mermaid
flowchart TB
    host["MCP host<br>Claude Desktop / Claude Code"]
    subgraph cp["cpersona (server.py)"]
        tools["MCP tools<br>store · recall · archive_episode · …"]
        db[("SQLite database<br>memories — content + embedding<br>episodes — summaries<br>profiles — attributes<br>memories_fts / episodes_fts — FTS5<br>pending_memory_tasks — queue")]
        tools --> db
    end
    embed["Embedding server<br>bge-m3 ONNX, 1024d"]
    host -- "MCP (JSON-RPC)" --> tools
    tools -. "HTTP — optional, and the only network boundary" .-> embed
```

Two things follow from this shape:

- **The embedding server is the only external dependency.** It is optional,
  and it is reached over HTTP, which makes it the only part that can fail at a
  network boundary. That is why degradation has [its own detection
  surface](operations.md#detecting-a-dead-embedding-server), rather than
  showing up as answers that degraded without an error.
- **Almost everything else is one file.** There is no daemon to supervise and
  no service to provision: the corpus is a `.db` you can copy. Three small
  files live *outside* it, and they are the ones people forget when moving
  hosts — the calibration sidecar
  `<CPERSONA_DB_PATH>.calibration.json` (per-agent thresholds and gate state),
  the operator's `~/.cpersona/operating-context.toml`, and the ACL file if you
  use one. Restoring the `.db` alone restores every memory and silently loses
  the tuning. See [backup and restore](operations.md#backup-and-restore).

## Storage

One SQLite database in WAL mode (`CPERSONA_DB_PATH`), currently
**schema v21**, migrated forward automatically on startup. It holds four data tables —
`memories`, `episodes`, `profiles`, `pending_memory_tasks` — plus a
`schema_version` bookkeeping table and two FTS5 virtual tables that triggers
keep in step. A fifth table, `record_nodes`, holds only offsets into the text of
long memories and episodes ([overflow tree](OVERFLOW_TREE_DESIGN.md)); triggers
delete a record's nodes when the record is deleted or its text changes. Four
more — `entities`, `entity_aliases`, `entity_mentions`, `relations` — hold the
declared graph of [associative memory](ASSOCIATIVE_MEMORY_DESIGN.md); triggers
remove every alias, mention and relation that depended on a deleted entity or
record, so nothing in the graph ever points at a row that is gone. Two more —
`folders` and `folder_members` — hold the folders an agent declares under a
project and the one folder each filed record sits in (`CPERSONA_DECLARED_FOLDERS`,
off by default); no search reads them, and triggers drop a record's membership
with the record. One more,
`record_blocks`, divides those same records into clause-sized spans and holds a
sign-quantised vector for each ([block reach](BLOCK_REACH_DESIGN.md)); it is
on by default from 2.6.0, and its triggers both drop a record's blocks when its text changes and
move their copy of the isolation axes when the record is retagged. Beside it,
`record_block_vectors` keeps one byte per dimension for each block, read by
primary key to re-rank what the block arm's Hamming pass ranks highest; a
trigger on `record_blocks` deletes a block's vector with the block. Two small
tables, `block_log_clock` and `record_block_changes`, are a log of which records'
blocks changed, kept by triggers only while the block index file
(`CPERSONA_BLOCK_INDEX`, on by default) is in use: a recall reads those records
from SQLite and every other record's blocks from the file
([contract §3](BLOCK_CANDIDATES_CONTRACT.md#3-decisions)). Two more,
`vector_log_clock` and `record_vector_changes`, are the same kind of log for the
vector index files: triggers on `memories` and `episodes` name each row whose
vector, axes or time changed, or which was deleted, while one of those files
exists, and a query reads those rows from SQLite
([contiguous index §5](CONTIGUOUS_INDEX_DESIGN.md#5-freshness-the-watermark)).

The FTS5 indexes use the **trigram** tokenizer. That is what makes CPersona
work on Japanese and other space-less scripts at all. A word-boundary
tokenizer indexes a Japanese sentence as one enormous token; trigrams match
substrings wherever words begin. It is also why the keyword channel is useful for identifiers and error strings, which vector search routinely misses.

WAL keeps a live `-wal` sidecar, so **a plain `cp` of a running database can
straddle a checkpoint and produce a corrupt copy**. The
[backup runbook](operations.md#backup-and-restore) gives the safe forms.

## Retrieval

**Three retrievers** feed the fusion step: vector search, FTS5 over memories,
and FTS5 over episodes.

| Retriever | Method | What it is good at |
|---|---|---|
| Vector | Cosine similarity over stored embeddings | Meaning — paraphrases, synonyms, "the thing about X" |
| FTS5 (memories) | SQLite full-text search, trigram tokenizer | Exact terms: names, identifiers, error strings, CJK substrings |
| FTS5 (episodes) | The same, over episode summaries and keywords | Finding the session in which something was discussed |

A **keyword (`LIKE`) pass is not a fourth retriever.** It sits inside the
memories channel as a fallback, and runs only when FTS is disabled or its
`MATCH` returns nothing. It never merges alongside the FTS memories retriever
— it stands in for it.

**Without an embedding client** nothing ranks by meaning, so after 2.7.0b2 the two FTS5
retrievers also look up the words of a query that are too short for the trigram index:
up to eight, such as `予約`, `妹`, `A社` or `1月8日`, each as it is written. `通院 予約` finds a
memory that says `予約`. A query with such a word reads every row in scope
once more. A question is still
matched by the words it shares with a memory, so several words for the same thing,
separated by spaces, find more than one sentence does.

The keyword work one query can ask for is bounded, because the query is the
caller's and every recall's lexical arms share one connection. The full-text
expression is built from the first 1,024 characters of the query and ORs at
most 256 of its phrases (a question of 258 CJK characters, or 256 distinct
words); later phrases are not matched. The `LIKE` fallback matches a term of
at most 256 characters; a longer query is not matched by it.

The **block arm is not a fourth retriever either**, for the opposite reason: it
feeds nothing. Where `CPERSONA_BLOCK_RETRIEVAL_ENABLED` is on, it ranks a
record's clause-sized blocks against the query and hands what it reaches to a
reservation applied after the quality gate — a fixed, small number of result
places held for records whose own whole-text vector cannot bring them back
([block reach](BLOCK_REACH_DESIGN.md)). Nothing it finds is fused with the three
above, no score it produces reaches the gate, and the places it fills are extra
to the ones the gate filled. Where the setting is off (it is on by default from
2.6.0) it does not run.

The pipeline in `rrf` mode:

```mermaid
flowchart LR
    q(["Query"])
    v["Vector search<br>cosine similarity"]
    fm["FTS5 over memories<br>keyword LIKE fallback"]
    fe["FTS5 over episodes"]
    fuse["Fusion<br>rrf · rsf · cascade"]
    gate["Quality gate<br>calibrated threshold"]
    lim["limit"]
    rev["reverse<br>the last element is the best match"]
    q --> v
    q --> fm
    q --> fe
    v --> fuse
    fm --> fuse
    fe --> fuse
    fuse --> gate
    gate --> lim
    lim --> rev
```

Four stages deserve individual attention, because each one has a consequence
the caller can see:

1. **Fusion** (`CPERSONA_RECALL_MODE`). `rrf` merges by rank alone. It is
   robust and scale-free, and it discards score magnitude. `rsf` normalizes
   each channel's raw score per query and sums them, so bm25 magnitude
   survives the merge. That magnitude is the discriminating signal on
   [Japanese corpora](operations.md#japanese-and-cjk-corpora), which is why
   `rsf` is recommended there. `cascade` fills channels one after another and
   is legacy.
2. **The quality gate** decides what is good enough to return at all. Its
   threshold is derived from the corpus by `calibrate_threshold`, and
   `set_recall_precision` is the setting you change. When every candidate
   falls below it, the response comes back **empty**. The exception is
   confidence scoring: there the below-gate lexical matches are returned,
   marked with
   [`gate_fallback`](behavior-contracts.md#8-gate_fallback-responses-are-low-confidence).
   That marker is unreachable unless confidence is on under
   `CPERSONA_CONFIDENCE_ORDERING=legacy`, so it does not appear otherwise.
3. **Confidence scoring** (`CPERSONA_CONFIDENCE_ENABLED`, off by default)
   returns a `confidence` value beside each row. From 2.6.0a7 it neither
   orders the result nor keys the gate; the age weight of the
   [prior](PRIOR_FUNCTION_DESIGN.md) is where time enters the order, and it
   reorders only what the gate admitted. `CPERSONA_CONFIDENCE_ORDERING=legacy`
   restores the old re-sort by confidence and the confidence gate
   ([contract §2](behavior-contracts.md#2-confidence-scoring-overrides-the-fusion-mode)).
   Confidence blends cosine similarity, dynamic time decay, resolved status
   and recall count. It is therefore **not** match strength, and an exact
   match can legitimately rank below a paraphrase on that scale.
4. **The final reverse.** Results are cut to `limit` and then reversed, so the
   response runs worst to best and **the last element is the strongest match**
   ([contract §1](behavior-contracts.md#1-recall-return-order-last-is-best)).
   This is deliberate: LLMs attend most strongly to the end of their context,
   so the best memory is placed nearest the injection point.

`reconstruct` runs the same search and returns items that quote records,
rather than rows: [Answering from memory](reconstruct.md) describes it.

Two bounds sit on either side of fusion. `CPERSONA_MAX_MEMORIES` is the
vector retriever's
[scan window](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories),
not a storage cap, and it bounds the candidates fusion receives. The
[episode boundary penalty](behavior-contracts.md#3-episode-boundary-penalty),
when enabled (it is off by default from 2.6.0a7), works on the other side: it
multiplies the *already fused* score of memories older than the most recent
`archive_episode`, before the gate runs.

## Reaching past the scan window

Vector search ranks only the newest `CPERSONA_MAX_MEMORIES` records. Older
records stay in the store and stay reachable by keyword, and four mechanisms
reach them by meaning or by time. All but the time cue stay off until you turn
them on or build the index they need.

| Mechanism | What it does | How it is turned on |
| --- | --- | --- |
| Reach | Ranks the records between the window and `CPERSONA_VECTOR_REACH` as a second list, whose vote in the fusion is cut to `CPERSONA_VECTOR_FAR_LIMIT` rows | `CPERSONA_VECTOR_REACH` above the window |
| Coarse index | Keeps a one-bit code per record past the window, searched first, and re-ranks its best 256 candidates exactly | built by `python -m cpersona.vector_index build`; nothing builds it automatically |
| Far seats | Holds two places in the result for the best records the coarse index finds past both the window and the reach | `CPERSONA_FAR_SEATS_ENABLED=true`, and a coarse index |
| Time cue | `time_cue` on `recall` or `reconstruct` also searches the period it names. Rows from that period move up by at most 3, 2 or 1 places (for `sure`, `likely` or `vague`), and as many places are held for records the period holds and the answer does not. Past the window it searches through the coarse index when there is one | used whenever a request says when |

A time cue never removes or re-scores a row. It is widened once when its period
holds nothing, and ignored when the period starts within the last 24 hours,
since such a period points only at today. A recall in a scope with at least
1,000 records with a vector past the window and no coarse index says so once per
session, with the command that builds one.

Design records: [reach in the scan window](SCAN_WINDOW_REACH_DESIGN.md),
[reach, recency and the far vote](REACH_AND_RECENCY_PLAN.md),
[binary coarse search](BINARY_COARSE_SEARCH_DESIGN.md),
[the recall process](RECALL_PROCESS_DESIGN.md) (the time cue) and the
[contiguous embedding index](CONTIGUOUS_INDEX_DESIGN.md).

## The three memory types

- **Declarative** (`store` / `recall`) — individual facts, decisions, rules.
  The everyday unit.
- **Episodic** (`archive_episode`) — session summaries. They are searched
  alongside declarative memories. Archiving one also moves the episode
  boundary; with the boundary penalty enabled (it is off by default), that
  boundary ages everything written before it, so an old corpus does not outrank today's answers.
- **Profile** (`update_profile`) — accumulated attributes about the user or
  project. It is appended to recall responses **when the scope holds at least
  50 rows** (memories and episodes together, the pool the gate governs; below
  that the gate drops it). It is never preview-trimmed, and it
  [carries no score](behavior-contracts.md#7-profile-rows-carry-no-score), so
  in the default configuration it sorts last and can be cut by `limit` (in a
  listing for an empty query it keeps the last place instead).

## Declared associations

An agent can declare what its memories are about: entities, each with aliases,
and relations between them (`subject`, `predicate`, `object`), through
`declare_associations` or the `associations` argument of `store`. The server
stores declarations and never infers one. A name is only normalised (NFKC,
case-folded, runs of whitespace collapsed), so `CPersona` and `cpersona` are one
entity and nothing else is merged. Declarations follow the same isolation axes
as memories.

`recall` never reads them. `reconstruct` does, in three ways: an entity's
aliases widen the keyword search, records that share a declared relation are
bundled into one item, and under `mode: "full"` a walk along entity-to-entity
relations adds evidence inside items, up to `max_hops` (at most 5). The walk
adds evidence and never adds or reorders an item. `traverse` returns the
relations around one entity: one hop and 20 rows by default, at most 5 hops and
100 rows. No walk visits more than 256 entities or 1,024 relations.

Design record: [associative memory](ASSOCIATIVE_MEMORY_DESIGN.md). Contract:
[§11](behavior-contracts.md#11-declared-associations-are-read-by-reconstruct-and-traverse-only).

## Isolation axes

Rows are separated on three axes. The axes compose rather than nest, and
their read semantics are deliberately **not** uniform, because they answer
different questions:

| Axis | Omitted (`None`) | Empty (`''`) | A value `X` |
|---|---|---|---|
| `agent_id` | no filter — a deliberate cross-agent scan | exact match on `''` | exact match on `X`; agents never share rows |
| `project_id` | no filter | the global pool only | `X` **plus** the global pool |
| `channel` | no filter | no filter | `X` plus channel-less rows |

The asymmetry is the point.

`agent_id` is hard isolation with no union: agents never share rows. Binding
it to `''` narrows rather than widens, so internal code that assembles a
predicate without deciding the axis addresses the empty-agent bucket, never
another agent's rows. That bucket is a real address, not a value no write
produces — `store` accepts an empty `agent_id`, because *required* in a tool
schema means present, not non-empty.

**Omitting the axis is the opposite case, and it is deliberate: a cross-agent
scan.** The listing tools take it that way. A `list_memories` call with no
`agent_id` returns rows belonging to every agent in the database.

`project_id` unions with the global pool, so shared context reaches every
project without being copied into each. `channel` treats "unset" as
"everything", so adding a channel to a bridge never hides the memories written
before it existed.

## Zero LLM dependency

CPersona never calls a generative model. It does not summarize, extract,
rewrite, or judge. The calling agent does all of that and hands CPersona the
result: `archive_episode` takes the summary you computed, and `update_profile`
takes the profile you computed.

This is a deliberate trade. You write slightly more agent-side logic, and in
exchange memory adds **no API cost, no hidden latency, and no
nondeterminism**. It also means a CPersona answer can be reproduced: the same
corpus and query return the same rows, which is what makes the
[benchmarks](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/README.md)
measurable at all.

## Background task queue

`pending_memory_tasks` is a work queue persisted in the database, with a
worker that drains it at startup and retries failed tasks on a fixed delay
(`CPERSONA_TASK_RETRY_DELAY`). Because it lives in the database rather than in
memory, a crash or a restart resumes the work instead of losing it.

**Four kinds of work are enqueued onto it.** When `store`,
`archive_episode` or `update_memory` writes a text that runs past the embedding
window, the response carries `nodes: {"status": "queued"}` and a `build_nodes`
task divides the record and embeds each span
([overflow tree](OVERFLOW_TREE_DESIGN.md)). The write itself does not wait for
it. With the queue disabled (`CPERSONA_TASK_QUEUE_ENABLED=false`), or with an
embedding server that cannot report tokens, nothing is queued and a long record
is quoted from its start.

The second is `build_blocks`, which runs only where
`CPERSONA_BLOCK_BUILD_ENABLED` is on ([block reach](BLOCK_REACH_DESIGN.md)). It
is queued for every record rather than only the long ones, because a short
record still divides into clauses, and the task declines by itself when the
division yields a single block. Where the setting is off (it is on by default
from 2.6.0) nothing is queued and no embedding call is made.

The same setting puts one more task on the queue at startup: `backfill_blocks`
sweeps the records that were already stored when construction was turned on. One
sweep exists at a time. It stops at a bound on records, characters, embedding
calls or elapsed time and queues its own continuation, so a corpus is built over
a series of bounded runs and a restart resumes near where the last one stopped
rather than starting again.

The third is `block_index_build`, unless `CPERSONA_BLOCK_INDEX` is off: it
writes the block index file the block arm reads instead of SQLite
([contract §3](BLOCK_CANDIDATES_CONTRACT.md#3-decisions)). It is queued at startup
and after a block build or sweep, when the file is absent, unusable or too far
behind the change log, and one exists at a time. A recall never queues it: until
the file is built again, recalls read SQLite and get the same answer.

The fourth is `backfill_vectors`, whenever an embedding backend is configured: it
writes the vector of each memory and episode that was stored without one, because
the backend was not answering at the moment of the write, or because an import or
a merge brought the row in without it. It is queued at startup, after such a write,
after an import or a merge, and after a `check_health` repair, and only when some
row has no vector; one exists at a time. Like the block sweep it is bounded per run
and queues its own continuation. It fills only rows that have no vector, and a row
whose text changes while its vector is being computed is left for a later round.
Each request carries a few texts and waits until no recall is waiting on the
backend, so a recall does not queue behind it. After a failed request it asks the
backend for a fixed test text before it sends another record. Without an answer the
backend is away: the sweep stops without failing, and asks again after a back-off
(30 seconds, growing to 5 minutes) or as soon as a recall reaches the backend; a
store that gets its vector does not end the wait. With an answer the failure was
about the records it had sent. In both cases each of those records is sent alone
from then on, and passed over after three failed requests of its own. So a record
that the backend refuses, or that is too large for the machine, holds back no other.
The records passed over are left until a new sweep is queued, so that an embedding
server that stops when idle can stop. Where memories keep no local vector
(`CPERSONA_VECTOR_SEARCH_MODE=remote` with `CPERSONA_STORE_BLOB=false`) it fills
episodes only.

The queue first existed for server-side episode summarisation, which was
removed before v2.4.10; `archive_episode` still requires a pre-computed summary
and writes the row directly, and profile updates are synchronous. Rows left
behind by an older version are still completed correctly.

`get_queue_status` reports depth and retries. Depth rises briefly after a long
write and returns to zero once its nodes are built; a depth that stays up means
the builds are failing and retrying, usually because the embedding server is
unreachable. Where block construction is on, one sweep task sits on the queue
until the corpus is covered, so a depth of one there is the backfill working
rather than a symptom.

## Transports

The default is **stdio**: the MCP client launches `cpersona`. From 2.7 that
process relays the client's messages to the store's
[local service](local-service.md), the one server process for the store on the
same machine, which every client of the store shares.
`CPERSONA_TRANSPORT=streamable-http` serves clients on other machines over HTTP
instead, and at that point the server requires an authentication setting. Set
`CPERSONA_AUTH_TOKEN`, configure an ACL file, or say explicitly with
`CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true` that you want none. v2.5.3 made that
refusal **unconditional**; earlier versions inferred it from the bind address,
which is not a reachability boundary. The requirements and per-client ACLs are
covered in [Using CPersona over HTTP](http.md).

Under stdio the only **listening port** is the local service's. It listens on
`127.0.0.1` and `::1` only and refuses a request whose `Host` header does not
name it, so a web page cannot reach it. Every request but the service's own
proof and the dashboard's page carries its token, which only the owner can
read ([what the service accepts](LOCAL_SERVICE_DESIGN.md#what-the-service-accepts)).
The dashboard's page is the read-only dashboard, served on that same port
behind a sign-in of its own, and the `open_dashboard` tool returns a one-time
link to it, so the tool opens no port.
`CPERSONA_DASHBOARD=false` removes the tool. The server is not entirely offline, though. By
default it makes one *outbound* connection per process start, to `pypi.org`,
asking for this project's public package index and reading the answer. That is
how it can tell you a newer release exists, or that the release you are
running has been withdrawn.

It sends nothing about this deployment: no identifier, no corpus, no
configuration. The request is the same one any `pip install` makes, and the
User-Agent is httpx's default. What it keeps is a small JSON file beside the
database (`update-check.json`) holding the verdict and when it was fetched, so
a restart within the next 24 hours makes no request at all.

Set `CPERSONA_UPDATE_CHECK=false` to switch the whole thing off: no fetch, no
file, no notice. Nothing is ever installed without an explicit
[`check_update(apply=true)`](tools.md#server-version), and that call installs
only on a server started with `CPERSONA_UPDATE_CHECK=apply`. An install that
another program manages makes no such request unless the setting is set
([how it is marked](configuration.md#core-settings)).