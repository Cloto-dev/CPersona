# Certification record: the 2.6 line

This record is what the word "certified" refers to for the 2.6 line
([Release Lifecycle Standard](RELEASE_LIFECYCLE_STANDARD.md) v1.4, §2.3 and
§3). It says which release was assessed, where and for how long it ran, what
it was used for, and which configurations it was not used with. A
certification asserts what this record says was observed, and nothing beyond
it (§2.9).

| | |
| --- | --- |
| Line | 2.6.x |
| Release assessed | 2.6.19 (tag `v2.6.19`), the line's newest release on the decision date |
| Frozen | 2026-11-30 |
| Decision date | 2026-12-21 (freeze plus 21 days, UTC) |
| Decision | **Certified** |

## The decision

The standard certifies the line unless a critical or high-severity defect
found during the soak is still open on the decision date, or its fix has not
been released, deployed to the soak environment and observed there for at
least 7 days.

- One high-severity defect was registered during the soak, bug-951, and it is
  not a defect of this line. It is in the local service that the 2.7
  pre-releases start from the stdio relay; 2.6.19 has no local service and
  never starts the server as a child process. It was fixed in 2.7.0a2.
- No critical or high-severity defect against a 2.6 release is open in the
  [issue registry](https://github.com/Cloto-dev/cpersona/blob/master/qa/issue-registry.json)
  on the decision date.
- 2.6.19 shipped the fixes of four defects registered during or just before
  the soak: two MEDIUM (bug-949, a recall of an agent's global pool could take
  minutes while the block index file was behind the store; bug-1035, every
  `reconstruct` walked all of the agent's rows to fetch the few it quotes) and
  two LOW (bug-927, the HTTP transport did not check `Origin` when credentials
  were set; bug-925, a documentation error). It ran for 10 days before the
  decision.

## The soak environment

The maintainer's production deployment: one long-running server over
streamable HTTP, used by the maintainer's coding agent and a hosted chat
client.

| | |
| --- | --- |
| Releases | 2.6.18 from before the freeze (deployed 2026-11-29 06:27 UTC) until 2026-12-11 08:23 UTC; 2.6.19 from 2026-12-11 08:23 UTC to the decision date |
| Post-fix observation of 2.6.19 | 7 days, ended 2026-12-18 08:23 UTC |
| Runtime | Python 3.11.2, SQLite 3.40.1, Linux x86_64 (glibc 2.36) |
| Schema version | 21 |
| Corpus on the decision date | 12,309 memories and 1,088 episodes |

## What it was used for

Counted over the soak, 2026-11-30 00:00 to 2026-12-21 00:00 UTC.

| Path | Count |
| --- | --- |
| `recall` calls | 63 |
| `reconstruct` calls, no mode | 657 |
| `reconstruct` calls, `mode: "lite"` | 370 |
| `reconstruct` calls, `mode: "pro"` | 84 |
| Memories stored | 2,656 |
| Episodes archived | 73 |
| HTTP `POST /mcp` answered 200 / 202 | 4,687 / 275 |
| HTTP `POST /mcp` answered 400 | 469 |
| HTTP `POST /mcp` answered 401 / 403 | 35 / 5 |
| HTTP `GET /mcp` answered 200 | 281 |

The server counts calls per tool only for `recall` and `reconstruct` (its
recall log, `CPERSONA_RECALL_LOG`). Writes are counted from the rows they
left. The other tools were called during the soak, but how often each was
called is not known.

- Restarts: one, the deployment of 2.6.19. No process exited on its own.
- Errors in the server log: three lines, all from the 2.6.18 process during
  its planned stop for the 2.6.19 deployment (`ASGI callable returned without
  completing response`). None from 2.6.19.
- 400 answers were 8.8% of `POST /mcp` under 2.6.18 and
  8.4% under 2.6.19, so 2.6.19 did not add to them. Their cause
  has not been investigated.
- The 401 answers were the deployment's own checks after the 2.6.19 start,
  and one window of about 81 seconds in which the server could not fetch the
  OAuth key set once and fetched it on the next attempt, as designed. The 403 answers were the deployment's own checks of the
  `Origin` rule 2.6.19 added.
- Recall latency: the slowest call was a `reconstruct` in `mode: "lite"` of
  an agent's global pool, 149 seconds on 2026-12-07 (bug-949, fixed in
  2.6.19). After the 2.6.19 deployment the slowest call took
  5.5 seconds (`mode: "lite"`); the slowest without a mode took
  2.7 seconds.

## Configuration exercised

Settings that differ from the defaults:

| Setting | Value |
| --- | --- |
| `CPERSONA_TRANSPORT` | `streamable-http` |
| `CPERSONA_EMBEDDING_MODE` | `http` (one HTTP embedding backend) |
| `CPERSONA_RECALL_MODE` | `rsf` |
| `CPERSONA_CONFIDENCE_ENABLED` | `true` |
| `CPERSONA_LOGICAL_DIRECTORY` | `true` |
| `CPERSONA_DASHBOARD_REMOTE` | `true` |
| `CPERSONA_RECALL_LOG` | `true`, 5,000 entries |
| `CPERSONA_ACL_FILE` | per-client bearer tokens |
| OAuth | on, for the hosted chat client's connector |

## Not exercised

The soak did not run these, so the certification says nothing about them:

- The stdio transport, which is the default. No client of the soak
  environment used it.
- The default fusion mode, `rrf`, and the cascade. The deployment ran `rsf`.
- Recall with the confidence score disabled, which is the default, and
  `CPERSONA_CONFIDENCE_ORDERING=legacy`.
- Windows and macOS, Python other than 3.11, and SQLite other than 3.40.1.
- Embedding modes other than `http`, and a store with no embedding backend.
- Declared folders (`CPERSONA_DECLARED_FOLDERS`), the `evidence` and `whole`
  sequences of `reconstruct` (`CPERSONA_RECONSTRUCT_SEQUENCE`), and HTTP
  without authentication.
- A corpus larger than about 13,000 memories.

## What follows from it

- 2.6.x is the Stable line from 2026-12-21.
- 2.4.x, the previous Stable line, enters its 30-day grace window and reaches
  end of life on 2027-01-20.
- 2.5.x, a Candidate line that was never frozen, enters the grace window with
  it and reaches end of life on the same day.
- No line is Current until 2.7.0 is released, and a plain install still
  resolves to 2.6.19. The standard says one line is Current at any time (§1)
  but does not cover a line certified before its successor's first final
  release; that gap is an input to the review its provisional parameters
  call for (§2.9).
