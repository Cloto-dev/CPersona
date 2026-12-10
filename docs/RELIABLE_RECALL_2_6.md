# Reliable Recall — the 2.6 line

Status: design, not behaviour. This page is the canonical account of what the
2.6 line builds and why — the recall process, its input contract, the scoring
prior, the exit, and how each is measured. Nothing on it is a shipped
guarantee: a section becomes behaviour only when it has been implemented,
pinned by the behaviour golden, and released through the
[lifecycle standard](RELEASE_LIFECYCLE_STANDARD.md). Where this page and a
released tool description disagree, the release is right and the disagreement
is a defect in this page.

Each section stands on its own so that it can be read, cited and injected
separately. The [roadmap](roadmap.md) says where 2.6 sits among the lines;
this page says what it is.

## 0. Why this line exists

The 2.5 line rebuilt the inside of the server without changing what a caller
gets back. It delivered one connection seam, one isolation helper, a recorded
golden of observed responses, mutation proof that the tests bite, and the first
two rungs of the scale ladder. It stopped short of retrieval quality on purpose —
every change that alters ranking or reach was held, because a ranking change
during a production soak cannot be told apart from a regression.

2.6 is the line that changes *what comes back*. It does so on one thesis:

> Recall is a process, not a lookup. The server should be allowed to think
> about a memory the way a model thinks about an answer — iteratively,
> deterministically, and without spending the agent's tokens on it.

Everything below is that thesis broken into parts that can be built and
measured one at a time. Five things never change on any line: the server never calls a model, one SQLite
file the user owns, the schema only moves forward, degradation is reported, and
behaviour is pinned before it is changed. They are stated once on the
[roadmap](roadmap.md#what-never-changes), and assumed here without
restatement.

## 1. Deliberative Recall — the recall process

A language model that reasons before it answers does not produce a better
answer by being asked twice. It produces one by running an internal loop —
hypothesis, check, revision — whose intermediate steps never reach the caller.
Deliberative Recall gives the memory layer the same shape:

```text
recall intent
    ↓
Dynamic Retrieval Envelope (where to look first)
    ↓
fetch                      (one or two ranked lists)
    ↓
evaluate                   (is the evidence sufficient?)
    ↓
revise the envelope        (widen, relax, follow a cue) ──┐
    ↓                                                     │  bounded
select evidence            ←──────────────────────────────┘
    ↓
reconstruct                (the exit — section 7)
```

The first box has a name. The **Dynamic Retrieval Envelope** is the part of
the store a fetch is aimed at, and the loop moves it: it widens, relaxes or
follows a cue. It is not the vector scan window, which stays a fixed bound on
what the vector arm ranks, and it never crosses the isolation boundary of
`agent_id`, `project_id` and `channel`. In the recall process as shipped, its
one input is the caller's time cue: the cue's period, widened according to its
confidence and revised at most once
([The recall process §2](RECALL_PROCESS_DESIGN.md#2-the-loops-basic-form)).

Four decisions make this a design rather than a metaphor.

**The loop runs inside the server.** An agent that calls `recall` repeatedly,
adjusting its query each time, is also running a loop. But every turn of it
costs a tool round-trip, input tokens, output tokens and latency, and the total
grows with the number of turns. That is the cost profile of an agentic memory
loop, and it is the profile this line refuses. Deliberative Recall iterates
inside one call, under a deterministic policy, so the agent pays for one
request and one response however many turns the loop took. The payload the
agent receives and the tokens it spends downstream are unchanged by the loop's
depth. This is the most concrete form of the project's engineering thesis:
where other systems solve a retrieval problem with more model calls, this one
solves it with structure.

**Most iterations do not touch the index.** The expensive step is fetching a
ranked list from the vector, lexical and keyword arms. Measured on a 100,000-row corpus, the contiguous index answers a vector scan in
tens of milliseconds. At a million rows the same scan is an order of magnitude
slower, and a loop of thirty such scans is not a feature anyone would enable. So the loop fetches once or twice: the near list, and the far list beyond the
scan window when the envelope asks for it. Every later iteration re-weights and
re-filters the candidate pool it already holds. The lexical arm, whose cost
grows with matched rows rather than corpus size and has not yet been measured
at scale, is not re-queried per iteration. This is the same principle as the
counterfactual replay in section 8: a change that only re-scores saved
candidates can be tried many times for the price of one retrieval.

**Cue propagation is the substance of the loop.** An iteration that re-runs the
same query against the same corpus with a slightly different threshold is a
parameter sweep, and it is exhausted in a few turns. The loop earns its iterations only when each turn learns something the next can
use. The timestamp of a strong hit narrows the envelope's period. The episode,
source or project it belongs to becomes a context cue. The overflow chain it
sits in, and the relations declared on it (section 6), name the places to look
next.
This is spreading activation with every step deterministic and recorded. It is
also what makes the associative layer and the overflow chains part of the
recall process rather than features beside it — they are the fuel the loop
follows.

**The loop is bounded before it is judged.** Thinking has no natural ceiling;
memory retrieval must. The loop stops on evidence sufficiency: score separation, gate outcome,
candidate count, coverage of the cues the caller supplied, contradiction
density. But the hard limits come first — a maximum number of stages, of
candidates considered, and of milliseconds spent. A loop that
hits a limit says so in its trace, as every other bounded operation in this
server does.

Every turn of the loop is recorded in the recall trace (section 8): the intent
as supplied, the envelope at each stage, the gate values and candidate ids per
stage, and why the envelope was revised. A recall that the caller finds wrong
can therefore be replayed and attributed without re-running anything
expensive.

The process has a name in the tool contract only where the agent touches it:
the input (section 2) and the exit (section 7). Everything between is policy,
versioned with the server and stated in the trace.

## 2. Cued Recall — the input contract

Cognitive psychology distinguishes *free recall* — retrieve from a bare prompt —
from *cued recall*, where the retriever is given partial information about the
target: roughly when, roughly where, roughly what was going on. The existing
`recall` tool is free recall. Cued Recall is the contract by which an agent
hands the server what it half-remembers, so that the recall process can start
in the right place.

An agent declares cues, not search parameters. It does not set fusion weights
or decay rates; it says what it believes about the memory, and the server
turns that into a policy. A cue is a **prior, never a filter**:

> A cue must improve recall, and must never become a precondition for it.

A wrong cue biases the first envelope; it does not remove the answer from the
corpus. Widening always reaches the unconditioned search in the end, so the
worst case of a bad cue is the cost of the loop, never a memory that has become
invisible. Isolation boundaries are the exception and stay hard: `agent_id`,
`project_id` and `channel` are not cues, they are the space the search happens
in, and no widening crosses them.

What 2.6 accepts:

- **A temporal cue.** Absolute (`after` / `before`) or relative
  (`weeks_ago`, `months_ago`, `long_ago`, …), with a **three-valued
  confidence**: `sure`, `likely`, `vague`. Confidence is an enumeration on
  purpose. A number from 0 to 1 is a weight under another name, it is not
  calibrated between one agent and the next, and offering it would contradict
  the rule that the agent declares beliefs rather than parameters.
- **Nothing else yet.** A *place* cue (a world, an application, a workspace)
  has no column of its own: the axes that look like places — project and
  channel — are isolation boundaries, and a boundary must not be softened into
  a hint. A *situation* cue (coding, a meeting, a failure investigation) has no
  data behind it in this line. Both are candidates for the lines that add the
  data they need.

The absence of cues is the identity case: a call without them behaves exactly
as it does today, byte for byte. Cued Recall is a progressive enhancement of
`recall`, not a replacement for it.

## 3. One prior function

Several settings that already exist, and two that this line adds, are the same
thing: a weight on a row's vote as a function of where the row sits — by scan
position, by age, or by distance from what the caller declared. The
[reach and recency plan](REACH_AND_RECENCY_PLAN.md) lays out the first five
rows of this table and the measurement behind them; this line adds the sixth.

| Prior `p(row)` | What ships it |
| --- | --- |
| 1 inside the scan window, 0 beyond | the window alone (today's default) |
| 1 inside, 1 in `[window, reach)`, 0 beyond | the reach setting |
| 1 inside, 1 for the first *N* far rows, 0 for the rest | the far-list length |
| 1 inside, **w** in `[window, reach)`, 0 beyond | the priced far vote (2.6) |
| a smooth function of age | recency-weighted search (2.6) |
| a function of age **and the declared temporal cue** | Cued Recall (2.6) |

Building them as one mechanism is not tidiness; it is what keeps the
measurements comparable. The plan's instrument already has identity controls
at both ends of the far-vote sweep, and the temporal cue is one more parameter
of the same function measured on the same corpus with the same strata.

One decision precedes all three 2.6 rows. In production the confidence scorer is on, and when it is on, the recall's last
step re-sorts the whole fused list by a score the fusion order does not survive.
Two fusion modes that differ on a tenth of their rows with the scorer off agree
on every row with it on. A
prior that only the fusion sees would be invisible in production. So the line
either removes the final re-sort or makes the confidence score a function of
the fused score, and it decides this before any prior is measured. The
benchmark record so far was taken with the scorer off; the plan says so rather
than assuming the two regimes agree.

## 4. Depth is not count

Two numbers are conflated in the current `recall` tool. `limit` is documented
as a per-retriever search depth: it is the top-K each arm hands to the fusion,
so asking for five results also fuses only five candidates per arm. A limit of
five put rows structurally out of reach at every gate value.

Whether a deeper fusion also returns better rows at the same count is a
separate question, and it is measured rather than assumed. The first
pre-registered sweep, at a count of ten on the LongMemEval harness, found no
gain (`benchmarks/measurements/results-recall-depth-floor-sweep.md`), so the
depth floor ships at 0. The contrast earlier cited here, full ranking against
the same ranking cut to a hundred rows, differed in how many rows came back,
not only in depth, and is not evidence either way.

The line separates them and gives each its name:

- **Recall Depth** is how far the server digs — the per-arm candidate depth
  the fusion sees, and, for the exit in section 7, how many hops of relation
  and how many pieces of evidence it may follow. It is a server-side knob with
  a floor, a default and a measured cost, and it is independent of what the
  caller asked to receive.
- **The response count** is how many rows come back. For `recall` this is what
  `limit` will mean; for the exit it is the Reconstruction Window of
  section 7.

The verification is a single invariant: changing the count alone must not
change the set of candidate ids the fusion considered. A test asserts it, and a
mutation that re-couples the two (`candidate_limit = count`) must turn that
test red before the work is called done.

### The propagation seat

A deeper ranking can help without deepening the answer. When a question needs
two stored records, the second is often admitted by the gate but ranked just
below the count's cut. The propagation seat is one held place for it: the same
recall is ranked again at a Recall Depth of 100, the rows the answer does not
already hold are the candidates, and the candidate with the best

```text
0.65 / (60 + rank in the deeper order) + 0.35 / (60 + rank by closeness to the answer's first row)
```

takes the seat. Like the time cue's seat it displaces nothing: every row and
place of the answer stays and the seat is added after them, so a `recall` can
return one row more than `limit`. That row carries `match_reason.signal:
"propagation"` and `admission: "reservation"`, with both ranks. The choice is
made by the provider in the `propagation_selector` slot; the Core decides which
rows are eligible and how many places there are, and refuses anything else.

It is off by default (`CPERSONA_RECALL_PROPAGATION_SEAT`). On a private pack of
real agent memories, among questions that need two records, it completed the
evidence on more questions than the ranking's next row under both fusion modes.
Those questions were built from pairs of records that were already near
neighbours in the embedding the seat ranks by, which favours the seat by
construction. On questions built from pairs drawn without that condition, the
seat still lost no question to the next row, but its gain was less than half as
large and was significant under rsf only. The pack cannot be published, so the
setting stays off until the measurement can be repeated on public data. It
applies to the `recall` tool only, in a fusion mode, for a non-blank query, and
adds a second ranking pass to each recall that takes it. The weights, the depth
and the offset form the policy `propagation-v1`, which a traced recall records.

## 5. Adaptive fusion

The three retrieval arms are fused by reciprocal rank with fixed weights. The benchmark record shows why that is the wrong constant. With a weak embedding
model, the lexical arms lift the score by six points and rescue whole task
families. With a strong one, the lift nearly vanishes and moves to different
tasks. The fusion cannot tell which case it is in.

The flagship of this line is a fusion whose behaviour follows the embedding
model, the corpus and the query rather than a constant. The candidate axes are
an unsupervised estimate of each arm's reliability (the null-distribution
machinery of threshold calibration is already there to reuse), a principled
connection between rank fusion and similarity scale, and per-query arm
selection. The success condition is stated up front so that it cannot be adjusted
afterwards. The adaptive fusion must beat the raw embedding on *both* the weak
and the strong model at once, on the same twenty-two-task benchmark that
produced the record.

This section is deliberately the shortest. Its content is a measurement
programme, and this page only fixes what the programme must show.

The programme has produced its first results and a design. The [frozen-stage replay](research/frozen-stage-replay-2026-09.md) located the
losses. On the pure-ranking tasks they are the fusion step itself: dense rows
lifted past relevant ones by lexical votes. The remaining losses are an
admission floor and a gate, applied to universes too small for them. The
[identifiability note](research/adaptive-fusion-identifiability.md) shows that
per-arm calibration cannot decide the fusion and names the quantity that can.
The [design](ADAPTIVE_FUSION_DESIGN.md) that follows from both — a reservation
invariant, the gate's rank cut removed, a measured lexical-weight constant and a
default-off conditional-evidence mode — is decided there, against the success
condition fixed above.

Adaptive fusion did not ship in 2.6, and [condition 5](#10-what-done-means)
closes on its second branch: this paragraph records why and what replaces it.
The research located the losses and showed what can decide the fusion, but the
reference panel as first specified identified no null and was replaced before
any code was built on it. The structural fixes the design ships first, the
reservation invariant and the removal of the gate's rank cut, have not shipped,
so the pre-registered comparison against the success condition was never run.
What 2.6 ships in their place is the fixed reciprocal-rank fusion with held
places for rows it would otherwise bury — the block arm's reservation, the time
cue's seats and the keyword seat, each measured under a rule fixed before its
run — and the token caps of `mode`. The fusion programme moves to a later line,
with its success condition unchanged.

## 6. Associations and overflow chains as cues

Two features of this line were designed as retrieval paths; the recall process
of section 1 makes them something more.

**Associative memory** is a declared graph: registered terms with aliases,
and subject–predicate–object relations that the *agent* asserts and the
server stores and walks. It is deterministic by construction — every fuzzy
expansion tried so far regressed on the contamination benchmark, so
association is exact where the vector and lexical arms are probabilistic. It
ships behind a gate, off by default, until an A/B run shows no contamination
regression; an empty registry is a byte-identical no-op.

**Overflow chains** answer a measured defect: the embedding window is shorter
than the longest memory, so a long record's tail is invisible to vector search.
Records past the window split, deterministically and against the window the
embedding server reports, into a chain of nodes that each carry their own
embedding. The split is reported, never silent. The first step keeps nodes out
of the search index: they let a returned record be quoted by its most relevant
part, and the records recall returns are unchanged. Whether nodes also become
search candidates is decided on its own measurement. Schema, division rule and
invariants are in the [overflow tree design](OVERFLOW_TREE_DESIGN.md).

In the recall process both are **cues**. A hit inside a chain names its
siblings; a hit on a registered entity names the relations declared on it; the
loop follows either without a second fetch from the index. And for the exit in
section 7, "belongs to the same chain" and "is joined by a declared relation"
are two of the deterministic keys by which candidates are bundled into
evidence. Neither is required for the process to work — with no relations and
no chains the corresponding steps are identity maps — but with them the loop
has somewhere to go.

## 7. Reconstructive Recall — the exit

Free and cued recall return candidate rows. Reconstructive Recall returns
**recall items**: units of memory assembled from the candidates, each traceable
to the canonical rows that support it. "Reconstruct" here means *select, order
and assign roles* — never compose. The server does not write a sentence it did
not store.

**A separate tool.** The exit is a new tool, not a mode of `recall`. That
keeps the `recall` contract untouched, avoids two knobs with different
meanings on one response, and makes the addition additive — no pre-release
ladder is triggered by a tool that did not exist before.

**Input.** The candidate pool the recall process produced, the isolation axes
as they are, an optional temporal cue, a mandatory set of bounds — candidate
depth, relation hops, evidence count — and an optional `count`.

### The Reconstruction Window

`count` is the *ceiling* on the number of
recall items returned. It is not a fill target, and it is not a search depth.

```text
base      = forced_count ?? requested_count ?? default_count
effective = min(base, max_count)
0 <= returned - reserved <= effective
0 <= reserved <= held_places
```

- `default_count` is the server's default when the caller says nothing;
  `max_count` is an absolute ceiling (at least 15 under `mode: "pro"`, below);
  `forced_count` lets an operator pin the base for every call and is null
  unless set. A configuration in which the default or the forced value exceeds
  the maximum is a startup error, not a silent clamp.
- Every response states `effective_count` and `returned_count`. When the server
  did something other than what was asked — it clamped the count, or an operator
  forced it — the response adds `requested_count` and a `count_policy` (`source`,
  `clamped`, `reason`), so a caller can see what the server did with its request.
  A request honoured as asked is not restated: an agent searches several times
  per question, and an audit repeated on every call is paid for every time.
  `trace=true` returns the full audit on any call.
- Fewer items than the window is a normal result and carries a reason: no
  relevant evidence, below the quality threshold, filtered by policy,
  insufficient provenance, payload budget exhausted, or system degraded. The
  shortfall is never filled by splitting a cluster, with low-quality items or
  with content the evidence does not support.
- With the block arm on, recall holds a fixed number of places for records only
  that arm reached ([block reach §5](BLOCK_REACH_DESIGN.md#5-admission-a-reservation-not-a-gate-change)),
  and reconstruct keeps them in the same shape. A cluster made only of such
  rows never takes a place in the window; up to the reservation, clusters the
  window left out that hold one follow it as items marked
  `admission: "reservation"`, and `reserved_count` says how many came back. They
  take no place in the window, a short window is judged without them (under a
  `mode` a short held record can still take a window item's share of the payload,
  [below](#breadth-before-depth-the-payload-budget)), and
  `returned_count` can exceed `effective_count` by at most `held_places`. The
  default budget widens by one head per held item; a budget the caller or an
  operator named does not, and a held item it leaves out is reported as
  `reserved_omitted`.
- The block arm's places are not the only ones. `held_places` is every place
  the candidate recall can hold beside its answer, and each held row follows the
  window the same way: the block reservation (two), up to three time-cue seats
  when a cue is given, the two far seats when they are on, its keyword seat (every
  call since 2.6.12, before that only under a `mode`) and, for `pro`, two more
  block places, eight extra keyword places and eight depth places (below). Held items can
  therefore follow the window with the block arm off.
- The unconfigured default is **ten items** from 2.6.0: the count at which the
  recommended configuration was measured with a reader on a pack of a real
  agent's memory. The maximum remains experimental until a sweep
  over `count` and the payload budget on the long-memory benchmark compares
  answer and evidence quality against payload tokens and latency. Any proposed
  change to either default must be justified by that measurement.

### Breadth before depth — the payload budget

An item's size is not fixed.
One item may be a single stored row; another may be a burst of turns or an
episode with its supporting claims. Two limits therefore shape a response:

- `count` bounds **breadth** — how many independent memories are returned.
- The **payload budget** bounds **depth** — how much quoted text the items
  carry between them.

The two measure different things, but they spend the same resource: the
reader's context. When the budget binds, keeping every item forces each to be
thinner, and keeping every item whole forces fewer of them. One of the two
must take precedence, and **breadth does**. A cut in depth is recoverable:
every omitted claim keeps its `ref` and expands through `get_contents`. A cut
in breadth is not: a memory that was never returned leaves nothing for the
caller to expand, or even to know about.

```text
budget_base      = forced_budget ?? requested_budget ?? default_budget(count)
effective_budget = min(budget_base, max_budget)
```

- The default is the configured default, or the head quotes of the window's
  items summed when that is more — each item's head quote at its size (below;
  the preview tier's size for every item when `CPERSONA_RECONSTRUCT_QUOTE_CHARS`
  is 0). A caller that names a count and leaves
  the budget alone must not lose breadth to a default it never set: with a
  default of 4,000 and quotes of 500 characters, a window of ten used to return
  eight. Only the default moves. A budget the caller or an operator names is
  taken as given, and a window of eight or fewer resolves as before.
- The budget is counted in **characters of quoted text** — `content` and the
  `excerpts` below. Tokens are not used: the server does not know the
  reader's tokenizer, and the preview tier and `get_contents` already bound
  their payloads in characters. Refs, times, reasons and roles are not
  counted; `max_evidence` bounds them.
- A budget below one preview-tier excerpt, or a default or forced budget
  above the maximum, is a startup error, not a silent clamp. The first item
  therefore always fits. The default budget is 4,000 characters and the
  maximum 20,000 (`CPERSONA_RECONSTRUCT_DEFAULT_BUDGET`,
  `CPERSONA_RECONSTRUCT_MAX_BUDGET`). Both are set, not chosen by the sweep in
  section 9 ([what "done" means](#10-what-done-means)), and the figure in the
  example below is illustrative.
- An item carries its head claim in `content` and verbatim excerpts of its
  other retained claims in `excerpts`, most relevant first. Since 2.6 the head
  claim is quoted from the parts of its record that matched the query: the
  governing ranges of its blocks in ranking order, filled while they fit the
  item's quote size and shown in text order — the same filling as the recall
  excerpt ([design](RECALL_PREVIEW_TIER_DESIGN.md#excerpt-26)). `ranges` says
  where they are in the record; `quote_basis`, how they were chosen, is in the
  trace. Since 2.6.4 (v1.2) three things about that filling changed. The size
  follows the item's place: `CPERSONA_RECONSTRUCT_QUOTE_CHARS` (800) for the
  first `CPERSONA_RECONSTRUCT_FULL_QUOTES` (5) items and
  `CPERSONA_RECONSTRUCT_TAIL_QUOTE_CHARS` (400) after them, because the
  evidence a reader could see sat in the first four items for 102 of 127
  quotes on the private real-use pack's development questions. Blocks are
  ranked by the cosine of their stored int8 vectors when every block of the
  record has one, and by their sign bits otherwise. Passages that touch are
  shown as one; only passages with text between them are separated, so a
  sentence running across two blocks is no longer cut. Measured with an answer reader on LongMemEval, this answered 154
  of 500 questions at count 1 where the single governing passage answered 116,
  and 321 where it answered 223 at count 5. Each other excerpt is cut as the
  preview tier cuts. An excerpt only ever comes
  from the item's own claims: an item grows because the memory has more
  structure, never because a relevance score is high. Scores are not
  calibrated across models and corpora, and growing an item beyond its bundle
  would merge memories the bundling keys call independent.
- **Allocation is one fixed sequence.** Order the quoted text as: the heads of
  the selected items in item order; then each item's most relevant remaining
  excerpt, in item order; then each item's next excerpt; and so on. The
  response carries the longest prefix of that sequence that fits the budget.
  An item whose head falls outside the prefix is not returned, and the
  shortfall reason is `budget_exhausted`. An excerpt outside the prefix is
  omitted, but its claim, ref and roles remain in the item.
- Because the response is a prefix of a sequence the budget does not shape,
  raising the budget alone never removes an item or an excerpt, and changing
  it alone never changes the candidate pool, the clusters or the item order.
- A response states `requested_budget` and a `budget_policy` (`source`,
  `clamped`, `reason`) when the budget was clamped, raised or forced, and
  `effective_budget` and `used_budget` when the budget withheld an item or an
  excerpt; an item whose excerpts were cut states `excerpts_omitted`. A caller
  can therefore tell whether breadth or depth was cut, and a response the budget
  never touched says nothing about it.
- **`mode`** (2.6.8) names an answer size and caps the `cl100k_base` tokens of
  the whole JSON the tool returns, counted as the MCP layer sends it, the tool
  boundary's own fields included; the response states `cap` and `used_tokens`.
  From 2.7 a notice for the person (`advisory`, `update`, `suggestion`) is
  outside both. It is added after the cut, so the answer that carries one
  holds what it would hold without it, and that response is larger than
  `used_tokens` by the notice. Such a notice rides one answer in a session or
  in a day; counted against the cap, it cut an item from that answer and
  from no other. The vocabulary ships with the package, so the count needs no
  network. Under a mode the response is the longest prefix of the payload
  sequence whose serialized form fits the cap, so a larger cap never removes an
  item or an excerpt. When not even the first passage fits, its item keeps the
  most claims that do, the cut stated in `claims_omitted`; a cap that the first
  passage with its head claim and the response's own fields exceeds answers
  `error: "cap_below_minimum"`, and its `detail` says whether the passage alone
  is over; the error still carries the notices the candidate recall delivered to
  the session, which would otherwise be lost for it. The entity walk is not
  followed under `lite` or `pro`: its evidence would count against the cap and
  could cut items, so they carry none (`traverse` reads the same relations).
  `mode: "full"` follows it.
  - **A call that names no mode is answered as `lite`** (from 2.7). Agents
    seldom name a mode, so the answer they receive is the one a call without
    a mode gets. From 2.7 that is the smaller answer, and a caller that needs
    more names `pro` or `full`. In a test with a rule registered before it
    ran, an agent whose calls without a mode were answered as `lite` answered
    as many questions of a private pack of real agent memories as one that
    received the uncapped response: not lower by the registered margin of 2
    points.
  - `mode: "full"` (2.7) is the response with no cap, which a call that names
    no mode received through 2.6: every field, the walk of declared
    relations, the configured sequence and the default budget
    ([configuration](configuration.md)). The older flag keeps both of its
    meanings: `lite: true` is `mode: "lite"`, and `lite: false` is
    `mode: "full"`.
  - `mode: "lite"` is the preset 2.6.5a3 introduced as `lite=true`, which
    remains its other name (the two together are refused). The budget is 2,800
    characters unless the caller names one (an operator-forced budget still
    wins). It is the server's default for the mode, not a request: when it is
    reported, `budget_policy` names the server as its source and
    `requested_budget` is null. The sequence is `whole`
    ([evidence allocation](EVIDENCE_ALLOCATION_DESIGN.md#a-floor-by-record-length))
    whatever `CPERSONA_RECONSTRUCT_SEQUENCE` says, and the cap is 3,000, above
    every lite response measured while the modes were developed.
  - `mode: "pro"` reads 15 items when `count` is omitted and lets a named
    `count` reach 15, whatever the configured maximum, has no character budget
    unless one is named, and quotes as much of the `whole` sequence as its cap
    of 5,000 holds. Only its first 10
    items join the floor of records shown whole: on a store of short records, a
    floor of every item spent the cap on the short records of the last items.
    Whether `pro` ships in a release is decided by a test registered before it
    was built.
  - Under either mode a prefix of the sequence longer than 16 characters for
    each token of the cap (80,000 for `pro`) is taken to be over the cap
    without being counted (2.7.0a2), so a response of text that averages more
    characters a token, such as long runs of spaces, is cut shorter than its cap.
  - Under a mode a held item is not always cut first. The floor of records
    shown whole takes held items as it takes the window's: a held item whose
    record is short is quoted whole after the window's short records and ahead
    of the passages of the window's longer records. Within the budget or the
    cap it can therefore leave out a window item that a call without the held
    place would have returned, with the shortfall reason `budget_exhausted`.
    This is the order the registered tests of 2.6.9 and 2.6.13 measured.
    Held items after every window passage would leave `lite`'s 2,800 characters
    almost nothing for them, and the keyword seat exists for a record the window
    does not hold. With `count` omitted `pro` reads 15 items, so its held items
    sit past the 10 the floor reaches unless the window holds fewer than 10.
    `full` quotes heads in item order, so its held items come last and are cut
    first.
  - From 2.7 the floor of `lite` holds the first item's record only. The
    records of later items, held items included, are quoted by their passages,
    which compete in the evidence order; a record with no current block set
    keeps its place in the floor
    ([evidence allocation](EVIDENCE_ALLOCATION_DESIGN.md#the-first-record-only)).
    `pro` and `full` keep the floor described above.
  - Both ask their candidate recall for one **keyword seat** (2.6.9), and so
    does `full` from 2.6.12, when it was the answer to a call that names no
    mode: a place
    held, like the block arm's reservation, for a row only the keyword arms
    found that the answer does not hold and that the quality gate either
    refused on its rrf score or admitted before the count cut. Under rrf such a
    row can never clear a calibrated gate, since one arm's reciprocal-rank vote
    is at most 1/(K+1), so the refusal says nothing about the row. A row the
    keyword arms found only through a declared alias is eligible like any
    other. Of the
    eligible rows, the one whose text holds the most of the question's parts
    (the coverage ledger's) takes the seat, ties in the gate's order. In recall
    the seat displaces nothing; in the answer it is an item beside the window,
    marked as a reservation, inside the mode's cap (`full` has no cap). The recall tool holds no seat. Before 2.6.12 a call that names
    no mode held none either, and on a small store before calibration that lost
    records: the pool-size gate refused the one note holding an identifier the
    question named exactly, ranked first by the keyword arms alone, and nothing
    returned it.
  - `pro` also asks for two **block places** (2.6.10a2) beyond the block arm's
    reservation of two. They hold, in the reservation's order, records only the
    block arm reached that the reservation did not seat, and they come after
    the keyword, far and cue seats, so a cap that cuts held items from the end
    cuts them before those (the extra keyword places and the depth places come
    after them). `lite`, `full` and the recall tool hold the
    reservation's two. On development questions of a private pack of real agent
    memories, four places put more evidence records inside Pro's cap and none
    outside it; under `lite` the same four took room its 3,000 tokens did not
    have and cost evidence, which is why `lite` keeps two.
  - `pro` also asks for eight **extra keyword places** (2.6.13a2; first tried in 2.6.10a3 and withdrawn before 2.6.10). They hold,
    in the keyword seat's order, more rows only the keyword arms found, but only
    rows the quality gate refused on their rrf score, never one it admitted and
    the count cut, and they come after every held place but the depth places,
    the block places included. Their seat numbers follow the keyword seat's.
    Where no row is keyed on rrf, as under rsf or confidence, they hold nothing
    and `pro`'s answer is unchanged; a row the vector arm returned is not
    keyword-only and stays out even when its backend gave it no score. On
    development questions of the private pack under rrf, eight places put 44
    more evidence records inside Pro's cap than 2.6.10a2 and 3 fewer, with
    nothing measurable gained by ten, twelve or fifteen. `lite` asks for none:
    with one place and a budget of 3,600 characters it answered 317 of
    LongMemEval-S's 400 test questions against 2.6.9's 324
    ([results](https://github.com/Cloto-dev/CPersona/blob/master/benchmarks/measurements/results-omnimemeval-lme-2_6_10.md)).
  - `pro` also asks for eight **depth places** (2.6.13a2; first tried in 2.6.10a4 and withdrawn before 2.6.10). Most evidence Pro still
    missed on development questions lay past the candidate depth, and
    simply ranking the window deeper broke the fused order. So the recall is
    ranked a second time at the propagation seat's depth (100) -- the same arms,
    scoring, gate, autocut and prior -- and the rows of that order the gate
    admitted and the answer does not hold are eligible: those holding more of
    the question's parts first, ties in the deeper order. They come after every
    other held place, so a cap that cuts held items from the end cuts them
    first, and the window keeps every row and place it had. Each carries
    `match_reason.signal: "depth"` with its seat and its rank among the eligible
    rows; the deeper ranking is one more fetch on the recall's ledger. They work
    under rsf with confidence too: on development questions of the private pack,
    eight places showed every evidence record on more Pro answers than
    2.6.10a3, by 2.07 points under rrf (22 questions up, 1 down) and 2.59 under
    rsf with confidence (39 up, none down), against four places or the deeper
    order alone. The keyword arms, most of a ranking's time on a large store,
    are read once for both rankings, so the second one adds the vector arm's
    read and the fusion: on 100,000 records on an Intel N150, Pro's median rose
    from 1.20 to 1.36 seconds, about 1.13 to 1.17 times, against 1.7 times when
    both rankings read every arm. `lite` asks for none: one place gained 0.27
    and 0.70 points for a second ranking of its own. `full` and the recall tool hold no
    depth place.
  - `pro` quotes the later passages of a held item whose record is longer than
    6,000 stored characters after every other passage of its sequence (2.6.13a2),
    the window's and the other held items' alike, while the item's first passage
    keeps its place; each part keeps its own order. A held item quotes one or two
    passages. Of a record of a few thousand characters that is much of it, but of
    a long conversation it seldom reaches the evidence and takes the cap from the
    window's own quotes: with the held places of 2.6.10a4, Pro answered 343 of
    LongMemEval-S's 400 test questions against 354 without them. On development
    questions the held records of the private pack, a median of about 1,950
    characters, carried evidence the window did not show, while on
    LongMemEval-S, a median of 11,875, they quoted no evidence-turn character and
    lowered the share of evidence-turn characters Pro quoted from 70.0% to 68.3%.
    Moving every passage of such a record last kept nearly all of what the
    places gained on the private pack (48 questions up and 3 down under rrf
    against 2.6.10's places) and raised the share to 71.7% at 6,000; 8,000
    measured the same and 4,000 or less lost much of the gain. But on 8 of
    LongMemEval-S's 400 test questions it left out an answer session a held place
    had quoted, each longer than 6,000 characters, because the window's quotes
    filled the cap before the record's turn came. With the first passage kept in
    place none was left out; on development questions the private pack showed
    every evidence record on 4.44 points more Pro answers than 2.6.12 under rrf
    (4.32 with every passage moved) and 2.59 more under rsf with confidence (the
    same), and the share on LongMemEval-S was 69.7% (2.6.12 70.0%). The rule
    reads only the stored texts and the fused order, never the budget, so the
    response is still the longest prefix of a sequence the budget does not
    shape. `lite` and `full` keep the fused order.
  - Both leave out what a reader of a sized answer does not act on: items lose
    `ranges`, an item whose only claim repeats its head carries that claim's
    `as_of` instead of `claims`, and the envelope loses `bounds`,
    `effective_budget`, `used_budget` and `reserved_omitted`.
    `effective_count`, `returned_count` and a shortfall reason are still
    stated, a claim that says more than its head is kept, and the response
    names its `mode`. `trace=true` returns every field and is not held to the
    cap; its `used_tokens` is what the same call returns without the trace.
    `include_folders: true` (with declared folders on, `CPERSONA_DECLARED_FOLDERS`)
    is outside the cap too: the folders are added after the answer is cut, so the
    quotes are the ones the same call returns without them; `used_tokens` counts
    the response with them and `folder_tokens` says how many they add.
  - Both registered tests of `whole` were measured at the lite budget
    ([results](https://github.com/Cloto-dev/CPersona/blob/master/benchmarks/measurements/results-omnimemeval-lme-v1_5-whole.md)):
    on LongMemEval-S it answered no worse than the evidence sequence with about
    half the retrieved text of every item, and on the private real-use pack it
    showed fewer evidence quotes than the default sequence at its full budget,
    which is why it is a choice and not the default.

The window sits fourth in a series this server already has: the embedding
window (what gets indexed; a split is reported), the scan window (what gets
scanned; a gate fallback is reported), the Dynamic Retrieval Envelope (where the loop
looks; the widening is reported) and the Reconstruction Window (what reaches
the agent; a short return is reported). Each is a bounded aperture, and each
says so when it cuts.

### Processing and output

**Processing — four stages, all SQL and pure functions.**

1. *Candidates* — the pool from the recall process, unchanged; depth is the
   section 4 knob.
2. *Bundling* — cluster candidates by deterministic keys: same message id,
   same episode's time span, adjacent timestamps from the same source (one
   key: source alone would fold a single-agent store into one item), a
   declared record-to-record relation, and the same overflow chain (reserved:
   no record has a chain yet, so it never fires). These keys are the *ceiling* of what the server calls "the same
   memory"; semantic sameness is not judged here (see below).
3. *Bounded relation walk*: follow only relations attached to the candidates, to
the hop limit. Those are episode containment, explicit references in metadata,
stable ids cited in the content, and declared relations where the associative
layer is present. With no relations this stage is the identity.
4. *Structuring* — order by time and by version; where two statements on the
   same subject disagree, keep both and mark the conflict. No summarising, no
   merging of text.

**Output — a recall item.**

```jsonc
{ "items": [{
    "content": "…",            // the parts of the head claim that matched, verbatim, joined by " … "
    "quote_basis": "blocks",   // trace only: blocks / lexical (divided at read time) / start (one block) / whole (fits the quote)
    "ranges": [[0, 212], [1480, 1731]],  // where content's passages are in the record, in text order
    "head_ref": "…",           // the claim that content quotes
    "excerpts": [{ "ref": "…", "content": "…" }],      // other retained claims, most relevant first, within the budget; absent when none
    "excerpts_omitted": 1,     // retained claims whose text the budget did not carry; absent when zero
    "claims": [{ "ref": "mem:…", "as_of": "…",         // one entry per retained row, newest first
                 "why": "cluster:chain",               // why it is here, always
                 "roles": [{ "ref": "mem:…", "role": "supersedes" },
                           { "ref": "ep:…",  "role": "supports" }] }],  // absent when the row has none
    "independence_reason": "cluster:episode" }],                  // why it is a separate item; absent when "singleton"
  "effective_count": 1, "returned_count": 1,                      // always
  // the rest appears only when it has something to say, or under trace=true:
  "effective_budget": 4000, "used_budget": 3980,                  // the budget withheld an item or an excerpt
  "bounds": { "top_k": 20, "max_hops": 2, "max_evidence": 40, "reached": ["top_k"] } }  // a bound acted
```

- `content` is a quotation. A composed sentence is the agent's to write. The
  delegation route the roadmap plans for it (a brief the server prepares, a
  verdict the agent returns and a separate tool applies) was not built in 2.6.
- The **role vocabulary** is fixed now and filled in stages: `supports`,
  `supersedes`, `corrects`, `qualifies`, `contradicts`,
  `temporal_predecessor`. In this line the server can derive `supersedes` (message id and time order) and
`supports` (episode containment). `corrects` and `qualifies` need a source of
truth the server does not have — an in-place update leaves no history — so they
appear when declared relations do. A reader ignores a role it does not know.
- Full text is never inlined: `content` is bounded by the head quote's size and
  every excerpt is cut as the preview tier cuts, and a `ref` expands through
  `get_contents`, as it does for the preview tier today.

### Invariants

1. Stored memories are never modified — this is a read path; the only writes
   are the existing recall counters.
2. No model is called. Embedding is allowed; generation is not. `content` is
   a quotation.
3. Determinism — same database state, same query, same bounds, same output;
   ties are broken by a total order that is written down.
4. Boundedness — nothing is scanned past the declared bounds, and no response
   quotes more than the effective payload budget; rows a bound dropped are
   reported in `bounds.omitted`, `claims_omitted`, `excerpts_omitted` or the
   shortfall reason, and a bound that was only met in `bounds.reached`.
5. Explainability — every element says why it is present. Since 2.6.4 the
   default reason is said by its absence: an item without `independence_reason`
   is `singleton`, a claim without `why` is `seed`, and `trace=true` spells both
   out.
6. The existing `recall` contract is untouched. Since then recall rows have
   gained one additive field, the excerpt beside a cut preview, made from the
   same block ranking and governing-context rule as a quotation here
   ([design](RECALL_PREVIEW_TIER_DESIGN.md#excerpt-26)); nothing a caller
   already read has changed.
7. Count and breadth are decoupled — none of `candidate_limit`,
   `vector_top_k`, `fts_limit`, `selected_evidence_limit` may be derived from
   `count`. The test: change `count` alone and the candidate id set is
   unchanged.
8. No padding — one cluster is one item: a fragment of one record and the
   records a cluster key joins are not separate items, and a conflict the keys
   cannot fold is shown inside one item. Content sameness is not judged: two
   records that say the same thing, even in the same words with a different
   case or punctuation, are separate items unless a key joins them.
9. Breadth before depth — the payload budget omits excerpts before it omits
   items, and the response is the longest prefix of a sequence the budget does
   not shape. The test: raise the budget alone and no item or excerpt
   disappears; change it alone and the candidate id set, the clusters and the
   item order are unchanged. Under a `mode` the same holds for its token cap.

**What is deferred.** An adaptive default, per-query maxima, per-agent count
and budget policy, a budget counted in the reader's tokens, model-assisted
independence judgement, statement-level provenance, and standardised export of
count fields. Adaptation waits until a fixed
policy has a reproducible baseline and an audit contract.

### Reconstruction v1 implementation boundary

The experimental v1 exit retains v0's four stages; the relation walk follows
declared relations ([associative memory](ASSOCIATIVE_MEMORY_DESIGN.md#3-where-the-graph-is-read-reconstructive-recall))
and is the identity where none are declared. Since v1.1 it implements the payload budget as
described above, with a default of 4,000 and a maximum of 20,000
characters, set rather than chosen by the section 9 sweep; a caller's budget below one
head quote (`CPERSONA_RECONSTRUCT_QUOTE_CHARS`, or one preview-tier excerpt with
filling off) is raised to it and `budget_policy` says so. A claim whose
record has a current overflow-tree node set is quoted from the node that best
matches the query: nodes are ranked by cosine to the query embedding and by
shared character trigrams, the two ranks are fused by reciprocal rank with
equal values sharing a rank, and ties go to the earlier node. The quote then
carries `node` (index, node count and character span in the stored text). Nodes
are read after the items and their order are fixed, so they never change which
items come back ([overflow tree](OVERFLOW_TREE_DESIGN.md)). To read around a
quote without the rest of its record, `get_contents` accepts a ref that names a
node range or a character span in the stored text; a range it cannot serve
exactly is reported in `unresolved`, never widened to the whole row. It adds
these concrete qualifications:

- Time-based bundling requires the same project and channel. Adjacency also
  requires the same source role and id; the entire burst, rather than each
  successive gap, must fit within the configured adjacency interval.
- Episode time containment is evidence only within the same project and
  channel. Message-id bundling, supersession and conflicts require the same
  stored project: equal IDs in different projects are independent records.
  Unknown context does not establish identity. This does not create history
  for in-place updates or infer semantic contradictions.
- The head claim is the most relevant row in the item. If newer versions of
  that record (the same message id in the same stored project) are in the item,
  the head is their latest version. Newest is meaningful only within a version
  chain; among distinct rows of one burst or episode it is merely the last
  thing said. `head_ref` names the head; `claims` stay newest first.
- Every item has the same shape. A row's ref, time and reason appear once, in
  its claim: there is no separate timeline (sort `claims` by `as_of`) or
  evidence array, and `roles`, `excerpts` and `excerpts_omitted` are absent
  when empty. A one-row item carries about half the metadata characters the
  parallel arrays cost.
- `max_evidence` bounds the retained claims and their role targets. A cut
  keeps the head, then the most relevant
  remaining rows. The item counts the dropped rows in `claims_omitted`; a role
  never points to a claim discarded by this bound.
- **What the response admits.** Two facts are kept apart. `bounds.omitted`
  names a bound that dropped rows the tool held: `max_evidence` (for an item
  that was returned) or `max_hops`. `bounds.reached` names a bound that was
  only met: `top_k`, when retrieval returned exactly as many rows as it was
  allowed. Whether more lay beyond is not known, so it is never called a cut.
  A pool that fills its depth is the common case on a large store, and a
  single flag that was true for both facts distinguished nothing there. Both
  fields are absent when empty.
- A quote chosen in a degraded way says so. `quote_selection: lexical_only`
  means no query embedding was available and nodes were ranked by shared
  trigrams alone. An item whose cut quote did not come from a node carries
  `node_unavailable`: `no_nodes`, or `not_current` when nodes exist but are
  partial or built by another model. Such a quote is the start of the record,
  not the part that matched; a span passed to `get_contents` reads further.
- **Absence is not a verdict.** A response without these fields does not say
  that its items suffice to answer, that the whole store was searched, or that
  the rows were checked for contradiction: `conflicts` detects only rows with
  the same message id and timestamp. The exit reports what it did; deciding
  whether the evidence suffices belongs to the recall process of section 1,
  inside the server, and is not delegated to the caller through these fields.
- The response is compact by default. Measured with an answer reader, a search
  that did what it was asked spent about 500 characters restating its policy,
  bounds and pool counts, where the rows themselves cost what recall's rows cost;
  that envelope is now stated only when it has something to say (the count and
  budget rules above; `bounds` when a bound dropped rows, was reached or was
  lowered by the library ceiling; `reconstruction.excluded_without_provenance`
  when rows were excluded). Since 2.6.4 the same rule holds inside the items:
  `independence_reason` when it is `singleton`, a claim's `why` when it is
  `seed`, `quote_basis` and `content_truncated` (which `content_len` already
  implies) are left to the trace. On the private real-use pack's development
  questions they were about 9% of a response.
- An item whose node quote was cut carries `expand`, the argument `get_contents`
  takes to return the rest of that node. A node is several times a quote and a
  record is many times a node, so the smallest next read is handed over ready to
  use: the node first, its neighbours next, the whole record last.
- `trace=true` adds `reconstruction` (the policy version, candidate count, cluster
  count, selected count and rows excluded for missing provenance),
  candidate refs and cluster membership, without full text, and `node_order`:
  for each record quoted by node, its best few node indices, best first. That
  is an order, not a confidence, and it stays in the trace until an
  answer-reader evaluation shows a reader uses it. A caller can tell
  whether count limited the output or retrieval supplied too few candidates.
- `gate_fallback` is preserved even when the requested count is filled.
  An explicit zero count returns no items and states `count_zero`.
- Retrieval `advisory`, `update` and `suggestion` notices survive reconstruction,
  including empty results, so consuming a per-session notice also delivers it.
- `bounds.top_k` records the requested candidate bound. If the library ceiling
  reduces it, `bounds.effective_top_k` records the applied bound, including on
  an empty result. A shortfall describes
  the retrieved pool; it does not establish that the whole corpus was exhausted.
- Authenticated use requires the same per-agent read grant as `recall`.

The call-level count defaults to ten items from 2.6.0, with an optional
operator-forced override. Neither is a fill target: requesting or forcing five
returns two when only two valid items are available. The maximum of ten
remains experimental; neither value claims an empirically optimal
answer-quality/payload tradeoff. Qualification includes
real-write conversation fixtures and a count replay over retained session
rankings; that replay does not substitute for an answer-reader evaluation or
production-depth retrieval. See the reconstruction qualification record in
`benchmarks/measurements/`.

## 8. Recall Quality Engineering

A recall that came back wrong used to be investigated by reading logs,
guessing, changing a setting and re-running a whole benchmark. This line makes
recall failure an engineering object: observable, classifiable, replayable,
and fixable by the smallest change that addresses the cause.

**The pipeline, and where it fails.**

```text
capture / representation
    ↓
candidate generation
    ↓
ranking / fusion / filtering
    ↓
evidence selection / reconstruction
    ↓
agent consumption / task outcome
```

Each stage has its own way of losing an answer, and the failures already
found on the 2.5 baseline are spread across all of them: a scan window
mistaken for a response limit made old memories structurally invisible; rows
without a cosine outranked rows with one; a scoring change restored a stale
calibration; a single random draw swung the fused gate; undated rows were
treated as newest; a timestamp fix triggered a different penalty. None of
those was a tuning problem. Each was an interaction between mechanisms, and
the point of this section is that the next one is found by looking at the
stage, not by guessing.

**The recall trace.** A recall can produce, on request, a trace sufficient to
replay it: the query as normalised and the policy version; the isolation
scope; the requested and effective counts and the internal candidate counts;
the candidates per arm with their ranks and scores before and after fusion;
per-candidate contributions and the reason for every exclusion; the evidence
selected and rejected and each piece's contribution; the index generation,
embedding model, configuration hash and per-stage latency; and, for the
recall process, every stage of the loop as section 1 describes. A trace that
leaves the machine does not carry raw queries, memories or embeddings — the
diagnostic-capsule work under [PPDC](#11-what-this-page-does-not-decide)
defines what may.

**The failure taxonomy.** Every investigated failure gets one code:

| Code | Meaning |
| --- | --- |
| `CAPTURE_MISS` | the information was never stored |
| `REPRESENTATION_MISS` | stored, but not in a searchable form |
| `CANDIDATE_MISS` | the answer never entered any arm's candidates |
| `RANKING_MISS` | a candidate, but ranked below the return cut |
| `FILTER_DROP` | removed by a filter, threshold or budget |
| `EVIDENCE_NOISE` | buried by evidence that should not have been selected |
| `RECONSTRUCTION_LOSS` | lost while bundling or structuring |
| `RECONSTRUCTION_UNSUPPORTED` | content appeared that no evidence supports |
| `STALE_CONFLICT` | old or contradicted information won |
| `AGENT_MISUSE` | the right memory came back and the agent misused it |
| `SYSTEM_DEGRADED` | a fault, timeout or misconfiguration lowered quality |
| `UNATTRIBUTED` | not yet attributable |

The recall process adds its own: `INTENT_MISLEADING`, `WINDOW_TOO_NARROW`,
`WINDOW_TOO_WIDE`, `WIDENING_PREMATURE`, `WIDENING_INSUFFICIENT`,
`PRIOR_DOMINANCE`, `PRIOR_IGNORED`, `INTENT_NORMALIZATION_ERROR`. Because the loop's policy is deterministic, these can be assigned mechanically,
by replaying the trace with one thing changed. `UNATTRIBUTED` is reported, not
hidden: the rate at which failures can be attributed is itself a metric of this
section.

**Counterfactual replay.** Take a failed recall and change one condition:
raise the depth; lift a threshold; run one arm alone; change a fusion weight;
return the raw evidence instead of the reconstruction; widen the budget;
disable a cue; substitute the embedding; run the 2.5 code; hand the answer
model the oracle evidence. Whenever the saved candidate pool suffices, these
run locally in bulk without an embedding or a model; when a stage must be
re-executed, only the stages after the suspected cause are.

**The improvement loop.** A failure is detected (by a benchmark or by a
production report); the trace is analysed and a code assigned; similar
failures are clustered by mechanism; a hypothesis is tested by replay; a
candidate fix is tried in isolation; it is confirmed on the failure slice, then
on a frozen holdout and the full benchmark; its cost in tokens, latency, memory
and provenance fidelity is checked; and a human promotes it as a versioned
change. The isolated experiment is automated; the promotion is not.

Three data sets are kept apart so that the loop cannot overfit the public
benchmark: a development set for attribution and search, a validation set for
choosing among fixes, and a frozen holdout that is not opened until the final
decision. Cross-benchmark checks and privacy-preserving replay of
production-like cases sit alongside them.

**The auditor profile.** The attribution above is a *profile* of the
[SuperAuditor standard](SUPERAUDITOR_STANDARD.md). The standard fixes the shape
of a finding, its severity and its delivery, and says nothing about what is
detected. The profile fixes the trace, the taxonomy, the evidence for a cause,
and the replay outcome. The layering is deliberate. The core stays
small and general, the profile carries everything recall-specific, and a
second memory system could implement the profile without adopting this
server's internals. The profile is written once its second implementation
exists, as the standard itself was. Its schema is published ahead of it,
because section 10 asks for it: the [recall trace](schemas/recall-trace-v2.schema.json)
fixes the part of a `trace_version` 2 trace that an audit reads, and the
[failure-attribution record](schemas/recall-failure-attribution-v1.schema.json)
fixes one audited failure — its code from the taxonomy above, the evidence the
auditor had for it, the trace it was read from (by digest), the reason when it
stays unattributed, and the replay's outcome.
`benchmarks/recall_trace_confirm.py` writes its verdicts in that form.

## 9. How the line is measured

Every claim on this page is a measurement waiting to happen, and the
measurements share one rule: **the 2.5 baseline is frozen, and 2.6 is measured
against it.** Same corpus, queries, embedding, answer model, hardware and token
budget. Compared per task, per query type, per language, per memory scale and
per failure slice, not only in aggregate; regressions and trade-offs
published beside improvements.

**Retrieval quality** is measured on the twenty-two-task benchmark the record
was built on, with the truncation layers off and the full ranking regime, as
the [benchmark harness](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/README.md)
documents. Adaptive fusion (section 5) and the prior function (section 3) are
judged here. A benchmark's `k` and this server's response count are different
variables and are never conflated.

**The recall process** (sections 1–2) is judged by a pre-registered claim:
*with the cue a question states, the evidence rises in what recall returns,
against the same call without a cue and against asking for as many more rows
without one*. The second comparison is part of the claim because the time cue
may hold places beyond the count ([the recall process design](RECALL_PROCESS_DESIGN.md#211-seats-for-rows-the-count-cut-and-a-cue-arm-of-its-own-depth-cued-v03)):
a gain that as many uncued rows also give is not the loop's. The loop spends
none of the agent's tokens; the rows it adds are reported beside the result.
The instrument is a set of questions that depend on time — the LMEB TMD task,
dated conversations stored one turn per record — with each cue extracted from
the question text and date alone. The arms are no cue, the extracted cue, as
many rows without a cue, a moved (wrong) cue and a partly right one.
Contradictory cues are not an arm: the time cue takes one period per call. The
expected shape is that a correct cue improves on both references, a partly
right one improves less, a wrong one costs little, and no cue is identical to
today. The first run under this rule met it
(`benchmarks/measurements/results-tmd-time-cue.md`); on LongMemEval, whose
conversations span a median of ten days, the previous policy did not
(`benchmarks/measurements/results-longmemeval-time-cue.md`).
If the loop does not move the evidence under those conditions, the loop is
decoration and is not shipped.

**The exit** (section 7) is judged by a `count` sweep — 1, 2, 4, up to the
maximum — crossed with a payload-budget sweep, reading answer quality and
evidence quality separately against payload tokens and latency. The sweep
runs on a corpus where bundling actually occurs — turns stored as rows with
their session dates and speaker roles — and reports the share of items with
more than one claim: on a corpus where every item is one row, the sweep
measures ranked rows, not reconstruction. The exit is also judged by seven
ablation arms that separate retrieval failure from evidence-selection failure
from reconstruction failure from agent-reasoning failure: the 2.5 flat recall; 2.6 retrieval alone; evidence
selection without reconstruction; reconstruction at `count = 1`; the sweep;
the answer model given oracle evidence; the answer model given raw evidence
instead of the reconstruction. Mutations that must fail before the exit is
called done: the default changed from ten to nine; the minimum with the maximum
removed; the forced and requested priorities swapped; the candidate limit
re-coupled to the count; deduplication disabled; provenance dropped; the
returned count always reported as the effective count; excerpts allocated
before every head is placed; an excerpt taken from outside its item; the
allocation sequence re-ordered by the budget.

**The exit's parts** are judged one at a time by ablation, under a rule
registered before the questions are drawn: each part is turned off in
`mode: "pro"` at the same cap, and the measure is the share of questions
whose evidence records were all quoted, counted without a reader. On 2.6.16
the block arm and the evidence allocation each contributed, and the block
arm's reach alone, an exploratory arm, did not show a contribution
(`benchmarks/measurements/results-block-evidence-ablation.md`). Two parts are
not tested, because neither can be turned off: bundling rows into items, and
quoting from overflow nodes.

**Tokens** are measured as the [project direction](roadmap.md) defines them:
recall payload tokens, downstream input tokens, end-to-end memory tokens,
amortised write tokens, and tokens per correct answer. They are reported with
cached and uncached, input and output, and memory-attributable and total agent
tokens kept apart. Reducing a count is not a token-efficiency claim.

**Scale** is measured at 1K, 10K, 100K and 1M rows, with quality, tokens,
latency and peak memory read together; the metric is the slope of degradation,
not the largest number reached.

No new instrument is built for any of this. The benchmark harness, the
embedding cache and the scan-window instrument already exist, and every
measurement above runs on them.

## 10. What "done" means

The line closes when all of the following hold, in this order of importance:

1. **The recall process and Cued Recall ship behind a gate, off by default,
   byte-identical at the default**, and the pre-registered claim in section 9
   has been shown under its registered rule.
2. **The final re-sort has been decided** (section 3), the priced far vote and
   the recency prior are one mechanism, and the benchmark record has been
   re-taken under the production regime.
3. **Depth and count are separated** (section 4) with the coupling invariant
   under test.
4. **Reconstructive Recall exists as a tool** with the count contract, the
   role vocabulary, the nine invariants of section 7 and the mutations of
   section 9, and its default count and payload budget are stated with how
   each was chosen.
5. **Adaptive fusion beats the raw embedding on both models** on the same
   benchmark, or the section records why it did not and what replaces it.
6. **Every failure on the benchmark has a code and a replayable trace**, the
   unattributed rate is reported, every failure that stays unattributed says
   why it cannot be attributed, and the auditor profile's schema is published.
7. **The accuracy–token–latency–memory frontier has moved** relative to 2.5,
   with the per-slice regressions disclosed.
8. **The open quality debt of the 2.5 baseline** — a query-relative score used
   as an absolute gate, an unnormalised embedding backend against a calibrated
   scale, mixed-offset timestamps in a text comparison, the `limit` coupling,
   the missing comprehensive baseline — is each fixed, rejected with reasons,
   or carried forward with reasons.

Condition 6 first asked that the unattributed rate be falling. Measured on
the line's own LongMemEval-S run, the failures that stayed unattributed were
the questions whose benchmark data marks no answer turn, a floor no tool that
reads the data can lower, and teaching the tool four more codes left the rate
where it was ([results](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/measurements/results-failure-attribution-2611.md)).
A falling rate would have been reachable only by changing the benchmark, so the
condition asks for the reason behind each remaining failure instead.

Condition 4 first asked that the default count and payload budget be chosen
by the sweep of section 9. Its count half ran: on LongMemEval-S's 500
questions, under a rule registered before any answer call, 8 items held
accuracy at 19% fewer context tokens and 4 items fell 4.60 points
([results](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/measurements/results-omnimemeval-lme-count-curve.md)).
It did not move the default of ten, which is kept as a contract choice. Its
budget half was not run. The default budget is set, not measured: 4,000
characters, or the window's head quotes summed when that is more, which at the
default count is 6,000, so every item's head fits. The measured bound on what
a caller reads is the token cap of `mode` instead, whose Lite and Pro caps were
judged against rules registered before the test questions ran
([results](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/measurements/results-omnimemeval-lme-2_6_9.md)).
So the condition asks that each default be stated with how it was chosen.

Two things are **not** completion conditions, on purpose. The Go index
service belongs to the runtime axis of the [roadmap](roadmap.md#the-runtime-and-scale-ladder):
it triggers at a corpus size, not at a version, and tying it to this line
would let either hold the other hostage. And the associative layer's
default-on flip belongs to its own A/B run, not to the line's closing.

## 11. What this page does not decide

- **Version numbers and dates.** The [roadmap](roadmap.md) places 2.6 among
  the lines; the release notes say what shipped.
- **Implementation order.** Dependencies are stated where they bind (the
  re-sort decision before any prior; depth separation before the exit); the
  order within them is the work's.
- **The scoring semantics themselves** — the fusion formula, the prior's
  curve, the tie-break order — which are fixed by measurement in their own
  design records as they are settled.
- **The standards this line consumes.** The
  [SuperAuditor standard](SUPERAUDITOR_STANDARD.md) is published; an open
  benchmark for cognitive efficiency (resource-normalised, vendor-neutral,
  Pareto-ranked) and a privacy-preserving diagnostic capsule (**PPDC** —
  *raw data stays local, diagnosis travels*) are drafts and will be published
  as their own pages when they leave discussion.
- **The lines after this one.** Memory intelligence — confidence, correction,
  contradiction, forgetting — is 2.7's subject; the recall process is built
  so that those signals can enter the loop as cues when they exist.
