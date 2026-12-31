# Operations Runbook

> **Applies to: CPersona {{ version_line }}.** This page is the canonical operations
> reference: backup, degradation detection, recall tuning and CJK guidance.
> The behaviour facts it relies on are contracts —
> see [Behavior Contracts](behavior-contracts.md).

---

Three topics that used to be on this page have pages of their own:
[the dashboard](dashboard.md), [index files](index-files.md), and
[bringing in files and other tools' memories](importing.md).
<a id="the-dashboard"></a><a id="the-contiguous-vector-index"></a><a id="the-block-index-file"></a><a id="corpus-indexing-and-sync-patterns"></a><a id="bringing-in-memories-another-tool-keeps-as-files"></a>

## Backup and restore

The database is a single SQLite file (`CPERSONA_DB_PATH`) running in WAL mode.
**A plain `cp` of a live WAL database can straddle a checkpoint and produce a
corrupt copy**, so do not script one.

Recommended, in order:

1. **Online physical backup** (first choice — safe while the server runs). After
   2.7.0b2, [`cpersona backup`](cli.md#backing-up) makes one: a new owner-only file
   that is checked, never over another. With an earlier version, or `sqlite3` at hand:

   ```bash
   (umask 077; rm -f "$HOME/cpersona-backup.db" &&
     sqlite3 "$CPERSONA_DB_PATH" ".backup '$HOME/cpersona-backup.db'")
   # or
   (umask 077; rm -f "$HOME/cpersona-backup.db" &&
     sqlite3 "$CPERSONA_DB_PATH" "VACUUM INTO '$HOME/cpersona-backup.db'")
   ```

   Both produce a consistent snapshot under concurrent writes. The copy holds
   every agent's memories, so it must be owner-only. `umask 077` makes a new
   file owner-only (without it the sqlite3 shell creates a file every local
   account can read), but it does not change a file already at the path.
   `.backup` writes into such a file and keeps its mode, and an account that
   has it open reads whatever goes into it, even after a `chmod`. So both
   forms first remove an earlier copy with `rm -f`, and the snapshot always
   goes into a new owner-only file. Anyone who still holds the earlier file
   sees only what it held before. The absolute path keeps the copy out of
   whatever directory the shell is in, such as a project checkout.

2. **Offline copy**: stop the server, then copy the `.db` **together with its
   `-wal` and `-shm` siblings**.

3. **Logical backup** (recommended as a low-frequency complement):
   `export_memories` writes JSONL that is independent of the schema version,
   and `import_memories` is idempotent (memories and episodes already present
   are skipped). A profile is the one record an import replaces rather than
   skips: the file's copy replaces the stored one unless the stored one is
   newer, in which case the stored profile is kept and the line is reported
   in `errors`. A drill with an older export therefore does not move a
   profile backwards. Monthly is a reasonable cadence. The file carries the
   declared associations (entities, aliases, mentions and relations) as well
   as the records, and a restore points them at the records it restores. A
   file written by an earlier version has no associations in it and still
   imports as it always did. A file written by 2.4.37 or earlier also has no
   project or channel axis: its rows are restored into the global pool, where
   every project reads them, and the import says how many in `errors`. An
   import refuses a file larger than
   `CPERSONA_MAX_IMPORT_BYTES` (100 MiB by default), and an export has no such
   cap: compare the size of each backup file with it, and raise it
   ([configuration](configuration.md#export-and-import)) before a restore needs
   it.

**The `.db` is not the whole instance.** State lives outside it that none of
the backup forms above touch:

- `<CPERSONA_DB_PATH>.calibration.json` — per-agent vector thresholds, gate
  state, scoring version, and the per-agent `set_recall_precision` betas.

    Restore without it and the measurements repair themselves. With the default
    `CPERSONA_CALIBRATE_ON_MODEL_CHANGE=true`, a startup with no sidecar
    recalibrates rather than falling back, and `deep_check` reports
    `never_calibrated` if it did not.

    **The betas do not repair themselves.** They are policy inputs, not
    measurements, and nothing re-derives a preference you stated. An operator
    who tuned precision loses that tuning without being told, and the
    recalibration measures every gate at the default beta. Copy the sidecar
    beside the database, or re-apply `set_recall_precision` after a restore.
- `~/.cpersona/operating-context.toml` (or `CPERSONA_OPERATING_CONTEXT_PATH`)
  — the operator instructions served to every client.
- The ACL file, if `CPERSONA_ACL_FILE` is set. Restoring without it changes
  who may connect.
- **The alias ledger**, if any ACL row sets `per_subject`:
  `alias_ledger.json` beside the database, or the file
  `CPERSONA_ALIAS_LEDGER_FILE` names. The server writes it when a subject
  first signs in, and it is the only record of which `u-` agent belongs to
  which person. Restore the database without it and the server refuses to
  start, naming those agents. Restore the ledger to that path, then start the
  server again. Do not rename the agents or remove `per_subject` instead:
  either one leaves every signed-in subject with a fresh alias and none of the
  memory it stored.
- **The external vector index**, under `CPERSONA_VECTOR_SEARCH_MODE=remote`
  with `CPERSONA_STORE_BLOB=false`. In that configuration the embeddings exist
  only in the remote index, so restoring the database and every file above
  still comes back with no vector arm. `check_health` reports it as
  `no_local_vector_fallback`. Back the index up on the same schedule, or keep
  `STORE_BLOB=true` so the `.db` stays self-sufficient.
- **Not** `<CPERSONA_DB_PATH>.memories.vecindex` or `.episodes.vecindex`, the
  contiguous vector indexes. They are derived from the database, and are
  rebuilt rather than restored. A backup that includes one wastes space, and a
  restore that brings back a stale one is corrected by the next build. See
  [the contiguous vector index](#the-contiguous-vector-index).

Keep the live database **outside cloud-sync folders** (Dropbox, Drive, and so
on). Sync clients interact badly with SQLite WAL files. Sync the *backups*
instead.

## Detecting a dead embedding server

Vector search is the strongest retrieval layer, and it degrades without an error at the network boundary. Three detection surfaces exist, and
the calling agent should be instructed to watch the first.

1. **`advisory` on recall responses** (v2.4.33+, the primary surface). A state
   machine observes real embedding failures, and degraded recalls carry
   `advisory = {degraded, severity, reason, evidence, runbook, advisory_scope}`
   — "the vector layer is down; serving FTS + keyword only".

    Instruct your agent to surface this field to the user and follow its
    `runbook` (usually: start or repoint the embedding server, then recall
    again; the [local embedding service](embedding-server.md) CPersona starts
    itself, and while it does the advisory only says so). A shortened runbook
    means "you were already told", and
    `advisory_scope` says who "you" was: `session` when the process is yours
    alone, `process` on the HTTP transport, where the state is the whole
    server's. On a shared server a fault repeats its full runbook, because the server cannot tell whether your session saw it (bug-251).

    A store whose user chose no embedding model is not degraded, as search by
    words is a supported way to run. After 2.7.0b2 its first recall says so once,
    in an `advisory` with `degraded: false`, and later ones say nothing. That it
    was said is noted with the store in `~/.cpersona/stores.json`; with
    `CPERSONA_DASHBOARD_STORES=false` it is said once by each process.

    `CPERSONA_DEGRADED_ADVISORY=false` silences the advisory. Design:
    [DEGRADED_ADVISORY_DESIGN](DEGRADED_ADVISORY_DESIGN.md).
2. **`embedded` on store responses.** Every write reports whether its
   embedding was persisted. Writes made while the server is down come back
   `embedded: false`, and those rows are repairable (next item). A store that
   writes no row (`skipped` as a duplicate, or `rejected`) carries no
   `embedded`, so storing content the store already holds says nothing about
   the embedding server.
3. **`check_health(agent_id, fix=true)`** detects rows stored with NULL
   embeddings and re-embeds them once the server is back. The dimension check
   still *skips* rather than fails when the endpoint is unreachable, but the
   endpoint itself is now watched: `embedding_backend` reports `warn`, with
   the failing call's own evidence, when a configured backend does not answer.
   When the run's own probe reaches the backend and gets a vector back, that
   answer outranks a fault latched earlier: a restarted backend reads as
   connected, and its NULL rows are re-embedded on the same run. A running
   server also fills them by itself once the backend is back, in the
   background: at its next try, or when a recall reaches the backend (the
   `backfill_vectors` queue task, see
   [Architecture](architecture.md#background-task-queue)).
4. **Read `not_probed` for what it is.** `check_health(fix=false)` does not
   judge liveness. It can still contact the backend — the dimension check
   embeds a probe text, the model check asks the backend for its identity,
   and the node scan asks for token counts — but it reads none of those
   calls as liveness evidence. It says so — `embedding_backend` returns
   `not_probed` — rather than leaving you to infer health from silence.

    A `fix=true` run returns it too when the probe was answered from the
    embedding client's five-minute embed cache: the dimension comes back
    without a request reaching the endpoint, so nothing was learned about it
    either way. The finding's `reason` says which of the two happened. A fault
    a recall already latched is still reported there.

    With no backend configured this check is quiet by design. That is a
    supported configuration, which the `advisory` of the first recall mentions
    once.

## Tuning recall

The settings, in the order to change them:

1. **`set_recall_precision(agent_id, precision)`** — the main policy setting, and
   under the default fusion modes effectively the only one. It moves the
   operating point β of the fused quality gate: `strict=2.0` (fewer
   contaminants, more misses), `balanced=1.0` (default), `lenient=0.5` (fewer
   misses, more contaminants). It takes effect immediately, with no restart.
2. **`calibrate_threshold(agent_id)`** — re-derives the gate positions from
   the corpus, with no labels needed. Called **with** an `agent_id` (and the
   fused gate enabled), it calibrates **both** the vector threshold and the
   fused gate; called without one, it calibrates the vector threshold only.
   The value it prints is the vector-side threshold, while under fusion modes
   the component actually cutting results is the fused gate. Re-run it after
   the corpus changes substantially, after a bulk rebuild, and after changing
   the embedding model.
3. **`CPERSONA_AUTOCUT_MIN_RESULTS`** — autocut fires on similarity-scale
   signals: under confidence scoring, or on a homogeneous raw-cosine list,
   which is what `cascade` produces with confidence on or off. It is
   deliberately inert under `rsf` and `rrf`
   ([contract §6](behavior-contracts.md#6-autocut-fires-only-on-similarity-scale-signals)),
   so under the default configuration this setting has no effect. Note that it is
   the fusion mode that decides that, not the confidence flag.
4. **`CPERSONA_FUSED_GATE_ENABLED=false`** — last resort. Without the gate,
   filtering falls back to the pool-size heuristic (`_adaptive_min_score`),
   which still rejects weak matches: it is a coarser gate, not a disabled one.
   What you give up is the operating point measured for *this* corpus.

**Choosing a precision.** The trade is asymmetric per use case. For
index-style corpora, where recall feeds an AI that can discard irrelevant
rows, a **miss is worse than a contaminant**: run `lenient` for a few days and
step back to `balanced` only if contamination becomes a real cost. For
contamination-sensitive contexts, where recall is injected into a small
window, prefer `balanced` or `strict`.

### When not to rely on recall

Probabilistic retrieval can miss a record. Facts whose *absence from context causes
harm* — the current top-priority decision, standing safety rules — belong in a
**deterministically injected** surface: `CLAUDE.md`, a system prompt, or an
index file your agent always loads. They do not belong primarily in memory.

A useful split: *what should fire without being asked goes in deterministic
injection; what should be findable when asked goes in memory.* Two corollaries
follow.

- **Update decisions by overwrite, not append.** When a decision changes,
  `update_memory` the old row (it re-embeds automatically). The most reliable way to keep a stale decision from ranking first is to remove it from the search space.
- `lock_memory` protects against loss, not against losing a ranking
  ([contract §9](behavior-contracts.md#9-lock_memory-protects-it-does-not-boost)).

### Prompting recall from Claude Code hooks

An agent does not always look in memory before it answers, and an instruction
in an always-loaded file is read once and then competes with everything else. A
hook fires at the moment itself. The agent plugin
([getting started](getting-started.md#let-the-agent-do-it-claude-code)) installs
three, for Claude Code and Codex alike: at the start of a session, on every
prompt, and after the conversation is compacted. The per-prompt one adds a note
telling the agent to call `reconstruct` for the request, with the prompt as a
suggested query, and to confirm "there is no such record" with an exact search
rather than a score
([contract §12](behavior-contracts.md#12-scores-order-one-response-they-do-not-say-whether-an-answer-exists)).
Their source is
[`plugin/scripts/cpersona_hooks.py`](https://github.com/Cloto-dev/CPersona/blob/master/plugin/scripts/cpersona_hooks.py),
standard library only, if you would rather register one by hand. An installed
package runs the same hooks as `cpersona hook session-start`, `cpersona hook prompt`
and `cpersona hook compact`, with its own Python, for a host that has no other
Python to run the script with.

Two mistakes fail silently on Windows. A production user made both and got no
recall from a hand-registered hook for five days, and the plugin's hooks are
written against both:

- **Read and write UTF-8 yourself.** Python's standard streams use the console
  code page on Windows (cp932 on Japanese Windows), while Claude Code sends and
  reads UTF-8, so a hook that reads `sys.stdin` as text fails on a Japanese
  prompt and adds nothing. The hooks read and write bytes and decode UTF-8
  themselves.
- **Give the script an absolute path.** A relative path stops resolving when the
  session's working directory is a subfolder. The plugin names its script
  through `${CLAUDE_PLUGIN_ROOT}`; a hook registered by hand can use
  `$CLAUDE_PROJECT_DIR`, which expands to the project root.

The shell that runs the command can fail as silently. On Windows, Claude Code
runs a hook in Git Bash, or in PowerShell when Git Bash is not installed, and
Windows PowerShell 5.1 refuses `a || b` as a syntax error. The plugin's commands
had that form up to 2.7.0b2, so they added no note there; they now run in Git
Bash, PowerShell and cmd.exe alike. For a hook you register by hand in Claude Code,
give the script in `args`: it is then started with no shell.

## Japanese and CJK corpora

- Set **`CPERSONA_RECALL_MODE=rsf`**. FTS5 tokenizes CJK poorly, and rsf keeps
  the keyword channel's score magnitude in the merge, which is the signal that
  compensates. No further CJK-specific settings exist.
- Known characteristics of `jina-v5-nano` on Japanese, from long production
  use before this project moved to bge-m3: **strong when at least one
  proper-noun or identifier anchor overlaps** between query and memory;
  **weak on pure concept matches** with no shared vocabulary. They have not
  been measured again on bge-m3. Where a model behaves this way, phrasing
  queries with a concrete anchor term ("keyword anchoring") is a correct adaptation to it, not a workaround.
- The model slot is replaceable (`CEmbedding` provider). If you swap the
  embedding model, re-embed the corpus in full and then run
  `calibrate_threshold`. The server auto-recalibrates on a *dimension* change,
  but a same-dimension model swap needs the manual recalibration.

## Scale

Growth needs no archival or thinning routine. The vector layer scans a recency
window (`CPERSONA_MAX_MEMORIES`, default 10,000). The FTS and keyword channels
reach the full history, and old rows drop out of the scan window and lose weight through decay rather than being deleted.

To let the vector arm reach rows past the window, set `CPERSONA_VECTOR_REACH`
above it or turn on the far seats (`CPERSONA_FAR_SEATS_ENABLED`). Widening the
window itself also removes the recency prior it provides: measured, it cost 20
NDCG@10 points on recent answers to gain 5 on old ones
([contract §4](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)).

## Maintenance cadence

- **Monthly**: `check_health(agent_id, fix=true)` for deterministic integrity
  checks and auto-repair, `deep_check(agent_id, fix=true)` for the semantic
  pass, and a logical `export_memories` backup.
- **After a large change to the corpus** (bulk import, rebuild, model change):
  `calibrate_threshold(agent_id)`.
- **On a timer, if the vector index is in use**:
  `python -m cpersona.vector_index build`, and the same with
  `--table episodes`. Nightly by default; see
  [the contiguous vector index](#the-contiguous-vector-index) for what a late
  rebuild costs (latency, never correctness).
- **Version upgrades**: the schema migrates itself forward. Calibration is
  fingerprinted to the scoring function and embedding dimension, and the
  server recalibrates at first boot when either changes (v2.5.2+).