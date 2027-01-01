---
name: cpersona-memory
description: >-
  How to use CPersona's memory well in daily work, once its MCP tools are
  connected: what to recall, store and archive, and when. Use this skill when
  CPersona tools are available and the user asks to remember something or what
  was decided before, or the conversation contains a decision, a rule, a
  preference, a bug finding or a session boundary worth recording. Also for
  tuning how strict recall is, for the memory's regular maintenance (health
  check, calibration, backup), and for looking up a CPersona tool or calling it
  from the command line. When the tools are not there or stopped working, and for
  anything about connecting CPersona or bringing memories in, use cpersona-setup
  instead.
---

# CPersona — persistent memory for agents

CPersona is an [MCP](https://modelcontextprotocol.io/) server that gives an agent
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

This skill is for using it **once it is connected**. The `cpersona-setup` skill
does everything else: installing, connecting an app, finding out how it is
connected, repairing it, writing the policy block into the always-loaded file, and
bringing memories in from another system.

---

## When to use this skill

Activate this skill when CPersona MCP tools (`store`, `reconstruct`,
`archive_episode`, …) are connected **and** any of the following is true:

- The user asks you to **remember** something across sessions, or asks about
  something from an earlier one.
- The current turn contains a decision, a standing rule/preference, a
  bug finding, or a session boundary (start/end).
- The user wants recall tuned, the memory checked or backed up, or a tool
  explained.

Load the `cpersona-setup` skill instead when:

- the CPersona tools are **not** connected and the user wants memory, or they were
  there and are missing or refused;
- a `recall` or `reconstruct` response carries an `advisory` field, a `store`
  response comes back `embedded: false`, or the user reports that memory search
  stopped working. When it only got worse and neither of the two signs is there,
  stay here: see "Recall quality knobs" below, `calibrate_threshold` first after the
  memory grew. An `advisory` with `degraded: true` says that search by meaning
  should contribute and does not.
  **Surface it to the user** first, and never serve such a recall in silence;
  the memories are intact, and storing keeps working. One with `degraded: false`
  reports no fault (after 2.7.0b2): it says once that no embedding model is in use.
  Tell the user, and stay here;
- two agents do not find each other's memories;
- the triggers below do not fire in a new session because no policy block is in the
  always-loaded file, or the block there is older than the skill's;
- the user wants memories from another system in CPersona.

---

## Usage

Once connected, follow these triggers **proactively** — do not wait to be asked.
Use the `agent_id` chosen at setup on every call: the policy block or the plugin's
session-start note names it.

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
- **Backup is not `cp`**: the DB runs WAL — use `cpersona backup` (after 2.7.0b2),
  or, with an earlier version,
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

Two commands work on the store itself (after 2.7.0b2):

- `cpersona init` creates a store where there is none. Without `--yes` it creates
  nothing and lists the stores already there. Show the user what it says, and add
  `--yes` only after they agree.
- `cpersona backup [--keep N]` copies the store while it is in use. `--keep` deletes
  older copies, so agree on `N` with the user.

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
running, the command opens the store itself where it has no embedding model, and
leaves nothing running (after 2.7.0b2); with one it starts the service, unless
`--no-service` is given. Either way with the settings the store's clients last ran
it with; the command is refused where those are not noted. `--remote` calls the server at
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

## Key facts

- Schema v21 (auto-migrating) · ~60,944 LOC Python across focused modules · MIT.
- Zero LLM dependency at the storage layer → deterministic, no API cost.
- Single SQLite file → the user owns their memory; back it up with the
  owner-only `.backup` recipe under Operating knowledge (WAL-safe — a plain
  `cp` of a live DB is not).
- Benchmarked on LMEB (22 retrieval tasks, Mean NDCG@10). The measured figures
  and the regime behind them live in the
  [benchmarks](https://cloto-dev.github.io/CPersona/) — cite those rather than a
  number copied here, which is how the previous pair went stale.
