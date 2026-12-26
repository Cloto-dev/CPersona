# Installing CPersona and connecting an AI app

Read this when `cpersona doctor` found no CPersona, when another app shall use a
memory that is already there, or when the user wants a CPersona on a server. The
rules in `SKILL.md` hold here: show it, ask, then do it. `RUN` stands for
`uvx --from "cpersona>2.7.0b1" cpersona`, as there.

CPersona is a Python MCP server. Installing it has two parts: the **memory
server** and an **embedding server** (it powers the vector-search layer). Propose
both. Running without an embedding backend is a fallback the user chooses —
CPersona then serves FTS5 + keyword only. Do not leave the embedding server out
on your own.

**Prerequisites:** Python 3.11+ (Git only for from-source installs). No Python on
the machine? Install [uv](https://docs.astral.sh/uv/) first — `uvx` and
`uv tool install` fetch a suitable interpreter on their own, without touching the
system.

## 1. Install CPersona

The one-command path (needs [uv](https://docs.astral.sh/uv/)): the entry in step 3
starts it with `uvx`, and there is nothing else to install. Or
`pip install cpersona`, and the `cpersona` command is on PATH.

From source (development): `git clone https://github.com/Cloto-dev/cpersona.git`,
`cd cpersona`, `python -m venv .venv && source .venv/bin/activate`,
`pip install .`, run with `python -m cpersona`.

**Which release an entry starts.** `uvx cpersona` and a plain `pip install` take
the newest stable release. The service that several apps share came with 2.7, and
the embedding service CPersona runs itself and `cpersona doctor` came with
2.7.0b2. Where the newest stable release is older, either name a later one in the
entry (`cpersona==X` in place of `cpersona`, X being `cpersona.version` in
`doctor`'s answer), which the user has to agree to while it is a pre-release, or use
the stable one with an embedding server the user runs. Use the same release in every
entry of one store. An entry's own `version` in the answer is the one it names; `null`
means that it names none.

## 2. Install the embedding server

**CPersona runs it (from 2.7.0b2).** There is no setting to write and no process to keep
alive. It needs two things:

- the `cembedding` package, which the `embedding` extra brings:
  `uvx --from "cpersona[embedding]" cpersona` in the app's entry (a release goes
  inside the quotes, `"cpersona[embedding]==X"`, X as in part 1), with no
  `EMBEDDING_*` lines;
- the user's agreement to the model: `RUN embedding install --yes` fetches about
  0.6 GB, so ask the user before you run it. `RUN embedding status` says whether
  it is there.

On Windows it also needs the Microsoft Visual C++ libraries, which a fresh Windows
does not have: the `advisory` then names them. Have the user install the
Visual C++ Redistributable (https://aka.ms/vc14/vc_redist.x64.exe), or add
`--with msvc-runtime` before `cpersona` in the entry, which needs no administrator.

Where CPersona was already in use, change every app's entry, restart the apps and
run `RUN service stop KEY` once, with the store's key from `doctor`: a running
CPersona service keeps the environment it was started from. `GET /api/v1/state` and the `advisory` say what is missing.

**The user runs it.** CPersona is embedding-server-agnostic — it talks to any HTTP
endpoint that implements `POST /embed` →
`{ "embeddings": [[float,…],…], "dimensions": int }`. The reference server is
[CEmbedding](https://github.com/Cloto-dev/CEmbedding) (MIT), which runs `bge-m3`
on-device (CPU), MIT-licensed and multilingual — the model CPersona recommends
(the earlier recommendation, `jina-v5-nano`, is licensed for non-commercial use
only):

```bash
# one-time model fetch into ./data/models (run both commands from the same directory)
uvx --from "cembedding[onnx]" cembedding-download-model --model bge-m3
EMBEDDING_PROVIDER=onnx_bge_m3 uvx --from "cembedding[onnx]" cembedding   # serves http://127.0.0.1:8401/embed
```

Or install it onto your PATH with `pip install "cembedding[onnx]"`, then run
`cembedding-download-model --model bge-m3` and
`EMBEDDING_PROVIDER=onnx_bge_m3 cembedding`. From source: `git clone
https://github.com/Cloto-dev/CEmbedding.git`, `cd CEmbedding`,
`pip install ".[onnx]"`, then `cembedding-download-model --model bge-m3`
and `EMBEDDING_PROVIDER=onnx_bge_m3 python -m cembedding` — the download
and the provider are not optional here any more than in the recipe above; a
server started without them serves a different backend than the one just
downloaded.

**Keep its stdin open.** The reference server runs an MCP session on stdio and
serves `/embed` from a background task, so its lifetime is bound to stdin.
Started with stdin closed — `nohup … </dev/null`, a service manager, or your
own background shell — it binds the port and exits within the same second with
status 0, leaving CPersona pointed at a URL nothing answers. Hold the pipe:
`sleep infinity | cembedding` (with the same `EMBEDDING_PROVIDER` as above).
In an interactive terminal the terminal already does this. `uvx` runs the
package out of uv's cache; for a server that has to come back after a reboot,
`uv tool install "cembedding[onnx]"` gives a persistent install with
`cembedding` on PATH.

> CEmbedding is the reference and recommended backend; any other server
> satisfying the contract above is equally supported and equally recommended.
>
> Without an embedding server, set `EMBEDDING_MODE=none`. That configuration is
> supported as a fallback but is not recommended for normal operation: vector
> search (the strongest retrieval layer) is disabled and recall falls back to
> FTS5 + keyword. CPersona v2.4.33+ will *tell* you when it is running degraded
> ([repair.md](repair.md#when-recall-is-degraded)) instead of silently serving
> reduced recall. To turn it on later, the mode has to go again, in every entry
> of the store.

## 3. Register CPersona with the AI app

Pick an absolute `CPERSONA_DB_PATH` (e.g. `/home/you/.claude/cpersona.db`, with
your own home directory). Write it out in full: `~` and `$HOME` are not
expanded, because the client starts the server without a shell, and the
server would create a literal `~` directory under whatever directory the
client was started in. **Where a store is already in use, its path is the one to
write** (`path` in `stores` of `doctor`'s answer, its `~` written out): another path
starts a second, empty memory. Where a new one is made, keep it out of folders a
cloud service syncs.

**Claude Code**, where CPersona runs the embedding server:

```bash
claude mcp add-json cpersona '{"type":"stdio","command":"uvx","args":["--from","cpersona[embedding]","cpersona"],"env":{"CPERSONA_DB_PATH":"/absolute/path/cpersona.db"}}' -s user
```

and with an embedding server the user runs:

```bash
claude mcp add-json cpersona '{"type":"stdio","command":"uvx","args":["cpersona"],"env":{"CPERSONA_DB_PATH":"/absolute/path/cpersona.db","EMBEDDING_MODE":"http","EMBEDDING_HTTP_URL":"http://127.0.0.1:8401/embed"}}' -s user
```

**Codex:**

```bash
codex mcp add cpersona --env CPERSONA_DB_PATH=/absolute/path/cpersona.db -- uvx --from "cpersona[embedding]" cpersona
```

(with `--env EMBEDDING_MODE=http --env EMBEDDING_HTTP_URL=…` and with plain
`uvx cpersona` for a server the user runs). Where CPersona runs the server and the newest
stable release is older than 2.7.0b2, write `cpersona[embedding]==X` in both, as in part 1.

**Every other client** (Claude Desktop, Cursor, VS Code, any MCP host) — the
per-client entries live in one place,
[Getting Started §3](https://cloto-dev.github.io/CPersona/getting-started/#3-register-cpersona-with-your-mcp-client),
and this skill does not repeat them. The shape is always the same triple:
command `uvx`, the arguments and the `env` above; only the file and the key names
differ. To write one, see [Changing an entry](#changing-an-entry).

> **The user chose to run without an embedding server?** Set
> `EMBEDDING_MODE=none` and drop the URL — recall runs on FTS5 +
> keyword and reports when degraded.
> **From source:** use `"command": "python", "args": ["-m", "cpersona"]` with the
> venv's python. **ClotoCore users:** install from the in-app marketplace
> ([ClotoHub](https://hub.cloto.dev)) instead.

**Choose the `agent_id` now** — one stable id for this user (e.g. `"default"`, or
`"claude-code"` for a client that is to keep its memories apart), reused on every
call from here on. Recall is scoped to an exact `agent_id`: a later session that
guesses a different one gets an empty result, not an error. With the cpersona
plugin installed, its session-start note already names one: the plugin's
`agent_id` option, else `CPERSONA_AGENT_ID`, else `default`. Keep that one, or, if
the user wants another, set it there as well (`/config` in Claude Code,
`CPERSONA_AGENT_ID` for Codex) so the notes and the
[policy block](policy-block.md) name the same id.

After restarting the client, confirm the `cpersona` server is connected, then
`store` a fact under that `agent_id` and `recall` it **from a new session** —
a recall inside the session that stored it proves nothing about persistence.
Then go through "Check" in `SKILL.md`.

## One memory for several apps

Apps on one computer share a memory when three things are the same in all of
them:

1. **The store**: the same absolute path in `CPERSONA_DB_PATH`.
2. **The settings**: the same `CPERSONA_*` and `EMBEDDING_*` settings, in value
   too. One CPersona service answers every app of a store, and it refuses an app
   whose settings are not its own. Add an app by giving it exactly the settings
   the others have, and change a setting in all of them or in none.
   `CPERSONA_AGENT_ID`, `CPERSONA_AUTH_TOKEN` and the few others that describe
   one connection may differ
   ([the list](https://cloto-dev.github.io/CPersona/2.7/local-service/#clients-of-one-store-share-its-settings)).
3. **The `agent_id`**: a record is returned only to the id it was stored under.
   Leave it unset in every app, or set the same one in each.

`doctor` shows the names of an entry's settings and not their values. When a value
you need is not known from this conversation, ask the user for it, unless it is a
token or a key: then the user enters it.

The user wants the apps apart on purpose? One store with a different `agent_id`
for each does that, and a later change of mind costs one merge. Two stores do it
too, but nothing then searches both.

## A remote CPersona

Use one when the memory shall be shared between computers. The server side (the
HTTP transport, TLS in front of it, tokens, sign-in) is in
[Using CPersona over HTTP](https://cloto-dev.github.io/CPersona/2.7/http/), and so
are the entries for each kind of client
([Connect clients](https://cloto-dev.github.io/CPersona/2.7/http/#connect-clients)).
What to keep in mind while connecting to one:

- **Address**: the server's `https://` address. The relay sends nothing to a plain
  `http://` one.
- **Token**: the user puts it in place, not you, and not in the conversation.
  Codex reads it from an environment variable you only name
  (`codex mcp add cpersona --url … --bearer-token-env-var NAME`). For Claude Code,
  give the user the command from the guide, which reads the token from a file they
  made, to run in their own terminal. An account connector signs in by itself.
- **It is another memory** than a store on this computer. If one is in use here,
  say so and let the user choose: use one of them everywhere, and move the other's
  memories into it first
  ([moving-memories.md](moving-memories.md#from-another-cpersona-store)), or keep
  both knowingly. Do not add a remote entry beside a local one in the same app
  without that: the agent then sees each tool twice and saves to either.
- **`doctor` cannot see behind it.** Whether it answers, and whether its search by
  meaning works, is told by a second `recall` in the app that is connected to it (an
  `advisory` says what is wrong), and its version by `check_update` there (`running`).
  It is updated and repaired where it runs.

## Changing an entry

**Prefer the app's own command**, and know what it does with an entry that is
there already:

- `claude mcp add-json` refuses a name that exists. `claude mcp remove cpersona -s
  user` takes the old entry away with everything in it, so do that only when you
  can write the whole new one. `-s` is the entry's `scope`: `local` and `project`
  are run in its `folder`.
- `codex mcp add` replaces the whole entry without asking. A setting you do not
  repeat, a token included, is gone.

So use them for a new entry. For an old one use the script below, unless the user
tells you everything that is in it: `doctor` names the `CPERSONA_*` and `EMBEDDING_*`
settings of an entry, and not whatever else it holds. The two commands keep no copy
of the settings file, so make one first (the entry's `settings_file` in `doctor`'s
answer names it; write its `~` out, as the quotes keep it from being expanded):

```bash
(umask 077; cp "FILE" "FILE.before-cpersona-$(date +%Y%m%d-%H%M%S)")
```

**Change the entry the problem names.** One app can have several called `cpersona`,
in different places: `scope` is `user`, or for one folder `local` or `project`.
Take all of the following from the entry whose `id` stands in the problem's
`entries`, and not from the app:

- `FILE` is the entry's own `settings_file`;
- `FOLDER` is its `folder` when `scope` is `local`, and `None` otherwise: Claude Code
  keeps such an entry in its user file, under that folder;
- a `project` entry is in the project's folder, in a file other people may get with
  the project. Say so when you propose the change.

**For one setting of an entry, or an app without a command** (Claude Desktop,
Cursor, VS Code), run this after the user agreed to the change. It keeps a copy
only the user can read, changes the one entry, leaves the rest of the file as it
was, and prints names only. An app that is open can write its file at the same
moment, so close it first; when it is the one you run in, give the user the script
to run once it is closed. Fill in the first eight lines:

```python
FILE = "/absolute/path/of/the/settings/file.json"
SERVERS = "mcpServers"  # "servers" in VS Code
FOLDER = None  # the entry's folder when its scope is "local"
NAME = "cpersona"  # the entry's name, as doctor shows it
SET = {"CPERSONA_DB_PATH": "/absolute/path/cpersona.db"}  # settings to add or change
REMOVE = []  # settings to take out, such as "EMBEDDING_MODE"
START = None  # {"command": "uvx", "args": [...]} for a new entry or another way to start it
UNDO = None  # the copy an earlier run named: only puts the entry back as it is there

import json, os, time

if SET.get("CPERSONA_DB_PATH", "").startswith("~"):
    raise SystemExit("Write the store's whole path, without ~: nothing was changed.")
path = os.path.realpath(os.path.expanduser(FILE))
raw = open(path, "rb").read() if os.path.exists(path) else b""


def read(content):
    """The settings, and the servers in them that NAME is one of."""
    try:
        data = json.loads(content.decode("utf-8-sig").strip() or "{}")
    except ValueError:
        raise SystemExit("Not plain JSON: nothing was changed. Ask the user to edit it in the app.") from None
    place = data
    if FOLDER is not None:
        wanted = os.path.normpath(os.path.expanduser(FOLDER))
        projects = data.get("projects", {})
        place = next((projects[p] for p in projects if os.path.normpath(p) == wanted), None)
        if place is None:
            raise SystemExit("No settings for that folder: nothing was changed.")
    return data, place.setdefault(SERVERS, {})


data, servers = read(raw)
if NAME not in servers and START is None and UNDO is None:
    raise SystemExit("No such entry: nothing was changed.")
before = read(open(os.path.expanduser(UNDO), "rb").read())[1].get(NAME) if UNDO else None


def private(name, content):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    return name


stamp = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns() % 10**9:09}"
copy = private(f"{path}.before-cpersona-{stamp}", raw)
if UNDO:
    servers.pop(NAME, None)
    if before is not None:
        servers[NAME] = before
else:
    entry = servers.setdefault(NAME, {})
    entry.update(START or {})
    env = entry.setdefault("env", {})
    env.update(SET)
    for name in REMOVE:
        env.pop(name, None)
new = private(f"{path}.new-{stamp}", (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode())
if os.path.exists(path):
    os.chmod(new, os.stat(path).st_mode & 0o777)
os.replace(new, path)
if UNDO:
    print("Put back", NAME, "- as in the copy" if before is not None else "- taken out: the copy has none", "- copy:", copy)
else:
    print("Changed", NAME, "- set:", sorted(SET), "removed:", sorted(REMOVE), "- copy:", copy)
```

Pass it to `python3 -` on standard input, or write it to a file in a temporary
folder of your own. `START` takes the place of the whole command and all its
arguments. `doctor` does not show the arguments, so ask the user first whether the
entry has any beside those you know, such as `--index-url`. It does not read TOML: for Codex, name the line in
`[mcp_servers.cpersona.env]` of `config.toml` and let the user change it. An app
whose settings are not plain JSON (comments in VS Code's file) is changed by the
user as well: give them the lines to paste.

**To undo a change**, run the same script with the same `FILE`, `SERVERS`, `FOLDER`
and `NAME`, and with `UNDO` set to the copy it named. It takes that one entry from the
copy, with the values you have not seen, and prints none of them; an entry that was
not there before is taken out. Do not open the copy, and do not type the old values:
it holds the tokens of every server. The copy made before an app's own command works
the same way, when the file is JSON. For Codex, the user puts the section
`[mcp_servers.cpersona]` back from the copy. Putting the whole copy back would also take
away what the app has written to its file since.
