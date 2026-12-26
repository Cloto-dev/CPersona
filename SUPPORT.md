# Support Policy

This document defines the release lifecycle and support policy for cpersona.
It is written to be line-agnostic: the same rules apply to every release line
(2.4.x, 2.5.x, ...), so the policy survives line transitions unchanged.

**Looking to report a problem?** See [Reporting an issue](#reporting-an-issue)
at the end of this document.

**Looking for how the server behaves or how to run it?** The canonical
documentation site is <https://cloto-dev.github.io/CPersona/> — behavior
contracts, operations runbook, configuration reference, and FAQ.

This policy is the operative instance of the
[Release Lifecycle Standard](docs/RELEASE_LIFECYCLE_STANDARD.md), which is
piloted in this repository as its reference implementation and quality
baseline before wider Cloto-family adoption.

## Release tiers

Every release line is in exactly one tier at any time. The tier attaches to
the line (e.g. 2.4.x), not to an individual version.

| Tier | Meaning | Fix policy |
| --- | --- | --- |
| **Stable** | Certified by the maintainer after production soak. Recommended for all users; the marketplace serves this line by default. | Critical bug fixes, data-loss fixes, and security fixes only (backported at the maintainer's discretion). |
| **Current** | The newest release line. It has passed the full release gate (test suite, lint, issue-registry verification, comprehensive audits) but has not yet earned the production-soak certification. | All bug fixes land here first — this is where development happens. |
| **Candidate** | A line that is no longer the newest but whose certification has not concluded — its successor's first final release arrived before its decision. No channel serves it; it is reachable by exact version. | Critical, security and data-loss fixes are backported when feasible; other fixes at the maintainer's discretion. |
| **Experimental** | Alpha / beta (and, when needed, rc) pre-releases of the next line. Opt-in only; no guarantees of any kind. | Fixes ship in the next pre-release. |

Naming note: **Current** follows the Node.js release vocabulary — the newest
supported release line, distinct from the production-recommended tier. It is
*not* the BSD `-CURRENT` (an unstable development head); that role is played
by **Experimental** here.

## Lifecycle

```
X.Y.0aN → X.Y.0bN (→ X.Y.0rcN if needed) → X.Y.0     [Experimental]
                                              │  release gate passed
                                              ▼
                                           Current
                                              │  production soak + maintainer certification
                                              ▼
                                           Stable ──── the previously Stable line enters Grace
                                              │  a successor line is certified Stable
                                              ▼
                                     Grace (30 days) → EOL
```

### Pre-releases (Experimental)

- Version strings use PEP 440 canonical form: `2.5.0a1`, `2.5.0b1`, `2.5.0rc1`.
  Git tags match 1:1 (`v2.5.0a1`).
- pip excludes pre-releases unless explicitly requested (`pip install --pre`),
  so the Experimental tier is opt-in by construction.
- The `rc` stage is optional: it is added only when beta soak surfaces enough
  churn to justify one final gate. Skipping it (alpha → beta → final) is the
  default.

### Promotion to Stable

Promotion runs on a bounded clock (standard §2.3, v1.4): the maintainer
declares the line **frozen** on a recorded date; it soaks in the production
deployment for **21 days**, taking freeze-eligible fixes only; on day 21 the
maintainer records a decision. The line is certified unless a critical or
high-severity defect found during the soak is still open, or its fix has not
been released, deployed and observed for 7 days — in which case the decision
is negative and at most one 14-day re-review follows. The freeze date, the
decision date and a link to the certification record are recorded in the
Status table below; the certification date also starts the superseded
line's grace window. A line that is never frozen is never certified.

### Grace window

When a successor line is certified Stable, the superseded line keeps its
Stable fix policy (critical / data-loss / security only) for **30 days from
the certification date**, then reaches EOL.

- The clock anchors on the certification event and is **not** reset by patch
  releases inside the window.
- Fixes for issues accepted within the window may ship after it closes.
- Line transitions preserve the database schema, so rollback and roll-forward
  are free on the data. They do **not** guarantee the MCP tool contract: 2.5.2
  changes the `store` response shape and drops `check_health`'s `healthy`
  boolean (see the release notes for the migration). Contract changes ship
  through the pre-release ladder, never straight to a final release.
- If a future transition ever requires a schema or data migration, the
  maintainer SHOULD extend the grace window before certifying the successor.

### EOL

No further fixes. Security fixes after EOL are at the maintainer's sole
discretion and must not be relied upon.

## Status

| Line | Tier | Frozen | Decision | Notes |
| --- | --- | --- | --- | --- |
| 2.4.x | **Grace** | — | certified (before v1.4 of the standard; no record) | Stable until 2026-12-21, when 2.6.x was certified. In its grace window until its end of life on 2027-01-20, with the Stable fix policy (critical, data-loss and security fixes only). |
| 2.5.x | **Grace** | never | not certified (never frozen) | Latest release: 2.5.12. Its successor's first final release, 2.6.0, arrived before a certification decision, so it became a Candidate, and it was never frozen. It entered the grace window with 2.4.x when 2.6.x was certified on 2026-12-21 and reaches end of life on 2027-01-20. Until then it stays reachable by exact version (`pip install 'cpersona==2.5.12'`), and critical, security and data-loss fixes are backported when technically feasible. |
| 2.6.x | **Stable** | 2026-11-30 | certified 2026-12-21 ([record](docs/CERTIFICATION_2_6.md)) | First final release: 2.6.0 (2026-09-30). 2.6.1 followed the same day with fixes from a production report: the contiguous index can be rebuilt on Windows while a server holds it, the meaning of a recall score is documented, an example Claude Code hook prompts recall, and `get_session_findings` names the SuperAuditor version it conforms to. 2.6.2 (2026-10-01) adds the binary coarse search, off by default: a one-bit index of every record, two held places for records past the scan window, and a time cue that reaches the rest of its period; it also raises the PyJWT floor to 2.14.0. 2.6.3 (2026-10-02) labels every stored vector with the model that produced it and reports the vectors a different model wrote; its first start migrates the schema to version 18 by adding one column. In 2.6.4 (2026-10-03) `reconstruct` quotes the part of a record that matched, sized by the item's place, and leaves to the trace the fields a reader does not act on; `check_health` reports the coarse index while a setting reads it and builds it under `fix`; and a time cue searches the part of its period past the scan window through the coarse index by default when one exists, with a recall telling the agent once per session when the memory has outgrown the window with no index. In 2.6.5 (2026-10-05) an opt-in setting has `reconstruct` cut one sequence of passages ordered across records, with or without a length floor of the short records in front (`CPERSONA_RECONSTRUCT_SEQUENCE=evidence` or `whole`), and `reconstruct` takes `lite=true`, a smaller answer at 2,800 characters; calibration and the boot-time block sweep read on a connection of their own, so searches no longer wait behind them; and Claude Code loads `reconstruct`, `store` and `archive_episode` with the session, every tool description fits within the 2,048 characters Claude Code shows, and the server instructions open with when to use CPersona's tools. In 2.6.6 (2026-10-07) recall no longer reads the whole block table (the block arm's examined read stops at its cap instead of sorting every block, and the re-rank vectors are read by key on SQLite 3.40 too), the keyword arms run beside the vector arm, and under `rrf` and the cascade the keyword arm is ranked without the query's common phrases where that cannot change its rows; `store` takes its fields at the top level, where `agent_id` may be left out on a connection that can write to exactly one agent and `lock: true` locks the stored row. In 2.6.7 (2026-10-08) the keyword arm counts a common phrase's rows with the phrase itself instead of through `fts5vocab`, and the block arm reads the rows it examines from a file beside the database instead of SQLite (`CPERSONA_BLOCK_INDEX`, on by default), with the same rows in the same order; over 100,000 memories, recall was measured faster with the file on. Its first start migrates the schema to version 19, which adds the log the file is read through, and builds the file on the queue. In 2.6.8 (2026-10-11) `reconstruct` takes `mode: "lite"` or `mode: "pro"`, each capping the `cl100k_base` tokens of the whole response (3,000 and 5,000), `lite: true` means `mode: "lite"`, and `tiktoken` is a required dependency with the vocabulary shipped in the package; a call that names no mode is unchanged. Against rules registered before the test, Lite answered as many LongMemEval-S test questions as `lite: true` of 2.6.7, Pro answered more than Lite, and no response exceeded its cap. In 2.6.9 (2026-10-11) `reconstruct` under `mode: "lite"` or `mode: "pro"` holds one keyword seat beside its window, for a row only the keyword arms found that the answer does not hold, within the mode's cap; a call that names no mode, and `recall`, are unchanged. Against rules registered before the test, Pro held every evidence record of more of a private pack's questions within its cap than in 2.6.8, and both modes answered as many LongMemEval-S test questions as in 2.6.8. In 2.6.10 (2026-10-12) the order the `evidence` and `whole` sequences cut is the same on every Python version (a tie of the fused score is no longer broken by how Python 3.11 rounds a sum), and `reconstruct` under `mode: "pro"` holds two block places beyond the block arm's reservation of two, after every other held place. The extra keyword places, the depth places and lite's 3,600-character budget of the 2.6.10a3 and 2.6.10a4 pre-releases are not in it: a check registered before it ran found Pro answering fewer LongMemEval-S test questions with them. In 2.6.11 (2026-10-19) 294 entries of the issue registry are settled (defects, places no test would have caught breaking, and documentation errors), most of them registered by an audit of 2.6.10: among them a shared export directory that let a client holding one agent import another agent's export, a per-user `source_id` filter that admitted ids extending the one named, endpoint credentials in error text and logs, and nine places where a documented contract and the code disagreed. The vector index files are read through a log of the rows changed since their build, so its first start migrates the schema to version 20, and an index file built before it is not used until it is rebuilt. Every tool refuses half of a UTF-16 surrogate pair in its own refusal, the configured HTTP body budget is again the only limit on a request body, an ACL token no client can present is a startup error naming the client, and the `mcp` floor rises to 1.30.0. No accuracy is claimed for it. In 2.6.12 (2026-10-21) the repository is also a plugin marketplace for Claude Code and Codex: its `cpersona` plugin carries the agent skill and three hooks that remind the agent to use its memory at a session's start, on each prompt and after the conversation is compacted. `reconstruct` returns the same responses faster, a call that names no mode holds the keyword seat a mode has, so a small store before calibration no longer loses a note found only by keyword, and `check_update` names the release notes of the version it reports. No accuracy is claimed for it. In 2.6.13 (2026-10-23) the agent plugin's notes name the `agent_id` to call with, so an agent with no policy block of its own keeps one id across sessions; `reconstruct` with `mode: "pro"` holds eight extra keyword places and eight depth places beside its window and quotes the later passages of a long held record last, within the same 5,000-token cap; and `list_memories` can answer with a read-only folder view of the records (`CPERSONA_LOGICAL_DIRECTORY`, off by default). No accuracy is claimed for it. In 2.6.14 (2026-10-26) an agent can declare folders below a project and file each memory or episode into one of them (`CPERSONA_DECLARED_FOLDERS`, off by default); folders classify and never narrow a search, and with the setting off no tool definition or answer changes. No accuracy is claimed for it. In 2.6.15 (2026-10-29) a plain install carries a read-only dashboard of the store, opened from the agent (`open_dashboard`, `/cpersona:dashboard`) or the command line, and over HTTP only with `CPERSONA_DASHBOARD_REMOTE` on; it writes nothing. No accuracy is claimed for it. In 2.6.16 (2026-11-01) the dashboard lists episodes, entities and agents' profiles and gains a store-status page, and `cpersona dashboard` opens it without an agent, with a desktop shortcut; `open_dashboard` is deprecated (2.7 keeps it). No accuracy is claimed for it. In 2.6.17 (2026-11-21) a server can keep the trace of each recall in a file beside the store (`CPERSONA_RECALL_LOG`, off by default), which the dashboard's recall log page reads; a requested trace is about a quarter smaller (`trace_version` 2); and the auditor profile's schema is published as JSON Schema. No accuracy is claimed for it. In 2.6.18 (2026-11-29) the known defects the line could still take and the findings of a full audit that it can take are fixed, and unauthenticated HTTP answers only local names. No accuracy is claimed for it. In 2.6.19 (2026-12-11) the rows a recall quotes are read by primary key, a recall of an agent's global pool no longer takes minutes when the block index file has fallen behind, and with credentials the HTTP transport refuses a request that carries another site's `Origin`. No accuracy is claimed for it. Passed the full release gate (test suite, lint, issue-registry verification, audits). Frozen on 2026-11-30 and certified Stable on 2026-12-21 after a 21-day soak in the production deployment; the [certification record](docs/CERTIFICATION_2_6.md) says what the soak exercised and what it did not. It now takes critical, data-loss and security fixes only. No line is Current until 2.7.0 is released: 2.6.x left Current when it was certified, and a plain install still resolves to 2.6.19. Over 2.5 it adds the experimental `reconstruct` tool with a payload budget, declared associative memory read by `reconstruct` and `traverse`, block reach for the text of a long record past the embedding window (on by default from 2.6.0), an on-request recall trace, a time cue that moves rows found in a stated period up by a bounded number of places, and an opt-in propagation seat; the confidence score no longer re-sorts or gates recall, and the episode-boundary penalty is off by default. Its first start migrates the schema from version 13 to 21 (20 before 2.6.14, 19 before 2.6.11, 18 before 2.6.7, 17 before 2.6.3) without rewriting a stored row. The alpha and beta pre-releases that led to it are recorded on the 2.6 progress page; the final itself adds no feature over the second beta, turns block reach on by default, makes `reconstruct` return 10 items when `count` is omitted, and fixes forty-three LOW defects. None of this is the complete 2.6 roadmap. |
| 2.7.x | **Experimental** | — | — | Opt-in pre-releases. The first, 2.7.0a1, relays a client that launches `cpersona` over stdio to one local service per store on the same machine, started on first use and stopped when idle; `CPERSONA_LOCAL_SERVICE=off` kept the in-process server up to 2.7.0a2. 2.7.0a2 adds the versioned read API (`/api/v1`) that the dashboard now uses, served by the store's local service, which every client has prove itself before it sends a token; a store it creates shows six tools and three gateways to the rest, `reconstruct` without a mode answers as `lite`, the dashboard's page signs in a client an identity provider signs in, an HTTP server opens the write route that `cpersona import --write --remote` uses only with `CPERSONA_HTTP_WRITE_ROUTE`, and it fixes most findings of a security review, several by changing a default, and leaves the rest for later releases. 2.7.0b1 relays every stdio client to a service, one of its own for a store not named by a path, removes `migrate_channel_axis`, keeps the dashboard for maintenance only until a desktop app replaces it, and has `store` refuse a time it cannot read. 2.7.0b2 has macOS keep a store's service running when the app that started it quits, fills in the background the vectors a store is missing, runs a local embedding server itself where none is configured, `cpersona[embedding]` is installed and the user has agreed to its model, adds `cpersona doctor`, the MCP tools as commands and a hold that keeps a store's service stopped, keeps a history of writes, and refuses a word after `cpersona` that is neither a command nor a tool ([upgrading to 2.7](docs/upgrading-to-2.7.md) lists each). Changes no schema. It is not the complete 2.7 roadmap. |

Freeze, decision, certification and EOL dates — and the link to each
certification record — are recorded in this table as they occur.

## Known issues

- **All released versions through 2.5.11 — the database and every other file the
  server writes are created at the ambient umask (bug-289, MEDIUM).** Only the
  alias ledger asked for a mode. Everything else — the database, the `-wal` and
  `-shm` files SQLite derives from it, an `export_memories` file (your whole
  corpus as plain-text JSONL), the embedding index, the calibration sidecar —
  was created as `0o666 & ~umask`, which under the default `umask 022` is
  `0644`: **readable by every local account on the host**, inside directories
  the server also created world-executable. The mode was never a property of
  the data, so nothing in your configuration predicted it. This needs no
  network exposure to matter; it is a defect on the local boundary, which the
  HTTP transport's token does not cover. **Fixed after 2.5.11**: new files are
  created `0600` and new directories `0700`, and the database is pre-created so
  that SQLite gives its `-wal` and `-shm` the same mode.
  **Upgrading does not repair the files you already have** — an existing file's
  mode is the operator's, and the fix does not overwrite it. The server logs a
  warning at boot naming the database when it finds one that is still readable.
  On any host where other accounts exist, tighten them once by hand:

  ```bash
  DB="${CPERSONA_DB_PATH:-data/cpersona.db}"
  chmod 700 "$(dirname "$DB")"   # the directory the server made for it
  chmod 600 "$DB"*               # the database, its -wal and its -shm
  ```

  Any file `export_memories` wrote is a separate copy of the corpus and keeps
  its own mode; tighten those wherever you sent them.

  Details: `qa/issue-registry.json` (bug-289).

- **All released versions through 2.5.4a2 — undated rows outrank every dated row
  under confidence scoring (bug-207, HIGH).** With `CPERSONA_CONFIDENCE_ENABLED=true`
  (not the default), a memory or episode whose timestamp is missing or unparseable
  was scored as written this instant: it took a time-decay of 1.0 that no dated row
  can reach, sorted above every dated row and survived the quality gate that cut
  them. Production impact scales with undated rows — in the reference deployment
  two thirds of episodes had no `start_time`. **Fixed in v2.5.4** (unknown age is
  imputed as the midpoint of the corpus age range and flagged `age_unknown: true`);
  the Stable 2.4.x line is affected and unfixed. Workaround on affected versions:
  leave confidence off (the default), or backfill timestamps
  (`check_health(checks=["missing_episode_start_time"], fix=true)` on 2.5.5+).


- **v2.5.2 and earlier — the HTTP transport starts unauthenticated on a loopback
  bind (bug-198, HIGH).** With `CPERSONA_TRANSPORT=streamable-http` and no
  `CPERSONA_AUTH_TOKEN`, these versions refuse to start only on a *non-loopback*
  bind. A loopback bind starts and logs that it is "bound to loopback 127.0.0.1
  only" — which reads as an all-clear, and is not one. **A loopback bind does not
  bound reachability**: tunnels (cloudflared, ngrok), reverse proxies,
  `kubectl port-forward` and published container ports all forward to
  `127.0.0.1`. If any of those sits in front of the process, every tool is
  callable with no credentials by anyone who can reach the front door, including
  `delete_agent_data` and the file-reading/writing `export_memories` /
  `import_memories`. **If you serve CPersona over HTTP, set
  `CPERSONA_AUTH_TOKEN` now** — the stdio transport is unaffected, and so is any
  HTTP deployment that already sets a token. **Fixed in v2.5.3**, which refuses
  to start without a token wherever it binds; see the
  [remote transport reference](https://cloto-dev.github.io/CPersona/configuration/#remote-http-transport)
  for the migration if you are deliberately running without authentication.
  Details: `qa/issue-registry.json` (bug-198).

- **v2.5.2 and earlier — `check_health` reports `degraded` for memories stored
  without a source (bug-187, MEDIUM).** `store` accepts an omitted or null
  `source` and records it as the anonymous `{}`; that is documented, supported,
  and the shape the write path normalises to. The `invalid_source_type` check
  counts every row whose `source.type` is absent, which includes that anonymous
  shape, and it carries `warn` severity — so the single `status` verdict lands
  on `degraded` and stays there. `check_health(fix=true)` cannot clear it:
  there is no canonical producer type to rewrite `{}` into without inventing
  attribution, so the fixer correctly leaves those rows alone.
  **The data is fine; the verdict is wrong.** Nothing else is affected —
  recall, store, and the remaining checks behave normally, and no repair runs
  against those rows. On v2.5.2 and earlier, read the `issues` list or
  `severity_summary` rather than `status` alone: an `invalid_source_type`
  finding whose count matches your anonymous-source rows is this, not a real
  defect. Attributed writes (`source` with a `type` of `User` / `Agent` /
  `System`) are unaffected. **Fixed in v2.5.3** — the anonymous shapes are no
  longer counted as type defects, so an unattributed corpus reports `healthy`,
  while a source that claims a producer and gets the contract wrong is still
  reported. No schema change and no data is rewritten; upgrading is enough.
  Details: `qa/issue-registry.json` (bug-187).

- **v2.5.3 and earlier — `check_health` reports `degraded` for legacy `source`
  shapes no repair can clear (bug-205, MEDIUM).** The same failure as bug-187,
  one class wider. `store`'s `source` object declares no required key, so
  `{"id":"discord:1","name":"bob"}` is a conforming write; it is counted by
  `invalid_source_type`, and `normalize_source` refuses to guess a producer type
  for it. Bare strings that are not `user` / `assistant` / `ai` — an agent id
  such as `"claude-code"` — behave the same way. Those rows carry `warn`, `warn`
  decides `status`, and no number of `fix=true` runs converges. On a corpus
  carrying legacy attribution this leaves `status` pinned at `degraded`, which
  is where a *new* warning goes to be ignored. **Fixed in v2.5.4** — severity
  now follows whether a fix run would change anything: rows the mapper can
  rewrite still `warn`, rows only a human migration can settle report `info`
  with `needs_human_review: true` and stay in the `issues` list. Nothing is
  hidden and no data is rewritten. On v2.5.3 and earlier, read `issues` rather
  than `status` alone, as for bug-187. Details: `qa/issue-registry.json`
  (bug-205).

- **v2.4.39 and earlier — vector recall scan window too narrow (bug-085,
  HIGH).** The vector retriever ranked only the newest
  `min(MAX_MEMORIES, max(limit * 10, 100))` rows, so a default recall reached
  only the newest **100** memories (at most 500 under the default
  configuration) — anything older was invisible to semantic search on any
  corpus beyond a few hundred rows. **v2.4.38 and v2.4.39 are the most
  affected**: the response-limit clamp introduced in 2.4.38 (itself a correct
  hardening) also capped wide-scan configurations at 1,000 rows, closing the
  only workaround. Discovered when it collapsed LMEB LongMemEval from ~78 to
  38.68. **Fixed in v2.4.40** — the scan window is decoupled from the response
  limit and the `CPERSONA_MAX_MEMORIES` default is raised 500 → 10,000.
  Upgrading is strongly recommended; no schema change is involved. Details:
  `qa/issue-registry.json` (bug-085).

## Reporting an issue

Bugs and feature requests belong in
[GitHub Issues](https://github.com/Cloto-dev/cpersona/issues). Two templates
are provided — [bug report](https://github.com/Cloto-dev/cpersona/issues/new?template=bug_report.yml)
and [feature request](https://github.com/Cloto-dev/cpersona/issues/new?template=feature_request.yml)
— but a plain issue is fine too; the templates exist to save you from guessing
what is useful, not as a barrier.

A few things that make a report easier to act on, none of them required:

- The cpersona version, and whether an embedding server is configured. Recall
  behaviour differs substantially between the two configurations.
- Whether the problem reproduces against a fresh database. This separates data
  state from code paths faster than anything else.
- The output of `check_health` when the symptom involves recall quality or
  missing memories.

Please check [Known issues](#known-issues) first — a match there means the
diagnosis already exists and may already be fixed in a later release.

**Security vulnerabilities are the exception.** Do not open a public issue for
them; follow [SECURITY.md](SECURITY.md) instead.

*Last updated: 2026-12-26*
