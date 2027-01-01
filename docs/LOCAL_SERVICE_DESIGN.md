# The local service

- **Status**: 2.7.0b2. Every stdio launch
  relays to a service. From 2.7.0b1 nothing serves a client in its own process:
  `CPERSONA_LOCAL_SERVICE=off`, which kept the old in-process server up to
  2.7.0a2, is not read, and the clients that cannot share their store's service
  get one of their own ([below](#a-service-of-a-clients-own)).
- **Scope**: how a stdio launch finds or starts the one server for its store, what
  that server accepts, and when it stops; from 2.7.0a2 also the versioned
  `/api/v1` it serves and the dashboard's sign-in. What 2.7 has not added yet is
  [below](#what-is-not-here-yet).
- **Code**: `cpersona/service.py` (the relay side), `cpersona/entry.py` (the
  command), the `local-service` transport in `cpersona/server.py`.

## Why

Up to 2.6 every MCP client that launched `cpersona` got a process of its own that
opened the database and served that client. Three clients open meant three
processes writing one SQLite file, three copies of every process-wide state (the
embedding cache, the calibration, the no-persist pause), and a dashboard that read
the file directly beside them. Two processing paths, stdio in-process and the HTTP
server, carried the same tools.

From 2.7 there is one server per store on the person's machine. A stdio launch is a
relay to it, so the clients of a store share one process and one writer, and the
HTTP transport is the only processing path.

The client's configuration does not change: the line that launched `cpersona`
before launches the relay now.

## What a stdio launch does

1. Work out the store: the absolute path of `CPERSONA_DB_PATH` (or of the relative
   default, `data/cpersona.db`, against the client's working directory), spelled
   as the file is ([which service](#which-service-a-client-uses)).
2. Under a lock for that store, ask whether a service runs for it: a running
   service holds the store's liveness lock (`<key>.alive`) for its whole life. If
   none does, whatever the record names is not a service, and nothing is sent to
   its port. If one does, read its record, have what listens on the recorded port
   prove it holds the record's token ([how](#telling-the-service-from-another-program-on-its-port)),
   and if it answers as this store's service, check its settings
   ([next section](#which-service-a-client-uses)) and use it.
3. If none runs, start one, detached from the client
   ([how](#starting-a-service-that-outlives-its-client)), and wait for it to record
   itself: the service opens a port of its own and writes its record once it
   listens there. Nothing is sent to any port until a record carrying the token the
   relay gave the service appears. A service that runs but cannot be used (its record is missing,
   is not the owner's own file or lacks a usable key, port, process id or token, or it
   does not prove itself or answer as this store's service) is
   reported, and no second one is started: two services would both write the store.
4. Forward the client's messages to it over loopback HTTP, with the existing stdio
   proxy (`cpersona/proxy_stdio.py`), adding the service's token and a name for
   this connection.

The relay does not import the server: the command decides what to run from its
arguments and environment before anything heavy is loaded, so relaying costs a
small fraction of the server's own start.

## A command without a service

After 2.7.0b2, `cpersona TOOL` and `cpersona init` serve their store in their own process
where no service runs and the store uses no embedding model, or where `--no-service` asks
for it (`cpersona/in_process.py`). A service exists to keep one writer and one warm copy
of everything for clients that stay connected. A command stays for one call, and without
a model there is little to keep warm, so a service started for it only left a process
behind, and on a machine that keeps none between commands each one started it again.

This is not the second path 2.7 removed:

- **The same start.** The command looks for a service under the start lock, as a relay
  does, and where a service would be started it runs `server.main` itself, with the
  environment that service would have. It takes the liveness lock, so there is still one
  writer, and refuses a store kept stopped. Where an earlier version's service runs, it
  starts a service of this version in its place, as a relay does: ending one for a single
  call would leave its clients to start it again. It records itself nowhere: a relay that opens
  the store meanwhile finds the lock held with no record, and waits for it as it waits for
  a service that is about to end.
- **The same app.** Its messages go to the app the service puts behind its port, with the
  token, the connection name and the access table, but over no port.
- **One answer.** `tests/test_in_process.py` calls every tool both ways on two new stores
  and compares the answers and the tables.

What the start leaves out is what would end with the command: the background queue takes
tasks and leaves them in the database for the next service, no missing vector is filled
in, thresholds are read back and not measured, and no release is looked up. A tool whose
effect has to outlast the command, or that can hold the store for longer than a relay
waits, is asked of a service instead (`KEPT_BY_A_SERVICE` and `LONG` in
`cpersona/tool_cli.py`).

## A service of a client's own

From 2.7.0b1, a client whose store is not named by a path gets a service started
for it alone instead of the store's (`own_service` in `cpersona/service.py`).
`:memory:` is private to its client and ends with it; one service shared by every
such client would show each the others' memories and keep them after the clients
close. A `file:` name cannot be made the absolute path of one file: whether
SQLite reads it as a URI or as a file of that very name depends on how the
library was built.

Such a service is the same server on the same loopback HTTP, proven the same way
with a token of its own; only its life differs. The relay starts it as its own
child, not detached, in the client's working directory, where a relative `file:`
name names the same file as it did in the client's process. It records itself
nowhere (no record, no liveness lock, no note in the dashboard's list of
stores), so no other client finds it and it needs no writable service directory.
It tells its relay its port on its output, never stops while idle, and stops
when its input closes: when the relay closes it before exiting, or when the
relay exits however it exits, as the system closes the pipe then. If it stops,
or no longer answers as itself, while the client is open, the relay starts
another and answers the request that failed with what was lost: a store held in
memory starts empty. A request it refuses unread while it runs and answers as
itself is sent to it again.

Up to 2.7.0a2 such clients were served in the client's own process, a second
processing path beside the service. That path is gone.

## The first process of a container

When the first process of a process namespace exits, the system kills every other
process in the namespace at once. A relay that is that process, as the command of
a container run without an init process (`docker run -i`), uses the store's
service like any other relay, so another client in the container
(`docker exec -i <container> cpersona`) and `cpersona import --write` join it.
Before it exits, it asks that service to stop and waits up to 10 seconds for it
to let go of the store (`_stop_on_exit` in `cpersona/service.py`): when its
client closes its input, and when it receives SIGTERM. Without a handler the first
process of a namespace ignores SIGTERM, and `docker stop` would wait for its
SIGKILL, which kills the service in the middle of a write; the relay installs one
only while it relays, and puts back the one before. Told to stop that way, the relay ends its
process with `os._exit` once the service has stopped: the client still holds its
input, the thread reading it holds the lock of `sys.stdin.buffer`, and Python's
shutdown would abort on that lock. The service stops for any
other client in the container too, which ends with the container. A relay's own
service, for a store that is not a path, is stopped on SIGTERM the same way. A
SIGKILL sent to the container still kills every process in it.

## Which service a client uses

A service is keyed by the **store** alone, so one service runs for a store
whatever the versions of the clients that use it.

The store is the database file, not the way a client spells its path. From 2.7.0b1
the key, and the `CPERSONA_DB_PATH` setting a client is compared on, use one
spelling that every client of the file computes alike (`canonical_store` in
`cpersona/service.py`): links resolved, each part that exists spelled as its
folder lists it (in its case, and in its Unicode form, which macOS keeps either
way), and in the case the system folds to on Windows. A part that does not exist
yet stays as given. Up to 2.7.0a2 the key was the path as the client spelled it,
so two clients that named one file through a link (`/var` and `/private/var` on
macOS) or in another case on a file system that ignores case got two services,
and two writers.

Which version serves is decided by version:

- a relay that finds the service of an **older** version asks it to stop, waits
  for it to let go of the store (up to 60 seconds: it finishes the requests it is
  running first), and then starts its own. If the older service has not stopped by
  then, no second service is started beside it; the client is told why, and its
  next request tries again;
- a relay that finds the service of a **newer** version, or of a version it cannot
  read, uses it.

The clients of the replaced service find the new one with their next request, as
they would after any restart ([Lifetime](#lifetime)). A store has one writer even
while its clients are updated one at a time: keying the service by the version as
well, as 2.7.0a1 did, gave each version a liveness lock of its own, and a client
left open on the older version kept its service from ever being idle, so after an
update both versions wrote the store.

2.7.0a1 is the one release with that key. A relay of a later version stops a
2.7.0a1 service of its store before it starts its own, and a later service also
holds the liveness lock a 2.7.0a1 service of its store would hold: a client still on
2.7.0a1 is refused with an error while the newer service runs, rather than
starting a second writer. Update every client of a store past 2.7.0a1.

2.7.0a2 keyed the service by the path as its client spelled it. Where that
spelling is not the file's, a relay of a later version stops the 2.7.0a2 service
it names, asking with proof, before it starts its own, and a later service holds
that key's liveness lock too, so a 2.7.0a2 client of the same spelling is refused
rather than starting a second writer. A 2.7.0a2 client that spells the store in a
way no client of the later version does is not covered.

The client's **settings** travel with it. Every `CPERSONA_*` and `EMBEDDING_*`
variable is part of the store's configuration except the few that describe one
connection: `CPERSONA_TRANSPORT`, `CPERSONA_REMOTE_URL`, `CPERSONA_AUTH_TOKEN`,
`CPERSONA_PROXY_MAX_INFLIGHT`, `CPERSONA_HTTP_HOST`, `CPERSONA_HTTP_PORT`,
`CPERSONA_SERVICE_DIR`, `CPERSONA_AGENT_ID`, `CPERSONA_LOCAL_SERVICE` (not read
from 2.7.0b1), and the variables the relay itself passes to the service. A path
setting (a name ending in `_PATH`, `_FILE` or `_DIR`) is compared as the absolute
file it names.

A client whose settings differ from those of the running service is **refused**,
and every request it sends is answered with an error naming the settings that
differ, never their values. Two other answers were possible, and both are worse:

- serving it from a service configured differently loses a setting the client asked
  for, silently;
- starting a second service on the same store brings back the second writer the
  service exists to remove.

The comparison uses one keyed hash per setting, with a random key the service is
started with, so the service's answer about itself carries no setting's value,
including secrets such as an embedding API key.

## What the service accepts

The service runs the HTTP transport with the name `local-service`, which the
relay sets. It differs from a deployment of the HTTP transport in what it lets in:

- It listens on `127.0.0.1` and `::1` only, on sockets it opens itself, at one
  port the system picks. A port already taken on `::1` is let go and another one
  picked; on a machine without `::1`, where no program can listen, it listens on
  `127.0.0.1` alone. On Windows each socket is opened with `SO_EXCLUSIVEADDRUSE`,
  which refuses another socket its address and port: one opened with
  `SO_REUSEADDR`, as uvicorn opens its own, was shared there by another that
  asked for it.
- The **Host** header must name a loopback address (`127.0.0.1`, `localhost` or
  `[::1]`) with the service's port, or, for [the dashboard](#the-dashboard) only,
  the host name made for this start, which serves nothing else. Any other request
  is refused with 421 before anything else is looked at: a web page that points a
  name of its own at `127.0.0.1` sends that name.
- Every request except the [proof](#telling-the-service-from-another-program-on-its-port)
  and the dashboard's page, which signs in with a session of its own, carries the
  service's **token**. The relay reads it from the service record,
  which only the owner can read. The token is new for every service started.
- No CORS, no OAuth discovery, and no catch-all route: `/mcp/`,
  `/api/v1/instance`, `/api/v1/stop`, `/api/v1/proof`, the
  [read API](#the-read-api), the [write route](#the-write-route), the
  [repair route](#the-repair-route), and the dashboard's
  `/api/v1/dashboard/link` and `/dashboard/` are all there is, and any other path
  is 404.
- With an ACL file, every request is the reserved `local` principal, as the
  stdio process was ([ACL design §5.4](ACL_DESIGN.md)).
- It serves the person on its own machine, so it behaves as the stdio server did
  where the two transports differ: `open_dashboard` returns a link to its own
  dashboard.

`/api/v1/instance` answers what the service is (the package version, its key,
store, process id, the settings hashes and the idle period), and `503` once it is
stopping, so a relay does not hand a client to a service that is about to close.
`/api/v1/stop` asks it to stop. A request to either with another method is
answered 405.

## Telling the service from another program on its port

A port is not an identity. After the service stops, any program on the machine,
another user's included, can take the port it had, and a client that sends first
would hand that program the token and the message, and take its answer as the
service's. So every client of the service (the relay, `cpersona dashboard`,
`cpersona import --write` and `cpersona service`) proves each new TCP connection
before it sends anything else on it (`cpersona/_vendored_mcp_common/service_proof.py`):

1. The client sends `POST /api/v1/proof` with a 32-byte random nonce as the body,
   and no token.
2. The service answers with an HMAC-SHA256 under a key derived from its token,
   over a label of its own, the nonce and the port it bound, each part preceded
   by its length. The key is not the token itself, and no other value the service
   computes uses the same key and label, so the answer means nothing elsewhere.
   The port binds the answer to the connection: a program that took the recorded
   port cannot pass the question on to the service on another port and return its
   answer.
3. Only if the answer matches does the client send its request, with the token, on
   that connection. A request that reuses the connection is not proven again; a
   service that stops takes its connections with it, so the next request opens a
   new one and proves it.

A connection that does not prove itself (a wrong answer, a reset, or no answer
in time) is a connection that failed, on which nothing but the question was sent,
and the relay, `cpersona dashboard` and `cpersona import --write` find or start
the store's service and send their request there once. The answer must be an
HTTP/1.1 response with a length and nothing after it, so that the connection can
carry the request.

The service answers the proof without the token, after the Host check, and
refuses it with 403 to a page on another site, with 400 for a body not declared
as a nonce's length and with 503 while it stops. It reads no other body, and waits
for the nonce at most two seconds (408), so that a question whose nonce never
comes cannot keep the service from stopping. A proof is not use: it does not keep
an idle service from stopping. The service does not require a proof before it serves a
request that carries its token: the proof protects the client.

The service writes its own record once it listens, and removes it as it ends.
The record says that its service proves itself. A record without that mark was
written by the relay of 2.7.0a1, or of a development build before 2.7.0a2, for a
service that cannot: a relay of this version asks that service to stop, with that
service's own token, on a connection it does not prove, and starts its own, as it
replaces any older version's service. That token reaches nothing once the service
has stopped, since every service draws its own.

## The read API

From 2.7.0a2 the service also answers the dashboard's reads under `/api/v1/`, and
an HTTP server answers the same routes, so a client reads a store on this machine
and one on a server in the same way. The answers are the dashboard's own: the
route `/api/v1/<route>` answers what the dashboard's `/api/<route>` does
(`cpersona/dashboard/api.py`). The one answer the dashboard does not give is
[a search ranked as recall ranks it](#a-search-ranked-as-recall-ranks-it).

| Route | Answers |
|---|---|
| `overview` | what the store holds and when it was written, with the latest memories and the ones recalled most |
| `state` | what the store says about itself: the records a vector search cannot reach, the records with a vector under each model label (`by_model`), the records with blocks and nodes (`derived`), the files beside it and the state of each index file (`indexes`), the calibration it keeps |
| `tree`, `memories`, `memory` | one folder's children (`path`, a JSON list of folder names), the memories of a folder or a search (`q`, `path`, `month`, `limit`, `offset`), one memory (`id`) |
| `search` | the full-text search (`q`, `case`, `sort`, `limit`, `offset`), or with `sort=relevance` [a search ranked as recall ranks it](#a-search-ranked-as-recall-ranks-it) (`q`, `kind`, `agent`, `limit`) |
| `episodes`, `episode` | the episodes (`q`, `limit`, `offset`), one episode (`id`) with the newest 500 entities it mentions and how many there are, or the rest of them (`id`, `part=entities`, `offset`) |
| `entities`, `entity` | the entities (`q`, `limit`, `offset`), one entity (`id`) with its newest 500 mentions and 500 relations and how many there are of each, or the rest of one list (`id`, `part=mentions` or `part=relations`, `offset`) |
| `profiles` | the profiles (`agent`) |
| `recalls`, `recall` | the recall log (`q`, `agent`, `tool`, `limit`, `offset`), or with `kind` [the writes, alone or beside the recalls](#the-history-of-recalls-and-writes) (`before` in place of `offset`), one logged recall (`id`). Its owner also chooses there [whether recalls are recorded](#recording-recalls) and deletes the recalls kept |
| `graph` | a folder's picture (`path`, `month`), or the neighbours of a memory (`around`, `hops`), its group (`cluster_of`), or the memories naming an entity (`entity`); at most 2,000 declared lines, with how many there are in `lines` |
| `map` | the whole store by `lens`: `tree`, `entities` (at most 2,000 lines, with how many there are in `lines`) or `clusters` |
| `health` | the server's check, the same as `check_health` without repairs |
| `tool-surface` | the tool list a client that connects next is shown, what decided it, and the store's own choice ([below](#the-stores-tool-list)) |

- **Who may ask**: on the local service, the holder of the service's token, as
  for every other path. On an HTTP server, a caller with the bearer token, and
  only with `CPERSONA_DASHBOARD_REMOTE` on (and `CPERSONA_DASHBOARD`, which is on
  by default) or `CPERSONA_HTTP_WRITE_ROUTE` on: the read API goes with the remote
  dashboard and with the write route, and has no switch of its own. It does not
  need `CPERSONA_DASHBOARD_PUBLIC_URL`, which only the dashboard's sign-in links
  use.
- **What a caller sees**: with an ACL, only the agents the caller's grants let it
  read, narrowed as the remote dashboard narrows them (no id of a hidden record in
  a mention, relation or neighbour). On an HTTP server the caller is the client
  its token or OAuth grant names; on the local service it is the reserved `local`
  principal, as for its tools, and a table with no row for it grants it nothing
  (`403`). `health` answers only a caller who reads every agent, and so do the
  `files`, `indexes` and `vectors` of `state`: they describe every agent's records. A per-subject
  connection reads nothing yet (`403`). Only the local service's unnarrowed owner
  is told where the store is on disk, in an error or a failed health check.
- **Whether vectors are in use**: `state` says it under `vectors`, which only the
  running server knows, so the dashboard's own route does not carry it. `mode` is the
  embedding mode in use (`none`, `http`, `api`, or `local` for the
  [local embedding service](embedding-server.md)), and `state` one of `in_use`,
  `starting`, `idle` (that service stopped after no use; the next request starts it),
  `held` (the user keeps that service stopped with `cpersona embedding hold`),
  `failed` (also while that service is tried again), `not_set_up`, `off` (configured
  as `none`, or a server's URL without a mode) and `unknown` (a configured server not
  asked yet). `reason` says why for
  `failed`, `not_set_up` and a URL without a mode, with the home directory written `~`
  where the local embedding service is what failed. `model` names the model in use, and
  is null while there is none or its name is not known, as with a configured server not
  asked yet. `remote` says where the embeddings are computed: true on another machine (a
  configured server whose URL names none of `localhost`, a loopback address and `0.0.0.0`), false on
  this one, null while none are. `backfill` is
  the fill of missing vectors (its `state`, `done`, `total`, `remaining`, `failed` and
  `last_error`), and `repair_busy` whether a repair is running in the answering
  process: `check_health` with `fix`, over MCP or the [repair route](#the-repair-route).
- **The labels in `state`**: each label in `by_model` (memories and episodes) and
  in `derived` (blocks and nodes) is judged against the model embedding now:
  `current`, `legacy` (another label still accepted: the one this deployment
  wrote before it could ask the embedding server), `mismatched`, or `unknown`
  while the answering process does not know what embeds: over HTTP it learns that
  only from the embedding server's fingerprint, which a dashboard serving itself
  without a service never asks for. An empty label is `legacy` on every memory and
  episode, as those stored before labels existed have none. It is `legacy` too
  on a block only over HTTP with no model configured, and never on a node, whose
  builder has always had a name to write. The labels are counted in one pass over
  each table that reads every memory, episode and node vector, so `state` is
  computed a few at a time, as `overview` is, and answers `429` when it waits too
  long for a turn.
  `indexes` lists the contiguous files of memories and episodes, the coarse
  file and the block file, each with its state as `check_health` judges it
  (`ok`, `absent`, `unusable`, `dimension_drift`, `log_refused`, `tail_grown`,
  `behind`, or `disabled` when no setting of the answering process reads it),
  its size, its rows, and the rows every query reads from the store instead
  (`rows_read_exactly`) or the block writes since the build (`changes_since_build`).
  Only each file's header and size are read.
- **The dashboard's link**: beside the reads, `POST /api/v1/dashboard/link` gives
  the caller a one-time link to the dashboard, on the local service (for
  `cpersona dashboard`) and, with the remote dashboard on, on an HTTP server (for
  `cpersona dashboard --remote`, with the bearer token). On an HTTP server the
  answer is the one `open_dashboard` gives the same caller: a client an identity
  provider signs in gets the address of the page's sign-in instead, or `409` with
  the reason where the server offers none.
- **What it answers**: GET and HEAD. A path below `/api/v1/` that names no route,
  in whatever spelling (`/api/v1/memories/` and `/api/v1//memories` among them),
  is `404` and never reaches the MCP endpoint; any other method on a route is
  `405`, but for the POST with which the local service's owner makes a choice for the
  store (`tool-surface`, `recalls`) or deletes its recalls (`recalls`). A number too
  large for the store (an `id` or an `offset`) is `400`. One
  `health` check runs at a time, and it counts until it has finished even when the
  caller that asked for it has gone; one asked meanwhile is `429`.
- **One contract**: `tests/test_api_v1.py` sends every route to the local service
  and to an HTTP server as the server builds each, and compares each answer with
  the dashboard's. `tests/test_api_v1_ranked_search.py` sends the ranked search to
  both and compares its order with the recall tool's own answer.

### A search ranked as recall ranks it

`GET /api/v1/search?sort=relevance` answers what an AI's `recall` would for the
text in `q`: the memories or episodes it returns, in its order, for a person
searching in a client such as the desktop app. The service runs recall's own
code, and the search is not a recall: no recall count or last-recalled time is
raised, no row reaches the recall log, no notice an agent is owed (the degraded
advisory, the update notice, a suggestion) is used up, and nothing is written. A
service from before this sort refuses it as an unknown sort (`400`), as the
dashboard's own search does, so a client never shows another order as recall's.

- **The request**: `q`, the text as typed (the full-text search's operators are
  not read); `kind`, `memories` (the default) or `episodes`; `agent`, one agent's
  exact id, else every agent the caller reads; `limit`, 1 to 100 (default 50).
  An `offset` other than 0 and `case=1` are `400`. An empty `q` returns no rows
  and runs no recall.
- **The answer**: `rows`, best first, each in the shape `memories` or `episodes`
  gives it; `total`, how many rows there are; `vector`, whether the query was
  ranked with a vector (`used`; `partial` when only some agents' recalls had one;
  `unavailable` when the embedding failed and recall ranked by its keyword arms;
  `off` without an embedding service; null when no recall ran); and `agents`,
  `searched` of `readable`, the agents the caller reads that hold records of that
  kind.
- **For one agent**: its recall's answer at the same `limit`, whole and in its
  order. `limit` also sets how deep each of recall's arms looks, so the first 10
  rows at 50 may differ from a recall of 10. Recall shares the limit between
  memories and episodes, so fewer rows of one kind can come back, and it can hold
  a few places beside the limit (the block arm's, the propagation seat), so a few
  more can.
- **Across agents**: recall ranks within one agent (each has its own thresholds,
  gate calibration and vector namespace), and its scores are not comparable from
  one agent to another. So each agent keeps its own order and the lists are
  interleaved by place: every agent's first row, then every agent's second. At one
  place the higher cosine to the query comes first, then the newer row. An agent
  whose rows all fell below the quality gate (`gate_fallback`) comes after every
  row that passed it. The list is cut at `limit`, or at the longest agent's
  answer when that is longer.
- **What a caller sees**: the agents are listed, and the rows recall returns are
  read back, through the caller's reach, as every read is narrowed. An agent the
  caller may not read and one that does not exist get the same answer.
- **Load**: each search runs one recall per agent on the server's own database
  connections, the ones an AI's recall reads through, so its statements queue
  with the agents' recalls. The service, or a server, ranks one search at a time,
  in the order the requests came; another waits up to 15 seconds for its turn and
  is then `429`. A client sends a search at each pause in typing and cannot take
  one back, so only a caller's newest request counts: an older one still waiting
  is answered `409` at once, and one running starts no further agent's recall and
  is answered `409`. A caller is one client and what it reads, and, when a
  provider's token says who signed in with that client, one person: people
  signed in with one client never replace each other's searches. No
  agent's recall starts once 15 seconds have passed since the first began, and
  `agents.searched` below `agents.readable` then says the answer is partial.
- **The text goes where a recall's goes**: it is embedded by the configured
  embedding service, an outside provider in `api` mode, and a search that reaches
  that service updates what the server knows of its health, as a recall does.

### The history of recalls and writes

From 2.7.0b2 a server keeps a row for each call that changed records, in the file the
recall log uses (`<db>.recall-log.db`, `cpersona/recall_log.py`), so that a person can
see what was written, when and by which tool. It is kept whether or not
[recalls are recorded](#recording-recalls), and no setting turns it off.

- **What a row holds**: the time, the tool, the way in (`via`), the agent the caller
  named (`actor`) and, with an ACL, its `client_id`; the agent whose records changed,
  the other agent of a merge, the project and the channel; references to the first 100
  records changed and how many things changed (`n`); and `detail`, a closed list of
  flags and counts such as the length before and after an edit. It holds no text of a
  record, no name of an entity, a folder or a file, and no hash of any of them.
- **Its time** is to the microsecond after 2.7.0b2, for a write and for a recall, so that
  those of one second are in the order they were made. Up to 2.7.0b2 it was a whole
  second, and the writes of a second stand above its recalls. A row with a whole second,
  which an earlier version on the same store still writes, stands above the others of
  its second.
- **Which calls leave one**: `store`, `update_memory`, `delete_memory`,
  `lock_memory`, `unlock_memory`, `archive_episode`, `delete_episode`,
  `update_profile`, `declare_associations`, `organize_folders`, `import_memories`,
  `merge_memories`, `delete_agent_data`, `export_memories`, and `check_health` and
  `deep_check` with `fix`. `via` is `mcp` for a tool called by its name, `gateway`
  for one called through `read_ops`, `write_ops` or `destructive_ops`, `batch` for the
  [write route](#the-write-route) and the [repair route](#the-repair-route), and
  `checkup` for `python -m cpersona.checkup`. One request of the write route with
  several operations leaves one row, whose tool is `batch`. A call that changed
  records of several agents leaves one for each; a repair that does not say whose
  records it changed counts under the agent the call named, or `*` without one.
- **What leaves none**: a call from a session that paused persistence, a dry run, a
  refused call, a `store` of a record already there, an edit or a deletion that found
  no record it may change, a folder operation that asked for what was already so, a
  check that repaired nothing; the tools that tune recall
  (`calibrate_threshold`, `set_recall_precision`); a 2.6 server on the same store, and
  a program that writes the database file itself or calls the package's functions.
- **How long it is kept**: the newest 5,000 rows, whatever the size of the recall log.
  `delete_agent_data` removes the agent's rows and its name from the others, and leaves
  one row that says when and how many records were deleted. A merge that empties its
  source removes the source's rows too, and always leaves the target's, which names the
  source, with an `n` of 0 when nothing had to be copied.
- **A missing row proves nothing**: a write is answered as made even when its row could
  not be kept (the file was locked or damaged, the disk was full). `dropped` in the
  answer counts the rows the answering process lost since it started.

`GET /api/v1/recalls` answers it:

- **The request**: `kind`, `recall` (the default), `write` or `all`; `agent`, one
  agent's exact id, on either side of a merge; `tool`, one tool or several separated by
  commas; `q`, a reference (`mem:12`) for the recalls whose trace names that record and
  the writes that changed it, or any other text for the recalls whose query contains
  it, which matches no write; `limit`, 1 to 200 (default 50); `before`, the `next` of
  an earlier page.
- **The answer** with `kind=write`, `kind=all` or `before`: `rows`, newest first and
  each with its `kind`; `next`, for the page after this one, or null; `recording`,
  whether `recalls` and `writes` are being kept and what decided it for the recalls
  ([below](#recording-recalls)); `dropped`. A write row carries
  `records`, the start of its first three records as they are now, or that they are
  gone. A write that names more than 100 records is found by its first 100.
- **Without `kind`**, or with `kind=recall` and no `before`, the answer is the recall
  log alone, as the dashboard reads it: `exists`, whether there is a logged recall or
  recalls are being logged, `rows` and `total`.
- **What a caller sees**: the rows of the agents it reads, and a merge only when it
  reads both. Rows under `*` and the `client_id` of a row go only to a caller who reads
  every agent.

`tests/test_write_history.py` pins what each tool leaves, that no text reaches the
file, and that a file that cannot be written changes no answer.

### Recording recalls

Whether recalls are recorded is decided, in order, by the server's
`CPERSONA_RECALL_LOG` when it is set to true or false, and by the choice the store's
owner made for the store; without either they are not
([Configuration](configuration.md#core-settings)). Every query's text is in the log, so
it is the owner's to turn on, and the choice saves setting the variable in every client's
entry: clients whose variable differs cannot share one service.

- **Reading it**: `recording`, in every answer of `GET /api/v1/recalls` that carries it, is
  `{"recalls": bool, "writes": bool, "decided_by": "server" | "store_choice" |
  "default", "store_choice": true | false | null, "recalls_kept": 200,
  "recalls_held": 37, "newest_recall": 52}`: whether each is being kept, what decided it
  for the recalls, the store's own choice, how many of the newest recalls are kept
  (`CPERSONA_RECALL_LOG_SIZE`), how many are held now, and the `id` of the newest of those
  (after 2.7.0b2; 0 when none is held). The last two are told only to a caller who reads
  every agent, and are left out when the file cannot be read.
- **Choosing**: `POST /api/v1/recalls` with `{"choice": true}`, `{"choice": false}`, or
  `{"choice": null}` for no choice of the store's own, answered
  `{"ok": true, "recording": {…}}`. It is taken only where
  [the tool list](#the-stores-tool-list) is chosen, behind the same checks and refused in
  the same way. While the server's setting decides, a choice is kept and changes only
  `store_choice`.
- **Deleting them**: `POST /api/v1/recalls` with `{"clear": true}`, taken and refused as
  the choice is, deletes every recall kept, of every agent, and is answered
  `{"ok": true, "cleared": 37, "recording": {…}}` with how many there were. What decides
  the recording and whether it is on do not matter, and the choice, the history of
  writes and the memories stay as they are. A recall answered before the request is
  deleted too, also when its row was still waiting to be written by the answering
  process; later ones are recorded if recording is on. After 2.7.0b2 the request can also
  say up to which recall: `{"clear": true, "through": 52}` deletes those whose `id` is at
  most that one and leaves the rest. A page that asks its user first sends the
  `newest_recall` it read with the number it showed, so that a recall recorded meanwhile
  stays. An earlier version refuses that request with `400` and deletes nothing. When the
  file cannot be written within a second the answer is `500` and nothing is deleted. The
  `id` of a deleted recall is never given to a later one.
- **What a deletion leaves on the disk**: when recalls are cleared, when
  `delete_agent_data` removes an agent's rows, and when the oldest rows are trimmed, the
  deleted text is overwritten, the file is written anew from the rows that remain, and the
  write-ahead log beside it (`<db>.recall-log.db-wal`) is emptied. Once the log is full
  every recorded recall trims a row, so the file is written anew after each one was
  answered, which takes longer the more recalls are kept. While another process reads or writes the file the
  write-ahead log cannot be emptied, and the text can stay readable until the next row is
  written with the file free. When another process keeps writing for longer than the
  deletion waits, or the disk is full, the file is not written anew, and a copy of the
  text can stay in it until the next deletion of any of the three kinds. That deletion
  also removes what an earlier version (2.6.17 to 2.7.0b1) deleted without overwriting.
- **When it holds**: from the next recall, in every process of this version that serves
  the store. Turning it off stops new rows and leaves the rows there are, until they are
  deleted as above. A session that paused persistence leaves no row whatever was chosen.
- **Where it is kept**: in `<store>.tool-surface.json`, beside the choice of tool list
  and written in the same way.

## The dashboard

From 2.7.0a2 the service serves the [dashboard](dashboard.md) itself, and
`cpersona dashboard` keeps no process of its own (up to 2.6 it ran one on the
fixed port 48700).

- **Its address** is `http://<label>.localhost:<port>/dashboard/`: the service's
  port, and a label of 128 random bits made when the service starts. A browser
  keeps storage, caches and service workers per origin, and the origin is new at
  every start, so nothing a program left at an address the service held before (a
  service worker that would read the sign-in code, say) reaches the page. Browsers
  resolve every `*.localhost` name to the loopback addresses themselves and try
  `::1` first, so the service holds its port on `::1` as well as on `127.0.0.1`:
  otherwise another account's program could listen there and be sent the sign-in.
  A service that could not hold its port on `::1` gives no link. The service
  answers the page only at that name, and that name only with the page; any other
  request is refused with 421. The page cannot be installed as an app and
  registers no service worker.
- **Signing in**: `cpersona dashboard` finds the store's service, or starts it,
  and asks `POST /api/v1/dashboard/link` with the service's token on a
  [proven connection](#telling-the-service-from-another-program-on-its-port). The
  answer is a link whose one-time code, after `#`, opens one session within 120
  seconds. The command opens only a link of that shape, so it never sends the
  browser to an address a program on the port chose. The page sends the code once,
  in a header of a POST from its own page (`Sec-Fetch-Site` and `Origin` say so; a
  request from another site's page is refused), and gets a session token, which it
  keeps for its tab and sends as `Authorization: Bearer`.
- **The session is not a cookie**: a browser sends a cookie for 127.0.0.1 to every
  program there, whatever its port. The token opens only the dashboard, which only
  reads; it lasts 8 hours and is renewed in a response header while the page is
  used. It is signed with a key the service makes when it starts, so it opens
  nothing after a restart, and the service's own token does not open the
  dashboard. The page reads what the [read API](#the-read-api) lets the service's
  caller read: everything, or with an access table the grants of the `local`
  principal. A session opens, and reads on, only while that principal has grants.
- **The page proves the service before each request**: the service stops when it
  has not been used for a while, and another program may then listen at its port;
  a tab left open would send it the next request. Once a page load, the page asks
  with its session for its key (`GET /dashboard/api/key`) and keeps it in memory
  only. The service derives the key, and an id that names it, from a secret it
  made when it started; on the remote dashboard each client gets a key of its
  own. Before each request the page sends the id and a random nonce to
  `GET /dashboard/api/proof`, without the session, and goes on only if the answer
  is the HMAC of the nonce under that key. A page that gets no proof, or is
  refused its key, or cannot use the key it got, sends nothing more, drops its
  session and the tabs it kept, never asks for a key again, and asks to be
  opened again. Where the tab is (folders, searches, open records) is
  kept sealed with a key derived from the same one (AES-GCM), and is not written in
  the address. The proof route needs no session because it gives out nothing that
  opens anything: what it signs is labelled apart from the seal key. A tab
  reloaded after the service stopped loads whatever holds the port then, which
  can read what the tab kept (a session that opens nothing once its service has
  stopped, and the sealed tabs) but not open it.
- **Its use keeps the service running**, as a client's does. A stopping service
  answers the page with 503.
- `open_dashboard`, called in the service, returns a link to the same page.

`cpersona dashboard` joins the service running for the store whatever its
settings, since the page only reads. When none runs it starts one, and a terminal
has none of the settings a client's configuration gives its server, so each
service notes the store's settings it runs with beside the store's path in the
list the dashboard reads (`~/.cpersona/stores.json`, owner-only, API keys among
the settings), and the dashboard starts the service with those. The store is
matched by the file, so a path spelled another way finds its clients' note.

Settings choose the environment a service starts in, so they are trusted only from
this user's private regular file and only under a store's setting names
(`CPERSONA_*` and `EMBEDDING_*`, less the per-connection ones). A list that is not
that file stops the dashboard with the reason, before the dashboard notes the
store in it; a note a server writes over it does not carry its settings over. The
list is written through a temp file no other writer holds, which a failed write
removes.

With no settings noted (no client has used the store through its service yet, as
right after an upgrade), the dashboard starts no service and serves the page
itself, reading the file read-only. A service it started would have only the
terminal's settings: the client that came next would be refused until that
service stopped, and the service would have run its start-up work on settings no
client chose. The first client to use the store notes its settings, and from then
on the service serves the dashboard.

## The write route

From 2.7.0a2 the local service also takes several writes in one request, and so
does an HTTP server with `CPERSONA_HTTP_WRITE_ROUTE` on: `POST /api/v1/batch`
(`cpersona/batch.py`). It is for a program that brings many records into a store,
which would otherwise make one tool call for each. The first is
`cpersona import --write`
([operations](operations.md#bringing-in-memories-another-tool-keeps-as-files)).

```json
{"agent_id": "notes", "project_id": "", "channel": "", "dry_run": false,
 "ops": [
   {"op": "add", "id": "notes:a.md", "content": "...",
    "source": {"type": "User", "id": "ada", "name": "Ada"},
    "timestamp": "2026-11-07T01:02:03+00:00", "metadata": {}},
   {"op": "update", "memory_id": 12, "content": "..."},
   {"op": "delete", "memory_id": 13},
   {"op": "lock", "memory_id": 14},
   {"op": "unlock", "memory_id": 15}
 ]}
```

- **Each operation is a tool call**: `add` runs `store`, `update` runs
  `update_memory`, `delete` runs `delete_memory`, `lock` runs `lock_memory` and
  `unlock` runs `unlock_memory`, through the handler the server holds for that
  tool. The access table, a paused session, the content rules and the duplicate
  checks therefore apply as they do to the tools, and each operation is answered
  with its tool's answer, in its place in `results`.
  There is no second way to write. The agent is the request's, so one batch
  writes one agent's records. `project_id` and `channel` say where an `add`
  lands; every other operation names its row by id.
- **An `add` can say who wrote the text** (`source`), in the form `store` takes at
  its top level: a program that writes what a person typed names the person.
  Without it `store` records the request's agent, and with `{}` that the producer
  is unknown. A text the same project and channel already hold under another source
  id is `rejected`, and `existing_id` names the row that holds it.
- **An `add` can lock what it stores** (`"lock": true`), as `store` can, without a
  second request. The lock follows the write, and `locked` in the answer says
  whether it was made: a record can be `stored` with `locked` `false`. In a dry run
  it is always `false`, since nothing is locked.
- **`lock`, `unlock` and an `add`'s `source` and `lock` came after 2.7.0b2.** An
  earlier server does not know them and answers `400`, having run nothing.
- **A request that is not well formed runs nothing** (`400`): every operation is
  read and checked against its tool's argument schema before the first one runs.
  A key the request or an operation does not take is refused, not ignored. One
  request carries at most 100 operations, in a body no longer than the server's
  budget for one (`CPERSONA_HTTP_MAX_BODY_BYTES`, `413`).
- **Operations are committed one by one**, in order. One the store refuses (a
  duplicate, a locked or missing row) is answered in its place and does not stop
  the ones after it, as it would not have between tool calls. The request as a
  whole is not a transaction.
- **`dry_run` writes nothing.** Each operation runs its tool up to the point
  where the write would start, so the answer comes from the write's own checks.
  An `add` answers `would_store`, or the `skipped` or `rejected` a write would
  get. An `update`, a `delete`, a `lock` or an `unlock` answers `would_update_id`,
  `would_delete_id`, `would_lock_id` or `would_unlock_id`, or says why the row
  cannot be changed. The answers describe the store as it is: a `delete` of a
  locked row is refused in a dry run also when an `unlock` of it comes before.
  No embedding is computed. No tool argument reaches this: a tool called by its
  name always writes.
- **An HTTP server has it when asked**: with `CPERSONA_HTTP_WRITE_ROUTE` on
  (off by default), behind the bearer check in front of its MCP endpoint, with
  the read API beside it. The remote dashboard does not open it: one request
  carries up to 100 writes, and a server that shows its records in a browser
  should not take them without being asked. Each operation is the tool call that endpoint would take from the
  same caller: with an access table, under the grants of the client the token
  names, and for a client scoped per user (`per_subject`), on that person's own
  records (`"agent_id": "@me"`). A caller therefore writes nothing here that it
  could not write through the tools. A browser's dashboard session does not reach
  the route, and a request whose `Origin` names another site is refused (`403`).
  On a server with neither the write route nor the remote dashboard the path is
  the MCP endpoint's; with the dashboard alone it is `404`. Each request leaves
  one line in the server's log: the client, the agent, how many operations of
  each kind and how they were answered, with no text of any record.
  `cpersona import --write --remote` writes there. Any other method on the route
  is `405`.
- **Embeddings are computed as each record is written**, as `store` computes
  them. A record can be found when its request returns, and a sender paces
  itself by the size of its batches.
- **What holds it**: `tests/test_api_v1_batch.py` sends the route to both
  servers as the server builds each.

## The repair route

The local service lets a program on the same machine, such as the desktop app, run
a repair: `POST /api/v1/repair`. An HTTP server does not have the route (`404`
where it serves the read API): a repair can discard records, and a caller on
another machine has the tool, which a host asks the person about.

```json
{"checks": ["null_embedding", "null_episode_embedding"],
 "dry_run": false, "continue_backfill": true}
```

- **It is a tool call**: `check_health` with `fix`, over every agent, through the
  handler the service holds for that tool, behind the same checks as every other
  route. The access table (`403`) and a paused session (`repairs_skipped`) hold as
  they do for the tool, and so does everything a repair leaves alone.
- **A repair names its checks.** Some repairs shorten or delete records
  (`check_health`'s description lists them), so a body without `checks`, or with an
  empty list, repairs nothing and is refused (`400`), where the tool would run every
  repair. An unknown check, one that only reports, and a key the route does not
  take are refused too.
- **`dry_run` writes nothing.** It answers what the checks find, with how many of
  the rows a repair could fix (`repairable`). Without `checks` it looks at every
  check that has a repair. A check that could not look is a `check_crashed` finding,
  as it is for the tool.
- **The answer** is the tool's, with `ok`, `dry_run` and `backfill_queued`. It comes
  when the repair has ended, which can take many minutes.
- **A repair that fails is `502`**, with `ok` false and an `error` that names the
  checks whose repair failed. The findings in the same answer say why: the check raised
  (`check_crashed`), or what it tried did not take (`fixed` false, or `rebuilt` false for
  the coarse index). A row a repair may not touch, and rows it has yet to reach, are
  findings of a repair that ran (`200`).
- **Vectors**: for the two checks above, `re_embedded` is how many rows got a vector
  and `remaining` how many still have none: one run embeds at most
  `CPERSONA_REEMBED_ROW_CAP` rows of each kind. A check that raised has neither number;
  `backfill.remaining` in `GET /api/v1/state` has the count. The
  [background fill](architecture.md#background-task-queue) goes on with the rest, and
  `backfill_queued` says whether it is on. With `continue_backfill` false the repair does
  not queue it; a fill that was already on goes on.
- **One at a time**: while a repair runs, one asked for over MCP included, or a dry
  run of this route, another request is `429`. `vectors` in `GET /api/v1/state` says
  that a repair is running (`repair_busy`) and how many vectors are missing
  (`backfill.remaining`). A repair writes the vectors it computed together, so that
  number moves when it has them all, not one by one.

What a repair that fails or is cut short leaves:

| What happens | The repair | What tells of it |
|---|---|---|
| The caller goes away | runs to its end; the service does not count as idle before that | `repair_busy` until it ends, and a line in the service's log |
| The service is asked to stop | runs to its end and is answered; other requests get `503` meanwhile | the answer |
| The service reaches its idle period | the service goes on until the repair has ended | `repair_busy` |
| The embedding backend fails on the way | writes the vectors it got | `remaining`; the background fill waits for the backend |
| The repair of one check fails | undoes what that check wrote if it raised; the other checks are repaired | `502` with the findings, and a line in the log |
| The run raises outside its checks (the store cannot be read, for one) | keeps the steps it had committed and undoes the one it was in; with `continue_backfill` the background fill makes the vectors those had cleared | `502` without findings, and a line in the log |
| The process ends at once (a crash, a kill) | keeps the steps it had committed and undoes the one it was in | the next service counts what is missing from the store, and fills it |

A repair commits in steps, each whole or not at all: the repairs of rows, then the
vectors those had cleared, then the coarse index file. So the store is never left
in the middle of one, and `backfill.remaining` and a dry run count what is left from
the store itself.

## The store's tool list

Which tools `tools/list` shows is decided, in order, by the client's own
`CPERSONA_TOOL_SURFACE` (its relay sends it with each request), the server's,
the list the store's owner chose for the store, and the store's age
([Configuration](configuration.md#core-settings)). The owner's choice saves
setting the variable in every client's entry.

- **Reading it**: `GET /api/v1/tool-surface`, beside the read API on the local
  service and an HTTP server alike, answers
  `{"ok": true, "surface": "default" | "full", "decided_by": "connection" |
  "server" | "store_choice" | "store_age", "store_choice": "default" | "full" |
  null}`: the list a client that connects next and sends this request's
  `X-CPersona-Tool-Surface` header is shown, what decided it, and the store's own
  choice. An HTTP server answers with the list it decided first (below), so its
  `store_choice` can differ from what decided its list until it restarts.
- **Choosing**: `POST /api/v1/tool-surface` with `{"choice": "default"}`,
  `{"choice": "full"}`, or `{"choice": null}` to leave the list to the store's
  age again, answered as the read is. Only on the local service, and only to its
  owner: the request passes the checks the write route's does (the token, the
  Host and `Origin` checks, the body budget), and with an access table, whose
  `local` caller is narrowed to its grants, it is refused (`403`). A body that
  says anything else changes nothing (`400`). An HTTP server's list is its
  operator's setting, so there the route only reads (`405`). A store with a
  choice is not given the daily notice that it can switch, and neither is a
  connection whose list that choice decided, after the choice is cleared. Each
  choice written leaves one line in the server's log, with the choice it
  replaced.
- **It reaches the next connection**: the server declares no `listChanged` and
  sends no notice of a change, so a client reads the list when it connects, and
  a connection the service has named keeps the list it was shown first. A
  client connected when the choice is made keeps its tools until it reconnects.
  The service remembers the 256 connections that asked most recently; one it
  has forgotten is decided again when it next asks. Connections with no name --
  an HTTP server's, which keeps no session, and one made to the local service
  without the `X-CPersona-Connection` header a relay sends -- are shown what the
  store decided the first time the server asked, and get a new choice at the
  server's next start.
- **Where it is kept**: in `<store>.tool-surface.json` beside the store, with
  whether the store is new and when it was last told, owner-only and replaced
  whole. It is read, changed and written under `<store>.tool-surface.json.lock`,
  so a process that records the notice does not drop a choice another process
  wrote, or the other way round, and a running server reads a choice another
  process wrote. On a filesystem that does not lock, the file is only created,
  never replaced: whether the store is new is still recorded, and a choice
  answers `500`. A value this version does not know is no choice, and is kept
  as it was written. The owner's choice of [recording recalls](#recording-recalls) is in
  the same file. 2.6 does not read the file.

## Callers that declare no session key

A caller that sends no `session_key` used to land in the stdio process's one
bucket, which was that client's own. In a service shared by several clients that
bucket would be shared too: a keyless `pause_persistence` from one client would
silently skip the writes of another.

So each relay names its connection (a random id per launch, sent in the
`X-CPersona-Connection` header), and the service makes that name the bucket of a
keyless caller ([session identity](SESSION_IDENTITY_DESIGN.md)). The bucket is
still undeclared: responses read as they did under stdio (`scope: "process"`), the
degraded-recall runbook is given once per connection, and the `identity_shared`
flag stays off. A declared key works as before. The remote HTTP transport ignores
the header.

## Lifetime

- **Idle stop**: the service stops when nothing has used it for
  `CPERSONA_SERVICE_IDLE_MINUTES` (30 by default; `0` keeps it running). A
  request in progress is use, and so is a repair until it ends, whoever asked for it,
  and a connected client: each relay tells the
  service it is still there every five minutes, so a client that is open but quiet
  does not lose the service, and with it a pause it set.
- **Explicit stop**: `cpersona service stop [STORE or KEY]`; `cpersona service list`
  shows the recorded services without their tokens. The next request of a client
  starts the service again.
- **Kept stopped**: `cpersona service hold [STORE or KEY]` stops the service and
  keeps it stopped until `cpersona service start [STORE or KEY]`. The hold is
  `<key>.hold`, whose presence alone is the state, written and removed under the
  store's start lock. `ensure` refuses a held store before it stops an earlier
  version's service or starts one, so a relay's first attempt and its recovery,
  the dashboard and the importer all answer with why (`ServiceHeld`), saying the
  user stopped it, instead of serving. `hold` writes the hold before it looks at
  the liveness lock, and a service looks for the hold only once it holds that
  lock and exits if it finds it: a service starting as the store is held either
  sees the hold or is found and asked to stop, through its record once it writes
  one. `start` lifts the hold and starts the service through `ensure` under one
  lock, with the settings noted for the store (as the dashboard does), else its
  own environment when that names the store, else it only lifts the hold. A
  service of a client's own is not held: it serves one client, is recorded
  nowhere, and its store is not a path. 2.7.0b1 does not know the hold: its
  clients start a held store's service, which clients of later versions then
  neither use nor stop, so the store keeps one writer.
  The [local embedding service](embedding-server.md) has the same hold,
  `~/.cembedding/service.hold`, one for the user rather than one for each store. Its
  command does not keep the start lock while it waits, because that service takes the
  lock as it stops.
- **Restart**: when a relay finds nothing listening (the service stopped while
  idle, crashed, or the machine slept through its idle period), or what listens
  does not prove itself (the port now belongs to another program), or the service
  refuses a message unread (503: it is stopping), it finds or starts a service
  once and sends the message again; nothing had run, so nothing runs twice. If
  that fails too, the client gets an error naming the service's log.
- **No service at first**: a relay whose first attempt found no service keeps
  running. Each request asks again, and one that still finds none is answered with
  why.
  The relay never falls back to serving the client in-process: a client stays, and two
  of them would be two writers.
- **Startup failure**: a service that exits before it records itself, or has not
  recorded itself and answered within 60 seconds, is reported with the last lines
  of its log and ended. A service that cannot write its record does not serve: no
  relay could find it.

## Starting a service that outlives its client

The service has to survive the client that started it: closing one editor must not
stop the memory of another. What that takes was measured on each platform before
the design was fixed.

- **Linux**: the service is started in a new session. It survives the client's
  process group being killed, and an ssh connection that launched it over stdio
  being closed.
- **macOS**: the service is started by launchd (`cpersona/launchd.py`). A new session
  is not enough there: macOS keeps the processes an app starts in the app's
  coalition, and ends what is left of it a few seconds after the person quits the app
  from the Dock. Up to 2.7.0b1 a service that a desktop app had started ended with the
  app, while other clients used it. A job of launchd's has a coalition of its own. The
  job is there only while the service runs: nothing is written to
  `~/Library/LaunchAgents`, and nothing starts at login.
    - What a job is given can be read with `launchctl print`, and some settings are
      secrets. So the job is a small launcher that reads the command and the
      environment from an owner-only file in the service directory, which is removed at
      once, and becomes the service. It reads the file only in a folder that is the
      owner's and closed to others: where others may write in the service directory, they
      could put a command of theirs in its place.
    - It is started directly, in a new session, where launchd cannot start it: nobody is
      logged in on the screen (over ssh), a sandbox does not allow it, or the launcher
      does not come up within 10 seconds. The launcher takes the file by renaming it and
      a client that gives up removes it; only one of the two can, and that one goes on, so
      two services never come of it.
    - It is also started directly where it may need a permission the person gave to the
      app, because a job of launchd's does not have it: a path in the settings, the
      service directory or the program itself is in a folder macOS asks about (Desktop,
      Documents, Downloads, iCloud Drive) or on another volume, or the settings name an
      embedding server that may be on the local network: one on another computer, unless its
      address is on the internet for certain (`api.openai.com`, which mode `api` uses by
      itself, or a public IP address). No name is looked up for this. A proxy on another
      computer does not count: only the check for a newer release needs it, and starting
      directly for that would end the service with the app for everyone behind a proxy.
    - The path of an `export_memories` or `import_memories` call is not known at the start.
      In such a folder macOS may ask again, in the name of a Python, or refuse, and the
      tool's error then says so.
    - A service started directly still ends with the app, and the next use starts it
      again. The client's log says why it was started so, naming the setting and not its
      value.
- **Windows**: the service is started detached, in a process group of its own,
  outside the job the client runs in, and through an intermediate process that
  exits at once. Each part is needed. A detached process alone ended with the
  session that started it; breaking away from the job kept it alive across the
  session but not when the client ended its process tree, which follows the
  parent link that the intermediate process removes. The first start of the
  server is slower on Windows (the import), and later connections are not.
- **Sandboxed clients**: a client that runs its tools in a read-only sandbox still
  reached a service on loopback, and the service outlived the client.
- **Every platform**: the service runs in the service directory, not in the
  client's working directory, and its Python is started with `-P` and
  `PYTHONSAFEPATH=1`. A client's working directory is often a project the person
  has just opened, and `python -m` looks there first for the module it runs and
  for every module that module imports. A path setting given relative to the
  client's working directory reaches the service as the absolute path it names
  there: a store setting is compared as that path, and `CPERSONA_SERVICE_DIR`
  is where the service holds its liveness lock. A relative `output_path` or
  `input_path` given to `export_memories` or `import_memories` is resolved in
  the service directory, so give those tools an absolute path.

## Files

`~/.cpersona/services/` (`CPERSONA_SERVICE_DIR` moves it), owner-only:

| File | What it holds |
|---|---|
| `<key>.json` | written by the service once it listens, and removed as it ends: port, process id (the service's own), version, start time, the store, the token, the hash key, and the mark that it proves itself |
| `<key>.lock` | held while a relay finds or starts the service |
| `<key>.alive` | held by the service for as long as it runs; whether it is held is how a relay tells that a service runs |
| `<key>.log` | the service's output; started afresh when it passes 5 MB at a start |
| `<key>.log.start.*` | macOS, for the moment of a start: the folder with what launchd's launcher is given. One left by a client that was killed is removed at the next start of the service, a direct one too |
| `<key>.hold` | there while the user keeps the store stopped (`cpersona service hold`); the store's path and when it was held, for the list. Not `.json`, which every version lists as a record |

The key is a hash of the store's path as the file is spelled. A service also holds
the `.alive` file of the key 2.7.0a1 used for the same store (a hash of the path
and the version), and of the key 2.7.0a2 used for its client's spelling where that
differs ([why](#which-service-a-client-uses)).

Every folder the package creates on the way is owner-only too, so making
`~/.cpersona/services/` on a new account makes `~/.cpersona` owner-only as well.
A folder that already exists keeps its mode. While the services' records or the
dashboard's list of stores are kept in `~/.cpersona`, `check_health` reports that
folder when other accounts can reach it, and its `file_permissions` repair
narrows it to `0700`, since only this package writes there.

## What is not here yet

- **The dashboard's own server and sign-in** are removed once a desktop app can be
  installed and does what the dashboard does, remote servers included. Until then
  the dashboard gets security fixes only; `open_dashboard`, `cpersona dashboard`
  and `cpersona dashboard --remote` stay, and will open the app
  ([Upgrading to 2.7](upgrading-to-2.7.md)).
- **A container that runs `cpersona` under an init process** (`docker run --init`)
  uses the store's shared service, which the system kills when the container's
  command exits, as it did for every container up to 2.7.0a2. Only a relay that
  is itself the container's first process stops the service before it exits.
- Not planned for 2.7: registering the service with the operating system's service
  manager. It starts when a client needs it, on macOS as well, where launchd starts it
  but keeps no registration.

## Invariants

1. One service per store: a second client of the same store and
   settings joins the running service (`tests/test_local_service.py`, the test that
   starts real services).
2. A client with other settings is refused with the names of the differing settings
   and no values.
3. No request reaches the MCP endpoint without the token and a loopback Host.
   The Host is checked first, and the proof route is the one path served without
   the token (`tests/test_local_service.py`).
4. A keyless caller's in-process state is its connection's: one connection's pause
   does not skip another's writes.
5. The service stops only when idle (no request in progress, no recent request or
   heartbeat), or when asked.
6. A relay retries a message only when nothing ran (nothing was sent, or the
   service refused it unread), and only once.
7. At most one service runs per store, whatever the versions of its clients: a
   service takes the store's liveness lock before it opens the store and exits if
   the lock is held, a relay starts none while it is held, and a relay replaces an
   older version's service only once that service has let go of the store.
8. A client sends nothing but the proof question, which carries no token, to a
   port until what listens there has proven it holds the service's token; a relay
   starting a service sends nothing to any port until the service has recorded
   itself (`tests/test_service_proof.py`, `tests/test_local_service.py`).
9. No client that stays connected is served in its own process; a command is, for its one
   call, under the same locks (`tests/test_in_process.py`). A service of a client's own
   serves that client alone, is recorded nowhere, and stops when its relay ends
   (`tests/test_270b1_own_service.py`).
10. A relay that is the first process of its namespace stops its store's service,
    and waits for it, before it exits: when its client closes, and on SIGTERM
    (`tests/test_270b1_own_service.py`).
11. No client of this version starts or joins the service of a store kept stopped,
    and no service of this version serves one; only `cpersona service start` lifts
    the hold (`tests/test_service_hold.py`).
