"""Stateless helper functions for CPersona.

No global mutable state; all functions are pure or depend only on imported
config constants.
"""

import array
import bisect
import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta, timezone

from cpersona.config import (
    BOOST_DECAY_RATE,
    COSINE_CEIL,
    COSINE_FLOOR,
    DECAY_CEIL,
    DECAY_FLOOR,
    DECAY_RATE,
    FUTURE_TIMESTAMP_SKEW_SECONDS,
    MAX_CONTENT_LENGTH,
    MAX_PROFILE_LENGTH,
    MIN_TIME_RANGE_HOURS,
    RECALL_BOOST,
    RECENT_RECALL_PENALTY,
    RECENT_RECALL_WINDOW_MIN,
    REFERENCE_HOURS,
    RESOLVED_DECAY_FACTOR,
    require_positive_cap,
)


# SQLite stores INTEGER as a signed 64-bit value, and binding a Python int outside
# that range raises OverflowError instead of matching nothing. Ids arrive from
# callers as unbounded JSON integers (or digit runs inside a ref), so every seam
# that binds one asks this first.
_SQLITE_INTEGER_MIN = -(2**63)
_SQLITE_INTEGER_MAX = 2**63 - 1


def fits_sqlite_integer(value: int) -> bool:
    """Whether ``value`` can be bound as an SQLite INTEGER. No row id lies outside it."""
    return _SQLITE_INTEGER_MIN <= value <= _SQLITE_INTEGER_MAX


def _clamp_limit(limit: int, cap: int) -> int:
    """Clamp a user-supplied limit to [0, cap], preventing negative bypass."""
    return min(max(0, limit), cap)


def batches(rows: Sequence, text_of: Callable, most: int, characters: int) -> Iterator:
    """``rows`` in order, in runs of at most ``most`` whose texts add up to at most
    ``characters``. A row whose text alone is longer is a run of its own."""
    start = held = 0
    for i, row in enumerate(rows):
        size = len(text_of(row) or "")
        if i > start and (i - start >= most or held + size > characters):
            yield rows[start:i]
            start, held = i, 0
        held += size
    if start < len(rows):
        yield rows[start:]


_MENTION_PATTERN = re.compile(r"<@!?\d+>")
_MEMORY_ANNOTATION_PATTERN = re.compile(r"\[Memory from [^\]]+\]\s*")


# bug-217 (bug-121's class, one step up in length): the bidirectional prefix test
# below exists ONLY to absorb the truncation asymmetry between a preview/context
# echo and the full stored row, which cannot arise for a short entry. Without a
# floor, a 2-character acknowledgement arriving through recall_with_context's
# external_context ("ok", "yes", "はい") prefix-matched every memory that starts
# with it and removed them from the candidate set before ranking — silently, since
# the exclusion happens inside the retrievers and nothing in the response reports
# it. Entries below this length must therefore match exactly.
EXCLUDE_PREFIX_MIN_CHARS = 32


class ExcludeSet(frozenset):
    """The entries ``_content_excluded`` tests rows against, indexed once per recall.

    The list is the caller's (``exclude_contents``, or every ``external_context``
    entry), and testing a row by walking it made one recall cost candidate rows x
    entries of synchronous work on the event loop. Here an exact match is a set
    lookup, and the entries at or above the prefix floor are kept sorted, so a row
    is answered by a few bisections whatever the list's length.
    """

    def __new__(cls, entries=()):
        self = super().__new__(cls, entries)
        self.prefix_entries = sorted(e for e in self if len(e) >= EXCLUDE_PREFIX_MIN_CHARS)
        # bug-966: for each entry, the shortest entry it starts with (itself if
        # none). In sorted order an entry follows every entry it starts with, and
        # those are the chain the entry before it leaves on the stack, so one pass
        # finds them all.
        self.prefix_roots = []
        chain: list[str] = []
        for entry in self.prefix_entries:
            while chain and not entry.startswith(chain[-1]):
                chain.pop()
            chain.append(entry)
            self.prefix_roots.append(chain[0])
        return self


def _content_excluded(content: str, exclude_set: set[str]) -> bool:
    """Check if content matches any excluded string (starts-with, normalized).

    Handles truncation asymmetry: conversation_context entries may be truncated
    to 500 chars while a stored memory runs to MAX_CONTENT_LENGTH. The
    starts_with check in both directions accounts for this — but only for entries
    of at least ``EXCLUDE_PREFIX_MIN_CHARS`` (bug-217); a shorter entry has to be
    an exact (case-insensitive) match to exclude anything.

    A caller testing many rows passes an ``ExcludeSet`` built once; a plain set is
    indexed on every call.
    """
    if not exclude_set:
        return False
    normalized = content.strip().lower()
    # bug-121: '' starts-with-matches every exclude entry (str.startswith('') is
    # always True in the reversed check), so any exclude filter silently dropped
    # every legitimately-empty-content memory. Empty content can never be a
    # dedup hit — nothing meaningful to deduplicate against.
    if not normalized:
        return False
    index = exclude_set if isinstance(exclude_set, ExcludeSet) else ExcludeSet(exclude_set)
    # An entry equal to the row excludes it at any length; below the floor that is
    # the only way an entry excludes anything (bug-217).
    if normalized in index:
        return True
    prefixed = index.prefix_entries
    if not prefixed:
        return False
    # An entry that starts with the row: every such entry sorts at or right after it.
    at = bisect.bisect_left(prefixed, normalized)
    if at < len(prefixed) and prefixed[at].startswith(normalized):
        return True
    # An entry the row starts with. Such an entry sorts at or below the row, and
    # every string between the two starts with it, so the greatest entry not above
    # the row starts with it too. The row therefore starts with some entry exactly
    # when it starts with the shortest entry that greatest one starts with
    # (bug-966: one test, not a walk that could shorten the row one character a
    # pass).
    at = bisect.bisect_right(prefixed, normalized) - 1
    return at >= 0 and normalized.startswith(index.prefix_roots[at])


def _sanitize_with_cap(content: str, cap: int) -> tuple[str, bool]:
    """Strip the annotation and whitespace, then apply ``cap``.

    bug-175: callers derived the ``truncated`` flag from ``len(raw) > cap``, but
    the raw string still carries the ``[Memory from ...]`` annotation this
    function strips. Content whose annotation alone pushed it over the cap was
    therefore reported as truncated while the stored text had not been cut —
    and update_memory's description promises the flag marks a real cap hit. The
    decision belongs where the cut happens, so the flag is returned with it.
    """
    content = _strip_annotations(content)
    content = content.strip()
    truncated = len(content) > cap
    if truncated:
        # The cut can expose whitespace the strip above already removed from the
        # end; trimming it here keeps a second pass from shortening the text again.
        content = content[:cap].rstrip()
    return content, truncated


_ANNOTATION_OPEN = "[Memory from "
_WHITESPACE_RUN = re.compile(r"\s*")


def _annotation_spans(text: str):
    """Where ``_MEMORY_ANNOTATION_PATTERN`` matches ``text``, as (start, end), left to right.

    bug-953: the pattern's greedy body runs from every opening it tries to the next
    ']', or to the end of the text and back when there is none, so a text made of
    many openings with no ']' after them cost the square of its length. An opening
    with no ']' after it has none after any later opening either, so the scan ends
    there and reads each character a bounded number of times.
    """
    at = 0
    while (start := text.find(_ANNOTATION_OPEN, at)) != -1:
        body = start + len(_ANNOTATION_OPEN)
        close = text.find("]", body)
        if close == -1:
            return
        if close == body:
            # An empty body: no annotation starts here.
            at = start + 1
            continue
        end = _WHITESPACE_RUN.match(text, close + 1).end()
        yield start, end
        at = end


def _keep_range(ranges: array.array, start: int, end: int) -> None:
    """Append [start, end) to ``ranges``, merged into the last range when they touch.

    ``ranges`` holds each range as two numbers in a row, its start and its end.
    """
    if start == end:
        return
    if ranges and ranges[-1] == start:
        ranges[-1] = end
    else:
        ranges.append(start)
        ranges.append(end)


def _ranges_tail(text: str, ranges: array.array, count: int) -> str:
    """The last ``count`` characters of the text ``ranges`` select from ``text``."""
    parts = []
    i = len(ranges) - 2
    while count > 0:
        start, end = ranges[i], ranges[i + 1]
        take = min(count, end - start)
        parts.append(text[end - take:end])
        count -= take
        i -= 2
    return "".join(reversed(parts))


def _drop_ranges_tail(ranges: array.array, count: int) -> None:
    """Remove the last ``count`` characters from the text ``ranges`` select."""
    while count > 0:
        start, end = ranges[-2], ranges[-1]
        if end - start <= count:
            del ranges[-2:]
            count -= end - start
        else:
            ranges[-1] = end - count
            count = 0


def _strip_annotations(content: str) -> str:
    """``content`` with every ``[Memory from ...]`` annotation removed, to a fixed point.

    One ``sub`` pass can assemble a new annotation out of the text on either side
    of the one it removed ('[Memory fr[Memory from a] om b] x' becomes
    '[Memory from b] x'). A store keeps that one-pass text, and every later pass
    over it -- an import re-sanitising a backup, the annotation repair -- changes it
    again, so a round trip altered the text and a re-import missed the dedup probe
    and added a second row. The result here holds no annotation, so sanitising it
    again leaves it as it is.

    Ordinary content is a fixed point after one pass and gets exactly that pass's
    text. Otherwise the text is reduced in one left-to-right scan rather than by
    repeating the pass: each repeat removes as little as one nested layer, which
    makes the repetition quadratic in a text built of many layers. Both run in time
    linear in the text, which reaches here before any cap is applied (bug-953).
    """
    original = content
    # One pass of the pattern, as ``_MEMORY_ANNOTATION_PATTERN.sub("", content)``.
    parts = []
    at = 0
    for start, end in _annotation_spans(content):
        parts.append(content[at:start])
        at = end
    if parts:
        parts.append(content[at:])
        content = "".join(parts)
        # One slice per annotation removed, not held through the slow path (bug-1008).
        del parts
    if next(_annotation_spans(content), None) is None:
        return content
    # An annotation ends at the first ']' after its opening, so the text is scanned
    # one ']'-terminated piece at a time. The kept text is held as ranges of
    # `original` and `size` is its length. bug-1008: not as one list item per
    # character, and not as an object per range either. A range that does not touch
    # the one before it follows a removed annotation of at least 15 characters, so
    # 16 bytes a range in a flat array stay within about a byte per character.
    # `region` is where the kept text after its last ']' begins: an annotation can
    # only start there. That text never holds a whole opening, so one can only start
    # in its last `reach` characters and run on into the next piece.
    reach = len(_ANNOTATION_OPEN) - 1
    kept = array.array("q")
    size = 0
    region = 0
    after_removal = False
    at = 0
    while True:
        close = original.find("]", at)
        stop = len(original) if close == -1 else close
        if after_removal:
            # The pattern's trailing \s* goes with the annotation it follows.
            at = _WHITESPACE_RUN.match(original, at, stop).end()
            after_removal = False
        if close == -1:
            _keep_range(kept, at, stop)
            break
        base = max(region, size - reach)
        carried = size - base
        look = _ranges_tail(original, kept, carried) + original[at:close]
        start = look.find(_ANNOTATION_OPEN)
        if start != -1 and start + len(_ANNOTATION_OPEN) < len(look):
            # The earliest opening with a non-empty body closes at this ']':
            # drop it and everything after it up to here.
            if start < carried:
                _drop_ranges_tail(kept, carried - start)
                size = base + start
            else:
                _keep_range(kept, at, at + start - carried)
                size += start - carried
            after_removal = True
        else:
            _keep_range(kept, at, close + 1)
            size += close + 1 - at
            region = size
        at = close + 1
    return "".join(original[kept[i]:kept[i + 1]] for i in range(0, len(kept), 2))


def _strip_mentions(content: str) -> str:
    """``content`` with every Discord mention (``<@123>``, ``<@!123>``) removed, to a fixed point.

    One ``sub`` pass leaves a mention it assembled out of the text on either side of
    one it removed ('<@<@1>2>' becomes '<@2>'), as ``_strip_annotations`` describes
    for annotations, so the mention repair rewrote such a row again on every run.
    A mention holds no '<' or '>', so two can never overlap, and every order of
    removal ends at the same text. A stack reaches it in one scan: a mention is
    dropped as soon as its closing '>' completes one at the end of what is kept.
    A '>' that completes none is never removed later, so the digits before it are
    read once and the scan stays linear.
    """
    once = _MENTION_PATTERN.sub("", content)
    if not _MENTION_PATTERN.search(once):
        return once
    kept: list[str] = []
    for ch in content:
        kept.append(ch)
        if ch != ">":
            continue
        i = len(kept) - 2
        while i >= 0 and kept[i].isdecimal():
            i -= 1
        if i == len(kept) - 2:
            continue
        if i >= 0 and kept[i] == "!":
            i -= 1
        if i >= 1 and kept[i] == "@" and kept[i - 1] == "<":
            del kept[i - 1 :]
    return "".join(kept)


def content_cap() -> int:
    """The memory/episode cap ``sanitize_content_with_flag`` cuts at.

    A message about a cut quotes this rather than the kept text's length: the cut
    trims the whitespace it exposes, so the kept text can be shorter than the cap.
    """
    # The server refuses a non-positive cap at startup; this keeps a library
    # caller from storing every text emptied or shortened under one.
    return require_positive_cap("CPERSONA_MAX_CONTENT_LENGTH", MAX_CONTENT_LENGTH)


def profile_cap() -> int:
    """The profile cap ``sanitize_profile_with_flag`` cuts at (see content_cap)."""
    return require_positive_cap("CPERSONA_MAX_PROFILE_LENGTH", MAX_PROFILE_LENGTH)


def sanitize_content_with_flag(content: str) -> tuple[str, bool]:
    """Sanitize a memory/episode write, and report whether the cap cut anything."""
    return _sanitize_with_cap(content, content_cap())


def sanitize_profile_with_flag(profile: str) -> tuple[str, bool]:
    """Sanitize a profile write against the profile's own cap.

    Same seam as ``sanitize_content_with_flag`` — the two paths differ only in
    which ceiling applies. The profile row is injected into every recall response
    and is never preview-trimmed (bug-117), so its bound cannot be inherited from
    a constant that a later line intends to relax; see config.MAX_PROFILE_LENGTH.
    """
    return _sanitize_with_cap(profile, profile_cap())


def _sanitize_content(content: str) -> str:
    """Sanitize content before storing in memory.

    Removes [Memory from ...] annotations, trims whitespace, and enforces
    length limit. Discord-specific sanitization (mention stripping) is
    handled by the Discord bridge before content reaches CPersona.
    """
    return sanitize_content_with_flag(content)[0]


def generate_mem_key(agent_id: str, message: dict) -> str:
    """Generate a unique key for a memory entry (2.1-compatible)."""
    ts = message.get("timestamp", datetime.now(timezone.utc).isoformat())
    content = message.get("content", "")
    hash_input = f"{agent_id}:{ts}:{content}"
    short_hash = hashlib.sha256(hash_input.encode()).hexdigest()[:8]
    return f"mem:{agent_id}:{ts}:{short_hash}"


def _format_memory_timestamp(ts_raw: str) -> str | None:
    """Convert an ISO-8601 timestamp to a human-readable local time annotation.

    Uses the OS-local timezone (no hardcoded TZ). Returns None on parse failure.
    """
    if not ts_raw:
        return None
    try:
        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            # bug-114 class: naive DB timestamps are UTC (SQLite datetime('now')),
            # not system-local — anchor before converting to local for display.
            dt = dt.replace(tzinfo=timezone.utc)
        local_dt = dt.astimezone()
        tz_name = local_dt.strftime("%Z")
        return local_dt.strftime(f"%Y-%m-%d %H:%M {tz_name}")
    except (ValueError, OSError):
        return None


def _parse_timestamp_utc(ts_raw: str) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC datetime.

    Naive timestamps are UTC by invariant (bug-114): every DB-written naive
    value comes from SQLite ``datetime('now')``, which emits UTC without an
    offset. ``astimezone()`` on a naive datetime would instead assume
    system-local time and shift the value by the host's UTC offset (on a JST
    host, 9 hours) — silently corrupting recall-boost decay and the episode
    boundary factor on every non-UTC deployment.
    """
    if not ts_raw:
        return None
    try:
        dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OSError, OverflowError):
        # OverflowError: a well-formed stamp at the edge of the range whose offset
        # carries its UTC instant past year 1 or year 9999 ('0001-01-01T00:00:00+01:00').
        # No instant can be placed for it, so it reads as unparseable like any other.
        return None


def future_timestamp_issue(ts_raw: str, *, now: datetime | None = None) -> dict | None:
    """The verdict every write seam shares on a caller-supplied ``timestamp``.

    Returns ``None`` when there is nothing to report, and a description of the
    excess when the stamp names a moment further ahead of this clock than
    ``FUTURE_TIMESTAMP_SKEW_SECONDS`` allows. The boundary itself is accepted:
    exactly ``now + allowance`` is inside the range a correct client can produce
    across a network hop, and only what is past it is a claim about the future.

    A stamp ``_parse_timestamp_utc`` declines is judged the way the SQL readers
    read it. SQLite's date functions accept spellings that parser does not -- a
    Julian-day number ('2500000' is 2132), 'now', 30 February, a lower-case 'z' --
    and the ``future_timestamp`` check and the time filters read the column
    through them. Answering "nothing to report" for such a stamp let ``reject``
    store a moment every SQL reader places a century ahead, while it refused the
    ISO spelling of a nearer one.

    A stamp neither reader can parse answers ``None`` — the same as a fine one,
    deliberately. ``invalid_timestamp`` owns that row and repairs it; a stamp
    nobody can parse is not a stamp anyone can call early, and having two
    findings claim it would make the repairs race.

    One function decides this for every seam that writes a timestamp. The seams
    then differ in what they DO with it — ``store`` may refuse, a restore never
    does — but not in where "ahead of the clock" begins, which is the part that
    would rot if each of them spelled it out (see the gate in
    ``tests/test_structural_gates.py``).
    """
    reference = now if now is not None else datetime.now(timezone.utc)
    parsed = _parse_timestamp_utc(ts_raw)
    if parsed is None:
        return _sqlite_future_timestamp_issue(ts_raw, reference)
    ahead = (parsed - reference).total_seconds()
    if ahead <= FUTURE_TIMESTAMP_SKEW_SECONDS:
        return None
    return {
        "timestamp": ts_raw,
        "ahead_by_seconds": round(ahead, 3),
        "allowance_seconds": FUTURE_TIMESTAMP_SKEW_SECONDS,
    }


def future_timestamp_boundary(*, now: datetime | None = None) -> str:
    """The latest instant a caller-supplied stamp may name, spelled canonically.

    The same allowance, the same clock and the same module as
    ``future_timestamp_issue`` -- so a caller that has to compare in SQL still
    compares against the definition used everywhere else.

    A SQL caller passes this instead of reaching for ``datetime('now')``,
    because SQL's clock is a SECOND clock and one this project's test harness
    does not freeze. A predicate written against it answers differently in
    December than in January for the same rows and the same code, which is a
    finding that reports the calendar rather than the corpus.
    """
    reference = now if now is not None else datetime.now(timezone.utc)
    boundary = reference + timedelta(seconds=FUTURE_TIMESTAMP_SKEW_SECONDS)
    # bug-378: rendered with the subsecond part. Truncating it here truncated the
    # SQL side of the comparison too -- both the boundary and the row's stamp were
    # cut to the second -- so a row less than a second past the allowance compared
    # equal and was missed, while `future_timestamp_issue`, which subtracts real
    # instants, called the same row ahead. The two are supposed to agree about
    # where "ahead" begins; the precision is part of that agreement.
    return boundary.strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _sqlite_future_timestamp_issue(ts_raw: str, reference: datetime) -> dict | None:
    """``future_timestamp_issue`` for a stamp only SQLite's date functions read.

    The verdict is SQLite's own comparison -- the predicate ``future_timestamp``
    evaluates against ``future_timestamp_boundary`` -- so the write seam and the
    health check cannot disagree about such a row. A private in-memory connection
    evaluates it: how a stamp reads is a property of the SQLite library, not of any
    database, and the seams that call this are not all holding a connection.
    """
    if not ts_raw:
        return None
    conn = sqlite3.connect(":memory:")
    try:
        ahead, seconds = conn.execute(
            "SELECT strftime('%Y-%m-%d %H:%M:%f', ?1) > strftime('%Y-%m-%d %H:%M:%f', ?2),"
            " (julianday(?1) - julianday(?3)) * 86400.0",
            (ts_raw, future_timestamp_boundary(now=reference), reference.isoformat()),
        ).fetchone()
    finally:
        conn.close()
    # NULL when SQLite cannot read the stamp either: no reader places it anywhere.
    if not ahead:
        return None
    return {
        "timestamp": ts_raw,
        "ahead_by_seconds": round(seconds, 3),
        "allowance_seconds": FUTURE_TIMESTAMP_SKEW_SECONDS,
    }


def episode_timestamp(start_time: str | None, created_at: str | None) -> str:
    """The time an episode is scored and shown by: its own ``start_time``, else the time
    the row was recorded.

    bug-213: ``episodes.start_time`` is nullable and 338 of 505 episodes on this
    project's deployment carry NULL there, while ``episodes.created_at`` is
    ``TEXT NOT NULL DEFAULT (datetime('now'))`` and every row has one. Every read path
    passed ``start_time or ""`` straight through, so those rows reached
    ``_compute_confidence`` with no timestamp at all and took bug-207's imputed age —
    an age SYNTHESISED from the corpus span while the same row carried a usable time.

    ``created_at`` is a good enough stand-in and is measured, not assumed: across the 167
    episodes holding both values it trails ``start_time`` by under 24h in 93.4% of cases
    (mean +8.8h, max +209h), against an imputation whose median error on the same
    deployment was 950h. The imputation's error is also one-directional — a flat corpus
    midpoint (1713h there) ages every recent episode at once, which is what made
    session-start grounding lose the episodes it exists to surface.

    It remains an approximation, and the only one the row itself can supply: ``created_at``
    is when the episode was RECORDED, not when what it describes happened. It is read, never
    written back — the data stays as it is (the same rule bug-207 set). When neither value
    parses, ``_compute_confidence`` still imputes and still reports ``age_unknown``:
    bug-207's branch is narrowed to the rows that genuinely have no time, not removed.

    One implementation for one invariant: every path that turns an episode row into a
    recall result calls this, so the age a row is ranked by cannot depend on which
    retriever found it.
    """
    return start_time or created_at or ""


# bug-184: fingerprint of the scoring function below. The calibrated recall gate is an
# operating point measured ON a specific score distribution, so it may only be restored
# for the scoring function it was calibrated on — restoring it across a scoring change
# gates a different quantity than was measured and silently over-filters. The calibration
# sidecar stamps this string; ``ensure_calibrated_on_startup`` treats a mismatch (or an
# absent key — every pre-2.5.2b2 sidecar) exactly like an embedding-dimension change and
# forces recalibration.
#
# BUMP THIS whenever a change shifts the confidence/score distribution: the branch
# structure of ``_compute_confidence``, its constants (COSINE_FLOOR/CEIL, the decay
# rates), the episode penalty, or which rows reach scoring carrying a cosine at all. The
# 2.5.2b2 cosine backfill (bug-155) is the first such change — it moved FTS-only rows off
# the cosine-less ``sqrt(time_decay)`` branch, lowering their scores by construction. The
# 2.5.4a3 unknown-age imputation (bug-207) is the second: a row whose timestamp does not
# parse no longer takes the ``time_decay`` of 1.0 reserved for a row written this instant,
# so every undated row scores lower than the sidecar was calibrated against — two thirds
# of the episodes on this project's deployment. The 2.5.5a1 created_at fallback (bug-213)
# is the third, and it moves the same two thirds again: an episode with no start_time is
# now scored on the time it was recorded instead of on the imputed corpus midpoint, which
# on this deployment raises every recent episode and lowers the older ones — the imputed
# age was a single flat value for rows whose real ages span months.
# The 2.5.5a3 episode-penalty exemption (bug-257) is the fourth: episode rows no longer
# enter the boundary penalty at all, so every episode older than the boundary scores up
# to 2x higher (the EPISODE_DECAY_FLOOR was 0.5) than the sidecar was calibrated against.
# The 2.6.0a7 fusion ordering is the fifth: with confidence enabled, the gate no longer
# compares the confidence score but the fused score (CPERSONA_CONFIDENCE_ORDERING=fusion,
# docs/PRIOR_FUNCTION_DESIGN.md §5), so a gate calibrated on confidence gates a quantity
# it was not measured on. The episode penalty's default also went off in 2.6.0a7.
SCORING_VERSION = "260a7-confidence-gates-nothing"


def _compute_confidence(
    raw_cosine: float | None,
    timestamp_str: str,
    *,
    resolved: bool = False,
    deep: bool = False,
    time_range_hours: float = 0.0,
    newest_age_hours: float | None = None,
    recall_count: int = 0,
    last_recalled_at_str: str = "",
) -> dict:
    """Compute confidence metadata for a recall result (v2.3.2+).

    Returns a dict with 'age_hours', 'score', and optionally 'cosine', 'resolved'.
    Score = sqrt(norm_cos × time_decay) × completion_factor.
    When deep=True, time_decay and completion_factor are both 1.0.

    v2.4.4: Dynamic time decay + recall boost with gradual decay.
    Boost protection fades slowly (BOOST_DECAY_RATE) if memory is
    not recalled again, converging back to DECAY_FLOOR.
    """
    now = datetime.now(timezone.utc)

    parsed = _parse_timestamp_utc(timestamp_str)
    # bug-207: an unparseable or empty timestamp used to leave age_hours at 0.0. That is
    # not "unknown" — it is the exact age of a row written this instant, so the rows whose
    # age nobody knows took the full time_decay of 1.0 that no dated row can reach, and
    # outranked every row whose age IS known. Measured on this project's deployment: all
    # 2,221 memories carry a timestamp, while 333 of 500 episodes have no start_time, and
    # _search_episodes_fts passes that straight through as "". Two thirds of the episodes
    # were therefore ranked above every dated memory on the time axis.
    #
    # bug-213 narrowed which rows reach this branch: the episode read paths now fall back
    # to episodes.created_at (utils.episode_timestamp), so a row that HAS a recorded time
    # is scored on it rather than on the midpoint below. What remains here is the case the
    # fallback cannot serve — a row with no usable time at all — and the imputation is
    # still the answer for it.
    #
    # An unknown age is now placed in the middle of the corpus's own AGE range: neutral
    # rather than newest, deterministic, derived from values the caller already computed,
    # and it never writes a fabricated timestamp back to the row. The caller is told, via
    # age_unknown, that the age it is reading was imputed.
    #
    # The anchor matters. time_range_hours is the corpus's internal WIDTH (MAX - MIN of
    # the timestamps), while every dated row's age is measured from now, so half the width
    # is only a midpoint when the newest row is roughly now. On a scope whose newest row
    # is itself old, half the width is YOUNGER than every dated row and the defect returns
    # intact: with oldest 51d / newest 21d (width 720h) an imputed 360h outscores the 504h
    # newest. Anchoring on the newest row's age fixes both ends —
    # newest_age + width/2 == ((now - newest) + (now - oldest)) / 2 — and it collapses to
    # the newest row's own age when the scope holds a single timestamp (width 0), which
    # ties rather than wins.
    effective_range = max(MIN_TIME_RANGE_HOURS, time_range_hours)
    age_unknown = parsed is None
    if parsed:
        age_hours = max(0.0, (now - parsed).total_seconds() / 3600)
    elif newest_age_hours is not None:
        age_hours = max(0.0, newest_age_hours) + max(0.0, time_range_hours) / 2.0
    else:
        # No anchor: the caller scored rows without computing a corpus span at all (the
        # gate-calibration path, or a scope whose memories table is empty). Half the
        # floored width is the pre-anchor behaviour, and it still assumes a live corpus —
        # the one case this fix cannot reach, kept explicit rather than silently correct.
        age_hours = effective_range / 2.0

    raw_boost = math.log(1 + recall_count) * RECALL_BOOST
    if raw_boost > 0 and last_recalled_at_str:
        last_recalled = _parse_timestamp_utc(last_recalled_at_str)
        if last_recalled:
            hours_since = max(0.0, (now - last_recalled).total_seconds() / 3600)
            boost_decay = 1.0 / (1.0 + hours_since * BOOST_DECAY_RATE)
            raw_boost *= boost_decay
    effective_floor = min(DECAY_CEIL, DECAY_FLOOR + raw_boost)

    if deep:
        time_decay = 1.0
    elif time_range_hours > 0:
        effective_rate = DECAY_RATE / max(1.0, effective_range / REFERENCE_HOURS)
        time_decay = max(effective_floor, 1.0 / (1.0 + age_hours * effective_rate))
    else:
        time_decay = max(effective_floor, 1.0 / (1.0 + age_hours * DECAY_RATE))
    completion_factor = 1.0 if (deep or not resolved) else RESOLVED_DECAY_FACTOR

    recency_penalty = 1.0
    if last_recalled_at_str and not deep:
        lr = _parse_timestamp_utc(last_recalled_at_str)
        if lr:
            minutes_since = max(0.0, (now - lr).total_seconds() / 60)
            if minutes_since < RECENT_RECALL_WINDOW_MIN:
                recency_penalty = RECENT_RECALL_PENALTY

    confidence: dict = {"age_hours": round(age_hours, 1)}
    if age_unknown:
        # bug-207: age_hours above is imputed, not observed. Saying so is the difference
        # between a caller reading a measurement and a caller reading a default.
        confidence["age_unknown"] = True
    if resolved:
        confidence["resolved"] = True

    if raw_cosine is not None:
        denom = COSINE_CEIL - COSINE_FLOOR
        norm_cos = max(0.0, min(1.0, (raw_cosine - COSINE_FLOOR) / denom)) if denom > 0 else 0.0
        confidence["cosine"] = round(raw_cosine, 4)
        confidence["score"] = round(math.sqrt(norm_cos * time_decay) * completion_factor * recency_penalty, 4)
    else:
        confidence["score"] = round(math.sqrt(time_decay) * completion_factor * recency_penalty, 4)

    return confidence


def error_response(message: str, **extra) -> dict:
    """The one shape a tool answers with when the call could not be carried out.

    2.5.2b1 (audit C23): the surface used to answer failures two ways — five
    sites returned ``{"ok": False, "error": ...}`` and twenty-nine returned a
    bare ``{"error": ...}`` with no ``ok`` key at all. A caller checking ``ok``
    therefore read ``None`` for most failures, which is the same defect b1-1
    fixed inside ``store``: the obvious field did not answer the obvious
    question. Every tool-level failure now carries both — ``ok`` for the
    caller that branches on a boolean, ``error`` for the one that wants the
    reason.

    ``extra`` carries the per-tool fields a specific failure still owes its
    caller (``episode_id=None``, an ``errors`` list, a rollback flag).
    """
    return {"ok": False, "error": message, **extra}


def lone_surrogate_issue(**fields: object) -> str | None:
    """The refusal for the first text field holding a lone UTF-16 surrogate, else None.

    A client that cuts a string by UTF-16 code units can send half of a surrogate
    pair (JSON ``"\\udfff"``), and JSON decoding hands it over as a code point no
    UTF-8 encoder accepts. SQLite binds text as UTF-8, so the value raised out of
    the first statement that bound it -- the dedup probe, the search, the INSERT --
    and the tool answered with a bare error instead of its own refusal shape. A
    whole pair decodes to one ordinary character and passes. Fields that are not
    strings are left to the caller's other checks.
    """
    for name, value in fields.items():
        if not isinstance(value, str):
            continue
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            return (
                f"{name} holds a lone UTF-16 surrogate (U+{ord(value[exc.start]):04X} at "
                f"position {exc.start}), half of a character that cannot be stored or "
                "searched; send the whole character"
            )
    return None


# A UTF-16 surrogate code point, which no UTF-8 encoder accepts.
_SURROGATE = re.compile("[\ud800-\udfff]")


def _argument_path(stack: list, step) -> str:
    """The name ``lone_surrogate_in`` gives the value ``step`` leads to from ``stack``.

    A step is (whether its container is a dictionary, the key or index taken).
    """
    steps = [entry[0] for entry in stack[1:]]
    if stack:
        steps.append(step)
    path = ""
    for in_dict, key in steps:
        if in_dict:
            path = f"{path}.{key}" if path else str(key)
        else:
            path = f"{path}[{key}]"
    return path


def lone_surrogate_in(arguments: dict) -> str | None:
    """:func:`lone_surrogate_issue` over every string in a tool call's arguments.

    Nested values count: an association's entity name or a history entry is bound
    as text like any top-level argument. A field is named by its path
    (``associations.entities[0].name``). A dictionary key is checked before
    anything under it, and is named by where it sits rather than by its own text,
    so the refusal never carries the character it refuses. Walked with a stack, so
    the depth of the arguments is not the depth of this call.

    bug-957: the stack holds one entry per open container, with the step that led
    to it and an iterator over its children, and a path is spelled out only for
    the value refused. Building every child's path up front copied a long key once
    for each child under it.
    """
    # Each entry: (the step that led to the container, or None for the root,
    # whether it is a dictionary, its children not yet read).
    stack: list[tuple] = []
    step = None
    value: object = arguments
    while True:
        if isinstance(value, str):
            if _SURROGATE.search(value):
                return lone_surrogate_issue(**{_argument_path(stack, step): value})
        elif isinstance(value, dict):
            for key in value:
                if isinstance(key, str) and _SURROGATE.search(key):
                    path = _argument_path(stack, step)
                    return lone_surrogate_issue(**{f"a key in {path or 'the arguments'}": key})
            stack.append((step, True, iter(value.items())))
        elif isinstance(value, (list, tuple)):
            stack.append((step, False, enumerate(value)))
        while stack:
            _, in_dict, children = stack[-1]
            child = next(children, None)
            if child is not None:
                key, value = child
                step = (in_dict, key)
                break
            stack.pop()
        else:
            return None


def _try_parse_json(s: str) -> dict:
    """Try to parse a string as JSON, return empty dict on failure."""
    try:
        return json.loads(s)
    # bug-931: json_valid() accepts nesting json.loads on Python 3.11 cannot read (RecursionError).
    except (json.JSONDecodeError, TypeError, RecursionError):
        return {}


def _finite_json_value(value):
    """``value`` with every NaN / +-Infinity float replaced by None (JSON null)."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_json_value(v) for v in value]
    return value


def json_dumps_finite(value) -> str:
    """``json.dumps`` for a JSON column: non-finite floats are written as null.

    The default ``allow_nan=True`` writes them as bare ``NaN`` / ``Infinity``
    tokens, which RFC 8259 does not admit and SQLite's json_valid() rejects. A row
    stored that way is then flagged by ``invalid_json``, whose repair can no
    longer keep the object, and strict JSON readers of an export cannot parse it.
    null is the value JSON has for a number it cannot represent. Finite input
    serialises byte-for-byte as before.
    """
    try:
        return json.dumps(value, allow_nan=False)
    except ValueError:
        return json.dumps(_finite_json_value(value), allow_nan=False)


# Canonical source contract (2.5.2).
# The wire shape is {"type": <"User"|"Agent"|"System">, "id": str, "name": str}.
# ~75 % of production memories carried legacy variants that survived a write path
# with zero validation; the enum here is intentionally the same three values as
# ClotoCore's serde tag ("Assistant" is written to "Agent"), so the marketplace
# and Rust callers agree on the discriminator.
#
# 2.5.2b1: this tuple is the SINGLE SOURCE for all three
# surfaces that state the contract — the published JSON Schema (server.py store
# tool), the write seam (``normalize_source`` below), and the health check that
# audits legacy rows (``checks.check_invalid_source_type``, via
# ``canonical_source_types_sql``). Until b1 the check carried its own SQL
# literal, so the enum lived in two places and could drift silently; the schema
# had no enum at all, which is why callers could only learn the contract by
# reading checks.py. Add a type here and every surface follows.
CANONICAL_SOURCE_TYPES = ("User", "Agent", "System")

# Case-insensitive type-word aliases. Anything not listed here is left untouched
# (health-check surfaces the invalid row for human review — the contract is
# "normalize what we understand, never fabricate a type we don't").
_TYPE_ALIASES = {
    "user": "User",
    "agent": "Agent",
    "system": "System",
    "assistant": "Agent",
    "ai": "Agent",
    "session": "System",
}

# Bare-string aliases (the whole source is a JSON string, not a dict). We are
# strict here because a bare "claude-code" or agent-id string is legitimately
# ambiguous — those rows are left for the (1a) human-reviewed migration.
_BARE_STRING_ALIASES = {
    "user": "User",
    "assistant": "Agent",
    "ai": "Agent",
}


def canonical_source_types_sql() -> str:
    """Render the canonical enum as a SQL tuple literal, e.g. ``('User', 'Agent', 'System')``.

    Used by the source-type health check, which cannot bind the enum as
    parameters without rewriting its ``NOT IN`` predicates per call site. The
    values are compile-time constants of this module, never caller input; the
    alphabetic guard keeps it that way — a future non-identifier value fails
    loudly here instead of producing a quoted string that SQLite would happily
    accept as data.
    """
    for type_name in CANONICAL_SOURCE_TYPES:
        if not type_name.isalpha():
            raise ValueError(
                f"canonical source type {type_name!r} is not alphabetic; "
                "inline SQL rendering would need quoting/escaping rules"
            )
    return "(" + ", ".join(f"'{t}'" for t in CANONICAL_SOURCE_TYPES) + ")"


def source_type_alias_summary() -> str:
    """Describe the legacy spellings folded into each canonical type.

    Derived from ``_TYPE_ALIASES`` so the published tool description cannot
    drift from the mapping the write seam actually applies (the C26 doc-drift
    class: prose that states a rule the code no longer implements). Case
    variants of the canonical names themselves are omitted — they are implied
    by "matched case-insensitively".
    """
    folded: dict[str, list[str]] = {}
    for alias, canon in _TYPE_ALIASES.items():
        if alias == canon.lower():
            continue
        folded.setdefault(canon, []).append(alias)
    parts = [
        " / ".join(f"'{a}'" for a in sorted(aliases)) + f" are normalized to '{canon}'"
        if len(aliases) > 1
        else f"'{aliases[0]}' is normalized to '{canon}'"
        for canon, aliases in sorted(folded.items())
    ]
    return "; ".join(parts) + " (type words are matched case-insensitively)"


def normalize_source(source):
    """Fold a legacy ``source`` value into the canonical contract.

    Returns ``(normalized, mapped)``:
    - ``mapped=True`` — the input matched a known legacy shape and was
      rewritten to ``{"type": <User|Agent|System>, "id": str, "name": str}``
      (id / name are preserved when present; the discriminator is authoritative).
    - ``mapped=False`` — the input is either already canonical OR uses a shape
      we deliberately do not touch (unknown dict, unknown vocabulary, unknown
      bare string, {}, None, etc.). The caller MUST persist the original
      value verbatim — silent fabrication of a discriminator would falsify
      attribution and defeat the anonymous_source detector downstream.

    Recognised legacy shapes (write path + check_invalid_source_type fixer
    share this mapping, so behaviour is symmetric):

    1. Canonical dict — untouched.
    2. Case-insensitive type vocabulary in ``$.type`` — rewritten to the
       canonical spelling; sibling ``id`` / ``name`` are preserved when present.
       ``assistant`` / ``ai`` fold to ``Agent`` (the enum stays 3-valued),
       ``session`` folds to ``System``. Unknown vocabulary (e.g. ``migration``)
       is left untouched.
    3. Rust serde externally-tagged dict from ClotoCore (single key ∈ enum):
       ``{"User": "u1"}`` → ``{"type":"User","id":"u1","name":"u1"}``,
       ``{"System": "ep"}`` → ``{"type":"System","id":"ep","name":""}``,
       ``{"Agent": {"id":"a","name":"A"}}`` → ``{"type":"Agent","id":"a","name":"A"}``.
    4. Bare string — ``"user"`` / ``"assistant"`` / ``"ai"`` (case-insensitive)
       fold to the corresponding canonical dict with empty id / name. Other
       bare strings (``"claude-code"``, arbitrary agent ids) stay untouched
       for the human-reviewed migration path.
    """
    # (5) Unknown / null / non-dict-non-str — leave the caller's value alone.
    if source is None:
        return source, False

    # (4) Bare string source.
    if isinstance(source, str):
        canon = _BARE_STRING_ALIASES.get(source.strip().lower())
        if canon is None:
            return source, False
        return {"type": canon, "id": "", "name": ""}, True

    if not isinstance(source, dict):
        return source, False

    # (1) Already canonical — the fast path used by every 2.5.x producer.
    raw_type = source.get("type")
    if isinstance(raw_type, str) and raw_type in CANONICAL_SOURCE_TYPES:
        return source, False

    # (2) Case-insensitive type-word variant — preserve id / name, rewrite type.
    if isinstance(raw_type, str):
        canon = _TYPE_ALIASES.get(raw_type.strip().lower())
        if canon is None:
            # Unknown vocabulary ("migration", "bot", ...) — leave for human review.
            return source, False
        new_source = dict(source)
        new_source["type"] = canon
        return new_source, True

    # (3) Rust serde externally-tagged dict: exactly one key ∈ enum.
    # $.type absent (or non-string) AND len == 1 AND key ∈ enum is the discriminator.
    if raw_type is None and len(source) == 1:
        (key, value), = source.items()
        if key in CANONICAL_SOURCE_TYPES:
            if isinstance(value, dict):
                # Inner dict may carry id / name and free-form extras.
                new_source = dict(value)
                new_source["type"] = key
                new_source.setdefault("id", "")
                new_source.setdefault("name", "")
                return new_source, True
            if isinstance(value, str):
                # String inner value: User/Agent → id + name mirror (preserves
                # display when name was implicit); System → id only (System's
                # inner has always been a bare label like "profile"/"episode").
                if key == "System":
                    return {"type": key, "id": value, "name": ""}, True
                return {"type": key, "id": value, "name": value}, True
            # Other inner types (list / None / int) — untouched.
            return source, False

    # (5) Everything else: empty {}, dicts with $.type absent that are not the
    # serde shape, dicts with multiple keys but no $.type — leave alone.
    return source, False
