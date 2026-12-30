"""Environment variable configuration for CPersona."""

import logging
import os
import sys
import unicodedata

logger = logging.getLogger(__name__)


# bug-133: malformed numeric settings fall back independently instead of
# preventing the server from importing.
def _parse_int(env_key: str, default: int) -> int:
    raw = os.environ.get(env_key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (ValueError, TypeError):
        logger.warning("bug-133: invalid int for %s=%r; using default %r", env_key, raw, default)
        return default


# bug-133's contract for a setting whose values are words rather than numbers:
# an unreadable value falls back to the documented default and says so, instead
# of silently taking whichever branch an unknown string happens to miss. The
# fallback is the mode that changes nothing about what is served -- never `off`,
# which would answer a typo by removing the reporting the typo was reaching for.
def _parse_choice(env_key: str, default: str, allowed: tuple[str, ...]) -> str:
    raw = os.environ.get(env_key)
    if raw is None or raw == "":
        return default
    val = raw.strip().lower()
    if val in allowed:
        return val
    logger.warning(
        "invalid value for %s=%r; expected one of %s, using default %r",
        env_key,
        raw,
        "/".join(allowed),
        default,
    )
    return default


def _env_word(env_key: str) -> str:
    """The setting as one lower-case word, '' when it is unset or empty."""
    return (os.environ.get(env_key) or "").strip().lower()


# The same contract for an on/off setting. Read as `value.lower() == "true"`,
# every other spelling was off: `1`, `yes` and `on` turned a default-on feature
# off -- the opposite of what was asked -- and nothing said so. The usual
# spellings of both answers are accepted; anything else keeps the documented
# default and says so, and empty is unset, as for every setting here but the
# transport (see validate_transport).
_TRUE_WORDS = ("true", "1", "yes", "on")
_FALSE_WORDS = ("false", "0", "no", "off")


def _parse_bool(env_key: str, default: bool | None, unreadable: bool | None = None) -> bool | None:
    """The setting as on or off. ``unreadable`` is what a value that is neither
    answer means, when that is not the default: a switch whose "on" opens an
    outbound connection reads an unreadable value as off, because the operator
    who wrote one was trying to say something other than the default.

    A ``default`` of None is a setting that leaves the answer to something else when
    nobody set it; a value that is neither answer leaves it there too."""
    raw = os.environ.get(env_key)
    if raw is None or raw == "":
        return default
    val = raw.strip().lower()
    if val in _TRUE_WORDS:
        return True
    if val in _FALSE_WORDS:
        return False
    fallback = default if unreadable is None else unreadable
    logger.warning(
        "invalid value for %s=%r; expected true/false (or 1/0, yes/no, on/off), using %r",
        env_key,
        raw,
        "nothing (unset)" if fallback is None else "true" if fallback else "false",
    )
    return fallback


# An optional override (unset means "no override") has no number to fall back to:
# substituting one turns a typo into an active override for every call. So a value
# that does not parse is ignored, as if unset, and the warning says so.
def _parse_optional_int(env_key: str) -> int | None:
    raw = os.environ.get(env_key)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (ValueError, TypeError):
        logger.warning("bug-133: invalid int for %s=%r; the override is ignored (unset)", env_key, raw)
        return None


def _parse_float(env_key: str, default: float) -> float:
    raw = os.environ.get(env_key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except (ValueError, TypeError):
        logger.warning("bug-133: invalid float for %s=%r; using default %r", env_key, raw, default)
        return default


def _parse_finite_float(
    env_key: str,
    default: float,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    """Parse a finite float env var (rejecting NaN/Inf and out-of-range values)."""
    import math as _math

    val = _parse_float(env_key, default)
    if not _math.isfinite(val):
        logger.warning("invalid non-finite float for %s=%r; using default %r", env_key, val, default)
        return default
    if min_value is not None and val < min_value:
        logger.warning("out-of-range float for %s=%r (< %r); clamping to %r", env_key, val, min_value, min_value)
        return min_value
    if max_value is not None and val > max_value:
        logger.warning("out-of-range float for %s=%r (> %r); clamping to %r", env_key, val, max_value, max_value)
        return max_value
    return val


# C10: public wrappers so entrypoint env reads that live outside config.py
# (server.py's HTTP port and embedding timeout) can route through the same
# bug-133 warn-and-fall-back-to-default path instead of a bare int()/float()
# that would raise an opaque ValueError and abort startup before listening.
def parse_int(env_key: str, default: int) -> int:
    return _parse_int(env_key, default)


def parse_float(env_key: str, default: float) -> float:
    return _parse_float(env_key, default)


# An empty value is an unset value, the rule the bug-133 parsers above apply.
# Taken literally, '' is SQLite's private temporary database -- a different one
# for every connection -- so the server migrated one and read from empty others.
DB_PATH = os.environ.get("CPERSONA_DB_PATH") or "data/cpersona.db"
# Per-subject alias ledger (docs/OAUTH_DESIGN.md §12). Defaults beside the
# database rather than beside the ACL file on purpose: the server writes this
# file (first connection issues an alias), while the grant table's directory is
# operator-owned and on a hardened deployment not writable by the service user.
ALIAS_LEDGER_FILE = os.environ.get("CPERSONA_ALIAS_LEDGER_FILE", "")


def alias_ledger_path() -> str:
    return ALIAS_LEDGER_FILE or os.path.join(
        os.path.dirname(DB_PATH) or ".", "alias_ledger.json"
    )
# bug-054: optional confinement root for export_memories' caller-supplied
# output_path. When set, an export's resolved realpath MUST stay within this
# directory. When unset (default), export still rejects '..' traversal but allows
# an absolute/relative path — the readOnlyHint=False/destructiveHint=True tool
# annotation makes the host confirm the write. Set this for a hardened deployment.
EXPORT_DIR = os.environ.get("CPERSONA_EXPORT_DIR", "")


def _holds(root: str, path: str) -> bool:
    """True when the directory ``root`` is ``path`` or one of its parents.

    Compared as the files they are where both exist, and as resolved names
    otherwise: a link, or a filesystem that ignores case, spells one directory
    two ways, and the names alone would call them different.
    """
    root = os.path.realpath(root)
    current = os.path.realpath(path)
    while True:
        if current == root:
            return True
        try:
            if os.path.samefile(current, root):
                return True
        except OSError:
            pass
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def validate_export_dir() -> None:
    """Refuse an export directory that is, or holds, the database's directory
    (startup check, for a server whose clients have different grants).

    The export directory is one namespace every client may write into, and a
    file that does not exist yet belongs to no agent, so a client allowed to
    write one agent may create any name in it. The server keeps files of its
    own beside the database and takes one it finds there as its own: the
    dashboard's signing key is made on first use, and an owner-only file already
    under that name is the key. With the two directories apart no export can
    create one. The names are not listed and refused one by one, because the
    list would be wrong the day a file is added.
    """
    if not EXPORT_DIR:
        return
    # "~" both ways: the database is opened under the name as written, and the
    # dashboard expands it to place its key.
    for db_path in dict.fromkeys((DB_PATH, os.path.expanduser(DB_PATH))):
        store_dir = os.path.dirname(os.path.abspath(db_path))
        if _holds(EXPORT_DIR, store_dir):
            raise ValueError(
                f"CPERSONA_EXPORT_DIR ({EXPORT_DIR!r}) is, or holds, the directory of the "
                f"database ({store_dir!r}). With CPERSONA_ACL_FILE set, a client allowed to "
                "write one agent could then create files the server keeps beside the database "
                "and takes as its own. Set CPERSONA_EXPORT_DIR to a directory of its own; one "
                "inside the database's directory is accepted."
            )
MAX_IMPORT_BYTES = _parse_int("CPERSONA_MAX_IMPORT_BYTES", 104857600)
# The local service (docs/LOCAL_SERVICE_DESIGN.md) stops after this many minutes
# with no request and no connected client; the next client starts it again. 0
# keeps it running until it is stopped.
SERVICE_IDLE_MINUTES = max(0, _parse_int("CPERSONA_SERVICE_IDLE_MINUTES", 30))
# bug-085: MAX_MEMORIES is the vector retriever's SCAN WINDOW — how many of the
# newest rows it fetches and cosine-ranks per recall — not a response size (that
# is the per-call `limit`, clamped in the handlers). Rows older than the window
# are invisible to the near list; VECTOR_REACH below and the far seats are what
# rank them by meaning. Widening the window instead is not free: it also removes
# the recency prior the window provides (the measurement under VECTOR_REACH).
# Benchmarks on larger corpora raise it via the env var instead of patching code.
#
# A window below one row is not a window, so it falls back to the default and
# says so, the bug-133 rule for a value that cannot mean what it was set for.
# Taken as written, 0 ranked nothing, and a negative value -- SQLite's "no
# limit", which reads like "scan everything" -- became a scan position the coarse
# supplier refuses, so every time-cued recall raised; it also put the reach's
# default of 0 above the window and switched the far list on. Not clamped to 1:
# a one-row window would honour the setting by making vector recall useless.
MAX_MEMORIES = _parse_int("CPERSONA_MAX_MEMORIES", 10000)
if MAX_MEMORIES < 1:
    logger.warning(
        "invalid value for CPERSONA_MAX_MEMORIES=%r; the scan window must be at least 1 "
        "row, using default 10000",
        MAX_MEMORIES,
    )
    MAX_MEMORIES = 10000
# The vector retriever's REACH: how many of the newest rows its arm may look at
# IN TOTAL. `0` (the default) means "the same as the window", and the far list
# below does not exist -- with the default set, none of that code runs.
#
# It is a second knob rather than a larger value for the first because
# MAX_MEMORIES does two jobs at once. It bounds what a recall reads, which is
# what it was named for; and by keeping only the NEWEST rows it also hands every
# recent memory a candidate field of N instead of the whole corpus, which is a
# recency prior that nothing named and nothing could turn off separately.
# Widening the window removes the prior in the act of extending the reach.
# Measured on 237,654 stored documents, a window of 200,000 instead of 10,000
# gained +4.93 NDCG@10 where the answer lay below the window and lost 20.19
# where it lay inside it, with nothing truncated
# (benchmarks/measurements/results-scan-window-default-ab.md). The loss is rank
# displacement: the arm hands the fusion its top `limit` rows, so a recent
# answer that ranked third among 10,000 candidates and thirtieth among 200,000
# is not lower on that list, it is OFF it, and its vote is gone.
#
# So the two are set separately. Above MAX_MEMORIES, the rows at scan positions
# [MAX_MEMORIES, REACH) are ranked as a SECOND list -- same threshold, same
# stable top-`limit` cut -- and handed to the fusion as one more ranked list.
# The near list is untouched, so every row that places today keeps the vote it
# has today, and rows past the window can only be added. Design and the
# measurement that decides the values: docs/SCAN_WINDOW_REACH_DESIGN.md.
#
# What it must not be coupled to: the response `limit` (bug-085's rule holds for
# both windows -- how far back the arm looks is not how many rows the caller
# asked for), and the near window itself. Raising this one INSTEAD of raising
# MAX_MEMORIES is the whole point; a change that moved them together would
# reproduce the loss above.
#
# A value at or below MAX_MEMORIES is off rather than an error: the region
# [MAX_MEMORIES, REACH) is empty by construction and the guard skips the scan
# entirely instead of running one that returns nothing. Negative values clamp to
# 0 for the same reason.
VECTOR_REACH = max(0, _parse_int("CPERSONA_VECTOR_REACH", 0))
# How many rows of the far list reach the fusion. `0` (the default) means "the
# same as the response `limit`", which is the far list exactly as it is built
# today -- same rows, same order, bit for bit -- so this setting is off unless
# it is set. A positive value cuts the far list to `min(limit, N)` rows.
#
# It bounds a CANDIDATE COUNT and nothing else: it changes how many far rows the
# fusion receives, not how any row is scored. A far row that survives the cut is
# returned with its cosine and votes exactly as it does now.
#
# Why the length is the thing worth bounding. Measured on 237,654 stored
# documents, a reach of 200,000 cost the near stratum 6.67 NDCG@10, and 75% of
# the rows that displaced a recent answer carried a far-list vote and no other;
# the exploratory sweep then found the near cost nearly the same at a reach of
# 50,000 (-5.97) as at 300,000 (-8.49), so it is the far list's ten
# full-strength votes, not the depth they were drawn from, that displaces
# (benchmarks/measurements/results-scan-window-reach-ab.md). Shortening the list
# attacks that directly, and does it as a count rather than as a weight -- a
# per-list weight would be a scoring change, which this line does not make.
#
# What it must not be coupled to: the NEAR list's cut, which stays `limit` and is
# not this knob's business (the near list is the one thing the reach design
# promises is untouched); and the reach itself, which decides which rows the far
# region holds, not how many of them are handed on. With the reach off there is
# no far list and this setting is irrelevant.
VECTOR_FAR_LIMIT = max(0, _parse_int("CPERSONA_VECTOR_FAR_LIMIT", 0))
# The library layer's own ceiling on a caller-supplied `limit`. It used to BE
# MAX_MEMORIES, which coupled two bounds that answer different questions: how far
# back the vector retriever looks, and how many rows one call may materialise.
# Raising the scan window for a larger corpus therefore raised a response bound
# by the same factor, silently — the mirror of the rule stated on
# MAX_CONTENT_LENGTH below, where a write bound was kept from enlarging the read
# budgets. Pinned at what the coupling happened to produce (the shipped
# MAX_MEMORIES default), so the window can move on its own.
#
# This is the LIBRARY bound, not the agent-facing one: the recall tools' JSON
# Schema declares `maximum: 100`, and that is what bounds a context window. This
# one bounds resource use for callers that legitimately ask for full depth —
# benchmark full-ranking, bulk export, a future rerank — and in rrf mode the
# fusion-list depth tracks `limit`, so a ceiling that bites cuts both the list a
# caller gets back and the depth it was fused from. It bit once already, at 100:
# a full-ranking bench (bge-m3 LongMemEval) fell from 81.17 to 48.98 because
# its returned list was cut to 100 rows, which is why a bench that reaches it is
# told so rather than left to read the damage off its own scores.
RECALL_LIBRARY_MAX_LIMIT = max(1, _parse_int("CPERSONA_RECALL_LIBRARY_MAX_LIMIT", 10000))
# 2.6: Recall Depth, separated from the response count. `limit` on the recall
# tools is the number of rows that come back; the depth is the per-arm top-K the
# fusion sees (vector near list, far list, episode FTS, memory keyword), and it
# is `max(limit, RECALL_DEPTH_FLOOR)`, clamped to the library ceiling above.
# Default 0 keeps the depth equal to the count -- the coupling the 2.5 line
# shipped with, bit for bit -- so a caller who sets nothing gets the ranking
# they got yesterday. The default is the measured one: the pre-registered sweep
# at a count of ten found no gain from any floor, so it stays 0
# (benchmarks/measurements/results-recall-depth-floor-sweep.md). See
# docs/RELIABLE_RECALL_2_6.md section 4.
RECALL_DEPTH_FLOOR = max(0, _parse_int("CPERSONA_RECALL_DEPTH_FLOOR", 0))

# 2.6: the propagation seat (cpersona/propagation.py). One held place after the
# window for the row that best combines its place in a deeper ranking with its
# closeness to the window's first row -- measured on two-record questions, where
# the second record is often admitted just below the cut. Off by default: off,
# no deeper ranking runs and the recall is the one it was before, bit for bit.
# On, a recall also ranks at propagation.DEPTH and may return one more row.
RECALL_PROPAGATION_SEAT = _parse_bool("CPERSONA_RECALL_PROPAGATION_SEAT", False)

# 2.6.2: far seats (docs/BINARY_COARSE_SEARCH_DESIGN.md §5, cpersona/far_seats.py).
# Two places held after the block reservation (and after the keyword seat when the
# call asks for one) for records past the scan window
# that the coarse search finds by meaning. Off by default: off, the far scan does
# not run and the recall is the one it was before, bit for bit. On, a recall may
# return up to two more rows, and they displace none of the rows it returned.
FAR_SEATS_ENABLED = _parse_bool("CPERSONA_FAR_SEATS_ENABLED", False)

# 2.6.2: the cue arm's remainder (docs/BINARY_COARSE_SEARCH_DESIGN.md §6). The vector
# half of a time cue ranks at most CPERSONA_MAX_MEMORIES of the period's records, the
# most recently stored; the rest of the period can be searched through the coarse
# supplier and merged on cosine. Separate from the far seats so that either can ship
# alone. A period holding no more than the cap gives the same answer in every mode:
# its remainder is empty.
#
# 2.6.4: three modes (design §7). Unset, empty or "auto" is the default: the remainder
# is searched only through a coarse index that can answer, and with none it is not
# searched -- the recall is the one "false" gives, and the response says the period
# was not searched whole. "true" keeps the 2.6.2 meaning: through the index, or
# without one through the live store, which returns the same records at a cost that
# grows with the store. Anything else is off, as every value but "true" was before.
# Off is kept for an unknown value -- `1` or `yes` read as on would start reading the
# live store for an operator who set them before 2.6.4 -- but no longer silently.
def _cue_coarse_mode(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    if value in ("", "auto"):
        return "auto"
    if value not in ("true", "false"):
        logger.warning(
            "invalid value for CPERSONA_CUE_COARSE_ENABLED=%r; expected auto, true or false, "
            "the remainder search is off",
            raw,
        )
    return "on" if value == "true" else "off"


CUE_COARSE_MODE = _cue_coarse_mode(os.environ.get("CPERSONA_CUE_COARSE_ENABLED"))

# 2.6: the Reconstruction Window and the bounds of the reconstruct tool
# (docs/RELIABLE_RECALL_2_6.md section 7). `count` is the CEILING on how many
# recall items come back -- not a fill target and not a search depth:
#
#     base      = forced_count ?? requested_count ?? default_count
#     effective = min(base, max_count)
#     0 <= returned <= effective
#
# RECONSTRUCT_FORCED_COUNT pins the base for every call and is None unless an
# operator sets it. A configuration whose default or forced value exceeds the
# maximum is a STARTUP ERROR, not a silent clamp -- see validate_reconstruct_counts().
#
# The default is 10 from 2.6.0: the configuration a caller gets by omitting
# `count` is the one measured with a reader on a pack of a real agent's memory,
# which asked for 10. Left unset it follows the maximum down, so an operator who
# lowers only the maximum is not refused at startup for a default nobody set; a
# default set explicitly is taken as written and that refusal stands.
# A default that does not parse is treated as unset, so it follows the maximum down
# too -- falling back to a bare 10 refused startup over a value nobody wrote.
RECONSTRUCT_MAX_COUNT = max(1, _parse_int("CPERSONA_RECONSTRUCT_MAX_COUNT", 10))
RECONSTRUCT_DEFAULT_COUNT = max(
    1, _parse_int("CPERSONA_RECONSTRUCT_DEFAULT_COUNT", min(10, RECONSTRUCT_MAX_COUNT))
)
_forced_count = _parse_optional_int("CPERSONA_RECONSTRUCT_FORCED_COUNT")
RECONSTRUCT_FORCED_COUNT = max(1, _forced_count) if _forced_count is not None else None
# Breadth. Invariant 7 of section 7: none of these may be derived from `count`.
# They are the bounds the caller declares (or the server defaults), and the test
# that holds the line is "change count alone and the candidate id set does not
# move" -- tests/test_reconstruct.py::test_count_alone_does_not_move_the_pool.
RECONSTRUCT_TOP_K = max(1, _parse_int("CPERSONA_RECONSTRUCT_TOP_K", 20))
RECONSTRUCT_MAX_HOPS = max(0, _parse_int("CPERSONA_RECONSTRUCT_MAX_HOPS", 2))
RECONSTRUCT_MAX_EVIDENCE = max(1, _parse_int("CPERSONA_RECONSTRUCT_MAX_EVIDENCE", 40))
# Stage 2 bundling: how close two rows from the SAME source must sit in time to
# count as one conversational moment. A constant in seconds because the key is
# "adjacent timestamps, same source" -- source alone is not a bundling key (in a
# single-agent store it is constant, and would fold the whole pool into one item).
RECONSTRUCT_ADJACENCY_SECONDS = max(0, _parse_int("CPERSONA_RECONSTRUCT_ADJACENCY_SECONDS", 60))
# The payload budget (section 7, "Breadth before depth"): characters of quoted text
# -- item `content` and `excerpts` -- a response may carry. `count` bounds breadth,
# this bounds depth, and breadth takes precedence when the two compete.
#
#     budget_base      = forced_budget ?? requested_budget ?? default_budget
#     effective_budget = min(budget_base, max_budget)
#
# Section 9's sweep chooses the default and the maximum; until it runs these are
# provisional. The default matches the design's worked example and the maximum
# is five times it. A default or forced budget above the maximum, or one below a
# single preview-tier excerpt, is a startup error (validate_reconstruct_counts).
# 2.6: an item's head quote is the parts of its record that matched, filled in ranking order
# up to this many characters (the same filling as the recall excerpt, cpersona/excerpts.py).
# Measured on LongMemEval with an answer reader: 116 -> 154 of 500 at count 1, 223 -> 321 at
# count 5, against the single governing passage cut at the preview tier. 0 keeps that single
# passage, which is what every quote was before.
RECONSTRUCT_QUOTE_CHARS = max(0, _parse_int("CPERSONA_RECONSTRUCT_QUOTE_CHARS", 800))
# 2.6.4: the head quote's size follows the item's place. The first
# RECONSTRUCT_FULL_QUOTES items are filled to RECONSTRUCT_QUOTE_CHARS and every later
# one to RECONSTRUCT_TAIL_QUOTE_CHARS. On the private real-use pack's development
# questions the evidence a reader can see sat in the first four items for 102 of 127
# quotes, and quoting the rest at half the size kept the evidence shown while the
# quoted text fell by about 30%. Setting the tail equal to RECONSTRUCT_QUOTE_CHARS
# quotes every item alike, as before.
# Left unset the tail follows the quote size down, as the default count follows the
# maximum: a tail above the head is refused at startup, and a configuration that
# lowered only the quote size started before the tail setting existed.
RECONSTRUCT_FULL_QUOTES = max(0, _parse_int("CPERSONA_RECONSTRUCT_FULL_QUOTES", 5))
RECONSTRUCT_TAIL_QUOTE_CHARS = max(
    0, _parse_int("CPERSONA_RECONSTRUCT_TAIL_QUOTE_CHARS", min(400, RECONSTRUCT_QUOTE_CHARS))
)
# 2.6.5a1 (docs/EVIDENCE_ALLOCATION_DESIGN.md sections 3-4): the payload sequence the
# budget cuts. "items" is section 7's: every head in item order, then each item's excerpts
# in turn. "evidence" places every passage of the items' head records in one order across
# records and cuts that, so an item's head quote is the passages of its record the cut took
# and an item none of whose passages fit is not returned. "whole" (section 4) is
# the same order behind a floor drawn by length: every head record no longer than a quote
# first, whole, in item order, then the passages of the longer records in the evidence
# order. Experimental: off until measured against its registered rule. Read only while
# head quotes are filled (CPERSONA_RECONSTRUCT_QUOTE_CHARS above 0).
RECONSTRUCT_SEQUENCES = ("items", "evidence", "whole")
RECONSTRUCT_SEQUENCE = _parse_choice("CPERSONA_RECONSTRUCT_SEQUENCE", "items", RECONSTRUCT_SEQUENCES)
# RECONSTRUCT_DEFAULT_BUDGET and RECONSTRUCT_MAX_BUDGET are read below
# RECALL_PREVIEW_CHARS, whose excerpt their unset defaults must hold.
RECONSTRUCT_FORCED_BUDGET = _parse_optional_int("CPERSONA_RECONSTRUCT_FORCED_BUDGET")


def validate_reconstruct_counts() -> None:
    """Refuse a count configuration that can only lie about what it will do.

    Section 7: "A configuration in which the default or the forced value exceeds
    the maximum is a startup error, not a silent clamp." Called at server start;
    raising here is the point -- a server that clamps quietly reports an
    effective_count the operator never chose.
    """
    if RECONSTRUCT_DEFAULT_COUNT > RECONSTRUCT_MAX_COUNT:
        raise ValueError(
            f"CPERSONA_RECONSTRUCT_DEFAULT_COUNT={RECONSTRUCT_DEFAULT_COUNT} exceeds "
            f"CPERSONA_RECONSTRUCT_MAX_COUNT={RECONSTRUCT_MAX_COUNT}"
        )
    if RECONSTRUCT_FORCED_COUNT is not None and RECONSTRUCT_FORCED_COUNT > RECONSTRUCT_MAX_COUNT:
        raise ValueError(
            f"CPERSONA_RECONSTRUCT_FORCED_COUNT={RECONSTRUCT_FORCED_COUNT} exceeds "
            f"CPERSONA_RECONSTRUCT_MAX_COUNT={RECONSTRUCT_MAX_COUNT}"
        )
    # The budget has the same rule, plus a floor: below one preview-tier excerpt
    # the first item could not fit, and section 7 guarantees that it does.
    # The maximum is checked first: an unset default follows it down, so when
    # both are below the floor the maximum is the value the operator wrote.
    floor = RECALL_PREVIEW_CHARS if RECALL_PREVIEW_CHARS > 0 else 1
    for name, value in (
        ("CPERSONA_RECONSTRUCT_MAX_BUDGET", RECONSTRUCT_MAX_BUDGET),
        ("CPERSONA_RECONSTRUCT_DEFAULT_BUDGET", RECONSTRUCT_DEFAULT_BUDGET),
        ("CPERSONA_RECONSTRUCT_FORCED_BUDGET", RECONSTRUCT_FORCED_BUDGET),
    ):
        if value is not None and value < floor:
            raise ValueError(
                f"{name}={value} is below one preview-tier excerpt "
                f"(CPERSONA_RECALL_PREVIEW_CHARS={RECALL_PREVIEW_CHARS})"
            )
    if RECONSTRUCT_DEFAULT_BUDGET > RECONSTRUCT_MAX_BUDGET:
        raise ValueError(
            f"CPERSONA_RECONSTRUCT_DEFAULT_BUDGET={RECONSTRUCT_DEFAULT_BUDGET} exceeds "
            f"CPERSONA_RECONSTRUCT_MAX_BUDGET={RECONSTRUCT_MAX_BUDGET}"
        )
    if RECONSTRUCT_FORCED_BUDGET is not None and RECONSTRUCT_FORCED_BUDGET > RECONSTRUCT_MAX_BUDGET:
        raise ValueError(
            f"CPERSONA_RECONSTRUCT_FORCED_BUDGET={RECONSTRUCT_FORCED_BUDGET} exceeds "
            f"CPERSONA_RECONSTRUCT_MAX_BUDGET={RECONSTRUCT_MAX_BUDGET}"
        )
    # A tail longer than the head would quote the later, less relevant items more
    # fully than the first ones; and a tail of nothing would return items with no text.
    if RECONSTRUCT_QUOTE_CHARS > 0 and not 0 < RECONSTRUCT_TAIL_QUOTE_CHARS <= RECONSTRUCT_QUOTE_CHARS:
        raise ValueError(
            f"CPERSONA_RECONSTRUCT_TAIL_QUOTE_CHARS={RECONSTRUCT_TAIL_QUOTE_CHARS} must be above 0 "
            f"and at most CPERSONA_RECONSTRUCT_QUOTE_CHARS={RECONSTRUCT_QUOTE_CHARS}"
        )
# How many embedding rows the fallback vector scan turns into a matrix at a
# time. The scan reads `MAX_MEMORIES` rows of `(id, embedding)`; it used to
# fetch all of them in one call and then join the blobs, which holds TWO copies
# of the window at once -- the list of blobs and the joined bytes. Measured at
# 20,000 rows x 768 dimensions, that is 2.07x the window, which extrapolates to
# about 6.1 GB at 1,000,000 rows: the path that exists to answer when the index
# cannot became an out-of-memory kill rather than a slow answer. Reading the
# cursor in chunks makes the peak O(chunk) -- 0.08x of the same window,
# measured 4.8 MB and flat in the window size.
#
# The bound is 2 * this - 1 rows in flight, not this many: 1,023 rows at the
# default, 3.1 MB of embedding at 768 dimensions. The scan never scores a small
# matrix, so a window's short tail (`window % chunk` rows) is carried into the
# chunk before it rather than multiplied on its own. That is not tidiness --
# the scores are a matmul, the BLAS selects its kernel by ROW COUNT, and below
# some platform-dependent threshold the last bits move. Measured with Apple
# Accelerate on aarch64 (numpy 2.4.6), the threshold is 64 rows at 64
# dimensions and 16 rows at 768; those are observations of one platform, not
# constants, so the scan is built to keep every matmul comfortably above any
# such threshold rather than to know where it is.
#
# 512 x 768 x 4 bytes = 1.5 MB of embedding per chunk, which fits in L2/L3.
# This bounds memory: it is NOT a latency knob (the read dominates the scan,
# and the chunked form measured no slower), so lowering it does not make a
# recall faster and raising it only raises the peak. It is not free to lower
# either -- a chunk below the platform's threshold moves scores by about one
# ULP, which at a tight cut changes which row is returned. A small value is a
# test instrument rather than a configuration; `_chunked_cosine_scan` carries
# the measurements.
VECTOR_SCAN_CHUNK_ROWS = max(1, _parse_int("CPERSONA_VECTOR_SCAN_CHUNK_ROWS", 512))
# Rows the contiguous vector index may name as holes — the rows it could not put
# in the file (a non-canonical `created_at`) plus the rows that carried no
# embedding when the build ran. The index reads them by id out of the live table
# on every query, so this bounds that read; past it the builder declines to build
# at all, because an index that cannot name all its holes would answer
# approximately and this file format does not approximate.
#
# 10,000 is 6.7% of a 150,000-row corpus, which is the state a bulk import leaves
# behind while the embedding backlog drains — the case where declining to build
# hurts most, since that corpus is exactly the one that needs the index. The
# worst case is that every named hole has since gained an embedding and is
# therefore read in full: measured at 150,000 rows of 1024-d float32, 1,000 holes
# cost 8.8 ms and 5,000 cost 34.5 ms, so 10,000 interpolates to roughly 65 ms per
# query. That is the price of having an index at all versus not having one, and
# it decays to nothing at the next rebuild, which absorbs the holes.
#
# The holes are bound as a single JSON array (see `_index_tail_rows`), so this
# number is not also a count of SQL variables.
VECTOR_INDEX_MAX_EXCLUDED_IDS = max(0, _parse_int("CPERSONA_VECTOR_INDEX_MAX_EXCLUDED_IDS", 10000))
# NULL-embedding rows one `check_health(fix=true)` run re-embeds. Prefetch and
# repair read the same number, and the `repairable` count is bounded by it — a
# fixer that reaches 5,000 rows must not report 50,000 as repairable.
#
# 5,000 is 3.3% of a 150,000-row corpus per run. At the previous 500, draining a
# 50,000-row backlog took 100 fix runs, and the two caps compound: while the
# backlog exceeds VECTOR_INDEX_MAX_EXCLUDED_IDS the index cannot be built either,
# so the corpus stays on the live scan for as long as the drain takes. The
# embedding calls happen BEFORE the write lock is taken (prefetch), so what this
# number bounds is prefetch wall time and the number of locked UPDATEs — not HTTP
# round-trips made while holding the lock.
REEMBED_ROW_CAP = max(1, _parse_int("CPERSONA_REEMBED_ROW_CAP", 5000))
# Embedded rows `deep_near_duplicate` compares, bounding an O(n^2) dense cosine
# matrix (`unit @ unit.T`) — the memory, not the time, is what decides this one.
# The pairs above the threshold are counted per row and only the samples are
# built, so the peak is the matrix whatever the pair count. Measured on 1024-d
# float32 when an `np.triu` copy of the matrix was also made (an upper bound
# now): n=1,000 is 17 ms / 17 MB peak,
# n=2,000 is 18 ms / 52 MB, n=5,000 is 103 ms / 266 MB, n=10,000 is 392 ms /
# 982 MB. 5,000 covers 3.3% of a 150,000-row corpus for a transient 266 MB;
# 10,000 would ask an 8 GB machine for a gigabyte of scratch space inside a
# maintenance call, so the sample stays a sample.
NEAR_DUPLICATE_ROW_CAP = max(2, _parse_int("CPERSONA_NEAR_DUPLICATE_ROW_CAP", 5000))
# Offending source rows `check_invalid_source_type` classifies per run. It bounds
# the JSON parsing a plain `check_health` does — microseconds per row, so this is
# an order of magnitude cheaper than the two caps above and can afford to be the
# largest. 10,000 is 6.7% of a 150,000-row corpus. Past the cap the sample is
# incomplete and the check declines to downgrade its own severity, so the cap
# costs a verdict, not correctness.
INVALID_SOURCE_CLASSIFY_CAP = max(1, _parse_int("CPERSONA_INVALID_SOURCE_CLASSIFY_CAP", 10000))
# Rows `deep_unnormalized_content` reads per run. Unicode normalisation cannot be
# expressed as a SQL predicate — SQLite has no NFC function — so this check is
# the one that must read the text to answer at all, and the cap is what keeps
# "read the text" from meaning "read the corpus". The work per row is a
# normalize() and a comparison, the same order as the JSON parse above, so it
# takes the same 10,000. Past the cap the answer is a sample and the check says
# so, rather than reporting a floor as a total.
NORMALIZATION_SCAN_CAP = max(1, _parse_int("CPERSONA_NORMALIZATION_SCAN_CAP", 10000))
# 16000, raised from 2000, because the old cap was destroying the part
# of a memory that is worth the most. Long records put the conclusion first and
# the hard-won detail last, so cutting the tail on every write removed exactly
# what nothing else records — and no later line can restore it (the 2.6 tree
# splits what is stored; it cannot recover what was never stored). A measurement
# of the live corpus found 124 of 1625 rows (7.6%) sitting exactly at 2000
# characters: scars, not coincidences.
#
# The number is derived, not picked: 1.5x the longest record that ever existed
# (a 10,432-character episode) and 8x the old cap, while no row in the corpus
# exceeds 8000 — so it refuses no honest write, and still stops a runaway blob
# with 60x of headroom. The read side does NOT follow it up: each full-text read
# path keeps its own fixed character budget pinned at what its worst case used
# to be — get_contents at GET_CONTENTS_MAX_CHARS (40000 = 20 refs x 2000),
# recall(full_content=true) at server.RECALL_FULL_CONTENT_MAX_CHARS (200000 =
# limit 100 x 2000; bug-211 — this path shipped unbudgeted at first, so the
# claim here was briefly true only of get_contents), and the two list tools at
# admin_handlers.LIST_MEMORIES_MAX_CHARS / LIST_EPISODES_MAX_CHARS (1,000,000
# and 800,000; bug-255 — the second wave of the same omission). None of them is
# derived from this constant, so a batch cannot grow just because this number did. The one
# documented exception is a single row that alone exceeds the budget, which is
# still returned whole rather than made unreachable; at this default no such
# row can exist.
#
# The embedding window is unchanged (512 tokens), so text past the window is
# still invisible to the vector retriever. It is NOT invisible to search: the
# FTS triggers index the stored content in full, so the tail becomes reachable
# through the lexical channel the moment it is stored. Closing the vector gap is
# the 2.6 tree's job.
MAX_CONTENT_LENGTH = _parse_int("CPERSONA_MAX_CONTENT_LENGTH", 16000)
# The profile owns its ceiling, because the two rows are bounded for
# different reasons and only one of them is bounded by its cap alone.
#
# A memory is preview-trimmed on the way out (RECALL_PREVIEW_CHARS) and its full
# text stays reachable through `ref` + get_contents, so its cap governs what is
# stored, not what a recall response costs. The profile is injected as the id=-1
# sentinel row, and _apply_preview deliberately skips rows with no `ref` —
# trimming them would make their full content permanently unreachable (bug-117).
# So the profile's cap is the ONLY thing bounding it, and it is paid in EVERY
# recall response.
#
# Sharing one constant meant a future relaxation of the memory cap (the 2.6
# tree) would silently unbound the profile too. The number is unchanged —
# 2000 is right for the profile, and small is the point — only its ownership is.
MAX_PROFILE_LENGTH = _parse_int("CPERSONA_MAX_PROFILE_LENGTH", 2000)


# A write cap below 1 is not a cap. Every consumer slices with it, so 0 keeps
# nothing and a negative value drops the tail of every write, and the
# oversized-row repairs rewrite every row through the same slice -- deleting the
# memories that then collide on the content unique index. 0 does not mean
# "unlimited" for these two, unlike the preview and excerpt caps, so it is refused
# rather than reinterpreted. Not clamped either: a clamp to 1 would honour the
# setting by keeping one character of everything.
def require_positive_cap(env_key: str, value: int) -> int:
    """Return *value*, or raise when it cannot bound a write (below 1)."""
    if value < 1:
        raise ValueError(
            f"{env_key}={value} must be at least 1: it is the length stored text is "
            "cut to, so 0 or a negative value would empty or shorten every write and "
            "every oversized-row repair (there is no 'unlimited' value)"
        )
    return value


def validate_content_caps() -> None:
    """Refuse a write cap that would cut every write and repair (startup check)."""
    require_positive_cap("CPERSONA_MAX_CONTENT_LENGTH", MAX_CONTENT_LENGTH)
    require_positive_cap("CPERSONA_MAX_PROFILE_LENGTH", MAX_PROFILE_LENGTH)


# 2.5.2b1 (audit C12): the JSON sidecar fields — source and metadata — reach the
# row with no bound at all, so one call could park an arbitrarily large blob per
# memory (content has been capped since 2.1; these never were). They are cheap
# structured annotations, not payload: the cap is generous enough that no honest
# producer meets it, and truncation is not an option because half a JSON document
# is not a JSON document — the write is refused instead (result='rejected').
#
# bug-176: "the write path" here means the seams that accept content from OUTSIDE
# this database — store, update_memory, the episode prepare, and (bug-221) the
# import, whose file may have been produced by another DB, an older version or a
# hand edit. merge_memories stays outside it: it moves rows that this database
# already accepted under some earlier cap, and re-sanitising an intra-DB move would
# silently rewrite content the operator never edited. check_health's
# oversized_content check reports those after the fact, which is the right division
# — bound what arrives from outside, detect what is being moved within.
MAX_METADATA_LENGTH = _parse_int("CPERSONA_MAX_METADATA_LENGTH", 8000)

# The fields store takes beside the payload. The caller's id, channel and
# project_id are keys: each is written into the row and into the dedup indexes, so
# an unbounded one cost several times its own size per call while the content
# beside it was capped. A timestamp is one ISO-8601 instant, at most about 32
# characters spelled out. Like the JSON sidecars, neither is cut to fit -- a
# shortened key names a different bucket or row -- so a longer value is refused.
# Fixed rather than configurable: both are published as the schema's maxLength,
# the same 256 the session key carries. agent_id is a key of the same kind:
# store, archive_episode, update_profile, organize_folders, a declaration through
# declare_associations and the merge and import targets refuse a longer one
# (bug-1017, bug-1018), and since bug-1066 every tool's schema publishes the same
# bound on each agent id, channel and project id it takes, so a read refuses a
# longer key as a write does.
# The two history stamps archive_episode keeps take the timestamp bound (bug-1000),
# which is a handler bound and is not published in the schema.
MAX_KEY_FIELD_LENGTH = 256
MAX_TIMESTAMP_LENGTH = 64

# The caps above are the last line, not the first: every one of them is applied
# by a tool handler, and a handler runs only after the ASGI body has been
# received in full and json.loads has built the whole document. Measured on this
# package's own transport, a 64 MiB POST reaches the tool surface with every byte
# intact, whether it declares a Content-Length of 64 MiB, a Content-Length of 10,
# or none at all — and the SDK buffers it (`await request.body()`) before parsing,
# which costs a further 3.25x for a body of conversation turns. So the handler
# caps bound what is STORED and bound nothing about what it costs to arrive.
#
# This is that missing bound, counted where the bytes actually appear: summed
# across ASGI receive() events, so a chunked body and a lying Content-Length are
# both measured rather than believed.
#
# The default is chosen from the payloads this server legitimately accepts, all
# measured: the largest possible single store — content, metadata and source each
# at their cap, in Japanese, JSON-escaped — is 144 KB, and a recall_with_context
# carrying 200 conversation turns of 2000 characters is 407 KB. 4 MiB is ~29x the
# first and ~10x the second. It is deliberately not derived from the caps above,
# for the reason stated throughout this file: a later relaxation of a write cap
# must not silently enlarge a transport budget.
HTTP_MAX_BODY_BYTES = _parse_int("CPERSONA_HTTP_MAX_BODY_BYTES", 4194304)

# What happens at the budget.
#
# `reject` (the default) answers 413 and stops reading. bug-959: under the old
# default `warn` nothing bounded how much of one request body the shared process
# held, whatever the caller's grants.
#
# `warn` accounts and reports, and leaves the refusal to the MCP transport, which
# is handed the same budget in every mode but `off`. `off` disables the
# accounting and the transport's limit together.
HTTP_BODY_LIMIT_MODE = os.environ.get("CPERSONA_HTTP_BODY_LIMIT_MODE", "reject").strip().lower()

# What an `external_context` entry that does not match its declared shape costs.
#
# bug-292: the entry schema declared `role` and `content` while the handler read
# `name`, `user_id` and `timestamp` as well. Declaring the three closes the gap,
# but it also creates a shape a caller can now be wrong about, and the honest
# first answer to being wrong is to say so rather than to refuse.
#
# `warn` (the default) reads a present-but-non-string field as absent — the value
# names nothing the field can mean — and reports the entry index and field names
# in `context_field_issues`. Nothing a caller sends today stops working.
#
# `reject` refuses the call, naming the same entries, and is where this ends up
# once callers have had a release to see the warning. It is written and tested
# here rather than in the release that turns it on, so that release changes a
# default instead of adding a code path. `off` silences the report; the fallback
# reads stay, because a crash is not a diagnostic.
EXTERNAL_CONTEXT_MODE = _parse_choice(
    "CPERSONA_EXTERNAL_CONTEXT_MODE", "warn", ("warn", "reject", "off")
)

# How far ahead of this server's clock a caller-supplied `timestamp` may be
# before the write seam calls it wrong.
#
# It has to be a range and not an instant, because a caller's clock is not this
# one: the stamp is generated on the caller's host and arrives after a network
# hop, so a correct client can legitimately name a moment a little ahead of the
# moment we read it. The allowance is what separates that from a stamp that is
# wrong -- an import with the wrong century, a timezone applied twice, a client
# whose clock was never set.
#
# 300 seconds, from what is measured rather than what sounds safe. On this
# project's deployment no row of 3,228 is ahead of the clock at all -- not by a
# day, not by five minutes, not by a second -- and the observed skew between a
# writing host and the server is 0.12s including the round trip. Five minutes is
# three orders of magnitude above the skew anyone here produces and still far
# below the smallest mistake worth catching, which is a whole hour (an offset
# applied in the wrong direction).
FUTURE_TIMESTAMP_SKEW_SECONDS = _parse_int("CPERSONA_FUTURE_TIMESTAMP_SKEW_SECONDS", 300)

# What a stamp past that allowance costs.
#
# `warn` (the default) stores the row as it always has and says so -- in the log
# and in the write's own answer. Nothing a caller sends today stops working, and
# on the corpus above nothing fires at all, so the report is a report and not a
# migration. `reject` refuses the write, naming the excess. It is written,
# mounted and tested here rather than in the release that turns it on, so that
# release changes a default instead of adding a code path. `off` silences the
# report; the stamp is stored either way.
#
# An unparseable stamp is NOT this setting's business. `invalid_timestamp` owns
# that row, and a stamp nobody can read is not a stamp anyone can call early.
FUTURE_TIMESTAMP_MODE = _parse_choice(
    "CPERSONA_FUTURE_TIMESTAMP_MODE", "warn", ("warn", "reject", "off")
)

FTS_ENABLED = _parse_bool("CPERSONA_FTS_ENABLED", True)

# The logical directory (a trial in the 2.6 line, off by default): with it on,
# list_memories takes a `path` and answers with one level of a read-only folder
# view built from what every record already carries -- agent, project, channel,
# and the UTC year and month of its time. Nothing is stored, moved or narrowed:
# recall is untouched. Off, the tool's definition and every response are what
# they were, which is the point of shipping it switched off.
LOGICAL_DIRECTORY = _parse_bool("CPERSONA_LOGICAL_DIRECTORY", False)

# Declared folders (2.6.14a1, off by default): with it on, an agent can declare
# folders under a project, file each record into one of them (store's `folder`,
# the organize_folders tool), and read where a record sits. Folders classify and
# never narrow: no search reads them. Off, no tool definition or response changes;
# the tables exist either way (schema 21) and stay empty.
DECLARED_FOLDERS = _parse_bool("CPERSONA_DECLARED_FOLDERS", False)

# Which tools `tools/list` shows (cpersona/tool_surface.py decides, server.py
# answers). `default` shows the tools a session uses and the gateways that reach
# the rest; `full` shows every tool by its own name. Unset, a store this version
# creates gets `default` and a store that was already there keeps `full`, so the
# instructions written against it keep working. A client's own value, sent by
# its relay with each request, comes before this process's.
TOOL_SURFACES = ("default", "full")  # service.TOOL_SURFACES, for the relay, is the same pair
TOOL_SURFACE = _parse_choice("CPERSONA_TOOL_SURFACE", "", TOOL_SURFACES)

# The open_dashboard tool (2.6.15, on by default): an agent opens the read-only
# dashboard for the database this process serves and hands its address to the
# person. Registered only under the stdio transport, where the server runs on the
# person's own machine; over HTTP the page would open on the server's loopback,
# out of the person's reach. Off removes the tool definition.
DASHBOARD = _parse_bool("CPERSONA_DASHBOARD", True)

# The dashboard over HTTP (2.6.15, off by default): with the dashboard on and the
# streamable-http transport, open_dashboard returns a link to /dashboard on this
# server instead. The link works once within ten minutes and becomes a session
# cookie that lasts 30 days, renewed while it is used; the page shows only the
# agents the caller's grants let them read. The public address the link names
# (scheme and host, as people reach this server) is set by
# CPERSONA_DASHBOARD_PUBLIC_URL; without it the tool says so instead of guessing.
DASHBOARD_REMOTE = _parse_bool("CPERSONA_DASHBOARD_REMOTE", False)
DASHBOARD_PUBLIC_URL = os.environ.get("CPERSONA_DASHBOARD_PUBLIC_URL", "").strip().rstrip("/")

# The write route over HTTP (2.7.0a2, off by default): POST /api/v1/batch on the
# streamable-http transport, which `cpersona import --write --remote` sends records
# to. Each operation is the tool call the MCP endpoint would take from the same
# caller, under the same access check, but one request carries up to 100 writes,
# so a server opens the route only when it is asked to: one that serves the remote
# dashboard does not open it with the read API. On, the read API is served as
# well, with or without the dashboard, because the command reads back the rows it
# wrote. The local service always has the route.
HTTP_WRITE_ROUTE = _parse_bool("CPERSONA_HTTP_WRITE_ROUTE", False)
# The secret dashboard sessions are signed with. Unset, the server makes one in a
# file beside the store (<name>-dashboard.key, owner-only) on first use; deleting the
# file, or changing this value, ends every session.
DASHBOARD_SESSION_KEY = os.environ.get("CPERSONA_DASHBOARD_SESSION_KEY", "")
# Whether a server notes the database it opens in the list `cpersona dashboard`
# reads (known_stores.py). Off, nothing is written; a list already there is still read.
DASHBOARD_STORES = _parse_bool("CPERSONA_DASHBOARD_STORES", True)
# The recall log (recall_log.py): the trace of each real recall and reconstruct, kept
# beside the store in <db>.recall-log.db, the newest RECALL_LOG_SIZE rows. None, unset,
# leaves it to the choice the store's owner made for it, and without one it is off: it
# keeps each query's text, which nothing else stores. A session that
# paused persistence writes no row. The same file holds the history of writes, which
# neither of these two settings reaches.
RECALL_LOG = _parse_bool("CPERSONA_RECALL_LOG", None)
RECALL_LOG_SIZE = max(1, _parse_int("CPERSONA_RECALL_LOG_SIZE", 200))

# How deep a folder may sit below its project (the project itself is depth 0).
# Lowering it leaves deeper folders readable; it refuses new folders and filings
# below the limit, and check_health names the folders past it.
FOLDER_MAX_DEPTH_CEILING = 16
_folder_depth = _parse_int("CPERSONA_FOLDER_MAX_DEPTH", 6)
if not 1 <= _folder_depth <= FOLDER_MAX_DEPTH_CEILING:
    logger.warning(
        "CPERSONA_FOLDER_MAX_DEPTH=%r is outside 1..%d; using 6", _folder_depth, FOLDER_MAX_DEPTH_CEILING
    )
    _folder_depth = 6
FOLDER_MAX_DEPTH = _folder_depth

# Embedding env: the server-specific CPERSONA_* key takes precedence, then the
# generic key shared across Cloto MCP servers (matches the CScheduler convention
# and the marketplace catalog, which sets EMBEDDING_MODE / EMBEDDING_HTTP_URL).
# Without the generic fallback a catalog-installed cpersona ran with embeddings
# silently off (recall degraded to FTS-only) — bug-001. An empty value at
# either step is unset, so an empty chain ends at the documented default rather
# than at '', which the startup check refuses as an unsupported mode.
EMBEDDING_MODE = os.environ.get("CPERSONA_EMBEDDING_MODE") or os.environ.get("EMBEDDING_MODE") or "none"

# The values the client can act on. Anything else reaches every embed as a
# per-call failure that never leaves the process (bug-275), which recall then had
# to classify after the fact. Validated once at startup instead — see
# `assert_embedding_mode_supported`. Not enforced at import: this module is
# imported by tools that never embed, and a value they will not use is not their
# problem to fail on.
SUPPORTED_EMBEDDING_MODES = ("none", "http", "api")
EMBEDDING_URL = os.environ.get("CPERSONA_EMBEDDING_URL") or os.environ.get("EMBEDDING_HTTP_URL", "")
# The key goes to the server the mode names. The generic name is where a key for an
# outside provider is commonly kept, so under `http`, where the server is one the user
# runs, only the CPERSONA_ name counts: a provider's key must not reach that server.
EMBEDDING_API_KEY = os.environ.get("CPERSONA_EMBEDDING_API_KEY") or (
    "" if EMBEDDING_MODE == "http" else os.environ.get("EMBEDDING_API_KEY", "")
)
EMBEDDING_API_URL = os.environ.get("CPERSONA_EMBEDDING_API_URL") or os.environ.get("EMBEDDING_API_URL", "https://api.openai.com/v1/embeddings")

#: Whether an embedding mode is written. A server's URL without one is not used: the mode
#: above then resolves to "none", as it did before there was a local embedding service.
EMBEDDING_MODE_CONFIGURED = bool(os.environ.get("CPERSONA_EMBEDDING_MODE") or os.environ.get("EMBEDDING_MODE"))

#: Whether the configuration names an embedding mode or an embedding server. Where it
#: names neither, the resolved mode above reads "none" and the local embedding service is
#: used once the user has agreed to its model (cpersona/embedding_service.py), so what
#: asks which mode is in use asks ``embedding_service.mode``.
EMBEDDING_CONFIGURED = EMBEDDING_MODE_CONFIGURED or bool(
    os.environ.get("CPERSONA_EMBEDDING_URL")
    or os.environ.get("EMBEDDING_HTTP_URL")
    or os.environ.get("CPERSONA_EMBEDDING_API_URL")
    or os.environ.get("EMBEDDING_API_URL")
)
EMBEDDING_MODEL = os.environ.get("CPERSONA_EMBEDDING_MODEL") or os.environ.get("EMBEDDING_MODEL", "text-embedding-3-small")

#: Whether the model name above was configured or defaulted. Derived from the same
#: two variables — not a setting of its own — because the default is only meaningful
#: on one of the transports, and the resolved value alone cannot say which case it is.
EMBEDDING_MODEL_CONFIGURED = bool(
    os.environ.get("CPERSONA_EMBEDDING_MODEL") or os.environ.get("EMBEDDING_MODEL")
)


# What a stored vector labelled with a different model than the current one costs.
#
# Every memory and episode written with a vector now carries the label of the
# backend that produced it (`embedding_model`, schema v18). A label only says
# something once there is a current identity to compare it with — a fingerprint
# the backend reports, or the model the `api` transport sends — and a row stored
# before the column existed carries none, which is unknown rather than different.
#
# `warn` (the default) reports the rows whose label differs in the
# `embedding_model` health check and changes nothing a recall returns: the vectors
# are compared exactly as they were yesterday. `reject` treats those rows as rows
# without a vector: no reader compares their stored vector with the query, so they
# are found only by keyword and score without a vector vote. That is where a
# migration ends once the old rows have been re-embedded. It is written,
# mounted and tested here rather than in the release that turns it on, so that
# release changes a default instead of adding a code path. `off` silences the
# report; the label is written either way, because a label not written cannot be
# recovered later.
EMBEDDING_MODEL_MODE = _parse_choice("CPERSONA_EMBEDDING_MODEL_MODE", "warn", ("warn", "reject", "off"))


def reported_embedding_model() -> str:
    """The model name to report to a caller, which is not always the resolved one.

    Only the `api` transport sends the model: it posts `{"model": ..., "input": ...}`
    to an OpenAI-compatible endpoint, so there the default is the model that really
    embedded the text. The `http` transport posts `{"texts": ...}` and the backend
    chooses; the name never leaves this process. Reporting the api default there named
    an OpenAI model to operators running something else entirely, on a field whose
    whole purpose is to say what the numbers were measured under.

    Empty means "not known here" rather than "none": the backend has a model, this
    process just has no way to learn its name.

    Not used for the calibration sidecar or the vector-index fingerprint. Those
    record the resolved name as a label and never compare it against the current
    one: the sidecar is checked against the embedding dimension and the scoring
    fingerprint, the index against the dimension, so the name does not make either
    stale.
    """
    if EMBEDDING_MODEL_CONFIGURED or EMBEDDING_MODE == "api":
        return EMBEDDING_MODEL
    return ""


VECTOR_MIN_SIMILARITY = _parse_float("CPERSONA_VECTOR_MIN_SIMILARITY", 0.3)

# bug-598: floored at 0 (no caching). A negative size made every cache write evict the
# entry it had just stored and then pop an empty cache, raising after a successful embed.
EMBEDDING_CACHE_SIZE = max(0, _parse_int("CPERSONA_EMBEDDING_CACHE_SIZE", 256))
EMBEDDING_CACHE_TTL = _parse_int("CPERSONA_EMBEDDING_CACHE_TTL", 300)


def embedding_timeout_secs() -> int:
    """CPERSONA_EMBEDDING_TIMEOUT_SECS, read when a client is built (C10: the
    bug-133 warn-and-fall-back parse, so a '30s' value cannot abort startup)."""
    return parse_int("CPERSONA_EMBEDDING_TIMEOUT_SECS", 30)

# Degraded-advisory runtime guard (v2.4.33): when embeddings are unavailable at runtime
# (mode=none, or a configured http endpoint is unreachable) do_recall attaches an
# `advisory` to its response so the calling agent can self-report the degradation
# instead of silently serving keyword/FTS-only recall. On by default; opting out records
# an operator who accepts a supported-but-not-recommended standalone deployment, and it
# stops the report rather than the degradation. See health.py + DEGRADED_ADVISORY_DESIGN.
DEGRADED_ADVISORY_ENABLED = _parse_bool("CPERSONA_DEGRADED_ADVISORY", True)

TASK_QUEUE_ENABLED = _parse_bool("CPERSONA_TASK_QUEUE_ENABLED", True)

# An install that another program manages: a desktop app that keeps CPersona in an
# environment of its own, built from a lock file, says so with this file at the root
# of that environment (sys.prefix). The first line is the program's name for people.
#
# A file in the environment and not a CPERSONA_ setting, because every such setting
# belongs to the store: clients of one store whose settings differ are refused, so a
# setting only the app has would lock out the person's other clients.
MANAGED_BY_FILE = "cpersona-managed-by"
# What stands in for a name that cannot be shown.
MANAGED_BY_UNNAMED = "the program that installed it"
_MANAGED_BY_READ_BYTES = 1024
_MANAGED_BY_NAME_CHARS = 80


def _read_managed_by(path: str) -> str:
    """The name of the program that manages this install, '' when none does.

    The file being there is the whole statement: whatever cannot be read as a name
    (no permission, a directory, another encoding, an empty or endless line) costs the
    name and not the statement, since taking such an install for an unmanaged one
    would offer the command that breaks it. A name too long to show is not cut.
    """
    if not os.path.lexists(path):
        return ""
    line = ""
    try:
        # Only a regular file is opened: opening a named pipe waits for its writer.
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                line = handle.read(_MANAGED_BY_READ_BYTES).split(b"\n", 1)[0].decode("utf-8-sig")
    except (OSError, ValueError):
        pass
    # A line also ends at every other separator a terminal or a log would break at.
    line = (line.splitlines() or [""])[0]
    shown = "".join(char for char in line if char.isspace() or unicodedata.category(char)[0] != "C")
    name = " ".join(shown.split())
    return name if 0 < len(name) <= _MANAGED_BY_NAME_CHARS else MANAGED_BY_UNNAMED


# Read once, as the settings are: the program that writes it does so before it starts
# the server, and one process then gives one answer on every surface.
MANAGED_BY = _read_managed_by(os.path.join(sys.prefix, MANAGED_BY_FILE))

# New-release detection (cpersona/update_check.py). On by default: a memory
# server is installed once and then left alone, so the process answering
# today's recall can be several releases behind — or running a release its
# publisher has since withdrawn — with nothing in the running system saying so.
#
# What being on costs: ONE outbound GET to the package index per process start
# (cached for UPDATE_CHECK_INTERVAL_SECONDS), issued by a background task that
# nothing waits on and bounded end to end by update_check.TIMEOUT_SECONDS. It
# sends no data about this deployment — it asks for the public index page of
# this project and reads the answer.
#
# Setting it to false is total, not partial: no fetch, no cache read, no notice
# on any surface, and check_update answers `state=disabled`. That is the switch
# for an air-gapped or egress-controlled deployment, and for an operator who
# wants no outbound connection they did not ask for. Updating is never
# automatic either way. A value that is neither answer turns it off: before the
# flag accepted `0` / `no` / `off`, every value but `true` was off, and an
# operator who wrote `disabled` to stop the request must not start sending it.
#
# `apply` is the third answer: the check is on, and check_update's apply=true
# (and its apply_update alias) may start the installer. It is the only value
# that does. Whoever can call the tool can ask for an install, and an install
# replaces the software every agent of this process shares, so being able to
# call the tool is not the leave to run one: the description asks the caller
# for the user's go-ahead, which is a request, and this is the operator's
# answer. Under `true` the tool still names the command, for a person to run.
UPDATE_APPLY_ALLOWED = _env_word("CPERSONA_UPDATE_CHECK") == "apply"
UPDATE_CHECK_ENABLED = UPDATE_APPLY_ALLOWED or _parse_bool("CPERSONA_UPDATE_CHECK", True, unreadable=False)
# In a managed install the default is off: the program that manages it decides which
# release runs, so the request would ask for something nobody there can act on. A value
# that is set keeps its meaning, so an operator can still ask for the check.
UPDATE_CHECK_LEFT_TO_MANAGER = bool(MANAGED_BY) and not os.environ.get("CPERSONA_UPDATE_CHECK")
if UPDATE_CHECK_LEFT_TO_MANAGER:
    UPDATE_CHECK_ENABLED = False
# How long a fetched verdict stays usable. A release is not news twice a day,
# and the sidecar makes a restart loop cost one request rather than one per
# start.
UPDATE_CHECK_INTERVAL_SECONDS = _parse_int("CPERSONA_UPDATE_CHECK_INTERVAL_SECONDS", 86400)

# Process-local cache for the per-scope aggregates every recall reads (the
# confidence span's MIN/MAX and the gate pool's COUNTs — see scope_stats.py).
# They are full scans over the isolation scope whose answers change only when a
# row is written, so a read-heavy deployment re-derives the same numbers from a
# scan on every call. On by default; turning it off recomputes every time, which
# is the pre-cache behaviour and the reference an equivalence run compares
# against.
SCOPE_STATS_CACHE_ENABLED = _parse_bool("CPERSONA_SCOPE_STATS_CACHE", True)
# How long a cached entry may outlive a write made by ANOTHER process on the same
# file (this process's own writes invalidate exactly, by generation). It bounds
# staleness rather than preventing it: the cached values scale a confidence curve
# and size the gate pool, so a delay of this order changes how rows are scored,
# never which rows exist. Lower it for a shared file with an active second writer;
# 0 disables reuse entirely (every lookup recomputes).
SCOPE_STATS_TTL_SECONDS = _parse_float("CPERSONA_SCOPE_STATS_TTL_SECONDS", 60.0)

CONFIDENCE_ENABLED = _parse_bool("CPERSONA_CONFIDENCE_ENABLED", False)
COSINE_FLOOR = _parse_float("CPERSONA_COSINE_FLOOR", 0.20)
COSINE_CEIL = _parse_float("CPERSONA_COSINE_CEIL", 0.75)
DECAY_RATE = _parse_float("CPERSONA_DECAY_RATE", 0.005)
DECAY_FLOOR = _parse_float("CPERSONA_DECAY_FLOOR", 0.3)
DECAY_CEIL = _parse_float("CPERSONA_DECAY_CEIL", 0.5)
RECALL_BOOST = _parse_float("CPERSONA_RECALL_BOOST", 0.02)
BOOST_DECAY_RATE = _parse_float("CPERSONA_BOOST_DECAY_RATE", 0.002)
MIN_TIME_RANGE_HOURS = _parse_float("CPERSONA_MIN_TIME_RANGE_HOURS", 24.0)
REFERENCE_HOURS = _parse_float("CPERSONA_REFERENCE_HOURS", 168.0)
RESOLVED_DECAY_FACTOR = _parse_float("CPERSONA_RESOLVED_DECAY_FACTOR", 0.3)
RECENT_RECALL_PENALTY = _parse_float("CPERSONA_RECENT_RECALL_PENALTY", 0.7)
RECENT_RECALL_WINDOW_MIN = _parse_float("CPERSONA_RECENT_RECALL_WINDOW_MIN", 5.0)
TASK_MAX_RETRIES = _parse_int("CPERSONA_TASK_MAX_RETRIES", 3)
TASK_RETRY_DELAY = _parse_int("CPERSONA_TASK_RETRY_DELAY", 30)

# docs/BLOCK_REACH_DESIGN.md §7. On by default from 2.6.0: on a pack of a real
# agent's memory, with a reader, every recall configuration that read blocks
# answered more questions than the same one without them. Off still means no
# embedding calls, no rows and no queue work rather than "built but unread", so
# a deployment that does not want the backfill sets this one switch to false.
BLOCK_BUILD_ENABLED = _parse_bool("CPERSONA_BLOCK_BUILD_ENABLED", True)

# The other half (§7): whether the block arm runs during recall. Split from
# construction because one switch would charge a deployment for the half it is
# not using — an index nothing reads, or a reader with no index. Off means the
# rows may exist and nothing looks at them. Left unset it follows construction:
# with both on by default, turning construction off alone would otherwise ask
# to read an index nothing fills, which validate_block_gates() refuses at
# startup. Set explicitly, it is taken as written and that refusal stands.
BLOCK_RETRIEVAL_ENABLED = _parse_bool("CPERSONA_BLOCK_RETRIEVAL_ENABLED", BLOCK_BUILD_ENABLED)


# 2.6.7: the block arm reads its rows from a file beside the database instead of
# SQLite (docs/BLOCK_CANDIDATES_CONTRACT.md §3, cpersona/block_index.py). On, the
# server keeps a change log of the block rows and builds the file on its queue,
# and a recall that the file cannot answer exactly reads SQLite as before. The
# answer is the same either way; only the time differs. On by default since a
# registered run over 100,000 memories found recall faster with every answer
# unchanged, and the log adding under 1% to a block build
# (benchmarks/measurements/results-recall-latency-block-index-file.md).
BLOCK_INDEX_ENABLED = _parse_bool("CPERSONA_BLOCK_INDEX", True)


def validate_block_gates() -> None:
    """Refuse retrieval without construction (docs/BLOCK_REACH_DESIGN.md §7).

    Reading an index nothing fills is not a no-op the caller can see: recall
    would run the arm, find nothing, and return the rows it would have returned
    anyway — so the operator who turned the feature on would conclude it does
    not help, having never had it. A startup error says which half is missing.

    An index that exists but is not read is the other way round and is allowed:
    it is how a deployment builds coverage before it starts reading.
    """
    if BLOCK_RETRIEVAL_ENABLED and not BLOCK_BUILD_ENABLED:
        raise ValueError(
            "CPERSONA_BLOCK_RETRIEVAL_ENABLED=true needs "
            "CPERSONA_BLOCK_BUILD_ENABLED=true: there is no block index to read"
        )

# bug-371: read unvalidated and unnormalised, this setting had a third state
# its two consumers both miss — the remote push tests `== "remote"` exactly and
# the local write gate tests `== "local"` exactly, so a mis-cased or misspelt
# value stored no local BLOB and took no remote push either, leaving the row
# with no vector at all and nothing saying so. Same class as bug-321, on the
# setting next to it: the module already owns the parser for this shape.
VECTOR_SEARCH_MODE = _parse_choice("CPERSONA_VECTOR_SEARCH_MODE", "local", ("local", "remote"))
# bug-033: dedicated per-call timeout for the remote /search POST on the recall
# hot path. Without it the POST inherits the embed client's 30s DEFAULT_TIMEOUT_SECS,
# so a hung/flapping endpoint blocks every recall ~30s before falling back to local.
# Short enough to fail over fast, long enough for a healthy remote search.
REMOTE_SEARCH_TIMEOUT_SECS = _parse_float("CPERSONA_REMOTE_SEARCH_TIMEOUT_SECS", 5.0)
# #361 item (6): the sibling of the above for the /index POST on the WRITE hot
# path. Every other remote call states its own short deadline (probe 3s, search
# 5s); the index push was the one that silently inherited the embed client's 30s
# default, so the read path was better protected than the write path against the
# same hung endpoint. Slightly longer than search: indexing does the embedding
# work server-side, and a failure here is non-fatal (embedded=false) rather than
# a fallback to another retriever.
REMOTE_INDEX_TIMEOUT_SECS = _parse_float("CPERSONA_REMOTE_INDEX_TIMEOUT_SECS", 10.0)
STORE_BLOB = _parse_bool("CPERSONA_STORE_BLOB", True)


def local_blobs_stored(vector_search_mode: str, store_blob: bool) -> bool:
    """Whether a write leaves an embedding BLOB in the local row.

    bug-182: this rule used to exist only as an inline condition on the write
    paths, so the maintenance layer had no way to know that a NULL embedding was
    the *configured* steady state rather than a failed pipeline — it read the
    NULLs as a broken embedding pipeline and re-embedded the corpus on every
    fix run. One definition now, called by the write gate and by the checks that
    interpret its result.

    Takes the two values as arguments rather than reading the module globals so
    each caller passes the copy it actually stores by (and a test that patches
    one module's copy still steers that module alone).
    """
    return vector_search_mode == "local" or store_blob

AUTO_CALIBRATE = _parse_bool("CPERSONA_AUTO_CALIBRATE", False)
CALIBRATE_SAMPLE_SIZE = _parse_int("CPERSONA_CALIBRATE_SAMPLE_SIZE", 200)
# bug-053: hard upper bound on the calibration sample. sample_size is a
# caller-supplied MCP tool parameter that feeds both a LIMIT scan and an O(n^2)
# dense cosine matrix (vecs @ vecs.T) plus np.triu_indices — an unclamped large
# value (e.g. 20000) allocates multi-GB transient arrays and OOM-kills the whole
# server process, taking recall down for every agent on the shared connection.
# Mirrors the _clamp_limit discipline already applied to the recall/list handlers.
#
# 5,000, raised from 2,000: the same matrix NEAR_DUPLICATE_ROW_CAP bounds, so the
# same measurement decides it (1024-d float32). Re-measured for bug-312/bug-313
# across the WHOLE computation the ceiling has to bound — the product, its upper
# triangle AND the threshold sweep that reads it, which the earlier figures left
# out: n=2,000 is 65 ms / 58 MB peak, n=5,000 is 460 ms / 363 MB, n=10,000 is
# 2.1 s / 1.45 GB. The cost is linear in pairs at 29.0 bytes/pair from n=700 up,
# so the ceiling's allocation is a measurement rather than an extrapolation.
# A threshold calibrated on 2,000 rows of a 150,000-row corpus samples 1.3% of
# it; 5,000 samples 3.3% for a transient the machine calibration already runs on
# can hold. The ceiling is what stops the OOM, so it moves only as far as a
# measured allocation — and the sweep it bounds must stay linear in pairs: the
# broadcast bug-313 removed made it 256 bytes/pair, i.e. 3.6 GB here.
CALIBRATE_MAX_SAMPLE = max(1, _parse_int("CPERSONA_CALIBRATE_MAX_SAMPLE", 5000))
CALIBRATE_Z_FACTOR = _parse_float("CPERSONA_CALIBRATE_Z_FACTOR", 1.0)
CALIBRATE_FLOOR = _parse_float("CPERSONA_CALIBRATE_FLOOR", 0.05)
# v2.4.24 — calibration method. "percentile" sets the threshold at a quantile of
# the random-pair (null) similarity distribution; "zscore" uses mean + z*std.
# Both place the floor ABOVE the null mean so unrelated pairs are rejected — the
# pre-2.4.24 zscore formula subtracted (mean - z*std), placing the floor below
# the null mean and admitting the majority of unrelated pairs (topic drift).
# bug-231: one definition of the method enum. The handler validates against it and the
# calibrate_threshold JSON Schema publishes it, so a spelling the schema advertises and
# the handler rejects (or the reverse) cannot drift into existence — the same
# single-definition treatment CANONICAL_SOURCE_TYPES got for the store schema.
CALIBRATE_METHODS = ("separation", "percentile", "zscore")
# Every calibration that omits `method` (the startup guard, set_recall_precision) uses
# this default, and the handler refuses anything outside the enum: read raw, a
# mis-cased or padded value made each of them fail. Parsed like the other word settings.
CALIBRATE_METHOD = _parse_choice("CPERSONA_CALIBRATE_METHOD", "separation", CALIBRATE_METHODS)
CALIBRATE_PERCENTILE = _parse_float("CPERSONA_CALIBRATE_PERCENTILE", 0.95)
# The same default-for-every-call shape: the handler takes a fraction in (0, 1] or a
# percent up to 100 and refuses anything else (NaN included), so a value outside that
# range made every calibration fail. It falls back and says so instead.
if not 0.0 < CALIBRATE_PERCENTILE <= 100.0:
    logger.warning(
        "invalid value for CPERSONA_CALIBRATE_PERCENTILE=%r; expected a fraction in (0, 1] "
        "or a percent up to 100, using default 0.95",
        CALIBRATE_PERCENTILE,
    )
    CALIBRATE_PERCENTILE = 0.95
# v2.4.24 — method="separation" positive proxy: memories stored within this window
# (minutes) are treated as same-session ≈ related, a representative (non-extreme)
# proxy for the two-population operating-point search. Falls back to nearest-neighbour
# when too few temporally-adjacent pairs exist.
CALIBRATE_TEMPORAL_WINDOW_MIN = _parse_float("CPERSONA_CALIBRATE_TEMPORAL_WINDOW_MIN", 30.0)
# v2.4.24 — recalibrate on embedding-model change. The calibration is fingerprinted
# by embedding dimension (robust to a missing/stale EMBEDDING_MODEL label); when the
# live corpus dimension differs from the persisted one, the threshold is recomputed
# at startup even if AUTO_CALIBRATE is off. Catches silent jina(768d)->bge-m3(1024d)
# style swaps that would otherwise leave a stale, mis-scaled threshold in place.
CALIBRATE_ON_MODEL_CHANGE = _parse_bool("CPERSONA_CALIBRATE_ON_MODEL_CHANGE", True)

# v2.4.26 — post-fusion quality-gate calibration. The fused-score
# (RSF/RRF) quality gate is calibrated by simulate-query separation: sample stored
# memories as pseudo-queries, run the active fusion pipeline, and separate the fused
# scores of temporally-adjacent (same-session ≈ related) rows from unrelated rows.
# This replaces the pool-size heuristic _adaptive_min_score, which never used the
# calibrated distribution and so left rsf/rrf precision uncalibrated. Falls back to
# the heuristic when disabled or when too few samples exist.
FUSED_GATE_ENABLED = _parse_bool("CPERSONA_FUSED_GATE_ENABLED", True)
# Number of pseudo-queries sampled at calibration time (each runs one fusion recall,
# so this bounds calibration cost — an offline / startup event, not per-recall).
FUSED_GATE_SAMPLE_QUERIES = max(1, _parse_int("CPERSONA_FUSED_GATE_SAMPLE_QUERIES", 40))
# Independent calibration draws per gate; the applied threshold is their median
# of several. The separation objective is multimodal over a real corpus, so a
# single draw's argmax can hand the gate to a minor mode — production shipped a
# 0.1544 gate that 21 probe draws never reproduced. Total calibration cost is
# DRAWS * SAMPLE_QUERIES recalls, still an offline / startup event.
FUSED_GATE_CALIBRATION_DRAWS = max(1, _parse_int("CPERSONA_FUSED_GATE_CALIBRATION_DRAWS", 5))
# knob 3 — the precision point. The calibrated separation curve is data-derived; this
# is the single policy choice of where to sit on it. strict / balanced / lenient map to
# a specificity weight beta in _separation_threshold (maximise sensitivity +
# beta*specificity): strict=2.0 (fewer contaminants, more misses), balanced=1.0
# (Youden's J), lenient=0.5 (fewer misses, more contaminants). A raw
# CPERSONA_FUSED_GATE_BETA overrides the named level.
_PRECISION_BETA = {"strict": 2.0, "balanced": 1.0, "lenient": 0.5}
# bug-321: this was read with no trim and no membership check and then consumed
# through a dict lookup whose default is the balanced weight, so 'strict ' with a
# trailing space and an unrecognised 'high' both resolved to balanced with no
# setting-specific warning -- and the readback handler re-derives the label from
# the applied weight, so the response could not distinguish an operator who asked
# for balanced from one whose strict setting was discarded. The same enum is
# refused loudly at the tool surface, which left the environment as the one door
# that accepted a bad value. This module already owns a parser for exactly this
# shape and uses it for the settings just above.
RECALL_PRECISION = _parse_choice(
    "CPERSONA_RECALL_PRECISION", "balanced", tuple(_PRECISION_BETA)
)
FUSED_GATE_BETA = _parse_float(
    "CPERSONA_FUSED_GATE_BETA", _PRECISION_BETA[RECALL_PRECISION]
)

# Autocut (v2.4 / v2.4.13: relative gap ratio, enabled by default)
AUTOCUT_ENABLED = _parse_bool("CPERSONA_AUTOCUT_ENABLED", True)
AUTOCUT_MIN_GAP_RATIO = _parse_float("CPERSONA_AUTOCUT_MIN_GAP_RATIO", 0.15)
# v2.4.25: minimum result count before autocut engages. RSF min-max normalization
# forces the lowest-scoring row to 0.0, so any small result set carries an
# artificial full-scale gap that autocut would cut to a single row (the 2-item
# over-cut that blocked making rsf the default). Below this floor, recall is too
# small for a "gap" to be meaningful — keep every row. Hard floor of 2 keeps the
# gap computation well-defined.
AUTOCUT_MIN_RESULTS = max(2, _parse_int("CPERSONA_AUTOCUT_MIN_RESULTS", 3))

# Episode boundary soft penalty (L3 — v2.4.14)
# Memories created before the latest archived episode are penalised by a
# multiplicative factor so cross-session noise is filtered by the quality gate.
# Off by default from 2.6.0a7. An agent that archives an episode at the end of
# every session puts nearly its whole history behind the boundary, so the
# penalty halves the score of every earlier memory and lets unrelated rows
# outrank them. On a real long-term memory store, turning the penalty off about
# doubled how often the record holding the answer came first. Public benchmarks
# never create episodes, so they could not see this. Deployments that want the
# cross-session damping opt in with CPERSONA_EPISODE_PENALTY_ENABLED=true.
EPISODE_PENALTY_ENABLED = _parse_bool("CPERSONA_EPISODE_PENALTY_ENABLED", False)
EPISODE_DECAY_RATE = _parse_float("CPERSONA_EPISODE_DECAY_RATE", 0.01)
EPISODE_DECAY_FLOOR = _parse_float("CPERSONA_EPISODE_DECAY_FLOOR", 0.5)

# One prior function (2.6.0a7, docs/PRIOR_FUNCTION_DESIGN.md). Every weight that
# ranks a row by where it sits lives here. The far weight prices a vote from the
# far list inside the fusion; the age weight p_age multiplies the fused score for
# the final order only, after the quality gate and autocut have decided which
# rows remain, so it can reorder rows but never remove one. At these defaults
# both are identities: the far weight is 1 (today's far vote) and the age rate is
# 0 (p_age = 1).
PRIOR_FAR_WEIGHT = min(1.0, max(0.0, _parse_float("CPERSONA_PRIOR_FAR_WEIGHT", 1.0)))
PRIOR_AGE_RATE = max(0.0, _parse_float("CPERSONA_PRIOR_AGE_RATE", 0.0))
PRIOR_AGE_FLOOR = min(1.0, max(0.0, _parse_float("CPERSONA_PRIOR_AGE_FLOOR", 0.3)))
# Age is measured from the newest record in the recall's scope, so a store left
# idle ranks as it did when last used; `now` measures from the current time.
PRIOR_AGE_ANCHOR = _parse_choice("CPERSONA_PRIOR_AGE_ANCHOR", "newest", ("newest", "now"))
# Whether the confidence score orders and gates recall. `fusion` (the default
# from 2.6.0a7): it does neither, and is returned beside each row as a separate
# value. `legacy`: the re-sort by confidence and the confidence gate of earlier
# releases, kept so a deployment can go back by setting rather than by code.
CONFIDENCE_ORDERING = _parse_choice("CPERSONA_CONFIDENCE_ORDERING", "fusion", ("fusion", "legacy"))

# Consumers compare this exactly with "rrf" / "rsf" and send anything else down the
# cascade, so a mis-cased or padded value silently changed the whole recall pipeline.
RECALL_MODES = ("rrf", "rsf", "cascade")
RECALL_MODE = _parse_choice("CPERSONA_RECALL_MODE", "rrf", RECALL_MODES)
# 2.5.0: MCP-boundary preview tier for recall responses. Message
# content longer than this many characters is returned as a pure prefix (plus
# content_truncated/content_len markers) unless the caller opts out with
# full_content=true; full text is re-fetchable via get_contents(refs). 0
# disables trimming. Boundary-layer only — library callers (do_recall) always
# receive full content, same layering as the limit cap.
RECALL_PREVIEW_CHARS = _parse_int("CPERSONA_RECALL_PREVIEW_CHARS", 500)
# 2.6: the length of the query-relevant excerpt a recall row carries beside its
# preview when the preview cuts it (cpersona/excerpts.py). Measured on
# LongMemEval with an answer reader: the preview's first 500 characters answered
# 260 of 500 questions, an excerpt filled to 800 characters answered 341, and the
# full records 351. Boundary-layer only, like the preview. 0 disables it.
RECALL_EXCERPT_CHARS = _parse_int("CPERSONA_RECALL_EXCERPT_CHARS", 800)

# The reconstruct payload budget's default and maximum (see the reconstruct
# settings above). validate_reconstruct_counts refuses a budget below one
# preview-tier excerpt, so left unset both follow the preview tier up -- and the
# default also follows the maximum down -- the way the default count follows its
# maximum: an operator who raises only the preview tier, or lowers only the
# maximum, is not refused at startup for a default nobody set. A value set
# explicitly is taken as written and the refusal stands.
_BUDGET_FLOOR = RECALL_PREVIEW_CHARS if RECALL_PREVIEW_CHARS > 0 else 1
RECONSTRUCT_MAX_BUDGET = _parse_int("CPERSONA_RECONSTRUCT_MAX_BUDGET", max(20000, _BUDGET_FLOOR))
RECONSTRUCT_DEFAULT_BUDGET = _parse_int(
    "CPERSONA_RECONSTRUCT_DEFAULT_BUDGET", min(max(4000, _BUDGET_FLOOR), RECONSTRUCT_MAX_BUDGET)
)

# 2.6 time cue (docs/RECALL_PROCESS_DESIGN.md §2.5): the one revision -- widening the
# cue's period and running the cue arm again -- is skipped once the recall has taken
# this long, and the trace says it stopped at the limit. Milliseconds.
RECALL_CUE_TIME_LIMIT_MS = max(0, _parse_int("CPERSONA_RECALL_CUE_TIME_LIMIT_MS", 1000))
RRF_K = max(1, _parse_int("CPERSONA_RRF_K", 60))
RRF_VECTOR_WEIGHT = _parse_finite_float("CPERSONA_RRF_VECTOR_WEIGHT", 1.0, min_value=0.0)
RRF_KEYWORD_WEIGHT = _parse_finite_float("CPERSONA_RRF_KEYWORD_WEIGHT", 1.0, min_value=0.0)
RRF_THRESHOLD_FACTOR = _parse_float("CPERSONA_RRF_THRESHOLD_FACTOR", 0.5)
# v2.4.12: Max theoretical _rrf_score ≈ weighted retrievers / (RRF_K + 1).
# At default weights (1.0, 1.0) this equals 3.0 / (RRF_K + 1), identical to prior releases.
# Guard both all-zero weights and derived overflow/underflow so scoring and the heuristic
# quality gate remain finite and scale-invariant.
import math as _rrf_math

_rrf_max_scale = (RRF_VECTOR_WEIGHT + 2.0 * RRF_KEYWORD_WEIGHT) / (RRF_K + 1)
_rrf_vec_ok = RRF_VECTOR_WEIGHT == 0.0 or (
    _rrf_math.isfinite(RRF_VECTOR_WEIGHT / (RRF_K + 1)) and RRF_VECTOR_WEIGHT / (RRF_K + 1) > 0.0
)
_rrf_kw_ok = RRF_KEYWORD_WEIGHT == 0.0 or (
    _rrf_math.isfinite(RRF_KEYWORD_WEIGHT / (RRF_K + 1)) and RRF_KEYWORD_WEIGHT / (RRF_K + 1) > 0.0
)
if not _rrf_math.isfinite(_rrf_max_scale) or _rrf_max_scale <= 0.0 or not (_rrf_vec_ok and _rrf_kw_ok):
    logger.warning(
        "invalid or out-of-range RRF weights (vector=%r, keyword=%r); resetting both to 1.0",
        RRF_VECTOR_WEIGHT,
        RRF_KEYWORD_WEIGHT,
    )
    RRF_VECTOR_WEIGHT = 1.0
    RRF_KEYWORD_WEIGHT = 1.0
    _rrf_max_scale = 3.0 / (RRF_K + 1)
RRF_MAX_SCALE = _rrf_max_scale

# OAuth 2.0 as a protected resource: discovery (RFC 9728,
# docs/OAUTH_DESIGN.md §7) and token verification (§8). The metadata document
# and the 401's resource_metadata parameter are what let a conformant client
# find the authorization server it should talk to; without them the client
# finds nothing and falls through to asking a human to type in a client id.
#
# The feature is off unless OAUTH_RESOURCE is non-empty AND at least one
# authorization server is listed. Off means byte-identical responses to today.
# The same two settings enable verification, because advertising a door and
# then refusing everyone who walks through it is the failure §7 exists to end.
# Verification additionally requires ACL mode: without a grant table there is
# nothing to provision against, so every holder of a token for this resource
# would reach every tool.
OAUTH_RESOURCE = os.environ.get("CPERSONA_OAUTH_RESOURCE", "")
# Whitespace- or comma-separated issuer URLs.
OAUTH_AUTHORIZATION_SERVERS = os.environ.get("CPERSONA_OAUTH_AUTHORIZATION_SERVERS", "")
# Advertised on the 401 and in the resource metadata. Measured (docs/
# OAUTH_DESIGN.md §2): the client sends back exactly the scope the resource
# server asked for — and the authorization server refuses the whole request
# with invalid_scope when it does not define that scope, before the user ever
# reaches a sign-in page (measured live, 2026-08-31). This server does not
# enforce scopes (§10), so the default advertises none; set this only to
# values the configured issuer actually defines.
OAUTH_SCOPES = os.environ.get("CPERSONA_OAUTH_SCOPES", "")
# Escape hatch for an authorization server whose metadata this server cannot
# read. Normally the signing keys are found through the issuer's own metadata,
# which is the only way that survives the issuer moving them; this setting is
# for the deployment where that fetch is not possible. Ignored unless exactly
# one authorization server is configured — one URL cannot be the right key set
# for several issuers.
OAUTH_JWKS_URI = os.environ.get("CPERSONA_OAUTH_JWKS_URI", "")


# Transport. Unlike everything above this is read at CALL time, not at import:
# `main()` reads it after the ACL file, the preflight and the embedding client
# are already up, and the tests that cover those paths set it with
# `monkeypatch.setenv`. A module constant would freeze the import-time value and
# make every one of them silently test the default.
def transport() -> str:
    """The configured transport name, unvalidated (``main`` rejects unknown ones
    at startup, through :func:`validate_transport`)."""
    return os.environ.get("CPERSONA_TRANSPORT", "stdio")


TRANSPORTS = ("stdio", "streamable-http")
# The transport the stdio relay starts the local service with (cpersona/service.py).
# Accepted, but not offered: it is not meant to be set by hand, so a refusal does
# not list it.
LOCAL_SERVICE_TRANSPORT = "local-service"


def validate_transport() -> None:
    """Refuse an unknown transport name before anything expensive starts.

    The name is all the check needs. Checked where it is used, at the end of
    startup, a typo such as ``streamable_http`` first opened and migrated the
    database, scheduled the calibration and the update check and started the
    queue, and under ``Restart=always`` paid all of that on every restart to
    reach a refusal an environment variable decides.

    An empty value is refused too, an exception to the rule that empty is
    unset. Other defaults leave the same server running; this one decides what
    kind of server runs. stdio with no client attached reads end of input and
    exits 0 within a second, logging no error, and the container image sets
    ``streamable-http``, so an empty override there (``-e CPERSONA_TRANSPORT=``,
    or a compose ``${VAR}`` left unset) would turn an HTTP server into one that
    quietly stops. The refusal says the value was empty, which the bare name
    could not.
    """
    name = transport()
    if not name:
        raise ValueError(
            "Unknown transport: '' (CPERSONA_TRANSPORT is set but empty; unset it to use "
            f"stdio, or set one of {', '.join(TRANSPORTS)})"
        )
    if name not in TRANSPORTS and name != LOCAL_SERVICE_TRANSPORT:
        raise ValueError(f"Unknown transport: {name} (expected one of {', '.join(TRANSPORTS)})")


def serves_local_user() -> bool:
    """True when this process serves the person on its own machine: the stdio
    server, or the local service that stdio clients relay to. Such a process may
    open a page in that person's browser and answers as the reserved "local"
    principal; a server reached over the network does neither."""
    return transport() in ("stdio", "local-service")


def shared_transport() -> bool:
    """True when ONE process serves SEVERAL client sessions.

    The streamable-HTTP transport runs ``stateless=True``: a single process
    answers every connected client and no session survives a request, so any
    process-level "already told them" state is shared by callers that never saw
    each other's responses (bug-251). Under stdio the process IS the session.

    Deliberately not spelled `transport() == "streamable-http"` at the call
    sites: this asks "is my process-level state shared", which happens to
    coincide with "am I serving HTTP" only because the HTTP mode is stateless.
    A sessionful HTTP mode would keep the second answer and change this one.
    """
    return transport() == "streamable-http"


def assert_embedding_mode_supported(mode: str | None = None) -> None:
    """Fail at startup on an embedding mode the client cannot act on (bug-275).

    Left unchecked, an unsupported value did not stop anything: it produced a
    failed outcome at every embed, with `attempted=False` because no request was
    ever issued, and the operator was told the endpoint was unreachable. One loud
    failure at boot is cheaper than a per-call one that has to be classified.

    Raising rather than falling back to `none`: `none` is a supported
    configuration that disables semantic recall deliberately, so silently
    substituting it would give a misconfigured server the same shape as a
    correctly configured one — the silence this whole area keeps being repaired
    for.
    """
    value = EMBEDDING_MODE if mode is None else mode
    if value not in SUPPORTED_EMBEDDING_MODES:
        raise ValueError(
            f"CPERSONA_EMBEDDING_MODE={value!r} is not supported; expected one of "
            f"{', '.join(SUPPORTED_EMBEDDING_MODES)}. Use 'none' to run without an "
            "embedding backend (recall becomes keyword/FTS-only)."
        )
