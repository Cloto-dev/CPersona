# Command line

> **Applies to: CPersona {{ version_line }}.**

The `cpersona` command runs the server, and its subcommands work on a store
from a terminal. `python -m cpersona` runs the same command. Each row links to
the page that describes the command in full.

| Command | What it does |
| --- | --- |
| `cpersona` | Starts the server. Under stdio, the default transport, it relays the client's messages to the store's [local service](local-service.md), and starts that service when none is running. A client whose store is not named by a path gets a service of its own, which stops when the client exits; a `cpersona` that is a container's first process stops the store's service before it exits. Under the [HTTP transport](http.md) it serves HTTP. |
| `cpersona stdio` | Starts the server over stdio, whatever `CPERSONA_TRANSPORT` says. For a client that needs an argument after the command: Cursor cuts a command without arguments at each space, so it starts a `cpersona` whose path has a space only this way. |
| `cpersona proxy --remote ID` | Relays a client that speaks MCP over stdio to the remote server registered as `ID` in the desktop app CPersona+, which gives it the address and the token: see [A server registered in CPersona+](http.md#a-server-registered-in-cpersona). |
| `cpersona tools` | Lists the MCP tools, each with the first sentence of its description. A tool marked `[--yes]` is marked destructive. |
| `cpersona TOOL [MAIN] [--NAME VALUE ...] [--no-service]` | Calls one MCP tool and prints its MCP result as JSON: see [Calling a tool](#calling-a-tool). |
| `cpersona init [PATH] [--yes]` | Creates a new store. Without `--yes` it creates nothing and says what it would create: see [A store from the command line alone](#a-store-from-the-command-line-alone). |
| `cpersona backup [FILE] [--keep N]` | Copies the store to one file, also while its service runs: see [Backing up](#backing-up). |
| `cpersona --help` | Lists the commands. A word that is neither a command nor a tool is refused. |
| `cpersona doctor` | Says how CPersona is connected on this computer: the entries of the AI apps it knows, the store each one opens, whether a service runs for it, and what is wrong with a next step for each. It only reads: see [Looking at the connections](#looking-at-the-connections). |
| `cpersona service list` | Lists the local services recorded on this machine, without their tokens, and the stores kept stopped. |
| `cpersona service stop [STORE or KEY]` | Asks every recorded local service, or the one for `STORE` or `KEY`, to stop. The next request of a client starts it again. A service also stops by itself once it has been idle. |
| `cpersona service hold [STORE or KEY]` | Stops the service of `STORE` (every running one without a name) and [keeps it stopped](local-service.md#listing-and-stopping-services): its clients are answered with an error until `cpersona service start`. |
| `cpersona service start [STORE or KEY]` | Starts the service of `STORE` (every store kept stopped without a name) with the settings its clients use, and lifts the hold. |
| `cpersona embedding install` / `status` / `remove` | Fetches the model of the [local embedding service](embedding-server.md) once you agree, says whether it is there, or deletes it. |
| `cpersona embedding hold` / `start` | Stops the local embedding service and keeps it stopped, or lifts that and starts it. While it is kept stopped, recalls in every store rank by keyword. |
| `cpersona dashboard` | Opens the read-only [dashboard](dashboard.md) of a store in the browser. |
| `cpersona import ROOT --profile NAME` | Reads the memories another tool keeps in a folder and reports what [bringing them in](importing.md#bringing-in-memories-another-tool-keeps-as-files) would carry. With `--write` it writes them to the store as the memories of the agent `--agent` names; `--remote` writes them to the server `CPERSONA_REMOTE_URL` names instead. |
| `python -m cpersona.vector_index build` / `status` | Builds or reports the [contiguous vector index](index-files.md#the-contiguous-vector-index), and for memories the coarse index. |
| `python -m cpersona.block_index build` / `status` | Builds or reports the [block index file](index-files.md#the-block-index-file). |

## Looking at the connections

`cpersona doctor` reads the settings files of the AI apps in your place. Those
files hold the tokens of every server you use, and an agent that opens one
brings them into its conversation. The answer holds no token, header, address or
host name, in its error messages either. Of an entry's settings it gives the names,
and no value but the path of the store. A remote connection is
told only as remote, and whether it carries credentials as yes or no: yes also when
a part of its address could be a key, as an address cannot say which it is. A name
or a path that could be something else is told as not shown.

A connection to a [server registered in
CPersona+](http.md#a-server-registered-in-cpersona) is a relay with that server's id.
For it the command reads the app's list of servers, and tells when the server is not
in it, when the list cannot be used, and when the app is no longer where the list
says. It asks neither the app nor the server, so it does not know whether you are
still signed in.

It changes, starts and stops nothing. A running service is asked only to prove
itself, which does not count as use, so it still stops when it has been idle.

It knows Claude Code, Codex, Claude Desktop, Cursor, VS Code, Antigravity and
Grok Build. It reads each app's own settings file and the one in the current
folder, and for Claude Code also those of the projects that app lists. On macOS
it does not go into folders the system would ask your permission for, such as
Documents, or onto other volumes, and on Windows not onto network shares. It passes
over projects there, or whose file is a link to such a place, and says how many; an
app's own settings file is read wherever it leads. To
have such a project read, run the command in its folder. A store kept there is listed
by its path, with its service, and the answer says that it did not look for the file
(`"there": null`, also for a store whose path is not known). It cannot see
everything, connectors added in an account for example, and the answer ends with what
it could not see.

The `cpersona-setup` skill of the [agent
plugin](getting-started.md#let-the-agent-do-it-claude-code) starts with this command,
then asks you what you want and proposes each change.

`--json` prints the same answer as one JSON object. `format` in it is 1; keys
may be added to that format, but none is renamed.

**Exit codes.** 0 when no problem was found (there may be notices). 1 when at
least one was, and the answer on standard output is complete. 2 when it could not
look: a wrong argument, no home folder, or an unexpected error, which standard
error names by its type alone.

## Calling a tool

`cpersona TOOL` calls the tool on your store. The store is
the one `CPERSONA_DB_PATH` names, else the only one a CPersona server has opened
on this machine. The main argument (a query, a content, refs) may be given
without its name; the others are typed from the tool's input schema, and
`cpersona TOOL --help` lists them. `--agent_id` defaults to `CPERSONA_AGENT_ID`
when it is set.

**Where it runs.** Through the store's [local service](local-service.md) while one
runs. When none does, it depends on the store (after 2.7.0b2; up to it a service was
always started):

- Without an embedding model, the command opens the store itself, answers and closes
  it. Nothing is left running.
- With one, the store's service is started, and stays until it has been idle, as it
  keeps in memory what each command would otherwise load again. `--no-service` makes
  the command open the store itself here too. Where the tool needs a vector (`store`,
  `reconstruct` and the like), it first waits for the
  [local embedding service](embedding-server.md), whose start may take a minute. The
  work a service does in the background is left to the next one that runs.
- Some tools are asked of a service either way. What `pause_persistence`,
  `open_dashboard` and `check_update` start has to outlast the command, so
  `--no-service` is refused with them. `calibrate_threshold`, `check_health`,
  `deep_check`, `export_memories`, `get_session_findings`, `import_memories` and
  `merge_memories` can take long, and an AI app that opens the store meanwhile waits
  about 10 seconds for a command; `--no-service` runs them in the command.

One program writes a store at a time. A second command waits for the first, for about
10 seconds too, and `--no-service` is refused while a service runs for the store.

**With which settings.** The ones the store's clients last ran it with. Where those are
not noted, nothing is started and the command is refused: the store was never
opened through a local service (it is new, or has only been served over HTTP),
or its clients set
[`CPERSONA_DASHBOARD_STORES`](configuration.md) to `false`, and then the command
works while one of those clients is open. A store
[kept stopped](local-service.md#listing-and-stopping-services) is refused until
`cpersona service start`. `--remote` calls the server whose https
address `CPERSONA_REMOTE_URL` holds instead. Use it for a store an
[HTTP server](http.md) is serving: without it the command does not notice that
server, and writes the same file beside it.

**Destructive tools.** A tool marked destructive runs only with `--yes`. Without
it nothing is called, and the command prints what it would have called. One that
takes an `--agent_id` is also refused until the command line gives it: the
default does not apply, and `--agent_id ""` stands for every agent where the tool
allows that (`check_health`, for example).

**Exit codes.** 1 when the call failed: the result is marked as an error, or the
tool answers `ok: false` or with an `error`. It is also 1 when no result came
back; nothing is printed on standard output then, and the tool may have run. 2
when the tool was not called: a wrong or missing argument, a missing `--yes`, a
refused store, or a service (with `--remote`, a server) that could not be reached
or stopped answering before the call. Standard error says why.

## A store from the command line alone

Where an agent's host takes no MCP server, the installed package is enough:

```sh
cpersona init            # says what it would create; creates nothing
cpersona init --yes      # creates it, once the user has agreed
cpersona store "The release is on Friday." --agent_id my-agent
cpersona reconstruct "release" --agent_id my-agent
```

`cpersona init` creates the store at `PATH`, else where `CPERSONA_DB_PATH` says,
else at `~/.cpersona/memory.db`. Without `--yes` nothing is created: it prints the
path and the stores already on this computer, and exits 2. An agent asks its user
before it adds `--yes`. A store that is already there is left as it is, and the
exit code is 0. Where something of a store that was moved or deleted is left (a `-wal`
or `-journal` file, or a service that still runs for it), nothing is created, as that
would lose the memories in it.

The store is created with the settings of the terminal, which later commands and AI
apps have to share. Where those name an embedding model, or the local one is installed,
that starts its [local service](local-service.md); otherwise nothing is left running
(after 2.7.0b2). While it
is the only store known on this computer, the commands find it with nothing to set.
With a second one, each command needs `CPERSONA_DB_PATH`.

`cpersona TOOL` never makes a store. Where the file of a store known here is gone, the
command is refused instead of starting an empty one in its place. While a service still
runs for it, the commands reach what it holds, with `CPERSONA_DB_PATH` set to the store's
path: `cpersona export_memories FILE --agent_id "" --yes` writes it to a file. It is lost
when that service stops, which it also does by itself when nothing uses it for a while.
Each command says so on standard error meanwhile.

### Backing up

`cpersona backup` copies the store of `CPERSONA_DB_PATH`, else the only one known, to
`FILE`, or to the folder `backup` beside it, as `memory.db-20260105-090000.db` for a store
named `memory.db`. The store may be in use. The copy is one owner-only file and holds
every agent's memories, but not the [files kept beside the
store](operations.md#backup-and-restore). An existing file is never overwritten. It prints
`{"ok": true, "backup": "...", "memories": 12, "removed": []}`.

`--keep N` then deletes the oldest copies in that `backup` folder beyond the newest
`N`. Only files named exactly as this command names a copy of this store are deleted,
and none that is newer than the copy just made. It does not go together with `FILE`,
and is refused where the store or its `backup` folder is a link, as another store's
copies could be there.

Each copy is checked. That of a damaged store is kept as it is, for what can still be
read from it: the command then deletes no older copy, says so on standard error, and
exits 1.

Before you put a copy back over a store that is there, run `cpersona backup`: the older
copy does not have what was stored since. Then stop the store's service and keep it
stopped, replace the file, and remove what SQLite kept beside the old one, which would
otherwise be read into the copy:

```sh
cpersona service hold /path/to/memory.db &&
  cp /path/to/backup/memory.db-20260105-090000.db /path/to/memory.db &&
  rm -f /path/to/memory.db-wal /path/to/memory.db-shm &&
  cpersona service start /path/to/memory.db
```

Where the store's file is gone, first look for the moved file, and export what a service
that still runs holds (above): these steps lose both. Then close the AI apps that use the
store, so that none makes an empty one meanwhile. The steps are the same while a service
still runs for the store. When none does, `hold` answers that there is no store: leave
that line out.

The last line, `service start`, uses the settings noted for the store. Where there are
none, as on another computer, it uses the terminal's, and only with `CPERSONA_DB_PATH`
set to the same path.

**Exit codes.** For `init` and `backup`: 2 when nothing was done (a wrong
argument, a missing `--yes`, a file that exists, a store that is not there), and 1
when it was tried and failed.
