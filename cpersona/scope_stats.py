"""Process-local cache for the per-scope aggregates the recall path reads.

Every recall re-derives up to three full scans of the isolation scope it is about to
answer before it can answer it: ``COUNT(*)`` over ``memories`` and over ``episodes``
for the pool the quality gate governs (bug-216), and — under ``CONFIDENCE_ENABLED`` —
``MIN/MAX(timestamp)`` over ``memories`` for the confidence span (bug-107 / bug-237).
Their answers change only when a row is written, so a read-heavy agent pays for the
same scans on every call.

This module owns those statements and hands the raw results back. Nothing downstream
moves: the parsing, the ``_parse_timestamp_utc`` calls and the adaptive-threshold
arithmetic stay at their call sites and consume exactly the values the queries
returned, so a cached recall and an uncached one score identically. (The span asks
the same parser only whether an end is one its caller can read; see ``get_span``.)

The two halves are cached under one key but computed independently, so a
confidence-off install never issues the MIN/MAX at all — it is not merely cheap
there, it is absent.

An entry is served when BOTH hold:

- ``database.write_generation()`` is unchanged. The write seam bumps it after every
  commit, so a write THIS process makes invalidates exactly, with no per-write-site
  annotation to forget. The one exception is spelled out at its call site:
  ``transaction(scope_stats_neutral=True)`` withholds the bump for a statement that
  provably moves neither a row count nor a ``timestamp`` (the recall-count
  bookkeeping bump, which would otherwise invalidate the cache on the very recall
  that filled it — the confidence-on case this cache exists for).
- the entry is younger than ``SCOPE_STATS_TTL_SECONDS``. This is the honest bound on
  a writer OUTSIDE this process (a second server on the same file, an operator's
  sqlite3): such a write is invisible to the generation counter, so it is seen
  within the TTL rather than immediately. What that costs is bounded and worth
  stating plainly — these values scale a confidence curve and size the gate pool, so
  a stale one changes how rows are scored, never which rows exist or what a row
  says. ``PRAGMA data_version`` was the alternative and cannot be used: it moves on
  the read connection for every commit made on the write connection, including the
  neutral one above, so it cannot be made blind to a write the generation counter is
  deliberately blind to.

The clock is ``_clock`` (``time.monotonic`` by default) so tests can advance time
without sleeping. Freshly stored entries carry a real timestamp; ``None`` is the
"never stamped" value, because monotonic clocks legitimately read 0.0 shortly after
boot and a 0.0 sentinel would make a genuine reading at that moment mean its
opposite.
"""

from __future__ import annotations

import dataclasses
import time
from typing import Callable

from cpersona import database
from cpersona.config import SCOPE_STATS_CACHE_ENABLED, SCOPE_STATS_TTL_SECONDS
from cpersona.isolation import isolation_where
from cpersona.utils import _parse_timestamp_utc

__all__ = ["clear", "get_pool_counts", "get_span"]

# Injectable clock (see the module docstring). Monotonic, not wall time: the TTL is a
# duration, and a wall clock can step backwards under NTP, which would freeze an
# entry for as long as the correction.
_clock: Callable[[], float] = time.monotonic


@dataclasses.dataclass
class _Entry:
    """One isolation scope's cached halves, each with its own stamp.

    Stamped independently because they are requested independently: a
    confidence-off recall asks only for the counts, and stamping the (never
    computed) span half alongside them would make a later confidence-on call
    believe it had a span of ``None`` in hand.
    """

    span: tuple[str | None, str | None] | None = None
    span_generation: int = -1
    span_at: float | None = None
    counts: tuple[int, int] | None = None
    counts_generation: int = -1
    counts_at: float | None = None


# (agent_id, project_id, channel) -> _Entry. The key is the isolation triple exactly
# as it reaches isolation_where(): the three axes have three different read
# contracts, and project_id=None (no filter) addresses a different row set than
# project_id='' (the global pool only), so the two must not collapse onto one entry.
_cache: dict[tuple[str | None, str | None, str | None], _Entry] = {}

# bug-319: the key is client-supplied, and this map had no cap and no eviction --
# expiry here is a freshness test at READ time, so a stale entry is recomputed and
# re-stamped under the same key rather than removed, and every recall reaches this
# map. Measured: 500 calls with distinct project and channel values left 500
# entries, and 2000 distinct triples traced 788,744 bytes. The three sibling
# per-process maps keyed the same way are all bounded at 256 for exactly this
# reason. Evicting in insertion order is the safe direction here as it is there: a
# scope that has not been asked about recently is the entry whose recomputation
# costs least, and recomputing returns the same answer.
SCOPE_CACHE_ENTRY_CAP = 256


def clear() -> None:
    """Drop every entry. For tests, and for anything that re-points the database."""
    _cache.clear()


def _fresh(generation: int, stamped_at: float | None, now: float) -> bool:
    """True if a half stamped at ``stamped_at`` under ``generation`` may still be served."""
    if stamped_at is None:
        return False
    if generation != database.write_generation():
        return False
    return (now - stamped_at) < SCOPE_STATS_TTL_SECONDS


async def get_span(
    db,
    agent_id: str,
    project_id: str | None = None,
    channel: str = "",
) -> tuple[str | None, str | None]:
    """``(MIN(timestamp), MAX(timestamp))`` over the scope, cached (see module docstring).

    Returns the strings SQLite gave back, NOT a parsed span — the caller that needs a
    span parses them itself, so this cache cannot become a second place where scoring
    arithmetic lives. ``(None, None)`` when the scope holds no parseable timestamp.
    """
    key = (agent_id, project_id, channel)
    now = _clock()
    if SCOPE_STATS_CACHE_ENABLED:
        entry = _cache.get(key)
        if entry is not None and entry.span is not None:
            if _fresh(entry.span_generation, entry.span_at, now):
                return entry.span

    generation = database.write_generation()
    iso = isolation_where(agent_id=agent_id, project_id=project_id, channel=channel)
    # bug-107: the temporal span is computed over the SAME isolation scope as
    # the recall — an agent-wide MIN/MAX let timestamps from unrelated
    # projects/channels scale a tightly-scoped recall's confidence curve.
    # Callers that score corpus-wide (gate calibration) keep the defaults.
    #
    # bug-237: exclude non-timestamps in SQL rather than trusting MIN/MAX. `timestamp`
    # is TEXT NOT NULL but freely allows '' (import_memories defaults a missing field
    # to it, and an explicit "timestamp": "" is stored verbatim), and under BINARY
    # collation '' sorts first — so ONE such row collapsed MIN() to '', the falsy
    # guard at the call site skipped the whole block, and the scope lost both the range
    # scaling and the bug-207 age anchor. The undated rows then fell back to "half the
    # minimum range" (12 h) and outranked every dated row on the time axis: the
    # presence of exactly the row bug-207 exists to place correctly is what disabled
    # the anchor that would have placed it.
    #
    # Two statements, one aggregate each, because SQLite's MIN/MAX optimisation
    # requires exactly one: `MIN(x), MAX(x)` in a single SELECT can only ever be
    # a walk, even over a perfect covering index. Split, each half is a seek to
    # one end of idx_memories_span — 5.3 ms to 0.007 ms at 100,000 rows, and
    # 10.6 ms to 0.007 ms against what shipped before the index existed.
    #
    # The `datetime()` test stays. It was assumed to be what made this
    # unindexable, and it is not: the seek stops at the FIRST row satisfying the
    # whole WHERE, so the function is evaluated on the rows actually visited —
    # one, normally. Its cost is the number of unparseable rows sitting at that
    # end of the scope, not the size of the scope: measured at 0.007 ms with
    # none, 0.012 ms with 100 and 0.248 ms with 5,000, the answer identical to
    # the single-statement form in every case. So the bug-237 predicate is kept
    # rather than traded away for the index, and the hole it plugs stays plugged.
    #
    # The pair is no longer read atomically. Under the ordinary shape — rows
    # arriving, none leaving — that can only widen the range by a row written
    # between the two statements. A delete landing there could invert it, and
    # the call site already floors the range at zero, which is also what it does
    # for a scope with one row. Both are far inside what this cache already
    # accepts: a TTL that serves BOTH numbers up to a minute stale.
    #
    # bug-286: both aggregates order the column as TEXT, and an ISO-8601 stamp's
    # byte order is its chronological order only while every stamp compared
    # carries the same UTC offset -- '2026-05-31T15:00:30+09:00' is 06:00:30Z and
    # sorts after '2026-05-31T11:05:00+00:00'. The seeks stay (they are what makes
    # this cheap) and each end is then settled chronologically among the rows that
    # could be the true end. An offset is under 24 hours, so a stamp's local date
    # is within a day of its UTC one and the true oldest row's local date is at
    # most two days after the text minimum's (the newest's, two before the text
    # maximum's). Only the rows in that window are ordered by julianday(), which
    # is a range over the same index rather than a walk of the scope. Settling it
    # in SQL rather than here keeps this function returning the strings SQLite
    # gave back, as its docstring promises.
    #
    # datetime() is SQLite's reading, and it reads more than the caller's parser
    # does: 'now', a Julian-day number, 30 February, a trailing space. Such a stamp
    # passed the predicate and could be an end -- 'now' sorts after every digit, so
    # it was the text maximum -- and the call site, which needs BOTH ends parsed,
    # then dropped the whole scope's span: bug-237's effect by another spelling.
    # So an end is also checked with the caller's own parser, and one it cannot
    # read is stepped past (read on from just beyond it, in the index's order). The
    # parsed value is not returned; what comes back is still SQLite's string.
    stamps = f"FROM memories WHERE timestamp != '' AND datetime(timestamp) IS NOT NULL{iso.and_clause}"
    sql = f"SELECT {{agg}}(timestamp) {stamps}"
    onward = f"SELECT timestamp {stamps} AND timestamp {{step}} ? ORDER BY timestamp {{order}} LIMIT ?"
    lo_text = await _readable_end(db, sql.format(agg="MIN"), onward.format(step=">", order="ASC"), iso.params)
    hi_text = await _readable_end(db, sql.format(agg="MAX"), onward.format(step="<", order="DESC"), iso.params)
    window = (
        "SELECT timestamp FROM memories "
        f"WHERE timestamp != '' AND datetime(timestamp) IS NOT NULL{iso.and_clause} AND {{edge}} "
        "ORDER BY julianday(timestamp) {order}, timestamp {order}"
    )
    # A row the parser cannot read can sit inside the window and, by julianday(),
    # past the true end, so the row the window answers is not taken on trust (see
    # _settle). Each end found above is readable and inside its own window, so no
    # row here means a delete landed between the statements, and the end stands.
    if lo_text is not None:
        rows = await _settle(
            db,
            window,
            order="ASC",
            edge="timestamp < date(substr(?, 1, 10), '+3 days')",
            params=(*iso.params, lo_text),
        )
        lo_text = rows[0][0] if rows else lo_text
    if hi_text is not None:
        rows = await _settle(
            db,
            window,
            order="DESC",
            edge="timestamp >= date(substr(?, 1, 10), '-2 days')",
            params=(*iso.params, hi_text),
        )
        hi_text = rows[0][0] if rows else hi_text
    span = (lo_text, hi_text)
    _store(key, "span", span, generation, now)
    return span


def _readable(text) -> bool:
    """True if the span's caller can parse ``text`` -- it parses both ends itself."""
    return isinstance(text, str) and _parse_timestamp_utc(text) is not None


#: Rows read per round trip while unreadable values are walked past.
_SETTLE_PAGE = 256


async def _readable_end(db, sql: str, onward: str, params) -> str | None:
    """The single aggregate ``sql`` answers, stepped past values the caller cannot parse.

    The aggregate is one seek, and normally the whole cost. Only when the parser
    declines its answer is ``onward`` read: the scope's stamps beyond a given one, in
    order away from that end, a page at a time, until one the parser reads.

    bug-1039: each declined value was answered with the aggregate again from just
    beyond it, one statement per distinct unreadable value at that end, and
    ``store`` keeps a stamp as it is given. A page costs one statement for up to
    ``_SETTLE_PAGE`` values, and the next page starts beyond the last value of this
    one, so a value stored many times is still passed in one step, as it was.
    """
    rows = await db.execute_fetchall(sql, params)
    text = rows[0][0] if rows else None
    while text is not None and not _readable(text):
        page = await db.execute_fetchall(onward, (*params, text, _SETTLE_PAGE))
        text = None
        for (stamp,) in page:
            if _readable(stamp):
                return stamp
            text = stamp  # unreadable: the next page starts beyond it
    return text




async def _settle(db, window: str, *, order: str, edge: str, params) -> list:
    """The window's first row the caller can parse, in the window's order: ``[]`` if none.

    The first row is asked for alone, which is the whole cost normally. Only when the
    parser declines it is the same window read on, in order, until a row it can read.

    bug-976: a declined value was excluded and the window asked again, so N such
    values cost N statements of about N rows each, and the exclusion list grew one
    bound parameter per value until SQLite refused the statement.
    """
    sql = window.format(order=order, edge=edge)
    rows = await db.execute_fetchall(f"{sql} LIMIT 1", params)
    if not rows or _readable(rows[0][0]):
        return rows
    async with db.execute(sql, params) as cursor:  # bug-976: one statement, read on in order
        while page := await cursor.fetchmany(_SETTLE_PAGE):
            for row in page:
                if _readable(row[0]):
                    return [row]
    return []


async def get_pool_counts(
    db,
    agent_id: str,
    project_id: str | None = None,
    channel: str = "",
) -> tuple[int, int]:
    """``(memories, episodes)`` row counts over the scope, cached (see module docstring).

    Returned as two numbers rather than their sum so the tables stay separately
    visible to anything else that reads the same scope; the caller that gates on the
    pool adds them.
    """
    key = (agent_id, project_id, channel)
    now = _clock()
    if SCOPE_STATS_CACHE_ENABLED:
        entry = _cache.get(key)
        if entry is not None and entry.counts is not None:
            if _fresh(entry.counts_generation, entry.counts_at, now):
                return entry.counts

    generation = database.write_generation()
    iso = isolation_where(agent_id=agent_id, project_id=project_id, channel=channel)
    # bug-216: both counts are scoped like the recall itself, for the same reason
    # bug-107 scoped the temporal span — a tightly-scoped recall must not be gated by
    # another project's volume.
    memory_count = (
        await db.execute_fetchall(f"SELECT COUNT(*) FROM memories{iso.where}", iso.params)
    )[0][0]
    episode_count = (
        await db.execute_fetchall(f"SELECT COUNT(*) FROM episodes{iso.where}", iso.params)
    )[0][0]
    counts = (memory_count, episode_count)
    _store(key, "counts", counts, generation, now)
    return counts


def _store(key, half: str, value, generation: int, now: float) -> None:
    """Record a computed half, unless a write landed while it was being computed.

    The queries above are awaits, so another coroutine's commit can land between the
    generation read and here; storing under the pre-read generation would stamp a
    torn read as current. Skipping the store costs one recomputation.
    """
    if not SCOPE_STATS_CACHE_ENABLED or generation != database.write_generation():
        return
    entry = _cache.setdefault(key, _Entry())
    setattr(entry, half, value)
    setattr(entry, f"{half}_generation", generation)
    setattr(entry, f"{half}_at", now)
    while len(_cache) > SCOPE_CACHE_ENTRY_CAP:
        _cache.pop(next(iter(_cache)))
