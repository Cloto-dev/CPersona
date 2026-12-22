# Index files

> **Applies to: CPersona {{ version_line }}.**

## The contiguous vector index

The local vector scan reads every embedding in its window out of SQLite one
row at a time, and that read — not the arithmetic — is where the scan's time
goes. The contiguous index is a file beside the database holding the same
embeddings in the layout the computation needs, so the scan reads them in one
pass. Same rows, same scores, same order: only the latency changes. On the
reference machine at 100,000 rows, the vector arm went from 604 ms to 77 ms.

There is one index per table. Memories and episodes are scanned separately, so
each has its own file, and each is built and checked on its own. An unindexed
episode table costs more per query than an indexed memory table five times its
size, so a deployment that builds one should build both.

**It is a derived artifact.** The database is the only source of truth. The
index is a projection of it and is treated the way a cache is treated: not
backed up, never repaired, safe to delete at any time. If anything about it
looks wrong, delete the file and build again.

**It is read through a change log.** A row the file holds can change after the
build: `update_memory` replaces its text and vector, the missing-embedding repair
fills its vector, a re-tag moves it, a repair rewrites a time, or it is deleted.
Triggers log the id of every such row, and a query reads those rows from the
database instead of the file, so the answer is the one the scan gives. The log
runs only while an index file exists: `build` turns it on, and the server turns
it off at startup when no file is left. An index file written before the log
existed is refused as unusable; build it again after upgrading.

`delete_agent_data` removes it along with the rows it held, but only when the
caller's grant covers every agent (always, with no ACL): the file holds every
agent's rows, so a grant on one agent does not reach it. After a purge under
a grant on one agent the file stays until its next build, and the purged rows are not
served from it in the meantime, because recall reads every candidate back from
the database. A build the server was running when a purge removed the file
discards its output rather than put the purged rows back. The `build` command
runs in a process of its own and is not ordered against a purge, so run it
again if a purge happened while it ran.

**Building it** is an operator action. Nothing in the running server builds or
refreshes the index. The entry point is a command, made for a cron job or a
systemd timer:

```bash
python -m cpersona.vector_index --db "$CPERSONA_DB_PATH" build
python -m cpersona.vector_index --db "$CPERSONA_DB_PATH" --table episodes build
python -m cpersona.vector_index --db "$CPERSONA_DB_PATH" status
python -m cpersona.vector_index --db "$CPERSONA_DB_PATH" --table episodes status
```

`--table` selects the file (`memories` is the default).

`build` reads the rows without writing them and replaces the index
atomically. Its one write is the change log's switch: it turns the log on before
it reads, and afterwards drops the log rows every index file present already
holds. The server picks the new file up on its next query, with no
restart. It exits 0 when it built the file, and 1 when it did not, printing the reason: a corpus
with no embedded rows, one that carries two embedding widths at once (the
transient state of a model change; build again when the re-embedding has
finished), or a database no server has migrated yet (start the server once).

`status` reports whether an index is present and usable, how many rows it
holds, and how many rows have been written and changed since it was built. It also reports
how many rows every query reads from the database instead of the index
(`rows_read_exactly`). That count includes the rows written or changed since the build,
and the rows the build named because it could not hold them: rows whose
`created_at` is not in the standard form (`excluded`), and rows with no
embedding yet (`unembedded`). A named row costs a read only once it has an
embedding, and filling missing embeddings is what `check_health` with
`fix=true` does. So after that repair, `rows_read_exactly` can grow while
`rows_since_build` stays at 0. It exits 1 when there is no index, and 2 when
the file exists but cannot be used, which includes a change log that can no longer confirm it is current. Add `--json` to either for a
machine-readable line.

**For memories, `build` also writes the coarse index**, a second derived file
beside the first (`<database>.memories.coarseindex`). It holds the same rows,
each reduced to one bit per dimension, and it is read only by the reach
described in [Binary coarse search](BINARY_COARSE_SEARCH_DESIGN.md): the far
seats, when turned on, and a time cue's search of its period past the scan
window, which since 2.6.4 uses the file by default when it exists. It is
handled like the contiguous index: never backed up, never repaired, safe to
delete, and removed by a purge under the same rule. With both files,
`build` exits 0 only when both were built. `status` reports the coarse index
under `coarse` without changing its own exit code, because nothing reads the
coarse index unless a setting asks for it.

**When a setting does read it, health reports it.** With
`CPERSONA_FAR_SEATS_ENABLED=true` or `CPERSONA_CUE_COARSE_ENABLED=true`, and an
agent holding records past the scan window, a recall that cannot use the coarse
index reads the stored vector of every one of those records from the database:
the answer is the same, and the cost grows with the store instead of the window.
`check_health` raises `coarse_index_absent` (with the records past the window and
the bytes a recall reads), `coarse_index_unusable`, `coarse_index_dimension_drift`
or `coarse_index_log_refused` as warnings, and `coarse_index_tail_grown` as an
observation, and says nothing while both settings are off or the store fits the
window.

With `CPERSONA_CUE_COARSE_ENABLED` unset, its default, a time cue reads only the file: without a usable one the part of a period past the window is not
searched, and the recall says so in `time_cue.remainder`. While the far seats
are off, no recall then pays for a missing file, so the same four states are
reported as observations (info), not warnings. A recall that searches vectors locally, whose scope holds 1,000 or more
records with a stored vector past the window and no file, also carries a
`suggestion`, once per session, for the agent to relay to the user. Building the file is never automatic. `check_health(checks=["coarse_index"], fix=true)` builds the file again, from
the first record past the window;
it holds every agent's records, so the repair asks for write access to every
agent. The findings reach `get_session_findings` like every other check's, so monitoring can report the cost before it shows as latency. Whether a
finding leads to the repair is the monitor's decision, not the server's.

**What happens between builds.** The index records the highest row id that existed when it was built. Rows written after that are not in it, and are not
lost: every query reads them from the database exactly as the scan always did,
and merges them with the indexed rows. Rows it holds that changed since are read
the same way, through the change log.

So a late rebuild never changes an answer. It only grows the part of each query
that is still read row by row, until latency drifts back toward the unindexed
figure. Rebuild frequency is a performance setting, not a correctness one.
Nightly is a reasonable default, hourly for a corpus that grows fast, and
`status` shows how far behind the index is at any moment: `rows_read_exactly`.

**When the index is not used.** The scan the index replaces is still there,
and is the fallback. Recall falls back to it — slower, and still correct — when
the file is missing, when it fails its own integrity check, when the query
vector's width does not match the index, and when the change log cannot confirm that the file is current: the log was turned off or restarted since the build, a later build
dropped changes this file needs, or the schema changed since.

Each of these is reported where an operator reads health. `check_health` raises
`vector_index_absent` (with the count of rows it would cover) when there is no
index, `vector_index_unusable` when the file cannot be trusted, and
`vector_index_log_refused` (with the `reason`) when the change log cannot confirm it is current — one line per table, each naming its `table` — and the server logs a
warning on every query it had to hand back to the scan. The read API's `state`
route (`GET /api/v1/state`) gives the same state of all four index files at
once, with each file's size and rows, to a caller who reads every agent.

An index that had been unusable for a week without anyone noticing would
otherwise read as "somehow not faster", which is the failure the reporting
exists to prevent.

There is no configuration for the index. Its path is derived from
`CPERSONA_DB_PATH`, and the scan window it serves is the same
`CPERSONA_MAX_MEMORIES` the scan uses.

## The block index file

Unless `CPERSONA_BLOCK_INDEX=false`, the block arm reads its rows from a third
derived file, `<database>.blocks.blockindex`, instead of reading up to 250,000
rows out of SQLite on every recall. The answer is the same either way
([contract §3](BLOCK_CANDIDATES_CONTRACT.md#3-decisions)); only the time
differs. Like the other two files it is never backed up, never repaired, safe to
delete, and removed by a purge under the same rule.

The file takes 28 bytes per block row plus one bit per dimension of the model:
124 bytes with a 768-dimension model, 156 with a 1,024-dimension one. On Linux
and macOS it is mapped, so the operating system pages in what a recall reads; on
Windows it is read into memory whole. To run without it, set
`CPERSONA_BLOCK_INDEX=false` and restart: the server stops the log at startup,
recalls read SQLite, and the file can be deleted.

You do not build it by hand. While the setting is on, the server keeps a log of
the records whose blocks change, and its queue builds the file at startup and
after it writes blocks, whenever the file is absent, unusable or too far behind
that log; one build is queued at a time. Until a build finishes, recalls read
SQLite. With the task queue disabled, or to build it now:

```bash
python -m cpersona.block_index --db /path/to/cpersona.db build
python -m cpersona.block_index --db /path/to/cpersona.db status
```

`status` says whether a recall can read the file now (`current`) and how far the
log has moved since the build (`changes_since_build`). It exits 1 when there is
no file, and 2 when the file exists but cannot be used. To see which read served
a particular recall, ask for its trace (`trace=true`) as a caller that reads
every agent: `block_source` says `file`, or `sqlite` with the reason the file
was not read ([recall trace](RECALL_PROCESS_DESIGN.md#12-shape-trace_version-2)).

`check_health` reports `block_index_absent`, `block_index_unusable` and
`block_index_behind` as observations while the setting is on: every recall
still gets its answer, from SQLite. With the setting off, the one finding is
`block_log_without_index`, a log left running (for instance by a build from the
command line) that adds a row to every block write with nothing to read it;
`check_health(checks=["block_index"], fix=true)` stops it, and so does starting
the server with the setting off.
