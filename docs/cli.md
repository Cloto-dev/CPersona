# Command line

> **Applies to: CPersona {{ version_line }}.**

The `cpersona` command runs the server, and its subcommands work on a store
from a terminal. `python -m cpersona` runs the same command. Each row links to
the page that describes the command in full.

| Command | What it does |
| --- | --- |
| `cpersona` | Starts the server. Under stdio, the default transport, it relays the client's messages to the store's [local service](local-service.md), and starts that service when none is running. A client whose store is not named by a path gets a service of its own, which stops when the client exits; a `cpersona` that is a container's first process stops the store's service before it exits. Under the [HTTP transport](http.md) it serves HTTP. |
| `cpersona tools` | Lists the MCP tools, each with the first sentence of its description. A tool marked `[--yes]` is marked destructive. |
| `cpersona TOOL [MAIN] [--NAME VALUE ...]` | Calls one MCP tool through the store's local service, starting it when none runs, and prints the tool's MCP result as JSON. The store is the one `CPERSONA_DB_PATH` names, else the only one a CPersona server has opened on this machine. The main argument (a query, a content, refs) may be given without its name; the others are typed from the tool's input schema, and `cpersona TOOL --help` lists them. `--agent_id` defaults to `CPERSONA_AGENT_ID` when it is set. A tool marked destructive runs only with `--yes`: without it nothing is called, and the command prints what it would have called and exits 2. `--remote` calls the server `CPERSONA_REMOTE_URL` names instead. |
| `cpersona --help` | Lists the commands. A word that is neither a command nor a tool is refused. |
| `cpersona service list` | Lists the local services recorded on this machine, without their tokens. |
| `cpersona service stop [KEY]` | Asks every recorded local service, or the one with `KEY`, to stop. A service also stops by itself once it has been idle. |
| `cpersona dashboard` | Opens the read-only [dashboard](dashboard.md) of a store in the browser. |
| `cpersona import ROOT --profile NAME` | Reads the memories another tool keeps in a folder and reports what [bringing them in](importing.md#bringing-in-memories-another-tool-keeps-as-files) would carry. With `--write` it writes them to the store as the memories of the agent `--agent` names; `--remote` writes them to the server `CPERSONA_REMOTE_URL` names instead. |
| `python -m cpersona.vector_index build` / `status` | Builds or reports the [contiguous vector index](index-files.md#the-contiguous-vector-index), and for memories the coarse index. |
| `python -m cpersona.block_index build` / `status` | Builds or reports the [block index file](index-files.md#the-block-index-file). |
