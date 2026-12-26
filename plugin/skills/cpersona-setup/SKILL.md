---
name: cpersona-setup
description: >-
  Connects CPersona to the user's AI apps, repairs the connection, and moves
  existing memories in. Use this skill when the user asks to set up, install,
  connect or reconnect CPersona or a memory server, wants an agent to remember
  across sessions and has none, or asks how CPersona is connected; when their
  agents or apps do not share memories; when CPersona's tools are missing or
  refused, memory or memory search stopped working, or a recall carries an
  advisory; when they use, or want to use, a CPersona on a remote server or
  another computer; and when they want to move, import, migrate or index
  memories from ChatGPT, Gemini or Claude (claude.ai) memory, Claude Code
  auto-memory (MEMORY.md), CLAUDE.md, AGENTS.md, GEMINI.md, Cline's memory-bank,
  MUSE, agentmemory, an Obsidian vault (obsidian-mind, claude-obsidian), Basic
  Memory, mem0, Zep or a similar tool. It looks first, asks, and changes settings
  only after the user agrees. For day-to-day store and recall, use
  cpersona-memory instead.
---

# CPersona setup — connect, move in, repair

[CPersona](https://github.com/Cloto-dev/cpersona) is an MCP server that gives an
agent memory across sessions, in one SQLite file on the user's computer. This
skill starts it, reconnects it, brings memories in from another system and
repairs it. Every one of these goes the same way:

**look → ask → propose → do, after the user agrees → check**

The steps for one job are in a reference, listed where they are needed. Read a
reference when you get to it, not before.

## Ground rules

1. **Look with `cpersona doctor`, not in the settings files.** An AI app's
   settings file holds the tokens of all its servers, and opening it brings them
   into the conversation. Never open or print one whole. The same goes for
   `claude mcp list`, `claude mcp get`, `codex mcp list` and `codex mcp get`:
   they show each server's arguments and address as written, tokens in them
   included.
2. **A change is a proposal until the user agrees.** Installing, downloading,
   editing an entry, starting or stopping a process: show it, ask, wait.
3. **Never move, merge, rename or delete a memory store on your own.** A store
   is a database file. One that was made by mistake can hold memories by now.
4. **One memory, unless the user wants several.** Before a change that would make
   the apps save to two stores, say so in plain words: what is saved through one
   app will not be found through the other.
5. **An entry made by the desktop app CPersona+ belongs to that app** (`doctor`
   shows it as `"started_by": "cpersona_plus"`). Do not change, copy over or
   remove it; tell the user to change it in CPersona+.
6. **Tokens stay with the user.** Do not ask for one in the conversation and do
   not write one into a command. The user enters it.

## 1. Look

Someone who only wants to move memories, in a session where CPersona's tools
answer (a `reconstruct` came back), has a confirmed connection: go straight to
[moving-memories.md](references/moving-memories.md).

Everyone else, run this first. It only reads, and prints no token and no address;
of an entry's settings it prints the names, and where the store is:

```bash
uvx --from "cpersona>2.7.0b1" cpersona doctor --json
```

- **Exit code 0 or 1: it looked, and the whole answer is on standard output.** 1
  means it found a problem; it is not a failed command. 2 means it did not look.
- **Always name the version.** `uvx cpersona` alone starts the newest stable
  release, and a release up to 2.7.0b1 has no `doctor`: it ignores the word,
  starts a memory server, and leaves a new, empty store in the current folder.
- Below, `RUN` stands for `uvx --from "cpersona>2.7.0b1" cpersona`. A command that
  `doctor` itself names, such as `uvx cpersona@X service stop KEY`, starts the
  release that answered: run it as it stands.
- Run it in a project's folder to have that project's own settings read as well.

Then read, in this order:

- `problems`: each has a code, what it means (`says`) and the step to take
  (`next`), the serious ones first;
- `apps` and their `entries`: how each AI app reaches CPersona. `scope` says where
  one holds: `user` everywhere, `local` and `project` in its `folder` only, so one app
  can have two of the same name. `connection` is
  `local`, `relay` (to a remote one) or `remote`; a relay with a `remote_id` leads to a
  server registered in the desktop app CPersona+. `"on": false` is an entry that is
  turned off. One with `"sure": false`, whose `connection` is `unknown`, may not be
  CPersona at all: ask the user what it is, and leave it alone. An app with other
  apps in `also_starts` starts their servers too, so it needs no entry of its own
  where one of them has CPersona;
- `stores`: the memories on this computer, whether each file is there, and which
  entries use it (`used_by`, empty when no entry found here does);
- `cannot_see`: what `doctor` could not look at. Account connectors and other
  computers are always in it, so "nothing found" is not "not in use".

**`doctor` writes the home folder as `~`.** Write it out wherever you use one of its
paths: CPersona does not expand `~` in an entry, nor does a shell inside quotes.

Tell the user what you found in a few plain sentences: which apps are connected,
where the memories are kept, and what is wrong.

### When `doctor` cannot run

**You cannot run commands** (a chat app without a shell): give the user the command to
run in their own terminal and ask for its answer. It holds no token and no address, so
it can be pasted here. Every other command goes the same way.

uv answers that no such version is available, or uv is not there. Without uv,
`python -m pip show cpersona` prints the installed version: from 2.7.0b2 on,
`cpersona doctor --json` works; otherwise do not try it. Then find out like this:

- **Ask the user**: which AI apps they use, in which of them CPersona worked
  before, and whether they use one on another computer or as a connector of an
  account.
- **List the names of the servers, and nothing else:**

  ```bash
  claude mcp list 2>/dev/null | sed -n 's/^\([A-Za-z0-9 _-]*\): .*/\1/p'
  codex mcp list 2>/dev/null | sed -n 's/^\([A-Za-z0-9_-]*\) .*/\1/p' | grep -vx Name
  jq -r '(.mcpServers // .servers // {}) | keys[] | select(test("^[A-Za-z0-9 _-]+$"))' FILE
  ```

  The first starts the servers to check them. The last is for an app without a
  command, with its settings file in place of `FILE`. A server called `cpersona`
  is most likely this one; ask about any name you cannot place.
- **Look at your own tools**: when `store` and `reconstruct` of CPersona are in
  this session's list, the app you run in is connected.

Do not fill the gap by opening a settings file. Say what stays unknown.

When uv has no such version, none of the commands with `RUN` works either:

- CPersona's own embedding service is not in the releases there are. Propose an
  embedding server the user runs ([install.md, "Install the embedding
  server"](references/install.md#2-install-the-embedding-server)).
- `service stop` belongs to 2.7. With an earlier release each app has a server of its
  own, and restarting the app is enough. With one from 2.7.0a1 to 2.7.0b1, run
  `uvx cpersona@X service list`, X being the version the entries name, and then
  `uvx cpersona@X service stop KEY` with the key of the store from that list.
- Finish with [Check, without `doctor`](#check-without-doctor).

## 2. Choose the way

| What the user wants, or what the look showed | Go to |
| --- | --- |
| Only to know how it is connected | Tell them, and stop here |
| An entry that may be CPersona (`entry_not_understood`) | Ask the user what it is before you connect anything |
| Nothing is connected yet (`no_entry`, `no_app_found`) | [install.md](references/install.md) |
| Another app shall use the same memory | [install.md, "One memory for several apps"](references/install.md#one-memory-for-several-apps) |
| A CPersona on a server or another computer | [install.md, "A remote CPersona"](references/install.md#a-remote-cpersona) |
| `doctor` lists a problem, tools are missing or refused, or the agents do not share memories | [repair.md](references/repair.md) |
| A recall carries an `advisory`, or a `store` comes back `embedded: false` | [repair.md, "When recall is degraded"](references/repair.md#when-recall-is-degraded) |
| Recall finds less than it used to, and neither of the two is there | [repair.md, "Recall got worse, and nothing is reported"](references/repair.md#recall-got-worse-and-nothing-is-reported) |
| Memories from another system | Connect first if needed, then [moving-memories.md](references/moving-memories.md) |
| The agent does not use its memory unasked | [policy-block.md](references/policy-block.md) |

## 3. Ask

Ask only what decides something and what neither the look nor the user has
answered, in one message:

- **Which AI apps** shall use CPersona?
- **One memory for all of them, or separate ones?** Propose one. If `stores`
  lists a memory already, ask whether that is the one, and do not start a new
  one unasked.
- **Is there a CPersona elsewhere** — a server, another computer, a connector in
  an account? Ask it whenever nothing was found here, and when an app has servers
  under other names (`other_remote_servers`).
- **Search by meaning?** It needs a one-time download of about 0.6 GB. Without
  it, a memory is found only by the words it has in common with the question.
  Recommend it; the user decides.

## 4. Propose

Show, before anything runs:

- each entry that changes: the app, the file or the app's own command, and the
  settings before and after, by name (a value only when you know it and it is no
  secret);
- each command, each download and its size;
- **what stays as it is**: the app's other servers, every memory store, entries
  made by CPersona+;
- which apps have to be restarted;
- when the change leaves the apps on more than one memory, that it does, and
  what follows from it (rule 4).

## 5. Do it, once the user agrees

1. **Keep a copy of each settings file** before its first change, readable by the
   user only: it holds the same tokens as the original. Tell the user where it
   is, and that they can delete it when all is well.
2. **Change CPersona's entry only.** Prefer the app's own command. Where there is
   none, or an entry that is already there gets one setting changed, use
   [install.md, "Changing an entry"](references/install.md#changing-an-entry): it
   makes the copy, changes the one entry and prints no value.
3. **Give every entry of one store the same settings.** One CPersona service
   answers all of them, and it refuses an app whose settings differ.
4. **Restart** the apps whose entries changed. When a store that was in use got
   other settings, run `RUN service stop KEY` once, with the store's `key` from
   `doctor`: the running service keeps the settings it was started with.

If a step fails, undo that entry before you try another way: the script puts it back
from the copy without showing it to you (`UNDO`, at the end of
[install.md, "Changing an entry"](references/install.md#changing-an-entry)). Do not
open the copy, and do not put the whole of it back: the app has written to its file
since.

## 6. Check

Setup or repair is finished when all of these hold. Report each one, not a
general "it works":

- `doctor`, run again, shows each app as intended, each local entry with a store
  you can name by its whole path, and no problem except what the user chose.
- A `store` in each changed app came back with `embedded: true` (while CPersona's
  own embedding service is still starting, the first can say `false`: store
  another a minute later), or the user chose to go without search by meaning after
  you said what that costs. Having told them is not enough.
- A **new** session recalled what an earlier one stored; for several apps, one
  app recalled what another stored. A recall in the session that stored it
  proves nothing about persistence.
- `check_health` reports no critical issue.
- The [policy block](references/policy-block.md) is in the always-loaded file
  with the chosen `agent_id`, or the user declined it and knows that the next
  session then has no way to learn which `agent_id` to use.

### Check, without `doctor`

Where `doctor` could not run, these two take the place of the first point, and the
others hold as they are:

- each app lists `cpersona` as connected, or the user reads that in the app's own
  window, and a new session in it has the tools `store` and `reconstruct`;
- you can name the store of each entry by its whole path, without `~`: the one you
  wrote, or the one the user read out of the entry. For an entry nobody can name it
  for, say so, and that the setup is finished except for this.

After a first setup, ask whether the user keeps memories in another system (a
chat assistant's memory, a `MEMORY.md`, an Obsidian vault, another memory
server). If they do, go on with
[moving-memories.md](references/moving-memories.md).

## References

| File | Read it for |
| --- | --- |
| [install.md](references/install.md) | Installing, the embedding server, each app's entry, one memory for several apps, a remote CPersona, changing an entry safely |
| [repair.md](references/repair.md) | What `doctor` found, agents that do not share memories, refused or missing tools, degraded recall |
| [embedding-backend-repair.md](references/embedding-backend-repair.md) | The full walkthrough when search by meaning is off or stopped |
| [policy-block.md](references/policy-block.md) | The block that makes every session use the memory |
| [always-loaded-index.md](references/always-loaded-index.md) | Pairing a `MEMORY.md` that loads every session with the store |
| [moving-memories.md](references/moving-memories.md) | Bringing memories in from another system |
| [sources.md](references/sources.md) | Where each tool keeps its memories, and how to split them |
| [cloud-memories.md](references/cloud-memories.md) | ChatGPT, Gemini and Claude memory, which come over as pasted text |
