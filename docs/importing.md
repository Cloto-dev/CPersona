# Bringing in files and other tools' memories

> **Applies to: CPersona {{ version_line }}.**

## Corpus indexing and sync patterns

CPersona's primary design center is memory that accrues from conversation.
Using it as a **search index over canonical Markdown files** works, but two
facts shape the correct pattern. CPersona is a **passive server** — it watches
no files, and ingestion is always caller-driven — and dedup is **skip, not
upsert** ([contract §5](behavior-contracts.md#5-dedup-semantics-skip-not-upsert)).

**Pattern A — rebuild the index as a disposable projection (recommended
first).**

1. Give the index a **dedicated `agent_id`** (for example `md-index`). Do not
   mix index chunks into a conversational agent's memory. A separate agent also keeps the episode boundary from affecting the index.
2. When the source documents change: `delete_agent_data(agent_id="md-index")`,
   then re-`store` every chunk.
3. **Re-run `calibrate_threshold` after each rebuild**, and re-apply
   `set_recall_precision` if you use it. `delete_agent_data` discards that
   agent's calibration state along with its rows. If the rebuild is a nightly
   batch, make the recalibration part of the batch.
4. Cost: re-embedding a few thousand chunks on CPU takes minutes to tens of
   minutes, depending on the environment. In exchange, no diff logic is needed, and the index matches the source once the rebuild finishes.

    It does **not** match during one. `delete_agent_data` commits before the
    re-`store` begins, so a recall issued inside that window sees a partial
    index or none at all. Run rebuilds when nothing is querying, or build
    under a second `agent_id` and switch readers over when it is complete.

**Pattern B — differential updates with an external content-hash ledger.**

1. `store` each chunk with a stable `msg_id` (for example `path#heading`) and
   the source document in `source.id`. The `source_id` recall argument then
   doubles as a per-document filter: a value that ends in a letter or digit
   (`docs/a.md`) matches that one document exactly, and a value that ends in a
   delimiter (`docs/`) matches every document under it.
2. Keep a caller-side ledger of `key → content hash`, and process only chunks
   whose hash changed.
3. **Changed chunks must go through `update_memory`**, or `delete_memory` plus
   `store`. Re-storing changed content under the same `msg_id` is skipped without a warning. Unchanged chunks may be re-submitted blindly, because
   exact-match dedup guarantees that is harmless.

Prefer A until the corpus is large enough for rebuild time to become a problem. It
has no ledger to corrupt and no drift mode.

# Bringing in memories another tool keeps as files

`cpersona import` reads a folder of memories another tool wrote and reports what
bringing them into CPersona would carry: how many records, which fields came
across, which lines are held back and why. A profile says how the tool lays the
folder out; `claude-code-auto-memory` is shipped. Without `--write` the command
reads and reports, and writes nothing.

```bash
cpersona import <folder> --profile claude-code-auto-memory
cpersona import <folder> --profile <name> --write --agent <agent_id> --dry-run
cpersona import <folder> --profile <name> --write --agent <agent_id> --out run.jsonl
cpersona import <folder> --profile <name> --write --agent <agent_id> --remote --out run.jsonl
```

`--write` sends the records to the store through its local service
([the write route](LOCAL_SERVICE_DESIGN.md#the-write-route)), so they are
embedded with the store's own settings. The store is the one `--db` names, else
`CPERSONA_DB_PATH`, else the only store a server has opened; with several, the
command asks which and does not guess. A client must have used the store through
its service once, since that is how the settings a service needs are known.
`--dry-run` asks the store what the write would do and changes nothing: not the
store, and not the records file.

`--remote` sends `--write` and `--remove` to the server at `CPERSONA_REMOTE_URL`
(its https MCP address, as the [stdio proxy](http.md#connect-clients) is given it) with
`CPERSONA_AUTH_TOKEN`, instead of to a store on this machine. The server embeds
the records with its own settings. It takes writes when its write route is on
(`CPERSONA_HTTP_WRITE_ROUTE`, off by default), and each one is the tool call its
MCP endpoint would take from the same token. The token goes only to an https address,
and a redirect is not followed. A records file names the server by its address,
so a later run against another store refuses it.

A profile sets one of two modes, and `--mode` overrides it. They differ in what a
later run may change:

- **`index`**: the files stay the original. A later run that is given the earlier
  run's file (`--previous run.jsonl`) reads the row of every record and writes
  over the ones that do not hold what the file says now, adds new records, and
  deletes the rows of records that are gone. This is Pattern B with the command
  keeping the ledger.
- **`import`**: the store's copy becomes the original. A later run only adds.
  What changed or went missing in the source is counted and left alone. A later run reads what was imported from the earlier run's file: without it, a file
  that was renamed or edited since is imported again.

In both modes a row belongs to a name. A record's id is made from where the
record is (the shipped profile makes it from the file's name), and nothing
follows a file from one row to another, because a move can only be guessed from
two texts being equal. So when a file is renamed:

- In `index` mode it is a record that is gone and a record that is new: a row is
  added under the new id and the old row is deleted. What was attached to the
  old row (a lock, an association, a folder) does not come along, a record
  without a recorded time is dated again, and whatever refers to the old row by
  its number no longer finds it.
- After an `import` nothing is written: the text is already in the store, under
  the name it was imported under. If the file is edited under its new name
  later, it is a file the store has not seen, and it is imported as a new
  memory. Two files with the same text are one memory to an import: the second
  is imported only when the store did not take the first.
- After an `import`, a new file under the name of one that was imported is taken
  for that file with a change, and is not imported. Give it another name.
- A new file that takes a name which already has a row uses that row, with
  whatever is attached to it.

The report's comparison with the earlier run counts a file whose text is
unchanged under another name as moved, so that a rename can be seen for what it
is; what happens to its row is as above.

The records file (`--out`) is what a later run works from. After a write it
lists what the store holds for the folder: each record as its row was last
written, with the row's number, and in its first line the folder, the store and
the agent. Keep one file for a folder and give each run the file the run before
it wrote (`--previous`, and the same path as `--out`): an older file does not
name the rows written since, and a run that is given it cannot delete them when
their files go. A line changes only when the store has answered for its row, and
a row that was not deleted keeps its line, so a run that stopped part way, a
locked row and a run that read no records all leave a file from which the next
run finishes the work. A dry run does not write the file. The command does not
write over a file that lists rows unless that file is the run's `--previous`.

The file says which row to look at, and the store says whose the row is. Before
a row is written over or deleted, and before a row the store already held is
taken as a record's, the command reads it: it must belong to the agent, carry
the record's id, and say in its metadata that an import of the same folder, in
the same mode, wrote it. A row that does not is left as it is and listed: a
memory an agent stored by hand under the same id, or one that came from another
folder with a file of the same name. So:

- A file is refused for another folder, another mode, another store or another
  agent than the one it was written for, and for a profile that gives the source
  another name. Without `--previous`, a run settles every record with the store
  it is given, and finds the rows an earlier run wrote there. It cannot tell
  what has left the folder, so it deletes nothing: the row of a file that was
  removed or renamed stays until a run is given the records file.
- A run that read no records deletes nothing. Pointing the command at the wrong
  folder cannot empty a store.
- A file that is in the folder and could not be read (saved in another encoding,
  emptied) keeps its row. In `index` mode the report lists it and the command
  exits 1; after an `import` it is counted with the files that changed.
- A file that could not be read and has no row is listed, and the command exits
  1: nothing in the store stands for it.
- While any file whose text is not known is in the folder (another encoding, no
  permission to read it, an id another file gives too), nothing is deleted: it
  may be a file that was renamed. The report names it. An empty file and a link
  that leaves the folder hold no record, and do not hold the deletion of other
  rows up. Rows are still added and written over meanwhile, since that leaves
  every row in place. If the unread file is a renamed one and its old name is in
  use again, the old name's row then holds the new file's text, and the renamed
  file's text is in the store again once the file can be read.
- A file renamed, without a change, to a name the store does not take (an id
  under which an agent stored a memory by hand, a name longer than the route
  allows) keeps its old row, so that its text stays in the store. The report
  lists both. The text is compared as a whole, so this does not cover a file that was edited in between.
- The shipped profile passes over the `._name` companion files that macOS writes
  on volumes of other file systems.
- A locked row is not deleted. After a rename the text is then in the store
  under both names until the row is unlocked, and the report says so.
- When a profile takes ids from the files and two files give the same id,
  neither is written until one of them changes.
- A record with a line that is held back is not written. If it has a row from
  an earlier run, the row stays as it was.
- In `index` mode a row that was deleted or edited in the store by other means
  is written again, since the files are the original. After an `import` it stays
  as the store has it.
- A record the service does not take (longer than its request budget, or with an
  id longer than the route allows) is listed, and the rest of the run goes on.

`cpersona import --remove run.jsonl --agent <agent_id>` deletes the rows a run's
file names, which is how a run is undone as a whole, and leaves in the file the
rows it could not delete. It takes `--dry-run` too. It deletes a row the run
wrote even if the memory was edited in the store since. When the service does
not answer a request to add records, or the run stops before it has read every
answer, the service may still have added them, so the file notes for those
records that the answer is missing (`"unanswered": true`). The next
run finds their rows; `--remove`, and a run that deletes, ask the store about
such a line before dropping it. The file of a run that only read names no rows,
and `--remove` deletes nothing for it.

The command exits 0 when every step succeeded, 1 when the store
refused something, a file could not be brought in or the run stopped (the report
lists what), and 2 when it was not given what it needs: that includes a records
file (`--out`) that could not be written, which is found before anything is
sent. Interrupting the command from the keyboard stops the run like any other
stop: it reports what it did and keeps the records file. It then ends as an
interrupted command does, so a script that runs it for one folder after another
stops as well.

What a rewrite does not change: a row keeps the time and the metadata it was
first written with (`update_memory` replaces the content only), so after an edit
the row's `imported_from` still describes the record as it first came in.

In `index` mode a run with `--previous` reads each row once, so it makes about
one request for each record and a few for what it writes. The command compares a
row with the record as the store would keep it, using this machine's
`CPERSONA_MAX_CONTENT_LENGTH`; if the service runs with another value, a record
longer than the smaller of the two is written again on every run.

A record with no time that a machine recorded is dated when it is written, and
its metadata says so (`imported_from.time_source` is `none`). A date a person or
an assistant only wrote into the text is never put in `timestamp`.
