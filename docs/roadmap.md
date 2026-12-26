# Roadmap

Where each release line is going, and why. Not where it is: progress lives in
the [release notes](https://github.com/Cloto-dev/cpersona/releases), the line's
tier and current version live in
[SUPPORT.md](https://github.com/Cloto-dev/cpersona/blob/master/SUPPORT.md), and
the rules a line follows live in the
[release lifecycle standard](RELEASE_LIFECYCLE_STANDARD.md).

This page is descriptive. It records what a line is *for*, what it is allowed
to break, and which problems its features answer. It is not a delivery
commitment, and an entry that says "undecided" is more useful than one filled
with a plan nobody has measured yet.

## Three axes, not one line

A single version list would flatten three things that move independently:

| Axis | What moves along it | Where to read it |
| --- | --- | --- |
| **Release lines** (2.4 → 2.5 → 2.6 → …) | What the server does and what it may break | this page |
| **Runtime and scale** | How large a corpus one install can hold and how fast it answers, from Python on SQLite towards a Go index service | [the scale ladder](#the-runtime-and-scale-ladder) below |
| **Support tiers** (Stable / Current / Experimental) | Which line to run and how long it receives fixes | [SUPPORT.md](https://github.com/Cloto-dev/cpersona/blob/master/SUPPORT.md) |

The runtime axis cuts across release lines. A scale stage ships in whichever
line is Current when it is ready, so "2.6" names a set of retrieval features
and says nothing about how far the ladder has been climbed.

## What never changes

These hold on every line. A feature that requires an exception to one of them is not scheduled; it is redesigned. The one deliberate exception is announced here
rather than made quietly: 3.0 replaces the storage layer, which narrows the
second and third items below from 3.0 on
([why, and the way across](#30-persistent-identity-and-what-remains-of-the-graph-plan)).

- **The server never calls a language model.** Summarising, extracting and
  judging are the agent's job. The server stores, indexes and retrieves
  deterministically. Memory therefore adds no generative API cost, and a
  result is reproducible from the corpus and the configuration.
- **A local store the user owns.** No external database, and no service the
  data depends on. Embedding is a separate process that can be absent.
  Through 2.x the store is one SQLite file. 3.0 replaces it with a store that
  is not chosen yet, and this item is what that store must still satisfy.
- **The database schema only moves forward within a major line.** Upgrades
  migrate in place. Additive changes (new columns, new tables) are the norm;
  restructuring an existing table has no precedent and would need a migration
  design that does not exist yet. Across a major version the storage may
  break, and only with a supported converter: 3.0 comes with one from 2.8.
- **Degradation is reported, never hidden.** A recall that lost its vector
  layer says so in the response, and a health check names what it could not
  verify.
- **Behaviour is pinned before it is changed.** A recorded golden of observed
  responses, and an equivalence gate, stand between any refactor and a change
  in what a caller gets back that nobody announced.

## Release lines

### 2.4 — the shape that shipped

Established the product as it is documented today: three retrieval layers
(vector, full-text, keyword) fused by rank, a scored and gated result list,
isolation by agent / project / channel, the health and maintenance tools, and
PyPI packaging. It is feature-frozen, and receives the Stable fix policy
only.

### 2.5 — stabilise the inside, keep the outside

**Purpose.** Rebuild the internals that a deep audit showed to be fragile
*before* touching retrieval quality: a single connection seam, one isolation
helper, a test harness that pins behaviour, and mutation proof that the tests detect faults. Everything on the 2.6 list touches the recall hot path, and this line is
the foundation it sits on.

**What it may break.** Internal architecture, freely — that is the point. The
tool contract, where it improves the contract's accuracy or consistency, and
only through the pre-release ladder. The database schema, not at all: a 2.4
database opens under 2.5 and back.

**What also landed here**, because each was additive and rollback-safe:
per-client capabilities enforced server-side; OAuth as the identity layer over
them; a server-served operating context; declared session identity; the
contiguous embedding index and chunked scan (the first two
rungs of the ladder below); opt-in reach beyond the scan window; size caps
that warn before they reject; and update awareness, so the server can say a
newer or withdrawn release exists.

**How it closes.** Feature work on this line has stopped. The remaining
pre-releases are fixes, the final release is the last one that carries new
behaviour, and after it the line freezes, soaks in production, and either
certifies as Stable or does not. The mechanics are the lifecycle standard's.

Scoring corrections that would change ranking are deliberately held for 2.6: a
ranking change during a soak cannot be told apart from a regression.

### 2.6 — recall quality

**Purpose.** Improve *what comes back*, on the foundation 2.5 built. Every
item below changes ranking or reach, which is why none of them shipped in 2.5.
The canonical account of the line — the recall process, its input contract,
the exit, and how each is measured — is
[Reliable Recall — the 2.6 line](RELIABLE_RECALL_2_6.md). This section is the
index of it.

**What it may break.** Internal architecture and the tool contract, through
the ladder. Schema: additive tables and columns are expected, because graph
and chain nodes need them; restructuring is not planned.

**Features, each answering a measured problem:**

- **Deliberative Recall** — the recall process. Recall becomes a bounded,
  deterministic loop inside one call: a Dynamic Retrieval Envelope, a fetch, an evaluation, and
  a revision that follows cues from what it found. It is the way a model
  reasons before it answers, without spending the agent's tokens on the turns.

    Its input is **Cued Recall**: the agent declares what it half-remembers (a
    temporal cue with a three-valued confidence) as a prior, never a filter.
    Off by default, and byte-identical without cues.
- **Adaptive fusion** — the main feature. Benchmarks showed that the lexical
  layers help a weak embedding model considerably and a strong one only slightly, and that
  the fixed-weight fusion cannot tell which case it is in. The goal is a
  fusion whose behaviour follows the model, the corpus and the query rather
  than a constant. It did not ship in 2.6: the line closed this condition with
  its reasons, and the design carries to a later line with its success
  condition unchanged ([progress](PROGRESS_2_6.md)).
- **Associative memory** — a declared graph layer: registered terms with
  aliases, and subject–predicate–object relations that the *agent* asserts and
  the server stores and walks. It is deterministic by design. Fuzzy expansion
  has regressed every time it was tried, so association is a third retrieval
  path that is exact where the other two are probabilistic. Off by default
  until an A/B run shows no contamination regression.
- **Recency in scoring, and what happens to the final re-sort** — time should
  weigh in candidate selection, not only in a re-ranking pass afterwards.
  Measurement showed that the current confidence re-sort overrides the fusion
  order entirely when it is enabled, so this line decides whether that pass is kept, or recency becomes one term inside fusion. The weight of "far"
  candidates beyond the scan window is designed as a special case of the same
  prior. Decided for 2.6.0a7: the re-sort no longer runs by default, and the
  far weight and an age weight are [one prior function](PRIOR_FUNCTION_DESIGN.md)
  that orders what the gate admitted; their defaults move only after
  measurement.
- **Fusion depth separated from response size** — asking for five results
  today also fuses only five candidates per retriever, which measurably costs
  accuracy. Depth became its own setting in 2.6 (`CPERSONA_RECALL_DEPTH_FLOOR`).
  A registered sweep found no gain from a deeper fusion at ten rows, so its
  default keeps the 2.5 coupling, and `limit` still sets the depth unless the setting is raised.
- **Overflow chains** — the embedding window is shorter than the longest
  memory, so a long record's tail is invisible to vector search. Records past
  the window split into chained nodes that each carry their own embedding, and
  the response points at the hit node and lets the agent fetch the rest.
- **Reconstructive Recall** — a separate tool that assembles the retrievers'
  candidates into recall items: selected, ordered, and with each supporting
  row given a role. It alters no stored memory, and composes no sentence it
  did not store.

    Its `count` is the **Reconstruction Window**, a ceiling on what reaches
    the agent, decoupled from how deep the server looked. The overflow chains
    are its substructure, and a chain is a natural cluster key.
- **A delegation route for semantic judgement** — the server enumerates
  candidates deterministically and hands the agent a brief; the agent (or a
  sub-agent it chooses) judges; a separate tool applies the verdict as an
  explicit, validated operation. This keeps the no-model rule while letting
  maintenance use one. Not built in 2.6; it carries to a later line.

Planned for the start of this line, because it breaks more than one consumer,
and not done: the MCP SDK 2.0 migration of the shared vendored layer. The
package still requires an `mcp` release below 2.0, and the migration carries
to a later line. (The native
`{attempted, ok, error}` outcome for embedding calls, once listed here, shipped
in 2.5 as an additive second method that left the existing return type
untouched.)

**What "done" means** — and what is deliberately not a condition, such as the
Go index service — is written down in the
[line's page](RELIABLE_RECALL_2_6.md#10-what-done-means); how far each
condition has come is on [its progress page](PROGRESS_2_6.md).

### 2.7 — one resident service, then memory intelligence

**Purpose.** Make CPersona one service on the user's machine, with MCP as one
of its entrances. Today every MCP client that starts the server over stdio
starts a process of its own, so one database can have several writers, each
with its own caches and calibration, and the dashboard reads the SQLite file
directly. In 2.7.0 a resident service — the server that already runs over
HTTP — holds the database and answers a versioned API. The stdio entrance
relays to it, starting it when it is not running, and the dashboard is a
client of the same API, so one path handles every request. The dashboard itself
is kept for maintenance only: a desktop app on the same API will replace it, and
`cpersona dashboard` and `open_dashboard` will then open the app.

**What it may break.** The tool contract, through the pre-release ladder. The
web dashboard and its browser sign-in, once the desktop app replaces it. The
path on which a stdio server answers requests itself is replaced by the relay,
on one condition: a
user's existing MCP configuration keeps working without being edited. Not the
database schema: a 2.6 database is used as it is, as the rule above requires.
Not the remote HTTP transport or OAuth.

**Still open.** Whether some environments cannot run a resident process — a
client's sandbox, a container, a CI job. If they exist, the stdio entrance
keeps answering on its own there, and the line has two paths again; that is
measured before the design is fixed.

**Memory intelligence follows in 2.7.x.** Confidence with evidence weighting,
correction and contradiction handling, temporal state and history,
forgetting and retention, feedback on what a recall was used for, and control
of quality degradation as the corpus grows: each becomes a cue the recall
process can follow. The canonical account — the five items, the design
question in each, and what "done" means — is
[Memory Intelligence — the 2.7 line](MEMORY_INTELLIGENCE_2_7.md).

The line's first pre-release, 2.7.0a1, shipped the local service on
2026-12-01. The second, 2.7.0a2, added the versioned read API the dashboard
uses, the sign-in on the dashboard's page, and a write route for bringing in
memories, which an HTTP server opens only with its own setting. The third,
2.7.0b1, relayed every stdio client to a service, removed
`migrate_channel_axis`, and kept the dashboard for maintenance only. The fourth,
2.7.0b2, fills in a store's missing vectors by itself, can run the embedding
server, says with `cpersona doctor` how CPersona is connected, and calls any MCP
tool from the command line. None of the Memory Intelligence items is released
yet.

### 2.8 — a candidate, not a line

**Cognitive homeostasis**: an agent that can observe its own memory
environment and keep it healthy. That covers auditor profiles maturing into an
ecosystem, health, warnings, update awareness and configuration diagnosis,
re-audit before and after a change, policy and permission boundaries around
repair, and rollback. Bounded, opt-in remediation — a conformer that applies a
reviewed repair and re-audits, separated from the auditor that only observes —
belongs with those boundaries and is placed here; it was first listed under
2.7. The number is provisional. What matters is the
capability boundary, and it may be re-cut. Whatever it ends up carrying, 2.8
is the version the 3.0 converter reads.

### 3.0 — persistent identity, and what remains of the graph plan

**Purpose.** Continuity of experience, understanding and self-knowledge across
models, services and devices: autobiographical, temporal and relational
memory, an operational self-model, and continuity across several clients and
several models at once. On the runtime axis, this is where the server body is
expected to be largely Go (below), which is why the two share a major
version.

**What it breaks: the storage layer.** Every rung of the
[ladder](#the-runtime-and-scale-ladder) so far works around one fact: the
data lives in SQLite rows. That is where the cost now concentrates. Moving
embeddings out of SQLite into memory was the bottleneck of vector search, and
on a query that matches the whole corpus the full-text arm — SQLite's FTS5 —
took 70% of a recall at 100,000 rows
([measurement](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/measurements/results-recall-path-profile.md)).
3.0 therefore replaces the storage layer, and a 3.0 server does not open a
2.x database.

The way across is a converter that compiles a 2.8 database into the 3.0
store, supported for a period that will be stated with the 3.0 release.
Databases from earlier 2.x lines upgrade in place to 2.8 first, as every 2.x
upgrade does. Still open: what replaces SQLite — chosen after separating the
bottlenecks that are SQLite's own from those any store would have — and how
a conversion is shown to be correct before anyone is asked to run it.

**Memory that includes images.** An agent's experience is not only text: its
working record already holds screenshots and diagrams. 3.0 stores an image as
four things: the original; a copy fitted to a model's image input limits,
with its token cost recorded so that a recall can budget for it; the
description and visible text the agent writes, since the server still calls
no model; and an image embedding for search, made by the embedding process.
The model-facing form is an image rather than precomputed visual tokens:
[the Claude API](https://platform.claude.com/docs/en/build-with-claude/vision),
for one, takes an image as bytes, a URL or an uploaded file, and has no way
to receive visual tokens computed elsewhere. The original is
kept so that a new model, or a better conversion, can rebuild the rest. Audio
and video are out of scope until they have a design of their own.

An earlier plan made 3.0 "the graph release": entity and relation tables, a
bi-temporal model on edges, and model-driven memory evolution, in three
sub-phases. Sorted against what has since moved:

| Earlier 3.0 item | Where it stands now |
| --- | --- |
| Graph memory (entities, edges, mentions) | Brought forward to 2.6 as associative memory — and redesigned: declared relations and alias canonicalisation instead of model-driven entity extraction. |
| Bi-temporal edges (`valid_from` / `valid_to`, temporal queries) | Brought forward to 2.7 as [temporal state and history](MEMORY_INTELLIGENCE_2_7.md#22-temporal-state-and-history). The old design had the model extract dates; under the no-model rule the agent asserts validity and the server stores and queries it. |
| Full memory evolution (retroactive edge updates, pruning, strengthening) | Open. The model-driven form is out. What remains is whichever deterministic consolidation the 2.6 delegation route and maintenance tools do not already cover. |
| Sub-phasing (alpha → beta → final by feature) | Superseded by the line structure on this page. |

Beyond 3.0 the direction is infrastructure: organisational memory with
separated permissions, the boundary between personal, shared and public
knowledge, and paths that bypass MCP for embedded use. It is stated as
direction, not as a plan.

## The runtime and scale ladder

The target for a default install is **one file, a small machine, millions of
rows**. Hundreds of millions are an opt-in, or a separate dedicated service.

Measured on a 100,000-row corpus, the bottleneck of vector search was not the
arithmetic: it was moving embeddings out of SQLite into memory. The ladder addresses that one step at a time, and each rung falls back to the one below
when its precondition is missing.

| Rung | What | Status |
| --- | --- | --- |
| 0 | Full scan of embeddings read from SQLite | the baseline |
| 1 | Chunked exact scan — bounded peak memory | shipped in 2.5 |
| 2 | Exact float32 contiguous index beside the database — no approximation, several times faster | shipped in 2.5 |
| 3 | Binary coarse candidates + exact re-rank — a one-bit index beside the contiguous one, and the first rung that needs a degradation gate | shipped in 2.6.2 in Python, off by default ([design](BINARY_COARSE_SEARCH_DESIGN.md)); the Go sidecar it was first planned as is not built |
| 4 | Approximate nearest neighbour | opt-in, or the dedicated embedding service |
| 5 | The lexical layer's cost, which grows with matched rows rather than corpus size | under measurement |

Go arrives gradually. New components and measured bottlenecks come first, the
server body later, with Python kept as the reference runtime and the generator
of the behaviour golden that any port must reproduce. The boundary is a
sidecar process rather than an in-process extension, so that the PyPI package
stays pure Python.

## How this page is kept accurate { #how-this-page-is-kept-honest }

Entries name reasons, not tickets. When a line's purpose changes, this page
changes with the decision. When a feature ships, the entry is not marked done
here — the release notes do that. If this page and a shipped release disagree,
the release is right, and the disagreement is worth a report.