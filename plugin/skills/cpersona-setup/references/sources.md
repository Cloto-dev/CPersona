# Where memories live, and how to split them

Load this when Step 2 of [moving-memories.md](moving-memories.md) needs the
location or layout of a source.
Each entry says where to look, what one record is, and what to map. Tools
change their layouts; if what you find on disk differs from an entry here,
trust the disk, tell the user, and plan from what is actually there.

Look only inside the scope the user chose in Step 1.

## Files an agent can reopen (index by default)

| Source | Where | One record is | Notes |
| --- | --- | --- | --- |
| Claude Code auto-memory | `~/.claude/projects/<project>/memory/`: a `MEMORY.md` index (one line per memory) and one file per memory | one memory file | Id `memory-index:<slug>`, content starts with `[<slug>] ` (see Step 4 of moving-memories.md). The `MEMORY.md` line is the memory's summary; it is not a separate record. Frontmatter may carry `name`, `description` and a type. |
| `CLAUDE.md` / `AGENTS.md` / `GEMINI.md` | the project root (and subfolders); user-level copies at `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/GEMINI.md` | one heading section | These are instructions the client loads every session. Indexing them makes them searchable; it does not replace them, so leave the files in place. |
| Cline memory bank | `memory-bank/` in the project: `projectbrief.md`, `productContext.md`, `activeContext.md`, `systemPatterns.md`, `techContext.md`, `progress.md`, plus any extra files | one heading section | `activeContext.md` and `progress.md` change often; go through the steps again to pick up additions. |
| MUSE | the project: `memory/YYYY-MM-DD.md` (daily, short-term), `MEMORIES.md` (long-term, distilled), `USER.md` (preferences) | a daily file's heading section; one `MEMORIES.md` section | Take the date of a daily file from its name into `timestamp`. |
| tigerless agent-memory | a Markdown tree with a `MEMORY.md` index and a rebuildable `.index/` cache | one memory file | Skip `.index/`; it is derived from the files. |
| obsidian-mind | the vault the user names: durable topics in `brain/` (`Memories.md` indexes them), current work in `work/` | one note | Frontmatter carries `description` and, by note type, `date`, `project`, `tags`; notes link with `[[wikilinks]]`. |
| claude-obsidian | the vault the user names: `inbox/`, `wiki/` | one note | A knowledge wiki; ask the user whether all of it is memory or only part. |
| Basic Memory | the project folder of Markdown notes | one note | Frontmatter `title`, `type`, `permalink`, `tags`; use `permalink` as the id. Relations are written as `[[wikilinks]]`, including inline forms such as `- relates_to [[Target]]`. It also keeps a SQLite index; read the Markdown, not the index. |
| Any other Markdown notes | the folder the user names | one note, or one heading section for long notes | Ask what in the folder is memory before planning. |

## Memory servers (import)

Use each server's own export; do not read its database directly unless the user
asks you to.

| Source | Export | What comes out |
| --- | --- | --- |
| MCP reference memory server | its JSONL data file (`memory.jsonl` by default, or the path in `MEMORY_FILE_PATH`), or its `read_graph` tool | entities `{name, entityType, observations[]}` and relations `{from, to, relationType}`; no ids and no timestamps. One record per observation, id `<source>:<entity>:<hash>`; relations map to `associations`. |
| mem0 | `get_all` over each user / agent (the open-source library returns 20 by default — raise `top_k`) | memory text, `id`, `created_at`, `updated_at`, owner ids |
| agentmemory | its own MCP tools or REST API (it keeps memories in its own server, not in Markdown files). Its optional Claude bridge also writes project memories to Claude Code's `MEMORY.md`; if that is all the user used, index those files instead | depends on the route; read what it returns before planning |
| Zep | the graph list calls (edges, nodes, episodes), paged | each edge's `fact`, `uuid`, `created_at`, `valid_at` / `invalid_at` |
| mcp-memory-service | its `export_memories.py` script (JSON) | `content`, `content_hash`, `tags`, `created_at`, `updated_at`, `memory_type`, `metadata` |
| MemOS | the graph store's `export_graph` | nodes `{id, memory, metadata}` and edges `{source, target, type}` |
| Letta | the current Letta Code keeps memory as Markdown files with frontmatter in a git repository — treat those as files; older servers exported `.af` agent files, which do not include archival memory | memory blocks and messages |

A fact with an end of validity (`invalid_at`) is still a memory: import it, and
keep the validity in `metadata`, rather than dropping it.
