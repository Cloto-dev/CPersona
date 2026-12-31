# Repairing CPersona

Read this when `cpersona doctor` lists a problem, when CPersona's tools are
missing or refused, when agents do not share memories, or when recall finds less
than it used to. `RUN` stands for `uvx --from "cpersona>2.7.0b1" cpersona`, as in
`SKILL.md`.

**Repairs are proposals.** Starting a process, editing an MCP client config, or
changing an environment variable follows the approval rules you already operate
under: show the exact change, ask, then verify. Nothing decays while you wait —
the memories are intact, and with a degraded search writes keep succeeding.

## What `doctor` found

Each problem in `problems` says what it means and, in `next`, the step to take.
Follow `next`, one problem at a time, the ones of level `problem` first; a `notice`
can be what the user wants. Run its commands as they stand: they start the release
that answered. What `next` leaves to you:

| Code | Also keep in mind |
| --- | --- |
| `store_settings_differ`, `service_settings_differ` | The names that differ are shown, the values are not. Ask the user which value is meant. Change every entry of the store in one go, then restart and stop the service once ([install.md](install.md#changing-an-entry)) |
| `store_path_not_fixed` | The app has been saving to another store than the user thinks, and that store can hold memories by now. It is most likely one in `stores` that no entry uses (`used_by` is empty). After the path is written out, offer to bring them over ([moving-memories.md](moving-memories.md#from-another-cpersona-store)); never delete it |
| `store_held` | The user stopped CPersona themselves. Do not start it unless they ask. An app that starts 2.7.0b1 or an earlier release is not stopped by it and still writes the store |
| `memories_apart` | Can be on purpose. If not, agree on the memory to keep before an entry changes: see below |
| `entry_not_understood` | Not known to be CPersona. Ask what it is, and change nothing in it. It can be a CPersona in a container or behind a script, so nothing is installed before the user has answered |
| `relay_not_ready` | The app's memory is on a remote server registered in CPersona+, and its requests do not get there. What was saved is on that server, so nothing is lost. It is put right in CPersona+, not in the entry; do not connect the app to a store here instead |
| `old_version_shares_store` | Update that app's entry to the release the others start; do not take the others back. An entry whose `version` is `null` starts the newest stable one or whatever is installed, which can be older than 2.7: call `check_update` in that app, whose `running` is the version |
| `service_record_unusable` | The guide it speaks of: [Files](https://cloto-dev.github.io/CPersona/2.7/local-service/#files) |
| `embedding_not_set_up`, `embedding_url_without_mode`, `embedding_mode_unsupported`, `embedding_off` | Search by meaning: see [When recall is degraded](#when-recall-is-degraded) |
| `no_entry`, `no_app_found` | Nothing to repair. Ask about a connector or another computer first, then [install.md](install.md) |

An entry that CPersona+ made is changed in that app, whatever the problem is.

## My agents do not share memories

One of these four differs between them. Look at them in this order:

1. **The place.** `doctor` shows it: the entries lead to different `stores`, or one
   is remote and the other is not. Ask which memory is to be the one, say what the
   other holds, change the entries, and offer to bring the other's memories over
   first ([moving-memories.md](moving-memories.md#from-another-cpersona-store)).
2. **The settings.** Same store, but one app is refused: `service.refuses` in
   `doctor`, or an error that the service "is running with other settings". Give
   both entries the same settings.
3. **The `agent_id`.** Same store, nothing refused, and still one agent does not
   find what the other saved: a record is returned only to the id it was stored
   under. `doctor` cannot see this. `list_memories` with an empty `agent_id` shows
   each row's id. Agree on one id, write it where each app gets it (the plugin's
   option, `CPERSONA_AGENT_ID`, the policy block), and propose `merge_memories` to
   bring the other id's records under it: first with `dry_run=true`, to show the
   counts, and after the go-ahead with `mode="copy"`, which leaves the other id's
   records where they are.
4. **The `project_id`.** A record saved under a project is not returned to a
   recall in another one. That is by design; ask whether it was meant.

## CPersona's tools are missing or refused

- **The tools are not in the list**: the app has no entry, the entry is off
  (`"on": false`), or CPersona did not start. `doctor` tells the first two. For the
  third, restart the app and let the user read the error it shows for that server.
- **An error says CPersona "is stopped for" a store**: the user stopped it with
  `cpersona service hold` (`store_held` above).
- **An error says the service "is running with other settings"**: see 2 above. The
  error names the settings that differ.
- **A tool such as `recall` "does not exist"**: the store shows the short tool list,
  and the tool is an operation of `read_ops`, `write_ops` or `destructive_ops`
  under the same name. Nothing is broken.
- **`permission_denied`** from a remote server: its owner has to add a grant.

More entries, each from what the user sees, are in
[Troubleshooting](https://cloto-dev.github.io/CPersona/2.7/troubleshooting/).

## When recall is degraded

Vector search is the one retrieval layer that lives outside the database, so it
is the one that can fail. CPersona reports that rather than quietly serving
less: a degraded `recall` response carries
`advisory = {degraded, severity, reason, evidence, runbook, advisory_scope}`.
**Surface it to the user** instead of serving keyword-only recall in silence,
and follow its `runbook`.

Three conditions produce it, and they are different conversations:

- **`degraded: false`** — the user chose no embedding model (`mode=none`, or
  nothing set up yet). A **supported** way to run: recall matches on shared words,
  and finds more when a search names several words for the same thing. It is said
  once for the store (after 2.7.0b2; up to it, in every session and as degraded).
  Pass it on, and offer to add a model. Nothing is broken, so repair nothing.
- **`severity: "hint"` with `degraded: true`** — a model or a server was chosen and
  something keeps it from being used: the model is not whole, the `cembedding`
  package is not installed, or a server's URL has no `CPERSONA_EMBEDDING_MODE`
  beside it. The `runbook` names what is missing. The user keeping the local
  embedding service stopped, or that service still starting, is told here too, and
  needs no repair.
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
apart. An *unconfigured* backend is deliberately not a health finding.
`CPERSONA_DEGRADED_ADVISORY=false` silences the report, not the degradation.

**Full walkthrough — diagnose, explain, propose, repair, verify:**
[embedding-backend-repair.md](embedding-backend-repair.md).
It carries both setup paths (the reference backend and any conforming server),
the causes of a fault in the order worth checking, the verification sequence,
and the backfill for rows written while the backend was down.

## Recall got worse, and nothing is reported

No `advisory`, `embedded: true` on a new `store`, and nothing in `doctor` about
search: the backend works, so leave it alone. What helps is in the `cpersona-memory`
skill, "Recall quality knobs" and "Maintenance". Try them in this order, one at a
time, with the question that went wrong:

1. The memory grew or changed a lot, such as after an import: propose
   `calibrate_threshold(agent_id)`, which sets the threshold for what is stored now.
2. Too little comes back, or too much that does not belong:
   `get_recall_precision`, then propose `set_recall_precision` one step to `lenient`
   or to `strict`.
3. A `recall` response carries a `suggestion` key: the memory has grown past what a
   search with a time in it reads. Relay its `message` and propose its `fix`. It
   rewrites a file that holds every agent's records, so ask first.
4. Records written while the backend was off have no vectors:
   `check_health(agent_id, fix=true)` adds them.

## Other symptoms

- **Vector search disabled** — the embedding server is not reachable. Confirm it
  is running at the configured URL and that the mode is `http`. With neither
  configured, CPersona starts its local embedding service itself, and the
  `advisory` says why it cannot, from the second recall on at the latest; do not
  start one by hand.
- **Nothing recalls after moving machines** — the database moved and the
  embedding server did not, or the embedding model/dimension changed. CPersona
  recalibrates on a dimension change; otherwise run `calibrate_threshold`.
- **Everything seems gone** — first see which store the app opens (`doctor`): an
  app with another path, or none, opens a different, empty one. Nothing was
  deleted. Give the entry the path of the old store.

When it is repaired, go through "Check" in `SKILL.md`.
