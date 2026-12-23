---
name: cpersona-memory
description: >-
  Give Claude persistent, searchable memory across sessions using the CPersona
  MCP server. Use this skill whenever the user wants Claude to remember things
  between conversations, asks to install or set up CPersona / a memory server,
  or when CPersona tools are available and the conversation contains decisions,
  rules, preferences, or a session boundary worth recording, or when a recall
  comes back degraded or the user says memory search stopped working. Covers
  install, MCP-client configuration, the embedding server, the day-to-day
  store / recall / archive workflow, diagnosing and repairing a degraded
  embedding backend, and persisting the memory policy into the user's
  always-loaded instructions file (CLAUDE.md, AGENTS.md, …) so the triggers
  survive without this skill loaded. Bringing memories over from another
  memory system (ChatGPT, Gemini or Claude memory, MEMORY.md, Obsidian, …) is
  the cpersona-onboarding skill's job.
---

# CPersona — persistent memory for Claude

CPersona is an [MCP](https://modelcontextprotocol.io/) server that gives Claude
persistent memory across sessions. It stores memories in a single local SQLite
file and retrieves them with a 3-layer hybrid search (vector + FTS5 + keyword,
merged by Reciprocal Rank Fusion). It has **zero LLM dependency** — the server
never calls a model, so memory adds no generative API cost and stays out of
your token budget; the calling agent (you) does all summarization. (Embedding
is separate: `EMBEDDING_MODE=api` bills per store and per recall against
`CPERSONA_EMBEDDING_API_URL`. The local `http` mode and `none` cost nothing.)

- Single SQLite file, MIT licensed.
- Works with Claude Code, Claude Desktop, Codex CLI, Cursor, VS Code, and any
  other MCP host.
- Repo: <https://github.com/Cloto-dev/cpersona>

This skill has two jobs: **(1) help the user install and configure CPersona**,
and **(2) use it correctly** once it is connected.

---

## When to use this skill

Activate this skill when any of the following is true:

- The user asks Claude to **remember** something across sessions, or complains
  that Claude forgets context between conversations.
- The user asks to **install / set up / configure** CPersona or "a memory
  server".
- CPersona MCP tools (`store`, `recall`, `archive_episode`, …) are connected
  **and** the current turn contains a decision, a standing rule/preference, a
  bug finding, or a session boundary (start/end).
- A `recall` response carries an `advisory` field, a `store` response comes back
  `embedded: false`, or the user reports that memory search has got worse.

If the user is coming from another memory system and wants those memories in
CPersona, set up here first, then use the `cpersona-onboarding` skill for the
move.

If CPersona tools are **not** connected and the user wants memory, go to
**Setup**. If they are connected, go to **Usage** — or to **When recall is
degraded** if a signal in the last bullet is what brought you here.

---

## Setup

CPersona is a Python MCP server. Installing it has two parts: the **memory
server** and an **embedding server** (it powers the vector-search layer).
Propose both. Running without an embedding backend is a fallback the user
chooses — CPersona then serves FTS5 + keyword only. Do not leave the
embedding server out on your own.

**Prerequisites:** Python 3.11+ (Git only for from-source installs). No Python
on the machine? Install [uv](https://docs.astral.sh/uv/) first — `uvx` and
`uv tool install` fetch a suitable interpreter on their own, without touching
the system.

### 1. Install CPersona

The one-command path (needs [uv](https://docs.astral.sh/uv/)):

```bash
uvx cpersona          # run directly
# or: pip install cpersona  (then the `cpersona` command is on PATH)
```

From source (development): `git clone https://github.com/Cloto-dev/cpersona.git`,
`cd cpersona`, `python -m venv .venv && source .venv/bin/activate`,
`pip install .`, run with `python -m cpersona`.

### 2. Install the embedding server

CPersona can run the reference server itself, with no setting and no process to
keep alive. It needs the `cembedding` package, in a release that has the local
service, installed beside cpersona (`uvx --with "cembedding[onnx]" cpersona` in the
client's entry, with no `EMBEDDING_*` lines), and the user's agreement to the model:
`cpersona embedding install` fetches about 0.6 GB, so ask the user before you run it.
Where CPersona was already in use, change every client's entry, restart the clients and
run `cpersona service stop` once: a running CPersona service keeps the environment it
was started from.
`GET /api/v1/state` and the `advisory` say what is missing. Otherwise the user runs
a server:

CPersona is embedding-server-agnostic — it talks to any HTTP endpoint that
implements `POST /embed` → `{ "embeddings": [[float,…],…], "dimensions": int }`.
The reference server is [CEmbedding](https://github.com/Cloto-dev/CEmbedding)
(MIT), which runs `bge-m3` on-device (CPU), MIT-licensed and multilingual — the
model CPersona recommends (the earlier recommendation, `jina-v5-nano`, is licensed
for non-commercial use only):

```bash
# one-time model fetch into ./data/models (run both commands from the same directory)
uvx --from "cembedding[onnx]" cembedding-download-model --model bge-m3
EMBEDDING_PROVIDER=onnx_bge_m3 uvx --from "cembedding[onnx]" cembedding   # serves http://127.0.0.1:8401/embed
```

Or install it onto your PATH with `pip install "cembedding[onnx]"`, then run
`cembedding-download-model --model bge-m3` and
`EMBEDDING_PROVIDER=onnx_bge_m3 cembedding`. From source: `git clone
https://github.com/Cloto-dev/CEmbedding.git`, `cd CEmbedding`,
`pip install ".[onnx]"`, then `cembedding-download-model --model bge-m3`
and `EMBEDDING_PROVIDER=onnx_bge_m3 python -m cembedding` — the download
and the provider are not optional here any more than in the recipe above; a
server started without them serves a different backend than the one just
downloaded.

**Keep its stdin open.** The reference server runs an MCP session on stdio and
serves `/embed` from a background task, so its lifetime is bound to stdin.
Started with stdin closed — `nohup … </dev/null`, a service manager, or your
own background shell — it binds the port and exits within the same second with
status 0, leaving CPersona pointed at a URL nothing answers. Hold the pipe:
`sleep infinity | cembedding` (with the same `EMBEDDING_PROVIDER` as above).
In an interactive terminal the terminal already does this. `uvx` runs the
package out of uv's cache; for a server that has to come back after a reboot,
`uv tool install "cembedding[onnx]"` gives a persistent install with
`cembedding` on PATH.

> CEmbedding is the reference and recommended backend; any other server
> satisfying the contract above is equally supported and equally recommended.
>
> Without an embedding server, set `EMBEDDING_MODE=none`. That configuration is
> supported as a fallback but is not recommended for normal operation: vector
> search (the strongest retrieval layer) is disabled and recall falls back to
> FTS5 + keyword. CPersona v2.4.33+ will *tell* you when it is running degraded
> (see Troubleshooting) instead of silently serving reduced recall.

### 3. Register with the MCP client

Pick an absolute `CPERSONA_DB_PATH` (e.g. `/home/you/.claude/cpersona.db`, with
your own home directory). Write it out in full: `~` and `$HOME` are not
expanded, because the client starts the server without a shell, and the
server would create a literal `~` directory under whatever directory the
client was started in.

**Claude Code:**

```bash
claude mcp add-json cpersona '{"type":"stdio","command":"uvx","args":["cpersona"],"env":{"CPERSONA_DB_PATH":"/absolute/path/cpersona.db","EMBEDDING_MODE":"http","EMBEDDING_HTTP_URL":"http://127.0.0.1:8401/embed"}}' -s user
```

**Every other client** (Claude Desktop, Codex CLI, Cursor, VS Code, any MCP
host) — the per-client entries live in one place,
[Getting Started §3](https://cloto-dev.github.io/CPersona/getting-started/#3-register-cpersona-with-your-mcp-client),
and this skill does not repeat them. The shape is always the same triple:
command `uvx`, args `["cpersona"]`, and the `env` above; only the file and the
key names differ.

> **The user chose to run without an embedding server?** Set
> `EMBEDDING_MODE=none` and drop the URL — recall runs on FTS5 +
> keyword and reports when degraded.
> **From source:** use `"command": "python", "args": ["-m", "cpersona"]` with the
> venv's python. **ClotoCore users:** install from the in-app marketplace
> ([ClotoHub](https://hub.cloto.dev)) instead.

**Choose the `agent_id` now** — one stable id for this user and client (e.g.
`"claude-code"`, `"claude-desktop"`), reused on every call from here on. Recall
is scoped to an exact `agent_id`: a later session that guesses a different one
gets an empty result, not an error. With the cpersona plugin installed, its
session-start note already names one: the plugin's `agent_id` option, else
`CPERSONA_AGENT_ID`, else `default`. Keep that one, or, if the user wants
another, set it there as well (`/config` in Claude Code, `CPERSONA_AGENT_ID`
for Codex) so the notes and the policy block below name the same id.

After restarting the client, confirm the `cpersona` server is connected, then
`store` a fact under that `agent_id` and `recall` it **from a new session** —
a recall inside the session that stored it proves nothing about persistence.

### 4. Persist the policy into the always-loaded file (recommended)

This skill only loads when a conversation happens to activate it — but the
memory triggers below must fire in **every** session. The client's always-loaded
instructions file — `CLAUDE.md` here; `AGENTS.md` on Codex and Cursor; the
per-client table is
[Getting Started §5](https://cloto-dev.github.io/CPersona/getting-started/#5-make-the-memory-triggers-fire-in-every-session)
— is loaded deterministically each session, so the final setup step is to
persist a small policy block there. Offer this to the user at the end of setup (and whenever
you notice the triggers are not firing because no policy block exists).

Rules for writing the block (per the
[policy block standard](https://github.com/Cloto-dev/cpersona/blob/master/docs/CLAUDE_MD_POLICY_STANDARD.md)):

- **Ask first.** Show the exact block and get approval before touching the
  user's file. Never write it silently.
- **Default target: the user-level file of the client you are running in**
  (`~/.claude/CLAUDE.md` on Claude Code; memory is cross-project
  infrastructure). Offer the project-level file if the user wants memory rules
  scoped to one project.
- **Replace, don't duplicate.** If a `BEGIN cpersona-policy` marker already
  exists in the file, replace everything between the markers (this is also
  how an older `vN` block gets upgraded — with consent). Never touch content
  outside the markers.
- Substitute `<AGENT_ID>` with the stable id chosen above before writing.
- The block's last rule pairs this store with a client memory file that loads
  every session. Offer it only if the client HAS one; the shape, the join
  check that keeps the two in step, and why moving an existing corpus is not
  a setup step are in
  [always-loaded-index.md](references/always-loaded-index.md).

The block (keep it verbatim apart from the substitution — it is budgeted at
40 lines because that file costs context in every session, and every line
is chosen to change behavior the agent would *not* show by default):

```markdown
<!-- BEGIN cpersona-policy v6 (managed by the cpersona-memory skill; re-run the skill to update) -->
## CPersona memory policy

Use the CPersona MCP tools proactively with `agent_id="<AGENT_ID>"` — never wait to be asked. A tool
your list does not show is an operation of `read_ops`, `write_ops` or `destructive_ops`, same name.

**Session start** → `reconstruct(agent_id, query="<opening-topic keywords>")` before the first
substantive action; with no topic yet, `query=""` returns the latest memories, newest first.
`deep=true` when the first pass comes back thin. Skip only for trivial one-shot questions.

**Answering from memory** → `reconstruct(agent_id, query)`, not `recall`: 10 items by default, each
quoting the rows behind it, at fewer reader tokens per correct answer. Read an item to judge it.

**Decisions, rules, preferences, bug findings** → `store` immediately. Fire on phrases like
"let's go with X", "from now on always Y", "remember that…", "approved", "that's a bug".
Lock must-never-lose rules: `lock: true` on the `store` where it offers one, else `lock_memory`.
After a successful `git commit`, `store` a one-line record: hash, what changed, why.

**Changing an existing rule** → `update_memory`, never delete + store. If the memory is locked:
`unlock_memory` → `update_memory` → `lock_memory`.

**Session end** — fire on closing phrases ("that's all for today", "wrap it up", "good night") →
first `store` + lock any unsaved decisions, then `archive_episode(agent_id, history=<the REAL
turns>, summary=…, keywords=…, resolved=…)`, computing `summary` and `keywords` yourself.

**"Don't save this" / benchmark sessions** → `pause_persistence(ttl_seconds=1800)`;
`resume_persistence()` (or TTL expiry) restores. Reads still answer, minus the writes inside them.

**Degraded mode** — if a `reconstruct` or `recall` response carries an `advisory` field, surface it
to the user and follow its runbook. Never quietly serve keyword-only recall.

**Quality** — recall feels off → `set_recall_precision` (strict/balanced/lenient), the one policy
knob; after large corpus changes `calibrate_threshold(agent_id)`; monthly `check_health(agent_id, fix=true)`.

**If this client keeps a memory file that loads every session** (Claude Code's `MEMORY.md`), use it
as the deterministic index over this store: one line per memory — `- <slug> — <the sentence that
changes behaviour>` — with the body stored here under the id `memory-index:<slug>` and content
starting `[<slug>]`, so a line tells you what to `recall`. Its size cap fails **silently** when
exceeded, so consolidate at 80%. Never migrate existing memories into this store without asking.

Details, setup, and troubleshooting: the `cpersona-memory` skill.
<!-- END cpersona-policy -->
```

### 5. Done means

Setup is finished when all of these hold — report each one to the user rather
than a general "it works":

- The MCP client lists `cpersona` as connected, and `CPERSONA_DB_PATH` is an
  absolute path you can name.
- `check_health` reports no critical issue.
- A `store` came back `embedded: true` — or the user chose to run without an
  embedding server after you said what that costs (a memory phrased
  differently from the question can be missed). Having told them is not
  enough: without their choice, step 2 is not finished.
- A **new** session recalled what an earlier session stored.
- The policy block from step 4 is in the always-loaded file with the chosen
  `agent_id` — or the user declined it, and knows that without it the next
  session has no way to learn which `agent_id` to use.

Then ask whether the user keeps memories in another system (a chat
assistant's memory, a `MEMORY.md`, an Obsidian vault, another memory server).
If they do, the `cpersona-onboarding` skill brings them over.

---

## Usage

Once connected, follow these triggers **proactively** — do not wait to be asked.
Use the `agent_id` chosen at setup (step 3) on every call.

Your tool list is one of two. A store created by a recent server shows six tools
(`store`, `reconstruct`, `get_contents`, `archive_episode`, `update_memory`,
`delete_memory`) and three gateways; every other tool this skill names is then an
operation of a gateway under the same name — `read_ops(op="list_memories",
args={...})`, `write_ops(op="lock_memory", args={...})` — and `read_ops(op="describe",
args={"op": "<name>"})` returns its full description. A store that was already in
use shows every tool directly. `CPERSONA_TOOL_SURFACE` (`default` / `full`) in the
client's MCP entry chooses; do not change it unless the user asks.

### Mandatory triggers

1. **Session start** → `reconstruct(agent_id, query="<keywords from the user's
   opening topic, or ''>")` before the first substantive action, so you start
   with relevant past context; an empty query returns the latest memories,
   newest first. Use `recall_with_context` instead when you already hold
   conversation history (it de-dupes and merges automatically).
   Use `deep=true` when the first pass comes back thin: it halves the
   quality gate, so weaker matches are admitted. It does not widen the
   scan window (`CPERSONA_MAX_MEMORIES`).
   *Skip for trivial one-shot questions.*

2. **A decision / rule / preference / bug finding** → `store` it immediately.
   Fire on phrases like "let's go with X", "from now on always Y", "remember
   that …", "that's a bug". Lock must-not-lose rules: `lock: true` on the
   `store` where it offers one, else `lock_memory`.

3. **Updating an existing rule** → use `update_memory` (not delete + store). If
   it's locked: `unlock_memory` → `update_memory` → `lock_memory`.

4. **Session end** → `archive_episode(agent_id, history=<the real turns>,
   summary=…, keywords=…, resolved=true|false)`. Pre-compute `summary` and
   `keywords` yourself so the server stores synchronously (it never calls an LLM).
   Pass the **real** conversation history, not an empty array — it sets the
   episode's start and end times from the turns' timestamps. It does not reach
   the embedding, which comes from `summary` alone. Set `resolved=true` for
   finished topics to decay them out of future recalls — effective only with
   `CPERSONA_CONFIDENCE_ENABLED=true` and `CPERSONA_CONFIDENCE_ORDERING=legacy`.
   Under the default `fusion` ordering it lowers only the `confidence` value
   shown beside each row, not which rows return or their order.

5. **Benchmarking / throwaway / "don't save this" sessions** →
   `pause_persistence(ttl_seconds=1800)` turns all writes into no-ops for a TTL
   window; `resume_persistence()` (or TTL expiry) restores. Reads still answer,
   except that `recall` withholds its `recall_count` / `last_recalled_at` bump
   and `check_health` / `deep_check` drop to `fix=false`.

### Recall quality knobs

- **Return order is part of the contract: the LAST element is the best
  match.** Results come back in ascending score order so the strongest memory
  sits at the end of the injected context (LLMs attend most to the tail). If
  you ever score or evaluate recall output, index from the tail.
  (`recall_with_context` differs: it returns a chronological merge.)
- **`CPERSONA_RECALL_MODE`** — `rrf` (default, rank-only fusion, robust) /
  `rsf` (relative-score fusion; **recommended for Japanese / CJK or
  topic-drift-prone** corpora, where keyword score magnitude is the
  discriminating signal RRF flattens) / `cascade` (legacy sequential).
  It decides the order you see whether confidence is on or off (from
  2.6.0a7; under `CPERSONA_CONFIDENCE_ORDERING=legacy`, confidence re-sorts
  the result and the mode only changes what is considered).
- **`set_recall_precision(agent_id, precision)`** — `strict` (fewer wrong hits,
  more misses) / `balanced` (default) / `lenient`. Read it back with
  `get_recall_precision`. The threshold curve is auto-calibrated; this is the
  one policy choice.
- **`calibrate_threshold(agent_id)`** — re-tune the vector threshold from the
  corpus (no labels needed) after the corpus changes a lot or recall feels off.
  The calibration is fingerprinted to the scoring function and to the embedding
  dimension; after an upgrade that changes either, the server recalibrates
  itself at first boot (v2.5.2).
- **`gate_fallback: true`** on a recall response (absent otherwise, v2.5.2) —
  every candidate fell below the quality gate and the below-gate lexical
  matches were returned instead of an empty result. Treat them as
  low-confidence: likely for identifier/hash lookups whose exact match is
  semantically distant from the query. The rescue runs only with
  `CPERSONA_CONFIDENCE_ENABLED=true` and `CPERSONA_CONFIDENCE_ORDERING=legacy`;
  under any other configuration an all-below-gate recall returns nothing.

### Reading past context with `reconstruct`

`recall` returns rows; `reconstruct` returns **items** — the rows that belong
together (versions of one record, one conversational burst, an episode and what
it covers) bundled, each quoted verbatim with the rows behind it in `claims`.

- **Use it at session start and whenever you go back for context.** `count`
  caps the items returned and nothing else: the search depth (`top_k`, 20 by
  default) does not shrink with it, whereas `recall`'s `limit` is also each
  retriever's depth. `recall` is for a call that needs `exclude_contents` or
  the raw rows.
- **No score comes back.** An item being returned is not evidence that it is
  relevant: with `count=3`, two unrelated items is a normal answer. Read them.
- **Read further smallest first.** A cut quote from a long record carries
  `expand` — pass it to `get_contents` as it is — then the neighbours of a
  quote that carries a `node` or `block` index (`{ref, node: [i-1, i+1]}`, or
  the same with `block`), then the bare ref (the whole record) last.
- **Fields that read wrong at first sight.** `node.span` is the range the quote
  covers, which is the whole node only when the quote was not cut; the
  record's length is `content_len`.
  `node_unavailable: no_nodes` on a record that fits one embedding window is
  normal — there is nothing to split. `bounds.reached: ["top_k"]` on a store of
  thousands means the search used its depth, not that something is missing.
- **After upgrading to 2.6.0a3 or later**, records stored earlier have no
  nodes, so a long one is quoted from its start. Build them with
  `check_health(agent_id, checks=["missing_nodes"], fix=true)`, once per
  `agent_id` (an empty one needs write access to every agent when permissions
  are configured), repeated until the finding disappears — a run builds at most
  50 records. `count: null` in that finding means the embedding server predates
  the token report (CEmbedding 0.8.0): upgrade it; null is not zero.
- **Block reach, when the deployment turned block construction on**:
  `check_health(agent_id, checks=["missing_blocks"], fix=true)` reports records
  that should hold blocks and do not, and builds up to 50 per run. After
  upgrading from 2.6.0a5 every existing block set lacks its re-rank vector and
  is rebuilt; the background sweep does this anyway, and the check shows how far
  it has got. With block construction off the check stays silent.

### Associative memory

Entities with aliases, and relations between them, that **you declare** — the
server extracts nothing and infers nothing. Declare with `associations` on
`store` (the stored memory becomes the evidence) or with `declare_associations`
afterwards.

- **Declare when a memory names something you will ask about by another name
  or through something else**: a product and its code name, a project and who
  owns it. `{"entities": [{"name": "MizEye", "aliases": ["ミズアイ"]}],
  "relations": [{"subject": "Kirari", "predicate": "maintains", "object": "MizEye"}]}`.
- **Only `reconstruct` and `traverse` read it.** `recall` is unchanged, and with
  nothing declared so is `reconstruct`. In `reconstruct`, an alias in your query
  adds the entity's other names to the keyword search: a record found that way
  is gated like any keyword match and comes back when it passes, naming the
  entity. A relation between two records bundles them into one item; a relation
  between entities adds records about related entities as evidence inside the
  item (`why: "relation:<predicate>"`, `hops`), never as items of their own, and
  not under a `mode` (use `traverse` there).
- **Relate records with a role word** — `corrects`, `supersedes`, `qualifies`,
  `contradicts`, `supports`, `temporal_predecessor` — with the record that plays
  the role as subject (the correction, the newer version, the support, the
  predecessor), and `reconstruct` labels it as that role.
- **`traverse(entity)`** shows what is declared around a name: aliases,
  relations and the refs that mention each entity. A wrong declaration stays
  until you remove it with `declare_associations(retract=…)`, using the relation
  ids `traverse` returns.

### Memory types

- **Declarative** — individual facts/decisions/rules via `store`.
- **Episodic** — conversation summaries via `archive_episode`.
- **Profile** — accumulated user/project attributes via `update_profile` /
  `get_profile`.
- **Associative** — declared entities, aliases and relations, via
  `associations` on `store` or `declare_associations`.

### Maintenance (low frequency)

- `check_health(agent_id, fix=true)` — deterministic integrity-check registry
  + auto-repair (through the gateways the repairing form is
  `destructive_ops(op="repair_health")`, and `read_ops`'s `check_health` only reads). The tool description states the current check count and which
  findings gate; the verdict is `status` (healthy / degraded / unhealthy).
- `deep_check(agent_id, fix=true)` — semantic quality pass.
- `get_session_findings()` — pull the findings `check_health` computes, whole-database
  and read-only, severity-tagged and capped per kind (`capped_kinds` names what was
  cut). The form to read at the end of a session, before deciding whether to repair.
- `export_memories` / `import_memories` — JSONL portability (idempotent import).
- `merge_memories` — atomically fold one agent's data into another, de-duped.
- `check_update()` — is a newer release of the server itself available, or has
  the running one been withdrawn. The same verdict arrives unasked as an
  `update` key on a `recall` response (once per session): relay its `message`
  and `install.command` to the user. When it carries `release_notes`, open that
  page first and tell the user what its "When you upgrade" section asks of them
  by hand (for example installing or replacing the agent plugin): the running
  server was released before those notes and cannot say it. Never call
  `check_update(apply=true)` without the user's explicit go-ahead — it installs
  software, and the server must be restarted afterwards. It installs only on a
  server started with `CPERSONA_UPDATE_CHECK=apply`; on any other it answers
  `applied: false`, and the user runs `install.command` themselves. Where
  `install.method` is `managed` there is no command, and the `message` names the
  program that updates the server instead.
- A `suggestion` key on a `recall` response (once per session) says the memory
  has grown past what a time cue's search reads, with no coarse index to search
  the rest. Relay its `message` to the user and propose the build. Run its `fix`
  (`check_health(checks=["coarse_index"], fix=true)`) only if the user agrees —
  it rewrites a file that holds every agent's records.

### Operating knowledge (canonical: `docs/`)

One-line versions of the behaviors that are easy to assume wrong. The
canonical, maintained detail lives on the documentation site —
[Behavior Contracts](https://cloto-dev.github.io/CPersona/behavior-contracts/),
the [Operations Runbook](https://cloto-dev.github.io/CPersona/operations/), and
the [Architecture](https://cloto-dev.github.io/CPersona/architecture/) page —
cite those, not this summary, when precision matters. A machine-readable index
of the whole site is at <https://cloto-dev.github.io/CPersona/llms.txt>.

- **No upsert**: re-storing *changed* content under the same `msg_id` is
  silently **skipped**. Change memories with `update_memory` (or delete +
  store). Re-submitting *unchanged* content is harmless by construction.
- **Autocut is inert under `rsf`/`rrf`** (rank-fusion score gaps are not
  relevance breaks) — under the default configuration,
  `set_recall_precision` is the knob that actually moves the gate.
- **Profile rows carry no score**: with confidence scoring off (the default)
  they sort last and get cut by `limit` on a full corpus. Facts that must
  *always* be in context belong in deterministic injection (the always-loaded file), not
  the profile. `lock_memory` protects from loss; it never boosts ranking.
- **Confidence on = a value, not an order** (from 2.6.0a7): with
  `CPERSONA_CONFIDENCE_ENABLED=true` each row carries a `confidence` value, and
  the order and the quality gate still follow the fusion mode.
  `CPERSONA_CONFIDENCE_ORDERING=legacy` restores the old behaviour; run
  `calibrate_threshold` once after switching either way.
- **Backfilling episodes is safe under the defaults**: the episode boundary
  penalty is off unless `CPERSONA_EPISODE_PENALTY_ENABLED=true`. If a deployment
  has turned it on, the penalty keys on the newest episode's timestamp, so
  bulk-importing history penalizes everything older; keep it off for the import.
- **`CPERSONA_MAX_MEMORIES` is the vector scan window, not a cap** — FTS/keyword
  reach the full history regardless. To reach older rows by meaning, set
  `CPERSONA_VECTOR_REACH` above it or set `CPERSONA_FAR_SEATS_ENABLED=true`;
  widening the window costs recall on recent memories.
- **Backup is not `cp`**: the DB runs WAL — use
  `(umask 077; rm -f "$HOME/cpersona-backup.db" && sqlite3 /absolute/path/cpersona.db ".backup '$HOME/cpersona-backup.db'")`
  (or `VACUUM INTO` in the same form) — substitute the path you set as
  `CPERSONA_DB_PATH` in the client config, which is not exported into your
  shell. The copy holds every agent's memories: keep it owner-only at an
  absolute path, never inside the project you are in. Removing an earlier copy
  first puts the snapshot in a new file, which `umask 077` makes owner-only;
  `.backup` into a file already there keeps that file's mode, and anyone who
  holds it open reads the new copy.
  Keep the live DB out of cloud-sync folders.
- **Indexing documents into CPersona?** Use a dedicated `agent_id` and the
  rebuild or content-hash patterns in the runbook — and recalibrate after
  `delete_agent_data` (it drops calibration state too).
- **A recall score cannot say "nothing here"** (rsf scores are relative per
  query): confirm "no such record" with an exact search. To make the agent look
  in memory on every prompt, a Claude Code `UserPromptSubmit` hook is in the
  runbook's "Prompting recall from Claude Code hooks" — on Windows it must read
  and write UTF-8 itself and use an absolute path.

---

## Tool reference

| Group | Tools |
|-------|-------|
| Core read/write | `store`, `declare_associations`, `recall`, `recall_with_context`, `reconstruct`, `traverse`, `get_contents`, `list_memories`, `list_episodes` |
| Episodes / profile | `archive_episode`, `get_profile`, `update_profile` |
| Editing / protection | `update_memory`, `lock_memory`, `unlock_memory`, `delete_memory`, `delete_episode`, `delete_agent_data` |
| Recall tuning | `set_recall_precision`, `get_recall_precision`, `calibrate_threshold` |
| Persistence control | `pause_persistence`, `resume_persistence`, `persistence_status` |
| Portability | `export_memories`, `import_memories`, `merge_memories` |
| Channels / multi-user | `channel` on `store` / `recall`, and `source_id` on `recall` — a write carries its producer in `source.id` (`message.source.id` before 2.6.6). `recall(source_id=…)` matches that one id exactly when the value ends in a letter or digit (`user:1` is not `user:10`), and is a prefix when it ends in any other character (`discord:` covers every id under it) |
| Health | `check_health`, `deep_check`, `get_session_findings`, `get_queue_status` |
| Dashboard | `open_dashboard` — when the person wants to see their memories, open the read-only dashboard and give them the `url` it returns; also tell them `cpersona dashboard` opens it without an agent |
| Server version | `check_update` — is a newer (or a withdrawn) release of the server itself in play; installing one is opt-in and needs a restart |
| Operator context | `get_operating_context` |
| Gateways | `read_ops`, `write_ops`, `destructive_ops` — when the tool list shows only `store`, `reconstruct`, `get_contents`, `archive_episode`, `update_memory`, `delete_memory` and these three, every other tool above is an operation of one of them under the same name: `read_ops(op="list_memories", args={...})`. `read_ops(op="describe", args={"op": "<name>"})` returns an operation's full description and arguments |

Argument details live in each tool's MCP description; the grouped reference
with the contract each tool can surprise you with is
[Tools](https://cloto-dev.github.io/CPersona/tools/).

**Failures** — a tool answers a refused call with `ok: false`. The explanation travels in `error`, except on `store`, which explains a refusal in `reason` alongside `result` (`stored` / `skipped` / `rejected`): a dedup hit or a paused session is a `skipped`, not a failure, while a refusal is a `rejected` carrying `reason`.

Branch on failure, not on the absence of success — two shapes carry no `ok` at all. The outermost MCP dispatch answers an unknown tool name, or an exception escaping a handler, with a bare `{"error": ...}`; that layer is vendored from a library shared with the other Cloto servers, so it is corrected upstream rather than here. And a successful read (`get_contents`, `list_memories`, `list_episodes`, `get_profile`) returns its payload without `ok`. So: `ok: false` means failure, a response carrying `error` means failure whether or not `ok` is there, and a missing `ok` on its own means nothing.

### Calling a tool from the command line

Every tool also runs as a command, under the same name and arguments: for an
agent with no MCP connection to CPersona, or one that would rather not carry
the tool definitions in its context.

```sh
cpersona tools                                  # every tool, with the first sentence of its description
cpersona reconstruct --help                     # one tool's arguments, from its input schema
cpersona reconstruct "what we decided about the release" --agent_id my-agent
cpersona get_contents mem:12 mem:15 --agent_id my-agent
```

The main argument (the query, the content, the refs) may be given without its
name; every other one is `--name value`, and a yes-or-no one `--name` or
`--no-name`. The output is the tool's MCP result as JSON, and the exit code
follows the rule above: 1 when the call failed (`isError`, `ok: false`, or an
`error`), 2 when the tool was not called (a wrong argument, or a store that is
refused or cannot be reached). 1 with no output means that no result came back,
so the tool may have run. `--agent_id` defaults to `CPERSONA_AGENT_ID`
when it is set, except for a destructive tool, which is refused until it is
written out (`--agent_id ""` for every agent, where the tool allows that). The
command reaches the local service of the store `CPERSONA_DB_PATH` names, else of
the only store a CPersona server has opened on this machine. When none is
running it starts one with the settings the store's clients last ran it with,
and is refused where those are not noted. `--remote` calls the server at
`CPERSONA_REMOTE_URL` instead. Locally, each command is a connection of its own,
so a `pause_persistence` carries to the next command only through the same
`session_key`. With `--remote`, always pass `--session_key`: a keyless pause
there lands in the bucket every keyless caller of that server shares, and
silences all of them.

A tool marked destructive runs only with `--yes`: `cpersona tools` marks each
with `[--yes]`, among them the deletes, `merge_memories`, and `check_health`,
`deep_check` and `check_update` even when they only read. Without it the
tool is not called: the command prints what it would have been called with and
exits 2. `--yes` guards against a mistyped command, not against an agent, which
can add it. Permission comes from the host: allow `cpersona` tool by tool, never
the command as a whole, so that reads run without a prompt and a destructive
call is asked about first. In Claude Code, for example, list
`Bash(cpersona reconstruct:*)` under `permissions.allow` and leave
`cpersona delete_memory` out of it. Never allow `check_health`, `deep_check` or
`check_update` by prefix: the same name with `--fix` or `--apply` and `--yes`
repairs the store or installs a release. Allow only the exact reading command,
such as `Bash(cpersona check_health --agent_id my-agent --yes)`.


---

## When recall is degraded

Vector search is the one retrieval layer that lives outside the database, so it
is the one that can fail. CPersona reports that rather than quietly serving
less: a degraded `recall` response carries
`advisory = {degraded, severity, reason, evidence, runbook, advisory_scope}`.
**Surface it to the user** instead of serving keyword-only recall in silence,
and follow its `runbook`.

Two conditions produce it, and they are different conversations:

- **`severity: "hint"`** — no embedding backend is configured (`mode=none`).
  A **supported** configuration, whether chosen deliberately or never set up,
  and **not recommended for normal operation**: recall then matches on shared
  words, so a memory phrased differently from the question can be missed, and
  so can older ones. Say what it costs and offer to connect a backend. Do not
  present it as a fault — nothing is broken.
- **`severity: "fault"`** — a backend *is* configured and stopped answering
  (the process died, the port moved, the model was never downloaded on this
  host, the database was copied to a machine without the server). Raised after
  two consecutive failures, so it is not a blip. `evidence` names the mode, the
  endpoint and the failure and carries no credential — quote it to the user.

Signals for when you are looking rather than being told: `store` responses
carry `embedded`, and `check_health(agent_id, fix=true)` reports
`embedding_backend_unreachable` with that same evidence. `check_health(fix=false)`
does not judge liveness — it may still contact the backend (a probe embed, its
identity, token counts) but reads none of it as liveness — and says so
(`embedding_backend_not_probed`) — a quiet
`fix=false` run is not evidence that the backend is up. A `fix=true` run reports
the same finding when its probe was answered from the client's five-minute embed
cache, because that call never reached the endpoint either; `reason` tells the two
apart. An *unconfigured* backend is deliberately not a health finding; the
advisory owns that state.
`CPERSONA_DEGRADED_ADVISORY=false` silences the report, not the degradation.

**Repairs are proposals.** Starting a process, editing an MCP client config, or
changing an environment variable follows the approval rules you already operate
under: show the exact change, ask, then verify. Nothing decays while you wait —
the memories are intact and writes keep succeeding.

**Full walkthrough — diagnose, explain, propose, repair, verify:**
[`references/embedding-backend-repair.md`](references/embedding-backend-repair.md).
It carries both setup paths (the reference backend and any conforming server),
the causes of a fault in the order worth checking, the verification sequence,
and the backfill for rows written while the backend was down.

### Other symptoms

- **Vector search disabled** — the embedding server is not reachable. Confirm it
  is running at the configured URL and that the mode is `http`. With neither
  configured, CPersona starts its local embedding service itself, and the
  `advisory` says why it cannot, from the second recall on at the latest; do not
  start one by hand.
- **Nothing recalls after moving machines** — the database moved and the
  embedding server did not, or the embedding model/dimension changed. CPersona
  recalibrates on a dimension change; otherwise run `calibrate_threshold`.

---

## Key facts

- Schema v21 (auto-migrating) · ~56,545 LOC Python across focused modules · MIT.
- Zero LLM dependency at the storage layer → deterministic, no API cost.
- Single SQLite file → the user owns their memory; back it up with the
  owner-only `.backup` recipe under Operating knowledge (WAL-safe — a plain
  `cp` of a live DB is not).
- Benchmarked on LMEB (22 retrieval tasks, Mean NDCG@10). The measured figures
  and the regime behind them live in the
  [benchmarks](https://cloto-dev.github.io/CPersona/) — cite those rather than a
  number copied here, which is how the previous pair went stale.
