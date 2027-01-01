# Configuration

> **Applies to: CPersona {{ version_line }}.** All settings are environment variables with
> sensible defaults. This page is the canonical reference and lists every
> `CPERSONA_*` variable the server reads; the README keeps only the
> quick-start subset. An on/off setting accepts `true`, `1`, `yes` or
> `on` and `false`, `0`, `no` or `off`, in any case; an empty value is unset, and
> any other value keeps the documented default and logs a warning (except
> `CPERSONA_UPDATE_CHECK`, which such a value turns off and which takes one
> more value, `apply`, and `CPERSONA_ALLOW_UNAUTHENTICATED_HTTP`, which only the
> word `true` turns on).

## Core settings

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_DB_PATH` | `data/cpersona.db` | SQLite database path, relative to the client's working directory — set it to an absolute path to keep one memory across sessions |
| `CPERSONA_EMBEDDING_MODE` | *(unset)* | Embedding mode: `http` (a local embedding server), `api` (an OpenAI-compatible endpoint — `CPERSONA_EMBEDDING_API_URL` defaults to OpenAI's, so this mode bills per request), or `none`. With neither a mode nor a URL configured, CPersona runs [its own local embedding service](embedding-server.md) once the user has installed the model and the `cembedding` package; a written `none` keeps embeddings off |
| `CPERSONA_EMBEDDING_URL` | *(unset)* | Embedding server URL, e.g. `http://127.0.0.1:8401/embed`. Used only with a mode; a URL without one leaves embeddings off |
| `CPERSONA_EMBEDDING_API_URL` | `https://api.openai.com/v1/embeddings` | The endpoint the `api` mode posts to; any OpenAI-compatible embeddings endpoint |
| `CPERSONA_EMBEDDING_API_KEY` | *(unset)* | The key sent as a bearer token to the server the mode names: in the `api` mode to the endpoint, in the `http` mode to [an embedding server that asks for one](embedding-server.md#another-machine). In the `http` mode only this name counts, not the generic `EMBEDDING_API_KEY` |
| `CPERSONA_EMBEDDING_API_KEY_FILE` | *(unset)* | A file that holds that key, so that the key itself stays out of the settings and the environment. It has to be a regular file, not a symbolic link, that only its owner can read (`0600` on macOS and Linux). It is used in both modes, and before `CPERSONA_EMBEDDING_API_KEY` where both are set. It is read once, as the server starts: a new key needs a restart, and the server does not start where the file cannot be read or holds no usable key |
| `CPERSONA_EMBEDDING_MODEL` | `text-embedding-3-small` | The model the `api` mode asks for. The `http` mode sends no model name — the backend chooses — so there the value is only a label for what was stored, used when the backend reports no fingerprint (see `CPERSONA_EMBEDDING_MODEL_MODE`) |
| `CPERSONA_EMBEDDING_TIMEOUT_SECS` | `30` | Seconds one embedding request may take |
| `CPERSONA_EMBEDDING_CACHE_SIZE` | `256` | Query embeddings kept in memory, so a repeated query text is not embedded again. Only single-text requests are cached. A negative value is treated as `0` (no caching) |
| `CPERSONA_EMBEDDING_CACHE_TTL` | `300` | Seconds a cached query embedding stays usable |
| `CPERSONA_EMBEDDING_MODEL_MODE` | `warn` | What a stored vector labelled with a different model than the current one costs. Every vector is written with a label naming what produced it: the fingerprint a backend reports from `GET /capabilities` (CEmbedding 0.9.0 and later), else the model the `api` transport sends or the name you configured, else nothing. Labels are compared only when there is a current identity: a reported fingerprint, or the `api` transport's model. `warn` reports the vectors another model wrote in `check_health` (`embedding_model`) and changes nothing recall returns. `reject` stops comparing those vectors with the query, so the rows are found only by keyword and score without a vector vote. `off` drops the report. Vectors stored before 2.6.3 carry no label and are never counted |
| `CPERSONA_VECTOR_SEARCH_MODE` | `local` | Vector search execution (`local` in-process cosine, or `remote` offload). `remote` sends `/index`, `/search`, `/remove` and `/purge` to the routes beside `CPERSONA_EMBEDDING_URL`, with its query string, so that URL must end in `/embed`; with any other URL no remote call is made, and a warning says so once |
| `CPERSONA_STORE_BLOB` | `true` | Under `remote`, also keep each embedding in its database row (local search always does). `false` leaves the vectors only in the remote index: an outage of `/search` leaves recall on the keyword channels, and a backup of the database carries no vectors ([backup](operations.md#backup-and-restore)) |
| `CPERSONA_REMOTE_SEARCH_TIMEOUT_SECS` | `5.0` | Seconds the remote `/search` call may take before recall falls back to local search |
| `CPERSONA_REMOTE_INDEX_TIMEOUT_SECS` | `10.0` | Seconds the remote `/index` push may take on a write. A push that fails does not fail the write |
| `CPERSONA_FTS_ENABLED` | `true` | Create the full-text (keyword) index at startup. `false` leaves a database that has none without one, so recall has no keyword channel over it; set back to `true`, the next start creates the index and fills it from the stored rows. It does not remove an index that already exists |
| `CPERSONA_LOGICAL_DIRECTORY` | `false` | A trial in the 2.6 line. `true` lets `list_memories` take a `path` and answer with one level of a read-only folder view of the records: agent, project, channel, then the UTC year and month of each record's time, with memory and episode counts per folder and refs in the month folder. Nothing is stored, moved or narrowed, and recall is unchanged. `false` leaves the tool's definition and its answers as they were |
| `CPERSONA_DECLARED_FOLDERS` | `false` | `true` lets an agent declare folders under a project and file each memory or episode into one of them: `store` takes `folder`, and the `organize_folders` tool creates, renames, moves and deletes folders and files and unfiles records. `list_memories` with `view: "folders"` opens them by `path` ([agent, project, folder, ...]), and `recall` and `reconstruct` with `include_folders: true` return each record's folder, added after the answer is cut and outside a mode's cap (`folder_tokens`). Folders classify and never narrow: no search reads them, and a locked record can be filed because the record itself is not written. `check_health` gains `folder_unfiled` (info) and `folder_integrity`. `false` leaves every tool definition and answer as it was; the two tables exist either way and stay empty |
| `CPERSONA_TOOL_SURFACE` | unset | Which tools `tools/list` shows. `default` shows six tools (`store`, `reconstruct`, `get_contents`, `archive_episode`, `update_memory`, `delete_memory`) and three gateways, `read_ops`, `write_ops` and `destructive_ops`, that run every other tool as an operation of the same name: `read_ops(op="list_memories", args={...})`. The gateways are split by what an operation can do, so a host that asks before a destructive call is not asked before a read; `read_ops(op="describe", args={"op": "<name>"})` returns an operation's full description and arguments. `full` shows every tool by its own name and no gateway. Unset, the list the store's owner chose for the store decides ([`/api/v1/tool-surface`](LOCAL_SERVICE_DESIGN.md#the-stores-tool-list)); without one, a store this version creates gets `default`, and a store that was already in use keeps `full`, because the instructions written against it call tools by name and a client only lets its model call what the list shows. Such a store carries a `suggestion` on a recall once a day saying it can switch; setting either value, or choosing one for the store, stops it. A client reads the list when it connects, so a change reaches the next connection; an HTTP server takes a new choice for the store at its next start. A client sets this in the `env` of its own MCP entry and its relay sends it with each request, so two clients of one store may differ; the server's own value answers a client that sends none. On the default list `check_health`, `deep_check` and `check_update` only read, refusing `fix` and `apply`; `repair_health`, `repair_deep_check` and `apply_update` under `destructive_ops` are the forms that repair or install |
| `CPERSONA_DASHBOARD` | `true` | Registers the `open_dashboard` tool, with which an agent opens the read-only [dashboard](dashboard.md) for the database this server serves and gives the person its address. Under the stdio transport by default. Over HTTP the page would open on the server's own loopback, out of the person's reach, so there the tool is registered only with `CPERSONA_DASHBOARD_REMOTE` on. `false` removes the tool definition. `cpersona dashboard --db <path>` works either way |
| `CPERSONA_DASHBOARD_REMOTE` | `false` | `true` serves the [dashboard](dashboard.md) from the HTTP transport under `/dashboard/`, opened from one-time links that `open_dashboard` returns to an authenticated client, or that `cpersona dashboard --remote` asks for with the stdio proxy's settings, and showing only the agents that client may read. A client an identity provider signs in opens it by signing in on the page instead, where the access table has a `dashboard_sign_in` section ([ACL configuration](ACL_DESIGN.md#4-configuration)). The same switch serves the [read API](LOCAL_SERVICE_DESIGN.md#the-read-api) under `/api/v1/` to a caller with the bearer token, with the same reach. The dashboard needs `CPERSONA_DASHBOARD_PUBLIC_URL`; the read API does not. Without a usable address the server does not serve the dashboard and says why in its log when it starts, but starts all the same (2.7.0b1). Needs `CPERSONA_DASHBOARD` left on (its default). No effect under stdio |
| `CPERSONA_HTTP_WRITE_ROUTE` | `false` | `true` serves the [write route](LOCAL_SERVICE_DESIGN.md#the-write-route), `POST /api/v1/batch`, from the HTTP transport to a caller with the bearer token, with the [read API](LOCAL_SERVICE_DESIGN.md#the-read-api) beside it (`cpersona import --write --remote` reads back the rows it wrote). Each operation is the tool call the MCP endpoint would take from the same caller; one request carries up to 100. Independent of `CPERSONA_DASHBOARD_REMOTE`, which does not open the route. No effect under stdio; the local service always has the route |
| `CPERSONA_DASHBOARD_SESSION_KEY` | *(unset)* | The secret the remote dashboard's session cookies are signed with. Unset, the server makes one in a file beside the store (`<name>-dashboard.key`, owner-only) on first use. Changing it, or deleting that file, ends every session |
| `CPERSONA_DASHBOARD_PUBLIC_URL` | *(unset)* | The address people reach this server at, which the remote dashboard's links start with (for example `https://memory.example.com`). Must be https, because the dashboard's session cookie is Secure, or plain http at the loopback address and port the server listens on (`CPERSONA_HTTP_HOST`, `CPERSONA_HTTP_PORT`), written as such: `http://127.0.0.1:<port>` when it listens on `127.0.0.1` (the default) or `0.0.0.0`, `http://[::1]:<port>` when it listens on `::1` or `::`. Not `localhost`, nor the other loopback address or another port: a browser looks `localhost` up on both ::1 and 127.0.0.1, and a program of another account could listen at an address or port the server does not hold, relay to it, and read the link and the session. Plain http works only when the browser reaches the server's own socket: behind a container's published port or a forward to another port, use https. An address with a user name or a backslash is refused too, since a browser reads it as another host. On plain http the session is a token the page keeps for its tab, not a cookie, which the browser would send to every program on the machine |
| `CPERSONA_DASHBOARD_STORES_PATH` | `stores.json` in `~/.cpersona/` | The list in which each server notes the database it opens when it starts, so `cpersona dashboard` run from a terminal or a shortcut opens the one used last. A [local service](LOCAL_SERVICE_DESIGN.md) also notes the store's settings it runs with (API keys among them), so a dashboard that finds no service running starts it with them. Paths, times and those settings; owner-only. The settings are read back only from this user's private file and only under a store's setting names; a list that is not that file stops the dashboard with the reason. `~` is expanded |
| `CPERSONA_DASHBOARD_STORES` | `true` | `false` stops each server from noting the database it opens, and a local service its settings, in that list. A list already there is still read, so `cpersona dashboard` without `--db` opens the store it names, or asks for `--db` when there is none; with no settings noted, a dashboard that finds no service running reads the database file itself, and [`cpersona TOOL`](cli.md#calling-a-tool) works only while the store's service is running. |
| `CPERSONA_RECALL_LOG` | unset | Whether recalls are recorded. Unset, the store decides: by the choice its owner made for it through the local service ([`/api/v1/recalls`](LOCAL_SERVICE_DESIGN.md#recording-recalls)), and without a choice they are not. `true` and `false` come before that choice. Recording keeps the trace of each `recall` and `reconstruct` call (references, ranks, scores and reasons, never stored text), with its time, scope, query and the references it returned, in a file beside the store (`<db>.recall-log.db`, owner-only), compressed. It keeps each query's text, which nothing else stores; the store's owner can [delete the recalls kept](LOCAL_SERVICE_DESIGN.md#recording-recalls) through the local service. A session that paused persistence writes nothing; the response a caller receives does not change. Measured on a 12,000-row store, a recall took about a fifth longer with it on. The same file also keeps the history of writes, whatever this is set to ([what it holds](LOCAL_SERVICE_DESIGN.md#the-history-of-recalls-and-writes)) |
| `CPERSONA_RECALL_LOG_SIZE` | `200` | How many of the newest calls the recall log keeps (at least 1); older rows are removed as new ones are written. Once the log is full, the whole file is written anew after each recorded recall was answered, so that no deleted query stays in it; that takes longer the larger this is. The history of writes in the same file has its own fixed limit, 5,000 rows |
| `CPERSONA_FOLDER_MAX_DEPTH` | `6` | How many levels of folders may sit below a project (1 to 16). Lowering it keeps deeper folders readable, refuses new folders and filings below the limit, and `folder_integrity` names the folders past it |
| `CPERSONA_RECALL_MODE` | `rrf` | Recall fusion strategy (`rrf`, `rsf`, or `cascade`) — see below |
| `CPERSONA_RECALL_PREVIEW_CHARS` | `500` | Preview tier: max content chars returned by the recall tools. `full_content=true` returns full text under a 200,000-char per-response budget (bug-211): past it, rows degrade back to the preview tier — most relevant kept whole first (bug-214) — and the response carries `full_content_budget_chars`; `get_contents` fetches the remainder under its own 40,000-char budget. `0` disables the preview tier and the budgets that degrade to it (`full_content=true` and the list tools') — degrading to a disabled tier would silently drop content, so opting out of trimming opts out of it there. `get_contents` keeps its 40,000-char budget either way: it never trims, and past the budget the refs it has not returned come back in `deferred`. Left unset, `CPERSONA_RECONSTRUCT_DEFAULT_BUDGET` and `CPERSONA_RECONSTRUCT_MAX_BUDGET` rise to hold one excerpt of this size |
| `CPERSONA_RECALL_EXCERPT_CHARS` | `800` | The query-relevant excerpt a recall row carries beside its preview when the preview cuts it: the parts of the record that matched, filled in ranking order up to this many characters and shown in text order ([design](RECALL_PREVIEW_TIER_DESIGN.md#excerpt-26)). Absent on rows shown whole, including every `full_content=true` row within that response's budget; a `full_content=true` row the budget cuts back to the preview carries one. `0` disables it, and it is off whenever the preview tier is disabled |
| `CPERSONA_RRF_K` | `60` | RRF smoothing parameter |
| `CPERSONA_RECALL_LIBRARY_MAX_LIMIT` | `10000` | The library layer's ceiling on `limit` and on the Recall Depth. The recall tools' schema caps `limit` at 100, so this bounds callers of the library itself, such as a full-ranking benchmark. A `limit` it lowers is logged as a warning |
| `CPERSONA_MAX_CONTENT_LENGTH` | `16000` | Max characters per stored memory or episode. Longer writes are truncated; `check_health(fix=true)` also cuts existing rows above the cap, so lowering it shortens data that was already stored. Raised from `2000` in 2.5.4a2 — text past the embedding window is still searchable through the keyword channel, which indexes the stored row in full |
| `CPERSONA_MAX_METADATA_LENGTH` | `8000` | Max characters of a write's `source` and of its `metadata`, each as serialised JSON. A larger one refuses the write rather than being truncated, because part of a JSON document is not a JSON document |
| `CPERSONA_MAX_PROFILE_LENGTH` | `2000` | Max characters per profile row, capped separately from memories: the profile is never preview-trimmed, so this cap is the only thing bounding it. It is not injected into *every* response: the quality gate drops profile rows while the pool holds fewer than 50 rows, and `limit` cuts them when the scored results already fill it ([contract §7](behavior-contracts.md#7-profile-rows-carry-no-score)) |
| `CPERSONA_CONFIDENCE_ENABLED` | `false` | Include a `confidence` value with each returned row. From 2.6.0a7 it neither orders the result nor keys the quality gate unless `CPERSONA_CONFIDENCE_ORDERING=legacy` ([contract §2](behavior-contracts.md#2-confidence-scoring-overrides-the-fusion-mode)) |
| `CPERSONA_CONFIDENCE_ORDERING` | `fusion` | `fusion`: confidence is returned beside each row and does nothing else. `legacy`: the behaviour before 2.6.0a7 — with confidence on, the result is re-sorted by the confidence score and the quality gate keys on it, so `CPERSONA_RECALL_MODE` no longer decides the returned order |
| `CPERSONA_AUTO_CALIBRATE` | `false` | Auto-calibrate on startup |
| `CPERSONA_BLOCK_BUILD_ENABLED` | `true` | Build clause-sized blocks for each record and store one sign-quantised vector per block ([block reach](BLOCK_REACH_DESIGN.md)). On by default from 2.6.0; while on, a bounded backfill builds blocks for the records already stored. `false` means no embedding calls, no rows and no queue work — not "built but unread" — and turns the reader below off with it unless the reader is set explicitly |
| `CPERSONA_BLOCK_INDEX` | `true` | Read the block arm's rows from a file beside the database instead of SQLite, with the same answer ([contract §3](BLOCK_CANDIDATES_CONTRACT.md#3-decisions), [operations](index-files.md#the-block-index-file)). On by default from 2.6.7, after a registered run found recall faster with every answer unchanged ([results](https://github.com/Cloto-dev/CPersona/blob/master/benchmarks/measurements/results-recall-latency-block-index-file.md)). On, the server keeps a log of the records whose blocks change and its queue builds the file at startup and after it writes blocks; a recall reads the changed records from SQLite and every other record from the file, and any state the file cannot answer exactly reads SQLite as before. Off, the server stops that log at startup and writes nothing for it. Needs `CPERSONA_BLOCK_RETRIEVAL_ENABLED`; without the task queue, build the file with `python -m cpersona.block_index build` |
| `CPERSONA_BLOCK_RETRIEVAL_ENABLED` | follows `CPERSONA_BLOCK_BUILD_ENABLED` | Read the block index during recall ([block reach](BLOCK_REACH_DESIGN.md)): the block arm, and the quotation `reconstruct` returns — a claim is quoted from the block that matches, carrying the contiguous context that governs it, or reported as incomplete. Records it reaches are admitted by **reservation**: a fixed, small number of places held for them after the quality gate, which is neither consulted for those places nor altered for any other. The response therefore carries up to that many rows **beyond** the requested `limit`, and every row the previous release returned is still returned. Needs `CPERSONA_BLOCK_BUILD_ENABLED=true` — reading an index nothing fills is a startup error, not a quiet no-op. No effect where vector search is remote: the arm ranks against the query vector the local search embedded, and a remote search does not produce one |
| `CPERSONA_TASK_QUEUE_ENABLED` | `true` | Background task queue (DB-persisted, crash-recoverable) |
| `CPERSONA_TASK_MAX_RETRIES` | `3` | Attempts a background task gets; after this many failures it is discarded |
| `CPERSONA_TASK_RETRY_DELAY` | `30` | Seconds the queue waits before retrying a failed task. A failed index or block build with other work waiting goes to the back of the queue instead, so it does not hold that work up |
| `CPERSONA_SCOPE_STATS_CACHE` | `true` | Cache the per-scope aggregates a recall reads (the quality gate's pool counts and, with confidence on, the corpus time span). This process's own writes invalidate it exactly; `false` recomputes them on every recall |
| `CPERSONA_SCOPE_STATS_TTL_SECONDS` | `60.0` | How long a cached aggregate may outlive a write made by another process on the same database file. Lower it for a shared file with an active second writer; `0` disables reuse |
| `CPERSONA_RECENT_RECALL_PENALTY` | `0.7` | Penalty for recently recalled memories |
| `CPERSONA_RECENT_RECALL_WINDOW_MIN` | `5` | Window (minutes) for recent recall penalty |
| `CPERSONA_MAX_MEMORIES` | `10000` | The vector retriever's **scan window** (not a storage cap): the newest rows it ranks, which also makes it a recency prior. To reach older records by meaning, set `CPERSONA_VECTOR_REACH` or the far seats rather than widening it — measured, widening it from 10,000 to 200,000 cost 20 NDCG@10 points on answers inside the window to gain 5 below it ([contract §4](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)). A value below 1 is not a window: it falls back to `10000` and logs a warning |
| `CPERSONA_VECTOR_SCAN_CHUNK_ROWS` | `512` | Rows a vector scan that reads the database, rather than an index file, takes at a time. It bounds the scan's memory, not its speed, and a small value can move scores in their last bit, so leave it at the default |
| `CPERSONA_VECTOR_REACH` | `0` | How far past the scan window the vector retriever may look, in rows. It **must exceed `CPERSONA_MAX_MEMORIES` to have any effect**: at or below it (and at the default `0`) the far list does not exist and nothing extra runs. Above it, the rows between the two numbers are ranked as a **second list** and fused alongside the first, so the window keeps working as a recency prior while the reach extends independently. Local vector search and the `rrf`/`rsf` fusion modes only ([contract §4](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)) |
| `CPERSONA_VECTOR_FAR_LIMIT` | `0` | How many rows of that second list reach fusion. `0` (the default) means **the same as the response `limit`**, which is the second list exactly as it is built without this setting; a positive value cuts it to `min(limit, N)` rows. It bounds a candidate count and changes nothing about how a row is scored, so the rows it keeps are the ones the full-length list led with. Irrelevant unless `CPERSONA_VECTOR_REACH` is above `CPERSONA_MAX_MEMORIES`; the first list's own cut stays at `limit` ([contract §4](behavior-contracts.md#4-the-vector-scan-window-cpersona_max_memories)) |
| `CPERSONA_FAR_SEATS_ENABLED` | `false` | Far seats ([binary coarse search](BINARY_COARSE_SEARCH_DESIGN.md#5-far-seats)): two places held after the block reservation for records **past the scan window** that a one-bit coarse search finds by meaning. The search starts where `CPERSONA_MAX_MEMORIES` and `CPERSONA_VECTOR_REACH` end, and its best candidates are re-ranked by the cosine of their stored vectors and held to the vector arm's similarity floor. Like the block reservation, the places displace nothing: every row the recall returned without them is returned, in the same order, and a response carries up to two rows **beyond** `limit`. A seated row reports `match_reason.signal` = `far` and is not credited to its record's recall count. The coarse index that `python -m cpersona.vector_index build` writes beside the contiguous index makes the search cheaper, never different: without it the stored vectors are read instead. Off, the search does not run. No effect where vector search is remote, and episodes are not searched |
| `CPERSONA_CUE_COARSE_ENABLED` | unset (`auto`) | The time cue's remainder ([binary coarse search](BINARY_COARSE_SEARCH_DESIGN.md#6-the-cue-arms-remainder)): the vector half of a time cue ranks at most `CPERSONA_MAX_MEMORIES` of the period's records, the most recently stored. When it is searched, **the rest of the period** goes through the one-bit coarse search the far seats use, re-ranked by the cosine of the stored vectors, held to the same similarity floor, and merged with the capped list on cosine. Three modes ([settings](BINARY_COARSE_SEARCH_DESIGN.md#7-settings)). Unset, empty or `auto` (the default since 2.6.4): searched only through a coarse index that can answer; without one it is not searched, the recall is the one `false` gives, and the response's `time_cue.remainder` says the period was not searched whole. `true`: through the index or, without one, by reading every stored vector past the window, the same records at a cost that grows with the store. `false`, or any other value: the search does not run. A period holding no more than the cap gives the same answer in every mode. It changes which records the cue can find, not how the cue moves rows, fills its seats or widens. No effect where vector search is remote, and episodes are not searched |
| `CPERSONA_RECALL_DEPTH_FLOOR` | `0` | Recall Depth: the fewest candidates each retrieval arm hands to the fusion, whatever `limit` asks to receive. The depth is `max(limit, this)`, capped by `CPERSONA_RECALL_LIBRARY_MAX_LIMIT`; at `0` it equals `limit`, which is the coupling the 2.5 line shipped with — nothing in the ranking moves until you set it. When it exceeds `limit`, the response carries `depth`, so a caller can see that a 5-row answer was ranked over more than 5 candidates per arm. Fusion modes only: `cascade` fills `limit` slots stage by stage and has no list to deepen ([design](RELIABLE_RECALL_2_6.md#4-depth-is-not-count)) |
| `CPERSONA_RECALL_PROPAGATION_SEAT` | `false` | The propagation seat: one held place after a `recall`'s answer for the row that a second ranking of the same query, at a Recall Depth of 100, finds best by its place in that deeper order and its closeness to the answer's first row. It displaces nothing, so `recall` can return one row more than `limit`, marked `match_reason.signal: "propagation"`. Adds a second ranking pass to each recall that takes it. `recall` only (not `recall_with_context` or `reconstruct`), fusion modes only, not for a blank query ([design](RELIABLE_RECALL_2_6.md#the-propagation-seat)) |
| `CPERSONA_RECALL_CUE_TIME_LIMIT_MS` | `1000` | The time cue's one revision (`recall` / `reconstruct` with `time_cue`): when the cue's period holds nothing, the period is widened once and searched again, unless the recall has already taken this many milliseconds. A stop at the limit is recorded in the recall trace ([design](RECALL_PROCESS_DESIGN.md#25-one-revision)) |
| `CPERSONA_AUTOCUT_ENABLED` | `true` | Autocut: cut the result list at its largest score gap. Whether it can fire depends on the fusion mode (see `CPERSONA_AUTOCUT_MIN_RESULTS`) |
| `CPERSONA_AUTOCUT_MIN_GAP_RATIO` | `0.15` | The smallest gap, as a fraction of the top score, that autocut treats as a break; when no gap reaches it, the list is kept whole |
| `CPERSONA_AUTOCUT_MIN_RESULTS` | `3` | Result sets smaller than this are never autocut. Autocut fires on similarity-scale signals — under confidence ordering (`CPERSONA_CONFIDENCE_ORDERING=legacy`), or on the homogeneous raw-cosine list `cascade` produces — and is deliberately inert under `rsf`/`rrf` ([contract §6](behavior-contracts.md#6-autocut-fires-only-on-similarity-scale-signals)), so the fusion mode decides whether this setting does anything |
| `CPERSONA_FUSED_GATE_ENABLED` | `true` | The post-fusion quality gate. Disabling it is a last resort: filtering falls back to the pool-size heuristic, which is coarser but still rejects weak matches — what you lose is the operating point measured for this corpus |
| `CPERSONA_DEGRADED_ADVISORY` | `true` | Attach an `advisory` to recall responses while a chosen embedding backend is unavailable, and to the first one of a store with none ([runbook](operations.md#detecting-a-dead-embedding-server)) |
| `CPERSONA_DEGRADED_ADVISORY_THRESHOLD` | `2` | How many embedding requests in a row have to fail before a recall says so in its `advisory` (at least `1`). `1` tells the recall whose own request failed; a higher number waits longer. Filling in vectors and the health checks stop after two failures whatever this is |
| `CPERSONA_UPDATE_CHECK` | `true` | Check pypi.org once per process start for a newer — or withdrawn — release of this server, and report it through `recall` / `check_health` / `check_update` ([what it sends](architecture.md#transports)). `false` disables the feature entirely: no request, no cache file, no notice. `apply` is on, and is the only value under which [`check_update(apply=true)`](tools.md#server-version) installs: under `true` that call starts nothing and names the command for a person to run. A value that is none of the three disables the feature, with a warning, rather than taking the default as other on/off settings do. Unset, it is off in an install that another program manages (the `cpersona-managed-by` file, below). Updating is never automatic with any value |
| `CPERSONA_UPDATE_CHECK_INTERVAL_SECONDS` | `86400` | How long that verdict stays usable, cached in `update-check.json` beside the database — a restart inside the window makes no request |
| `CPERSONA_EPISODE_PENALTY_ENABLED` | `false` | Episode boundary penalty ([contract §3](behavior-contracts.md#3-episode-boundary-penalty)) |
| `CPERSONA_EPISODE_DECAY_RATE` | `0.01` | Penalty decay rate per hour before the boundary |
| `CPERSONA_EPISODE_DECAY_FLOOR` | `0.5` | Penalty floor (older memories are at most halved) |
| `CPERSONA_PRIOR_FAR_WEIGHT` | `1.0` | What a vote from the far list is worth, from `0` to `1`, in both fusions ([one prior function](PRIOR_FUNCTION_DESIGN.md#2-the-prior)). Only meaningful when `CPERSONA_VECTOR_REACH` is set above the window; `1` is the unpriced far vote, and `0` takes the far list out of both fusions, so the region between the window and the reach is not scanned. It does not move the far seats, which still start where the reach ends; with them on, set `CPERSONA_VECTOR_REACH` to `0` to turn the reach off |
| `CPERSONA_PRIOR_AGE_RATE` | `0` | Rate of the age weight `max(floor, 1 / (1 + age_hours × rate))`, which reorders the rows the quality gate admitted and never admits or removes one. `0` turns it off, and a `deep` recall does not apply it |
| `CPERSONA_PRIOR_AGE_FLOOR` | `0.3` | Floor of the age weight |
| `CPERSONA_PRIOR_AGE_ANCHOR` | `newest` | Where age is measured from: the newest memory in the recall's scope (`newest`, so an idle store ranks as it did when last used) or the current time (`now`) |

The generic aliases `EMBEDDING_MODE` / `EMBEDDING_HTTP_URL` / `EMBEDDING_MODEL`
/ `EMBEDDING_API_URL` / `EMBEDDING_API_KEY` are also accepted, and the
`CPERSONA_`-prefixed form wins when both are set. `EMBEDDING_API_KEY` is not used in
the `http` mode, so that a provider's key is not sent to an embedding server.
The marketplace catalog and the Quick Start use the generic names.

**If you package CPersona** in an environment your program builds and updates
itself, write a text file named `cpersona-managed-by` at the root of that
environment (Python's `sys.prefix`) before you start the server. Its first line
is your program's name as people know it, in UTF-8 and at most 80 characters.
CPersona then makes no update request unless `CPERSONA_UPDATE_CHECK` is set,
shows no install command, installs nothing on `check_update(apply=true)`, and
names your program as the one that updates it. A file whose first line cannot
be used as a name still counts. It is a file and not a setting because the
clients of one store must run with the same settings: a variable only your
program sets would shut the person's other clients out.

The clients of a store share [one server](local-service.md), and these answers
describe the environment that server was started from, not the client's own. When
an install without the file started it, the app's client sees that install's
update check and command; when the app started it, the person's other clients are
told to update through the app.

## Reconstruction count

Declare `count` on each `reconstruct` call. It limits **assembled recall items**,
not stored rows or retrieval depth. With no count configuration or call argument,
the ceiling is **10** (or the configured maximum, when that is lower).

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_RECONSTRUCT_DEFAULT_COUNT` | `10`, or `CPERSONA_RECONSTRUCT_MAX_COUNT` if that is lower | Ceiling used when the caller omits `count`. 10 from 2.6.0, the count the recommended configuration was measured with; set explicitly above the maximum, it is a startup error |
| `CPERSONA_RECONSTRUCT_FORCED_COUNT` | *(unset)* | Override the caller's count and the default for every call; still a ceiling, never a fill target |
| `CPERSONA_RECONSTRUCT_MAX_COUNT` | `10` | Absolute ceiling; requests above it are clamped and reported. Under `mode: "pro"` the ceiling is at least 15, Pro's own window, whose cap bounds the payload in tokens instead; a forced count still applies. This is an experimental limit, not an empirically optimal count |
| `CPERSONA_RECONSTRUCT_ADJACENCY_SECONDS` | `60` | How close in time, in seconds, candidates from the same source in the same project and channel must be to bundle into one item. The burst is measured from its first row, so a run of short gaps does not join hours of conversation. `0` turns this bundling off |
| `CPERSONA_RECONSTRUCT_QUOTE_CHARS` | `800` | An item's head quote: the parts of its record that matched, filled in ranking order up to this many characters and shown in text order — the same filling as the recall excerpt. A record no longer than this is quoted whole. `0` quotes the single governing passage instead, cut at the preview tier, as before 2.6 |
| `CPERSONA_RECONSTRUCT_FULL_QUOTES` | `5` | How many items, from the first, take the full head quote size above. Since 2.6.4 |
| `CPERSONA_RECONSTRUCT_TAIL_QUOTE_CHARS` | `400` | The head quote size of every item after those. Left unset it follows a lower `CPERSONA_RECONSTRUCT_QUOTE_CHARS` down; a value set explicitly must be above 0 and at most `CPERSONA_RECONSTRUCT_QUOTE_CHARS`, or the server stops at startup. Equal to it quotes every item alike, as before 2.6.4. Since 2.6.4 |
| `CPERSONA_RECONSTRUCT_SEQUENCE` | `items` | The payload sequence the budget cuts under `mode: "full"`; `lite` and `pro` cut `whole` whatever this is set to. `items` is every head quote in item order, then each item's excerpts in turn. `evidence` places every passage of the items' head records in one order across records and cuts that: an item's head quote is the passages of its record the cut took, shown in text order, and an item none of whose passages fit is not returned ([evidence allocation](EVIDENCE_ALLOCATION_DESIGN.md)). `whole` is the same order behind a floor drawn by length: every head record no longer than a quote (`CPERSONA_RECONSTRUCT_QUOTE_CHARS`) first, whole, in item order, then the passages of the longer records in the evidence order. Raising the budget still never removes a passage. Read only while `CPERSONA_RECONSTRUCT_QUOTE_CHARS` is above 0. Experimental. Since 2.6.5a1; `whole` since 2.6.5a3 |
| `CPERSONA_RECONSTRUCT_DEFAULT_BUDGET` | `4000` | Payload budget in characters of quoted text when the caller omits `budget` under `mode: "full"` (`lite` reads 2,800 characters, and `pro` as much as its cap holds); the window's head quote sizes summed when that is more. Left unset it rises to one preview-tier excerpt and follows a lower `CPERSONA_RECONSTRUCT_MAX_BUDGET` down. Provisional until the count and budget sweep chooses it |
| `CPERSONA_RECONSTRUCT_FORCED_BUDGET` | *(unset)* | Override the caller's budget and the default for every call |
| `CPERSONA_RECONSTRUCT_MAX_BUDGET` | `20000` | Absolute budget ceiling; requests above it are clamped and reported. Left unset it rises to one preview-tier excerpt when `CPERSONA_RECALL_PREVIEW_CHARS` is larger. A default or forced value set above it, or any value set below one preview-tier excerpt, stops the server at startup |
| `CPERSONA_RECONSTRUCT_TOP_K` | `20` | Candidates the recall under `reconstruct` hands to bundling when the call omits `top_k`. Independent of `count` by design; capped by `CPERSONA_RECALL_LIBRARY_MAX_LIMIT` |
| `CPERSONA_RECONSTRUCT_MAX_HOPS` | `2` | Relation hops the walk follows under `mode: "full"`, the only mode that follows it, when the call omits `max_hops`. Above 5 it is lowered to 5, and the response says so |
| `CPERSONA_RECONSTRUCT_MAX_EVIDENCE` | `40` | Rows kept per item when the call omits `max_evidence`. Above 100 it is lowered to 100, and the response says so |

Precedence is `forced ?? requested ?? default`, capped by the maximum.
A default or forced value above the maximum is a startup error.
If `count=5` produces only two valid items, return two, with
`effective_count=5`, `returned_count=2` and a `shortfall_reason`.
`requested_count` and `count_policy` are added only when the server clamped
or forced the count; a count honoured as asked is not restated. Do not duplicate items, split a cluster or relax selection
to fill the window. Forcing a count does not change this rule.
Bundling uses deterministic provenance keys; it does not establish semantic
equivalence between arbitrary texts.

## Calibration and the quality gate

`calibrate_threshold` measures the stored vectors and sets two things: the
cosine floor of the vector arm, and the post-fusion quality gate
(`CPERSONA_FUSED_GATE_ENABLED`). The startup calibration and
`set_recall_precision` use the same defaults as a call that names nothing.

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_VECTOR_MIN_SIMILARITY` | `0.3` | The vector arm's cosine floor for an agent with no calibrated threshold of its own. A calibration without `agent_id` replaces it |
| `CPERSONA_RRF_THRESHOLD_FACTOR` | `0.5` | In `rrf` and `rsf` the vector arm admits rows down to the floor times this, because the fusion and the gate decide afterwards; `cascade` uses the floor itself |
| `CPERSONA_CALIBRATE_SAMPLE_SIZE` | `200` | Memories sampled when the call gives no `sample_size`; capped by `CPERSONA_CALIBRATE_MAX_SAMPLE` |
| `CPERSONA_CALIBRATE_METHOD` | `separation` | How the vector floor is placed when the call gives no `method`. `separation` picks the cosine that best separates random pairs from memories stored close together in time; `percentile` takes a quantile of the random-pair similarities; `zscore` takes their mean plus `CPERSONA_CALIBRATE_Z_FACTOR` standard deviations |
| `CPERSONA_CALIBRATE_PERCENTILE` | `0.95` | The quantile `percentile` uses when the call gives none. A value above 1 is read as a percent; one outside (0, 100] falls back to `0.95` with a warning |
| `CPERSONA_CALIBRATE_Z_FACTOR` | `1.0` | The `z` that `zscore` uses when the call gives none, clamped to ±10 |
| `CPERSONA_CALIBRATE_FLOOR` | `0.05` | The lowest value a calibration may set, for the vector floor and the gate alike |
| `CPERSONA_CALIBRATE_TEMPORAL_WINDOW_MIN` | `30` | Minutes within which two memories count as related, for `separation` and for the gate. With fewer than 10 such pairs, the vector calibration uses each sampled memory's nearest neighbour instead |
| `CPERSONA_CALIBRATE_ON_MODEL_CHANGE` | `true` | Recalibrate at startup when the stored calibration cannot be used: there is none, the corpus's embedding dimension changed, or the scoring version did. A change of `CPERSONA_RECALL_MODE`, or of whether confidence orders recall (`CPERSONA_CONFIDENCE_ORDERING=legacy` with confidence on), counts as a scoring change, because it changes the score the recall gate compares. With this and `CPERSONA_AUTO_CALIBRATE` both off, a stale calibration is not applied and `deep_check` reports it until `calibrate_threshold` runs |
| `CPERSONA_RECALL_PRECISION` | `balanced` | Where the gate sits on its calibrated curve: `strict` (fewer unrelated rows, more misses), `balanced` or `lenient` (fewer misses, more unrelated rows), weighting specificity 2.0, 1.0 and 0.5. `set_recall_precision` overrides it per agent |
| `CPERSONA_FUSED_GATE_BETA` | follows `CPERSONA_RECALL_PRECISION` | A raw specificity weight that replaces the named level |
| `CPERSONA_FUSED_GATE_SAMPLE_QUERIES` | `40` | Stored memories used as pseudo-queries in one gate calibration draw; each runs one recall |
| `CPERSONA_FUSED_GATE_CALIBRATION_DRAWS` | `5` | Independent draws per gate calibration. The gate applied is their median, so a calibration runs draws × sample queries recalls |

## Confidence score

With `CPERSONA_CONFIDENCE_ENABLED=true`, each returned row carries a
`confidence` value; under `CPERSONA_CONFIDENCE_ORDERING=legacy` it also orders
the result and keys the quality gate. These settings shape that value and
nothing else.

The score is `sqrt(c × t) × r × p`, or `sqrt(t) × r × p` for a row without a
cosine. `c` is the cosine rescaled between the floor and the ceiling below, `t`
the time decay, `r` the resolved factor and `p` the recent-recall penalty
(`CPERSONA_RECENT_RECALL_PENALTY` within `CPERSONA_RECENT_RECALL_WINDOW_MIN`).
`deep=true` sets `t`, `r` and `p` to 1.

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_COSINE_FLOOR` | `0.2` | The cosine that maps to `c = 0`; anything lower is 0 too |
| `CPERSONA_COSINE_CEIL` | `0.75` | The cosine that maps to `c = 1`; anything higher is 1 too |
| `CPERSONA_DECAY_RATE` | `0.005` | `t = 1 / (1 + age_hours × rate)`, never below the decay floor. Over a corpus spanning more than `CPERSONA_REFERENCE_HOURS`, the rate is divided by span / reference hours, so a store spanning months decays more slowly than one spanning a week |
| `CPERSONA_DECAY_FLOOR` | `0.3` | The lowest `t` of a row never recalled |
| `CPERSONA_DECAY_CEIL` | `0.5` | The highest that recalls can raise that floor |
| `CPERSONA_RECALL_BOOST` | `0.02` | How far recalls raise the floor: `ln(1 + recall_count) × this`, fading with the time since the last recall |
| `CPERSONA_BOOST_DECAY_RATE` | `0.002` | That fading: the raise is multiplied by `1 / (1 + hours_since_last_recall × rate)` |
| `CPERSONA_REFERENCE_HOURS` | `168` | The corpus span at which the decay rate applies as set |
| `CPERSONA_MIN_TIME_RANGE_HOURS` | `24` | The shortest corpus span the rate scaling assumes |
| `CPERSONA_RESOLVED_DECAY_FACTOR` | `0.3` | `r` for an episode archived as resolved; every other row has `r = 1` |

## Corpus scale caps

These bound work that grows with the corpus: index maintenance, health repair
and calibration sampling.

Each one is an absolute row count, sized against a corpus of roughly 10,000
rows, where it covered the whole thing. Against a 150,000-row corpus the same
number is a sample. A cap that takes effect never raises an error — it returns a
smaller answer. Raise these deliberately rather than waiting for a symptom.

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_VECTOR_INDEX_MAX_EXCLUDED_IDS` | `10000` | Rows the vector index may name as *holes* — rows it could not place in the file (a non-standard `created_at`) plus rows that carried no embedding when the build ran. They are read by id from the live table on every query. Past this many the index is not built at all, which leaves recall on the (correct, slower) full scan — the state a bulk import produces while its embedding backlog drains. The default covers 6.7% of a 150,000-row corpus; the worst case, every named hole having since gained an embedding, costs roughly 65 ms per query until the next rebuild absorbs them |
| `CPERSONA_REEMBED_ROW_CAP` | `5000` | Rows without an embedding that one `check_health(fix=true)` run re-embeds, and the ceiling on the `repairable` count it reports. Embedding happens before the write lock is taken, so this bounds prefetch wall time and the number of locked `UPDATE`s. Raise it to drain a large backlog in fewer runs: at the previous default of 500, a 50,000-row backlog took 100 runs, and while a backlog exceeds `CPERSONA_VECTOR_INDEX_MAX_EXCLUDED_IDS` the index cannot be built either |
| `CPERSONA_NEAR_DUPLICATE_ROW_CAP` | `5000` | Embedded rows `deep_near_duplicate` compares. The comparison is O(n²) in memory: measured on 1024-dimension vectors, 5,000 rows peak at 266 MB for about 100 ms, and 10,000 rows at 982 MB — which is why the default samples rather than covering a large corpus |
| `CPERSONA_INVALID_SOURCE_CLASSIFY_CAP` | `10000` | Offending `source` rows one `check_invalid_source_type` run classifies. The cost is JSON parsing per row (microseconds), so this can afford to be larger than the caps above. Past the cap the sample is incomplete and the check does not lower its own severity — the cap costs a verdict, not correctness |
| `CPERSONA_NORMALIZATION_SCAN_CAP` | `10000` | Rows `deep_unnormalized_content` reads per run. Unicode normalisation cannot be a SQL predicate — SQLite has no NFC function — so this is the check that must read the text to answer at all, and the cap is what keeps that from meaning "read the corpus". Past it the result says `complete: false` rather than letting a floor be read as a total |
| `CPERSONA_CALIBRATE_MAX_SAMPLE` | `5000` | Hard ceiling on `calibrate_threshold`'s `sample_size`, whatever the caller asks for. It feeds the same O(n²) matrix as the near-duplicate cap and exists to stop an unbounded value from exhausting memory for every agent on the connection, so raise it only as far as the machine can hold (see the measurements above) |

## Export and import

`export_memories` and `import_memories` write and read a file on the server's
machine, at a path the caller supplies.

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_EXPORT_DIR` | *(unset)* | The directory both tools' paths must stay in. When set, a path is accepted only if it resolves, symlinks followed, to this directory or to something under it; a sibling directory whose name merely starts with the same characters is outside it. When unset, only a path with a `..` segment is refused, and with an ACL file both tools then demand access to every agent ([ACL design](ACL_DESIGN.md)). With an ACL file the server does not start while this is the database's directory or one that holds it, whichever name it is given by: the server keeps files of its own beside the database, and a client limited to one agent could create one before the server does. A directory inside the database's directory is accepted |
| `CPERSONA_MAX_IMPORT_BYTES` | `104857600` | The largest file `import_memories` reads, in bytes (100 MiB). A larger file is refused before a line of it is imported, with an error that names this variable. `export_memories` has no such cap, so the export of a large corpus, or one written with `include_embeddings=true`, can be larger than an import accepts: raise this before restoring such a file |

## Operating context

An operator-owned file the server reads on demand, so edits apply without a
restart: instructions sent to every client at connect, the list of valid
`project_id` values and the `@auto` defaults ([design](OPERATING_CONTEXT_DESIGN.md)).
A missing or unreadable file leaves the feature dormant, and `check_health`
reports a file that does not parse.

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_OPERATING_CONTEXT` | *(unset)* | `off`, in any case, turns the feature off whether or not the file exists; any other value leaves it on |
| `CPERSONA_OPERATING_CONTEXT_PATH` | `operating-context.toml` in `~/.cpersona/` | The file to read; `~` is expanded |

## The local service

From 2.7 a client that launches `cpersona` over stdio is relayed to one server per
store on the same machine, started on first use and stopped when idle. See
[the local service](LOCAL_SERVICE_DESIGN.md) for what decides which service a
client uses and why a client with other settings is refused. A client whose
store is not named by a path (`:memory:`, or a `file:` name) gets a service
started for it alone, and a `cpersona` that is the first process of a container
stops its store's service before it exits
([the local service](local-service.md#what-a-client-start-does)). Nothing serves
a client in its own process: `CPERSONA_LOCAL_SERVICE=off`, which did up to
2.7.0a2, is not read from 2.7.0b1.

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_SERVICE_IDLE_MINUTES` | `30` | Minutes the service waits with no request and no connected client before it stops. `0` keeps it running until `cpersona service stop` |
| `CPERSONA_SERVICE_DIR` | `services` in `~/.cpersona/` | Where the services are recorded, with their tokens and logs (owner-only) |

## Remote (HTTP) transport

The default transport is stdio, where the MCP client owns the process and no
network is involved. Set `CPERSONA_TRANSPORT=streamable-http` to serve over
HTTP instead: one server, several clients, reachable over a network.

The server has no TLS of its own, and the HTTP transport needs an
authentication setting. [Using CPersona over HTTP](http.md) covers starting the
server, the TLS proxy to put in front of it, authentication, connecting clients
and OAuth sign-in. This section lists the variables.

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_TRANSPORT` | `stdio` | `stdio`, or `streamable-http` to serve over HTTP. An empty value is refused at startup rather than read as unset: stdio with no client attached exits at once without an error, and the container image defaults to `streamable-http`, so an empty override there would stop the server quietly |
| `CPERSONA_HTTP_HOST` | `127.0.0.1` | Bind address |
| `CPERSONA_HTTP_PORT` | `8402` | Bind port |
| `CPERSONA_AUTH_TOKEN` | *(unset)* | Bearer token required on every request |
| `CPERSONA_ALLOW_UNAUTHENTICATED_HTTP` | `false` | Run the HTTP transport with no authentication at all. Only the word `true` (in any case) turns it on, so that a value that merely looks true cannot switch authentication off: with `1`, `yes` or `on` the server still refuses to start the HTTP transport without `CPERSONA_AUTH_TOKEN` |
| `CPERSONA_ACL_FILE` | *(unset)* | Per-client capability mode: named bearer tokens with per-agent read/write grants, deny-by-default (see [ACL design](ACL_DESIGN.md)) |
| `CPERSONA_OAUTH_RESOURCE` | *(unset)* | Canonical resource identifier published in the RFC 9728 metadata and expected back from the client. Discovery stays off while this is empty (see [OAuth design](OAUTH_DESIGN.md)) |
| `CPERSONA_OAUTH_AUTHORIZATION_SERVERS` | *(unset)* | Whitespace- or comma-separated issuer URLs the client should authenticate against. Discovery stays off while none is listed |
| `CPERSONA_OAUTH_SCOPES` | *(unset)* | Scope advertised on the 401 and in `scopes_supported`. The client sends back exactly what is asked for, and the authorization server refuses a scope it does not define with `invalid_scope` — advertise only scopes your issuer defines |
| `CPERSONA_OAUTH_JWKS_URI` | *(unset)* | Where the issuer's signing keys are, for a provider whose metadata this server cannot read. Normally discovered from the issuer's own metadata; ignored unless exactly one authorization server is configured |
| `CPERSONA_ALIAS_LEDGER_FILE` | `alias_ledger.json` beside the DB | Where the per-subject alias ledger lives — the server-written `(issuer, subject) → alias` map behind `"per_subject": true` rows (see [OAuth design §12](OAUTH_DESIGN.md)). Defaults beside the database because the server writes it, unlike the operator-owned ACL file |
| `CPERSONA_HTTP_MAX_BODY_BYTES` | `4194304` | Budget for one request body, in bytes, counted as it arrives rather than read from `Content-Length` |
| `CPERSONA_HTTP_BODY_LIMIT_MODE` | `reject` | What crossing that budget costs: `reject` answers 413 and stops reading, `warn` reports it and leaves the refusal to the MCP transport, which is held to the same budget, `off` disables the accounting and the transport's limit |
| `CPERSONA_EXTERNAL_CONTEXT_MODE` | `warn` | What a `recall_with_context` entry whose declared field is not a string costs: `warn` reads that field as absent and names the entry in `context_field_issues`, `reject` refuses the call, `off` keeps the safe read and drops the report |
| `CPERSONA_FUTURE_TIMESTAMP_SKEW_SECONDS` | `300` | How far ahead of this server's clock a caller-supplied `timestamp` may be before a write treats it as wrong |
| `CPERSONA_FUTURE_TIMESTAMP_MODE` | `warn` | What a stamp past that allowance costs: `warn` stores the row and reports it in the log and in the write's own answer, `reject` refuses the write, `off` stores it silently |

**The body budget refuses a body past it.** Every other cap in this
server — `CPERSONA_MAX_CONTENT_LENGTH` and the rest — is applied by a tool
handler, which runs after the whole body has been received and parsed. Those
caps bound what is stored, and say nothing about what it costs to arrive.

`CPERSONA_HTTP_MAX_BODY_BYTES` is counted where the bytes appear, summed across
the chunks the server actually receives. A body sent in chunks with no
`Content-Length`, and a body whose `Content-Length` understates it, are both
measured by what arrived. The default of 4 MiB is roughly 29x the largest
single `store` this server can accept, and 10x a `recall_with_context` carrying
200 conversation turns, so ordinary traffic stays far below it.

The default mode is `reject`. A body past the budget is answered 413 and the
rest of it is not read. Until 2.7 the default was `warn`, which delivered the
body whole, and under it nothing bounded how much of one request body the
server held, whatever the caller's grants.

The MCP transport buffers a request body before it parses it, and it is held
to the same budget in every mode but `off`. A body whose `Content-Length`
declares it past the budget is refused there before any of it is read. Under
`warn`, a body that arrives past the budget without declaring it is logged and
then refused by the transport. A crossing found while a body is read is logged
at the 1st, 10th, 100th, 1,000th occurrence and on at each power of ten, so the
line neither floods nor disappears.

`off` disables the accounting and the transport's limit together, so nothing
bounds a request body. If your traffic needs more than 4 MiB, raise
`CPERSONA_HTTP_MAX_BODY_BYTES` instead.

The local service that a stdio launch relays to holds each message to the same
budget, so a message past it is answered with an error instead of being served.

**A context entry states its shape now.** Each entry in
`recall_with_context`'s `external_context` declares five string fields —
`role`, `content`, `name`, `user_id` and `timestamp` — and until 2.5.12 the
schema named only the first two. The other three were read all along, so a
caller working from the schema had no way to know that a `timestamp` was
consulted at all. An entry sent without one merges into the undated group that
sorts ahead of every dated message.

A field that is present but not a string names nothing the field can mean, so
it is read as absent and the entry merges without it. The response then carries
`context_field_issues`, naming the entry's index and the fields, so nothing is
absorbed silently.

Set `CPERSONA_EXTERNAL_CONTEXT_MODE=reject` to refuse such a call instead. The
default stays `warn` because no payload that works today should stop working in
the release that first states the rule. Fields the schema does **not** declare
are still accepted and ignored, so a caller carrying its own bookkeeping
alongside these keeps working.

**A timestamp ahead of the clock is a claim, not a small error.** `store` takes
the `timestamp` a caller supplies, and the confidence curve reads
`max(0, now - timestamp)`. A row stamped in the future is therefore scored as
one written this instant, and it never decays, because tomorrow it is still
ahead.

The larger effect is on the other rows. The corpus span scales the
decay *rate*, so a single row stamped 2099 can widen a three-week corpus to
seventy years and flatten the time axis for every other row in the scope.

The allowance exists because a caller's clock is not this one. A stamp is
generated on another host and arrives after a network hop, so a correct client
can legitimately name a moment a little ahead of the moment the server reads
it. `CPERSONA_FUTURE_TIMESTAMP_SKEW_SECONDS` is what separates that from a stamp that is wrong. Exactly `now + allowance` is accepted; only what is
past it is reported.

The default mode is `warn`, so that the allowance can be checked against real
traffic before anything is refused. The row is stored as it always has been,
the write's answer carries `timestamp_ahead_of_clock`, and the log names the
setting to change. Set
`CPERSONA_FUTURE_TIMESTAMP_MODE=reject` to refuse such a write instead. Both
paths are tested: enabling enforcement changes a setting, not a code path.

`archive_episode` applies the same rule to the history timestamps it keeps as
the episode's start and end, because those are what the episode is scored and
ordered by. The allowance, the modes and the log line are the same; under
`warn` its answer carries `timestamp_ahead_of_clock`, and `reject` refuses the
archive.

Two things are deliberately outside this setting.

A restore (`import_memories`) reports such rows and imports them anyway, in
every mode: `future_timestamps` counts the memories and
`future_episode_timestamps` the episodes whose start or end is ahead. An
export must be able to come back exactly as it left, and refusing here would
make the round trip lossy for precisely the rows worth inspecting.

An unreadable stamp is not reported by this finding either: `invalid_timestamp` reports that row. Unreadable means no reader of the column can place it. A
spelling only SQLite's date functions read — a Julian-day number such as
`2500000`, 30 February, a lower-case `z` — is judged the way SQLite reads it,
because the `future_timestamp` check and the time filters read it that way:
`2500000` is 2132 to them. Such a stamp that is not ahead of the clock (`now`,
say) is still `invalid_timestamp`'s, and `fix=true` replaces it with the row's
`created_at`.

`store` keeps none of these spellings. Since 2.7.0b1 it refuses, in every mode,
a stamp this server's own parser cannot read, and the refusal names the form to
send: an ISO-8601 time, read as UTC when it has no offset. Such a stamp reaches a
store only through a restore, which takes it as described above, or from a
version before 2.7.0b1.

For rows already stored, `check_health` reports `future_timestamp`, and
`fix=true` restores each one from its own `created_at` — the insertion time the row still records correctly — leaving locked rows untouched. Episodes are
`future_episode_timestamp`'s: `fix=true` restores a start or end that is ahead
from the episode's own `created_at` the same way.

### The stdio proxy

`python -m cpersona.proxy_stdio` lets a client that speaks only stdio use a
server running the HTTP transport over https: it forwards each message it reads
to that server, sending `CPERSONA_AUTH_TOKEN` as the bearer token.
[`cpersona proxy --remote ID`](http.md#a-server-registered-in-cpersona) is the same
proxy for a server registered in the desktop app CPersona+. It takes the address and
the token from the app and reads neither `CPERSONA_REMOTE_URL` nor
`CPERSONA_AUTH_TOKEN`.

| Variable | Default | Description |
|----------|---------|-------------|
| `CPERSONA_REMOTE_URL` | (none) | The server's https MCP endpoint. The proxy uses no other address: over plain http, to a name or an address on this machine or another, whatever listens there would receive the token, such as another account that took the port while the server was stopped. For any other value, and when it is unset, the proxy sends nothing and answers each request with what to use instead: the `cpersona` command with the server's `CPERSONA_DB_PATH` for a server on this machine, which relays to the local service, or the https address of a server on another machine or in a container or virtual machine. It follows no redirect, and its log shows the URL without its user, password and query |
| `CPERSONA_PROXY_MAX_INFLIGHT` | 8 | Messages read from stdin but not yet answered, which also caps concurrent requests. A value below 1 is taken as 1 |

## Recall fusion mode (`CPERSONA_RECALL_MODE`)

- **`rrf`** (default) — Reciprocal Rank Fusion. Merges the vector and FTS
  channels by rank alone. Robust and scale-free, but it discards score
  magnitude.
- **`rsf`** — Relative Score Fusion. Min-max-normalizes each channel's raw
  score per query (cosine for vector, bm25 for keyword) and sums them, so the
  keyword channel's bm25 magnitude survives the merge. **Recommended for
  topic-drift-prone or space-less language (e.g. Japanese) contexts**, where
  that magnitude is the discriminating signal `rrf` flattens away (≈
  Weaviate's `relativeScoreFusion`; see the ClotoCore
  `RECALL_CONTAMINATION_AB_2026-06-14` report §10–12).

  Note what the normalization costs. It pins each channel's lowest-scoring row
  to 0.0, and a channel that returns a single candidate pins that row to 1.0.
  A fused score therefore places a row among the candidates retrieved with it,
  rather than measuring its similarity to the query.

  Autocut does not act on that pin — it fires only on similarity-scale signals
  ([contract §6](behavior-contracts.md#6-autocut-fires-only-on-similarity-scale-signals))
  — but the quality gate still compares the fused score against a cosine-scale
  threshold. So with `CPERSONA_CONFIDENCE_ENABLED=false`, which is the default
  and what the [CJK guidance](operations.md#japanese-and-cjk-corpora) assumes,
  a strongly matching row can be dropped for being the weakest of a strong set,
  and a weak lone match can pass. Turning confidence on under
  `CPERSONA_CONFIDENCE_ORDERING=legacy` moves the gate onto the confidence
  score and avoids this, at the cost described just below. `rrf` remains the
  default.
- **`cascade`** — sequential channel fill (legacy).

**From 2.6.0a7, `CPERSONA_CONFIDENCE_ENABLED=true` does not change the order
you get back.** The fusion mode decides it, and the confidence value is
returned beside each row. Under `CPERSONA_CONFIDENCE_ORDERING=legacy`, the
behaviour of earlier releases, confidence scoring re-sorts the result set and
the quality gate keys on the confidence score rather than on the fused one.

Measured on a 1,545-document corpus with 394 queries: with confidence on under
that legacy behaviour, `rsf` and `rrf` returned the same rows in the same order
for **all 394** queries; with it off, the two agreed on fewer than 10%.

So under `legacy`, if you set a fusion mode expecting a ranking change, either
leave confidence off, or expect the mode to affect which memories are
considered and not the order they come back in. Under the default `fusion`
ordering the mode decides the order whether confidence is on or off.