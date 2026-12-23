# Tools

> **Applies to: CPersona {{ version_line }}.** The authoritative description of every
> argument is the tool's own MCP description: your client reads it, and it
> ships with the version you are running. This page groups **every tool** by
> what you use it for, and links to the contract whenever a tool behaves in a
> way its name does not suggest.

## What a client sees

A store that this version creates shows a client nine tools: the six a session
uses every time (`store`, `reconstruct`, `get_contents`, `archive_episode`,
`update_memory` and `delete_memory`) and three gateways that run every other
tool on this page as an operation.

| Gateway | Runs the operations that | Some of them |
| --- | --- | --- |
| `read_ops` | only read | `recall`, `list_memories`, `check_health`, `traverse` |
| `write_ops` | change settings or state and delete nothing | `lock_memory`, `update_profile`, `pause_persistence` |
| `destructive_ops` | can delete or overwrite records or files, or install software | `delete_agent_data`, `import_memories`, `declare_associations`, `repair_health` |

A gateway call names the operation in `op` and passes the operation's own
arguments in `args`, for example
`read_ops(op="check_health", args={"agent_id": "default"})`.
`read_ops(op="describe", args={"op": "recall"})` returns an operation's full
description and argument schema without running it.

Three tools only read when called bare, and repair or install with one
argument, so the gateways split each of them in two: `check_health` with
`fix=true` is `repair_health`, `deep_check` with `fix=true` is
`repair_deep_check`, and `check_update` with `apply=true` is `apply_update`, all
three under `destructive_ops`. The reading forms under `read_ops` refuse that
argument.

`CPERSONA_TOOL_SURFACE` picks the list. `default` is the nine tools above, and
`full` is every tool under its own name, without the gateways. Unset, the store
decides: by the list its owner chose for it through the local service
([`/api/v1/tool-surface`](LOCAL_SERVICE_DESIGN.md#the-stores-tool-list)), and
without a choice by its age. A store this version creates gets `default`, and a
store that existed before keeps `full`, because instructions written for it call
tools by name and a client cannot call a tool its list does not show. A store on
`full` for that reason says so on a recall once a day, until its owner sets the
variable or chooses a list for the store. A client can set it in the environment
of its own MCP entry, and the relay carries it to the server, so two clients of
one store can see different lists. A client reads the list when it connects, so a
change reaches the next connection; an HTTP server takes a new choice for the
store at its next start.

## Everyday memory

| Tool | What it does |
|---|---|
| `store` | Write one memory. Since 2.6.6 the text goes in `content`; on a connection whose ACL grants write access to exactly one agent, `agent_id` may be omitted (the agent used comes back as `resolved_agent_id`); `source` defaults to the writing agent, and `lock: true` locks the memory in the same call. The `message={content, id, source, timestamp, metadata}` form of earlier versions is still accepted, with its own defaults. A `[Memory from …]` annotation, the stamp early versions put on recalled text, is removed wherever it appears. Branch on `result` — `stored` / `skipped` / `rejected` — not on `ok` ([dedup contract](behavior-contracts.md#5-dedup-semantics-skip-not-upsert)) |
| `recall` | Retrieve memories through the three-layer hybrid search. **The last element is the best match** ([ordering contract](behavior-contracts.md#1-recall-return-order-last-is-best)). With `trace: true` it also returns a record of what each stage kept, dropped and reordered, with references and scores but no stored text ([recall trace](RECALL_PROCESS_DESIGN.md#1-the-recall-trace)). With `time_cue` the caller says when the answer was stored, with a confidence; rows found in that period move up by a bounded number of places and up to three seats (3 / 2 / 1 by confidence) hold records that search found which the answer does not hold, without changing which rows pass the quality gate ([time cue](RECALL_PROCESS_DESIGN.md#2-the-loops-basic-form)) |
| `recall_with_context` | Recall *and* merge with conversation history you pass in, deduplicated. Returns a **chronological** merge, not a score ordering |
| `get_contents` | Expand preview refs (`mem:<id>` / `ep:<id>`) returned by recall into full text ([preview tier design](RECALL_PREVIEW_TIER_DESIGN.md)). A ref can also name part of its record — overflow-tree nodes or a character span — so a `reconstruct` quote expands to its neighbours rather than the whole record |
| `reconstruct` | Assemble **recall items** from the candidate rows a recall produces: select, order and assign roles, never compose. `count` is a ceiling, not a fill target and not a search depth; breadth (`top_k`, `max_hops`, `max_evidence`) is a separate set of bounds ([the exit](RELIABLE_RECALL_2_6.md#7-reconstructive-recall-the-exit)). Declared associations add alias cues to the keyword search, bundle related records and, under `mode: "full"`, add walked evidence inside items ([contract](behavior-contracts.md#11-declared-associations-are-read-by-reconstruct-and-traverse-only)). From 2.7 a call that names no `mode` is answered as `lite`; `mode: "full"` is the response with no cap |
| `archive_episode` | Store a session summary. Also moves the [episode boundary](behavior-contracts.md#3-episode-boundary-penalty), which down-weights earlier records only when `CPERSONA_EPISODE_PENALTY_ENABLED` is on (it is off by default) |
| `update_memory` | Correct the content of an existing memory. Use this, not a re-`store` with the same `msg_id` |
| `declare_associations` | Declare associative memory after the fact — entities with aliases, and subject–predicate–object relations — anchored to a record you name; `retract` removes declarations. `store` takes the same object as `associations`. Stored verbatim and read by `reconstruct` ([associative memory design](ASSOCIATIVE_MEMORY_DESIGN.md)) |
| `organize_folders` | Registered only with `CPERSONA_DECLARED_FOLDERS=true`. Declare folders under a project (create, rename, move, delete when empty) and file each memory or episode into one of them; `store` takes the same folder as `folder`. Folders classify and never narrow: no search reads them ([configuration](configuration.md)) |
| `traverse` | The neighbourhood of a declared entity, as a graph: its aliases, the relations declared on it and on what they reach up to `max_hops`, and the refs of the records that mention each entity. No record text; `limit` bounds entities and refs per entity ([associative memory design](ASSOCIATIVE_MEMORY_DESIGN.md#4-traverse)) |

## Profile and operator context

| Tool | What it does |
|---|---|
| `get_profile` | Read the accumulated user/project profile for an agent |
| `update_profile` | Replace the profile with a summary you computed. CPersona never writes it for you — see [zero LLM dependency](architecture.md#zero-llm-dependency) |
| `get_operating_context` | Read the operator-owned instructions served to every connected client. Read-only over MCP; edited on the filesystem ([design](OPERATING_CONTEXT_DESIGN.md)) |

Profile rows are injected into recall responses but
[carry no score](behavior-contracts.md#7-profile-rows-carry-no-score). That
matters when you tighten `limit`.

## Browsing

| Tool | What it does |
|---|---|
| `list_memories` | Recent memories, newest first — no search, no scoring |
| `list_episodes` | Archived episodes, newest first |
| `get_queue_status` | Depth and retry state of the background task queue |
| `open_dashboard` | Registered under the stdio transport with `CPERSONA_DASHBOARD` on (the default), and over HTTP only with `CPERSONA_DASHBOARD_REMOTE` on too. Under stdio it opens the read-only [dashboard](dashboard.md) for this store on 127.0.0.1 and returns its address for the person; the page adds the store's health from this server's own checks. Over HTTP it returns a new one-time link to the page on this server, showing only the agents the calling client may read; to a client an identity provider signs in, it returns the address of the page's sign-in instead, where the server offers one |

## Protection and deletion

| Tool | What it does |
|---|---|
| `lock_memory` | Refuse edits and deletes on a memory. It is **protection, not a ranking boost** ([contract](behavior-contracts.md#9-lock_memory-protects-it-does-not-boost)) |
| `unlock_memory` | Lift that protection |
| `delete_memory` | Delete one memory. Ownership is enforced **only when `agent_id` is passed** — omit it and the delete is unscoped and can remove another agent's row (rejected while locked either way) |
| `delete_episode` | Delete one episode. Same conditional ownership as `delete_memory` above |
| `delete_agent_data` | Delete **everything** belonging to one agent. It is exposed over the network like any other tool, which is reason enough to set `CPERSONA_AUTH_TOKEN` on the [HTTP transport](configuration.md#remote-http-transport) |

## Retrieval quality

| Tool | What it does |
|---|---|
| `set_recall_precision` | The main gate setting. Sets an agent's precision preference and recalibrates its **post-fusion quality gate** — use this before changing raw thresholds ([tuning order](operations.md#tuning-recall)) |
| `get_recall_precision` | Read the effective precision for an agent |
| `calibrate_threshold` | Re-derive the **vector** threshold from the corpus itself. The default method (`separation`) finds where a null distribution of random pairs separates from same-session positives; `percentile` and `zscore` are the alternatives. No labels needed. Run it after a re-embed or a large import |

## Portability and migration

| Tool | What it does |
|---|---|
| `export_memories` | Write memories, episodes, profiles and the declared associations (entities, aliases, mentions, relations) to JSONL. It is schema-version independent, so it doubles as a logical backup ([backup runbook](operations.md#backup-and-restore)). A `source` or `metadata` value that is not JSON is carried as its own text and restored as it was |
| `import_memories` | Read that JSONL back, with the declared associations pointed at the restored records. Idempotent, though not by one key: memories dedup on `msg_id` **and** on identical content within the project/channel scope, while episodes dedup on an identical summary (they carry no `msg_id`). A line with a value it cannot store is refused and reported in `errors`; the rest of the file is restored. An export written by 2.4.37 or earlier carries no project or channel axis, so its rows are restored into the global pool, and `errors` says how many |
| `merge_memories` | Move or copy one agent's data into another, declared associations included, atomically and with deduplication. The merge is one transaction that every other write waits behind, so a source of more than 50,000 rows is refused; `export_memories` and `import_memories` move a larger agent |

## Health and maintenance

| Tool | What it does |
|---|---|
| `check_health` | Registry-driven check with severity-tagged issues and, with `fix=true`, auto-repair: contamination, duplicates, FTS integrity, embedding-dimension drift, schema objects, stale tasks, invalid data. Some checks are report-only by design, isolation-axis hygiene among them: which spelling of an axis is canonical is for the operator to decide, not for a repair |
| `deep_check` | Semantic data-quality pass: anonymous sources, too-short content, stale profiles, orphaned episodes |
| `get_session_findings` | The same findings, pulled on demand. This is the SuperAuditor pull contract ([standard](SUPERAUDITOR_STANDARD.md)). Whole-database by design (no agent or project filter), read-only, with `capped_kinds` naming every kind that had more than `per_kind_limit` rows. A probe that raised shows up as a finding of kind `check_crashed` rather than failing the call |

`check_health` and `deep_check` are also reachable outside MCP, as
`python -m cpersona.checkup`. That is the form to use in CI. Cadence guidance
is in the [operations runbook](operations.md#maintenance-cadence).

## Server version

| Tool | What it does |
|---|---|
| `check_update` | Whether a newer release of the server itself exists, or whether the release you are running has been **withdrawn** (PyPI yank) — something an installed server can otherwise never learn. The check runs once per process start and is cached for 24h; this tool reads that verdict, `refresh=true` re-fetches, and `apply=true` runs the update (pip and source-checkout installs only) |

`recall` returns the same verdict as an `update` key, once per session and
absent when there is nothing to say. It also appears in `check_health` as an
`update_available` (info) or `version_yanked` (warn) issue. Under an ACL, the
command of a pip or source-checkout install names paths on the server's host,
so these two show it only to a caller with read access to every agent, the
access `check_update` takes; any other caller is told the install method, with
an empty `command`.

Wherever a newer release is offered, the answer carries `release_notes`, the
link to that release's notes, and its `message` asks the agent to read them
before updating. What an upgrade asks of the person by hand, such as installing
or replacing the agent plugin, is written in their *When you upgrade* section,
and the running server was released before them, so it cannot say it itself. A
withdrawn release with nothing newer to offer carries no link.

`recall` carries one more notice of the same kind: `suggestion`, once per
session, when a recall that searches vectors locally has a scope (source filter
included) holding 1,000 or more records with a stored vector past the scan
window, and no coarse index exists for a time cue to search the rest of its
period ([binary coarse search](BINARY_COARSE_SEARCH_DESIGN.md#7-settings)). It
holds a `message` to relay and the `fix` call that builds the index. Building it
needs write access to every agent, so it is the user's decision.

Nothing is ever installed as a side effect. `apply=true` is the only thing
that installs anything, and a **restart is always required** afterwards,
because the process that ran the install is still running the old code.

`apply=true` installs only on a server started with
`CPERSONA_UPDATE_CHECK=apply`. On any other it starts nothing and answers
`applied: false` with that setting named, and the command in `install` is there
for a person to run. Anyone who can call the tool can pass the argument, and an
install replaces the software every agent of the server shares, so whether a
call may do that is the operator's setting and not the caller's argument.
Each step runs in your home directory (the root of the filesystem when there
is none), not in the server's working directory, with `PYTHONSAFEPATH=1`.
When pip is the installer, it is started as `python -P -m pip`: a `pip` in the
folder the server was launched from is never the one that runs.
git and uv are looked up only in the absolute entries of `PATH` and run by the
full path found there: unlike the usual lookup on Windows, the folder the server
was launched from is not searched first.

Two setups are declined, each with a reason. Under `uvx`, the environment is a
cache entry keyed by the launch arguments, so the change belongs in your MCP
client's config (`uvx cpersona@latest`). A source checkout that is **not on a
branch** — a clone checked out at a release tag, which is a normal way to deploy one
— is declined too: `git pull` has nothing to fast-forward from a detached
`HEAD`. The tool refuses before running anything and answers with the
`git fetch --tags && git checkout <tag>` form to use instead. The command shown
on `recall`, in `check_health` and by `check_update` is already that form for
such a checkout.

One `apply` runs at a time. A second is refused while the first is still
installing, including one whose call was cancelled: a cancelled call stops
waiting, but the installer step it started runs to the end.

A `refresh=true` whose fetch fails keeps the verdict already known (its
`checked_at` does not move). Being offline does not make a withdrawn release
any less withdrawn.

`CPERSONA_UPDATE_CHECK=false` disables the feature entirely, including the one
outbound request ([what it sends](architecture.md#transports)).

An install that another program manages (it holds a `cpersona-managed-by`
[file](configuration.md#core-settings)) is off in the same way while that
setting is unset. With any setting, its `install` has the method `managed`, an
empty `command` and a `note` naming the program to update, and `apply=true`
starts nothing.

## Session controls

| Tool | What it does |
|---|---|
| `pause_persistence` | Turn writes into no-ops for a TTL window. Responses carry `persisted: false`; branch on that, not on an id |
| `resume_persistence` | Re-enable writes immediately |
| `persistence_status` | Whether writes are paused, and how much TTL remains |

Use these for benchmarking, or for throwaway exploration you do not want in
the corpus.

**The blast radius follows `session_key`**, which each of the three tools
reports back as `scope`. Declare a key on the pause and on the write calls it
should cover, and the pause covers that key alone (`scope: "session"`). A
session sending a different key is neither silenced by it nor able to clear it.
The key is compared, never verified, so it partitions keys rather than callers:
anyone sending the same string shares the pause.

Without the key, the pause applies to the bucket that every keyless caller shares
(`scope: "process"`). Under stdio each client's keyless calls have a bucket of
their own, that of the client's connection to its local service, so that bucket
is the session. On a streamable-HTTP deployment one process serves every
client, so a keyless pause silences writes for every other keyless session —
and those sessions are not told.

`check_health` and `deep_check` do not fit the `persisted: false` shape: they
are not blocked, but downgrade to `fix=false` and report `repairs_skipped`.

## Isolation arguments

The three isolation axes are not offered uniformly. `agent_id` is accepted by
most tools (24), `project_id` by nine, and `channel` by exactly seven: `store`,
`declare_associations`, `recall`, `recall_with_context`, `reconstruct`,
`traverse` and `archive_episode`.

They are independent axes rather than one nested hierarchy, and reads treat an
empty value differently from an omitted one. See
[isolation axes](architecture.md#isolation-axes).
