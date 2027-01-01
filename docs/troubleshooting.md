# Troubleshooting

> **Applies to: CPersona {{ version_line }}.**

Each entry starts from what you see, says why it happens and what to do, and
links to the page with the details. If you do not know where to start, run
[`cpersona doctor`](cli.md#looking-at-the-connections): it says which AI apps on
this computer are connected to CPersona and what is wrong with their entries, and
shows no token or address.

## The first start stops with `no such tokenizer: trigram`

The full-text index uses the FTS5 trigram tokenizer, which SQLite added in 3.34,
and the Python that runs CPersona was built with an older SQLite. Run CPersona
on a Python whose SQLite is 3.34 or newer
(`python3 -c "import sqlite3; print(sqlite3.sqlite_version)"` prints the
version), or set `CPERSONA_FTS_ENABLED=false` to start without that index:
keyword search over memories then falls back to a `LIKE` scan, and episodes get
no keyword search.
→ [Getting Started: prerequisites](getting-started.md#prerequisites)

## A recall response carries an `advisory`

The query could not be embedded, so the recall ran without its vector search.
`advisory.reason` says why, and `advisory.runbook` says what to try. The usual
causes are an embedding server that is not running or not reachable at
`CPERSONA_EMBEDDING_URL`, and a model that was installed while the `cembedding` package
that runs it was not. An `advisory` with `degraded: false` reports no fault: it says once
that no embedding model is in use and memories are found by their words (after 2.7.0b2).
→ [Operations: detecting a dead embedding server](operations.md#detecting-a-dead-embedding-server)

## The agent says a tool such as `recall` does not exist

A store created by 2.7 shows a client nine tools, and every other tool is an
operation of one of three gateways: `recall` is
`read_ops(op="recall", args={...})`. Call it through its gateway, or set
`CPERSONA_TOOL_SURFACE=full` to list every tool under its own name.
→ [Tools: what a client sees](tools.md#what-a-client-sees)

## The HTTP transport refuses to start without `CPERSONA_AUTH_TOKEN`

Over HTTP every tool, deletion and file export included, would answer anyone
who can reach the port, and a loopback address does not prevent that: tunnels,
reverse proxies and published container ports all forward to it. So the server
does not start without credentials. Set `CPERSONA_AUTH_TOKEN`, or run it with a
grant table in `CPERSONA_ACL_FILE`. For local development only,
`CPERSONA_ALLOW_UNAUTHENTICATED_HTTP=true` starts it with no authentication;
only the word `true` turns that on.
→ [Using CPersona over HTTP: authentication](http.md#authentication)

## A client is refused because the service "is running with other settings"

From 2.7 the clients of one store share one local service, which runs with the
settings of the client that started it. A client whose settings differ is
refused, and the error names the settings that differ. Settings here are the
`CPERSONA_*` and `EMBEDDING_*` variables, apart from the few that describe one
connection. Give the client the same settings as the others that use the store,
or close those clients and let the service stop once it is idle;
`cpersona service stop` stops it at once.

A client told `CPersona is stopped for <store>` is refused for another reason:
the store was stopped with `cpersona service hold`, and no client starts it again
until `cpersona service start` does, with the store's path or the key
`cpersona service list` shows
([listing and stopping services](local-service.md#listing-and-stopping-services)).
An AI app opened while the store was stopped may show CPersona as a server that
failed to start; after starting the store, reconnect CPersona in the app or
restart the app.
→ [The local service: clients of one store share its settings](local-service.md#clients-of-one-store-share-its-settings)

## On Windows, a client is told access to `.cpersona` is denied

The error says that the service "could not use its directory", with
`[WinError 5]`. CPersona ran once as administrator, from a terminal opened that
way for instance, and an earlier version (up to 2.7.0b1) then made
`%USERPROFILE%\.cpersona` for administrators alone. Your AI apps run without
those rights and cannot use the folder. Open a terminal as administrator and give
it back to yourself; the memories in it stay as they are:

```
icacls "C:\Users\<you>\.cpersona" /grant "<you>:(OI)(CI)F" /T
```

Then restart the AI app. The error of a later version contains this command with
your own folder and account filled in, and later versions make the folder so that
you can use it either way.

## `store` answers `skipped`

Nothing went wrong. The memory was not written because it was already there
(the same `id`, or the same content under the same source), and `reason` says
so, or because writes are paused, which the response marks with
`persisted: false`. A duplicate is skipped, not updated: `update_memory` changes
a stored memory.
→ [Behavior contracts: dedup](behavior-contracts.md#5-dedup-semantics-skip-not-upsert)

## A call answers `permission_denied`

The server runs with a grant table (`CPERSONA_ACL_FILE`), and the client has no
grant for that agent, or has `read` where the call writes. Add the grant to the
table.
→ [Using CPersona over HTTP: one token per client](http.md#one-token-per-client)

## Recall returns fewer rows than `limit`

`limit` is a ceiling, not a target. The quality gate drops candidates that score
below the agent's threshold, so a weak query returns fewer rows rather than
weaker ones.
→ [FAQ: recall returns too few results](faq.md#recall-returns-too-few-results-which-knob-actually-widens-the-gate)

## Old memories are found by keyword but not by meaning

Vector search ranks only the newest `CPERSONA_MAX_MEMORIES` records (10,000 by
default). Older records stay in the store and are still found by keyword
search; to reach them by meaning as well, raise `CPERSONA_VECTOR_REACH` above
the window or turn on the far seats.
→ [FAQ: when the corpus grows past the window](faq.md#what-happens-when-the-corpus-grows-past-cpersona_max_memories)

## The dashboard opens a different store than expected

`cpersona dashboard` opens the store `--db` names, else `CPERSONA_DB_PATH`, else
the one a CPersona server opened last. `cpersona dashboard --list` lists the
stores servers have opened; pass the one you mean with `--db`.
→ [The dashboard](dashboard.md)

## An index file's `status` exits with 2

The file is there but cannot be used: it does not load, or the changes made
since it was built can no longer be read from the change log. `status` prints
the reason and a hint. Recall does not depend on the file: until it is usable
again, recall reads SQLite and returns the same answers, more slowly. Run the
command's `build` to write the file again; a file that does not load is deleted
first.
→ [Index files](index-files.md)
