# The local service

> **Applies to: CPersona {{ version_line }}.**

From 2.7, every MCP client on a machine that launches `cpersona` over stdio is
served by one server per store: the store's local service. The first client to
start starts the service, and the clients after it join the same process, so a
store has one writer however many clients are open. The client's configuration
does not change: the entry that launched `cpersona` before launches it now.

This page covers what that means when you run CPersona. Why it is built this way,
and the rules it keeps, are in the [design record](LOCAL_SERVICE_DESIGN.md).

## What a client start does

1. The `cpersona` command works out the store: the absolute path of
   `CPERSONA_DB_PATH`. Two clients that name one file differently, through a link
   or in another case where the file system ignores case, name one store.
2. If a service runs for that store, the command relays the client's messages to
   it over loopback HTTP. If none runs, it starts one in the background and then
   relays.
3. The service keeps running when the client that started it exits, so closing
   one editor does not stop the memory of another. On macOS this needs launchd to
   start it (from 2.7.0b2): macOS ends what an app started when you quit the app.

A command such as `cpersona store` uses the service while it runs, and does without one
where the store has no embedding model ([Command line](cli.md#calling-a-tool)).

On a Mac, CPersona starts the service without launchd in these cases:

- nobody is logged in on the screen;
- the store, a file named in the settings or CPersona itself is in a folder macOS asks
  you about (Desktop, Documents, Downloads, iCloud Drive) or on another volume;
- the settings name an embedding server on another computer, other than `api.openai.com`
  or a public IP address.

The permissions you gave the app would not count for a service that launchd starts. A
service started without launchd ends a few seconds after you quit the app that started
it, and the next request of any client starts it again. The client's log says when a
service was started this way, and why.

The path you give `export_memories` or `import_memories` is not known when the service
starts. If it is in one of those folders, macOS may ask you again, naming Python and not
the app, or refuse. Use a file in another folder, or set `CPERSONA_EXPORT_DIR` to the
folder in every client of the store and stop the service: the app then starts it directly,
and the permission you gave the app counts.

A client whose store is not named by a path gets a service of its own instead,
started for that client alone (from 2.7.0b1; until then such a client was served
in its own process). `:memory:` is private to its client and ends with it, and a
`file:` name cannot be made the absolute path of one file. Such a service is the
client's own child. It is recorded nowhere, so `cpersona service list` does not
show it and no other client joins it. It runs in the client's working directory,
and it stops when its client exits.

A `cpersona` that is the first process of a container, as with `docker run -i`,
uses its store's service like any other client, so another client in the
container (`docker exec`) and `cpersona import --write` join it. When that
process exits, the system kills every other process in the container at once, so
from 2.7.0b1 it asks the service to stop and waits for it first: when its client
exits, and when the container is stopped (`docker stop`).

## Clients of one store share its settings

A service runs with the settings of the client that started it. A client whose
settings for the store differ is refused, and every request it sends is answered
with an error that names the differing settings, never their values. Give every
client of a store the same `CPERSONA_*` and `EMBEDDING_*` values, or stop the
running service so that the next client starts one with its own
([Troubleshooting](troubleshooting.md#a-client-is-refused-because-the-service-is-running-with-other-settings)).

The settings that describe one connection may differ between clients:
`CPERSONA_TRANSPORT`, `CPERSONA_REMOTE_URL`, `CPERSONA_AUTH_TOKEN`,
`CPERSONA_PROXY_MAX_INFLIGHT`, `CPERSONA_HTTP_HOST`, `CPERSONA_HTTP_PORT`,
`CPERSONA_SERVICE_DIR` and `CPERSONA_AGENT_ID`.

## Listing and stopping services

```sh
cpersona service list          # the services recorded on this machine, without their tokens
cpersona service stop          # ask every recorded service to stop
cpersona service stop KEY      # ask one service to stop; a store's path works too
cpersona service hold STORE    # stop it and keep it stopped
cpersona service start STORE   # start it again; a key from the list works too
```

`cpersona service list` asks each service what it is, which counts as use.
[`cpersona doctor`](cli.md#looking-at-the-connections) does not: it says which AI
apps use each store and whether its service runs, and a service it looked at
stops when it would have.

A service also stops by itself when nothing has used it for
`CPERSONA_SERVICE_IDLE_MINUTES` (30 by default). A connected client counts as
use: each relay tells its service at least every five minutes that it is still
there. Set
the variable to `0` to keep the service running until you stop it.

A stopped service is started again by the next request of any client of its
store. The relay sends that request again only when nothing had run, so nothing
runs twice. State held in memory, such as a no-persist pause, does not survive
the restart, and the client is told when it was lost.

`cpersona service hold` stops a store's service and keeps it stopped, whether or
not it was running: until `cpersona service start` starts it again, every request
of its clients is answered with an error saying the user stopped CPersona for
that store, and nothing is read or saved. The dashboard and
`cpersona import --write` are refused the same way when they would go through
the service. `cpersona service list` marks each store kept stopped
with `"held": true`, and lists it even when no service of it is recorded.
`cpersona service stop` does not lift the hold. Without a name, `hold` keeps
every running store stopped and `start` starts every store kept stopped.

`cpersona service start` starts the service with the settings the store's last
service ran with, as the dashboard does, so the AI apps that use the store are
not refused. When none are noted, it uses its own environment if
`CPERSONA_DB_PATH` there names the same store; otherwise it lifts the hold
without starting the service, and the first AI app that uses the store starts
it. The hold is lifted just before the service starts, so a start that fails
after that leaves the store no longer kept stopped; the command's error says
whether the store is still kept stopped.

## Updating CPersona

One service runs per store, whatever the versions of its clients. A client of a
newer version asks an older version's service to stop, waits up to 60 seconds
for it to finish the requests it is running, and starts its own. A client of an
older version uses the newer service. Clients therefore pick up an update one at a
time, and the store keeps one writer throughout.

2.7.0a1 is the one release that keyed its service by version as well. A client
still on 2.7.0a1 is refused while a later version's service runs: update every
client of a store past 2.7.0a1.

To go back to 2.6, close the AI apps that use the store and run `cpersona service stop`
first, so that no 2.7 service is left writing the store beside the 2.6 servers. An app
left open starts one again with its next request.

A store is kept stopped only by the versions that know `cpersona service hold`,
which 2.7.0b1 does not. An AI app still on 2.7.0b1 starts a held store's service
on its next request; clients of later versions then neither use nor stop that
service, so the store still has one writer, and `cpersona service list` shows the
store running and held. An AI app that was open before an update keeps the
version it started with until it is restarted. Update every client of a store
before relying on the hold.

## Files

The services are recorded in `~/.cpersona/services/` (`CPERSONA_SERVICE_DIR`
moves it), which only the owner can read:

| File | What it holds |
|---|---|
| `<key>.json` | the service's port, process id, version, store, token and hash key, written by the service when it starts listening and removed when it stops |
| `<key>.lock` | held while a client finds or starts the service |
| `<key>.alive` | held by the service for as long as it runs |
| `<key>.log` | the service's output, started afresh when it passes 5 MiB at a start |
| `<key>.hold` | there while the store is kept stopped (`cpersona service hold`), with the store's path |

The key is a hash of the store's path as the file is spelled. When a service
fails to start, or a client cannot reach it, the error names the log to read.

The service picks its own port. Before a client sends the service anything on a
new connection, the service proves it holds the token in its record, so a program
that takes the port after the service stops receives nothing from the client
([how](LOCAL_SERVICE_DESIGN.md#telling-the-service-from-another-program-on-its-port)).

## Things that differ from 2.6

- **Relative paths given to tools.** The service runs in the service directory,
  not in the client's working directory. A relative `output_path` or
  `input_path` given to `export_memories` or `import_memories` is resolved
  there, so give those tools an absolute path.
- **A caller that declares no `session_key`** gets a bucket of its own per
  connection, as it had its own process before. One client's keyless
  `pause_persistence` does not skip another client's writes.
- **No client is served in its own process.** `CPERSONA_LOCAL_SERVICE=off` did
  that up to 2.7.0a2, for reporting problems with the service. From 2.7.0b1 it
  is not read: a client that still sets it is relayed like any other, and the
  relay logs that the setting was ignored.
- **A server on another machine** is not a local service. To share one store
  across machines, run the [HTTP transport](http.md).
