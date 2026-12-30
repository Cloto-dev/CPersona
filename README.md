<!-- mcp-name: io.github.Cloto-dev/cpersona -->

<div align="center">

# CPersona

**Long-term memory for AI agents, in one SQLite file you own.**

CPersona is an [MCP](https://modelcontextprotocol.io/) server that lets Claude Code, Codex, Claude Desktop, Cursor, VS Code
or any other MCP client remember what you decided, why, and what happened last time — across sessions.

[![PyPI](https://img.shields.io/pypi/v/cpersona)](https://pypi.org/project/cpersona/) [![CI](https://github.com/Cloto-dev/cpersona/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/Cloto-dev/cpersona/actions/workflows/ci.yml) [![Python](https://img.shields.io/badge/python-3.11+-blue.svg)](https://github.com/Cloto-dev/cpersona/blob/master/pyproject.toml) [![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/Cloto-dev/cpersona/blob/master/LICENSE)

[日本語](https://cloto-dev.github.io/CPersona/ja/) · [Website](https://cpersona.cloto.dev/) · [Documentation](https://cloto-dev.github.io/CPersona/) · [Getting Started](https://cloto-dev.github.io/CPersona/getting-started/) · [Tools](https://cloto-dev.github.io/CPersona/tools/) · [Discussions](https://github.com/Cloto-dev/cpersona/discussions)

<img src="https://raw.githubusercontent.com/Cloto-dev/cpersona/51261bf/docs/assets/dashboard/network.png" alt="The CPersona dashboard's memory network: each point is a memory, lines join the most similar ones, grouped by agent" width="860">

<sub>The built-in dashboard, showing a sample store of 72 fictional memories.</sub>

</div>

## Why CPersona

Every new session with a coding agent starts from zero. CPersona gives the agent a memory it
can write to as it works and read from before it acts.

- **Stored on your machine.** Everything lives in a single SQLite file. No account, no cloud,
  no external database; `sqlite3 .backup` copies it.
- **No language model inside.** CPersona never calls a generative model to store or recall.
  Your agent writes the summary; CPersona keeps it and finds it again.
- **Answers you can trace.** `reconstruct`, the recommended way to answer from memory, quotes the
  stored records behind each item, so you can see where an answer came from.
- **Search that catches what vectors miss.** Vector search runs beside full-text and keyword
  search, so exact names, identifiers and error strings are found too, in Japanese and other
  scripts without spaces as well.
- **See what it remembers.** `cpersona dashboard` opens a read-only page of the store: what was
  stored last, what is recalled most, every memory in full, and the network above. A desktop app
  will take the page's place.
- **Reports when it degrades.** Without an embedding server it still runs on keyword search, and
  says so on every recall instead of quietly returning less.

## Quick start

**With Claude Code or Codex**, install the agent plugin, and the agent completes the setup:

```text
/plugin install cpersona --marketplace Cloto-dev/cpersona
```

Then say *"Set up CPersona."* The plugin carries the setup skill and the hooks that remind the
agent to recall before it acts and to store as it goes. (Claude Code 2.1.275 or later. In Codex:
`codex plugin marketplace add Cloto-dev/cpersona`, then `codex plugin add cpersona@cpersona`.)
If you keep memories elsewhere (ChatGPT, Gemini or Claude memory, a `MEMORY.md`, an Obsidian vault), say *"Bring my memories into CPersona."* The same setup skill finds them, shows a
plan, and moves or indexes them without touching the originals. If your agents do not share a memory,
or it stopped working, say so: the skill looks at how CPersona is connected and proposes the repair.

**With Muse**, Meta's personal agent, paste [one message](https://cloto-dev.github.io/CPersona/2.7/muse/)
([日本語](https://cloto-dev.github.io/CPersona/2.7/ja/muse/)): Muse installs CPersona on its own computer and uses it from then on.

**By hand**, in four steps:

```bash
# 1. Run an embedding server (recommended; it powers vector search)
uvx --from "cembedding[onnx]" cembedding-download-model --model bge-m3
EMBEDDING_PROVIDER=onnx_bge_m3 uvx --from "cembedding[onnx]" cembedding

# 2. Register CPersona with your client (Claude Code shown)
claude mcp add-json cpersona '{"type":"stdio","command":"uvx","args":["cpersona"],"env":{"CPERSONA_DB_PATH":"/home/you/.claude/cpersona.db","EMBEDDING_MODE":"http","EMBEDDING_HTTP_URL":"http://127.0.0.1:8401/embed"}}' -s user

# 3. In a new session, ask the agent to store something, then recall it in another new session

# 4. See what it remembers, in the browser
uvx cpersona dashboard
```

Step 1 and the two `EMBEDDING_*` settings are not needed where CPersona runs the embedding server
itself, from 2.7.0b2: `uvx cpersona@2.7.0b2 embedding install` fetches the model once you agree, and the
entry starts `uvx` with `--from "cpersona[embedding]==2.7.0b2" cpersona`. While 2.7 is a pre-release, a
command without a version runs 2.6, which cannot do this ([how](https://cloto-dev.github.io/CPersona/2.7/embedding-server/)).

[Getting Started](https://cloto-dev.github.io/CPersona/getting-started/) covers the other clients,
Windows, containers, and the short policy block that makes every future session use the memory.

To upgrade an existing install, read the *When you upgrade* section of the
[release notes](https://github.com/Cloto-dev/cpersona/releases) and
[SUPPORT.md](https://github.com/Cloto-dev/cpersona/blob/master/SUPPORT.md) first.

## A look inside

| Overview | A memory, opened |
| --- | --- |
| ![The dashboard overview: the memories stored last and recalled most](https://raw.githubusercontent.com/Cloto-dev/cpersona/51261bf/docs/assets/dashboard/overview-light.png) | ![A memory opened in the dashboard, its text first](https://raw.githubusercontent.com/Cloto-dev/cpersona/51261bf/docs/assets/dashboard/memory-dark.png) |

Memories are kept per agent, and `project_id` and `channel` let several agents and projects share
one database without mixing.

## Benchmarks

On [OmniMemEval](https://github.com/MemTensor/OmniMemEval)'s LongMemEval-S pipeline (500 questions,
answered by `gpt-4.1-mini`, judged by `gpt-4o-mini`), in this project's own run. Overall is the
share of questions judged correct; Context Tokens is the average sent to the answer model per question:

| Backend | Deployment | SS-User | SS-Asst | SS-Pref | Temp. Reas | Multi-S | Know. Upd | Overall | Context Tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| CPersona 2.6.11 (pro mode) | local | 97.14 | 94.64 | 96.67 | 86.47 | 85.71 | 88.46 | 89.60 | 4,262.5 |
| CPersona 2.6.11 (lite mode) | local | 95.71 | 83.93 | 90.00 | 80.45 | 74.44 | 82.05 | 82.20 | 993.3 |
| MemOS | cloud | 100.00 | 100.00 | 100.00 | 89.47 | 78.95 | 84.62 | 89.20 | 4,151 |

Pro mode is level with MemOS within sampling error, and on LoCoMo it answers 84.03%. Lite answers
82.20% while handing the answer model under a quarter of pro's tokens. Pro's row is listed in
[OmniMemEval's results](https://github.com/MemTensor/OmniMemEval/blob/f231d8c815a165b8be730cc11976e3c9b08710f2/docs/user_memory/results.md)
beside every other system run on the same pipeline, and the harness carries a CPersona adapter, so
anyone can run it again. Scores that vendors publish from their own pipelines are measured
differently and cannot be compared with this table. These are 2.6.11's numbers; 2.6.13 changed
what pro returns. Setups, the registered rules and every departure from a clean run are in the
[results](https://github.com/Cloto-dev/cpersona/blob/master/benchmarks/measurements/results-omnimemeval-2_6_11.md),
the [run records](https://github.com/Cloto-dev/cpersona-omnimemeval-2.6.11) recompute every number,
and [Checking the claims](https://cloto-dev.github.io/CPersona/claims/) lists what each claim rests
on and what it does not show.

## Documentation

[cloto-dev.github.io/CPersona](https://cloto-dev.github.io/CPersona/) is the full reference, also in Japanese:

| Guide | What it covers |
| --- | --- |
| [Getting Started](https://cloto-dev.github.io/CPersona/getting-started/) | Install, embedding server, client registration, verification |
| [Behavior Contracts](https://cloto-dev.github.io/CPersona/behavior-contracts/) | What you may rely on: recall ordering, dedup, scan window, response shapes |
| [Tools](https://cloto-dev.github.io/CPersona/tools/) | Every tool, grouped by purpose |
| [Architecture](https://cloto-dev.github.io/CPersona/architecture/) | Storage, the retrieval pipeline, isolation axes |
| [Roadmap](https://cloto-dev.github.io/CPersona/roadmap/) | What each release line is for and may break; planned retrieval features and the scale ladder |
| [Operations Runbook](https://cloto-dev.github.io/CPersona/operations/) | Backup, degradation detection, tuning, CJK guidance, corpus sync |
| [Configuration](https://cloto-dev.github.io/CPersona/configuration/) | Every environment variable and its default |
| [Quality Assurance](https://cloto-dev.github.io/CPersona/quality-assurance/) | How a release is gated: audits, the bug ledger, structural and mutation gates |
| [FAQ](https://cloto-dev.github.io/CPersona/faq/) | Short answers to the questions operators actually ask |

## Contributing

Bug fixes, tests and documentation can be sent as a pull request straight away. For changes to the
database schema, the tool contracts or the tool list, open an issue first.
[CONTRIBUTING.md](https://github.com/Cloto-dev/cpersona/blob/master/CONTRIBUTING.md) has the setup —
no embedding server is needed to run the
**~6,300 test functions** — and the three checks CI runs.

Questions and ideas are welcome in [Discussions](https://github.com/Cloto-dev/cpersona/discussions).
A sentence in the docs that confused you is worth reporting too: it is a defect of its own.

## Support

- **Bugs and requests**: [open an issue](https://github.com/Cloto-dev/cpersona/issues/new/choose).
- **Security**: report privately, as [SECURITY.md](https://github.com/Cloto-dev/cpersona/blob/master/SECURITY.md) describes.
- **Which version to run**: [SUPPORT.md](https://github.com/Cloto-dev/cpersona/blob/master/SUPPORT.md).
- **In Japanese**: the docs have a language selector, and a [book on Zenn](https://zenn.dev/cloto/books/claude-memory-mcp-server) covers the design and setup of the 2.4 line.

If you use CPersona regularly, you can
[sponsor the work on GitHub](https://github.com/sponsors/Cloto-dev). It buys no feature and no place
in the issue queue; starring the repository, filing a clear issue or fixing a sentence in the docs helps too.

## License

MIT — see [LICENSE](https://github.com/Cloto-dev/cpersona/blob/master/LICENSE).
