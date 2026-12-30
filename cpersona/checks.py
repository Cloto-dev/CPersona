"""Deterministic health-check registry for CPersona (v2.4.37).

One registry, three surfaces: the MCP tools (``check_health`` / ``deep_check``),
the pytest fixture round-trips, and the ``python -m cpersona.checkup`` CLI all
call the same runner functions defined here, so a check's behaviour cannot
drift between surfaces.

Severity model
--------------
Every issue carries a ``severity``:

- ``critical`` — the read contract is broken *right now*: reads silently return
  wrong or missing data, or the database file itself is damaged. A CI gate
  should fail on any critical issue.
- ``warn`` — quality degradation or drift that does not yet falsify reads but
  will grow into a critical issue or degrades recall quality.
- ``info`` — an observation worth surfacing, not a defect. A rare value is not
  a wrong value (the bug-009 lesson: ``''`` is the *global* channel/project,
  never corruption).

``base_severity`` is the default; a runner may override per issue with a
deterministic escalation rule (numeric thresholds only — no model judgment):

- ``null_embedding`` / ``null_episode_embedding``: info when no embedding
  client is configured (NULL is then the expected steady state), warn when a
  client is configured, critical when a client is configured and more than
  half the rows are NULL (the embedding pipeline is effectively down).
- FTS count desync: warn for small drift, critical when more than 5% of rows
  are missing from the index.

``fix_capable`` is orthogonal to severity: ``sqlite_integrity`` is critical but
has no safe automatic repair, while cosmetic ``memory_annotation`` is info and
fully fixable. Fixes are always agent-scoped where the data is agent-scoped
and never touch ``locked`` rows (the bug-007 invariant).

The ``repairable`` contract (2.5.5)
----------------------------------------------
The escalation rules above are the only way a runner used to move its own
severity. This is the one systematic *de-escalation*: a finding whose repair
cannot touch a single row should not hold a gate down forever.

Every issue emitted by a ``fix_capable`` check MUST carry::

    issue["repairable"] = N      # rows/objects THIS run's fix would write
    issue["repairable"] = None   # this run could not determine it

Three properties make it load-bearing, and each has cost the project a bug:

1. **Computed independently of the ``fix`` argument.** A count that only ran
   when repairing would give the same data two different verdicts depending on
   how it was asked (``check_invalid_source_type`` carries the original note).
2. **Rows written, not rows considered.** Every fixer here is guarded by
   ``locked = 0``, so "rows matching the predicate" overcounts by the locked
   remainder, and a severity resting on that number answers "I changed 902
   rows" for a run that changed none (the ``timestamp_format_drift``
   ``normalized`` defect this contract was introduced with).
3. **``None`` is not zero.** ``check_invalid_source_type`` classifies at most
   ``INVALID_SOURCE_CLASSIFY_CAP`` rows; past the cap an empty repair set means
   "unknown", and an unknown is not evidence that nothing can be done. Only a
   determined zero de-escalates.

``run_health_checks`` owns the policy — the dispatcher cannot count rows, so
the counting stays in the runner and only the verdict moves:

- ``repairable == 0`` -> ``needs_human_review`` plus a hint, and a ``warn``
  drops to ``info``. There is nothing an operator can run; keeping the DB
  ``degraded`` says only that the check still holds an opinion.
- ``critical`` is NOT de-escalated. Severity there means the read contract is
  broken *right now* (see above), which is a statement about reads, not about
  repairs — an unfixable ``embedding_dimension`` mismatch is more urgent than a
  fixable one, not less. It is marked for review and keeps its gate.
- A missing declaration never de-escalates and is surfaced on the issue itself
  (``repairable_undeclared``), because a rule that silently exempts whoever
  forgot it is opt-in wearing a contract's clothes. The binding enforcement is
  the meta-test over the registry, not this fallback.
"""

import asyncio
import bisect
import contextlib
import contextvars
import datetime
import heapq
import json
import logging
import os
import pathlib
import re
import sqlite3
import stat
import unicodedata
from typing import NamedTuple

import aiosqlite

from cpersona import associations, blocks, config, embedding_service, generation, health, nodes, operating_context, vector
from cpersona._vendored_mcp_common import fileperms
from cpersona.isolation import isolation_where
from cpersona.config import (
    FTS_ENABLED,
    NORMALIZATION_SCAN_CAP,
    MAX_CONTENT_LENGTH,
    MAX_PROFILE_LENGTH,
    STORE_BLOB,
    VECTOR_SEARCH_MODE,
    local_blobs_stored,
    require_positive_cap,
)
from cpersona.database import FTS_TABLE_SQL, SCHEMA_VERSION, connection, release_read_probe_transaction
from cpersona.utils import (
    _MEMORY_ANNOTATION_PATTERN,
    _parse_timestamp_utc,
    _strip_annotations,
    _strip_mentions,
    batches,
    canonical_source_types_sql,
    future_timestamp_boundary,
    json_dumps_finite,
    normalize_source,
)

logger = logging.getLogger(__name__)

SEVERITIES = ("info", "warn", "critical")

# Deterministic escalation thresholds (see module docstring).
NULL_EMBEDDING_CRITICAL_RATIO = 0.5
FTS_DESYNC_CRITICAL_RATIO = 0.05
NEAR_DUPLICATE_COSINE = 0.97
# Embedded rows deep_near_duplicate compares, bounding its O(n^2) dense cosine
# matrix. Sized in config, where the measured time and peak memory behind the
# number are written down; bound here so a test can steer it by patching this
# name, as the other two caps below are.
NEAR_DUPLICATE_ROW_CAP = config.NEAR_DUPLICATE_ROW_CAP
# Offending source rows classified per check_invalid_source_type run. Bounds the
# JSON parsing a plain check_health does; past it the sample is incomplete and
# the check declines to downgrade its own severity.
INVALID_SOURCE_CLASSIFY_CAP = config.INVALID_SOURCE_CLASSIFY_CAP
# NULL-embedding rows one run re-embeds (prefetch and repair read the same
# number, and `repairable` is bounded by it — a fixer that reaches the cap must
# not report the whole backlog as repairable).
REEMBED_ROW_CAP = config.REEMBED_ROW_CAP
# Texts per /embed request when re-embedding in bulk. This is the largest batch
# CPersona ever sends, which is the number the getting-started contract quotes to
# anyone writing their own embedding backend — named rather than inlined so the
# doc check reads the same value the loop uses.
EMBED_BATCH_SIZE = 32
# ... and the characters they may add up to: about one record at the default length
# limit. The time a request takes grows with its text, and 32 long records in one
# request outlast the client's timeout, which leaves all of them without a vector.
EMBED_BATCH_CHARS = 16_000
CALIBRATION_STALE_DAYS = 90

_USERNAME_PREFIX_PATTERN = re.compile(r"^\[([^\[\]\n]{1,64})\]\s")
# Leading brackets that are not a speaker's name. Writing one into source.name
# attributes the row to a person who does not exist ('[x] renew the passport'
# owned by a user called 'x'), and per-speaker reasoning then believes it.
# Markdown checkboxes, log levels, and the labels CPersona itself puts in front
# of an episode or profile it hands out (which a client can store back).
_NOT_A_SPEAKER = frozenset(
    {
        "x",
        "episode",
        "profile",
        "trace",
        "debug",
        "info",
        "notice",
        "warn",
        "warning",
        "error",
        "err",
        "critical",
        "crit",
        "fatal",
        "alert",
        "emerg",
    }
)
# A date or time stamp, which can carry letters ('2026-10-01T09:00Z').
_STAMP_PREFIX_PATTERN = re.compile(r"^\d{1,4}[-/.:]\d")


def _speaker_from_prefix(content) -> str | None:
    """The speaker name a ``[name] `` content prefix records, or None.

    Only a bracket that can hold a name: it has a letter (a blank checkbox, a
    footnote number or a date has none), is not a stamp, a checkbox, a log level
    or one of CPersona's own labels, and does not open with the '!' / '^' of a
    Markdown admonition or footnote.
    """
    if not isinstance(content, str) or _MEMORY_ANNOTATION_PATTERN.match(content):
        return None
    match = _USERNAME_PREFIX_PATTERN.match(content)
    if match is None:
        return None
    name = match.group(1).strip()
    if not any(ch.isalpha() for ch in name):
        return None
    if name.casefold() in _NOT_A_SPEAKER or name[0] in "!^" or _STAMP_PREFIX_PATTERN.match(name):
        return None
    return name

_SHORT_CONTENT_THRESHOLD = 5
# What one East Asian wide character (CJK ideograph, kana, hangul) counts for
# against _SHORT_CONTENT_THRESHOLD. The threshold was set on Latin-script noise
# ("ok", "hmm"), where a character carries a fraction of a word; one CJK
# character carries what two or three Latin letters do, so a five-character
# Japanese sentence ("妻は看護師", "my wife is a nurse") is a complete fact.
# At 3 a single wide character still reads as trivial and two do not.
_WIDE_CHAR_WEIGHT = 3
_STALE_PROFILE_DAYS = 30


# ---------------------------------------------------------------------------
# check_health runners — each returns a list of issue dicts. The dispatcher
# stamps ``severity`` from the registry default unless the runner set one.
# ---------------------------------------------------------------------------


# What a fix run deleted and rewrote, for the work it owes after the commit.
#
# bug-539: in remote vector mode every memory row is also a vector in the remote
# index (namespace cpersona:<owner>, id mem:<id>). The user-facing delete and update
# handlers post /remove and /index for what they change; the repairs below delete
# and rewrite rows too, and posted nothing, so a deleted row kept a ghost vector
# that takes a top-K slot and rehydrates to nothing, and a rewritten row kept being
# scored on text it no longer holds (the local NULL-and-re-embed of bug-028 never
# reaches the remote arm).
#
# bug-782: a rewritten row also needs its overflow-node and block builds queued.
# The content triggers drop both sets with the old text, so the record had neither
# until a later sweep came round to it; update_memory and merge_memories queue them
# after they rewrite text.
#
# The repairs run inside the write transaction, where no network call or queue
# write belongs, so they only record what they wrote here; the handler does the
# rest after the commit. None (the default) means nobody is collecting: a
# report-only run, or a direct runner call in a test.
#
# Each entry is (owner agent_id, row id, new text) with None as the text for a
# delete, appended only after the statement ran, so the list is exactly what the
# run wrote. Order matters: a row rewritten by one check and deleted by a later
# one ends deleted.
repair_effects: contextvars.ContextVar[list | None] = contextvars.ContextVar("repair_effects", default=None)


def _note_effect(owner: str, row_id: int, text: str | None) -> None:
    effects = repair_effects.get()
    if effects is not None:
        effects.append((owner, row_id, text))


async def _carry_declarations(db, agent: str, row_id: int, keep: int) -> None:
    """Move what is declared about memory `row_id` to the equal row `keep` before a delete.

    The associations follow, and so does the folder filing (bug-815): the delete
    trigger takes both with the row. The survivor is in the same agent and project,
    so it can hold the filing; one it already has is kept (OR IGNORE on the key).
    """
    await associations.repoint(db, agent, {f"mem:{row_id}": f"mem:{keep}"})
    await db.execute(
        "UPDATE OR IGNORE folder_members SET ref = ? WHERE ref = ?", (f"mem:{keep}", f"mem:{row_id}")
    )


def _filed_sql(column: str) -> str:
    """SQL that is true when the memory whose id is `column` is filed in a folder."""
    return f"EXISTS (SELECT 1 FROM folder_members WHERE ref = 'mem:' || {column})"


# bug-028: the content-rewriting fixers below (annotation/mention/oversized)
# must NULL the embedding alongside the content edit. The BLOB still encodes the
# OLD text, and no other fixer repairs a content/embedding mismatch
# (check_null_embedding only re-embeds NULL blobs, check_embedding_dimension only
# NULLs wrong-length blobs), so leaving it stale would make vector recall score
# the row on obsolete semantics indefinitely. NULLing routes the row into
# check_null_embedding's re-embed path — the same self-heal do_update_memory uses.
# bug-127: this shared guard generalizes bug-113 to every content-rewriting
# check. A rewritten body that collides with the existing row is itself a
# duplicate, so keep the existing row and never touch locked rows.
async def _rewrite_or_delete_on_collision(db, row_id: int, new_content: str) -> None:
    """Rewrite content for re-embedding, or delete an unlocked dedup collision."""
    owner = None
    if repair_effects.get() is not None:
        found = await db.execute_fetchall("SELECT agent_id FROM memories WHERE id = ?", (row_id,))
        owner = found[0][0] if found else None
    try:
        cursor = await db.execute(
            "UPDATE memories SET content = ?, embedding = NULL, embedding_model = '' WHERE id = ? AND locked = 0",
            (new_content, row_id),
        )
        written = new_content
    except sqlite3.IntegrityError:
        # The rewritten text already exists in this agent, project and channel (the
        # dedup index), and that row is kept. The declarations about this row move to
        # it first: the delete trigger would otherwise take them with this row, though
        # the text they are about survives.
        survivor = await db.execute_fetchall(
            "SELECT k.id, k.agent_id FROM memories k, memories r WHERE r.id = ? AND k.agent_id = r.agent_id"
            " AND k.project_id = r.project_id AND k.channel = r.channel AND k.content = ? AND k.id != r.id LIMIT 1",
            (row_id, new_content),
        )
        if survivor:
            await _carry_declarations(db, survivor[0][1], row_id, survivor[0][0])
        cursor = await db.execute("DELETE FROM memories WHERE id = ? AND locked = 0", (row_id,))
        written = None
    if owner is not None and cursor.rowcount:
        _note_effect(owner, row_id, written)


# The three content-rewriting checks below share one shape: match a pattern,
# rewrite through _rewrite_or_delete_on_collision. That helper carries
# `locked = 0`, so a locked match is read, iterated and written past — the
# statement no-ops. Selecting `locked` and filtering here instead makes the fix
# loop and the `repairable` count the same set by construction, rather than two
# expressions of one invariant that can drift apart
# ([[feedback-one-invariant-one-implementation]]).
def _unlocked(rows: list) -> list[tuple[int, str]]:
    """(id, content) for rows the content-rewriting fixers can actually write."""
    return [(r[0], r[1]) for r in rows if not r[2]]


# bug-226: the SQL LIKE that DETECTS is wider than the regex that REPAIRS
# ('[Memory from' with no closing bracket, a Discord role mention '<@&1>'), so a
# matched row can rewrite to itself. The old fix wrote that identical text back
# with `embedding = NULL` on every run: the row never left the finding, and each
# maintenance pass destroyed a vector for a text that did not change (under
# EMBEDDING_MODE=none, permanently). Only rows the regex actually changes are
# repairable, and only those are written.
def _rewritable(rows: list, clean) -> list[tuple[int, str]]:
    """(id, cleaned) for the unlocked rows whose rewrite is not a no-op."""
    out = []
    for row_id, content in _unlocked(rows):
        cleaned = clean(content).strip()
        if cleaned != content:
            out.append((row_id, cleaned))
    return out


async def check_memory_annotation(db, agent_id: str, fix: bool) -> list[dict]:
    iso = isolation_where(agent_id=agent_id or None)
    rows = await db.execute_fetchall(
        f"SELECT id, content, locked FROM memories WHERE content LIKE '%[Memory from%'{iso.and_clause}",
        iso.params,
    )
    if not rows:
        return []
    # bug-781: to the fixed point the write seam strips to (bug-616). One pass can
    # assemble a new annotation out of the text on either side of the one it
    # removed, and a row repaired that way kept an annotation the next run rewrote.
    writable = _rewritable(rows, _strip_annotations)
    if fix:
        for row_id, cleaned in writable:
            await _rewrite_or_delete_on_collision(db, row_id, cleaned)
    return [{"type": "memory_annotation", "count": len(rows), "repairable": len(writable)}]


async def check_discord_mention(db, agent_id: str, fix: bool) -> list[dict]:
    iso = isolation_where(agent_id=agent_id or None)
    rows = await db.execute_fetchall(
        f"SELECT id, content, locked FROM memories WHERE content LIKE '%<@%'{iso.and_clause}", iso.params
    )
    if not rows:
        return []
    # bug-806: to a fixed point, for the reason the annotation repair above does.
    writable = _rewritable(rows, _strip_mentions)
    if fix:
        for row_id, cleaned in writable:
            await _rewrite_or_delete_on_collision(db, row_id, cleaned)
    return [{"type": "discord_mention", "count": len(rows), "repairable": len(writable)}]


async def check_duplicate_content(db, agent_id: str, fix: bool) -> list[dict]:
    iso = isolation_where(agent_id=agent_id or None)
    # A row is a duplicate only when deleting it leaves every reader who could
    # see it able to see the same content. project_id is a hard γ-isolation
    # axis, so the same content under project '' and project 'X' are distinct
    # rows (bug-014); a channel 'X' read sees channel 'X' plus channel ''. So,
    # within one (agent_id, project_id, content) group, a row is covered when
    #   - an older row sits in the same channel: the exact-bucket duplicate the
    #     idx_memories_dedup_content UNIQUE index forbids at write time, which a
    #     corpus from before that index can still hold; or
    #   - it sits in a named channel and a channel='' row exists, which every
    #     reader of that channel still sees (bug-128).
    # The same text in two sibling channels with no channel='' copy is two
    # memories, not a duplicate: deleting either one removes the content from
    # every recall scoped to its channel. The store draws the same line -- a
    # channel write is skipped only against the same channel or channel ''.
    #
    # bug-788: the row an exact-bucket group keeps is a locked one when the group
    # has one, else the oldest -- the choice check_dedup_msg_id_index makes since
    # bug-638. Keeping the oldest beside a locked newer copy left both standing (a
    # locked row is never deleted) and the group reported on every run, though
    # deleting the unlocked one was all the repair had to do.
    #
    # One fragment, every verb: the groups / total_extra report, the COUNT that
    # reports `repairable` and the DELETE that performs the repair select the
    # same rows, and a count that disagrees with its own delete is the defect
    # the contract exists to catch (the reasoning behind
    # ``invalid_source_type_where``). Local rather than a module constant so the
    # isolation predicate stays inside the statement the agent-scoping gate reads.
    covered = f"""FROM memories
                WHERE (
                      id NOT IN (
                          SELECT COALESCE(MIN(CASE WHEN locked != 0 THEN id END), MIN(id))
                          FROM memories
                          GROUP BY agent_id, project_id, channel, content
                      )
                      OR (channel != '' AND EXISTS (
                          SELECT 1 FROM memories AS shared
                          WHERE shared.agent_id = memories.agent_id
                            AND shared.project_id = memories.project_id
                            AND shared.content = memories.content
                            AND shared.channel = ''
                      ))
                  )
                 {iso.and_clause}"""
    total_dupes = (await db.execute_fetchall(f"SELECT COUNT(*) {covered}", iso.params))[0][0]
    if not total_dupes:
        return []
    groups = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM (SELECT 1 {covered} GROUP BY agent_id, project_id, content)",
            iso.params,
        )
    )[0][0]
    # Agent-scoped, locked-safe (bug-007): only the unlocked covered rows.
    # Counted from the fixer's own predicate, not derived from `total_extra`: a
    # covered row that is locked contributes to total_extra and to nothing a fix
    # can write (bug-139's lesson, applied before the repair rather than after it).
    surplus = f"{covered} AND locked = 0"
    deletable = (await db.execute_fetchall(f"SELECT COUNT(*) {surplus}", iso.params))[0][0]
    if fix:
        # A deleted copy's declarations move to the row that covers it, which holds the
        # same text; the delete trigger would otherwise take them with the copy. That
        # row is the channel '' copy the group keeps when there is one, and otherwise
        # the copy kept in the deleted row's own channel -- never a sibling channel's
        # copy, which no reader of this row's channel sees. Each keeps a locked copy
        # first, as the predicate above does. Only rows something declares about, or
        # that are filed in a folder (bug-815), are read.
        for row_id, agent, keep in await db.execute_fetchall(
            "SELECT id, agent_id, (SELECT COALESCE("
            "MIN(CASE WHEN k.channel = '' AND k.locked != 0 THEN k.id END),"
            " MIN(CASE WHEN k.channel = '' THEN k.id END),"
            " MIN(CASE WHEN k.channel = memories.channel AND k.locked != 0 THEN k.id END),"
            " MIN(CASE WHEN k.channel = memories.channel THEN k.id END))"
            " FROM memories k WHERE k.agent_id = memories.agent_id AND k.project_id = memories.project_id"
            f" AND k.content = memories.content) {surplus}"
            f" AND ({associations.names_memory_sql('memories.id')} OR {_filed_sql('memories.id')})",
            iso.params,
        ):
            await _carry_declarations(db, agent, row_id, keep)
        # The same predicate, read under the same transaction just before the
        # DELETE, is the set the DELETE removes (bug-539).
        doomed = []
        if repair_effects.get() is not None:
            doomed = await db.execute_fetchall(f"SELECT agent_id, id {surplus}", iso.params)
        await db.execute(f"DELETE {surplus}", iso.params)
        for owner, row_id in doomed:
            _note_effect(owner, row_id, None)
    return [
        {
            "type": "duplicate_content",
            "groups": groups,
            "total_extra": total_dupes,
            "repairable": deletable,
        }
    ]


async def check_oversized_content(db, agent_id: str, fix: bool) -> list[dict]:
    # A non-positive cap selects every row and cuts it to nothing (or one more
    # character per run), and the collision path below then deletes the rows that
    # converge. Raise before reading, so the run reports a crashed check instead.
    require_positive_cap("CPERSONA_MAX_CONTENT_LENGTH", MAX_CONTENT_LENGTH)
    iso = isolation_where(agent_id=agent_id or None)
    rows = await db.execute_fetchall(
        f"""SELECT id, content, locked, length(content) as len FROM memories
            WHERE length(content) > ?{iso.and_clause}""",
        (MAX_CONTENT_LENGTH, *iso.params),
    )
    if not rows:
        return []
    writable = _unlocked(rows)
    if fix:
        for row_id, content in writable:
            await _rewrite_or_delete_on_collision(db, row_id, content[:MAX_CONTENT_LENGTH])
    return [
        {
            "type": "oversized_content",
            "count": len(rows),
            "repairable": len(writable),
            "max_len": max(r[3] for r in rows),
        }
    ]


async def check_oversized_profile(db, agent_id: str, fix: bool) -> list[dict]:
    """Detect (and truncate) profiles longer than the profile cap.

    bug-188 residual. The write path is bounded now — ``do_update_profile`` runs
    the text through ``store``'s sanitising seam — but that only governs new
    writes. A profile stored oversized by an earlier version keeps its size, and
    ``check_oversized_content`` scans ``memories`` only, so nothing looked at the
    one row that is injected into EVERY recall response. A cap on the write path
    with no detector behind it leaves the expensive case exactly where it was.

    Separate from ``check_oversized_content`` rather than folded into it: the
    repair differs. An oversized memory is truncated through
    ``_rewrite_or_delete_on_collision`` because shortening content can collide
    with the dedup index; a profile has no such index and is simply cut. Merging
    them would also merge their counts, and "3 oversized rows" that means two
    memories and a profile tells an operator less than either number alone.

    The threshold is MAX_PROFILE_LENGTH, the same constant the profile
    write path caps at — detection, repair and the writer read one number. When
    the memory cap moves (the 2.6 tree) this check does not move with it.
    """
    # Same refusal as check_oversized_content: substr(content, 1, 0) is ''.
    require_positive_cap("CPERSONA_MAX_PROFILE_LENGTH", MAX_PROFILE_LENGTH)
    iso = isolation_where(agent_id=agent_id or None)
    rows = await db.execute_fetchall(
        f"""SELECT agent_id, user_id, length(content) AS len FROM profiles
            WHERE length(content) > ?{iso.and_clause}""",
        (MAX_PROFILE_LENGTH, *iso.params),
    )
    if not rows:
        return []
    if fix:
        for row_agent_id, user_id, _ in rows:
            await db.execute(
                """UPDATE profiles SET content = substr(content, 1, ?)
                   WHERE agent_id = ? AND user_id = ?""",
                (MAX_PROFILE_LENGTH, row_agent_id, user_id),
            )
    return [
        {
            "type": "oversized_profile",
            "count": len(rows),
            "max_len": max(r[2] for r in rows),
            # `profiles` has no `locked` column (the invariant is bug-098's, and
            # it is defined over authored memory rows), so the truncation reaches
            # every profile the scan found.
            "repairable": len(rows),
        }
    ]


# SQLite's default SQLITE_MAX_VARIABLE_NUMBER is 999 on older builds; stay under it.
_NONFINITE_REPAIR_CHUNK = 500
# bug-358: the scan page. Bounded by peak memory rather than by SQLITE_MAX_VARIABLE_NUMBER,
# which is why it is smaller than the repair chunk above and why the two are separate
# constants: a page holds full embedding blobs (768 floats = 3 KB each at the shipped
# width), so 100 rows is ~300 KB resident whatever the corpus is.
_NONFINITE_SCAN_CHUNK = 100


async def check_nonfinite_embedding(db, agent_id: str, fix: bool) -> list[dict]:
    """Find stored vectors holding NaN or an infinity, and null them so they refill.

    The write path refuses these now (``vector.pack_for_storage``), but that only
    stops new ones. A corpus embedded before that seam existed, or by a backend
    that answered with a NaN, still holds them -- and reading the row back cannot
    repair the vector, because the number that would have been there is gone.

    So the repair is the one ``embedding_dimension`` already uses for a vector it
    cannot trust: set it to NULL and let the re-embed pass fill it from the content,
    which is still intact. That is the same judgement the write side makes -- a
    missing vector is a gap that can be filled, and a NaN vector is not a gap -- and
    it means this check does not have to decide anything about ranking. It removes
    the bad input; the ordinary paths then do what they always did.

    Nothing here changes what a recall returns until a fix pass runs. That is the
    point: detection and repair are a maintenance action a human triggers, not a
    silent change of behaviour under every query.

    Why in Python and not in SQL: SQLite cannot look inside a float32 blob. The
    scan reads the blobs it must and asks ``vector.stored_blob_is_finite``, so the
    verdict is the write seam's neighbour rather than a second idea of "finite".
    """
    iso = isolation_where(agent_id=agent_id or None)
    findings = []
    for table in ("memories", "episodes"):
        # bug-358: read in keyset pages rather than materialising every stored
        # vector. The output of this scan is a list of ids, so nothing needs the
        # blobs resident together, and the peak was measured to track the corpus
        # linearly (1.04x at both 1,000 and 4,000 rows of 768-wide vectors) on the
        # default health path, with no adversary involved. The repair side beside
        # it was already chunked; this is the same discipline on the read.
        #
        # NOT INDEXED keeps the page on the primary key. Scoped to an agent, the
        # planner otherwise serves the agent term from an agent index whose order
        # is not id order, and sorts every embedded row of the agent to return
        # each page of 100: a scan of n rows did n/100 sorts of n rows (1.6 s at
        # 20,000 rows, against 0.06 s for the unscoped walk). The rowid range
        # stays usable under NOT INDEXED, so each page resumes where the last
        # one stopped and the scan is one pass over the table.
        bad: list[int] = []
        last_id = 0
        while True:
            rows = await db.execute_fetchall(
                f"SELECT id, embedding FROM {table} NOT INDEXED "
                f"WHERE embedding IS NOT NULL AND id > ?{iso.and_clause} "
                "ORDER BY id LIMIT ?",
                (last_id, *iso.params, _NONFINITE_SCAN_CHUNK),
            )
            if not rows:
                break
            bad.extend(int(r[0]) for r in rows if not vector.stored_blob_is_finite(r[1]))
            last_id = int(rows[-1][0])
            if len(rows) < _NONFINITE_SCAN_CHUNK:
                break
        if not bad:
            continue
        if fix:
            # Chunked against SQLITE_MAX_VARIABLE_NUMBER: a corpus embedded by a
            # backend that went bad can put every row in this list, and the repair
            # for a widespread fault must not be the thing that raises.
            for start in range(0, len(bad), _NONFINITE_REPAIR_CHUNK):
                chunk = bad[start : start + _NONFINITE_REPAIR_CHUNK]
                await db.execute(
                    f"UPDATE {table} SET embedding = NULL, embedding_model = '' "
                    f"WHERE id IN ({','.join('?' * len(chunk))})",
                    chunk,
                )
        findings.append(
            {
                "type": "nonfinite_embedding",
                "table": table,
                "count": len(bad),
                # Every one of them can be nulled; none is locked against it (the
                # bug-098 invariant is about authored content, and this rewrites
                # no content).
                "repairable": len(bad),
            }
        )
    return findings


async def check_embedding_dimension(db, agent_id: str, fix: bool, embedding_cache=None) -> list[dict]:
    if not vector._embedding_client:
        return []
    iso = isolation_where(agent_id=agent_id or None)
    # bug-083: when do_check_health pre-probed the dimension outside the write seam
    # (embedding_cache carries it as "expected_dim"), use that instead of a live
    # probe — a fix=True run executes this check INSIDE transaction(), and an embed
    # here holds the shared write lock across an HTTP round-trip bounded only by the
    # embedding timeout, stalling every other writer (the bug-072 class). A None
    # probe result skips the check, same as a failed live probe.
    if embedding_cache is not None:
        expected_dim = embedding_cache.get("expected_dim")
    else:
        try:
            test_emb = await vector._embedding_client.embed(["test"])
        except Exception as e:
            # bug-354: an unreachable backend is check_embedding_backend's finding,
            # not this one, so the probe alone keeps its silent skip. Everything
            # below reads the database: a failure there is this critical check
            # failing to VERIFY, and it must reach the runner's crashed-check path
            # rather than being spelled the same way as a verified-clean corpus.
            logger.warning("Embedding dimension probe failed: %s", e)
            return []
        expected_dim = len(test_emb[0]) if test_emb and test_emb[0] else None
    if not expected_dim:
        return []
    expected_bytes = expected_dim * 4
    mismatched_mem = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM memories
            WHERE embedding IS NOT NULL AND length(embedding) != ?{iso.and_clause}""",
            (expected_bytes, *iso.params),
        )
    )[0][0]
    mismatched_ep = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM episodes
            WHERE embedding IS NOT NULL AND length(embedding) != ?{iso.and_clause}""",
            (expected_bytes, *iso.params),
        )
    )[0][0]
    mismatched = mismatched_mem + mismatched_ep
    if mismatched == 0:
        return []
    if fix:
        # NULL out mismatched BLOBs so the null_embedding fixer re-embeds them.
        if mismatched_mem > 0:
            await db.execute(
                f"""UPDATE memories SET embedding = NULL, embedding_model = ''
                WHERE embedding IS NOT NULL AND length(embedding) != ?{iso.and_clause}""",
                (expected_bytes, *iso.params),
            )
        if mismatched_ep > 0:
            await db.execute(
                f"""UPDATE episodes SET embedding = NULL, embedding_model = ''
                WHERE embedding IS NOT NULL AND length(embedding) != ?{iso.and_clause}""",
                (expected_bytes, *iso.params),
            )
    return [
        {
            "type": "embedding_dimension_mismatch",
            "count": mismatched,
            "memories": mismatched_mem,
            "episodes": mismatched_ep,
            "expected_dim": expected_dim,
            # Every mismatched row is writable: this fixer NULLs a BLOB
            # rather than rewriting caller data, so it carries no locked = 0
            # guard (bug-098 protects authored content, and a wrong-length
            # vector is not that). The declaration is still required — and
            # `critical` is never de-escalated regardless.
            "repairable": mismatched,
        }
    ]


def _blobs_are_stored() -> bool:
    """bug-182: does this configuration keep a local embedding BLOB per row?

    Reads the module-level copies at call time (so a test patching
    ``checks.STORE_BLOB`` steers this) and defers the rule itself to
    ``config.local_blobs_stored``, which the write gate calls with its own copies.
    """
    return local_blobs_stored(VECTOR_SEARCH_MODE, STORE_BLOB)


def _remote_vector_arm_armed() -> bool:
    """bug-371: is the remote half of the vector arm actually reachable?

    The same predicate the write and read paths gate their remote calls on
    (``memory_handlers`` /index, ``vector._search_vector`` /search): remote mode
    is not enough, the client also needs an HTTP endpoint the service's routes
    derive from. A URL that does not end in /embed names none, so every remote
    call is skipped (bug-669) and this must not report an arm that never runs
    (bug-786). Read at call time so a test patching this module's copy steers it.
    """
    return vector.remote_arm_armed(VECTOR_SEARCH_MODE)


def _null_embedding_severity(null_count: int, total: int, *, blobs_expected: bool = True) -> str:
    if not vector._embedding_client:
        return "info"  # mode=none: NULL is the expected steady state
    if embedding_service.held():
        return "info"  # the user stopped the service, and the vectors follow once they start it
    if not blobs_expected:
        # bug-182: remote search with CPERSONA_STORE_BLOB=false never writes a
        # local BLOB for a memory, so every memory row is NULL *by configuration*.
        # Reading that as a dead embedding pipeline reported a correctly-configured
        # deployment as critical forever — the same "rare is not wrong" mistake
        # bug-009 fixed for the global channel. Episodes pass blobs_expected=True:
        # _prepare_episode_row has no storage gate, so a NULL episode embedding is
        # a real failure in every configuration.
        return "info"
    if total > 0 and null_count / total > NULL_EMBEDDING_CRITICAL_RATIO:
        return "critical"  # pipeline is effectively down
    return "warn"


def _unrepairable_null_hint(*, blobs_expected: bool = True) -> str | None:
    """Why the NULL-embedding repair cannot run, when it cannot.

    ``_reembeddable`` collapses three unrelated situations into ``repairable = 0``,
    and the de-escalation that follows fills in the generic hint for that value:
    every offending row is out of the fixer's reach, locked or shaped so it refuses
    to rewrite it. That is true of the checks it was written for and false of this
    one — here the ROWS are fine and the WRITER is missing. An operator whose import
    embedded nothing was told the rows were locked, which sends them to look at the
    corpus instead of at the configuration that never built a client.

    The de-escalation uses ``setdefault``, so a hint set here survives it.
    Returns None when the repair can run and there is nothing to explain.
    """
    if not blobs_expected:
        return (
            "Nothing to repair: this configuration stores no local memory embeddings, "
            "so a NULL blob is the resting state rather than a backlog"
        )
    if not vector._embedding_client:
        if not config.EMBEDDING_CONFIGURED:
            return (
                "Nothing to repair: there is no embedding backend, so no embeddings are "
                "produced and a NULL blob is the resting state. What is missing for the "
                f"local embedding service: {embedding_service.missing() or 'nothing'}. Once it "
                "is in use the background fill writes the vectors by itself"
            )
        if config.EMBEDDING_MODE == "none":
            return (
                "Nothing to repair: CPERSONA_EMBEDDING_MODE is 'none', so no embeddings "
                "are produced and a NULL blob is the resting state. Set a mode and "
                "restart to start embedding, then re-run with fix to backfill"
            )
        return (
            f"The rows are repairable but there is no writer: CPERSONA_EMBEDDING_MODE is "
            f"{config.EMBEDDING_MODE!r} and no embedding client is installed in this "
            "process, so nothing can produce the missing vectors. Check the embedding "
            "settings and that the backend is reachable, restart CPersona, then re-run "
            "with fix to backfill. The rows themselves are not locked"
        )
    if embedding_service.held():
        return (
            "Nothing to repair now: the user keeps the local embedding service stopped. Once "
            "they start it (`cpersona embedding start`) the background fill writes the vectors by itself"
        )
    return None


def _reembeddable(null_count: int, *, blobs_expected: bool = True) -> int:
    """Rows the NULL-embedding repair would write this run (the `repairable`
    contract). Zero when the repair cannot run at all — no embedding client
    (``mode=none``), or a configuration that stores no local BLOB (bug-182) —
    because in both cases the count is a steady state, not a backlog — nor while the
    user keeps the local embedding service stopped."""
    if not vector._embedding_client or not blobs_expected or embedding_service.held():
        return 0
    return min(null_count, REEMBED_ROW_CAP)


async def probe_embedding_dim() -> tuple[int | None, bool]:
    """One live probe embed, meant to run OUTSIDE the write lock (bug-083).
    do_check_health(fix=True) calls this in the unlocked prefetch phase and passes the
    result through embedding_cache["expected_dim"], so check_embedding_dimension no
    longer holds the shared write lock across an embedding HTTP round-trip. None means
    the probe failed (or no client) — the dimension check then skips, same as a failed
    live probe.

    Returns ``(dimension, reached_backend)``. The two are separate because they are
    separately true (bug-248). This probe embeds the constant ``"test"``, which makes it
    the most cache-warm key in the process, and the client answers a repeated single-text
    embed from its TTL LRU cache without issuing a request. A cached vector still has the
    right *length*, so the dimension is returned and check_embedding_dimension keeps
    working — but it is not evidence the endpoint is up, and reading it as such let a dead
    backend be reported as connected. Only ``reached_backend`` may carry a liveness claim.
    """
    if not vector._embedding_client:
        return None, False
    # bug-274 (same class as the prefetch below): this probe is the ONLY network call the
    # unlocked phase makes when no row needs re-embedding, so a database that is fully
    # embedded and a backend that is down produced silence together. The call reports a
    # dead endpoint by returning nothing rather than by raising, so read the outcome.
    # Failure only, for the reason stated on the prefetch: recovery stays with recall.
    try:
        emb, outcome = await vector._embedding_client.embed_with_outcome(["test"])
    except Exception as exc:
        health.observe_failure(f"dimension probe raised {type(exc).__name__}")
        return None, True
    if outcome.error:
        health.observe_failure(outcome.error, attempted=outcome.attempted)
        return None, outcome.attempted
    return (len(emb[0]) if emb and emb[0] else None), outcome.attempted



async def check_embedding_backend(db, agent_id: str, fix: bool, embedding_cache=None) -> list[dict]:
    """Report what the embedding backend is doing, using state that already exists.

    ``docs/operations.md`` used to warn its readers, in prose, that a green
    ``check_health`` is not evidence the embedding server is up: an unreachable endpoint
    made the dimension check *skip*, and nothing else on this surface watched liveness.
    This turns that warning into a finding.

    No new state machine and no new I/O (both ruled out on this task). The unlocked
    prefetch phase already probes the backend and hands the result over as
    ``embedding_cache["expected_dim"]``; a configured client with no dimension back is a
    backend that did not answer. What was missing was a reader.

    Five states, and the distinction that matters is between the first two:

    - **unreachable** — ``warn``. Configured and not answering. Reads stay correct, so it
      is not ``critical``; it was invisible, which is why it is here.
    - **not probed** — ``info``. Liveness was not tested on this run, for either of two
      reasons the finding names in ``reason``. Under ``fix=False`` this check is handed
      no probe result: the run may still contact the backend (the dimension check embeds
      a probe text, the model check asks for the backend's identity), but none of those
      outcomes is read as liveness here. Under ``fix=True`` the probe can be served from the embedding
      client's cache: it embeds a constant, so it is the most cache-warm key in the
      process, and a cached vector carries the right dimension without a request leaving
      it (bug-248). Reading that number as an answer let a dead backend report as
      connected — this check being answered by the very silence it was built to remove.
      Saying nothing in either case would re-create that silence.
    - **connected** — no finding, the same way every other check reports "nothing wrong".
      Claimed only for a probe that reached the backend, and then it outranks a fault
      latched earlier: the probe is this run's answer, the latch an older one.
    - **held** — ``info``. The user keeps the local embedding service stopped, so nothing
      is wrong and nothing is to be repaired; said because recall ranks by keyword meanwhile.

    **No backend configured is not reported here**, and that is a decision rather than an
    omission. It is the one state that was never confusable with "the server is up" —
    there is no server to be up — so it is not part of the sentence this check exists to
    make true. It is also permanent, and a finding that can never be resolved is the
    crying-wolf cost that teaches an operator to skim past this check. The state already
    has an owner: ``observe_config()`` raises the hint that reaches the user on the
    surface they actually read, and it downgrades there for this same reason (a standing
    condition, not an outage).

    **A server on another machine reached over plain http** is reported beside whichever
    of the states above holds, ``warn``: it is a fault of the same configuration, in what
    the network between the two can read. Unlike an absent backend it is one the operator
    may not know of, and an ``https`` URL ends it.
    """
    if not vector._embedding_client:
        return []
    if embedding_service.held():
        return [
            {
                "type": "embedding_backend_held",
                "status": "held",
                "severity": "info",
                "hint": (
                    "the user keeps the local embedding service stopped, so recall ranks by keyword only; "
                    "`cpersona embedding start` starts it"
                ),
            }
        ]

    in_clear = embedding_service.unencrypted()
    unencrypted = [
        {
            "type": "embedding_backend_unencrypted",
            "status": "unencrypted",
            "severity": "warn",
            "detail": in_clear,
            "hint": (
                "put the server behind https (a reverse proxy) or an encrypted tunnel and change the URL, "
                "unless the network between the two machines is trusted; requests are sent as before either way"
            ),
        }
    ] if in_clear else []

    observed = health.observed_state()
    cache = embedding_cache or {}
    probed = cache.get("expected_dim")
    # bug-248: whether the probe reached the backend, not whether it produced a number.
    # The dimension can come from the client's embed cache, which answers without a
    # request leaving the process; only a call that went out can support "connected".
    reached_backend = bool(cache.get("dim_probe_reached_backend"))

    if probed is None and embedding_cache is not None:
        unreachable = True
    elif embedding_cache is not None and reached_backend:
        # This run's own probe went out and a vector came back: the backend answers now.
        # A fault latched earlier is older evidence than that, and reading it here
        # reported a restarted backend as down on every re-run, so the runbook's
        # "re-run this check to confirm recovery" could never be satisfied.
        unreachable = False
    else:
        # Nothing probed on this run. A fault latched by a recall is still evidence.
        unreachable = health.is_faulted()

    if unreachable:
        # bug-275: "no dimension came back" is not the same fact as "the backend did
        # not answer". A failure that never reached it says nothing about the
        # endpoint, and the repair named below would send the operator to restart a
        # service that was never contacted. The axis is already decided at the
        # observation point, so read it rather than re-deriving it here.
        misconfigured = observed.get("fault_kind") == "misconfigured"
        return [
            *unencrypted,
            {
                "type": "embedding_backend_misconfigured" if misconfigured else "embedding_backend_unreachable",
                "status": "misconfigured" if misconfigured else "unreachable",
                "severity": "warn",
                "evidence": observed["evidence"] or "no detail captured",
                "semantic_recall": "degraded — recall is falling back to keyword/FTS",
                "hint": (
                    "no request reached a backend: CPERSONA_EMBEDDING_MODE is not one of "
                    "none, http, api (http also needs CPERSONA_EMBEDDING_URL, api needs "
                    "CPERSONA_EMBEDDING_API_KEY). Correct it and restart CPersona — the "
                    "embedding server itself is not involved"
                    if misconfigured
                    else "CPersona starts its local embedding service itself and tries again "
                    "by itself; re-run this check in a minute to confirm recovery"
                    if embedding_service.mode() == embedding_service.LOCAL
                    else "the configured embedding backend did not answer; restart or "
                    "reconfigure it, then re-run this check to confirm recovery"
                ),
            }
        ]

    if embedding_cache is None or not reached_backend:
        # bug-248: two ways for liveness to go untested, and the third state already
        # existed for exactly this. Under fix=False no probe result is handed in. Under
        # fix=True the call can be served from the client's embed cache, which returns
        # the right dimension without reaching the endpoint — that used to fall through
        # to "connected", so the check built to remove this silence was answered by it.
        from_cache = embedding_cache is not None
        return [
            *unencrypted,
            {
                "type": "embedding_backend_not_probed",
                "status": "not_probed",
                "last_observed": observed["state"],
                "reason": "served_from_cache" if from_cache else "no_probe_on_this_run",
                "hint": (
                    (
                        "the dimension probe was answered from the embedding client's "
                        "cache, so no request reached the backend on this run; re-run "
                        "once the cache entry expires to test liveness"
                    )
                    if from_cache
                    else (
                        "liveness is not judged on a report-only run — only a fix=true "
                        "run reads its probe as liveness evidence. "
                        "A finding-free result here is not evidence the backend is up"
                    )
                ),
            }
        ]

    return unencrypted


async def prefetch_null_embeddings(
    db, agent_id: str = "", *, caps: dict[str, int] | None = None, backend_answered: bool = False
) -> dict:
    """Pre-compute embeddings for NULL-embedding memory/episode rows OUTSIDE any write
    lock (bug-072). do_check_health calls this before taking the shared write lock so the
    batched embedding HTTP calls do not stall every other writer — do_store, the queue
    drain, import/merge — for the whole re-embed duration. Returns
    {"memories": {id: (text, blob)}, "episodes": {id: (text, blob)}, "label": str}; the
    text the blob was computed from rides along so the write path can refuse to attach it
    to changed content (bug-077), and ``label`` is the ``embedding_model`` the blobs are
    written with. Empty tables and no label when there is no embedding client (the fix
    loop then no-ops just as before).

    ``caps`` maps a table to the most rows to embed from it; a table it leaves out is
    not read at all. None is both tables at REEMBED_ROW_CAP. do_check_health uses it to
    embed only the tables whose null-embedding check the caller selected, and to keep
    its second pass inside what is left of the per-run cap.

    ``backend_answered`` says a probe on this same run reached the backend and got a
    vector back. A latched fault is then older evidence than that probe, and skipping
    on it would leave a restarted backend's NULL rows unrepaired by the very run that
    just watched it answer."""
    out: dict = {"memories": {}, "episodes": {}}
    if not vector._embedding_client:
        return out
    # bug-129: do not re-probe a backend already latched as faulted by recall.
    if (health.is_faulted() and not backend_answered) or embedding_service.held():
        return out
    if caps is None:
        caps = {"memories": REEMBED_ROW_CAP, "episodes": REEMBED_ROW_CAP}
    if not any(n > 0 for n in caps.values()):
        # Nothing to embed, so not even the label lookup goes out.
        return out
    # The label the blobs below are written with, learned before they are computed
    # and applied with them under the lock (no network there).
    out["label"] = await generation.record_label()
    iso = isolation_where(agent_id=agent_id or None)
    tables = [(t, col) for t, col in (("memories", "content"), ("episodes", "summary")) if caps.get(t, 0) > 0]
    if not _blobs_are_stored():
        # bug-182: a memory BLOB is not written in this configuration, so nothing
        # downstream may apply one — computing them is one embed round-trip per
        # NULL row (up to REEMBED_ROW_CAP) burned on every fix run. Episodes stay: they carry
        # a BLOB regardless of the storage policy.
        tables = [t for t in tables if t[0] != "memories"]
    for table, text_col in tables:
        rows = await db.execute_fetchall(
            f"SELECT id, {text_col} FROM {table} WHERE embedding IS NULL{iso.and_clause} LIMIT ?", (*iso.params, caps[table])
        )
        for chunk in batches(rows, lambda row: row[1], EMBED_BATCH_SIZE, EMBED_BATCH_CHARS):
            # bug-274: bug-129 wired this loop to feed the health breaker, and that fix was
            # recorded as done. It never fired on the failure that matters most. The call
            # it watched reports an unreachable endpoint by returning no embeddings, not
            # by raising, so the `except` below stayed dead on that path, the loop that
            # follows fell through on an empty sequence, and a re-embed pass that did no
            # work reported success. Reading the outcome the call now carries is what
            # makes the failure legible here.
            #
            # Only failures are reported. Recovery stays on the recall path's embed
            # success, which is the asymmetry bug-129 already chose: clearing the state
            # from here would let a maintenance run erase a fault a user's recall had just
            # latched, along with the record of which sessions had been told about it.
            failure: str | None = None
            embeddings = None
            try:
                embeddings, outcome = await vector.call_embed_with_outcome(
                    vector._embedding_client, [text for _, text in chunk], input_type="document"
                )
                # `error` is set for a failed request and for a misconfigured mode, and is
                # absent when there is simply no backend to call — which is a standing
                # condition reported by observe_config(), not a fault to promote here.
                failure = outcome.error
            except Exception as exc:
                # Transport failure arrives through the outcome above, so reaching here
                # means something outside that contract broke. Name the exception type:
                # this string is the `evidence` slot of the advisory a user reads, and the
                # constant that used to sit here said nothing about what went wrong.
                failure = f"prefetch embed raised {type(exc).__name__}"
            if failure:
                health.observe_failure(failure)
                if health.is_faulted():
                    return out
                continue
            for (row_id, text), embedding in zip(chunk, embeddings or []):
                blob = vector.pack_for_storage(embedding)
                if blob is not None:
                    out[table][row_id] = (text, blob)
    return out


async def apply_embedding_cache(db, embedding_cache) -> int:
    """Write pre-computed embeddings onto rows that are STILL NULL and whose text is
    unchanged since prefetch. Meant to run under the write lock but does no network I/O.
    The `AND {text_col} = ?` predicate is the bug-077 guard: prefetch ran unlocked, so a
    raced writer (do_update_memory on embed failure) or a sibling fixer in the same run
    (memory_annotation / discord_mention / oversized_content rewrite content and NULL the
    embedding) may have changed the text after the blob was computed — attaching the old
    text's vector to the new text would silently desync content and embedding (the
    bug-028 coherence class). A mismatch simply leaves the row NULL for the next
    unlocked pass. Returns the number of rows updated."""
    applied = 0
    label = (embedding_cache or {}).get("label", "")
    for table, text_col in (("memories", "content"), ("episodes", "summary")):
        for row_id, (text, blob) in (embedding_cache or {}).get(table, {}).items():
            cur = await db.execute(
                f"UPDATE {table} SET embedding = ?, embedding_model = ?"
                f" WHERE id = ? AND embedding IS NULL AND {text_col} = ?",
                (blob, label, row_id, text),
            )
            if getattr(cur, "rowcount", 0) == 1:
                applied += 1
    return applied


async def _reembed_null_rows(db, table: str, text_col: str, iso, embedding_cache) -> int:
    """Fill NULL embeddings for one table, preferring a pre-computed blob from
    embedding_cache (bug-072) so the HTTP round-trips happened outside the write lock.

    bug-077: a cache hit is applied with `AND {text_col} = ?` so a blob computed from
    stale text (the row's content changed between the unlocked prefetch and this locked
    write) is never attached to the new content.
    bug-083: when a cache dict is present (the locked do_check_health path) a cache miss
    does NOT fall back to a live embed — that would hold the shared write lock across an
    HTTP round-trip, the exact stall bug-072 removed. The row stays NULL and is repaired
    by do_check_health's second unlocked pass. An embedding_cache of None (direct calls /
    tests, no lock held) keeps the live path."""
    cache = (embedding_cache or {}).get(table, {})
    cached_label = (embedding_cache or {}).get("label", "")
    rows = await db.execute_fetchall(
        f"SELECT id, {text_col} FROM {table} WHERE embedding IS NULL{iso.and_clause} LIMIT ?", (*iso.params, REEMBED_ROW_CAP)
    )
    re_embedded = 0
    for row_id, text in rows:
        try:
            cached = cache.get(row_id)
            if cached is not None:
                cached_text, blob = cached
                if cached_text != text:
                    continue  # bug-077: stale prefetch — leave NULL for the next pass
                label = cached_label
            elif embedding_cache is not None:
                continue  # bug-083: no live embeds while the write lock is held
            else:
                label = await generation.record_label()
                emb = await vector.call_embed(vector._embedding_client, [text], input_type="document")
                blob = vector.pack_for_storage(emb[0]) if emb else None
            if blob is not None:
                cur = await db.execute(
                    f"UPDATE {table} SET embedding = ?, embedding_model = ?"
                    f" WHERE id = ? AND embedding IS NULL AND {text_col} = ?",
                    (blob, label, row_id, text),
                )
                if getattr(cur, "rowcount", 0) == 1:
                    re_embedded += 1
        except Exception as e:
            # bug-379: still per-row and still non-fatal -- one unembeddable row
            # must not abort the pass over the others -- but no longer silent.
            # The caller reports the count; this says which row and why.
            logger.warning("re-embed failed for %s id=%s: %s", table, row_id, e)
    return re_embedded


# Distinct labels one embedding_model finding names, most rows first. The count it
# reports is the whole of it; the sample is for reading, and a migration has one or
# two labels behind it, not dozens.
EMBEDDING_MODEL_LABEL_SAMPLE = 5


async def check_embedding_model(db, agent_id: str, fix: bool) -> list[dict]:
    """Report stored vectors labelled with another model than the one embedding now.

    ``docs/getting-started.md`` said a swap to a different model of the same width is
    undetectable: the old vectors keep the expected length, so nothing about them
    differs. Each vector now carries the label of what wrote it (schema v18), and a
    backend can name itself -- CEmbedding's ``/capabilities``, or the model the
    ``api`` transport sends -- so the rows written under another model can be counted.

    ``info``, and standing: a migration leaves old rows behind for as long as their
    re-embedding takes, which is a condition to watch rather than an outage to
    escalate. Not repairable here: the repair is re-embedding, paced so it does not
    starve other recalls, and one check run is not that.

    Judges nothing when there is no current identity to compare with (the
    identity is learned before the run, outside the write lock, so this reads it
    without a request). Nothing under ``off``. An empty label is unknown, never a
    mismatch, and a row without a vector has nothing to label.
    """
    if config.EMBEDDING_MODEL_MODE == "off":
        return []
    accepted = generation.accepted_labels()
    iso = isolation_where(agent_id=agent_id or None)
    per_table: dict[str, int] = {}
    labels: dict[str, int] = {}
    if accepted is None:
        for table in ("memories", "episodes"):
            rows = await db.execute_fetchall(
                f"SELECT embedding_model, COUNT(*) FROM {table} WHERE embedding IS NOT NULL"
                f" AND embedding_model LIKE '%+asym:%'{iso.and_clause} GROUP BY embedding_model",
                iso.params,
            )
            matched = [(label, n) for label, n in rows if generation.has_asymmetric_tag(label)]
            per_table[table] = sum(n for _, n in matched)
            for label, n in matched:
                labels[label] = labels.get(label, 0) + n
    else:
        label_in = ",".join("?" * len(accepted))
        for table in ("memories", "episodes"):
            rows = await db.execute_fetchall(
                f"SELECT embedding_model, COUNT(*) FROM {table} WHERE embedding IS NOT NULL"
                f" AND embedding_model NOT IN ({label_in}){iso.and_clause} GROUP BY embedding_model",
                (*accepted, *iso.params),
            )
            per_table[table] = sum(n for _, n in rows)
            for label, n in rows:
                labels[label] = labels.get(label, 0) + n
    total = sum(per_table.values())
    if total == 0:
        return []
    reject = config.EMBEDDING_MODEL_MODE == "reject"
    return [
        {
            "type": "embedding_model_mismatch",
            "count": total,
            "memories": per_table["memories"],
            "episodes": per_table["episodes"],
            "current": generation.current_identity(),
            "labels": [
                {"label": label, "count": n}
                for label, n in sorted(labels.items(), key=lambda kv: (-kv[1], kv[0]))[:EMBEDDING_MODEL_LABEL_SAMPLE]
            ],
            "mode": config.EMBEDDING_MODEL_MODE,
            "recall": (
                "not compared with the query: the rows are found only by keyword, "
                "and score without a vector vote"
                if reject
                else "still compared with the query as if the current model had written them"
            ),
            "hint": (
                "re-embed these rows to bring them under the current model"
                if reject
                else "re-embed these rows to bring them under the current model; "
                "CPERSONA_EMBEDDING_MODEL_MODE=reject stops comparing them meanwhile"
            ),
        }
    ]


async def null_embedding_count(db, table: str, agent_id: str) -> int:
    """Rows of ``table`` (memories or episodes) without a vector, in the agent's scope.

    What a NULL-embedding repair reports as ``remaining`` once it has run: counted
    again rather than derived as ``count - re_embedded`` (the bug-139 rule), because a
    row the repair could not write, one another writer cleared meanwhile, and one past
    the per-run cap all stay NULL, and only a fresh count says so whichever it is.
    """
    iso = isolation_where(agent_id=agent_id or None)
    rows = await db.execute_fetchall(
        f"SELECT COUNT(*) FROM {table} WHERE embedding IS NULL{iso.and_clause}", iso.params
    )
    return rows[0][0]


async def check_null_embedding(db, agent_id: str, fix: bool, embedding_cache=None) -> list[dict]:
    iso = isolation_where(agent_id=agent_id or None)
    null_count = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM memories WHERE embedding IS NULL{iso.and_clause}", iso.params
        )
    )[0][0]
    if null_count == 0:
        return []
    total = (
        await db.execute_fetchall(f"SELECT COUNT(*) FROM memories WHERE 1=1{iso.and_clause}", iso.params)
    )[0][0]
    blobs_expected = _blobs_are_stored()
    issue = {
        "type": "null_embedding",
        "count": null_count,
        "severity": _null_embedding_severity(null_count, total, blobs_expected=blobs_expected),
        # Bounded by the fixer's own per-run reach, not by the finding: a corpus
        # with 5,000 NULL rows is repaired 500 at a time, and claiming 5,000 here
        # would describe work this run will not do.
        "repairable": _reembeddable(null_count, blobs_expected=blobs_expected),
    }
    hint = _unrepairable_null_hint(blobs_expected=blobs_expected)
    if hint:
        issue["hint"] = hint
    if not blobs_expected:
        # bug-182: say why the repair does not run, so a NULL count that is never
        # going down reads as policy rather than as a fixer that keeps failing.
        issue["repair"] = "skipped: this configuration stores no local memory embeddings"
    elif fix and vector._embedding_client:
        # bug-379: reported whether or not it is positive. Omitting the zero made a
        # repair that could not write byte-identical to a run that never attempted
        # one, so an operator could not tell a failing fixer from a corpus that
        # needed no repair. Under fix the key is the repair's outcome, and zero is
        # an outcome; without fix it stays absent, which is what says "not attempted".
        issue["re_embedded"] = await _reembed_null_rows(
            db, "memories", "content", iso, embedding_cache
        )
        # More than one run's cap, or rows the repair could not write: the count a
        # caller needs to tell a repair that converged from one that has more to do.
        issue["remaining"] = await null_embedding_count(db, "memories", agent_id)
    return [issue]


async def check_null_episode_embedding(db, agent_id: str, fix: bool, embedding_cache=None) -> list[dict]:
    iso = isolation_where(agent_id=agent_id or None)
    null_count = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM episodes WHERE embedding IS NULL{iso.and_clause}", iso.params
        )
    )[0][0]
    if null_count == 0:
        return []
    total = (
        await db.execute_fetchall(f"SELECT COUNT(*) FROM episodes WHERE 1=1{iso.and_clause}", iso.params)
    )[0][0]
    issue = {
        "type": "null_episode_embedding",
        "count": null_count,
        "severity": _null_embedding_severity(null_count, total),
        # blobs_expected=True: _prepare_episode_row has no storage gate, so an
        # episode carries a BLOB in every configuration (bug-182).
        "repairable": _reembeddable(null_count),
    }
    hint = _unrepairable_null_hint()
    if hint:
        issue["hint"] = hint
    if fix and vector._embedding_client:
        # bug-379: same as the memories twin above -- zero is an outcome under fix.
        issue["re_embedded"] = await _reembed_null_rows(
            db, "episodes", "summary", iso, embedding_cache
        )
        issue["remaining"] = await null_embedding_count(db, "episodes", agent_id)
    return [issue]


def _is_lock_error(exc: sqlite3.OperationalError) -> bool:
    """Whether `exc` is another connection holding the lock, not a statement failure.

    bug-816: the integrity-check statement takes the write lock, so a writer in
    another process makes it fail with "database is locked". That is a probe that
    did not run, never a build without the command; it propagates, and the runner
    reports the check as crashed instead of the table as healthy.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return "locked" in str(exc)


async def check_fts_integrity(db, agent_id: str, fix: bool) -> list[dict]:
    """Content-level FTS5 index verification via the ``integrity-check`` command.

    With the external-content flag (rank=1) this catches both ghost index rows
    and rows whose *indexed text* no longer matches the content table — the
    bug-008 failure class. It supersedes the pre-v2.4.37 row-count comparison,
    which was structurally blind here: on an external-content FTS5 table
    ``COUNT(*)`` proxies to the content table, so the two counts could never
    differ (verified empirically). A build without the enhanced form falls back
    to the internal-only structural check. Fix rebuilds the index and re-verifies.

    On older SQLite this is the only health check that sees FTS5 damage. The
    enhanced form ran, and reported overwritten index blocks, content rewritten
    or deleted behind the index and rows never indexed, on 3.34.1, 3.40.1
    (Debian 12's), 3.46.1 and 3.50.4. PRAGMA quick_check reported none of the
    four on 3.34.1 or 3.40.1, and only the overwritten blocks on the later two.
    """
    if not FTS_ENABLED:
        return []

    async def _release_probe_transaction():
        """End the transaction the integrity-check statement implicitly opened.

        bug-314: the command is spelled as an INSERT, so sqlite3 classifies it as
        DML and BEGINs before it — on the read seam that takes the database's
        write lock. ``connection()`` only ends that transaction when its scope
        exits, i.e. at the end of the whole health run, so a report-only run made
        concurrent writers wait out busy_timeout and fail with "database is
        locked" while itself reporting healthy. The probe writes nothing, so what
        is rolled back here is empty. Only when ``fix`` is False: under ``fix``
        this runs inside ``transaction()``, which owns the boundary and is
        holding the repairs made before this check.
        """
        if fix:
            return
        await release_read_probe_transaction(db)

    issues: list[dict] = []
    for table, fts in (("memories", "memories_fts"), ("episodes", "episodes_fts")):
        rebuild = f"INSERT INTO {fts}({fts}) VALUES('rebuild')"
        corrupt = False
        # bug-326: absent is not the same as unsupported, and both integrity
        # statements raise OperationalError for either — so the fallback ladder
        # below read a dropped index table as a build without the command and
        # skipped it. SQLite keeps the triggers, whose bodies merely reference
        # the table, so nothing else noticed; the next keyword recall met the
        # missing table on its join. Ask sqlite_master first, where the two
        # states are distinguishable, and let the ladder keep the silent skip
        # for the one it was written for.
        present = await db.execute_fetchall(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (fts,)
        )
        missing = not present
        if missing:
            corrupt = True
        else:
            try:
                await db.execute(f"INSERT INTO {fts}({fts}, rank) VALUES('integrity-check', 1)")
            except sqlite3.OperationalError as exc:
                if _is_lock_error(exc):
                    await _release_probe_transaction()
                    raise
                # Enhanced (external-content) form unsupported — structural check only.
                try:
                    await db.execute(f"INSERT INTO {fts}({fts}) VALUES('integrity-check')")
                except sqlite3.OperationalError as exc2:
                    await _release_probe_transaction()
                    if _is_lock_error(exc2):
                        raise
                    continue  # the command itself is unavailable on this build
                except sqlite3.DatabaseError:
                    corrupt = True
            except sqlite3.DatabaseError:
                corrupt = True
            await _release_probe_transaction()
        if not corrupt:
            continue
        # Object-scoped, not row-scoped: the repair is one whole-index rebuild,
        # always attempted, with no locked subset to fall short of. 1 = "there is
        # an action" (whether it succeeds is reported separately as `fixed`).
        issue = {
            "type": "fts_integrity_failure",
            "table": table,
            "severity": "critical",
            "repairable": 1,
        }
        if fix:
            if missing:
                # Recreate before rebuilding: the rebuild command needs the table
                # to exist. One statement, not executescript(FTS_SQL) — this runs
                # inside the fix run's transaction, which executescript would
                # commit out from under (see FTS_TABLE_SQL in database.py).
                await db.execute(FTS_TABLE_SQL[fts])
            await db.execute(rebuild)
            # bug-069: mirror the detection fallback ladder. A build without the enhanced
            # rank=1 verify raises OperationalError for it; without this
            # fallback it was caught as corruption below, falsely reporting fixed:False even
            # though the rebuild succeeded. Try enhanced → structural; only a genuine
            # DatabaseError (real corruption after rebuild) marks it unfixed.
            try:
                await db.execute(f"INSERT INTO {fts}({fts}, rank) VALUES('integrity-check', 1)")
                issue["fixed"] = True
            except sqlite3.OperationalError:
                try:
                    await db.execute(f"INSERT INTO {fts}({fts}) VALUES('integrity-check')")
                    issue["fixed"] = True
                except sqlite3.DatabaseError:
                    issue["fixed"] = False
            except sqlite3.DatabaseError:
                issue["fixed"] = False
        issues.append(issue)
    return issues


async def check_schema_version(db, agent_id: str, fix: bool) -> list[dict]:
    # bug-355: no guard here on purpose. A database whose version cannot be read
    # -- the shape the report-only maintenance path meets, since it skips boot
    # migrations -- is exactly the state this critical check exists to name, and
    # swallowing the error spelled it the same way as a current schema. The
    # runner turns what escapes into a crashed-check finding.
    db_version = (await db.execute_fetchall("SELECT MAX(version) FROM schema_version"))[0][0]
    if db_version == SCHEMA_VERSION:
        return []
    return [
        {
            "type": "schema_version_mismatch",
            "db_version": db_version,
            "expected": SCHEMA_VERSION,
        }
    ]


# Canonical definitions of load-bearing schema objects, compared against
# sqlite_master after token normalization. The golden-DDL test pins these to
# what database.py actually creates, so the two definitions cannot drift.
# critical = losing the object silently breaks a data guarantee (dedup
# uniqueness, FTS sync); warn = performance/scoping index only.
_EXPECTED_OBJECTS: dict[str, dict] = {
    "idx_memories_dedup_content": {
        "kind": "index",
        "severity": "critical",
        "sql": "CREATE UNIQUE INDEX idx_memories_dedup_content "
        "ON memories(agent_id, project_id, channel, content)",
    },
    "idx_memories_dedup_msg_id": {
        "kind": "index",
        "severity": "critical",
        "sql": "CREATE UNIQUE INDEX idx_memories_dedup_msg_id "
        "ON memories(agent_id, project_id, msg_id) WHERE msg_id != ''",
    },
    "memories_fts_ai": {
        "kind": "trigger",
        "severity": "critical",
        "fts": True,
        "sql": "CREATE TRIGGER memories_fts_ai AFTER INSERT ON memories BEGIN "
        "INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END",
    },
    "memories_fts_ad": {
        "kind": "trigger",
        "severity": "critical",
        "fts": True,
        "sql": "CREATE TRIGGER memories_fts_ad AFTER DELETE ON memories BEGIN "
        "INSERT INTO memories_fts(memories_fts, rowid, content) "
        "VALUES ('delete', old.id, old.content); END",
    },
    "memories_fts_au": {
        "kind": "trigger",
        "severity": "critical",
        "fts": True,
        "sql": "CREATE TRIGGER memories_fts_au AFTER UPDATE OF content ON memories "
        "WHEN old.content <> new.content BEGIN "
        "INSERT INTO memories_fts(memories_fts, rowid, content) "
        "VALUES ('delete', old.id, old.content); "
        "INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content); END",
    },
    "episodes_ai": {
        "kind": "trigger",
        "severity": "critical",
        "fts": True,
        "sql": "CREATE TRIGGER episodes_ai AFTER INSERT ON episodes BEGIN "
        "INSERT INTO episodes_fts(rowid, summary, keywords) "
        "VALUES (new.id, new.summary, new.keywords); END",
    },
    "episodes_ad": {
        "kind": "trigger",
        "severity": "critical",
        "fts": True,
        "sql": "CREATE TRIGGER episodes_ad AFTER DELETE ON episodes BEGIN "
        "INSERT INTO episodes_fts(episodes_fts, rowid, summary, keywords) "
        "VALUES ('delete', old.id, old.summary, old.keywords); END",
    },
    "episodes_au": {
        "kind": "trigger",
        "severity": "critical",
        "fts": True,
        "sql": "CREATE TRIGGER episodes_au AFTER UPDATE OF summary, keywords ON episodes "
        "WHEN old.summary <> new.summary OR old.keywords <> new.keywords BEGIN "
        "INSERT INTO episodes_fts(episodes_fts, rowid, summary, keywords) "
        "VALUES ('delete', old.id, old.summary, old.keywords); "
        "INSERT INTO episodes_fts(rowid, summary, keywords) "
        "VALUES (new.id, new.summary, new.keywords); END",
    },
    # v14 (see RECORD_NODES_SQL in database.py). Critical: without one of these a
    # delete or a text change leaves nodes that quote spans of a record that no
    # longer exists, or no longer says that. Not FTS-gated — nodes exist whether
    # or not the keyword index does.
    "record_nodes_memories_ad": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_nodes_memories_ad AFTER DELETE ON memories BEGIN "
        "DELETE FROM record_nodes WHERE parent_kind = 'mem' AND parent_id = old.id; END",
    },
    "record_nodes_memories_au": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_nodes_memories_au AFTER UPDATE OF content ON memories "
        "WHEN old.content <> new.content BEGIN "
        "DELETE FROM record_nodes WHERE parent_kind = 'mem' AND parent_id = old.id; END",
    },
    "record_nodes_episodes_ad": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_nodes_episodes_ad AFTER DELETE ON episodes BEGIN "
        "DELETE FROM record_nodes WHERE parent_kind = 'ep' AND parent_id = old.id; END",
    },
    "record_nodes_episodes_au": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_nodes_episodes_au AFTER UPDATE OF summary ON episodes "
        "WHEN old.summary <> new.summary BEGIN "
        "DELETE FROM record_nodes WHERE parent_kind = 'ep' AND parent_id = old.id; END",
    },
    # v16 (see RECORD_BLOCKS_SQL in database.py). Critical for the reason the
    # node triggers are — a delete or a rewrite would leave blocks quoting spans
    # of a record that no longer says that — plus one the node table does not
    # have: the axis triggers keep the isolation copies on the row true to their
    # parent. Blocks are read by a retrieval path, so a stale axis offers a row
    # to the wrong bucket's coarse pass; the hydrate then drops it, and the
    # result is a recall loss that looks like an empty answer rather than an
    # error. The axis triggers UPDATE rather than DELETE on purpose: a retag
    # leaves the text alone, so the vectors stay valid.
    "record_blocks_memories_ad": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_blocks_memories_ad AFTER DELETE ON memories BEGIN "
        "DELETE FROM record_blocks WHERE parent_kind = 'mem' AND parent_id = old.id; END",
    },
    "record_blocks_memories_au": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_blocks_memories_au AFTER UPDATE OF content ON memories "
        "WHEN old.content <> new.content BEGIN "
        "DELETE FROM record_blocks WHERE parent_kind = 'mem' AND parent_id = old.id; END",
    },
    "record_blocks_memories_ax": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_blocks_memories_ax "
        "AFTER UPDATE OF agent_id, project_id, channel ON memories "
        "WHEN old.agent_id <> new.agent_id OR old.project_id <> new.project_id "
        "OR old.channel <> new.channel BEGIN "
        "UPDATE record_blocks "
        "SET agent_id = new.agent_id, project_id = new.project_id, channel = new.channel "
        "WHERE parent_kind = 'mem' AND parent_id = old.id; END",
    },
    "record_blocks_episodes_ad": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_blocks_episodes_ad AFTER DELETE ON episodes BEGIN "
        "DELETE FROM record_blocks WHERE parent_kind = 'ep' AND parent_id = old.id; END",
    },
    "record_blocks_episodes_au": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_blocks_episodes_au AFTER UPDATE OF summary ON episodes "
        "WHEN old.summary <> new.summary BEGIN "
        "DELETE FROM record_blocks WHERE parent_kind = 'ep' AND parent_id = old.id; END",
    },
    "record_blocks_episodes_ax": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_blocks_episodes_ax "
        "AFTER UPDATE OF agent_id, project_id, channel ON episodes "
        "WHEN old.agent_id <> new.agent_id OR old.project_id <> new.project_id "
        "OR old.channel <> new.channel BEGIN "
        "UPDATE record_blocks "
        "SET agent_id = new.agent_id, project_id = new.project_id, channel = new.channel "
        "WHERE parent_kind = 'ep' AND parent_id = old.id; END",
    },
    # v17 (see RECORD_BLOCK_VECTORS_SQL in database.py). Critical: without it a
    # rewritten record's new blocks would be re-ranked by the vectors of the old
    # ones, which describe text the record no longer holds.
    "record_block_vectors_ad": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER record_block_vectors_ad AFTER DELETE ON record_blocks BEGIN "
        "DELETE FROM record_block_vectors "
        "WHERE parent_kind = old.parent_kind AND parent_id = old.parent_id "
        "AND block_index = old.block_index; END",
    },
    "idx_record_blocks_axes": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_record_blocks_axes "
        "ON record_blocks(agent_id, project_id, channel)",
    },
    # v19 (see BLOCK_LOG_SQL in database.py). Warn, not critical: a block index
    # file is not built while one of these is missing or different
    # (block_index.build_block_index compares them with these definitions), and
    # a file built before one was dropped is refused because the schema changed,
    # so a missing trigger costs a recall the file's speed and never its answer.
    "record_block_log_ai": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER record_block_log_ai AFTER INSERT ON record_blocks "
        "WHEN (SELECT logging FROM block_log_clock WHERE id = 0) = 1 BEGIN "
        "UPDATE block_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_block_changes (seq, parent_kind, parent_id) "
        "VALUES ((SELECT head FROM block_log_clock WHERE id = 0), new.parent_kind, new.parent_id); END",
    },
    "record_block_log_ad": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER record_block_log_ad AFTER DELETE ON record_blocks "
        "WHEN (SELECT logging FROM block_log_clock WHERE id = 0) = 1 BEGIN "
        "UPDATE block_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_block_changes (seq, parent_kind, parent_id) "
        "VALUES ((SELECT head FROM block_log_clock WHERE id = 0), old.parent_kind, old.parent_id); END",
    },
    "record_block_log_au": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER record_block_log_au AFTER UPDATE ON record_blocks "
        "WHEN (SELECT logging FROM block_log_clock WHERE id = 0) = 1 BEGIN "
        "UPDATE block_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_block_changes (seq, parent_kind, parent_id) "
        "VALUES ((SELECT head FROM block_log_clock WHERE id = 0), old.parent_kind, old.parent_id); END",
    },
    "record_block_log_ak": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER record_block_log_ak AFTER UPDATE OF parent_kind, parent_id ON record_blocks "
        "WHEN (SELECT logging FROM block_log_clock WHERE id = 0) = 1 "
        "AND (new.parent_kind IS NOT old.parent_kind OR new.parent_id IS NOT old.parent_id) BEGIN "
        "UPDATE block_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_block_changes (seq, parent_kind, parent_id) "
        "VALUES ((SELECT head FROM block_log_clock WHERE id = 0), new.parent_kind, new.parent_id); END",
    },
    # v20 (see VECTOR_LOG_SQL in database.py). Warn, not critical, for the reason
    # the block log's are: a vector index file is not built while one of these is
    # missing or different (vector_index.log_position compares them with these
    # definitions), and a file built before one was dropped is refused because the
    # schema changed, so a missing trigger costs a query the file's speed and never
    # its answer.
    "memories_vector_log_au": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER memories_vector_log_au "
        "AFTER UPDATE OF embedding, agent_id, project_id, channel, source, timestamp, created_at ON memories "
        "WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 "
        "AND (new.embedding IS NOT old.embedding OR new.agent_id IS NOT old.agent_id "
        "OR new.project_id IS NOT old.project_id OR new.channel IS NOT old.channel "
        "OR new.source IS NOT old.source OR new.timestamp IS NOT old.timestamp "
        "OR new.created_at IS NOT old.created_at) BEGIN "
        "UPDATE vector_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_vector_changes (seq, kind, record_id) "
        "VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'mem', old.id); END",
    },
    "memories_vector_log_ak": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER memories_vector_log_ak AFTER UPDATE OF id ON memories "
        "WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 AND new.id IS NOT old.id BEGIN "
        "UPDATE vector_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_vector_changes (seq, kind, record_id) "
        "VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'mem', old.id); "
        "UPDATE vector_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_vector_changes (seq, kind, record_id) "
        "VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'mem', new.id); END",
    },
    "memories_vector_log_ad": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER memories_vector_log_ad AFTER DELETE ON memories "
        "WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 BEGIN "
        "UPDATE vector_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_vector_changes (seq, kind, record_id) "
        "VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'mem', old.id); END",
    },
    "episodes_vector_log_au": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER episodes_vector_log_au "
        "AFTER UPDATE OF embedding, agent_id, project_id, channel, created_at ON episodes "
        "WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 "
        "AND (new.embedding IS NOT old.embedding OR new.agent_id IS NOT old.agent_id "
        "OR new.project_id IS NOT old.project_id OR new.channel IS NOT old.channel "
        "OR new.created_at IS NOT old.created_at) BEGIN "
        "UPDATE vector_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_vector_changes (seq, kind, record_id) "
        "VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'ep', old.id); END",
    },
    "episodes_vector_log_ak": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER episodes_vector_log_ak AFTER UPDATE OF id ON episodes "
        "WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 AND new.id IS NOT old.id BEGIN "
        "UPDATE vector_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_vector_changes (seq, kind, record_id) "
        "VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'ep', old.id); "
        "UPDATE vector_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_vector_changes (seq, kind, record_id) "
        "VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'ep', new.id); END",
    },
    "episodes_vector_log_ad": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER episodes_vector_log_ad AFTER DELETE ON episodes "
        "WHEN (SELECT logging FROM vector_log_clock WHERE id = 0) = 1 BEGIN "
        "UPDATE vector_log_clock SET head = head + 1 WHERE id = 0; "
        "INSERT INTO record_vector_changes (seq, kind, record_id) "
        "VALUES ((SELECT head FROM vector_log_clock WHERE id = 0), 'ep', old.id); END",
    },
    # v15 (see ASSOCIATIONS_SQL in database.py). Critical: without one of these
    # a deleted entity or record leaves aliases, mentions and relations that
    # point at rows which no longer exist (design invariant 8), and a walk
    # would follow them to nothing.
    "associations_entities_ad": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER associations_entities_ad AFTER DELETE ON entities BEGIN "
        "DELETE FROM entity_aliases WHERE entity_id = old.id; "
        "DELETE FROM entity_mentions WHERE entity_id = old.id; "
        "DELETE FROM relations WHERE (subject_kind = 'entity' AND subject_id = old.id) "
        "OR (object_kind = 'entity' AND object_id = old.id); END",
    },
    "associations_memories_ad": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER associations_memories_ad AFTER DELETE ON memories BEGIN "
        "DELETE FROM entity_mentions WHERE ref = 'mem:' || old.id; "
        "DELETE FROM relations WHERE (subject_kind = 'mem' AND subject_id = old.id) "
        "OR (object_kind = 'mem' AND object_id = old.id) "
        "OR anchor_ref = 'mem:' || old.id; END",
    },
    "associations_episodes_ad": {
        "kind": "trigger",
        "severity": "critical",
        "sql": "CREATE TRIGGER associations_episodes_ad AFTER DELETE ON episodes BEGIN "
        "DELETE FROM entity_mentions WHERE ref = 'ep:' || old.id; "
        "DELETE FROM relations WHERE (subject_kind = 'ep' AND subject_id = old.id) "
        "OR (object_kind = 'ep' AND object_id = old.id) "
        "OR anchor_ref = 'ep:' || old.id; END",
    },
    # v21 (see FOLDERS_SQL in database.py). Warn, not critical: a membership left
    # behind by a missing trigger names a record or folder that is gone, which no
    # search reads (folders never narrow) and folder_integrity removes.
    "folders_memories_ad": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER folders_memories_ad AFTER DELETE ON memories BEGIN "
        "DELETE FROM folder_members WHERE ref = 'mem:' || old.id; END",
    },
    "folders_episodes_ad": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER folders_episodes_ad AFTER DELETE ON episodes BEGIN "
        "DELETE FROM folder_members WHERE ref = 'ep:' || old.id; END",
    },
    "folders_folders_ad": {
        "kind": "trigger",
        "severity": "warn",
        "sql": "CREATE TRIGGER folders_folders_ad AFTER DELETE ON folders BEGIN "
        "DELETE FROM folder_members WHERE folder_id = old.id; END",
    },
    "idx_folder_members_folder": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_folder_members_folder ON folder_members(folder_id)",
    },
    # The graph's lookup indexes. Losing one costs a scan on alias matching,
    # on the walk, or on the delete triggers above — latency, never an answer.
    "idx_entity_aliases_normalized": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_entity_aliases_normalized ON entity_aliases(normalized)",
    },
    "idx_entity_mentions_ref": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_entity_mentions_ref ON entity_mentions(ref)",
    },
    "idx_relations_subject": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_relations_subject ON relations(subject_kind, subject_id)",
    },
    "idx_relations_object": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_relations_object ON relations(object_kind, object_id)",
    },
    "idx_relations_anchor": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_relations_anchor ON relations(anchor_ref)",
    },
    "idx_memories_isolation": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_memories_isolation "
        "ON memories(agent_id, project_id, created_at DESC)",
    },
    "idx_episodes_isolation": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_episodes_isolation "
        "ON episodes(agent_id, project_id, created_at DESC)",
    },
    # bug-414: both of these ship from database.py's migration ladder and neither
    # was listed here, so the check that exists to notice a missing index could not
    # see them. They were found by comparing a fresh database's own objects against
    # this registry -- the direction the golden test did not run in.
    "idx_memories_agent_channel": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_memories_agent_channel "
        "ON memories(agent_id, channel, created_at DESC)",
    },
    "idx_episodes_agent_channel": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_episodes_agent_channel "
        "ON episodes(agent_id, channel, created_at DESC)",
    },
    "idx_memories_agent": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_memories_agent ON memories(agent_id, created_at DESC)",
    },
    "idx_memories_msg_id": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_memories_msg_id ON memories(agent_id, msg_id)",
    },
    "idx_episodes_agent": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_episodes_agent ON episodes(agent_id, created_at DESC)",
    },
    # Losing either of these costs the index-served arm its cheapest question
    # (see PROBE_INDEX_SQL in database.py): the lost-embedding probe goes back
    # to walking the id range, ~29 ms per recall at 100,000 rows. Warn, not
    # critical — no answer changes, and boot recreates them anyway; registering
    # them is what lets check_health(fix=True) restore one without a restart.
    "idx_memories_lost_embedding": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_memories_lost_embedding ON memories(id) WHERE embedding IS NULL",
    },
    "idx_episodes_lost_embedding": {
        "kind": "index",
        "severity": "warn",
        "sql": "CREATE INDEX idx_episodes_lost_embedding ON episodes(id) WHERE embedding IS NULL",
    },
    # Losing this one sends the confidence span back to walking the isolation
    # scope, ~72 ms per recall at 100,000 rows (see SPAN_INDEX_SQL). Warn for the
    # same reasons: no answer changes, boot recreates it, and registering it is
    # what lets check_health(fix=True) restore it without a restart.
    "idx_memories_span": {
        "kind": "index",
        "severity": "warn",
        "sql": (
            "CREATE INDEX idx_memories_span"
            " ON memories(agent_id, timestamp, project_id, channel)"
        ),
    },
}

_SQL_NORMALIZE = re.compile(r"\s+")


def _normalize_sql(sql: str) -> str:
    s = sql.replace("IF NOT EXISTS ", "").replace('"', "").strip().rstrip(";")
    return _SQL_NORMALIZE.sub(" ", s).upper()


_UNIQUE_INDEX_SQL = re.compile(
    r"CREATE\s+UNIQUE\s+INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?\S+\s+ON\s+(\w+)\s*\(([^)]*)\)\s*(?:WHERE\s+(.+))?$",
    re.IGNORECASE | re.DOTALL,
)


async def _unique_index_blocked_by(db, sql: str) -> str | None:
    """Why the canonical UNIQUE index cannot be created, or None when it can.

    bug-224: asked BEFORE the drifted object is dropped. The corpus is the only
    thing that can refuse a UNIQUE index (duplicate rows the index cannot
    admit), and a duplicate can be locked — the very case the fixer must never
    force. Answering after the DROP is what left the database with no index at
    all.
    """
    match = _UNIQUE_INDEX_SQL.match(_SQL_NORMALIZE.sub(" ", sql.strip()))
    if match is None:
        # Unparseable canonical DDL: refuse rather than drop on a guess.
        return "cannot verify uniqueness before the drop: unrecognised index DDL"
    table, columns, predicate = match.group(1), match.group(2), match.group(3)
    # An index is a global schema object: a duplicate under ANY agent blocks the
    # CREATE, so this is a DELIBERATE cross-agent scan, spelled
    # isolation_where(agent_id=None) (empty and_clause) exactly as
    # check_dedup_msg_id_index spells its own.
    iso = isolation_where(agent_id=None)
    where = f"WHERE {predicate}" if predicate else "WHERE 1=1"
    try:
        dupes = (
            await db.execute_fetchall(
                f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} {where}{iso.and_clause} "
                f"GROUP BY {columns} HAVING COUNT(*) > 1)",
                iso.params,
            )
        )[0][0]
    except Exception as e:  # a scan that cannot run is not a licence to drop
        return f"cannot verify uniqueness before the drop: {e}"
    if dupes:
        return (
            f"{dupes} duplicate group(s) in {table} violate the canonical UNIQUE "
            "index; the drifted object is left in place (dropping it would remove "
            "the guarantee entirely). Collapse the duplicates, then re-run fix"
        )
    return None


async def check_schema_objects(db, agent_id: str, fix: bool) -> list[dict]:
    """Compare load-bearing indexes/triggers against their canonical DDL.

    Catches the silent-failure path of the v12 migration (dedup UNIQUE index
    creation is non-fatal there) and any hand-edited or half-migrated trigger
    (e.g. an FTS trigger dropped without being recreated).
    """
    rows = await db.execute_fetchall(
        "SELECT name, sql FROM sqlite_master WHERE type IN ('index', 'trigger')"
    )
    actual = {r[0]: (r[1] or "") for r in rows}
    issues: list[dict] = []
    for name, spec in _EXPECTED_OBJECTS.items():
        if spec.get("fts") and not FTS_ENABLED:
            continue
        expected_norm = _normalize_sql(spec["sql"])
        if name not in actual:
            state = "missing"
        elif _normalize_sql(actual[name]) != expected_norm:
            state = "definition_drift"
        else:
            continue
        issue = {
            "type": "schema_object_drift",
            "object": name,
            "kind": spec["kind"],
            "state": state,
            "severity": spec["severity"],
            # Object-scoped like fts_integrity: the DROP/CREATE is always
            # attempted. Whether it succeeds is `fixed` / `fix_error`.
            "repairable": 1,
        }
        if fix:
            # bug-224: the repair must never end with FEWER objects than it
            # found. The old order (DROP, then CREATE, then swallow the CREATE's
            # failure) deleted a drifted UNIQUE index the corpus could not
            # re-admit and committed that — the write-time dedup guarantee this
            # check calls `critical` was destroyed by its own fix.
            previous_sql = actual.get(name) or ""
            blocked = None
            if state == "definition_drift" and "UNIQUE" in expected_norm:
                blocked = await _unique_index_blocked_by(db, spec["sql"])
            if blocked:
                # Refuse: keep the drifted object, say why (the locked row wins,
                # same doctrine as the migration).
                issue["fixed"] = False
                issue["fix_error"] = blocked
                issues.append(issue)
                continue
            try:
                if state == "definition_drift":
                    await db.execute(f"DROP {spec['kind'].upper()} IF EXISTS {name}")
                await db.execute(spec["sql"])
                issue["fixed"] = True
            except Exception as e:
                issue["fixed"] = False
                issue["fix_error"] = str(e)
                if state == "definition_drift" and previous_sql:
                    # The CREATE failed after the DROP: put back what was there,
                    # and record BOTH errors — a restore that also fails is the
                    # one outcome an operator must not have to infer.
                    try:
                        await db.execute(previous_sql)
                    except Exception as restore_error:
                        issue["restore_error"] = str(restore_error)
                    else:
                        issue["restored"] = True
        issues.append(issue)
    return issues


async def check_dedup_msg_id_index(db, agent_id: str, fix: bool) -> list[dict]:
    """Detect and remediate a permanently-missing msg_id dedup UNIQUE index (bug-145).

    check_schema_objects already flags idx_memories_dedup_msg_id when it is
    missing, but its fix only re-issues the identical CREATE, which fails
    identically whenever a pre-v12 DB holds two rows sharing a non-empty
    (agent_id, project_id, msg_id) with different content (the TOCTOU race the
    index closes). Nothing else collapses msg_id collisions, so that critical
    finding is otherwise permanent — only hand-written SQL could clear it. This
    check supplies the same non-destructive remediation the v12 migration
    applies, with the survivor chosen so that a locked row keeps its msg_id:
    each group keeps a locked row's msg_id when it has one, else the newest
    row's, the unlocked others are blanked ('' is excluded by the partial
    index), then the CREATE is retried. No row is deleted, no content is
    touched, and locked rows are left alone (bug-098) — only two locked
    colliders still block the CREATE, surfaced via fix_error, the same "locked
    row wins" doctrine as check_schema_objects.

    The index is a global schema object, so (like check_schema_objects) this
    check ignores agent_id: a collision under any agent blocks the whole index.
    """
    table_row = await db.execute_fetchall(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='memories'"
    )
    if not table_row:
        # No table yet (fresh/uninitialised DB) — nothing to guard.
        return []
    index_row = await db.execute_fetchall(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_memories_dedup_msg_id'"
    )
    if index_row:
        # Index present — the guarantee holds, no finding.
        return []
    issue: dict = {
        "type": "dedup_msg_id_index_missing",
        "object": "idx_memories_dedup_msg_id",
        # Object-scoped: the collision resolution + CREATE is always attempted.
        # A locked collider that blocks the CREATE surfaces as `fix_error`, not
        # as repairable=0 — the action exists, it is the outcome that fails.
        "repairable": 1,
    }
    if fix:
        # Each colliding group keeps one row's msg_id and the unlocked others are
        # blanked. The survivor is a locked row when the group has one, else the
        # newest: a locked row may not be blanked (bug-098), so keeping the newest
        # unlocked row beside a locked older one left both standing and the CREATE
        # failing on every run, though blanking the unlocked one was all it took.
        # Two locked rows still block the CREATE, surfaced via fix_error. One
        # grouped pass, as before: the index this restores is missing, so a
        # per-row correlated lookup would have nothing to seek on.
        # The index is global, so the resolution is a DELIBERATE cross-agent scan
        # spelled isolation_where(agent_id=None) (empty and_clause) — a collision
        # under any agent blocks the whole index, so scoping to one agent would
        # leave it uncreatable.
        iso = isolation_where(agent_id=None)
        await db.execute(
            f"""UPDATE memories
               SET msg_id = ''
               WHERE locked = 0
                 AND msg_id != ''
                 AND id NOT IN (
                     SELECT COALESCE(MAX(CASE WHEN locked != 0 THEN id END), MAX(id))
                     FROM memories
                     WHERE msg_id != ''
                     GROUP BY agent_id, project_id, msg_id
                 ){iso.and_clause}""",
            iso.params,
        )
        try:
            await db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_memories_dedup_msg_id "
                "ON memories(agent_id, project_id, msg_id) WHERE msg_id != ''"
            )
            issue["fixed"] = True
        except Exception as e:
            # A locked collider still blocks the CREATE — surface, never force.
            issue["fixed"] = False
            issue["fix_error"] = str(e)
    return [issue]


async def _quick_check_on_a_fresh_connection() -> list[str] | None:
    """PRAGMA quick_check on a connection opened for it, or None when one cannot be.

    bug-439: FTS5 keeps each table's segment structure cached on the connection
    that last read it. quick_check verifies the FTS5 index against that cache, so a
    long-lived connection whose cache predates another connection's merge or
    optimize reports "malformed inverted index" for an index that is intact -- the
    shared read connection this check runs on is exactly that connection. A
    connection opened here has no cache to be stale.
    """
    from cpersona import database

    path = database.DB_PATH
    if path == ":memory:":
        # A second connection to ":memory:" is a different, empty database, whose
        # "ok" would vouch for nothing.
        return None
    # Percent-encoded, not interpolated: SQLite decodes %XX in a URI and ends the
    # path at '?' or '#', so a path holding any of them opened another file --
    # one that did not exist, or that mode=ro (cut off with the rest) let SQLite
    # create -- and its quick_check spoke for the wrong database.
    uri = pathlib.Path(os.path.abspath(path)).as_uri() + "?mode=ro"
    try:
        conn = await aiosqlite.connect(uri, uri=True)
    except Exception:
        return None
    try:
        await conn.execute("PRAGMA busy_timeout=5000")
        return [r[0] for r in await conn.execute_fetchall("PRAGMA quick_check")]
    except Exception:
        return None
    finally:
        await conn.close()


async def check_sqlite_integrity(db, agent_id: str, fix: bool) -> list[dict]:
    """PRAGMA quick_check — file-level corruption. Report-only: there is no
    safe automatic repair for a damaged database file; restore from backup."""
    try:
        rows = await db.execute_fetchall("PRAGMA quick_check")
    except Exception as e:
        return [{"type": "sqlite_integrity_failure", "detail": str(e), "severity": "critical"}]
    messages = [r[0] for r in rows]
    if messages == ["ok"]:
        return []
    # bug-439: confirm on a connection with no cached FTS5 structure before calling
    # the file corrupt. Only a finding reaches here, so a healthy run pays nothing;
    # a genuine corruption is on disk and the fresh connection reports it as well.
    confirmed = await _quick_check_on_a_fresh_connection()
    if confirmed == ["ok"]:
        return []
    if confirmed:
        messages = confirmed
    return [
        {
            "type": "sqlite_integrity_failure",
            "detail": messages[:10],
            "severity": "critical",
        }
    ]


def _project_id_drift_key(project_id: str) -> str:
    """The spelling-insensitive key two drifted project_ids share.

    NFKC and casefold, then only letters, digits and combining marks of any
    script are kept, so separators, punctuation and whitespace drop out. Keeping
    only [a-z0-9] reduced every id written in another script to its ASCII
    residue: '研究' and '開発' both became '', and '仕事2025' / '趣味2025' both
    '2025', reported as one bucket spelled two ways.
    """
    folded = unicodedata.normalize("NFKC", project_id).casefold()
    return "".join(ch for ch in folded if unicodedata.category(ch)[0] in "LNM")


async def check_axis_hygiene(db, agent_id: str, fix: bool) -> list[dict]:
    """Flag project_id values that normalize to the same key (naming drift).

    Distinct spellings of the same bucket ('data-ops-audit' / 'dataops-audit')
    split memories across γ buckets that no single read unifies — the rows are
    invisible to each other's recalls. Report-only: which spelling is
    canonical is an operator decision, and the registry of valid project_ids
    is deliberately *not* server knowledge. Distribution itself is not an
    issue (rare != wrong); it is exposed via axis_distribution() in stats.
    """
    # bug-243: the emitted clusters are the requesting agent's own buckets. The
    # audit stays corpus-wide for the CLI global sweep (empty agent_id), where
    # cross-bucket drift belongs, but a per-agent call named every OTHER agent's
    # project_id and row count in `issues` — the disclosure bug-062 closed one
    # function below in `stats.axes`, still open here. Same boundary as
    # axis_distribution: scoped call -> own buckets, global sweep -> corpus.
    iso = isolation_where(agent_id=agent_id or None)
    rows = await db.execute_fetchall(
        f"SELECT project_id, COUNT(*) FROM memories WHERE project_id != ''{iso.and_clause} GROUP BY project_id",
        iso.params,
    )
    clusters: dict[str, list] = {}
    for pid, count in rows:
        key = _project_id_drift_key(pid)
        if not key:
            # Nothing but separators: no spelling left to compare, so no
            # evidence that two such ids name the same bucket.
            continue
        clusters.setdefault(key, []).append({"project_id": pid, "count": count})
    drifted = [members for members in clusters.values() if len(members) > 1]
    if not drifted:
        return []
    return [{"type": "project_id_naming_drift", "clusters": drifted}]


async def axis_distribution(db, agent_id: str = "") -> dict:
    """project_id / channel distributions for the stats block (observation only).

    bug-062: scoped to the requested agent (the axes sibling of bug-058). Before this,
    a per-agent check_health returned a corpus-wide project_id/channel distribution, so
    check_health(agent_id='A') on the shared multi-agent DB disclosed every other agent's
    bucket names + counts. Empty agent_id keeps the corpus-wide view (CLI global sweep).
    """
    iso = isolation_where(agent_id=agent_id or None)
    out: dict = {}
    for axis in ("project_id", "channel"):
        rows = await db.execute_fetchall(
            f"SELECT {axis}, COUNT(*) FROM memories WHERE 1=1{iso.and_clause} GROUP BY {axis} ORDER BY COUNT(*) DESC LIMIT 20",
            iso.params,
        )
        out[axis] = {(r[0] if r[0] != "" else "(global)"): r[1] for r in rows}
    return out


def _reencode_json_object(raw) -> str:
    """Valid JSON text for an object column SQLite called invalid: the same object
    re-encoded when Python's more lenient parser still reads one, else '{}'."""
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return "{}"
    if not isinstance(value, dict):
        return "{}"
    return json_dumps_finite(value)


async def check_invalid_json(db, agent_id: str, fix: bool) -> list[dict]:
    iso = isolation_where(agent_id=agent_id or None)
    # bug-380: no guard around the two counts. A failure in either one reaches the
    # runner, which reports check_crashed for this whole check with the query's
    # error; a source count already taken is not reported with it. The check never
    # answers [] for a count it could not run: an empty answer reads as a store with
    # no corrupt JSON, which is the one answer that says nothing true.
    bad_source = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM memories WHERE json_valid(source) = 0{iso.and_clause}", iso.params
        )
    )[0][0]
    bad_metadata = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM memories WHERE json_valid(metadata) = 0{iso.and_clause}", iso.params
        )
    )[0][0]
    if bad_source + bad_metadata == 0:
        return []
    # Before the repair, or it would count what it just cleared. One row can be
    # bad on both columns, so this is a row count and not bad_source +
    # bad_metadata — the question the policy asks is "is there a row to write".
    repairable = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM memories
                WHERE (json_valid(source) = 0 OR json_valid(metadata) = 0)
                AND locked = 0{iso.and_clause}""",
            iso.params,
        )
    )[0][0]
    if fix:
        # bug-098: every fixer that rewrites row fields carries locked = 0 —
        # check_health(fix=true) must never alter a locked memory (same guard on
        # invalid_timestamp / timestamp_format_drift / invalid_source_type /
        # deep_anonymous_source).
        #
        # An object Python can still parse is re-encoded rather than blanked. The
        # usual case is a bare NaN / Infinity token written by a json.dumps with
        # allow_nan=True: SQLite rejects the whole text for that one value, and
        # writing '{}' threw away every other key with it -- the producer
        # attribution in source, which source_id-scoped recall reads, included.
        # Anything that does not parse to an object still becomes '{}'; the CASE
        # keeps that fallback if a re-encoding were ever rejected by SQLite too.
        bad_rows = await db.execute_fetchall(
            f"""SELECT id, source, metadata, json_valid(source) = 0, json_valid(metadata) = 0
                FROM memories
                WHERE (json_valid(source) = 0 OR json_valid(metadata) = 0)
                AND locked = 0{iso.and_clause}""",
            iso.params,
        )
        for row_id, source, metadata, source_bad, metadata_bad in bad_rows:
            for column, raw, bad in (("source", source, source_bad), ("metadata", metadata, metadata_bad)):
                if not bad:
                    continue
                await db.execute(
                    f"UPDATE memories SET {column} = CASE WHEN json_valid(?1) THEN ?1 ELSE '{{}}' END "
                    "WHERE id = ?2 AND locked = 0",
                    (_reencode_json_object(raw), row_id),
                )
    return [
        {
            "type": "invalid_json",
            "bad_source": bad_source,
            "bad_metadata": bad_metadata,
            "repairable": repairable,
        }
    ]


def _sqlite_readable_stamp(ts: str) -> str | None:
    """The instant the package's readers see in ``ts``, spelled so SQLite reads it.

    SQLite's datetime() is stricter than ``datetime.fromisoformat``: it rejects an
    offset with no colon ('+0900', '+09'), the ISO basic format ('20250102T010000Z')
    and a comma fraction, all of which ``_parse_timestamp_utc`` -- the parser every
    scoring and recall path uses -- reads. Such a stamp is not corrupt; only its
    spelling is foreign to SQL. Returns None when the readers cannot parse it either.

    An aware stamp is converted to the canonical UTC form (the same instant). A naive
    one keeps its wall-clock reading and stays naive: inventing a zone for it is the
    fabrication timestamp_format_drift refuses.
    """
    if _parse_timestamp_utc(ts) is None:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.isoformat()
        return parsed.astimezone(datetime.timezone.utc).isoformat()
    except (ValueError, OverflowError):
        return None


# The width of this module's other id-list `IN (...)` repairs.
_SQL_ONLY_STAMP_CHUNK = 500


async def check_invalid_timestamp(db, agent_id: str, fix: bool) -> list[dict]:
    iso = isolation_where(agent_id=agent_id or None)
    bad_ts = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM memories WHERE datetime(timestamp) IS NULL AND timestamp != ''{iso.and_clause}",
            iso.params,
        )
    )[0][0]
    # The other direction: a stamp SQLite reads and the package's parser does not
    # ('now', a Julian-day number, 30 February, a lower-case 'z'). Every scoring
    # path reads it as undated and the confidence span cannot take it as an end,
    # yet datetime() alone called it valid, so no check claimed it and a literal
    # 'now' survived every repair. Which stamps the parser reads cannot be asked in
    # SQL, so the parser is asked here, over the narrowest scan that can answer it
    # (folding the strftime() calls below into this scan made it five times slower
    # at 100,000 rows, so they run on the declined rows alone). A stamp SQLite reads
    # as ahead of the clock stays future_timestamp's -- the same predicate against
    # the same boundary -- so the two checks still never claim one row.
    declined = [
        row_id
        for row_id, ts in await db.execute_fetchall(
            f"SELECT id, timestamp FROM memories WHERE timestamp != '' AND datetime(timestamp) IS NOT NULL{iso.and_clause}",
            iso.params,
        )
        if not isinstance(ts, str) or _parse_timestamp_utc(ts) is None
    ]
    sql_only: list = []
    if declined:
        ahead_of = future_timestamp_boundary()
        for start in range(0, len(declined), _SQL_ONLY_STAMP_CHUNK):
            chunk = declined[start : start + _SQL_ONLY_STAMP_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            sql_only += await db.execute_fetchall(
                f"""SELECT id, locked, strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at) FROM memories
                    WHERE id IN ({placeholders})
                    AND NOT (strftime('%Y-%m-%d %H:%M:%f', timestamp) > strftime('%Y-%m-%d %H:%M:%f', ?))""",
                (*chunk, ahead_of),
            )
    if bad_ts == 0 and not sql_only:
        return []
    # A stamp SQLite cannot read but the Python readers can still names the
    # caller's event time, and the created_at copy below would replace that with the
    # row's insertion time -- a backdated memory would rank as brand new in recall.
    # Those rows are respelled instead (same instant), and only a stamp nothing can
    # parse falls back to created_at. The respelled form is checked against SQLite
    # itself so a row is never counted repairable by a rewrite SQL still rejects.
    rows = await db.execute_fetchall(
        f"""SELECT id, timestamp, locked FROM memories
            WHERE datetime(timestamp) IS NULL AND timestamp != ''{iso.and_clause}""",
        iso.params,
    )
    respell: list[tuple[int, str]] = []
    for row_id, ts, locked in rows:
        canon = _sqlite_readable_stamp(ts) if isinstance(ts, str) else None
        if canon is None or locked:
            continue
        if (await db.execute_fetchall("SELECT datetime(?) IS NOT NULL", (canon,)))[0][0]:
            respell.append((row_id, canon))
    respell_ids = {row_id for row_id, _canon in respell}
    # Before the repair (it rewrites the very rows this counts), and with the
    # fixer's own locked = 0 / parseable-created_at guards so the two agree.
    fallback_ids = {
        r[0]
        for r in await db.execute_fetchall(
            f"""SELECT id FROM memories
                WHERE datetime(timestamp) IS NULL AND timestamp != ''
                AND datetime(created_at) IS NOT NULL
                AND locked = 0{iso.and_clause}""",
            iso.params,
        )
    }
    # Nothing to respell to: the parser reads no instant in these, and SQLite's
    # reading ('now' is the moment of the read, 30 February is 2 March) is a guess,
    # not the caller's. created_at is the honest time the row carries, as for a
    # stamp nothing parses -- in the same canonical form, computed here so a
    # created_at the parser could not read either (an imported year 0, say) is not
    # counted as a repair that would leave the row exactly as unreadable.
    sql_only_repairs = {
        row_id: replacement
        for row_id, locked, replacement in sql_only
        if not locked and isinstance(replacement, str) and _parse_timestamp_utc(replacement) is not None
    }
    sql_only_ids = set(sql_only_repairs)
    repairable = len(respell_ids | fallback_ids | sql_only_ids)
    if fix:
        # bug-098: locked = 0 on the write as on the scan.
        for row_id, canon in respell:
            await db.execute(
                "UPDATE memories SET timestamp = ? WHERE id = ? AND locked = 0", (canon, row_id)
            )
        # bug-229: write the CANONICAL AWARE form, not created_at verbatim.
        # created_at is SQLite-native `YYYY-MM-DD HH:MM:SS` (naive) while the
        # write path stores `...T...+00:00`, so copying it minted a `naive`
        # timestamp_format_drift finding the very next check refuses to repair
        # ("their intended zone is unknowable") — one repair manufacturing a
        # permanent one. created_at is UTC by the bug-114 invariant, so the
        # conversion adds no information. datetime(created_at) IS NOT NULL keeps
        # the strftime from evaluating to NULL against the NOT NULL column.
        await db.execute(
            f"""UPDATE memories
                SET timestamp = strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at)
                WHERE datetime(timestamp) IS NULL AND timestamp != ''
                AND datetime(created_at) IS NOT NULL
                AND locked = 0{iso.and_clause}""",
            iso.params,
        )
        for row_id, replacement in sorted(sql_only_repairs.items()):
            await db.execute(
                "UPDATE memories SET timestamp = ? WHERE id = ? AND locked = 0", (replacement, row_id)
            )
        # The coarse index holds each row's build-time datetime(timestamp) and
        # filters periods by it; a row given a readable stamp here, respelled or
        # copied from created_at, would stay in its old period, or in none, there.
        # Every set was named above, before the UPDATEs that change them.
        from cpersona import coarse_index

        coarse_index.discard_if_holding(sorted(respell_ids | fallback_ids | sql_only_ids))
    return [{"type": "invalid_timestamp", "count": bad_ts + len(sql_only), "repairable": repairable}]


async def check_future_timestamp(db, agent_id: str, fix: bool) -> list[dict]:
    """Memories whose ``timestamp`` names a moment ahead of this clock (N-03).

    The row is readable and well-formed; what is wrong is what it claims. The
    confidence curve reads ``max(0.0, now - timestamp)``, so such a row scores as
    one written this instant and cannot decay -- tomorrow it is still ahead --
    and its stamp widens the corpus span that scales the decay rate, flattening
    the time axis for every other row in the scope. Both halves are recorded in
    the behaviour golden (``corpus-future-*``).

    ``FUTURE_TIMESTAMP_MODE`` stops NEW ones at the write seam. This finds the
    ones already stored: rows written before that seam existed, rows restored by
    an import (which reports them and imports them anyway, because a restore must
    be faithful), and rows from a client whose clock was wrong while the mode was
    ``warn``.

    **The boundary comes from ``future_timestamp_boundary`` and is passed in.** SQL's
    ``datetime('now')`` is a second clock, and one this project's test harness
    does not freeze -- a predicate written against it would answer differently in
    December than in January for the same rows and the same code, which is a
    finding that reports the calendar rather than the corpus. Passing the instant
    also guarantees this check and ``future_timestamp_issue`` agree on where
    "ahead" begins, instead of each spelling it out.

    The repair is ``invalid_timestamp``'s, for the same reason and with the same
    justification: ``created_at`` is this row's own insertion time, UTC by the
    bug-114 invariant, and it is the one honest time the row still carries --
    the caller-supplied column is the only one that lied. It is written in the
    canonical aware form (bug-229) so the repair cannot mint a ``naive``
    ``timestamp_format_drift`` finding the next check refuses to repair.

    ``created_at`` is checked against the same boundary before it is copied. A
    row can be ahead on both columns (a host whose clock was wrong when it
    wrote), and copying one future stamp over another would report a repair that
    repaired nothing.
    """
    boundary = future_timestamp_boundary()
    iso = isolation_where(agent_id=agent_id or None)
    ahead = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM memories
                WHERE strftime('%Y-%m-%d %H:%M:%f', timestamp) > strftime('%Y-%m-%d %H:%M:%f', ?){iso.and_clause}""",
            (boundary, *iso.params),
        )
    )[0][0]
    if ahead == 0:
        return []
    # Before the repair (it rewrites the very rows this counts), and carrying the
    # fixer's own guards so the two agree on what "repairable" meant.
    repairable = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM memories
                WHERE strftime('%Y-%m-%d %H:%M:%f', timestamp) > strftime('%Y-%m-%d %H:%M:%f', ?)
                AND datetime(created_at) IS NOT NULL
                AND datetime(created_at) <= datetime(?)
                AND locked = 0{iso.and_clause}""",
            (boundary, boundary, *iso.params),
        )
    )[0][0]
    if fix:
        # The coarse index holds each row's build-time datetime(timestamp) and
        # filters periods by it; a row moved back to its created_at here would
        # stay in its old period there. Named before the UPDATE moves them.
        retimed = await db.execute_fetchall(
            f"""SELECT id FROM memories
                WHERE strftime('%Y-%m-%d %H:%M:%f', timestamp) > strftime('%Y-%m-%d %H:%M:%f', ?)
                AND datetime(created_at) IS NOT NULL
                AND datetime(created_at) <= datetime(?)
                AND locked = 0{iso.and_clause}""",
            (boundary, boundary, *iso.params),
        )
        # bug-098: locked = 0 -- check_health(fix=true) never alters a locked row.
        await db.execute(
            f"""UPDATE memories
                SET timestamp = strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at)
                WHERE strftime('%Y-%m-%d %H:%M:%f', timestamp) > strftime('%Y-%m-%d %H:%M:%f', ?)
                AND datetime(created_at) IS NOT NULL
                AND datetime(created_at) <= datetime(?)
                AND locked = 0{iso.and_clause}""",
            (boundary, boundary, *iso.params),
        )
        from cpersona import coarse_index

        coarse_index.discard_if_holding([r[0] for r in retimed])
    return [{"type": "future_timestamp", "count": ahead, "repairable": repairable}]


# An episode's span column ahead of the boundary; `{col}` is one of the two literal
# column names below, never data.
_EPISODE_AHEAD = "strftime('%Y-%m-%d %H:%M:%f', {col}) > strftime('%Y-%m-%d %H:%M:%f', ?)"


async def check_future_episode_timestamp(db, agent_id: str, fix: bool) -> list[dict]:
    """Episodes whose ``start_time`` or ``end_time`` names a moment ahead of this clock (bug-784).

    The episode sibling of ``check_future_timestamp``. The span is what an episode
    is scored, windowed and merged by, so a span ahead of the clock reads as this
    instant and never ages, which is why ``archive_episode`` applies the same
    verdict to it at the write seam (bug-690). This finds the episodes already
    stored: ones archived before that, and ones restored by ``import_memories``,
    which counts them (``future_episode_timestamps``) and imports them anyway, as it
    does memories.

    Counted per episode: one with either column ahead. The boundary is
    ``future_timestamp_boundary``'s, for the reason the memories check gives. The
    repair is the memories check's too: each column ahead takes the row's own
    ``created_at`` in the canonical aware form, when ``created_at`` is not itself
    ahead. ``episodes`` has no locked column, so nothing else narrows it.
    """
    cutoff = future_timestamp_boundary()
    iso = isolation_where(agent_id=agent_id or None)
    start_ahead = _EPISODE_AHEAD.format(col="start_time")
    end_ahead = _EPISODE_AHEAD.format(col="end_time")
    ahead = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM episodes WHERE ({start_ahead} OR {end_ahead}){iso.and_clause}",
            (cutoff, cutoff, *iso.params),
        )
    )[0][0]
    if ahead == 0:
        return []
    honest_created_at = "datetime(created_at) IS NOT NULL AND datetime(created_at) <= datetime(?)"
    repairable = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM episodes
                WHERE ({start_ahead} OR {end_ahead}) AND {honest_created_at}{iso.and_clause}""",
            (cutoff, cutoff, cutoff, *iso.params),
        )
    )[0][0]
    if fix:
        for column in ("start_time", "end_time"):
            await db.execute(
                f"""UPDATE episodes
                    SET {column} = strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at)
                    WHERE {_EPISODE_AHEAD.format(col=column)}
                    AND {honest_created_at}{iso.and_clause}""",
                (cutoff, cutoff, *iso.params),
            )
    return [{"type": "future_episode_timestamp", "count": ahead, "repairable": repairable}]


async def check_missing_episode_start_time(db, agent_id: str, fix: bool) -> list[dict]:
    """Episodes with no ``start_time`` (bug-208), repaired from ``created_at``.

    Two thirds of this project's production episodes carried NULL/'' here (333 of
    500, measured 2026-08-14) and every read path passed that emptiness straight
    into scoring until bug-213 taught the read paths to fall back to
    ``created_at`` (``utils.episode_timestamp``). This check is the write-side
    complement: it makes the gap visible, and ``fix=true`` materialises the same
    fallback into the row itself for every consumer that reads ``start_time``
    directly (exports, list surfaces, external tooling).

    The predicate is the SQL spelling of ``episode_timestamp``'s fallback
    condition (``start_time`` falsy); the two languages cannot share one
    implementation, so they share this reference instead — change one, check the
    other.

    ``episodes`` has no ``locked`` column, so the bug-007 fixer guard is
    structurally N/A. ``repairable`` is bounded instead by ``created_at``
    parseability: copying an unparseable created_at would trade "no timestamp"
    for "garbage timestamp" — a worse row, not a repaired one. Severity is info,
    not warn: since bug-213 the gap no longer degrades scoring (the fallback
    reads the same value this fix would write); what remains is data
    completeness.
    """
    iso = isolation_where(agent_id=agent_id or None)
    missing = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM episodes WHERE (start_time IS NULL OR start_time = ''){iso.and_clause}",
            iso.params,
        )
    )[0][0]
    if missing == 0:
        return []
    # Before the repair (it rewrites the very rows this counts), same discipline
    # as check_invalid_timestamp above.
    repairable = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM episodes
                WHERE (start_time IS NULL OR start_time = '')
                AND datetime(created_at) IS NOT NULL{iso.and_clause}""",
            iso.params,
        )
    )[0][0]
    if fix:
        # bug-245: the same canonical aware form check_invalid_timestamp writes
        # (bug-229). Copying created_at verbatim left `start_time` holding two
        # lexical conventions at once — a genuinely recorded value is caller
        # ISO-8601 with an offset, created_at is SQLite-native and naive, and
        # ' ' < 'T' so every backfilled row sorts before every recorded one
        # regardless of date. check_episode_timestamp_format_drift below covers
        # rows the pre-2.5.5 backfill already wrote in the naive form.
        await db.execute(
            f"""UPDATE episodes
                SET start_time = strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at)
                WHERE (start_time IS NULL OR start_time = '')
                AND datetime(created_at) IS NOT NULL{iso.and_clause}""",
            iso.params,
        )
    return [
        {
            "type": "missing_episode_start_time",
            "count": missing,
            "repairable": repairable,
            # The approximation caveat is load-bearing, not decorative: after the
            # fix the row is indistinguishable from one whose start_time was
            # recorded at store time.
            "hint": (
                "fix copies created_at into start_time — the time the episode was "
                "recorded, not the time of what it describes; an approximation, "
                "not a recovered truth"
            ),
        }
    ]


def _classify_timestamp(ts: str) -> str:
    """'utc' | 'aware' (non-UTC offset) | 'naive'. Deterministic string check."""
    if ts.endswith("Z") or ts.endswith("+00:00"):
        return "utc"
    # An explicit offset looks like ±HH:MM in the tail (after the 'T' part).
    tail = ts[10:]
    if "+" in tail or "-" in tail.replace("-", "", 0):
        # datetime.fromisoformat is the authority; fall back below.
        try:
            parsed = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return "naive" if parsed.tzinfo is None else "aware"
        except ValueError:
            return "naive"
    return "naive"


async def check_timestamp_format_drift(db, agent_id: str, fix: bool) -> list[dict]:
    """Mixed timezone-aware / naive timestamp formats break lexicographic
    ordering (ISO strings only sort correctly within one convention).

    Fix normalizes *aware* timestamps to UTC (+00:00) — lossless. Naive
    timestamps stay untouched: their intended zone is unknowable, so rewriting
    them would fabricate data; they are reported as unfixable instead.
    """
    iso = isolation_where(agent_id=agent_id or None)
    rows = await db.execute_fetchall(
        f"SELECT id, timestamp, locked FROM memories WHERE timestamp != ''{iso.and_clause}", iso.params
    )
    counts = {"utc": 0, "aware": 0, "naive": 0}
    aware_rows: list[tuple[int, str, int]] = []
    for row_id, ts, locked in rows:
        cls = _classify_timestamp(ts)
        counts[cls] += 1
        if cls == "aware":
            aware_rows.append((row_id, ts, locked))
    present = [k for k, v in counts.items() if v > 0]
    if len(present) <= 1 and not aware_rows:
        return []
    issue = {"type": "timestamp_format_drift", **counts}

    # The repair set is built whether or not this run repairs (the `repairable`
    # contract): the verdict must not depend on how the check was called.
    #
    # bug-212: `locked` is selected and filtered HERE rather than left to the
    # UPDATE's own `AND locked = 0`. Deferring it is what made the old
    # `normalized` count attempts instead of writes — it incremented on
    # `canon != ts` while the statement silently wrote nothing, so a run that
    # changed no row reported that it had normalised 902 of them, and any
    # severity resting on that number inherited the lie.
    repairs: list[tuple[int, str]] = []
    locked_aware = 0
    for row_id, ts, locked in aware_rows:
        try:
            parsed = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
            canon = parsed.astimezone(datetime.timezone.utc).isoformat()
        except (ValueError, OverflowError):
            # OverflowError: the offset carries the instant past the representable
            # range, so there is no UTC form to normalise it to.
            continue
        if canon == ts:
            continue
        if locked:
            locked_aware += 1  # bug-098: the fixer may not touch it
            continue
        repairs.append((row_id, canon))
    issue["repairable"] = len(repairs)
    if fix and repairs:
        normalized = 0
        for row_id, canon in repairs:
            cur = await db.execute(
                "UPDATE memories SET timestamp = ? WHERE id = ? AND locked = 0",
                (canon, row_id),
            )
            # Counted from the write, not from the intent: the predicate is
            # re-evaluated by the statement and a row locked since the scan above
            # must not be counted as normalised.
            if getattr(cur, "rowcount", 0) == 1:
                normalized += 1
        issue["normalized"] = normalized
    if locked_aware:
        # So aware = normalisable + locked reconciles instead of reading as
        # "found N aware rows, normalised fewer, no reason given".
        issue["unfixable_locked"] = locked_aware
    if counts["naive"]:
        issue["unfixable_naive"] = counts["naive"]
    return [issue]


async def check_episode_timestamp_format_drift(db, agent_id: str, fix: bool) -> list[dict]:
    """Format drift in ``episodes.start_time`` / ``end_time`` (bug-245 residual).

    ``check_timestamp_format_drift`` reads ``memories`` only, while the episode
    columns hold the same mix of conventions: a recorded value is caller
    ISO-8601 with an offset, and the pre-2.5.5 ``missing_episode_start_time``
    backfill copied SQLite-native naive ``created_at`` verbatim — ``' ' < 'T'``,
    so every such row sorts before every recorded one regardless of date.

    Fix policy mirrors the memories check (aware → UTC, lossless) with one
    episode-specific addition: a naive value that verbatim-equals the row's
    ``created_at`` is the old backfill's copy, and ``created_at`` is
    ``datetime('now')`` — UTC by schema. Re-encoding it to the canonical aware
    form (the same string the bug-245 backfill now writes) changes the
    encoding, not the instant. Any other naive value stays untouched: its
    intended zone is unknowable, so rewriting it would fabricate data.
    """
    iso = isolation_where(agent_id=agent_id or None)
    rows = await db.execute_fetchall(
        f"""SELECT id, start_time, end_time, created_at FROM episodes
            WHERE (COALESCE(start_time, '') != '' OR COALESCE(end_time, '') != ''){iso.and_clause}""",
        iso.params,
    )
    # Counts are per value, not per row — a row contributes each non-empty column.
    counts = {"utc": 0, "aware": 0, "naive": 0}
    repairs: list[tuple[int, str, str]] = []  # (row_id, column, canonical)
    unfixable_naive = 0
    for row_id, start_time, end_time, created_at in rows:
        for column, value in (("start_time", start_time), ("end_time", end_time)):
            if not value:
                continue
            cls = _classify_timestamp(value)
            counts[cls] += 1
            if cls == "aware":
                try:
                    parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
                    canon = parsed.astimezone(datetime.timezone.utc).isoformat()
                except (ValueError, OverflowError):
                    # As in the memories check: no UTC form exists to normalise to.
                    continue
                if canon != value:
                    repairs.append((row_id, column, canon))
            elif cls == "naive":
                if value == created_at:
                    # The verbatim-copy fingerprint: same instant, canonical form
                    # (identical to strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at)).
                    repairs.append((row_id, column, value.replace(" ", "T", 1) + "+00:00"))
                else:
                    unfixable_naive += 1
    present = [k for k, v in counts.items() if v > 0]
    if len(present) <= 1 and not repairs:
        return []
    issue = {"type": "episode_timestamp_format_drift", **counts}
    # `episodes` has no locked column, so unlike the memories check the repair
    # set is not reduced by a locked guard — every repair found is reachable.
    issue["repairable"] = len(repairs)
    if fix and repairs:
        normalized = 0
        for row_id, column, canon in repairs:
            # `column` comes from the literal tuple above, never from data.
            cur = await db.execute(
                f"UPDATE episodes SET {column} = ? WHERE id = ?", (canon, row_id)
            )
            if getattr(cur, "rowcount", 0) == 1:
                normalized += 1
        issue["normalized"] = normalized
    if unfixable_naive:
        issue["unfixable_naive"] = unfixable_naive
        issue["hint"] = (
            "naive values that do not equal created_at were recorded by a caller "
            "in an unknowable zone; only the created_at-verbatim backfill copies "
            "are re-encoded"
        )
    return [issue]


async def check_stale_pending_tasks(db, agent_id: str, fix: bool) -> list[dict]:
    # bug-031: pending_memory_tasks is per-agent (agent_id NOT NULL), so the
    # count/DELETE MUST be agent-scoped like every sibling check. Without the
    # predicate, check_health(agent_id='A', fix=true) deletes EVERY agent's
    # >1h-old un-drained store tasks — silent cross-agent data loss (the bug-007
    # scope-leak class). An empty agent_id (CLI global sweep) yields no clause and
    # keeps the corpus-wide behavior.
    iso = isolation_where(agent_id=agent_id or None)
    # Node builds wait in the queue for as long as the user keeps the local embedding
    # service stopped (MemoryTaskQueue._fetch_next). Deleted, they would leave the long
    # records of that time without nodes.
    waiting = nodes.TASK_TYPE if embedding_service.held() else ""
    stale = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM pending_memory_tasks WHERE created_at < datetime('now', '-1 hour'){iso.and_clause}"
            " AND task_type != ?",
            (*iso.params, waiting),
        )
    )[0][0]
    if stale == 0:
        return []
    if fix:
        await db.execute(
            f"DELETE FROM pending_memory_tasks WHERE created_at < datetime('now', '-1 hour'){iso.and_clause}"
            " AND task_type != ?",
            (*iso.params, waiting),
        )
    # pending_memory_tasks has no `locked` column — these are un-drained queue
    # entries, not authored memories, so the DELETE reaches every row it finds
    # and the finding and the repair are the same set.
    return [{"type": "stale_pending_tasks", "count": stale, "repairable": stale}]


async def check_missing_profile(db, agent_id: str, fix: bool) -> list[dict]:
    # bug-055: scope to the requested agent like every sibling check. Without the
    # predicate this corpus-wide LEFT JOIN reports OTHER agents' missing profiles
    # into the requested agent's result (the bug-031/bug-007 scope-leak class), so
    # check_health(agent_id='A') falsely reports healthy=False and injects an issue
    # about an unrelated agent B. Empty agent_id (CLI global sweep) yields no clause
    # and keeps the corpus-wide behavior.
    iso = isolation_where(agent_id=agent_id or None, alias="m")
    missing = await db.execute_fetchall(
        f"""SELECT DISTINCT m.agent_id FROM memories m
           LEFT JOIN profiles p ON m.agent_id = p.agent_id
           WHERE p.id IS NULL{iso.and_clause}""",
        iso.params,
    )
    if not missing:
        return []
    agents = [r[0] for r in missing]
    return [{"type": "missing_profile", "count": len(agents), "agents": agents}]


# bug-236: ONE predicate string for the count, the repairable count and the
# DELETE. Unparenthesised in the count, AND bound tighter than OR, so it parsed
# as `TRIM(content) = '' OR (content IS NULL AND agent_id = ?)` — and content is
# TEXT NOT NULL, so the isolation predicate was inert and the count went
# corpus-wide while the repair stayed agent-scoped. A scoped fix run could then
# never drive its own finding to zero (the bug-031/bug-055 scope-leak class).
_EMPTY_CONTENT_WHERE = "(TRIM(content) = '' OR content IS NULL)"


async def check_empty_content(db, agent_id: str, fix: bool) -> list[dict]:
    iso = isolation_where(agent_id=agent_id or None)
    empty = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM memories WHERE {_EMPTY_CONTENT_WHERE}{iso.and_clause}",
            iso.params,
        )
    )[0][0]
    if empty == 0:
        return []
    # Before the DELETE, with the DELETE's own locked = 0 guard.
    repairable = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM memories
                WHERE {_EMPTY_CONTENT_WHERE}
                AND locked = 0{iso.and_clause}""",
            iso.params,
        )
    )[0][0]
    if fix:
        doomed = []
        if repair_effects.get() is not None:
            doomed = await db.execute_fetchall(
                f"SELECT agent_id, id FROM memories WHERE {_EMPTY_CONTENT_WHERE} AND locked = 0{iso.and_clause}",
                iso.params,
            )
        await db.execute(
            f"DELETE FROM memories WHERE {_EMPTY_CONTENT_WHERE} AND locked = 0{iso.and_clause}",
            iso.params,
        )
        for owner, row_id in doomed:
            _note_effect(owner, row_id, None)
    return [{"type": "empty_content", "count": empty, "repairable": repairable}]


def invalid_source_type_where(canonical_types: str) -> str:
    """The predicate for "this source carries a type we do not recognise".

    Written once because it has two callers — the COUNT that reports the finding
    and the SELECT the fixer repairs from — and they must agree. A row the check
    counts but the fixer will not select is a finding that never clears; a row
    the fixer rewrites but the check never counted is a silent mutation. bug-195
    is the same class of defect (see also bug-198's shared-guard note).

    bug-187: the anonymous shapes are excluded. ``store`` accepts an omitted or
    null ``source`` and records it as ``{}`` — the write path's own normalisation
    (memory_handlers) and a documented, supported way to say "producer unknown".
    Counting it as an invalid type made the check ``warn``, which made the single
    health ``status`` verdict ``degraded``, permanently: ``normalize_source``
    correctly refuses to invent a discriminator for ``{}``, so ``fix=true`` could
    never clear what the check kept reporting. A DB whose only sin was storing
    memories without attribution read as unhealthy forever.

    A stored JSON ``null`` is folded in for the same reason: the write seam
    treats null and ``{}`` as one anonymous shape, so a legacy row that predates
    that normalisation carries the same information and is equally unrepairable.

    Excluded here means *not a type defect*. An object that has keys but no
    recognised ``$.type`` (``{"id":"x"}``, ``{"type":"assistant"}``) is still
    counted: something claimed a producer and got the contract wrong. The
    anonymous shapes are reported by ``check_anonymous_source`` instead, which
    2.5.4 widened to include them — until then this docstring said "not
    invisible" while ``{}`` appeared on no health surface at all.
    """
    return f"""json_valid(source)
                    AND (json_extract(source, '$.type') NOT IN {canonical_types}
                    OR json_extract(source, '$.type') IS NULL)
                    AND json_type(source) IS NOT 'null'
                    AND NOT (json_type(source) = 'object'
                             AND (SELECT COUNT(*) FROM json_each(memories.source)) = 0)"""


async def check_invalid_source_type(db, agent_id: str, fix: bool) -> list[dict]:
    """Detect and (optionally) canonicalise legacy source shapes (2.5.2).

    Historical fix path blanket-overwrote every offending row with an anonymous
    ``{"type":"User","id":"","name":""}`` sentinel — a lossy repair that
    destroyed attribution wholesale. The mapping-based fix walks known legacy
    shapes (see ``normalize_source`` for the exhaustive table) and updates only
    rows we can rewrite without fabricating a discriminator. Rows we don't
    recognise stay untouched so the finding remains visible on the next run.

    2.5.4 — severity follows what a fix can actually do. bug-187 closed one
    instance of "a warn ``fix=true`` cannot clear pins ``status=degraded``
    forever"; the class stayed open, because a schema-conformant ``source``
    still reaches it. ``{"id":"discord:1","name":"bob"}`` has no ``type`` and
    the store schema has no ``required``, so it is accepted, counted here, and
    refused by ``normalize_source`` — measured on the production corpus as 495
    rows, 443 of them the bare string ``"claude-code"`` from a producer that
    stopped writing in 2026-07. No number of fix runs converges.

    Deciding it by shape (bare string vs dict, known vocabulary vs not) would
    put a second copy of the mapping rule in this file, next to the one in
    ``normalize_source``, and the two would drift. So the check asks the mapper
    itself and reports what that answer means:

    - at least one offending row a fix run would rewrite -> ``warn``. There is
      an action, and the operator can take it.
    - none -> ``info`` plus ``needs_human_review``. Still counted, still listed,
      no longer holding the verdict down. Deciding that ``"claude-code"`` means
      ``{"type":"Agent","id":"claude-code"}`` is a migration someone must
      authorise; a monthly maintenance run is not that someone.

    Classification is capped (``INVALID_SOURCE_CLASSIFY_CAP``) like the
    near-duplicate scan. Past the cap the sample is incomplete, so the check
    stays at ``warn`` — an unknown is not evidence that nothing can be done.

    bug-210: the cap bounds the REPAIR too — the fix loop walks only the rows
    classification saw, so one run rewrites at most the cap. The cap itself is
    sound defence (it bounds the JSON parsing a health call performs); the
    defect was the response, which read as convergence. A fix run therefore
    reports ``remaining`` — a fresh post-repair count of unlocked offenders —
    and, when capped, a hint saying to run fix again until it stops decreasing.
    """
    iso = isolation_where(agent_id=agent_id or None)
    # bug-144: json_extract raises OperationalError 'malformed JSON' (not NULL) on
    # any non-JSON source value, so a single malformed row aborts a whole-agent
    # COUNT and the outer except then reports the entire agent clean — a silent
    # false negative that also blocks this fixer. The json_valid(source) guard
    # excludes malformed rows (they are check_invalid_json's responsibility) so
    # the check keeps working for the rest of the corpus. It MUST come first:
    # SQLite short-circuits AND left-to-right, so json_valid(source)=0 stops the
    # row before json_extract is ever evaluated (a guard placed last still
    # throws). No except around the count (the bug-380 rule): a count that
    # failed for any other reason -- a locked or damaged read -- reaches the
    # runner as a crashed check, where returning [] reported a clean corpus for
    # an axis that was never evaluated.
    # 2.5.2b1 (b1-2): the enum comes from utils.CANONICAL_SOURCE_TYPES, the same
    # tuple the store JSON Schema publishes and normalize_source enforces at the
    # write seam. It used to be an inline literal here, which made checks.py the
    # de-facto (and unpublished) home of the contract.
    canonical_types = canonical_source_types_sql()
    bad = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM memories
                WHERE {invalid_source_type_where(canonical_types)}{iso.and_clause}""",
            iso.params,
        )
    )[0][0]
    if bad == 0:
        return []
    issue: dict = {"type": "invalid_source_type", "count": bad}

    # locked = 0 mirrors every sibling fixer (bug-098 invariant), and the same
    # rows are read whether or not this run repairs them: the severity below
    # depends on what a fix WOULD do, so a check that only looked when fixing
    # would report a different verdict on alternate calls over identical data.
    rows = await db.execute_fetchall(
        f"""SELECT id, source FROM memories
            WHERE {invalid_source_type_where(canonical_types)}
            AND locked = 0{iso.and_clause}
            LIMIT ?""",
        # bug-376: one row past the cap. Exhaustion used to be decided by
        # `len(rows) < CAP`, which calls a scan that returned exactly the cap --
        # an exhaustive one -- truncated, so a converged fix run still answered
        # with a classified count, a null repairable and the run-again hint.
        # Asking for the extra row makes the question "is there more" instead of
        # a count that is ambiguous at exactly the boundary; it is then dropped,
        # so classification still walks at most the cap.
        (*iso.params, INVALID_SOURCE_CLASSIFY_CAP + 1),
    )
    classified_all = len(rows) <= INVALID_SOURCE_CLASSIFY_CAP
    rows = rows[:INVALID_SOURCE_CLASSIFY_CAP]
    repairs: list[tuple[int, dict]] = []
    unmapped = 0
    for row_id, raw in rows:
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        # bug-928: json_valid() accepts nesting json.loads on Python 3.11 cannot read (RecursionError).
        except (json.JSONDecodeError, TypeError, RecursionError):
            # A row nested deeper than json.loads can read is valid to SQLite, so
            # invalid_json never reports it; it stays counted here as unmapped
            # rather than crashing the whole check. For any other parse failure,
            # invalid_json handles the surrounding case; leave the row
            # so that check surfaces it, and don't count it as mapped.
            unmapped += 1
            continue
        new_source, was_mapped = normalize_source(parsed)
        if not was_mapped:
            unmapped += 1
            continue
        repairs.append((row_id, new_source))

    if fix:
        # Per-row rather than one UPDATE because the mapping is value-dependent
        # — the shape a row lands on is a function of its current source, not a
        # single canonical sentinel.
        for row_id, new_source in repairs:
            await db.execute(
                "UPDATE memories SET source = ? WHERE id = ? AND locked = 0",
                (json.dumps(new_source), row_id),
            )
        issue["mapped"] = len(repairs)
        issue["unmapped"] = unmapped
        # bug-139: `count` spans every offending row, but the repair only
        # touches locked = 0 rows (bug-098 invariant). Surface the remainder so
        # mapped + unmapped + locked reconciles with count instead of reading
        # as "found N, processed 0" when the offenders are locked.
        #
        # Counted, not derived as `bad - len(rows)`: subtraction made the
        # reconciliation an identity that held for any predicate, so the test
        # asserting it could not fail (a C5 mutant produced locked = -2 and the
        # sum still matched). An independent COUNT is also the only form that
        # survives the classification cap.
        issue["locked"] = (
            await db.execute_fetchall(
                f"""SELECT COUNT(*) FROM memories
                    WHERE {invalid_source_type_where(canonical_types)}
                    AND locked = 1{iso.and_clause}""",
                iso.params,
            )
        )[0][0]
        # bug-210: the repair loop above is bounded by the classification cap, so
        # a single fix run on a 5000-row backlog stops at 1000 and its response —
        # "mapped: 1000" — reads as convergence. This is the number that says
        # otherwise: unlocked offenders still standing AFTER this run's repairs.
        # Recounted, not derived (the bug-139 rule two comments up): a fresh
        # COUNT is the only form that is true whatever the cap, the mapping, or
        # a repair that failed to take. On an uncapped run it equals `unmapped`
        # — rows more runs will never fix; past the cap it exceeds it — rows
        # another run WILL classify.
        issue["remaining"] = (
            await db.execute_fetchall(
                f"""SELECT COUNT(*) FROM memories
                    WHERE {invalid_source_type_where(canonical_types)}
                    AND locked = 0{iso.and_clause}""",
                iso.params,
            )
        )[0][0]

    if not classified_all:
        issue["classified"] = len(rows)
    # 2.5.5: this check's local de-escalation became the registry-wide
    # `repairable` contract, so it now only reports what a fix would write and
    # run_health_checks owns the verdict. None past the classification cap: the
    # sample is incomplete, and an unknown is not evidence that nothing can be
    # done (the reason the local rule stayed at warn there too).
    issue["repairable"] = len(repairs) if classified_all else None
    if fix and not classified_all:
        # bug-210: past the cap, the one wrong reading of this response is "fix
        # ran, therefore done". Say the opposite in words next to the number.
        issue["hint"] = (
            f"repair is bounded by the classification cap "
            f"({INVALID_SOURCE_CLASSIFY_CAP} rows per run); `remaining` counts "
            "the unlocked offenders still standing — run fix again until it "
            "stops decreasing"
        )
    if not repairs and classified_all:
        # The generic dispatcher hint is true but says less than this one, and
        # the policy only setdefaults, so the specific text wins.
        issue["hint"] = (
            "No offending row can be canonicalised without inventing a producer "
            "discriminator (see normalize_source). Repair is a reviewed migration, "
            "not a maintenance action"
            + (
                "; every offending row is locked, so unlock them first"
                if not rows and bad
                else ""
            )
        )
    return [issue]


async def check_anonymous_source(db, agent_id: str, fix: bool) -> list[dict]:
    """Memories with no producer attribution (info: a gap, not a defect).

    Two shapes, reported together because they mean the same thing and split
    because only one of them can be repaired:

    - the ``{"type":"User","id":"","name":""}`` sentinel, whose name deep_check
      can sometimes recover from a ``[name] `` content prefix;
    - the anonymous ``{}`` (and its legacy JSON ``null`` twin), which is what
      ``store`` records for an omitted source.

    The second was reported by nothing at all until 2.5.4. bug-187 removed it
    from ``invalid_source_type`` — correctly, since a documented way to say
    "producer unknown" is not a contract violation — and the removal left it in
    no other check, while ``invalid_source_type_where``'s docstring said the
    exclusion did not make it invisible. Measured: a corpus of three ``{}`` rows
    produced issue types ``['missing_profile', 'null_embedding']`` and nothing
    else. It is counted here rather than given its own check because an operator
    asking "how much of this corpus has no attribution?" wants one number.
    """
    iso = isolation_where(agent_id=agent_id or None)
    # bug-144: same malformed-JSON hazard as check_invalid_source_type — a single
    # non-JSON source row makes json_extract raise and the outer except reports
    # the whole agent clean. json_valid(source) MUST lead so SQLite's
    # left-to-right AND short-circuit skips json_extract on malformed rows (they
    # stay check_invalid_json's responsibility). No except around the counts,
    # as in check_invalid_source_type (the bug-380 rule): a failed count is a
    # crashed check for the runner to report, not an unattributed-free corpus.
    anon = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM memories
                WHERE json_valid(source)
                AND json_extract(source, '$.type') = 'User'
                AND json_extract(source, '$.id') = ''
                AND json_extract(source, '$.name') = ''{iso.and_clause}""",
            iso.params,
        )
    )[0][0]
    unattributed = (
        await db.execute_fetchall(
            f"""SELECT COUNT(*) FROM memories
                WHERE json_valid(source)
                AND (json_type(source) IS 'null'
                     OR (json_type(source) = 'object'
                         AND (SELECT COUNT(*) FROM json_each(memories.source)) = 0))
                {iso.and_clause}""",
            iso.params,
        )
    )[0][0]
    if anon == 0 and unattributed == 0:
        return []
    issue: dict = {"type": "anonymous_source", "count": anon + unattributed}
    if unattributed:
        # Split out because the hint below does not apply to them: there is no
        # name to recover into a shape that never claimed one.
        issue["unattributed"] = unattributed
    if anon:
        # Name the scoped call: deep_check with no checks runs every deep
        # repair, and short_content's repair deletes rows -- following this hint
        # must repair attribution and nothing else.
        issue["hint"] = (
            "Use deep_check(agent_id, fix=true, checks=['anonymous_source']) "
            "to recover names from content"
        )
    return [issue]


def _server_path(path: str, agent_id: str) -> dict:
    """``{"path": path}`` for the whole-database report, ``{}`` for a scoped one.

    Where the server keeps its files is the operator's view. The unscoped report
    is that view (under ACL it takes read on every agent), while an agent-scoped
    call needs read on one agent only, and every other figure it gets is about
    that agent alone (the bug-062 rule). The finding still reaches it; the host
    layout does not.
    """
    return {} if agent_id else {"path": path}


def _without_server_path(text: str, path: str, agent_id: str) -> str:
    """``text`` with ``path`` cut down to its file name for an agent-scoped report.

    An OS error carries the path it failed on, so the finding's own message would
    otherwise put back the path ``_server_path`` left out. It prints that path
    through ``repr``, which doubles every backslash (each separator on Windows),
    so the path is cut in that spelling too (bug-1001).
    """
    if not agent_id:
        return text
    return without_host_path(text, path)


def without_host_path(text: str, path: str | None) -> str:
    """``text`` with ``path`` cut down to its file name.

    bug-1001, bug-1011: an OS error quotes the file name with repr(), which doubles
    every backslash (every Windows path), so that spelling is cut as well as the
    plain one, each to the name as it spells it.
    """
    if not path:
        return text
    name = os.path.basename(path)
    text = text.replace(repr(path)[1:-1], repr(name)[1:-1])  # bug-1001: as an OS error spells it
    return text.replace(path, name)


def _without_server_folder(text: str, agent_id: str) -> str:
    """``text`` with the database's folder cut away for an agent-scoped report.

    For text no check chose, such as a crashed check's exception (bug-1001): an
    OS error names the file it failed on, and the files this package places
    (the database, its sidecars, the index files) sit in the database's folder.
    A file there is cut to its own name, without the folder's, which is the
    account's name where the database sits in a home directory; the folder
    named alone is cut to its name. The full path goes first, so a relative one
    cannot leave its parents behind.
    """
    db = os.path.abspath(config.DB_PATH)
    folder = os.path.dirname(db)
    # The folder ending in a separator has an empty name, so a file of it keeps only its own.
    for path in (db, config.DB_PATH, os.path.join(folder, ""), folder):
        if path != os.path.dirname(path):  # never the root, whose name is empty
            text = _without_server_path(text, path, agent_id)
    return text


async def check_operating_context_parse(db, agent_id: str = "", fix: bool = False) -> list[dict]:
    """Sidecar present but unusable (v2.5.1 §8). The feature degrades to dormant
    rather than failing the boot, so this finding is the only surface where a
    config typo becomes visible. fix is a human editing the file — never automatic."""
    state = operating_context.load_state()
    if state["present"] and state["parse_error"]:
        return [
            {
                "type": "operating_context_parse_error",
                **_server_path(state["path"], agent_id),
                "detail": _without_server_path(state["parse_error"], state["path"], agent_id),
                "hint": "operating context is dormant until the sidecar parses; edit the file",
            }
        ]
    return []


async def check_operating_context_size(db, agent_id: str = "", fix: bool = False) -> list[dict]:
    """Instructions summary over the fixed-cost budget (v2.5.1 §4/§8). The summary
    is injected into every client session at initialize — treat it like CLAUDE.md
    budget, not like a doc."""
    state = operating_context.load_state()
    if state["summary_len"] > operating_context.SUMMARY_WARN_CHARS:
        return [
            {
                "type": "operating_context_summary_oversized",
                **_server_path(state["path"], agent_id),
                "summary_len": state["summary_len"],
                "budget": operating_context.SUMMARY_WARN_CHARS,
                "hint": "move detail into [[doctrine]] sections (served via get_operating_context)",
            }
        ]
    return []


async def check_vector_fallback_config(db, agent_id: str = "", fix: bool = False) -> list[dict]:
    """bug-180: remote vector search with no local BLOBs has no fallback, and
    nothing said so.

    ``_search_vector`` treats the local cosine scan as the safety net for a remote
    ``/search`` outage: the remote answer of ``None`` means "not answered", and the
    scan runs. That scan reads ``embedding IS NOT NULL``, so under remote mode with
    ``CPERSONA_STORE_BLOB=false`` it matches nothing — the net is empty by
    construction. A ``/search`` fault while ``/embed`` still answers therefore
    returns zero vector hits, and the degraded advisory stays silent because it
    observes the embed boundary only (``health`` scopes itself there by design;
    widening that contract is a separate decision, not this check's job).

    Report-only, ``info``: the configuration is legitimate — it trades local disk
    for the remote index. What was missing is the operator being able to see the
    trade from the maintenance surface instead of from a recall that quietly lost
    its vector arm. The counts are agent-scoped like every other data figure here
    (the bug-062 rule), so this never discloses another agent's corpus size.
    """
    if _blobs_are_stored():
        return []
    iso = isolation_where(agent_id=agent_id or None)
    total = (
        await db.execute_fetchall(f"SELECT COUNT(*) FROM memories WHERE 1=1{iso.and_clause}", iso.params)
    )[0][0]
    with_blob = (
        await db.execute_fetchall(
            f"SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL{iso.and_clause}", iso.params
        )
    )[0][0]
    return [
        {
            "type": "no_local_vector_fallback",
            "vector_search_mode": VECTOR_SEARCH_MODE,
            "store_blob": STORE_BLOB,
            "memories": total,
            "memories_with_local_embedding": with_blob,
            # bug-371: the hint stated the risk as an outage, which is true
            # only when the remote arm is armed at all. With no /search
            # endpoint configured — the shape an api-mode embedding
            # configuration leaves, since http_url is unset there — neither arm
            # holds a vector for any row, permanently rather than during an
            # outage, and the operator reading this line was told to wait out a
            # fault that is not what is happening.
            "hint": (
                (
                    "a remote /search outage leaves recall with FTS/keyword only; "
                    "set CPERSONA_STORE_BLOB=true to arm the local scan"
                )
                if _remote_vector_arm_armed()
                else (
                    "no local embedding is stored AND no remote /search endpoint is "
                    "configured, so recall has no vector arm at all — not during an "
                    "outage, but in this configuration: set CPERSONA_STORE_BLOB=true, "
                    "or configure the remote embedding endpoint this mode pushes to"
                )
            ),
        }
    ]


# Below this many embedded rows the contiguous index is not worth mentioning:
# its absence costs a scan that is already fast at that size, and an info line
# every operator has to learn to ignore is worse than silence.
INDEX_MATTERS_ROWS = 1000

# A tail this large relative to the indexed rows means the rebuild is overdue.
# The tail is read exactly on every query, so it is the design's own unit of
# staleness: a late rebuild never returns a wrong answer, it grows this number
# and the latency with it.
INDEX_TAIL_RATIO = 0.2


INDEX_TABLES = ("memories", "episodes")


def _indexed_rows_in_scope(index, agent_id: str) -> int:
    """How many of the rows a derived index file holds belong to the checked agent.

    One file holds every agent's rows, so ``index.count`` is a size of the whole
    store. An agent-scoped call needs read on that agent alone and every other
    figure it gets is about that agent (the bug-062 rule, as bug-058 applied it to
    the stats), so it is told its own rows: the file records each row's agent.
    The whole-store call keeps the file's count.
    """
    if not agent_id:
        return int(index.count)
    import numpy as np

    from cpersona import vector_index

    return int(np.count_nonzero(index.agent_code == vector_index._code_of(index.agents, agent_id)))


async def check_vector_index(db, agent_id: str = "", fix: bool = False) -> list[dict]:
    """Report what the contiguous embedding index is doing, or why it is not.

    Every way that index can stop being used is silent by construction — that is
    what makes falling back safe, and it is also what makes the condition
    invisible. A file deleted, a file that no longer holds together, or a corpus
    whose embedding width moved: in all three the answers stay correct and only
    the latency changes, so nothing downstream has a reason to complain. Without
    a line here, an index that died a week ago reads as "somehow not faster".

    Report-only. Four states, deliberately not one:

    - **absent** — the ordinary state before the first build and after a
      deletion, and NOT a defect. Reported as ``info`` only once the corpus is
      large enough for the index to be worth having; below that, silence.
    - **unusable** — the file exists and does not hold together. ``warn``: reads
      are still correct, so this is degradation rather than a broken contract,
      but somebody has to hear about it.
    - **dimension drift** — the corpus no longer matches what the index was built
      for, which is what a model swap looks like from here. ``warn`` for the same
      reason.
    - **log refused** — the change log cannot say which rows the file holds have
      changed since the build (bug-514), so every query goes to the scan. ``warn``.

    A fifth line reports a healthy index whose tail has grown past
    ``INDEX_TAIL_RATIO``, which is the one form of staleness this design admits.

    One index per table, and the same four states for each: the episode scan is
    served from its own file, and the two can be in different states (built
    nightly for one, never for the other). Every finding names its ``table``.
    """
    # Nested rather than module-level: the severity inventory
    # (tests/test_superauditor_findings.py) walks each ``check_*`` runner's own
    # body for the severities it stamps, and a helper outside it would hide them.
    async def one(table: str) -> list[dict]:
        from cpersona import vector_index

        iso = isolation_where(agent_id=agent_id or None)
        embedded = (
            await db.execute_fetchall(
                f"SELECT COUNT(*) FROM {table} WHERE embedding IS NOT NULL{iso.and_clause}",
                iso.params,
            )
        )[0][0]

        try:
            index = vector_index.cached_index(table)
        except vector_index.IndexUnusable as exc:
            return [
                {
                    "type": "vector_index_unusable",
                    "severity": "warn",
                    "table": table,
                    # bug-921: the loader's message begins with the file's full path.
                    "detail": _without_server_path(str(exc), vector_index.index_path(table), agent_id),
                    "hint": "delete the file; it is a derived artifact and is rebuilt, never repaired",
                }
            ]

        if index is None:
            if embedded < INDEX_MATTERS_ROWS:
                return []
            # Still ``info`` at any size, and deliberately so: no index is a state
            # the operator chose (or was never told about), not a fault, and the
            # scan it leaves recall on is correct. What changes with size is the
            # price, so the price is what the line carries -- in bytes read per
            # query rather than in a severity, because a warning about a
            # configuration the operator selected teaches operators to ignore
            # warnings. The scan reads at most the window, so a corpus beyond
            # ``MAX_MEMORIES`` pays for the window, not for the corpus.
            from cpersona.config import MAX_MEMORIES

            width_row = await db.execute_fetchall(
                f"SELECT length(embedding) FROM {table}"
                f" WHERE embedding IS NOT NULL{iso.and_clause} LIMIT 1",
                iso.params,
            )
            width = int(width_row[0][0]) if width_row and width_row[0][0] else 0
            scanned = min(embedded, MAX_MEMORIES)
            per_query = scanned * width
            return [
                {
                    "type": "vector_index_absent",
                    "table": table,
                    f"{table}_with_local_embedding": embedded,
                    "rows_scanned_per_query": scanned,
                    "embedding_bytes_read_per_query": per_query,
                    "hint": (
                        f"the local vector scan reads {table} embeddings from SQLite row by row: "
                        f"about {per_query / 1_000_000:.0f} MB per query at this size "
                        "(measured 604 ms per query at 100,000 rows of 768 dimensions on the "
                        "reference machine, against 77 ms with the index); "
                        "building the contiguous index removes that cost: "
                        f"python -m cpersona.vector_index --db <path> --table {table} build"
                    ),
                }
            ]

        # The widths the corpus actually holds. More than one means a model swap is
        # in flight: the builder declines while that is true, because the live scan
        # windows before it skips foreign-width rows and a single-width index cannot
        # reproduce that window.
        # Deliberately global, unlike the counts above: the builder declines while
        # ANY row in the table carries another width, so an agent-scoped question
        # would answer "no drift" about a corpus the builder is refusing. A width is
        # not corpus content, so this discloses nothing agent-scoped (the bug-062
        # rule is about sizes and contents).
        all_axes = isolation_where(agent_id=None)
        widths = {
            r[0]
            for r in await db.execute_fetchall(
                f"SELECT DISTINCT length(embedding) FROM {table}"
                f" WHERE embedding IS NOT NULL{all_axes.and_clause}",
                all_axes.params,
            )
        }
        if widths and widths != {index.dim * 4}:
            return [
                {
                    "type": "vector_index_dimension_drift",
                    "severity": "warn",
                    "table": table,
                    "index_dim": index.dim,
                    "corpus_widths_bytes": sorted(widths),
                    "hint": (
                        "the index is not being used; rebuild it once the corpus carries "
                        "one embedding width again"
                    ),
                }
            ]

        # bug-514: the rows the index holds that changed since the build -- a
        # vector replaced or cleared, an axis or a time rewritten, the row deleted
        # (bug-315 measured the last one going unreported) -- are named by the
        # change log, and every query reads them live. When the log cannot vouch
        # for the file, every query is handed back to the scan, which is this
        # check's business to report. Read globally because the log is one object;
        # the ids reach the finding only through counts filtered to the checked
        # scope below, so no other agent's size is reported (the bug-062 rule).
        changed, refusal = await vector_index.changed_since_build(db, index, table)
        if changed is None:
            return [
                {
                    "type": "vector_index_log_refused",
                    "severity": "warn",
                    "table": table,
                    "reason": refusal,
                    "detail": vector_index.LOG_REFUSALS[refusal],
                    "hint": (
                        "the index is not being used; every query reads the scan until it "
                        f"is rebuilt: python -m cpersona.vector_index --db <path> --table {table} build"
                    ),
                }
            ]

        tail = (
            await db.execute_fetchall(
                f"SELECT COUNT(*) FROM {table} WHERE id > ? AND embedding IS NOT NULL{iso.and_clause}",
                (index.watermark, *iso.params),
            )
        )[0][0]
        # bug-388: the threshold is on every row a query reads exactly, not only
        # the rows written since the build. The build's named holes are read by id
        # on every query once they carry an embedding -- and filling a NULL
        # embedding is what check_health(fix=True) does -- so counting the tail
        # alone let the ordinary repair create a per-query cost this check never
        # reported. One definition, shared with `vector_index status`.
        read_exactly = await vector_index.rows_read_exactly(db, index, table, iso, changed)
        if index.count and read_exactly > index.count * INDEX_TAIL_RATIO:
            return [
                {
                    "type": "vector_index_tail_grown",
                    "table": table,
                    # The checked agent's share of the file, like every other
                    # figure here; the threshold above stays on the file.
                    "indexed_rows": _indexed_rows_in_scope(index, agent_id),
                    "rows_past_watermark": tail,
                    "rows_read_exactly": read_exactly,
                    "hint": (
                        "rebuild the index; the rows it cannot answer for -- written or changed "
                        "since the build, or named by it as holes -- are read exactly on every query"
                    ),
                }
            ]
        return []

    issues: list[dict] = []
    for table in INDEX_TABLES:
        issues.extend(await one(table))
    return issues


async def check_coarse_index(db, agent_id: str = "", fix: bool = False) -> list[dict]:
    """The coarse index, while a setting reads it; under ``fix``, the file built again.

    Two settings read the one-bit index (docs/BINARY_COARSE_SEARCH_DESIGN.md):
    the far seats and the time cue's remainder, and only for records past the
    scan window. When the index cannot serve them they fall back to the live
    store, which reads the stored vector of every record past the window on
    every recall. The answers stay the same; the cost grows with the store
    instead of the window (measured 15.9 s a recall at 990,000 records past it,
    against 197 ms through the index). That fallback is silent by design, so
    the price is reported here, where a monitor reads health, before anyone has
    to notice it as latency.

    Silent unless one of those settings is on AND the scope holds records past
    the window: an index nothing reads is not worth a line. Then:

    - **absent** (warn, from ``INDEX_MATTERS_ROWS`` records past the window;
      under ``fix``, from the first, so the call the remainder hint names builds).
      Unlike the contiguous index's absence this is stamped: the operator turned
      on a setting whose cost, without the file, is the size of the store.
    - **unusable**, **dimension drift**, **log refused** (warn): a file exists
      and recall is not using it.

    The time cue's default mode (auto, since 2.6.4) reads the index too, but never
    falls back to the live store: without a usable file the remainder is simply
    not searched. When it is the only reader, the four states above cost no time
    and are reported unstamped (info): the store has outgrown what a time cue
    reaches, and building the file is what gives the reach back.
    - **tail grown** (the registry default, info): the file is used, and the rows
      it cannot answer for are read exactly on every recall.

    ``fix`` builds the file again in any state reported here: it is a derived artifact,
    never repaired. One file holds every agent's records, so the registry
    declares the repair cross-agent and the guard demands write on every agent
    for it. ``repairable`` is 1 (the one file) or 0 when the builder would
    decline, which is a corpus carrying two embedding widths mid-swap. The build
    commits on seams of its own, so it runs with no transaction held: a fix run
    reaches it only after its commit (``POST_COMMIT_REPAIRS``).

    Detection is all the findings surface does with this (the SuperAuditor
    boundary): whether a finding leads to ``check_health(fix=true)`` is the
    harness's decision, not the server's.
    """
    from cpersona import coarse_index, far_seats, vector_index

    # Whether any setting reads the file is the rule the store's state reports
    # by, so the two say the same of it.
    if not coarse_index.enabled():
        return []
    starts = []
    if config.FAR_SEATS_ENABLED:
        starts.append(far_seats.scan_start())
    if config.CUE_COARSE_MODE != "off":
        starts.append(vector.MAX_MEMORIES)
    start = min(starts)
    # Whether a reader pays the live store's price without the file. Only the default
    # cue mode reads it and does not: its states are then observations, not costs.
    live_price = config.FAR_SEATS_ENABLED or config.CUE_COARSE_MODE == "on"

    # A recall reads one agent's records, so the store's reach is the largest
    # agent's, not the total: the window applies per scope.
    iso = isolation_where(agent_id=agent_id or None)
    largest = await db.execute_fetchall(
        f"SELECT COUNT(*) AS n FROM memories WHERE embedding IS NOT NULL{iso.and_clause}"
        " GROUP BY agent_id ORDER BY n DESC LIMIT 1",
        iso.params,
    )
    far_rows = max(0, (largest[0][0] if largest else 0) - start)
    if far_rows == 0:
        return []

    hint = (
        "build the coarse index again: check_health(checks=['coarse_index'], fix=true), "
        "or python -m cpersona.vector_index --db <path> --table memories build"
    )
    # Deliberately global, as check_vector_index's are: the builder declines while
    # any row carries another width, and a width is not corpus content.
    all_axes = isolation_where(agent_id=None)
    widths = {
        r[0]
        for r in await db.execute_fetchall(
            f"SELECT DISTINCT length(embedding) FROM memories"
            f" WHERE embedding IS NOT NULL{all_axes.and_clause}",
            all_axes.params,
        )
    }
    repairable = 1 if len(widths) <= 1 else 0

    issue: dict | None = None
    try:
        index = coarse_index.cached_coarse_index("memories")
    except vector_index.IndexUnusable as exc:
        index = None
        issue = {
            "type": "coarse_index_unusable",
            "severity": "warn",
            # bug-921: the loader's message begins with the file's full path.
            "detail": _without_server_path(str(exc), coarse_index.index_path("memories"), agent_id),
            "rows_past_window": far_rows,
            "repairable": repairable,
            "hint": hint,
        }
    if issue is None and index is None:
        # Below the line the absence goes unreported, but a repair run still builds:
        # a time cue's remainder hint names this call from the first record past the
        # window, and a call that declines there is advice that does nothing.
        if far_rows < INDEX_MATTERS_ROWS and not fix:
            return []
        width = max(widths) if widths else 0
        issue = {
            "type": "coarse_index_absent",
            "severity": "warn",
            "rows_past_window": far_rows,
            "embedding_bytes_read_per_recall": far_rows * width,
            "repairable": repairable,
            "hint": (
                f"every recall reads the stored vectors of {far_rows} records past the window "
                f"from SQLite, about {far_rows * width / 1_000_000:.0f} MB, and the cost grows "
                f"with the store; {hint}"
            ),
        }
    if issue is None and widths and widths != {index.dim * 4}:
        issue = {
            "type": "coarse_index_dimension_drift",
            "severity": "warn",
            "index_dim": index.dim,
            "corpus_widths_bytes": sorted(widths),
            "repairable": repairable,
            "hint": "the index is not being used; build it again once the corpus carries one embedding width",
        }
    changed = None
    if issue is None:
        # bug-514: the rows the index holds that changed since the build, deleted
        # ones included, are named by the change log and read live. A log that
        # cannot vouch for the file sends every read back to the live store.
        changed, refusal = await vector_index.changed_since_build(db, index, "memories")
        if changed is None:
            issue = {
                "type": "coarse_index_log_refused",
                "severity": "warn",
                "reason": refusal,
                "detail": vector_index.LOG_REFUSALS[refusal],
                "repairable": repairable,
                "hint": f"the index is not being used; {hint}",
            }
    if issue is None:
        # The checked scope's rows, as check_vector_index counts them: a recall
        # reads one agent's records, and the store-wide count told a caller with
        # read on one agent how many rows every other agent had written since the
        # build. The threshold stays on the file, which is what a rebuild redoes.
        read_exactly = await vector_index.rows_read_exactly(db, index, "memories", iso, changed)
        if index.count and read_exactly > INDEX_TAIL_RATIO * index.count:
            issue = {
                "type": "coarse_index_tail_grown",
                "indexed_rows": _indexed_rows_in_scope(index, agent_id),
                "rows_read_exactly": read_exactly,
                "repairable": repairable,
                "hint": f"the rows written since the build are read exactly on every recall; {hint}",
            }
    if issue is None:
        return []
    if not live_price and issue.get("severity") == "warn":
        # Only the default cue mode reads the file, and it skips the remainder rather
        # than read the live store: no recall pays for this state, so it is unstamped,
        # and an absent file is described as the reach it costs, not as bytes read.
        del issue["severity"]
        if issue["type"] == "coarse_index_absent":
            del issue["embedding_bytes_read_per_recall"]
            issue["hint"] = (
                f"a time cue does not search the {far_rows} records past the window "
                f"without the index; {hint}"
            )

    if fix and repairable:
        await _rebuild_coarse_index(issue)
    return [issue]


async def _rebuild_coarse_index(issue: dict) -> None:
    """Build the coarse index from committed rows and stamp the outcome on ``issue``.

    Runs with no transaction held, as the operator command builds it (bug-550).
    The build reads every embedded record and writes no row; on the fix run's
    connection it held the write lock for that whole read, so every store,
    archive, queue drain and import, in this process and in every other one on
    the file, waited for it. It also read rows that run had not committed and
    published the file before the commit, so a run that then rolled back left a
    file without rows the rollback put back.

    The change log goes on in a commit of its own before the snapshot opens, so
    every write the snapshot does not see is logged and read live, and the log is
    pruned once the file is published (bug-514).
    """
    from cpersona import coarse_index, vector_index
    from cpersona.database import read_snapshot, transaction

    built: dict = {"built": False}
    await vector_index.start_logging()
    try:
        async with read_snapshot() as snap:
            built = await coarse_index.build_coarse_index(snap, "memories")
    except vector_index.IndexUnusable as exc:
        built = {"built": False, "reason": str(exc)}
    finally:
        if built.get("built"):
            await vector_index.prune_log()
        elif not any(os.path.exists(path) for path, _magic in vector_index._log_readers()):
            # A build that declined or failed leaves no file to read the log it turned on.
            async with transaction() as db:
                await vector_index.stop_logging(db)
    # Present on every fix run, so "not built" is an answer rather than an absence.
    issue["rebuilt"] = bool(built.get("built"))
    if issue["rebuilt"]:
        issue["build"] = {k: built[k] for k in ("count", "dim", "watermark", "bytes")}
    else:
        issue["build_declined"] = built.get("reason", "")


async def check_block_index(db, agent_id: str = "", fix: bool = False) -> list[dict]:
    """The block index file (docs/BLOCK_CANDIDATES_CONTRACT.md §3): whether recall can read it.

    Off, the one finding is a change log still running (a build from the command
    line turns it on), which charges every block write a row for a file nothing
    reads and grows with nothing to prune it. The repair stops it.

    On, a file that is absent, unusable or behind is reported, and not built here:
    a build reads every block row in a snapshot of its own and commits twice,
    which cannot happen inside the transaction a repair run holds. Info: every
    recall still gets its answer, from SQLite, at the price the file removes.
    """
    from cpersona import block_index, vector_index

    clock = await block_index._clock(db)
    if clock is None:
        return []
    if not block_index.enabled():
        if clock[0] != 1:
            return []
        issue = {
            "type": "block_log_without_index",
            "repairable": 1,
            "hint": (
                "the block change log is on while CPERSONA_BLOCK_INDEX is off, so every block "
                "write adds a row nothing reads; check_health(checks=['block_index'], fix=true) stops it"
            ),
        }
        if fix:
            issue["fixed"] = await block_index.stop_logging(db)
        return [issue]

    # Deliberately global: the file holds every agent's blocks.
    iso = isolation_where(agent_id=None)
    if not await db.execute_fetchall(
        f"SELECT 1 FROM record_blocks WHERE embedding_bits IS NOT NULL{iso.and_clause} LIMIT 1", iso.params
    ):
        return []
    hint = (
        "the server's queue builds it at startup and after it writes blocks; "
        "or python -m cpersona.block_index --db <path> build"
    )
    try:
        index = block_index.cached_block_index()
    except vector_index.IndexUnusable as exc:
        # bug-921: the loader's message begins with the file's full path.
        detail = _without_server_path(str(exc), block_index.index_path(), agent_id)
        return [{"type": "block_index_unusable", "detail": detail, "repairable": 0, "hint": hint}]
    if index is None:
        return [{
            "type": "block_index_absent",
            "repairable": 0,
            "hint": f"every recall reads the block rows from SQLite; {hint}",
        }]
    cookie = (await db.execute_fetchall("PRAGMA schema_version"))[0][0]
    if block_index._current(index, clock) and cookie == index.schema_cookie:
        return []
    issue = {
        "type": "block_index_behind",
        "repairable": 0,
        "hint": f"recalls read the block rows from SQLite until the file is built again; {hint}",
    }
    # bug-789: the change clock counts every agent's block writes, so the figure is
    # given to a whole-store call only. An agent-scoped call is told the file is
    # behind, not how much the other agents wrote since the build (the bug-062 rule).
    if not agent_id:
        issue["changes_since_build"] = max(0, clock[2] - index.built_seq)
    return [issue]


# Group and other. The owner's own bits are not a finding: a file this package
# placed is meant to be readable by the account running the server.
_OTHERS_MASK = stat.S_IRWXG | stat.S_IRWXO
_OTHERS_WRITE = stat.S_IWGRP | stat.S_IWOTH


# --- Reading the modes back -------------------------------------------------
#
# The primitives in fileperms decide what a NEW path starts as. What follows is
# their counterpart: naming the paths so something can look at what the ones
# already on disk actually are. Pre-creation cannot reach those -- an install
# that upgraded keeps the files it already had, deliberately -- so the only way
# an operator learns about them is if something enumerates them and says so.


class OwnedPath(NamedTuple):
    """A path this package places, and what reaching it would give someone."""

    path: str
    # "file" | "dir" | "private_dir": a directory only this package writes in,
    # which a repair narrows as it does a file (bug-1069).
    kind: str
    holds: str


def owned_paths() -> list[OwnedPath]:
    """Every path this package places, asked of the module that places it.

    Derived rather than listed: each entry calls the function that decides where
    the file goes, so moving one moves this with it. Paths that do not exist are
    included -- the caller decides what absence means, and a list that quietly
    dropped them could not tell "not created yet" from "not known about".

    One surface is deliberately absent. An export goes to a path its CALLER
    chooses; this package places it nowhere, and a reader cannot enumerate
    directories it was never told about. New exports are created owner-only like
    everything else here, so what is out of reach is the ones written before
    that -- named here rather than left as a silent hole in the list.
    """
    import glob as _glob

    from cpersona import block_index, coarse_index, config, recall_log, tool_surface, update_check, vector_index
    from cpersona.dashboard import remote as dashboard_remote

    db = config.DB_PATH
    if db == ":memory:":
        return []

    sidecar = f"{db}.calibration.json"
    out = [
        OwnedPath(db, "file", "every stored memory"),
        OwnedPath(f"{db}-wal", "file", "the memories not yet checkpointed into the database"),
        OwnedPath(f"{db}-shm", "file", "the shared-memory index for the write-ahead log"),
        OwnedPath(sidecar, "file", "the calibrated thresholds that decide recall breadth"),
        OwnedPath(update_check.cache_path(), "file", "the cached release verdict"),
        OwnedPath(tool_surface.record_path(), "file", "whether the store is new, and what its owner chose for it"),
        OwnedPath(config.alias_ledger_path(), "file", "which memory space each caller reaches"),
    ]
    out += [
        OwnedPath(vector_index.index_path(table), "file", f"an embedding of every {table} row")
        for table in ("memories", "episodes")
    ]
    # The one-bit indexes beside it hold the sign bits of every embedding and the
    # agent / project / channel codes of every row, so they are as private as the
    # vectors they were cut from.
    out += [
        OwnedPath(coarse_index.index_path(table), "file", f"the embedding sign bits of every {table} row")
        for table in ("memories", "episodes")
    ]
    out.append(OwnedPath(block_index.index_path(), "file", "the embedding sign bits of every block row"))
    # bug-917: the dashboard's key signs its session cookies and the local
    # dashboard's sign-in proofs.
    out.append(OwnedPath(dashboard_remote.key_path(db), "file", "the key that signs dashboard sessions and sign-in proofs"))
    # The sessions of people signed in on the remote dashboard's page, with the
    # refresh tokens that renew them (dashboard/sign_in.py).
    from cpersona.dashboard import sign_in as dashboard_sign_in

    signed_in = dashboard_sign_in.path_for(db)
    out += [
        OwnedPath(signed_in, "file", "the dashboard's sign-in sessions and their refresh tokens"),
        OwnedPath(f"{signed_in}-journal", "file", "the dashboard's sign-in sessions while they are written"),
    ]
    # The history beside the store: its writes, and each query's text when recalls are
    # logged (recall_log.py).
    log = recall_log.log_path()
    if log:
        out += [
            OwnedPath(
                log, "file",
                "which records were written and when, and of the recalls that were recorded the text of "
                "the recent queries and their traces",
            ),
            OwnedPath(f"{log}-wal", "file", "the recall log's write-ahead log"),
            OwnedPath(f"{log}-shm", "file", "the shared-memory index for the recall log's write-ahead log"),
        ]
    # Written by _backup_calibration_sidecar under a name it mints, so the
    # pattern is the only way to name them; it is the one the pruner uses.
    out += [
        OwnedPath(p, "file", "a previous generation of the calibrated thresholds")
        for p in sorted(_glob.glob(f"{_glob.escape(sidecar)}.before-*"))
    ]
    directory = os.path.dirname(db)
    if directory:
        out.append(OwnedPath(directory, "dir", "the files above"))
    # The local services' records (service.py): each holds the token that reaches a
    # service, and through it that service's store; the logs hold what the services
    # wrote, and a hold the path of a store kept stopped. Named by pattern, since a
    # record is named for a store and a version.
    from cpersona import service

    services = service.service_dir()
    for pattern, holds in (
        ("*.json", "the token that reaches a local service and its store"),
        ("*.log", "what a local service wrote to its log"),
        ("*.hold", "which store the user keeps stopped, by its path"),
    ):
        out += [OwnedPath(p, "file", holds) for p in sorted(_glob.glob(os.path.join(_glob.escape(services), pattern)))]
    out.append(OwnedPath(services, "dir", "the local services' records and logs"))
    # The dashboard's list of stores (known_stores.py) holds the settings each
    # store's local service runs with, API keys among them.
    from cpersona import known_stores

    out.append(OwnedPath(known_stores.path(), "file", "the stores the dashboard opens, and the settings their services run with"))
    # bug-1069: the per-user folder those two sit in by default. Named only while
    # this package places something in it: a folder the operator moved them to is
    # the operator's, and narrowing it would reach past what this package put there.
    home = os.path.dirname(os.path.expanduser(service.DEFAULT_DIR))
    if any(_within(placed, home) for placed in (services, known_stores.path())):
        out.append(OwnedPath(home, "private_dir", "the local services' records and the stores the dashboard opens"))
    return out


def _within(path: str, directory: str) -> bool:
    # Both sides go through commonpath, so they are spelled alike: on POSIX it folds a
    # leading "//" that abspath keeps, and on Windows it compares without case but
    # answers in the first path's spelling.
    directory = os.path.abspath(directory)
    try:
        common = os.path.commonpath([os.path.abspath(path), directory])
    except ValueError:  # on different drives
        return False
    return os.path.normcase(common) == os.path.normcase(os.path.commonpath([directory]))


async def check_file_permissions(db, agent_id: str = "", fix: bool = False) -> list[dict]:
    """Files this package placed that every local account can reach.

    Creating a file owner-only settles the ones this version made. An install
    that upgraded keeps the 0644 files it already had, and that is deliberate:
    an existing file's mode belongs to the operator who set it, so a version bump
    does not reach in and change it. What was missing is the other half --
    something that SAYS so. The warning that ships with pre-creation looks at the
    database, once, into a log, and at nothing else; the ``-wal`` beside it holds
    the memories not yet checkpointed, the calibration sidecar decides recall
    breadth, and the alias ledger decides whose memory space a caller reaches.

    ``fix`` narrows a file to ``0600`` and never widens one. That does not
    contradict the ruling above: leaving the mode alone is what a version bump
    does on its own, and this runs because an operator asked for repairs. It is
    worth knowing before asking, so the hint says so on every finding.

    Directories are reported and never chmod-ed. A ``0600`` file inside a
    ``0755`` directory is still unreadable by anyone else, so the file mode is
    the control that matters -- and the directory can hold files this package did
    not place, which narrowing it would reach past. The one exception is the
    per-user folder (``~/.cpersona``) while this package places its files there:
    only this package writes in it, so ``fix`` narrows it to ``0700`` (bug-1069).

    The whole check declines where permission bits are not the access control
    (``fileperms.mode_bits_are_enforced``). Scoring bits nothing enforces would
    report every install on such a platform as reachable by everyone and offer a
    repair that changes nothing -- a finding that is a property of the platform,
    not of the corpus.
    """
    if not fileperms.mode_bits_are_enforced():
        return []

    issues: list[dict] = []
    for owned in owned_paths():
        try:
            mode = stat.S_IMODE(os.stat(owned.path).st_mode)
        except OSError:
            # Absent is the ordinary state for most of these, and a path this
            # process cannot stat is one it cannot have an opinion about either.
            continue
        if not mode & _OTHERS_MASK:
            continue

        issue = {
            # Spelled, not derived from `kind`: an issue type is what an
            # operator greps for, and deriving it from an internal enum lets a
            # rename there change it without anything saying so.
            "type": (
                "directory_reachable_by_other_accounts"
                if owned.kind in ("dir", "private_dir")
                else "file_reachable_by_other_accounts"
            ),
            **_server_path(owned.path, agent_id),
            "mode": f"{mode:04o}",
            "holds": owned.holds,
            "writable_by_others": bool(mode & _OTHERS_WRITE),
        }
        if owned.kind == "dir":
            # Nothing this check's fix writes, and a determined zero -- so the
            # repairable policy demotes it to info and marks it for review,
            # which is the honest verdict for a decision only an operator can
            # take. Its own hint replaces the generic "out of reach" text.
            issue["repairable"] = 0
            issue["hint"] = (
                "reported, not narrowed: this directory can hold files this "
                "package did not place, so chmod 700 it yourself once no other "
                "account needs to traverse it"
            )
            issues.append(issue)
            continue

        private_dir = owned.kind == "private_dir"
        issue["repairable"] = 1
        issue["hint"] = (
            f"check_health(fix=True) narrows this to {'0700' if private_dir else '0600'}; if the mode was "
            "widened deliberately -- a backup reader in the same group, say -- "
            "do not run the fix"
        )
        if fix:
            try:
                os.chmod(owned.path, fileperms.PRIVATE_DIR_MODE if private_dir else fileperms.PRIVATE_FILE_MODE)
                issue["fixed"] = True
            except OSError as exc:
                # Reported rather than raised: one unwritable path must not cost
                # the operator the rest of the repair pass.
                issue["fixed"] = False
                issue["fix_error"] = _without_server_path(str(exc), owned.path, agent_id)
        issues.append(issue)
    return issues


#: Records one fix run builds nodes for. Building is one token report per node plus
#: the node embeddings, all done before the write lock is taken, so the cap bounds
#: how long a fix run spends on the network rather than how long it holds the lock.
#: A corpus with more records past the window converges over successive runs.
NODE_REPAIR_RECORD_CAP = 50


def _node_report_available() -> bool:
    return nodes.token_report_available()


async def _prepare_first(candidates: list, prepare, cap: int, label: str) -> tuple[list, int]:
    """Prepare the first ``cap`` candidates; ``(prepared, failed)``.

    ``prepare`` takes a candidate's fields and returns the build, or None when there
    is nothing to build. One record's failure must not cost the rest, so it is
    counted and passed over. bug-483: shared by the node and block scans, which
    carried the same loop twice.
    """
    prepared, failed = [], 0
    for candidate in candidates[:cap]:
        try:
            built = await prepare(*candidate)
        except Exception as e:
            logger.warning("%s build failed for %s:%s: %s", label, candidate[0], candidate[1], e)
            failed += 1
            continue
        if built is not None:
            prepared.append(built)
    return prepared, failed


async def _missing_issue(db, issue_type: str, scan: dict, fix: bool, write, cap: int) -> list[dict]:
    """The finding for a scan's ``missing`` candidates, and under ``fix`` the writes.

    bug-483: shared by missing_nodes and missing_blocks, which built the same
    finding and ran the same write loop in two copies.
    """
    missing = scan["missing"]
    if not missing:
        return []
    issue = {
        "type": issue_type,
        "count": len(missing),
        "memories": sum(1 for kind, *_ in missing if kind == "mem"),
        "episodes": sum(1 for kind, *_ in missing if kind == "ep"),
        # Bounded by one run's reach, like null_embedding: the rest converge on later runs.
        "repairable": min(len(missing), cap),
    }
    if fix:
        built = 0
        for prepared in scan["prepared"]:
            if await write(db, prepared):
                built += 1
        # Zero is an outcome under fix (bug-379), so the key is always present then.
        issue["built"] = built
        if scan["failed"]:
            issue["build_failed"] = scan["failed"]
    return [issue]


async def _scan_missing_nodes(candidates: list, prepare: bool) -> dict:
    """Which candidates run past the window; optionally build the first cap of them.

    Network I/O only. Returns {"unknown": bool} when the report did not come back --
    true when one was expected (an http backend), false when this transport never
    has one. Otherwise {"missing": [...], "prepared": [...], "failed": n}, where
    ``prepared`` holds divisions for at most NODE_REPAIR_RECORD_CAP records.
    """
    missing = await nodes.overflowing(candidates)
    if missing is None:
        return {"unknown": getattr(vector._embedding_client, "mode", "") == "http"}
    prepared, failed = [], 0
    if prepare:
        prepared, failed = await _prepare_first(missing, nodes.prepare_nodes, NODE_REPAIR_RECORD_CAP, "node")
    return {"missing": missing, "prepared": prepared, "failed": failed}


async def prefetch_missing_nodes(agent_id: str = "") -> dict | None:
    """The fix run's scan, with the network I/O outside any lock (bug-072's rule).

    The candidate query holds a read connection for its own statement only; the token
    report and the node embeddings run after it is released. None when this
    configuration has no token report to ask.
    """
    if not _node_report_available():
        return None
    await generation.refresh()  # bug-461: judge currency by the backend's current identity
    async with connection() as db:
        candidates = await nodes.records_without_current_nodes(db, isolation_where(agent_id=agent_id or None))
    return await _scan_missing_nodes(candidates, prepare=True)


async def check_missing_nodes(db, agent_id: str, fix: bool, embedding_cache=None) -> list[dict]:
    """Records past the embedding window whose overflow-tree nodes are missing.

    docs/OVERFLOW_TREE_DESIGN.md §3: the write path queues node construction, and
    this check is how everything else gets nodes -- records written before the
    feature, writes made with the queue disabled, builds that failed, and nodes left
    from another embedding model. The repair builds nodes and never modifies a record.

    Locked records are repaired too. The locked invariant (bug-098) is that a locked
    record is not rewritten or deleted; nodes are derived from its text and leave it
    untouched, and a locked record is the kind worth quoting well.

    Info, not warn: a record without nodes returns the same answers, quoted from its
    start instead of from its most relevant part.
    """
    if embedding_cache is not None and embedding_cache.get("nodes") is not None:
        scan = embedding_cache["nodes"]
    elif not _node_report_available():
        scan = None
    else:
        # No prefetch (a report-only run, or the checkup CLI): scan live on this connection.
        await generation.refresh()  # bug-461
        candidates = await nodes.records_without_current_nodes(db, isolation_where(agent_id=agent_id or None))
        scan = await _scan_missing_nodes(candidates, prepare=fix)
    if scan is None:
        return []
    if "missing" not in scan:
        if not scan["unknown"]:
            return []
        if embedding_service.held():
            return [
                {
                    "type": "missing_nodes",
                    "count": None,
                    "repairable": None,
                    "hint": (
                        "the user keeps the local embedding service stopped, so records past its window "
                        "cannot be found now. Nothing to repair: the nodes of what is stored meanwhile are "
                        "built by themselves once they start it (`cpersona embedding start`)"
                    ),
                }
            ]
        return [
            {
                "type": "missing_nodes",
                "count": None,
                "repairable": 0,
                "hint": (
                    "the embedding server did not report tokens, so records past its "
                    "window cannot be found; a server older than the token report "
                    "(CEmbedding 0.8.0) answers this way"
                ),
            }
        ]
    return await _missing_issue(db, "missing_nodes", scan, fix, nodes.write_nodes, NODE_REPAIR_RECORD_CAP)


#: Records one fix run builds blocks for, like NODE_REPAIR_RECORD_CAP and for the
#: same reason: every build is embedding requests, all made before the write lock is
#: taken, so the cap bounds how long a fix run spends on the network. A corpus with
#: more records to build converges over successive runs — or through the backfill
#: sweep, which keeps running on the queue whether or not anyone calls this.
BLOCK_REPAIR_RECORD_CAP = 50


def _block_build_available() -> bool:
    """Whether this deployment asked for blocks and can embed them.

    Not blocks.building_enabled(): that also needs the task queue, because the
    write path queues its builds. A fix run builds in-line, so a deployment with
    the queue off — the one whose blocks nothing else would ever build — is
    exactly the one this repair must still reach.
    """
    return config.BLOCK_BUILD_ENABLED and vector._embedding_client is not None


async def _scan_missing_blocks(candidates: list, prepare: bool) -> dict:
    """{"missing": [...], "prepared": [...], "failed": n}; the first cap prepared.

    Network I/O only when ``prepare``: finding the candidates is offline (the
    divider asks no model), so a report-only run costs no embedding request.
    """
    prepared, failed = [], 0
    if prepare and not embedding_service.held():
        prepared, failed = await _prepare_first(candidates, blocks.prepare_blocks, BLOCK_REPAIR_RECORD_CAP, "block")
    return {"missing": candidates, "prepared": prepared, "failed": failed}


async def prefetch_missing_blocks(agent_id: str = "") -> dict | None:
    """The fix run's scan, with the embedding requests outside any lock (bug-072's rule).

    None when the deployment has not asked for blocks or cannot embed them.
    """
    if not _block_build_available():
        return None
    await generation.refresh()  # bug-461
    async with connection() as db:
        candidates = await blocks.records_without_current_blocks(
            db, isolation_where(agent_id=agent_id or None)
        )
    return await _scan_missing_blocks(candidates, prepare=True)


async def check_missing_blocks(db, agent_id: str, fix: bool, embedding_cache=None) -> list[dict]:
    """Records that should hold blocks and hold no current set.

    docs/BLOCK_REACH_DESIGN.md §7: the write path queues construction and a
    bounded sweep builds the corpus that was there before, both on the queue.
    This check is how an operator sees how far that has got, and how blocks get
    built where the queue does not run. The repair builds blocks and never
    modifies a record, so locked records are repaired too.

    Nothing is reported, and nothing is built, unless the deployment turned block
    construction on: opt-in means a deployment that did not ask pays nothing,
    and a finding it could only act on by opting in would be noise.

    Info, not warn: a record without current blocks gives every answer it gave
    before blocks existed. Its tail is out of reach, which is the state the
    feature is opted into to change.
    """
    if not _block_build_available():
        return []
    if embedding_cache is not None and embedding_cache.get("blocks") is not None:
        scan = embedding_cache["blocks"]
    else:
        # No prefetch (a report-only run, or the checkup CLI): scan live on this connection.
        await generation.refresh()  # bug-461
        candidates = await blocks.records_without_current_blocks(
            db, isolation_where(agent_id=agent_id or None)
        )
        scan = await _scan_missing_blocks(candidates, prepare=fix)
    issues = await _missing_issue(db, "missing_blocks", scan, fix, blocks.write_blocks, BLOCK_REPAIR_RECORD_CAP)
    if embedding_service.held():
        for issue in issues:
            issue["repairable"] = 0
            issue["hint"] = (
                "Nothing to repair now: the user keeps the local embedding service stopped. Once "
                "they start it (`cpersona embedding start`) a sweep builds the blocks by itself"
            )
    return issues


class Check:
    """A registered health check: metadata + runner (see module docstring)."""

    __slots__ = ("name", "base_severity", "fix_capable", "runner", "cross_agent_fix")

    def __init__(self, name: str, base_severity: str, fix_capable: bool, runner, cross_agent_fix: bool = False):
        assert base_severity in SEVERITIES
        self.name = name
        self.base_severity = base_severity
        self.fix_capable = fix_capable
        self.runner = runner
        # Whether this check's repair writes rows outside the agent the call
        # names, or changes state every agent shares (a file holding all of
        # them, the mode of the database). Almost none do; the guard that
        # authorises `fix=true` needs to know which, because it can only
        # demand a permission that matches the reach of the write (bug-310).
        # Declared here, beside the runner, so a repair that widens its reach
        # and a guard that authorises it cannot drift apart the way they did.
        self.cross_agent_fix = cross_agent_fix


async def check_folder_unfiled(db, agent_id: str, fix: bool) -> list[dict]:
    """How many records of each project that has folders sit in none of them.

    info, never warn: filing is the agent's judgement and most records predate the
    folders, so an unfiled record is work an agent may choose to do, not a defect.
    Projects without a folder are not listed -- nobody has started organizing them.
    The refs themselves are read with list_memories' folder view.
    """
    iso = isolation_where(agent_id=agent_id or None, alias="f")
    scopes = await db.execute_fetchall(
        f"SELECT DISTINCT f.agent_id, f.project_id FROM folders f{iso.where} ORDER BY f.agent_id, f.project_id",
        iso.params,
    )
    issues: list[dict] = []
    for aid, project_id in scopes:
        counts = {}
        for kind, table in (("mem", "memories"), ("ep", "episodes")):
            rows = await db.execute_fetchall(
                f"SELECT COUNT(*), SUM(EXISTS (SELECT 1 FROM folder_members m WHERE m.ref = '{kind}:' || t.id)) "
                f"FROM {table} t WHERE t.agent_id = ? AND t.project_id = ?",
                (aid, project_id),
            )
            counts[kind] = (rows[0][0], rows[0][1] or 0)
        total = counts["mem"][0] + counts["ep"][0]
        filed = counts["mem"][1] + counts["ep"][1]
        if total > filed:
            issues.append({
                "type": "folder_unfiled", "agent_id": aid, "project_id": project_id,
                "unfiled": total - filed, "filed": filed,
            })
    return issues


async def check_folder_integrity(db, agent_id: str, fix: bool) -> list[dict]:
    """Mechanical faults in the declared folders, and the one repair that needs no judgement.

    A membership naming a record or folder that is gone, or a record of another
    agent or project, is removed by fix (the record becomes unfiled). A folder past
    the depth limit (after the limit was lowered), one whose parent is gone, one in
    a cycle, and an empty one are reported only: moving or deleting folders is the
    agent's call.
    """
    iso = isolation_where(agent_id=agent_id or None, alias="f")
    rows = await db.execute_fetchall(
        f"SELECT f.id, f.agent_id, f.project_id, f.parent_id FROM folders f{iso.where}", iso.params
    )
    by_id = {r[0]: r for r in rows}
    every = {r[0]: r for r in await db.execute_fetchall("SELECT id, agent_id, project_id, parent_id FROM folders")}
    issues: list[dict] = []

    bad_members: list[tuple[str, str]] = []
    member_rows = await db.execute_fetchall("SELECT ref, folder_id FROM folder_members")
    for ref, folder_id in member_rows:
        folder = every.get(folder_id)
        parsed = associations.parse_ref(ref)
        record = None
        if parsed:
            table = "memories" if parsed[0] == "mem" else "episodes"
            found = await db.execute_fetchall(f"SELECT agent_id, project_id FROM {table} WHERE id = ?", (parsed[1],))
            record = found[0] if found else None
        # A membership is the folder's agent's, or, with the folder gone, its record's;
        # one that names neither belongs to no agent and only an all-agent run sees it.
        owner = folder[1] if folder else record[0] if record else ""
        if agent_id and owner != agent_id:
            continue
        if folder is None or record is None:
            bad_members.append((ref, "dangling"))
        elif (record[0], record[1]) != (folder[1], folder[2]):
            bad_members.append((ref, "scope"))
    for reason, kind in (("dangling", "folder_member_dangling"), ("scope", "folder_member_scope")):
        refs = [ref for ref, why in bad_members if why == reason]
        if not refs:
            continue
        issue = {"type": kind, "count": len(refs), "refs": refs[:20], "repairable": len(refs)}
        if fix:
            for start in range(0, len(refs), 500):
                chunk = refs[start : start + 500]
                await db.execute(
                    f"DELETE FROM folder_members WHERE ref IN ({','.join('?' * len(chunk))})", chunk
                )
            issue["fixed"] = len(refs)
        issues.append(issue)

    too_deep, orphans, cycles = [], [], []
    for folder_id in by_id:
        depth, current, seen = 0, folder_id, set()
        while current != 0:
            if current in seen:
                cycles.append(folder_id)
                break
            seen.add(current)
            row = every.get(current)
            if row is None:
                orphans.append(folder_id)
                break
            depth += 1
            current = row[3]
        else:
            if depth > config.FOLDER_MAX_DEPTH:
                too_deep.append(folder_id)
    if too_deep:
        issues.append({"type": "folder_too_deep", "count": len(too_deep), "folder_ids": too_deep[:20],
                       "limit": config.FOLDER_MAX_DEPTH, "repairable": 0})
    if orphans:
        issues.append({"type": "folder_orphan", "count": len(orphans), "folder_ids": orphans[:20], "repairable": 0})
    if cycles:
        issues.append({"type": "folder_cycle", "count": len(cycles), "folder_ids": cycles[:20],
                       "severity": "critical", "repairable": 0})
    if by_id:
        empty = await db.execute_fetchall(
            f"SELECT f.id FROM folders f{iso.where}{' AND' if iso.where else ' WHERE'} "
            "NOT EXISTS (SELECT 1 FROM folder_members m WHERE m.folder_id = f.id) "
            "AND NOT EXISTS (SELECT 1 FROM folders c WHERE c.parent_id = f.id)",
            iso.params,
        )
        if empty:
            ids = [r[0] for r in empty]
            issues.append({"type": "folder_empty", "count": len(ids), "folder_ids": ids[:20],
                           "severity": "info", "repairable": 0})
    return issues


HEALTH_CHECKS: list[Check] = [
    Check("memory_annotation", "info", True, check_memory_annotation),
    Check("discord_mention", "info", True, check_discord_mention),
    # bug-097: oversized_content runs BEFORE duplicate_content — its truncation
    # rewrites content and can mint fresh duplicate groups, which the dup check
    # must still see within the same fix pass (the bug-059 residual re-run
    # reports them, but ordering lets a single pass converge).
    Check("oversized_content", "warn", True, check_oversized_content),
    Check("duplicate_content", "warn", True, check_duplicate_content),
    Check("embedding_dimension", "critical", True, check_embedding_dimension),
    # Runs after embedding_dimension and BEFORE null_embedding, because all three
    # share one repair: a vector that cannot be trusted becomes NULL, and the
    # re-embed pass fills it. Ordered later than the width check so a blob that is
    # both the wrong width and unreadable is claimed by one of them, not both.
    Check("nonfinite_embedding", "warn", True, check_nonfinite_embedding),
    # info by default: "no backend configured" is a supported configuration, not a
    # defect. The runner stamps warn for the one state that is (bug-274).
    Check("embedding_backend", "info", False, check_embedding_backend),
    Check("embedding_model", "info", False, check_embedding_model),
    Check("null_embedding", "warn", True, check_null_embedding),
    Check("null_episode_embedding", "warn", True, check_null_episode_embedding),
    Check("fts_integrity", "warn", True, check_fts_integrity),
    Check("schema_version", "critical", False, check_schema_version),
    # bug-145: dedup_msg_id_index runs BEFORE schema_objects — it collapses the
    # msg_id collisions that make the UNIQUE index CREATE fail, so once it
    # (re)creates the index a single fix pass leaves schema_objects nothing to
    # report (schema_objects' own fix only re-issues the identical, still-failing
    # CREATE). Same ordering doctrine as oversized_content before duplicate_content.
    # cross_agent_fix: its repair blanks colliding msg_id values under every
    # agent on purpose (see the runner) — the only registered repair that
    # writes rows the call's own agent_id does not name. coarse_index,
    # block_index and file_permissions below reach every agent too, through
    # files and state they all share rather than through rows.
    Check("dedup_msg_id_index", "critical", True, check_dedup_msg_id_index, cross_agent_fix=True),
    Check("schema_objects", "critical", True, check_schema_objects),
    Check("sqlite_integrity", "critical", False, check_sqlite_integrity),
    Check("axis_hygiene", "warn", False, check_axis_hygiene),
    Check("invalid_json", "warn", True, check_invalid_json),
    Check("invalid_timestamp", "warn", True, check_invalid_timestamp),
    # Runs after invalid_timestamp because the two share a repair (copy the row's
    # own created_at) and their predicates are disjoint by construction: a stamp
    # SQLite reads as ahead of the clock is this one's, and any other stamp that
    # SQLite or the package's parser cannot read is the first one's. Ordered so a
    # row that somehow satisfied both would be repaired into a readable past stamp
    # rather than the other way round. It also lets this check see a future stamp
    # invalid_timestamp has just respelled from a form only Python reads ('+0900')
    # into one SQL compares.
    Check("future_timestamp", "warn", True, check_future_timestamp),
    # bug-208: info, not warn — since bug-213 the read paths score these rows by
    # created_at anyway; the fix materialises that fallback for direct readers.
    Check("missing_episode_start_time", "info", True, check_missing_episode_start_time),
    Check("timestamp_format_drift", "warn", True, check_timestamp_format_drift),
    # bug-245 residual: the episode columns hold the same drift class the check
    # above detects for memories, and nothing covered them.
    Check("episode_timestamp_format_drift", "warn", True, check_episode_timestamp_format_drift),
    # After the two above, so it judges the span the backfill and the respelling
    # left: a start_time the backfill copied from a created_at that is itself ahead
    # is found here in the same run (and is not repairable, for that reason).
    Check("future_episode_timestamp", "warn", True, check_future_episode_timestamp),
    Check("stale_pending_tasks", "warn", True, check_stale_pending_tasks),
    Check("missing_profile", "info", False, check_missing_profile),
    Check("empty_content", "warn", True, check_empty_content),
    Check("invalid_source_type", "warn", True, check_invalid_source_type),
    Check("oversized_profile", "warn", True, check_oversized_profile),
    Check("anonymous_source", "info", False, check_anonymous_source),
    Check("vector_fallback_config", "info", False, check_vector_fallback_config),
    Check("vector_index", "info", False, check_vector_index),
    # cross_agent_fix: its repair writes one file holding every agent's records.
    Check("coarse_index", "info", True, check_coarse_index, cross_agent_fix=True),
    # cross_agent_fix: its repair stops a change log that every agent's writes feed.
    Check("block_index", "info", True, check_block_index, cross_agent_fix=True),
    Check("operating_context_parse", "warn", False, check_operating_context_parse),
    Check("operating_context_size", "info", False, check_operating_context_size),
    # cross_agent_fix: its repair chmods the database, its sidecars and the index
    # files, which hold every agent's records; their mode is the operator's choice
    # for the whole deployment, not one agent's.
    Check("file_permissions", "warn", True, check_file_permissions, cross_agent_fix=True),
    Check("missing_nodes", "info", True, check_missing_nodes),
    Check("missing_blocks", "info", True, check_missing_blocks),
]

# Declared folders (config.DECLARED_FOLDERS, off by default): registered only with
# the tools, so a store that has never seen a folder reports what it did.
if config.DECLARED_FOLDERS:
    HEALTH_CHECKS += [
        Check("folder_unfiled", "info", False, check_folder_unfiled),
        Check("folder_integrity", "warn", True, check_folder_integrity),
    ]

HEALTH_CHECK_NAMES = [c.name for c in HEALTH_CHECKS]

# Derived, never hand-listed: the guard reads this to size the permission it
# demands for `fix=true`, and a hand-kept second list is the drift bug-310 was.
CROSS_AGENT_FIX_CHECKS = frozenset(c.name for c in HEALTH_CHECKS if c.cross_agent_fix)

_CHECKS_BY_NAME = {c.name: c for c in HEALTH_CHECKS}

# bug-254: the checks whose DETECTION is a whole-database read. fts_integrity
# runs the FTS5 'integrity-check' command over both indexes and sqlite_integrity
# runs PRAGMA quick_check over the whole file. Of these, only the REPORT-ONLY
# member (fix_capable=False) leaves the write seam in do_check_health — a scan
# that can never write has no business under the shared lock (the bug-072/083
# doctrine). A fix-capable member stays locked even though its scan is also
# O(database): its detection must be atomic with its repair, or corruption the
# fix run's own content rewrites introduce lands in a window where an earlier
# clean pre-scan already voted "no repair needed". See the dispatch there.
WHOLE_DB_SCAN_CHECKS = frozenset({"fts_integrity", "sqlite_integrity"})

# bug-550: the fix-capable checks whose repair runs after the fix run commits.
# Such a repair writes no row: it builds a derived file by reading the whole
# store, which needs no write lock, and it commits the change log on seams of
# its own. Inside the run's transaction it held the shared write lock for the
# whole read, and it published a file built from rows the run had not committed.
# Under fix, run_health_checks only detects these; do_check_health runs their
# repair once the locked run has committed (``after_commit``).
POST_COMMIT_REPAIRS = frozenset({"coarse_index"})


def is_fix_capable(name: str) -> bool:
    """Whether the named check can write a repair (registry metadata lookup).

    An unknown name answers False: a check that does not exist cannot repair
    anything, and the caller that could pass one (do_check_health) has already
    rejected unknown names (bug-230).
    """
    check = _CHECKS_BY_NAME.get(name)
    return bool(check and check.fix_capable)


def merge_issues(*groups: list[dict]) -> list[dict]:
    """Merge issue lists produced by separate runs back into registry order.

    bug-254 split one health run across two seams (an unlocked scan and the
    locked remainder), and the response's ``issues`` list is the operator's
    reading order. Sorting by the registry index restores exactly the order a
    single run would have produced; the sort is stable, so several issues from
    the same check keep the order their runner emitted them in. An issue with
    an unrecognised ``check`` sorts last rather than being dropped.
    """
    merged: list[dict] = []
    for group in groups:
        merged.extend(group)
    order = {name: index for index, name in enumerate(HEALTH_CHECK_NAMES)}
    merged.sort(key=lambda issue: order.get(issue.get("check"), len(order)))
    return merged


# bug-083: embedding_dimension is cache-aware too — it consumes the pre-probed
# "expected_dim" instead of live-embedding under the write lock.
_EMBEDDING_CHECKS = {
    "null_embedding",
    "null_episode_embedding",
    "embedding_dimension",
    # Reads expected_dim to tell an unreachable backend from an unprobed run;
    # without the cache it cannot, and says so rather than assuming health.
    "embedding_backend",
    # Reads the node divisions prefetched outside the write lock.
    "missing_nodes",
    # Reads the block sets prepared outside the write lock.
    "missing_blocks",
}


async def run_health_checks(
    db,
    agent_id: str = "",
    fix: bool = False,
    checks: list | None = None,
    embedding_cache=None,
    after_commit: bool = False,
    noted: dict[str, list] | None = None,
) -> tuple[list[dict], dict]:
    """Run (a subset of) the registry; returns (issues, severity_summary).

    Every issue carries ``severity`` (runner override wins, else the registry
    default) and ``check`` (the registry name that produced it).

    ``embedding_cache`` (bug-072) carries embeddings pre-computed outside the write lock
    for the two null-embedding checks; None means those checks embed live (CLI path).

    Under ``fix`` the run is the caller's transaction, and the checks in
    ``POST_COMMIT_REPAIRS`` are only detected there. ``after_commit`` is the
    caller's second call, once that transaction has committed: ``db`` is a read
    connection, those checks repair on seams of their own, and every other check
    is only detected.

    ``noted`` is given what each check recorded in ``repair_effects``, by its name.
    """
    selected = set(checks) if checks else None
    issues: list[dict] = []
    summary = {"critical": 0, "warn": 0, "info": 0}
    in_run = fix and not after_commit
    if in_run:
        # bug-361: the loop below turns every exception from a check into an
        # ordinary finding, so nothing escapes to transaction()'s rollback and a
        # repair that raised between its two statements was committed half done
        # (measured: one column rewritten, the other left invalid, with only a
        # crashed-check finding to say so). The runner cannot simply re-raise --
        # one failed repair must not discard the rest of the run's -- so each
        # check gets its own savepoint instead, which is the boundary that can
        # undo one check while the rest of the run still commits.
        #
        # This outer savepoint is opened and never released: it guarantees an open
        # transaction for the per-check savepoints to nest inside, because
        # RELEASE of an OUTERMOST savepoint commits, which would break the run
        # into per-check commits. transaction() still owns the end of the run --
        # its commit releases every savepoint, its rollback discards them all.
        await db.execute("SAVEPOINT health_run")
    for check in HEALTH_CHECKS:
        if selected is not None and check.name not in selected:
            continue
        savepoint = f"health_check_{check.name}" if in_run else None
        if savepoint:
            await db.execute(f'SAVEPOINT "{savepoint}"')
        # A repair that reads the whole store to build a file runs only after the
        # commit: inside the run it would hold the write lock for that whole read
        # (bug-550). Every other repair runs only inside the run.
        check_fix = fix and (check.name in POST_COMMIT_REPAIRS) == after_commit
        effects = repair_effects.get()
        effects_mark = len(effects) if effects is not None else 0
        try:
            if embedding_cache is not None and check.name in _EMBEDDING_CHECKS:
                found = await check.runner(db, agent_id, check_fix, embedding_cache=embedding_cache)
            else:
                found = await check.runner(db, agent_id, check_fix)
        except Exception as e:
            if savepoint:
                # Undo this check's writes only. A statement-level abort keeps the
                # statements that ran before it, which is exactly the half-written
                # row this rolls back to.
                with contextlib.suppress(Exception):
                    await db.execute(f'ROLLBACK TO "{savepoint}"')
                # The rows this check noted are back as they were, so its notes go
                # too: nothing is owed for them after the commit (bug-539, bug-782).
                if effects is not None:
                    del effects[effects_mark:]
            logger.warning("health check %s crashed: %s", check.name, e)
            # bug-1001: the exception's text can name a server path.
            detail = _without_server_folder(str(e), agent_id)
            found = [{"type": "check_crashed", "check_name": check.name, "detail": detail, "severity": "warn"}]
        finally:
            if savepoint:
                # ROLLBACK TO does not pop the savepoint; RELEASE does, on both
                # paths. Never the outermost one, so this never commits.
                with contextlib.suppress(Exception):
                    await db.execute(f'RELEASE "{savepoint}"')
        if noted is not None and effects is not None and len(effects) > effects_mark:
            noted[check.name] = effects[effects_mark:]
        for issue in found:
            issue.setdefault("severity", check.base_severity)
            issue.setdefault("check", check.name)
            if check.fix_capable:
                _apply_repairable_policy(issue, check)
            summary[issue["severity"]] += 1
            issues.append(issue)
    return issues, summary


_UNREPAIRABLE_HINT = (
    "Nothing this check's fix can write: every offending row is out of its "
    "reach (locked, or a shape it refuses to rewrite). Repair is an operator "
    "decision, not a maintenance run"
)


def _apply_repairable_policy(issue: dict, check: "Check") -> None:
    """The one de-escalation rule (see module docstring). Policy only — the row
    counting belongs to the runner, which is the only layer that can see rows.

    Mutates ``issue`` in place. Runners keep their own ``hint`` when they have a
    better one to give than the generic text above.
    """
    if "repairable" not in issue:
        # Never silently exempt: no de-escalation, and say so where the operator
        # is already looking rather than only in a log nobody reads.
        issue["repairable_undeclared"] = True
        logger.warning(
            "health check %s is fix_capable but emitted an issue without "
            "'repairable' (type=%s); the de-escalation rule cannot apply",
            check.name,
            issue.get("type"),
        )
        return
    if issue["repairable"] != 0:
        # Non-zero, or None = undetermined. Only a determined zero de-escalates.
        return
    issue["needs_human_review"] = True
    issue.setdefault("hint", _UNREPAIRABLE_HINT)
    if issue["severity"] == "warn":
        issue["severity"] = "info"


def exit_code(summary: dict, strict: bool = False) -> int:
    """CI/CLI gate semantics: critical always gates (2); warn gates only under
    --strict (1); info never gates (0)."""
    if summary.get("critical"):
        return 2
    if strict and summary.get("warn"):
        return 1
    return 0


def health_status(summary: dict) -> str:
    """Three-level gate status derived from a severity summary.

    critical -> ``unhealthy``; otherwise warn -> ``degraded``; otherwise
    ``healthy``. Info counts are observations, not gate signals — the same
    stance ``exit_code`` takes when it returns 0 for an info-only summary — so
    an info-only DB reports ``status='healthy'`` with a non-empty ``issues``
    list. Since 2.5.2b1 this is check_health's only verdict (the ``healthy``
    boolean it used to sit beside said False for exactly that case, which is
    why it was dropped). Colocated with ``exit_code`` so the two gate mappings
    evolve together.
    """
    if summary.get("critical"):
        return "unhealthy"
    if summary.get("warn"):
        return "degraded"
    return "healthy"


# ---------------------------------------------------------------------------
# deep-check runners — heuristic (but still deterministic) per-agent analysis.
# Each returns the per-check result dict used in do_deep_check's response.
# ---------------------------------------------------------------------------


async def deep_anonymous_source(db, agent_id: str, fix: bool) -> dict:
    # bug-227: `json_valid(source)` leads the predicate, as it does in
    # check_invalid_source_type and check_anonymous_source (the bug-144 guard).
    # json_extract RAISES 'malformed JSON' on a legacy non-JSON source instead of
    # returning NULL, so one such row aborted the whole scan; do_deep_check then
    # recorded {"error": ...}, which the checkup finding filter prints as
    # nothing — an operator saw a clean deep report and no row was repaired.
    # bug-228: `locked` is selected here so the reported `fixed` counts writes.
    rows = await db.execute_fetchall(
        """SELECT id, content, locked FROM memories
           WHERE agent_id = ?
           AND json_valid(source)
           AND json_extract(source, '$.type') = 'User'
           AND json_extract(source, '$.id') = ''
           AND json_extract(source, '$.name') = ''""",
        (agent_id,),
    )
    recoverable = []
    unrecoverable = []
    locked_ids: set[int] = set()
    for row_id, content, locked in rows:
        name = _speaker_from_prefix(content)
        if name is not None:
            recoverable.append({"id": row_id, "recovered_name": name})
            if locked:
                locked_ids.add(row_id)  # bug-098: the fixer may not touch it
        else:
            unrecoverable.append({"id": row_id, "content_preview": content[:60]})
    fixed_count = 0
    if fix and recoverable:
        for item in recoverable:
            if item["id"] in locked_ids:
                continue
            new_source = json.dumps({"type": "User", "id": "", "name": item["recovered_name"]})
            cur = await db.execute(
                "UPDATE memories SET source = ? WHERE id = ? AND locked = 0",
                (new_source, item["id"]),
            )
            # bug-228: counted from the write, not from the intent — the scan
            # carries no `locked` filter but the UPDATE does, so `len(recoverable)`
            # reported locked rows as repaired while the statement no-opped
            # (the defect bug-212 removed from check_timestamp_format_drift).
            if getattr(cur, "rowcount", 0) == 1:
                fixed_count += 1
    result = {"recoverable": len(recoverable), "unrecoverable": len(unrecoverable)}
    if fix:
        result["fixed"] = fixed_count
    # So recoverable = fixed + locked reconciles instead of reading as "found N,
    # recovered fewer, no reason given" (bug-212's shape).
    unfixable_locked = len(recoverable) - fixed_count if fix else len(locked_ids)
    if unfixable_locked:
        result["unfixable_locked"] = unfixable_locked
    if recoverable:
        result["samples"] = recoverable[:5]
    if unrecoverable:
        result["unrecoverable_samples"] = unrecoverable[:5]
    return result


# bug-328: rows per DELETE in the short-content repair. 500 is the same width
# vector._ID_FETCH_CHUNK uses for a scattered `IN (...)`, chosen to stay well under
# 999 -- the compile-time SQLITE_MAX_VARIABLE_NUMBER of every SQLite before 3.32.0.
_SHORT_CONTENT_DELETE_CHUNK = 500


def _short_content_length(content: str) -> int:
    """Length of ``content`` for the trivial-content test, counting each East
    Asian wide character as _WIDE_CHAR_WEIGHT. Strips spaces only, as SQLite's
    TRIM does, so the SQL prefilter and this count agree on what is trimmed.
    A non-text value (SQLite's type affinity lets a legacy row hold one) is
    measured as its text form rather than raising mid-repair."""
    text = content if isinstance(content, str) else str(content)
    return sum(
        _WIDE_CHAR_WEIGHT if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        for ch in text.strip(" ")
    )


async def deep_short_content(db, agent_id: str, fix: bool) -> dict:
    # SQLite's LENGTH counts characters, and every character weighs at least 1,
    # so the character prefilter is a superset of the weighted test; the weight
    # is applied here so that a short CJK fact is never selected, reported, or
    # deleted as trivial.
    candidates = await db.execute_fetchall(
        "SELECT id, content FROM memories WHERE agent_id = ? AND LENGTH(TRIM(content)) <= ?",
        (agent_id, _SHORT_CONTENT_THRESHOLD),
    )
    rows = [r for r in candidates if _short_content_length(r[1]) <= _SHORT_CONTENT_THRESHOLD]
    fixed_count = 0
    if fix and rows:
        ids = [r[0] for r in rows]
        # bug-328: one host parameter per matching row, in a single statement, hit
        # SQLITE_MAX_VARIABLE_NUMBER on a corpus large enough to need the repair --
        # measured at 32,767 rows against the native ceiling of 32,766, where the
        # statement raised "too many SQL variables", nothing was deleted, and the
        # handler still answered fixed. Chunked at the width every other scattered
        # `IN (...)` in this codebase uses (vector._ID_FETCH_CHUNK), summing rowcount
        # so the reported repair count stays honest. The locked exclusion is
        # per-statement and so is unaffected by the split.
        for start in range(0, len(ids), _SHORT_CONTENT_DELETE_CHUNK):
            chunk = ids[start : start + _SHORT_CONTENT_DELETE_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            doomed = []
            if repair_effects.get() is not None:
                doomed = await db.execute_fetchall(
                    f"SELECT id FROM memories WHERE id IN ({placeholders}) AND locked = 0", chunk
                )
            # Never delete locked rows (bug-015 / the bug-007 invariant): a memory the
            # user explicitly locked must survive maintenance even when it is short.
            # rowcount (not len(chunk)) so the reported count excludes the survivors.
            cur = await db.execute(
                f"DELETE FROM memories WHERE id IN ({placeholders}) AND locked = 0", chunk
            )
            fixed_count += cur.rowcount
            # The rows were selected by agent_id, so that is their namespace (bug-539).
            for (row_id,) in doomed:
                _note_effect(agent_id, row_id, None)
    result = {"count": len(rows)}
    if fix:
        result["fixed"] = fixed_count
    if rows:
        result["samples"] = [{"id": r[0], "content": r[1]} for r in rows[:10]]
    return result


async def deep_stale_profile(db, agent_id: str, fix: bool) -> dict:
    rows = await db.execute_fetchall(
        """SELECT id, updated_at FROM profiles
           WHERE agent_id = ? AND user_id = ''
           AND updated_at < datetime('now', ?)""",
        (agent_id, f"-{_STALE_PROFILE_DAYS} days"),
    )
    result = {"count": len(rows), "threshold_days": _STALE_PROFILE_DAYS}
    if rows:
        result["last_updated"] = rows[0][1]
    return result


async def deep_orphaned_episodes(db, agent_id: str, fix: bool) -> dict:
    # bug-116: memories.timestamp is caller-supplied ISO-8601 (usually offset-aware,
    # 'T' separator) while episodes.start/end_time may be naive datetime('now') format
    # (space separator) — raw string comparison across the two formats is lexicographic
    # garbage ('T' > ' '), yielding false-positive orphans. SQLite's datetime()
    # normalises both (offset-aware values are converted to UTC; naive values are
    # already UTC by the bug-114 invariant), making the range test format-independent.
    #
    # The test is not run as a correlated NOT EXISTS any more. datetime() on the
    # memory side means no index can serve the window, so that form compared every
    # episode with every memory of the agent: 4x the work per doubling of the corpus,
    # measured at 7.2 s for 2,000 episodes over 20,000 memories (0.05 s this way),
    # with every request read queued behind it. Instead the agent's
    # normalised memory times are read once, sorted, and each window is a binary
    # search: an episode is covered when the first time at or after its start is
    # no later than its end. NULL compares false in SQL, so a time datetime()
    # cannot parse covers nothing (dropped here), and a window whose start or end
    # it cannot parse is covered by nothing (an orphan below), as before.
    times = [
        r[0]
        for r in await db.execute_fetchall(
            """SELECT datetime(timestamp) AS t FROM memories
               WHERE agent_id = ? AND t IS NOT NULL ORDER BY t""",
            (agent_id,),
        )
    ]
    episodes = await db.execute_fetchall(
        """SELECT id, summary, start_time, end_time, datetime(start_time), datetime(end_time)
           FROM episodes
           WHERE agent_id = ? AND start_time IS NOT NULL AND end_time IS NOT NULL""",
        (agent_id,),
    )
    rows = []
    for ep_id, summary, start, end, start_norm, end_norm in episodes:
        if start_norm is not None and end_norm is not None:
            first = bisect.bisect_left(times, start_norm)
            if first < len(times) and times[first] <= end_norm:
                continue
        rows.append((ep_id, summary, start, end))
    result = {"count": len(rows)}
    if rows:
        result["samples"] = [
            {"id": r[0], "summary": r[1][:80], "start": r[2], "end": r[3]} for r in rows[:5]
        ]
    return result


async def deep_calibration_staleness(db, agent_id: str, fix: bool) -> dict:
    """Report when threshold calibration is absent or old (report-only).

    Deterministic signals only: sidecar missing while embeddings are active on
    a non-trivial corpus, a ``scoring_version`` the runtime no longer produces, or
    ``calibrated_at`` older than ``CALIBRATION_STALE_DAYS``.
    (Corpus-growth-since-calibration would need a corpus-size field in the
    sidecar — a v2.4.38+ candidate.)

    bug-184 (2.5.2): the scoring mismatch is checked BEFORE the age test because a
    sidecar calibrated yesterday on the previous scoring function is stale despite a
    fresh ``calibrated_at`` — age answers a different question. ``ensure_calibrated_on_startup``
    normally repairs this at boot, so what this reports is the case where it could NOT:
    a startup calibration that returned ok=False (too few embedded rows, an embedding
    backend that was down at boot), or recalibration disabled by config (AUTO_CALIBRATE
    and CALIBRATE_ON_MODEL_CHANGE both off — the guard then declines to restore and
    leaves the gate uncalibrated). Either way the condition is visible to an operator
    instead of living only in one boot-time log line.
    """
    from cpersona.admin_handlers import _read_calibration_sidecar

    if not vector._embedding_client:
        return {"status": "not_applicable", "reason": "no embedding client configured"}
    embedded = (
        await db.execute_fetchall(
            "SELECT COUNT(*) FROM memories WHERE agent_id = ? AND embedding IS NOT NULL",
            (agent_id,),
        )
    )[0][0]
    state, unreadable = _read_calibration_sidecar()
    if unreadable:
        # Not "never_calibrated": the file holds every agent's thresholds, gates and
        # precision overrides, none of which is applied while it does not parse, and the
        # repair is to fix or restore those bytes -- not to recalibrate, which replaces
        # them with whatever this process holds.
        return {
            "status": "unreadable",
            "hint": (
                "the calibration sidecar exists but cannot be parsed; repair it or "
                "restore a copy (a recalibration copies it aside before replacing it)"
            ),
        }
    if state is None:
        if embedded >= 50:
            return {
                "status": "never_calibrated",
                "embedded_rows": embedded,
                "hint": "run calibrate_threshold",
            }
        return {"status": "ok", "reason": f"corpus too small to matter ({embedded} embedded rows)"}
    sidecar_scoring_version = state.get("scoring_version")
    # bug-470: the fingerprint the calibration was stamped with, not the bare version.
    from cpersona.memory_handlers import calibration_fingerprint

    runtime_scoring_version = calibration_fingerprint()
    if sidecar_scoring_version != runtime_scoring_version:
        # Deliberately NOT "run calibrate_threshold": this status fires precisely when
        # nothing was restored, and a single-agent calibration then rewrites the whole
        # sidecar from empty in-memory state, dropping every other agent's thresholds
        # and gates (bug-189). A restart takes the startup guard's path, which
        # recalibrates every agent in one pass -- but only when the configuration lets
        # boot recalibrate; with both flags off a restart is a no-op and the advice
        # has to name the setting instead.
        if config.AUTO_CALIBRATE or config.CALIBRATE_ON_MODEL_CHANGE:
            hint = "restart the server (it recalibrates automatically on boot)"
        else:
            hint = (
                "recalibration on boot is disabled (CPERSONA_AUTO_CALIBRATE and "
                "CPERSONA_CALIBRATE_ON_MODEL_CHANGE are both off), so a restart does not "
                "repair this: set CPERSONA_CALIBRATE_ON_MODEL_CHANGE=true and restart the server"
            )
        return {
            "status": "stale_scoring_version",
            "sidecar_scoring_version": sidecar_scoring_version,
            "runtime_scoring_version": runtime_scoring_version,
            "hint": hint,
        }
    # bug-611: an agent's own measurement time when the file records one (2.6.18 and
    # later), else the file's stamp, which older versions restamped on every agent's
    # calibration and which now records the last global measurement.
    agent_times = state.get("agent_calibrated_at")
    calibrated_at = (agent_times.get(agent_id) if isinstance(agent_times, dict) else None) or state.get(
        "calibrated_at"
    )
    try:
        age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(
            calibrated_at
        )
    except (TypeError, ValueError):
        return {"status": "unknown", "reason": "sidecar has no parseable calibrated_at"}
    # bug-377: decide on elapsed seconds, report floored days. `.days` truncates, so
    # deciding on it made a calibration one second past the threshold read as fresh
    # for another whole day -- a false-freshness window as wide as the unit it was
    # measured in. The number shown stays the readable day count.
    age_days = age.days
    if age.total_seconds() > CALIBRATION_STALE_DAYS * 86400:
        return {
            "status": "stale",
            "age_days": age_days,
            "threshold_days": CALIBRATION_STALE_DAYS,
            "hint": "run calibrate_threshold",
        }
    return {"status": "ok", "age_days": age_days}


async def deep_near_duplicate(db, agent_id: str, fix: bool) -> dict:
    """Embedding-space near-duplicate pairs (cosine > 0.97) — merge candidates.

    Report-only by design: whether two nearly identical memories should merge
    (and which survives) is the calling agent's judgment, applied through
    merge_memories / delete_memory. Exact duplicates are excluded (they belong
    to duplicate_content / the v12 UNIQUE index). Capped at the most recent
    NEAR_DUPLICATE_ROW_CAP embedded rows to bound the O(n^2) comparison.
    """
    rows = await db.execute_fetchall(
        """SELECT id, content, embedding FROM memories
           WHERE agent_id = ? AND embedding IS NOT NULL
           ORDER BY id DESC LIMIT ?""",
        (agent_id, NEAR_DUPLICATE_ROW_CAP),
    )
    # bug-384: a non-finite component makes every comparison against the threshold
    # false, so one bad row removed its own pairs -- and, through the norm, unrelated
    # finite pairs sharing the matrix -- from a merge-candidate list that said
    # nothing about it. The branch below already discloses a sample it refuses to
    # compare; this refusal is disclosed the same way. The verdict comes from the
    # same helper the storage seam and the non-finite probe use, so the three cannot
    # each hold their own idea of "finite".
    non_finite = [r[0] for r in rows if not vector.stored_blob_is_finite(r[2])]
    if non_finite:
        # One set, not one per row: rebuilt inside the comprehension it made the
        # filter rows x non-finite rows.
        excluded = set(non_finite)
        rows = [r for r in rows if r[0] not in excluded]
    # Said in the field the sibling refusal already uses, and only there: the ids
    # belong to check_health's nonfinite_embedding probe, which is the registry
    # entry that owns those rows and already lists them.
    def _with_skipped(result: dict) -> dict:
        if not non_finite:
            return result
        note = f"{len(non_finite)} row(s) excluded: non-finite embedding"
        existing = result.get("skipped")
        result["skipped"] = f"{existing}; {note}" if existing else note
        return result

    if len(rows) < 2:
        return _with_skipped({"pairs": 0, "rows_scanned": len(rows)})
    dims = {len(r[2]) for r in rows}
    if len(dims) != 1:
        return _with_skipped(
            {"pairs": 0, "rows_scanned": len(rows), "skipped": "mixed embedding dimensions"}
        )
    # Off the event loop: the matrix product and the per-row selection are seconds
    # of CPU at the row cap, and nothing else in the process could run meanwhile.
    count, samples = await asyncio.to_thread(_near_duplicate_pairs, rows, _NEAR_DUPLICATE_SAMPLES)
    result = _with_skipped(
        {"pairs": count, "rows_scanned": len(rows), "threshold": NEAR_DUPLICATE_COSINE}
    )
    if samples:
        result["samples"] = samples
        result["hint"] = "review with merge_memories / delete_memory (agent judgment)"
    return result


# Pairs deep_near_duplicate returns as samples.
_NEAR_DUPLICATE_SAMPLES = 20


def _near_duplicate_pairs(rows, limit: int) -> tuple[int, list[dict]]:
    """Count the pairs above the threshold and build the ``limit`` best as samples.

    The count is every pair whose cosine exceeds NEAR_DUPLICATE_COSINE, exact
    content duplicates excluded (duplicate_content's jurisdiction). The samples
    are the first ``limit`` pairs in the order cosine (rounded to 4 places)
    descending, then row-major position, which is the order a stable sort of
    every pair produces.

    No pair is materialised beyond the samples. Building a dict per pair made
    memory track the pair count rather than the matrix: on templated rows (a
    heartbeat that differs only by a counter) nearly every pair is above the
    threshold, measured at 647 MB of growth for 2,000 rows to return twenty of
    them (65 MB for 3,000 rows this way, the matrix included). Each
    row instead counts its hits with a vectorised mask and offers only its own
    ``limit`` best to a running selection, so the peak is the n x n matrix plus
    one row's worth of arrays.
    """
    import numpy as np

    n = len(rows)
    matrix = np.frombuffer(b"".join(r[2] for r in rows), dtype=np.float32).reshape(n, -1)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    unit = matrix / norms
    sims = unit @ unit.T
    # Equal content shares a label, so the exact-duplicate exclusion is one
    # vectorised comparison per row rather than a string compare per pair.
    labels_of: dict[str, int] = {}
    labels = np.array([labels_of.setdefault(r[1], len(labels_of)) for r in rows])
    count = 0
    best: list[tuple[int, int, int]] = []
    for a in range(n - 1):
        row = sims[a, a + 1 :]
        cols = np.flatnonzero((row > NEAR_DUPLICATE_COSINE) & (labels[a + 1 :] != labels[a]))
        if not cols.size:
            continue
        count += int(cols.size)
        # The sample's sort key in integers: a float32 cosine times 10^4 is exact
        # in float64, so rint (half to even) gives the same value as Python's
        # round(x, 4), which is what the sample reports and orders by.
        keys = np.rint(row[cols].astype(np.float64) * 10_000).astype(np.int64)
        order = np.lexsort((cols, -keys))[:limit]
        best.extend((-int(keys[k]), a, a + 1 + int(cols[k])) for k in order)
        if len(best) > 4 * limit:
            best = heapq.nsmallest(limit, best)
    samples = [
        {
            "id_a": rows[a][0],
            "id_b": rows[b][0],
            "cosine": round(float(sims[a, b]), 4),
            "preview_a": rows[a][1][:60],
            "preview_b": rows[b][1][:60],
        }
        for _, a, b in heapq.nsmallest(limit, best)
    ]
    return count, samples


async def deep_unnormalized_content(db, agent_id: str, fix: bool) -> dict:
    """Rows whose text is not in Unicode normal form C — one meaning, two identities.

    Nothing in this package normalises Unicode. Identity is byte equality after
    ``strip().lower()``, so a Japanese string written precomposed and the same
    string written with a combining dakuten are two different memories: two
    rows, two FTS entries, and an ``exclude_contents`` entry in one spelling
    excludes neither the other. Measured, not assumed: FTS5's ``unicode61``
    tokenizer does not normalise either, so an NFC query returns zero hits
    against a decomposed row.

    Report-only, and that is the finding rather than a shortcut. A repair would
    have to rewrite stored text, and this project does not do that to a memory
    it was handed — the canonical form belongs beside the original, not on top
    of it, which is a column and therefore a schema change. What this check can
    do without one is say whether the condition exists at all, which today
    nothing can: the first symptom of a decomposed row is a duplicate that is
    never detected, and a search that quietly misses it.

    NFC and not NFKC. NFKC is a compatibility fold, not a canonical one — it
    would equate a fullwidth parenthesis with an ASCII one and a circled digit
    with a plain one, which are different characters an author chose. Measured
    on this project's deployment: NFC would move 0 of 3,234 memories while NFKC
    would move 478, and that gap IS the difference between the two questions.

    Capped at ``NORMALIZATION_SCAN_CAP`` rows, newest first. Past the cap the
    answer is a sample, and ``complete`` says so rather than letting a floor be
    read as a total.
    """
    import unicodedata

    counts = {}
    samples = []
    scanned = {}
    complete = {}
    for table, column in (("memories", "content"), ("episodes", "summary")):
        rows = await db.execute_fetchall(
            f"SELECT id, {column} FROM {table} WHERE agent_id = ? "
            f"ORDER BY id DESC LIMIT ?",
            # One row past the cap, so a table of exactly the cap reads as
            # complete (the bug-376 rule): `n < CAP` called that exhaustive scan
            # a floor. The extra row only answers "is there more" and is dropped.
            (agent_id, NORMALIZATION_SCAN_CAP + 1),
        )
        complete[table] = len(rows) <= NORMALIZATION_SCAN_CAP
        rows = rows[:NORMALIZATION_SCAN_CAP]
        scanned[table] = len(rows)
        offenders = 0
        for row_id, text in rows:
            if not isinstance(text, str) or unicodedata.normalize("NFC", text) == text:
                continue
            offenders += 1
            if len(samples) < 10:
                # The codepoints composition REMOVES, not the whole row: an
                # operator needs to know which characters are decomposed, and the
                # surrounding text says nothing about that.
                #
                # Set difference against the normalised form, NOT a per-character
                # test. Normalisation composes a SEQUENCE — U+305F followed by
                # U+3099 becomes U+3060 — while each of those characters
                # normalises to itself alone. The per-character version of this
                # line returned an empty list for every row it reported, which is
                # a sample that names nothing on a finding that is entirely about
                # which characters are involved.
                moved = sorted(set(text) - set(unicodedata.normalize("NFC", text)))
                samples.append(
                    {
                        "table": table,
                        "id": row_id,
                        "excerpt": text[:80],
                        "decomposed_codepoints": [f"U+{ord(ch):04X}" for ch in moved][:12],
                    }
                )
        counts[table] = offenders

    result = {
        "count": sum(counts.values()),
        "by_table": counts,
        "rows_scanned": scanned,
        "complete": all(complete.values()),
    }
    if samples:
        result["samples"] = samples
    return result


#: Rows sampled per table by ``deep_embedding_norm``. A module constant rather
#: than a setting: the check answers a yes/no about the backend that produced the
#: corpus, and that answer does not get better by scanning more of it. Newest
#: first, so a backend swap shows up in the rows written since.
_NORM_SAMPLE_ROWS = 2000

#: How far from 1.0 a stored vector's L2 norm may sit before it is reported.
#: Measured rather than guessed: on the reference deployment (3,271 memories and
#: 665 episodes embedded through the HTTP path) the largest deviation is 1.19e-07,
#: which is float32 round-trip noise on a vector the backend already normalised.
#: 1e-3 sits four orders above that noise and far below any deviation that would
#: move a similarity, so the check neither fires on rounding nor stays quiet on a
#: backend that does not normalise at all.
_NORM_TOLERANCE = 1e-3


async def deep_embedding_norm(db, agent_id: str, fix: bool) -> dict:
    """Stored vectors whose L2 norm is not 1, which makes a dot product not a cosine.

    Recall multiplies a query vector by a stored one and treats the product as a
    similarity. That is only true while both are unit vectors -- otherwise the
    product carries the vectors' lengths, and the number it yields is not on the
    scale anything downstream believes it is on. Nothing in this package
    establishes that invariant for a stored vector: the ``api`` embedding path
    L2-normalises what it receives, the ``http`` path stores whatever the server
    returned, and no check has ever looked. So the invariant holds or does not
    hold as a property of somebody else's service, silently either way.

    What it costs when it does not hold is not a wrong row but a wrong threshold.
    ``calibrate_threshold`` builds its two populations differently -- the related
    pairs are divided by their norms, the random pairs are not -- so on a
    non-unit corpus the operating point is placed between two populations
    measured on different scales, and then applied at recall time to a third
    quantity that is neither. The scale error is invisible at every size because
    every number involved still looks like a similarity.

    Report-only, and deliberately so. Normalising what is already stored rewrites
    vectors this project was handed, and normalising at the write seam changes
    what a similarity MEANS for every row that follows while the rows before it
    keep the old scale -- one corpus, two scales, which is the failure this check
    exists to name rather than a repair. Making the four call sites agree is a
    scoring change and belongs where scoring semantics are decided.

    Newest ``_NORM_SAMPLE_ROWS`` per table. ``complete`` says whether that was
    the whole corpus, so a floor is not read as a total.
    """
    import numpy as np

    counts: dict[str, int] = {}
    scanned: dict[str, int] = {}
    complete: dict[str, bool] = {}
    samples: list[dict] = []
    for table in ("memories", "episodes"):
        rows = await db.execute_fetchall(
            f"SELECT id, embedding FROM {table} "
            f"WHERE agent_id = ? AND embedding IS NOT NULL "
            f"ORDER BY id DESC LIMIT ?",
            # One row past the sample, as deep_unnormalized_content reads.
            (agent_id, _NORM_SAMPLE_ROWS + 1),
        )
        complete[table] = len(rows) <= _NORM_SAMPLE_ROWS
        rows = rows[:_NORM_SAMPLE_ROWS]
        scanned[table] = len(rows)
        offenders = 0
        for row_id, blob in rows:
            if not blob or len(blob) % 4:
                # An unreadable width is ``embedding_dimension``'s finding and has
                # its own repair; answering for it here would make two checks
                # report one row.
                continue
            vec = np.frombuffer(bytes(blob), dtype=np.float32)
            norm = float(np.linalg.norm(vec))
            if not np.isfinite(norm):
                # ``nonfinite_embedding`` owns this row, for the same reason.
                continue
            if abs(norm - 1.0) <= _NORM_TOLERANCE:
                continue
            offenders += 1
            if len(samples) < 10:
                samples.append({"table": table, "id": int(row_id), "norm": round(norm, 6)})
        counts[table] = offenders

    result = {
        "count": sum(counts.values()),
        "by_table": counts,
        "rows_scanned": scanned,
        "tolerance": _NORM_TOLERANCE,
        "complete": all(complete.values()),
    }
    if samples:
        result["samples"] = samples
    return result


DEEP_CHECKS: dict = {
    "anonymous_source": deep_anonymous_source,
    "short_content": deep_short_content,
    "stale_profile": deep_stale_profile,
    "orphaned_episodes": deep_orphaned_episodes,
    "calibration_staleness": deep_calibration_staleness,
    "near_duplicate": deep_near_duplicate,
    "unnormalized_content": deep_unnormalized_content,
    "embedding_norm": deep_embedding_norm,
}

DEEP_CHECK_NAMES = list(DEEP_CHECKS)

# Which deep checks actually act on ``fix=True``. The rest are report-only: they
# accept the flag (the runner signature is uniform) and ignore it, so a caller
# passing fix=True gets a silent no-op. The deep_check tool description is
# rendered from this set — audit C26 found the description naming only two of
# the four report-only checks, which is exactly the drift a hand-maintained
# sentence produces. tests/test_structural_gates.py asserts this set against the
# AST, so a check that gains or loses a repair path cannot leave it stale.
DEEP_FIX_CAPABLE = frozenset({"anonymous_source", "short_content"})
DEEP_REPORT_ONLY = tuple(n for n in DEEP_CHECK_NAMES if n not in DEEP_FIX_CAPABLE)
