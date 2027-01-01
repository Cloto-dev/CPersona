# Upgrading from 2.6 to 2.7

> **Applies to: CPersona {{ version_line }}.**

2.7 is in pre-release. 2.7.0a1, 2.7.0a2, 2.7.0b1 and 2.7.0b2 are published, and each
change below names the pre-release that brought it.
This page lists what changes for an existing 2.6 install and what to do about it.
The [support policy](https://github.com/Cloto-dev/CPersona/blob/master/SUPPORT.md)
lists 2.7 as Experimental: its releases are opt-in pre-releases, installed by
exact version.

## Before you start

1. **Back up the database and its calibration file**, as in
   [Backup and restore](operations.md#backup-and-restore). 2.7 does not change
   the schema, so the backup is a precaution rather than the only way back.
2. **Install a 2.7 pre-release by its exact version.** A plain upgrade does not
   choose a pre-release:

   ```sh
   pip install 'cpersona==2.7.0b2'
   pip show cpersona | grep Version
   ```

3. **Update the agent plugin with the server.** Its version moves with the
   package.

## What the first start does

- **No schema change.** 2.7 uses a 2.6 database (schema 21) as it is.
- **A stdio launch starts the store's local service.** Every client of a store
  on this machine is then relayed to one server process for it, which keeps
  running after the client that started it exits. The client's MCP entry does
  not change. [The local service](local-service.md) covers what that means:
  clients of one store must share its settings, how to list and stop services,
  and the files they keep in `~/.cpersona/services/`.
- **From 2.7.0a2, one new dependency**: `jsonschema`, which the tool gateways use
  to check an operation's arguments.

## Behaviour that changed

**A store this version creates shows fewer tools (2.7.0a2).** With
`CPERSONA_TOOL_SURFACE` unset, a new store's `tools/list` shows six tools
(`store`, `reconstruct`, `get_contents`, `archive_episode`, `update_memory`,
`delete_memory`) and three gateways (`read_ops`, `write_ops`,
`destructive_ops`) that run every other tool as an operation of the same name. A
store that was already in use keeps every tool, because the instructions written
against it call tools by name, and a recall says once a day that it can switch.
Set `CPERSONA_TOOL_SURFACE=full` to keep every tool and stop the notice, or
`default` to switch ([Tools](tools.md), [Configuration](configuration.md)). To
choose once for every client of the store instead (from 2.7.0b2), send the choice to
the local service ([The store's tool list](LOCAL_SERVICE_DESIGN.md#the-stores-tool-list)).

**`reconstruct` without a `mode` answers as `lite` (2.7.0a2).** Until now such a
call received the largest response. `mode: "full"` names that response, so a
caller that needs every field, the walk of declared relations or the configured
sequence sets it ([Answering from memory](reconstruct.md)).

**`check_update(apply=true)` installs only under `CPERSONA_UPDATE_CHECK=apply`
(2.7.0a2).** Under the default `true`, the call starts nothing and names the
command for a person to run. Set `apply` if you used the call to update the
server.

**With an ACL file, the export directory cannot be the database's directory
(2.7.0a2).** A server with `CPERSONA_ACL_FILE` does not start while
`CPERSONA_EXPORT_DIR` is the database's directory or a directory that holds it.
Move the export directory to a folder of its own, such as one inside the
database's directory, before you start 2.7.

**An HTTP request body past the budget is refused (2.7.0a2).**
`CPERSONA_HTTP_BODY_LIMIT_MODE` now defaults to `reject`: a body past
`CPERSONA_HTTP_MAX_BODY_BYTES` (4 MiB) is answered 413. Raise the budget if your
traffic needs more; `warn` no longer lets such a body through either.

**`compose.yaml` publishes the port on 127.0.0.1 only (2.7.0a2).** Put a
TLS-terminating proxy in front of it to reach it from another machine
([Using CPersona over HTTP](http.md#put-tls-in-front)).

**A trace leaves out store-wide counts for a narrowed caller (2.7.0a2).** A
recall or `reconstruct` trace for a caller that cannot read every agent no longer
carries bm25's raw scores, the keyword ranking report or the block source, which
are counted over every agent.

**The dashboard's network draws the newest 5,000 memories (2.7.0a2).**

**A store on a non-default recall setting recalibrates once (2.7.0a2).** A
deployment on a non-default `CPERSONA_RECALL_MODE`, or with confidence ordering
recall, recalibrates at its first start of this version, because the
calibration now records both.

**A client of another version replaces or joins the service (2.7.0a2).** One
service runs per store whatever the versions of its clients: a newer client
stops an older version's service and starts its own, and an older client uses
the newer service. A client still on 2.7.0a1 is refused while a later version's
service runs, so update every client of a store past 2.7.0a1.

**Clients make sure of the local service before they send it anything (2.7.0a2).**
The service picks its own port, records itself once it listens there, and removes
its record when it stops. Every client (the relay, `cpersona dashboard`,
`cpersona import --write` and `cpersona service`) first has the port prove that it
holds the service's token, and sends nothing else to a port that cannot: after a
service stops, any program on the machine can take its port. A service started by
2.7.0a1 cannot prove itself; a client of this version asks it to stop and starts
its own, as it does for any older version's service. A request whose `Host` does
not name the service's loopback address and port is refused with 421, not 401. A
script that sends the token from the record keeps working: the service does not
ask for a proof ([how](LOCAL_SERVICE_DESIGN.md#telling-the-service-from-another-program-on-its-port)).

**The store's local service serves the dashboard (2.7.0a2).** `cpersona dashboard`
no longer runs a dashboard of its own on port 48700: it asks the store's local
service for a one-time link and opens the browser on it. The page is at
`http://<label>.localhost:<port>/dashboard/`, an address made at each start of the
service, so a bookmark or an app installed from the browser stops working; open
the dashboard with `cpersona dashboard` or its shortcut instead. The session is a
token the tab keeps for 8 hours, renewed while the page is used, rather than a
cookie, and the page cannot be installed as an app any more. A shortcut made by an
earlier version keeps working: `--port` is accepted and does nothing. The dashboard
process an earlier version ran keeps running until it is stopped, with its sessions
in a cookie that every program on 127.0.0.1 is sent: stop it with
`cpersona dashboard --stop`.
On a server with the remote dashboard, a plain-http `CPERSONA_DASHBOARD_PUBLIC_URL`
now has to name the loopback address and port the server listens on itself:
`http://127.0.0.1:<port>` by default, `http://[::1]:<port>` when
`CPERSONA_HTTP_HOST` is `::1`, with the port of `CPERSONA_HTTP_PORT`.
`open_dashboard` refuses `http://localhost`, which a browser may reach on the
address the server does not listen on, and the other loopback address or another
port for the same reason. Behind a container's published port or a forward to
another port, use https. Such an address gets the
same tab-held session; an https address keeps its cookie
([the dashboard](dashboard.md)).

**A client an identity provider signs in signs in on the dashboard's page (2.7.0a2).**
A remote dashboard session that a link opened for such a client (a row with
`"token": null`) was bound to nothing the provider could end, so it went on after
the provider stopped letting the person in. A link no longer opens one, and the
sessions such links opened before end at the next request. With a
`dashboard_sign_in` section in the access table, the page offers *Sign in*
through the provider, and the session ends when the provider refuses to renew it
([the dashboard](dashboard.md)); without one, such a client cannot open the
remote dashboard. `open_dashboard` returns the sign-in's address to such a
client. A client with a static token signs in as before, and also from the
command line with `cpersona dashboard --remote`.

**The stdio proxy sends only to an https address (2.7.0a2).** It used to send the
bearer token to whatever listened at a plain-http `CPERSONA_REMOTE_URL`, and its
default, `http://localhost:8402/mcp`, was one. While a server on the same machine
was stopped or restarting, another account could listen at its address and port
and receive the token; on a network, anything on the path could read it. The
proxy now has no default, and for a plain-http address (a loopback address and a
forwarded port included) or none at all it sends nothing and answers each request
with what to use instead. For a server on the same machine, use the `cpersona`
command in place of the proxy, with the server's `CPERSONA_DB_PATH`: it relays to
the local service, which proves itself before the token is sent. For a server on
another machine, or in a container or virtual machine such as the bundled compose
setup, serve it over https and write its https address
([HTTP transport](http.md)).

**An HTTP server can take several writes in one request (2.7.0a2).**
With `CPERSONA_HTTP_WRITE_ROUTE` on (it is off by default), an HTTP server serves
`POST /api/v1/batch` beside its read API, behind the same bearer check. The
remote dashboard does not open it. Each operation in it is the
tool call the MCP endpoint would take from the same token, so a caller can write
nothing there it could not write through the tools
([the write route](LOCAL_SERVICE_DESIGN.md#the-write-route)).
`cpersona import --write --remote` uses it. After 2.7.0b2 a request can also lock
and unlock memories, say who wrote a memory it adds (`source`) and lock it as it is
added (`lock`); an earlier server refuses such a request whole.

**`python server.py` starts the same way as `cpersona` (2.7.0a2).** A clone
started with the repository's `server.py` relays to the local service under
stdio, as the `cpersona` command does.

**The dashboard reads long lists and many lines in parts (2.7.0b1).** An
entity's mentions and relations and an episode's entities show the newest 500
with how many there are, and *Show more* reads the next 500; the read API takes
`part` and `offset` on `entity` and `episode` for the rest. A network picture and
the entities map draw at most 2,000 of the lines agents declared, and give how
many there are in `lines` ([Dashboard](dashboard.md),
[the read API](LOCAL_SERVICE_DESIGN.md#the-read-api)).

**The remote dashboard needs a usable public address to be served (2.7.0b1).**
With `CPERSONA_DASHBOARD_REMOTE=true`, the HTTP transport serves `/dashboard/`
only when `CPERSONA_DASHBOARD_PUBLIC_URL` is an address `open_dashboard` makes
links for: https, or plain http at the loopback address and port the server
listens on. Without one, nobody could open a session on it, yet its prefix was
let past the bearer check; now it is not served, and the server's log says why
when it starts. The server still starts, and the read API under `/api/v1/` is
still served to a caller with the bearer token ([Dashboard](dashboard.md),
[Configuration](configuration.md)).

**The dashboard computes at most two large requests at a time (2.7.0b1).** The
overview, a search, a network picture and a map are computed two at a time in a
server, for every viewer together. One that waits more than 15 seconds for a turn
is answered `429` (ask again), and the same request asked again by the same
viewer while it is being answered shares that answer. From 2.7.0b2 the store's
state (`/api/v1/state`) is one of these requests
([Dashboard](dashboard.md)).

**`store` refuses a time it cannot read (2.7.0b1).** A `timestamp` this server's
own parser cannot place, such as `now`, a Julian-day number, 30 February or a
lower-case `z`, used to be stored as it was given and left to `check_health`.
`store` now answers `result: "rejected"` with a reason that names the form to
send: an ISO-8601 time, read as UTC when it has no offset. Leaving `timestamp`
out still stores the time of the write. A restore (`import_memories`) still
takes such a stamp, so an export comes back as it left
([Configuration](configuration.md)).

**Every tool takes an agent id, a channel and a project id of at most 256
characters (2.7.0b1).** The tools that write already refused a longer
`agent_id`, and `store` and `archive_episode` a longer `channel` or
`project_id`. Every tool's schema now states the bound on each of them, so a
read such as `recall` refuses a longer one as a write does, as every tool
already did for `session_key`.

**`migrate_channel_axis` is removed (2.7.0b1).** It was a one-time repair for
memories a chat bridge had filed under the channel `discord`, and it let any
caller with write access re-file or move those memories in bulk. A store that
still needs the repair can run it with 2.6 before upgrading. A call by the
tool's name now fails as a call to any tool the server does not have, and
`destructive_ops` answers that it has no such operation.

**The dashboard is kept for maintenance only (2.7.0b1).** It gets security
fixes and follows the read API, and gains no new pages or features. A desktop
app will replace it. Once the app can be installed and does what the dashboard
does, remote servers included, `cpersona dashboard`, `cpersona dashboard --remote`
and the `open_dashboard` tool open the app instead of a web page, or say where to
get the app when it is not installed. The web dashboard is then removed, and with
it the remote dashboard's browser sign-in (the access table's `dashboard_sign_in`
section). Until then all three work as they do now. `open_dashboard` is no longer deprecated: its descriptions no
longer say it is removed in 2.7, its answer has no `deprecated` field, and its
`hint` says how the person opens the dashboard without an agent.

**No client is served in its own process (2.7.0b1).** `CPERSONA_LOCAL_SERVICE=off`,
which kept a client served in its own process for reporting problems during the
pre-releases, is no longer read: the client is relayed like any other, and the
relay logs that it ignored the setting. A client whose store is not named by a
path (`:memory:`, or a `file:` name) was served in its own process up to
2.7.0a2; it now gets a service started for it alone, which stops when the client
exits. A store held in memory is still private to its client and still ends with
it. A client whose `cpersona` is the first process of a container
(`docker run -i`) still uses the store's service, and now stops it before it
exits, when its client exits and on `docker stop`: until now the system killed
that service, wherever it was in a write, the moment the container's command
exited.
No client's MCP entry changes ([The local service](local-service.md#what-a-client-start-does)).

**Two spellings of one database file share its service (2.7.0b1).** The service
was keyed by the database path as each client spelled it, so two clients that
named one file through a link (`/var` and `/private/var` on macOS) or in another
case on a file system that ignores case each started a service, and both wrote
the file. The key, and the `CPERSONA_DB_PATH` setting clients are compared on, now
name the file. A 2.7.0a2 service started under a spelling that is not the file's
is stopped by the first client of this version that spells the store the same
way, and is then not started again beside the new service.

**The agent skills are divided anew (2.7.0b2).** `cpersona-setup` connects
CPersona to your AI apps, repairs it and brings memories in; it takes the place of
`cpersona-onboarding`, which is gone, and of the setup and repair parts of
`cpersona-memory`, which keeps the day-to-day use. With the plugin, an update is
all it takes. If you copied the skills by hand, remove both old copies, then copy
the new ones ([how](getting-started.md#let-the-agent-do-it-claude-code)). A
`cpersona-onboarding` left behind would answer the same requests as
`cpersona-setup`, and a copy over an old `cpersona-memory` would keep its former
setup pages. The two folders hold the skills' own pages and no memories:

```sh
# in Codex: ~/.codex/skills in place of ~/.claude/skills
rm -r ~/.claude/skills/cpersona-onboarding ~/.claude/skills/cpersona-memory
```

The policy block in your always-loaded file moves to v7, whose first and last lines
name the new skill. A v6 block keeps working: its rules did not change. To replace
it, ask the agent to update the CPersona policy block.

**The server keeps a history of writes (2.7.0b2).** Each call that changes
records leaves a row in `<db>.recall-log.db`, the file the recall log uses, which
this version therefore creates whether or not recalls are recorded. A row
says when, through which tool, for which agent, which records (by reference) and
how many. It holds no text of a record and no name of an entity, a folder or a
file. The newest 5,000 rows are kept, and no setting turns this off. A session that
paused persistence leaves none. A row can also be missing because the file could not
be written, so a missing row does not prove that nothing changed. The read API's
`recalls` answers the history beside the recalls
([The history of recalls and writes](LOCAL_SERVICE_DESIGN.md#the-history-of-recalls-and-writes)).
In its answer to a request that names no `kind`, `exists` now says whether there is a
logged recall or recalls are being logged, not whether the file is there. After 2.7.0b2
the `at` of a recall and of a write has microseconds (`2026-12-30T05:52:51.123456Z`),
where it was a whole second before. 2.7.0b2 refuses to go past the first page of a
history with such rows, with `400`: update a local service that is still at 2.7.0b2 when
a later version writes to the same store. No row is lost.

**The store's owner can turn the recording of recalls on and off (2.7.0b2).**
Where `CPERSONA_RECALL_LOG` is not set, the choice the owner made through the local
service decides ([Recording recalls](LOCAL_SERVICE_DESIGN.md#recording-recalls)), and
without one recalls are not recorded, as before. A server with the variable set keeps to
it. A value that is neither true nor false is ignored with a warning, as if the variable
were not set. 2.6 does not read the choice.

**The recalls kept can be deleted, and a deleted question leaves the disk (2.7.0b2).** The
store's owner can delete every recall kept, through the local service. After 2.7.0b2 the
request can also say up to which recall, and later ones stay. Up to 2.7.0b1 the
text of a query could stay readable in `<db>.recall-log.db` and its write-ahead log after
`delete_agent_data` had removed the agent's rows, or after the row had been trimmed. It is
now overwritten, and the file is written anew. What an earlier version left there goes the
next time this version deletes recalls, also when it trims the oldest; a 2.6 server that
shares the store still leaves the text of the rows it deletes ([Recording
recalls](LOCAL_SERVICE_DESIGN.md#recording-recalls)). With recalls recorded and the log
full, the file is written anew after each recorded recall was answered, which takes longer
the larger `CPERSONA_RECALL_LOG_SIZE` is.

**Without embeddings a recall finds more (after 2.7.0b2).** Under the default fusion
(`rrf`) a store of up to about thirty records answered a query with one record, so a
changed decision stored as a record of its own never came back beside the one it replaced.
A small store now answers as one of 500 records does, also while the embedding server is
away. With no embedding client, words too short for the full-text index, as many Japanese
ones are, are searched one by one. Where the embeddings work, a recall answers as before.

**The `http` embedding mode sends `CPERSONA_EMBEDDING_API_KEY` (2.7.0b2).** Until
now the key was sent in the `api` mode only, so an embedding server that asks for a token
could not be used. If that variable is set beside `CPERSONA_EMBEDDING_MODE=http` and
holds another service's key, remove it. The generic `EMBEDDING_API_KEY` is not sent in
the `http` mode. A server on another machine reached over plain `http` is now warned of,
in the log and by `check_health`, which then answers `degraded`; its requests are sent as before.
The URL alone decides, so the name of a container on the same machine, as in this repository's
`compose.yaml`, counts as another machine; there nothing needs to be done
([A server on another machine](embedding-server.md#another-machine)).

**An embedding server on this machine is asked directly (2.7.0b2).** A proxy named by
the environment (`HTTP_PROXY`, `ALL_PROXY`) or the system was used for it too, and
received the text of each memory. It is now left out, in the `http` and the `api` mode. A
server on another machine is still asked through the proxy.

**A running server fills in missing vectors (2.7.0b2).** A record stored while the
embedding server was away had no vector, and was found by keyword only until someone ran
`check_health(fix=true)`. Such vectors are now filled in the background, a few texts at a
time and giving way to recalls. The server looks for them when it starts, so the first
start on a store that lacks many sends their texts to the embedding server, which in the
`api` mode is usually an outside provider. A vector that is there is not replaced. With
`CPERSONA_TASK_QUEUE_ENABLED=false` nothing is filled in the background; run
`check_health(fix=true)` as before, until its `remaining` is 0.

**With no embedding server configured, CPersona can run one itself (2.7.0b2).** This
needs the `embedding` extra (`pip install 'cpersona[embedding]==2.7.0b2'`), which brings
the server, and your agreement to its model: `cpersona embedding install` asks before it
fetches about 0.6 GB. Until both are there, recall ranks by keyword as before, and nothing
is downloaded or started. Write the version in these commands: the message for a missing
package leaves it out, and without it uvx and pip take the stable 2.6, which has no such extra.
A configured URL or mode, `none` included, works as before
([Embedding server](embedding-server.md)).

**On macOS, the local service goes on when you quit the app that started it (2.7.0b2).**
macOS ends what an app started when you quit the app, and the service ended with it while
other clients used it. launchd now starts the service; nothing starts at login. Where the
service may need a permission you gave the app, it is started as before and still ends with
the app: when the store, a file named in the settings or CPersona itself is in Desktop,
Documents, Downloads or iCloud Drive or on another volume, or when the settings name an
embedding server on another computer other than `api.openai.com` or a public IP address.
If the file of an `export_memories` or `import_memories` is in such a
folder, macOS may ask you again, naming Python, or refuse: use another folder
([The local service](local-service.md#what-a-client-start-does)).

**`cpersona` refuses a word it does not know (2.7.0b2).** A word after `cpersona` that was
no command used to be ignored, and the server started. The word is now a command or the
name of an MCP tool, and any other ends with exit code 2, so a client whose entry has one
gets no memory. Remove the word from the entry. For a client that needs an argument there,
write `cpersona stdio`, which serves over stdio whatever `CPERSONA_TRANSPORT` says
([Command line](cli.md)).

**A client waits a limited time for another client's start (2.7.0b2).** On macOS and
Linux a client waited without limit while another held the lock to start the store's
service. It now gives up after 120 seconds, answers with the name of the lock file, and
tries again with its next request.

**On Windows, CPersona run as administrator no longer shuts you out of its folder
(2.7.0b2).** When it was the one to make `%USERPROFILE%\.cpersona`, only administrators
could use the folder. A folder an earlier version made that way stays as it is until you
[give it back to yourself](troubleshooting.md#on-windows-a-client-is-told-access-to-cpersona-is-denied).

**The MCP handshake names CPersona's version (2.7.0b2).** `serverInfo.version` was the
version of the MCP SDK.

**A store can be created and backed up from the command line alone (after 2.7.0b2).**
`cpersona init` creates a store once the user agrees, and creates nothing without `--yes`;
up to 2.7.0b2 the commands refused until an MCP client had opened a store.
`cpersona backup` copies a store that is in use
([Command line](cli.md#a-store-from-the-command-line-alone)).

**A command leaves nothing running where the store has no embedding model (after
2.7.0b2).** Up to 2.7.0b2 every command started the store's local service, which stayed for
its idle period. The command now opens the store itself. With a model a service is started
as before, unless you add `--no-service` ([Command line](cli.md#calling-a-tool)).

**Search without an embedding model is no longer reported as degraded (after 2.7.0b2).**
Every new session was told so, at length, though it is a supported way to run. A store
whose user chose no model now says once that it searches by words, and how to add search
by meaning. A model or a server that was chosen and does not work is reported as before
([Operations](operations.md#detecting-a-dead-embedding-server)).

**A command no longer makes an empty store where the file of a known store is gone (after
2.7.0b2).** `cpersona TOOL` started the store's service, which made one, and the memories
looked lost. The command is now refused, unless a service still runs for the store: it then
reaches what that service holds. A server whose store's file was moved or deleted no longer
makes an empty file in its place either, which also destroyed the `-wal` file left there.
For the same reason a server does not start where a `-wal` file with content is left and the
store's file is missing or empty: put the file back beside it, or move the `-wal` file away
to start with an empty store.

## New commands

| Command | What it does | From |
| --- | --- | --- |
| `cpersona service list` / `stop [KEY]` | Lists or stops the local services on this machine | 2.7.0a1 |
| `cpersona service hold` / `start [STORE or KEY]` | Stops a store's service and keeps it stopped, or starts it again; `stop` also takes a store's path. 2.7.0b1 does not know the hold, so an AI app still on it starts a held store's service; update every client first, and restart the AI apps that were open during the update | 2.7.0b2 |
| `cpersona doctor` | Says how CPersona is connected on this computer and what is wrong, without showing a token or an address | 2.7.0b2 |
| `cpersona tools` / `cpersona TOOL [--NAME VALUE ...]` | Lists the MCP tools, or calls one through the store's local service and prints its result as JSON. A tool marked destructive runs only with `--yes` | 2.7.0b2 |
| `cpersona embedding install` / `status` / `remove` | Fetches the model of the local embedding service once you agree, says whether it is there, or deletes it | 2.7.0b2 |
| `cpersona embedding hold` / `start` | Stops the local embedding service and keeps it stopped, or starts it again | 2.7.0b2 |
| `cpersona stdio` | Starts the server over stdio, for a client that needs an argument after the command | 2.7.0b2 |
| `cpersona import ROOT --profile NAME` | Reads the memories another tool keeps and reports what bringing them in would carry; `--write` sends them to the store's local service, or with `--remote` to a server | 2.7.0a2 |
| `cpersona hook <event>` | Runs the agent plugin's hook with the package's own Python, for a host with no other Python | 2.7.0a2 |
| `cpersona dashboard --remote` | Opens the dashboard of the remote server the stdio proxy reaches (`CPERSONA_REMOTE_URL`, `CPERSONA_AUTH_TOKEN`), without an agent | 2.7.0a2 |

The [Command line](cli.md) page lists every command.

## Going back to 2.6

1. Close the AI apps that use the store and run `cpersona service stop`, so that no 2.7
   service is left writing the store beside the 2.6 servers. An app left open starts one
   again with its next request.
2. Install the newest 2.6 release:

   ```sh
   pip install --upgrade 'cpersona>=2.6,<2.7'
   ```

The database needs nothing: 2.7 does not change the schema. A 2.6 server refuses
an access table with a `dashboard_sign_in` section, so take the section out first.
2.6 does not read the sign-in's sessions beside the store
(`<db>.dashboard-sessions.db`).

2.6 does not run the embedding server itself. If CPersona ran it for you, set up a server
and configure `CPERSONA_EMBEDDING_MODE=http` and `CPERSONA_EMBEDDING_URL`
([Embedding server](embedding-server.md#the-reference-server)); without one, recall ranks by
keyword and new records get no vector. The model stays in `~/.cembedding` unless you run
`cpersona embedding remove` before you go back.

2.6 reads and writes the recall log as before and leaves the history of writes in the
same file (`<db>.recall-log.db`) alone: what it writes to the store is not added, and
its `delete_agent_data` does not remove the agent's rows there. To remove that history,
delete the file while no server of the store is running; the logged recalls go with it.
