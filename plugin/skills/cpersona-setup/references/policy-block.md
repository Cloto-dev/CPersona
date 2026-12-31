# The policy block — make every session use the memory

A skill only loads when a conversation happens to activate it — but the
memory triggers below must fire in **every** session. The client's always-loaded
instructions file — `CLAUDE.md` here; `AGENTS.md` on Codex and Cursor; the
per-client table is
[Getting Started §5](https://cloto-dev.github.io/CPersona/getting-started/#5-make-the-memory-triggers-fire-in-every-session)
— is loaded deterministically each session, so the final setup step is to
persist a small policy block there. Offer this to the user at the end of setup (and
whenever you notice the triggers are not firing because no policy block exists).

Rules for writing the block (per the
[policy block standard](https://github.com/Cloto-dev/cpersona/blob/master/docs/CLAUDE_MD_POLICY_STANDARD.md)):

- **Ask first.** Show the exact block and get approval before touching the
  user's file. Never write it silently.
- **Default target: the user-level file of the client you are running in**
  (`~/.claude/CLAUDE.md` on Claude Code; memory is cross-project
  infrastructure). Offer the project-level file if the user wants memory rules
  scoped to one project.
- **Replace, don't duplicate.** If a `BEGIN cpersona-policy` marker already
  exists in the file, replace that whole block, both markers included (this is
  also how an older `vN` block gets upgraded — with consent). Never touch content
  outside the markers. A block up to v6 says that the `cpersona-memory` skill
  manages it: this skill took that over, and its rules still hold, so offer the
  upgrade without urgency. Keep the `agent_id` the old block names.
- Substitute `<AGENT_ID>` with the stable id chosen at
  [setup](install.md#3-register-cpersona-with-the-ai-app) before writing.
- One block for each app that uses the memory, each in that app's own file.
- The block's last rule pairs this store with a client memory file that loads
  every session. Offer it only if the client HAS one; the shape, the join
  check that keeps the two in step, and why moving an existing corpus is not
  a setup step are in
  [always-loaded-index.md](always-loaded-index.md).

The block (keep it verbatim apart from the substitution — it is budgeted at
40 lines because that file costs context in every session, and every line
is chosen to change behavior the agent would *not* show by default):

```markdown
<!-- BEGIN cpersona-policy v7 (managed by the cpersona-setup skill; re-run the skill to update) -->
## CPersona memory policy

Use the CPersona MCP tools proactively with `agent_id="<AGENT_ID>"` — never wait to be asked. A tool
your list does not show is an operation of `read_ops`, `write_ops` or `destructive_ops`, same name.

**Session start** → `reconstruct(agent_id, query="<opening-topic keywords>")` before the first
substantive action; with no topic yet, `query=""` returns the latest memories, newest first.
`deep=true` when the first pass comes back thin. Skip only for trivial one-shot questions.

**Answering from memory** → `reconstruct(agent_id, query)`, not `recall`: 10 items by default, each
quoting the rows behind it, at fewer reader tokens per correct answer. Read an item to judge it.

**Decisions, rules, preferences, bug findings** → `store` immediately. Fire on phrases like
"let's go with X", "from now on always Y", "remember that…", "approved", "that's a bug".
Lock must-never-lose rules: `lock: true` on the `store` where it offers one, else `lock_memory`.
After a successful `git commit`, `store` a one-line record: hash, what changed, why.

**Changing an existing rule** → `update_memory`, never delete + store. If the memory is locked:
`unlock_memory` → `update_memory` → `lock_memory`.

**Session end** — fire on closing phrases ("that's all for today", "wrap it up", "good night") →
first `store` + lock any unsaved decisions, then `archive_episode(agent_id, history=<the REAL
turns>, summary=…, keywords=…, resolved=…)`, computing `summary` and `keywords` yourself.

**"Don't save this" / benchmark sessions** → `pause_persistence(ttl_seconds=1800)`;
`resume_persistence()` (or TTL expiry) restores. Reads still answer, minus the writes inside them.

**Degraded mode** — if a `reconstruct` or `recall` response carries an `advisory` field, surface it
to the user and follow its runbook. Never quietly serve a recall that is `degraded: true`.

**Quality** — recall feels off → `set_recall_precision` (strict/balanced/lenient), the one policy
knob; after large corpus changes `calibrate_threshold(agent_id)`; monthly `check_health(agent_id, fix=true)`.

**If this client keeps a memory file that loads every session** (Claude Code's `MEMORY.md`), use it
as the deterministic index over this store: one line per memory — `- <slug> — <the sentence that
changes behaviour>` — with the body stored here under the id `memory-index:<slug>` and content
starting `[<slug>]`, so a line tells you what to `recall`. Its size cap fails **silently** when
exceeded, so consolidate at 80%. Never migrate existing memories into this store without asking.

Details: the `cpersona-memory` skill. Setup, repair, moving memories in: the `cpersona-setup` skill.
<!-- END cpersona-policy -->
```
