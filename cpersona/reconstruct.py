"""Reconstructive Recall — the exit (docs/RELIABLE_RECALL_2_6.md section 7).

``recall`` returns candidate rows. This returns **recall items**: units of memory
assembled from those candidates, each traceable to the canonical rows that
support it. "Reconstruct" means *select, order and assign roles* — never
compose. The server does not write a sentence it did not store, and it calls no
model: ``content`` is a quotation of a stored row.

It is a separate tool rather than a mode of ``recall``, which keeps the recall
contract untouched (invariant 6) and avoids two knobs with different meanings on
one response.

Processing is four stages, all SQL and pure functions:

1. *Candidates* — the pool the recall process produced, unchanged. Its depth is
   the section 4 knob (``top_k``), never derived from ``count``.
2. *Bundling* — cluster candidates by deterministic keys (below).
3. *Bounded relation walk* — from each item's direct candidates, through the
   entities they are declared to mention and the entity → entity relations
   declared on those, up to ``max_hops``, to the records that mention the
   entities reached. Those records become evidence inside the item, never an
   item (docs/ASSOCIATIVE_MEMORY_DESIGN.md §3). With nothing declared it is the
   identity.
4. *Structuring* — order by time and by version; where two rows on the same
   subject cannot be ordered, keep both and mark the conflict. No summarising,
   no merging of text.

Two readings of the design doc are decided here, because the draft left them
open. Both are stated in the tool description as well, so a caller does not have
to read this file to know what it got:

* **Role direction.** ``roles[].role`` names what the *referenced row is to this
  claim* — the ref is the subject, the claim is the object: the referenced
  episode *supports* this claim; the referenced newer row *supersedes* it. This
  is the only direction under which all six role words read the same way round
  (``temporal_predecessor`` only makes sense as a property of the ref), and the
  design's example was ambiguous between the two.
* **"adjacent timestamps, same source" is ONE key, not two.** Source alone
  cannot bundle: in a single-agent store ``source.id`` is constant, so a source
  key would fold the entire candidate pool into one item on every call.

Invariants this module holds (section 7, numbered as the doc numbers them):

1. Stored memories are never modified — this is a read path. The only writes are
   the recall counters ``do_recall`` already bumps.
2. No model is called. Embedding is allowed (the recall arms use it); generation
   is not. ``content`` is a quotation.
3. Determinism — same database state, same query, same bounds, same output. Ties
   are broken by a total order that is written down (``_order_key``).
4. Boundedness — nothing is scanned past the declared bounds; rows a bound
   dropped are named in ``bounds.omitted`` and a bound that was merely met in
   ``bounds.reached`` (see "What the response admits" below).
5. Explainability — every element says why it is present (``evidence[].why``,
   ``independence_reason``, ``count_policy``, ``shortfall_reason``).
6. The existing ``recall`` contract is untouched.
7. Count and breadth are decoupled — none of the breadth bounds may be derived
   from ``count``. The test is ``test_count_alone_does_not_move_the_pool``.
8. No padding — one cluster is one item. A shortfall is never filled by splitting
   a cluster, repeating a row, or promoting a fragment.
"""

from __future__ import annotations

import bisect
import logging
import math

import numpy as np

from . import associations, blocks, config, coverage, excerpts, far_seats, generation, nodes, tokens, vector
from .database import connection
from .utils import _parse_timestamp_utc, error_response, lone_surrogate_issue

logger = logging.getLogger(__name__)

# The role vocabulary is FIXED now and filled in stages, so that a reader can be
# written against the whole set before the server can derive all of it. v0
# derives the two the stored rows can justify without a relation table:
# `supersedes` (same msg_id + time order) and `supports` (episode containment).
# `corrects` / `qualifies` / `contradicts` need a source of truth the server does
# not have — an in-place update leaves no history — so they come only from a
# declared record → record relation whose predicate is the role word. Any role
# may be declared that way. A reader ignores a role it does not know.
ROLE_VOCABULARY: tuple[str, ...] = (
    "supports",
    "supersedes",
    "corrects",
    "qualifies",
    "contradicts",
    "temporal_predecessor",
)

# Stage 2 cluster keys, strongest first. The order is the tie-break for
# `independence_reason` when a cluster was formed by more than one key, and it is
# the order in which the keys are applied, so `evidence[].why` is deterministic.
CLUSTER_KEYS: tuple[str, ...] = (
    "cluster:msg_id",
    "cluster:episode",
    "cluster:adjacent",
    "cluster:relation",  # a declared record -> record relation joins its two endpoints
    "cluster:chain",  # reserved for the overflow chain; no chain exists yet, so it never fires
)

# `why` of a row a declared relation admitted: `relation:<predicate>`. A row the
# bundling joined carries it with no `hops`; a row the walk reached carries `hops`.
WHY_RELATION = "relation:"

# What the response admits about its own limits. Two different facts used to share
# one boolean (`bounds.truncated`), and on a pool that fills its depth -- every
# measured call -- it was always true, so it told a caller nothing:
#
# * `bounds.omitted` names a bound that DROPPED rows the tool held: the evidence
#   bound cut a cluster (each cut item also says how many in `claims_omitted`), or
#   the relation walk stopped at its hop limit.
# * `bounds.reached` names a bound that was MET without the tool knowing whether
#   anything lay beyond it: retrieval returned exactly as many rows as it was
#   allowed. Deeper rows may or may not exist.
#
# Both are absent when empty, and absence is not a verdict: it does not say the
# items suffice to answer, that the whole store was searched, or that the rows were
# checked for contradiction (`conflicts` sees only one narrow case).
BOUND_EVIDENCE = "max_evidence"
BOUND_HOPS = "max_hops"
BOUND_TOP_K = "top_k"

# How a quote was chosen when it was not chosen the intended way. Absent otherwise.
QUOTE_LEXICAL_ONLY = "lexical_only"  # no query embedding: nodes ranked by trigrams alone
NODES_NONE = "no_nodes"  # the record has no nodes; its cut quote is simply its start
NODES_NOT_CURRENT = "not_current"  # nodes exist but are partial or another model's

# The envelope. A search that did what it was asked says so in two integers.
#
# Every response used to restate its whole policy -- requested / effective /
# returned, both policies, the bounds it was given, the pool counts -- about 500
# characters on a call where nothing happened, against none on the recall it sits
# beside. An agent searches several times per question, so that was paid several
# times, and it is where reconstruct's search response outgrew recall's: the rows
# themselves cost the same. The rule now: state `effective_count` and
# `returned_count` always, and the rest only when the server did something other
# than what was asked or withheld something the caller could act on --
#
# * `requested_count` + `count_policy`: the count was clamped or operator-forced;
# * `requested_budget` + `budget_policy`: the budget was clamped, raised or forced;
# * `effective_budget` + `used_budget`: the budget cut something (an item or an excerpt);
# * `bounds`: a bound dropped rows, was reached, or was lowered by the library ceiling;
# * `reconstruction.excluded_without_provenance`: rows were excluded.
#
# `trace=true` returns the full audit as before, including the pool counts.
#
# 2.6.4: the same rule inside the items. On the private real-use pack's development
# questions about 9% of a response was item fields a reader does not act on --
#
# * `independence_reason` when it is "singleton", and a claim's `why` when it is
#   "seed": the values every item and claim carries unless a bundling key or a
#   relation joined it. Absent means that value, so every element still says why
#   it is present; only the default is no longer spelled out.
# * `quote_basis`: how the quoted ranges were chosen, a fact about the server.
# * `content_truncated`: `content_len` beside the quote already says it was cut.
#
# `trace=true` returns every one of them.
_ASKED = ("caller", "server_default")
_DEFAULT_INDEPENDENCE = "singleton"
_DEFAULT_WHY = "seed"

# `lite=true` (2.6.5a3): a smaller response for a question one or two records can answer.
# The budget is LITE_BUDGET unless the caller names one, the sequence is `whole`
# whatever CPERSONA_RECONSTRUCT_SEQUENCE says, and the response leaves out what a
# reader of such an answer does not act on --
#
# * `ranges`: where the quote sits in its record; `head_ref` and `expand` still lead there.
# * a lone claim that only repeats `head_ref`: its `as_of` moves onto the item. A claim
#   that says more (a `why`, `roles`, `hops`) or one of several keeps the list whole,
#   so every element still says why it is present.
# * `bounds`, `effective_budget`, `used_budget`, `reserved_omitted`: the caller chose
#   a small budget, so a cut is the expected outcome, not news.
#
# `lite: true` says the shape was chosen, and `trace=true` returns every field. On the
# private real-use pack's test questions the shape is about 11% smaller than the compact
# one at the same budget (cl100k tokens of the JSON), and LITE_BUDGET is the budget both packs' registered tests
# of `whole` were measured at (benchmarks/measurements/results-omnimemeval-lme-v1_5-whole.md).
LITE_BUDGET = 2800
_LITE_ENVELOPE = ("bounds", "effective_budget", "used_budget", "reserved_omitted")

# `mode` (2.6.8): a named answer size with a cap on the `cl100k_base` tokens of the
# whole JSON the tool returns (cpersona/tokens.py), counted after the response is
# final, notices and the boundary's own fields included. Both take the lite shape.
#
# * "lite" is `lite=true`: the whole sequence at LITE_BUDGET characters. Its cap is
#   a ceiling, not a target: lite's own budget lands under it on both benchmark packs.
# * "pro" widens the window to PRO_COUNT items and quotes as much of the whole
#   sequence as the cap holds, with no character budget unless the caller names one.
#   Only the first PRO_WHOLE_FLOOR_ITEMS items may join the floor of records shown
#   whole: on a store of short records a floor of every item spent the cap on the
#   short records of the last items (development curves of 2026-10-09).
#
# The response is the longest prefix of the sequence whose serialized form fits the
# cap, so a larger cap never removes an item or an excerpt (invariant 9 in tokens).
# Neither mode changes the response of a call that names neither.
MODE_LITE = "lite"
MODE_PRO = "pro"
#: The response with no token cap, asked for by name: what a call to the tool that named
#: no mode received until 2.7. Here it is the same as mode=None.
MODE_FULL = "full"
MODE_CAPS = {MODE_LITE: 3000, MODE_PRO: 5000}
MODE_NAMES = (*MODE_CAPS, MODE_FULL)
#: bug-988: the characters of quoted text one token of a mode's cap is taken to hold at
#: most. A prefix of the payload sequence longer than the cap times this is over the cap
#: and is neither assembled nor tokenized to learn so: under Pro the sequence is every
#: passage of every head, and the whole of it was tokenized before the cap's search
#: began. Generated prose, code, lists and Japanese measured 0.9 to 4.5 characters a
#: token as the response serializes them; text of long runs of spaces or rule lines can
#: hold more, and a response of such text is cut shorter than its cap.
MODE_CHARS_PER_TOKEN = 16
# Every call asks its candidate recall for one keyword seat (memory_handlers._do_recall):
# the row only the keyword arms found that holds the most of the question's parts. A mode
# has asked since 2.6.9; a call that names no mode asks since 2.6.12 (bug-808): on a small
# store before calibration the gate refuses a row only a keyword list ranked, even the
# one note holding an identifier searched for exactly, and the seat returns it beside the
# window without displacing any row. The recall tool never asks.
MODE_KEYWORD_SEATS = 1
# Pro also asks for two block places beyond the block arm's reservation of two
# (memory_handlers._do_recall): on development questions of a private pack of real
# agent memories, four places put more of the evidence inside Pro's cap and none
# outside it, while Lite's 3,000 tokens had no room for them. Lite asks for none.
MODE_EXTRA_BLOCK_SEATS = {MODE_PRO: 2}
# Pro also asks for eight extra keyword places (memory_handlers._do_recall) for rows only
# the keyword arms found that the gate refused on their rrf score, after every held place
# but the depth places. On development questions of the private pack, under rrf, eight
# places put 44 more evidence records inside Pro's cap than 2.6.10a2 and 3 fewer, and 10,
# 12 or 15 gained nothing measurable over eight. Where no row is keyed on rrf they hold
# nothing, so under rsf or confidence Pro's answer is unchanged. Lite asks for none: with
# one place and a 3,600-character budget it answered 317 of LongMemEval-S's 400 test
# questions against 324 (benchmarks/measurements/results-omnimemeval-lme-2_6_10.md).
MODE_EXTRA_KEYWORD_SEATS = {MODE_PRO: 8}
# Pro also asks for eight depth places (memory_handlers._do_recall): rows a deeper ranking
# of the same recall admits that the candidate depth left out, after every other held
# place. On development questions of the private pack, most evidence Pro still missed
# lay past the candidate depth, and ranking the window deeper broke the fused order; eight
# held places showed every evidence record on more Pro answers under rrf (+2.07 points
# against 2.6.10a3, 22 questions up and 1 down) and under rsf with confidence (+2.59, 39
# up and none down), against 4 places or the deeper order alone. The deeper ranking is a
# second fetch of the vector arm (the keyword arms are read once, memory_handlers
# _keyword_reads): on 100,000 records on an Intel N150, Pro's median rose from 1.20 to
# 1.36 s, about 1.13 to 1.17 times. Lite asks for none: one place gained little there
# (+0.27 and +0.70 points) for a second ranking of its own.
MODE_DEPTH_SEATS = {MODE_PRO: 8}
# Pro's held items whose record is longer than PRO_HELD_LONG_RECORD_CHARS stored
# characters keep their first passage in the fused order, and their later passages take
# their places after every other passage of the sequence (held_long_last). A held item
# quotes one or two passages: of a record of a few thousand characters that is much of
# it, of a long conversation it seldom reaches the evidence and takes the cap from the
# window's own quotes. On development questions the held places of the private pack, whose
# held records' median was about 1,950 characters, carried evidence the window did not
# show; on LongMemEval-S, whose held records' median was 11,875, they quoted no
# evidence-turn character and lowered the share of evidence-turn characters Pro quoted
# from 70.0% to 68.3%. Moving every passage of such a record last kept nearly all of the
# places' gain on the private pack (48 questions up and 3 down under rrf against 2.6.10's
# places) and raised that share to 71.7% at a limit of 6,000; 8,000 measured the same, and
# 4,000 or less lost much of the gain. But on 8 of LongMemEval-S's 400 test questions it
# left out an answer session a held place had quoted, every one longer than 6,000
# characters: the window's quotes filled the cap before the record's turn came. With the
# first passage kept in place none was left out, and on development questions the private
# pack showed every evidence record on 4.44 points more Pro answers than 2.6.12 under rrf
# (4.32 with every passage moved) and 2.59 more under rsf with confidence (the same),
# while the share on LongMemEval-S was 69.7% (2.6.12 70.0%, every passage moved 71.7%).
PRO_HELD_LONG_RECORD_CHARS = 6000
PRO_COUNT = 15
PRO_WHOLE_FLOOR_ITEMS = 10
#: error of a mode call whose smallest possible response exceeds the cap.
CAP_BELOW_MINIMUM = "cap_below_minimum"
#: The candidate recall's per-session notices. do_recall marks each as told to the
#: session when it attaches it, so every response this module returns after that
#: recall carries them (bug-436), an error included.
_NOTICES = ("advisory", "update", "suggestion", "time_cue")
#: Those of them that speak to the person about the store or the server, once a session
#: or once a day, rather than about this answer. A mode's cap does not count them: the
#: answer that happened to carry one lost an item to it, and the next one did not.
#: `time_cue` answers the call's own argument, so it is part of the answer and counted.
_SESSION_NOTICES = ("advisory", "update", "suggestion")


def _compact_item(item: dict) -> dict:
    """An item without the fields :func:`_compact` leaves to the trace (see above)."""
    out = {k: v for k, v in item.items() if k not in ("quote_basis", "content_truncated")}
    if out.get("independence_reason") == _DEFAULT_INDEPENDENCE:
        del out["independence_reason"]
    if "claims" in out:
        out["claims"] = [
            {k: v for k, v in claim.items() if not (k == "why" and v == _DEFAULT_WHY)} for claim in out["claims"]
        ]
    if "excerpts" in out:
        out["excerpts"] = [
            {k: v for k, v in x.items() if k not in ("quote_basis", "content_truncated")} for x in out["excerpts"]
        ]
    return out


def _lite_item(item: dict) -> dict:
    """An item in the lite shape (see LITE_BUDGET above), from its compact form."""
    out = {k: v for k, v in item.items() if k != "ranges"}
    claims = out.get("claims")
    if claims and len(claims) == 1 and claims[0].get("ref") == out.get("head_ref") and set(claims[0]) <= {"ref", "as_of"}:
        del out["claims"]
        if "as_of" in claims[0]:
            out["as_of"] = claims[0]["as_of"]
    return out


def _compact(response: dict, *, bound_lowered: bool = False, lite: bool = False, mode: str | None = None) -> dict:
    out = dict(response)
    count_policy, budget_policy = out["count_policy"], out["budget_policy"]
    if not count_policy["clamped"] and count_policy["source"] in _ASKED:
        del out["requested_count"], out["count_policy"]
    if not budget_policy["clamped"] and budget_policy["source"] in _ASKED:
        del out["requested_budget"], out["budget_policy"]
    budget_cut = (
        out.get("shortfall_reason") == SHORTFALL_BUDGET_EXHAUSTED
        or "reserved_omitted" in out
        or any("excerpts_omitted" in item for item in out["items"])
    )
    if not budget_cut:
        del out["effective_budget"], out["used_budget"]
    if not bound_lowered and not any(key in out["bounds"] for key in ("omitted", "reached", "effective_top_k")):
        del out["bounds"]
    excluded = out.pop("reconstruction")["excluded_without_provenance"]
    if excluded:
        out["reconstruction"] = {"excluded_without_provenance": excluded}
    out["items"] = [_compact_item(item) for item in out["items"]]
    if lite or mode:
        for key in _LITE_ENVELOPE:
            out.pop(key, None)
        out["items"] = [_lite_item(item) for item in out["items"]]
        if mode:
            out["mode"] = mode
        else:
            out["lite"] = True
    return out


# How many of a quoted record's nodes the trace lists, best first.
TRACE_NODE_ORDER = 3

# Why a response carried fewer items than the window allowed. A short return is a
# normal result, but it is never silent: section 7 requires a reason.
SHORTFALL_NO_RELEVANT_EVIDENCE = "no_relevant_evidence"
SHORTFALL_BELOW_QUALITY_THRESHOLD = "below_quality_threshold"
SHORTFALL_EXHAUSTED_CANDIDATES = "exhausted_candidates"
SHORTFALL_BUDGET_EXHAUSTED = "budget_exhausted"


def _source_field(source, key: str) -> str:
    """One field of a row's source as text; absent, null or no source at all is ''."""
    value = source.get(key) if isinstance(source, dict) else None
    return "" if value is None else str(value)


class _Candidate:
    """One recall row, normalised to the fields the four stages read.

    Rows without a `ref` are dropped before this is built: the injected profile
    row (id=-1 sentinel) and external-context echoes have no provenance handle,
    and invariant 5 requires that every element of an item can say where it came
    from.
    """

    __slots__ = (
        "ref", "kind", "row_id", "content", "timestamp", "ts", "msg_id", "source_id", "source_type", "context", "rank",
        "reserved",
    )

    def __init__(self, msg: dict, rank: int) -> None:
        ref = msg["ref"]
        kind, _, raw_id = ref.partition(":")
        self.ref = ref
        self.kind = kind
        self.row_id = int(raw_id) if raw_id.isdigit() else -1
        self.content = msg.get("content") or ""
        self.timestamp = msg.get("timestamp") or ""
        self.ts = _parse_timestamp_utc(self.timestamp)
        self.msg_id = (msg.get("id") or "").strip()
        source = msg.get("source")
        # Read as text whatever the row holds. The legacy `message` form and the
        # serde fold store a source's id and type as the caller sent them, so an
        # integer id or a null type reaches here; `.strip()` on an int, and the
        # adjacency sort comparing None or an int with a string, failed every
        # reconstruct whose candidate pool held such a row.
        self.source_id = _source_field(source, "id").strip()
        self.source_type = _source_field(source, "type")
        self.context = None  # (project, channel), hydrated from the scoped candidate rows
        # Relevance rank, 0 = most relevant. do_recall emits its ranked list
        # REVERSED (most relevant last) so that a truncated tail keeps the
        # valuable end; the caller of this module converts before constructing.
        self.rank = rank
        # A row recall admitted into a place held for the block arm, not through
        # the gate (docs/BLOCK_REACH_DESIGN.md §5). It carries no gate score, so
        # its rank is below every admitted row by construction.
        reason = msg.get("match_reason")
        self.reserved = isinstance(reason, dict) and reason.get("admission") == "reservation"


def _order_key(c: _Candidate) -> tuple:
    """The written-down total order of `claims` (invariant 3).

    Newest first, so a supersession chain reads from its current statement back.
    Then memories before episodes (a memory is a statement; an episode summary is
    context), then the relevance rank the retrieval produced, then the row id. The
    last element makes the order total: two rows cannot tie on all four.

    This orders claims; it does not choose the head. See `_head`.
    """
    return (
        1 if c.ts is None else 0,
        -c.ts.timestamp() if c.ts is not None else 0.0,
        0 if c.kind == "mem" else 1,
        c.rank,
        c.row_id,
    )


def _timeline_key(c: _Candidate) -> tuple:
    """Chronological order — oldest first, total by (kind, id)."""
    return (c.ts.timestamp() if c.ts is not None else 0.0, c.kind, c.row_id)


def _relevance_key(c: _Candidate) -> tuple:
    """Most relevant first, total by row id."""
    return (c.rank, c.kind, c.row_id)


def _message_key(c: _Candidate) -> tuple[str, str] | None:
    """bug-435: message IDs identify a record only within its stored project.

    The agent is already scoped by retrieval. Unknown context cannot establish
    identity; simultaneous visibility of two projects does not equate their IDs.
    """
    if c.kind != "mem" or not c.msg_id or c.context is None:
        return None
    return c.context[0], c.msg_id


def resolve_count(requested: int | None, *, mode: str | None = None) -> tuple[int, dict]:
    """The Reconstruction Window (section 7).

        base      = forced_count ?? requested_count ?? default_count
        effective = min(base, max_count)
        0 <= returned - reserved <= effective

    `count` is the CEILING on items returned. It is not a fill target and it is
    not a search depth. Returns `(effective, count_policy)`; the policy says
    where the base came from and whether the maximum cut it, so a caller can see
    what the server did with the request.

    `mode="pro"` defaults the window to PRO_COUNT and lets it reach PRO_COUNT
    whatever the configured maximum: its cap bounds the payload in tokens.
    """
    maximum = config.RECONSTRUCT_MAX_COUNT
    default = config.RECONSTRUCT_DEFAULT_COUNT
    if mode == MODE_PRO:
        maximum, default = max(maximum, PRO_COUNT), PRO_COUNT
    forced = config.RECONSTRUCT_FORCED_COUNT
    if forced is not None:
        base, source, reason = forced, "operator_forced", "forced_count_set"
    elif requested is not None:
        base, source, reason = requested, "caller", "count_requested"
    else:
        base, source, reason = default, "server_default", "count_omitted"
    base = max(0, int(base))
    effective = min(base, maximum)
    return effective, {"source": source, "clamped": effective < base, "reason": reason}


def _head_cap() -> int:
    """Characters one head quote may carry: the filled quote's size, or the preview tier's when filling is off."""
    return config.RECONSTRUCT_QUOTE_CHARS if config.RECONSTRUCT_QUOTE_CHARS > 0 else config.RECALL_PREVIEW_CHARS


def _head_cap_at(position: int) -> int:
    """The head quote's size for the item at ``position`` (0 is the first): the full
    size for the first ``RECONSTRUCT_FULL_QUOTES`` items, the tail size after them.
    With filling off every item takes the preview tier's size, as before."""
    if config.RECONSTRUCT_QUOTE_CHARS <= 0 or position < config.RECONSTRUCT_FULL_QUOTES:
        return _head_cap()
    return config.RECONSTRUCT_TAIL_QUOTE_CHARS


def resolve_budget(requested: int | None, count: int = 1, default: int | None = None) -> tuple[int, dict]:
    """The payload budget (section 7, "Breadth before depth").

        budget_base      = forced_budget ?? requested_budget ?? default_budget(count)
        effective_budget = min(budget_base, max_budget)

    The default is the configured default, or one preview-tier quote per item of
    the window when that is more. A caller that names a count and leaves the budget
    alone used to get at most default / preview = 8 items however many it asked for:
    a default it never set cut the breadth it did set, which is the wrong way round
    when breadth comes before depth. Only the default moves. A budget the caller or
    an operator names is taken as given, and a window of eight or fewer resolves
    exactly as before.

    Counted in characters of quoted text. A caller's request below one head quote
    is raised to it, because the first item must always fit (bug-457: the floor was
    one preview-tier excerpt, 500, while a head is cut to RECONSTRUCT_QUOTE_CHARS,
    800 by default, so a budget of 600 returned about 800 characters and, nothing
    having been cut, reported no overrun). Configured values below one preview-tier
    excerpt are refused at startup (config.validate_reconstruct_counts); one between
    that and a head quote is raised here, and budget_policy says so. Returns
    `(effective, budget_policy)`.

    ``default`` is a mode's own budget (lite's LITE_BUDGET). It stands where the
    configured default would and is the server's, not the caller's: a response that
    reports it must not say the caller asked for it. Like a named budget it is taken
    as given, never widened to the window.
    """
    maximum = config.RECONSTRUCT_MAX_BUDGET
    forced = config.RECONSTRUCT_FORCED_BUDGET
    if forced is not None:
        base, source, reason = forced, "operator_forced", "forced_budget_set"
    elif requested is not None:
        base, source, reason = requested, "caller", "budget_requested"
    elif default is not None:
        base, source, reason = default, "server_default", "budget_omitted"
    else:
        base, source, reason = config.RECONSTRUCT_DEFAULT_BUDGET, "server_default", "budget_omitted"
        heads = sum(max(_head_cap_at(position), 0) for position in range(int(count)))
        if heads > base:
            base, reason = heads, "default_fits_the_window"
    base = int(base)
    budget = min(base, maximum)
    floor = max(_head_cap(), 1)
    if budget < floor:
        budget, reason = floor, "raised_to_one_excerpt"
    return budget, {"source": source, "clamped": budget != base, "reason": reason}


class _Union:
    """Union-find over candidate indices, deterministic by construction.

    Each merge records the key that caused it, so `evidence[].why` is the key
    that first admitted a row rather than a guess made afterwards. Keys are
    applied in CLUSTER_KEYS order and candidates are visited in `_order_key`
    order, which is total — so the same database state produces the same
    clusters, the same representatives and the same `why` strings.
    """

    def __init__(self, n: int) -> None:
        self._parent = list(range(n))
        self.why: dict[int, str] = {}

    def find(self, i: int) -> int:
        while self._parent[i] != i:
            self._parent[i] = self._parent[self._parent[i]]
            i = self._parent[i]
        return i

    def union(self, a: int, b: int, key: str, why: str | None = None) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        # Lower index wins so the representative does not depend on merge order.
        hi, lo = (rb, ra) if ra < rb else (ra, rb)
        self._parent[hi] = lo
        # The row that JOINED gets the why. Both endpoints may already carry one
        # from a stronger key; first key wins, which is why CLUSTER_KEYS is
        # ordered and iterated rather than applied as a set. A declared relation
        # says which predicate joined the rows, so its why is more than its key.
        for idx in (a, b):
            self.why.setdefault(idx, why or key)


async def _read_candidates(agent_id: str, candidates: list[_Candidate]) -> dict[int, tuple[object, object]]:
    """Fill each candidate's ``context`` and return the episodes' ``[start, end]`` spans.

    Recall deliberately omits project/channel from its public row shape. They are
    nevertheless essential to distinguish simultaneous conversations. Missing rows
    stay ungroupable; a deletion between reads is not provenance. Stage 2 also
    needs an episode's span to decide containment, and the recall row carries its
    start but not its end.

    bug-496: one connection, and one read of each episode, where the context and the
    spans were two readers each opening its own connection over the same rows. Reads
    are keyed on refs retrieval already scoped to this agent: no reach is added.
    """
    spans: dict[int, tuple[object, object]] = {}
    async with connection() as db:
        for kind, table in (("mem", "memories"), ("ep", "episodes")):
            rows = [c for c in candidates if c.kind == kind and c.row_id > 0]
            by_id = {c.row_id: c for c in rows}
            ids = list(by_id)
            columns = "id, project_id, channel" + (", start_time, end_time" if kind == "ep" else "")
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                placeholders = ",".join("?" for _ in batch)
                cursor = await db.execute(_rows_by_id_statement(table, columns, placeholders), [agent_id, *batch])
                for row_id, project, channel, *times in await cursor.fetchall():
                    by_id[row_id].context = (project or "", channel or "")
                    if times:
                        spans[row_id] = (_parse_timestamp_utc(times[0] or ""), _parse_timestamp_utc(times[1] or ""))
    return spans


def bundle(
    candidates: list[_Candidate],
    spans: dict[int, tuple[object, object]],
    links: list[tuple[str, str, str]] = (),
) -> _Union:
    """Stage 2 — cluster by deterministic keys.

    These keys are the CEILING of what the server calls "the same memory".
    Semantic sameness is not judged here; nothing below looks at what a row says,
    only at the identifiers and timestamps it was stored with, and at the
    record → record relations an agent declared between them (`links`).
    """
    uf = _Union(len(candidates))

    # Match the storage identity namespace, including when retrieval spans
    # sibling projects or a project's union with the global pool.
    by_msg_id: dict[tuple[str, str], list[int]] = {}
    for i, c in enumerate(candidates):
        key = _message_key(c)
        if key is not None:
            by_msg_id.setdefault(key, []).append(i)
    for _, members in sorted(by_msg_id.items()):
        for other in members[1:]:
            uf.union(members[0], other, "cluster:msg_id")

    # cluster:episode — a memory whose timestamp falls inside a candidate
    # episode's span is evidence the episode covers. Only episodes in the pool
    # bundle: an episode that retrieval did not surface is not reach this tool
    # may add (invariant 4).
    episodes = [(i, c) for i, c in enumerate(candidates) if c.kind == "ep"]
    memories = [(i, c) for i, c in enumerate(candidates) if c.kind == "mem"]
    for ep_i, ep in episodes:
        start, end = spans.get(ep.row_id, (None, None))
        if start is None or end is None:
            continue
        for mem_i, mem in memories:
            if mem.context is not None and mem.context == ep.context and mem.ts is not None and start <= mem.ts <= end:
                uf.union(ep_i, mem_i, "cluster:episode")

    # cluster:adjacent — the same source, close in time, is one conversational
    # moment. Source alone is NOT a key; see the module docstring.
    window = config.RECONSTRUCT_ADJACENCY_SECONDS
    if window > 0:
        by_source: dict[tuple, list[int]] = {}
        for i, c in enumerate(candidates):
            if c.source_id and c.ts is not None and c.context is not None:
                key = (c.source_type, c.source_id, c.context)
                by_source.setdefault(key, []).append(i)
        for _, members in sorted(by_source.items()):
            ordered = sorted(members, key=lambda i: _timeline_key(candidates[i]))
            # Bound the whole burst, not just each gap: a chain of short gaps
            # must not turn hours of conversation into one recall item.
            anchor = ordered[0]
            for right in ordered[1:]:
                gap = candidates[right].ts.timestamp() - candidates[anchor].ts.timestamp()
                if gap <= window:
                    uf.union(anchor, right, "cluster:adjacent")
                else:
                    anchor = right

    # cluster:relation — a declared record -> record relation joins its endpoints
    # when both are candidates. Sharing a mentioned ENTITY does not: every record
    # that mentions the project's name would fold into one item.
    index = {c.ref: i for i, c in enumerate(candidates)}
    for subject, predicate, obj in links:
        if subject in index and obj in index:
            uf.union(index[subject], index[obj], "cluster:relation", WHY_RELATION + predicate)

    # cluster:chain — reserved. An overflow chain is the natural evidence cluster
    # for a record split across nodes, and it plugs in here with no change to the
    # contract. There is no chain column in this schema, so the key is declared
    # and never fires.

    return uf


def walk(
    clusters: list[list[int]],
    candidates: list[_Candidate],
    graph: associations.WalkGraph | None,
    max_hops: int,
) -> tuple[list[list[tuple[str, str, int]]], list[set[str]]]:
    """Stage 3 — the bounded relation walk. A pure function of the pool and the graph.

    For each cluster, in the order given (item order): start from the entities
    its candidates are declared to mention, follow entity → entity relations in
    either direction up to `max_hops`, and collect the records that mention an
    entity reached through at least one relation. Sharing an entity with a
    candidate is not a reason to be evidence; a declared relation is. Returns, per
    cluster, `(ref, why, hops)` in the written order -- fewer hops first, then the
    more recently declared relation, then the lower record id -- and, per cluster,
    the bounds that cut it: `max_hops` when a relation was left unfollowed at the
    hop bound or at one of the loader's bounds (`associations.NEIGHBOURHOOD_MAX_ENTITIES`,
    `associations.NEIGHBOURHOOD_MAX_RELATIONS`),
    `max_evidence` when a reached entity had more records than the
    graph read held (see `associations.walk_graph`).

    A reached record is never an item and never repeated: one already in the
    candidate pool is left where retrieval put it, and one an earlier item
    reached is not added to a later one.
    """
    reached_by_cluster: list[list[tuple[str, str, int]]] = [[] for _ in clusters]
    cuts: list[set[str]] = [set() for _ in clusters]
    if graph is None or not graph.mentions:
        return reached_by_cluster, cuts
    pool = {c.ref for c in candidates}
    taken: set[str] = set()
    for position, members in enumerate(clusters):
        distance: dict[int, int] = {}
        via: dict[int, tuple[int, str]] = {}  # entity -> (recency, predicate) of the edge that reached it
        for i in members:
            for entity in graph.mentions.get(candidates[i].ref, ()):
                distance[entity] = 0
        frontier = sorted(distance)
        for hop in range(1, max_hops + 1):
            step: dict[int, tuple[int, str]] = {}
            for entity in frontier:
                for recency, _, other, predicate in graph.adjacency.get(entity, ()):
                    if other not in distance and (other not in step or recency < step[other][0]):
                        step[other] = (recency, predicate)
            for other, edge in step.items():
                distance[other] = hop
                via[other] = edge
            frontier = sorted(step)
        if any(other not in distance for entity in frontier for _, _, other, _ in graph.adjacency.get(entity, ())):
            cuts[position].add(BOUND_HOPS)
        # An entity the loader did not expand, stepped onto within the hop bound: one
        # of the loader's bounds cut the walk here, and a relation went unfollowed.
        if any(entity in graph.unexpanded for entity in distance):
            cuts[position].add(BOUND_HOPS)
        best: dict[str, tuple] = {}
        for entity, hops in distance.items():
            if hops == 0:
                continue
            if entity in graph.records_cut:
                cuts[position].add(BOUND_EVIDENCE)
            recency, predicate = via[entity]
            for ref in graph.records.get(entity, ()):
                if ref in pool or ref in taken:
                    continue
                kind, _, raw = ref.partition(":")
                key = (hops, recency, int(raw), kind, predicate)
                if ref not in best or key < best[ref]:
                    best[ref] = key
        ordered = sorted(best.items(), key=lambda kv: kv[1])
        reached_by_cluster[position] = [(ref, WHY_RELATION + key[4], key[0]) for ref, key in ordered]
        taken.update(best)
    return reached_by_cluster, cuts


def _roles_for(
    claim: _Candidate, members: list[_Candidate], spans: dict, links: list[tuple[str, str, str]] = ()
) -> list[dict]:
    """The roles of one claim: derived from stored rows, then declared.

    `roles[].role` names what the referenced row is TO this claim (the ref is the
    subject) — see the module docstring. A declared record -> record relation whose
    predicate is a role word says the same thing in the same direction: its subject
    is the ref, its object is the claim.
    """
    roles: list[dict] = []

    # supersedes: the next NEWER row carrying the same message id. Pointing at
    # the immediate successor rather than the newest makes the chain readable one
    # hop at a time, and is what makes a three-version record legible as two
    # edges instead of two claims pointing at the same head.
    identity = _message_key(claim)
    if identity is not None and claim.ts is not None:
        newer = [
            m
            for m in members
            if m.ref != claim.ref and _message_key(m) == identity and m.ts is not None and m.ts > claim.ts
        ]
        if newer:
            successor = min(newer, key=lambda m: (m.ts.timestamp(), m.row_id))
            roles.append({"ref": successor.ref, "role": "supersedes"})

    # supports: a candidate episode whose span contains this memory's timestamp.
    if claim.kind == "mem" and claim.ts is not None:
        for m in members:
            if m.kind != "ep":
                continue
            start, end = spans.get(m.row_id, (None, None))
            if (claim.context is not None and claim.context == m.context
                    and start is not None and end is not None and start <= claim.ts <= end):
                roles.append({"ref": m.ref, "role": "supports"})

    retained = {m.ref for m in members}
    for subject, predicate, obj in links:
        if obj == claim.ref and subject in retained and predicate in ROLE_VOCABULARY:
            role = {"ref": subject, "role": predicate}
            if role not in roles:
                roles.append(role)

    return roles


def _key_of(why: str | None) -> str | None:
    """The cluster key a bundled row's `why` names."""
    if why is not None and why.startswith(WHY_RELATION):
        return "cluster:relation"
    return why


def _conflicts(members: list[_Candidate]) -> list[dict]:
    """Two rows the keys cannot order, shown inside the one item (invariant 8).

    v0 recognises exactly one conflict it can prove from stored fields: rows that
    share a message id AND a timestamp, so version order cannot separate them.
    Disagreement of meaning is not judged here — that needs a model, and this
    path calls none.
    """
    groups: dict[tuple[tuple[str, str], float], list[str]] = {}
    for m in members:
        identity = _message_key(m)
        if identity is not None and m.ts is not None:
            groups.setdefault((identity, m.ts.timestamp()), []).append(m.ref)
    out = []
    for ((project, msg_id), _), refs in sorted(groups.items()):
        if len(refs) > 1:
            out.append({"refs": sorted(refs), "reason": "same_msg_id_same_timestamp", "msg_id": msg_id})
    return out


def _head(members: list[_Candidate]) -> _Candidate:
    """The claim an item quotes.

    A cluster is either versions of one record or distinct rows that belong
    together (one conversational burst, one episode). Newest is only meaningful
    for the first: the latest version is the current statement. Among distinct
    rows, the newest is merely the last thing said, so the head is the row the
    retrieval ranked highest. Both rules compose: take the most relevant row, then,
    if newer versions of that same record are in the cluster, its latest version.
    """
    lead = min(members, key=_relevance_key)
    identity = _message_key(lead)
    if identity is None or lead.ts is None:
        return lead
    versions = [m for m in members if _message_key(m) == identity and m.ts is not None]
    return min(versions, key=_order_key)


def structure(
    members: list[_Candidate],
    why: dict[str, str],
    spans: dict,
    max_evidence: int,
    reached: list[tuple[_Candidate, str, int]] = (),
    links: list[tuple[str, str, str]] = (),
) -> tuple[dict, int]:
    """Stage 4 — one cluster becomes one recall item.

    Ordered by time and by version; conflicting rows are kept and marked. Nothing
    is summarised and no text is merged: `content` is the head claim verbatim, and
    `head_ref` names it. `reached` are the rows the walk added, in its written
    order; they are evidence, never the head.
    """
    head = _head(members)
    # Every emitted claim and role target is a retained row. A cut keeps the
    # head, then the most relevant of the rest, then what the walk reached in the
    # walk's order; age decides nothing about what survives.
    walked = [row for row, _, _ in reached]
    dropped = max(0, len(members) + len(walked) - max_evidence)
    others = sorted((m for m in members if m is not head), key=_relevance_key)
    retained = {id(m) for m in [head, *others, *walked][:max_evidence]}
    ordered = sorted((m for m in [*members, *walked] if id(m) in retained), key=_order_key)
    walk_why = {row.ref: (label, hops) for row, label, hops in reached}

    # One entry per retained row carries everything the item says about that row:
    # when it holds, why it is here, and how it relates to the others. The earlier
    # shape repeated each ref in parallel `timeline` and `evidence` arrays, which
    # for a one-row item cost more characters than the refs and reasons it carried;
    # a chronological view is `as_of` sorted, and `why` is the evidence. An empty
    # `roles` is omitted rather than sent as [].
    claims = []
    for m in ordered:
        claim: dict = {"ref": m.ref, "as_of": m.timestamp, "why": why.get(m.ref, "seed")}
        if m.ref in walk_why:
            claim["why"], claim["hops"] = walk_why[m.ref]
        roles = _roles_for(m, ordered, spans, links)
        if roles:
            claim["roles"] = roles
        claims.append(claim)

    # The strongest key that formed this cluster answers "why is this a separate
    # item"; a row nothing linked to is independent because nothing claimed it.
    # What the walk reached did not form the cluster and is not counted.
    present = {_key_of(why.get(m.ref)) for m in members} - {None, "seed"}
    independence = next((k for k in CLUSTER_KEYS if k in present), "singleton")

    item: dict = {
        "content": head.content,
        "head_ref": head.ref,
        "claims": claims,
        "independence_reason": independence,
    }
    conflicts = _conflicts(ordered)
    if conflicts:
        item["conflicts"] = conflicts
    if dropped:
        item["claims_omitted"] = dropped
    return item, dropped


# ------------------------------------------------------------------------------------
# Quoting: which part of a claim's record the item carries
# ------------------------------------------------------------------------------------
#
# A claim is quoted from the node of its record that best matches the query when
# the record has a current node set (docs/OVERFLOW_TREE_DESIGN.md section 6), and
# from the start of the record otherwise, as before. Nodes are read only here, after
# retrieval, bundling and item order are settled, so they cannot change which items
# come back or in what order (tree invariant 1).
#
# Within one record, nodes are ranked twice -- by cosine to the query embedding and
# by how many of the query's character trigrams they contain, the unit the keyword
# index matches on -- and the two ranks are fused the way recall fuses its arms
# (reciprocal rank, CPERSONA_RRF_K). Equal values share a rank, so a query with no
# literal match leaves the choice to the embedding rather than to node order. Ties
# go to the earlier node. No score is reported: it is not calibrated across
# records, models or corpora.


def _trigrams(text: str) -> set[str]:
    folded = text.lower()
    if len(folded) < 3:
        return {folded} if folded else set()
    return {folded[i : i + 3] for i in range(len(folded) - 2)}


def _shared_ranks(values: list[float]) -> list[int]:
    """Rank by value, highest first; equal values share a rank (0 = best)."""
    distinct = sorted(set(values), reverse=True)
    position = {v: i for i, v in enumerate(distinct)}
    return [position[v] for v in values]


def rank_nodes(text: str, node_rows: list[tuple], query_vec, query_grams: set[str]) -> list[tuple]:
    """The nodes of `text`, best match first. `node_rows` are (index, start, end, blob) in order."""
    lexical = [float(len(query_grams & _trigrams(text[start:end]))) for _, start, end, _ in node_rows]
    ranks = [_shared_ranks(lexical)]
    if query_vec is not None:
        cosines = []
        for _, _, _, blob in node_rows:
            vec = np.frombuffer(blob, dtype=np.float32)
            if vec.shape != query_vec.shape:
                cosines = None
                break
            norm = float(np.linalg.norm(vec)) * float(np.linalg.norm(query_vec))
            cosines.append(float(vec @ query_vec) / norm if norm else 0.0)
        if cosines is not None:
            ranks.append(_shared_ranks(cosines))
    k = config.RRF_K
    fused = [sum(1.0 / (k + 1 + r[i]) for r in ranks) for i in range(len(node_rows))]
    order = sorted(range(len(node_rows)), key=lambda i: (-fused[i], node_rows[i][0]))
    return [node_rows[i] for i in order]


def rank_blocks(
    text: str, block_rows: list[tuple], query_bits: bytes | None, query_grams: set[str],
    query_vec=None,
) -> list[tuple]:
    """The blocks of ``text``, best match first. ``block_rows`` are
    (index, start, end, bits[, vector]) in order; ``vector`` is the block's stored
    int8 vector, or None.

    The same two-list fusion the node path uses: shared words, and closeness to
    the query vector. Closeness is the cosine of the stored int8 vectors when the
    query vector is given and every block has one of its width (2.6.4), and
    otherwise the Hamming distance of the bits, which is what a block had before
    its vector was stored. All or nothing, as for the block arm's re-rank: a cosine
    and a Hamming distance cannot share one order. The int8 vector keeps the
    magnitude of each dimension that the sign bit throws away; on the private
    real-use pack's development questions it put the block holding the evidence
    inside the quote more often. Equal values share a rank, so a query with no
    literal match leaves the choice to the vector rather than to block order; ties
    go to the earlier block. No score is reported — neither distance is calibrated
    across records or models.
    """
    lexical = [float(len(query_grams & _trigrams(text[row[1]:row[2]]))) for row in block_rows]
    ranks = [_shared_ranks(lexical)]
    cosines = _int8_cosines(block_rows, query_vec)
    if cosines is not None:
        ranks.append(_shared_ranks(cosines))
    elif query_bits is not None:
        width = len(query_bits)
        usable = all(row[3] is not None and len(row[3]) == width for row in block_rows)
        if usable and block_rows:
            distances = blocks.hamming_distances([row[3] for row in block_rows], query_bits)
            # Ranked highest-first like the others, so a nearer block sorts first.
            ranks.append(_shared_ranks([-float(d) for d in distances]))
    k = config.RRF_K
    fused = [sum(1.0 / (k + 1 + r[i]) for r in ranks) for i in range(len(block_rows))]
    order = sorted(range(len(block_rows)), key=lambda i: (-fused[i], block_rows[i][0]))
    return [block_rows[i] for i in order]


def _int8_cosines(block_rows: list[tuple], query_vec) -> list[float] | None:
    """The cosine of each block's stored int8 vector with ``query_vec``, or None
    when the query vector is missing or any block has no vector of its width."""
    if query_vec is None or not block_rows:
        return None
    query = np.asarray(query_vec, dtype=np.float32)
    width = int(query.shape[-1])
    stored = [row[4] if len(row) > 4 else None for row in block_rows]
    if any(v is None or len(v) != width for v in stored):
        return None
    matrix = np.frombuffer(b"".join(stored), dtype=np.int8).reshape(len(stored), width).astype(np.float32)
    norms = np.linalg.norm(matrix, axis=1) * float(np.linalg.norm(query))
    with np.errstate(divide="ignore", invalid="ignore"):
        cosines = np.where(norms > 0, (matrix @ query) / norms, 0.0)
    return [float(c) for c in cosines]


def _rows_by_id_statement(table: str, columns: str, marks: str) -> str:
    """One agent's rows of ``table`` among the ids ``marks`` binds, read by primary key.

    `+agent_id`: the unary plus keeps the planner from constraining an index that
    leads with agent_id by this term, so the ids stay the access path (bug-1035).
    Without it, and with no table statistics (nothing in this package runs ANALYZE),
    four or more ids are answered by walking every row of the agent through such an
    index. For a read of the stored text that index is idx_memories_dedup_content,
    which holds the text itself, so each statement read every text the agent has
    stored to return a handful. Measured for twenty ids of one agent: 8.65 ms at
    10,000 memories and 43.24 ms at 50,000 under SQLite 3.53.1, and 91.92 ms at
    9,923 under SQLite 3.40.1, against 0.02 to 0.08 ms by key. The lost-embedding
    probe in vector.py carries the same plus for the same reason (bug-417).
    """
    return f"SELECT {columns} FROM {table} WHERE +agent_id = ? AND id IN ({marks})"


async def _current_sets(
    agent_id: str, node_claims: list[_Candidate], block_claims: list[_Candidate]
) -> tuple[dict[str, tuple[str, list[tuple]]], set[str], dict[str, tuple[str, list[tuple]]]]:
    """The current node sets of ``node_claims`` and block sets of ``block_claims``.

    Returns ``(node_sets, not_current, block_sets)``: ``ref -> (stored text, rows)``
    for each record whose set is current, and the refs whose record has nodes that are
    not. Current is the rule the builders, the sweep and the health checks apply --
    ``nodes.node_set_is_current`` and ``blocks.block_set_is_current`` -- so the reader
    cannot hold a set to a test they do not (bug-479). Anything else is quoted the way
    a record without that set is.

    One connection, and each record's text read once for both kinds of set (bug-479,
    bug-496: the two readers each opened a connection and read the same texts). Reads
    are keyed on refs retrieval already scoped to this agent.

    A record read only for its block set reads its node ends, never its node
    embeddings: block currency needs where the nodes end, and only a claim in
    ``node_claims`` is quoted from the vectors (bug-495).
    """
    # Judged by the backend as it is now, as the builders that stamp these sets judge
    # it (bug-461): a backend redeployed under the same URL with another model of the
    # same width otherwise leaves the old model's sets reading as current to every
    # read that no write happened to follow. Bounded by the refresh interval.
    await generation.refresh()
    node_keys = generation.node_keys()
    block_keys = generation.block_keys()
    node_sets: dict[str, tuple[str, list[tuple]]] = {}
    not_current: set[str] = set()
    block_sets: dict[str, tuple[str, list[tuple]]] = {}
    async with connection() as db:
        for kind, (table, column) in nodes.PARENT_TEXT.items():
            node_ids = {c.row_id for c in node_claims if c.kind == kind and c.row_id > 0}
            block_ids = {c.row_id for c in block_claims if c.kind == kind and c.row_id > 0}
            ids = sorted(node_ids | block_ids)
            for offset in range(0, len(ids), 500):
                batch = ids[offset : offset + 500]
                marks = ",".join("?" for _ in batch)
                texts = dict(
                    await db.execute_fetchall(
                        _rows_by_id_statement(table, f"id, {column}", marks), [agent_id, *batch]
                    )
                )
                ends: dict[int, list[int]] = {}
                with_vectors = [i for i in batch if i in node_ids]
                if with_vectors:
                    vector_marks = ",".join("?" for _ in with_vectors)
                    for parent_id, index, start, end, blob, model in await db.execute_fetchall(
                        "SELECT parent_id, node_index, start_char, end_char, embedding, embedding_model "
                        f"FROM record_nodes WHERE parent_kind = ? AND parent_id IN ({vector_marks}) "
                        "ORDER BY parent_id, node_index",
                        [kind, *with_vectors],
                    ):
                        ends.setdefault(parent_id, []).append((index, start, end, blob, model))
                ends_only = [i for i in batch if i in block_ids and i not in node_ids]
                if ends_only:
                    ends_marks = ",".join("?" for _ in ends_only)
                    for parent_id, end in await db.execute_fetchall(
                        "SELECT parent_id, end_char FROM record_nodes WHERE parent_kind = ? "
                        f"AND parent_id IN ({ends_marks}) ORDER BY parent_id, node_index",
                        [kind, *ends_only],
                    ):
                        ends.setdefault(parent_id, []).append((None, None, end, None, None))
                for parent_id, group in ends.items():
                    text = texts.get(parent_id)
                    if text is None or parent_id not in node_ids:
                        continue
                    spans = [(g[1], g[2], g[3] is not None, g[4]) for g in group]
                    if nodes.node_set_is_current(spans, len(text), node_keys):
                        node_sets[f"{kind}:{parent_id}"] = (text, [g[:4] for g in group])
                    else:
                        not_current.add(f"{kind}:{parent_id}")
                wanted = [i for i in batch if i in block_ids]
                if not wanted:
                    continue
                block_marks = ",".join("?" for _ in wanted)
                grouped: dict[int, list] = {}
                for parent_id, index, start, end, bits, vector_i8, model in await db.execute_fetchall(
                    "SELECT b.parent_id, b.block_index, b.start_char, b.end_char, b.embedding_bits, "
                    "v.embedding_i8, b.embedding_model FROM record_blocks b "
                    "LEFT JOIN record_block_vectors v ON v.parent_kind = b.parent_kind "
                    "AND v.parent_id = b.parent_id AND v.block_index = b.block_index "
                    f"WHERE b.parent_kind = ? AND b.parent_id IN ({block_marks}) "
                    "ORDER BY b.parent_id, b.block_index",
                    [kind, *wanted],
                ):
                    grouped.setdefault(parent_id, []).append(
                        (index, start, end, bits, vector_i8 is not None, model, vector_i8)
                    )
                for parent_id, group in grouped.items():
                    text = texts.get(parent_id)
                    if text is None:
                        continue
                    node_ends = [g[2] for g in ends.get(parent_id, [])]
                    rows = [(g[1], g[2], g[4], g[5]) for g in group]
                    if blocks.block_set_is_current(rows, len(text), block_keys, node_ends):
                        block_sets[f"{kind}:{parent_id}"] = (text, [(*g[:4], g[6]) for g in group])
    return node_sets, not_current, block_sets


async def _current_node_sets(agent_id: str, claims: list[_Candidate]):
    """`(node_sets, not_current)` for ``claims`` (see :func:`_current_sets`)."""
    node_sets, not_current, _ = await _current_sets(agent_id, claims, [])
    return node_sets, not_current


async def _current_block_sets(agent_id: str, claims: list[_Candidate]) -> dict[str, tuple[str, list[tuple]]]:
    """``ref -> (stored text, blocks)`` for the claims with a current block set
    (docs/BLOCK_REACH_DESIGN.md §6; see :func:`_current_sets`)."""
    return (await _current_sets(agent_id, [], claims))[2]


async def _query_vector(query: str):
    client = vector._embedding_client
    if client is None or not query:
        return None
    try:
        vectors = await client.embed([query])
    except Exception:  # an excerpt choice is not worth failing the read over
        return None
    if not vectors:
        return None
    return np.asarray(vectors[0], dtype=np.float32)


def _block_quote(claim: _Candidate, entry: tuple, query_bits, query_grams: set[str], query_vec=None) -> dict:
    """The quoted text for one claim, at block granularity (§4.3, invariant 9).

    A block is a clause, which is small enough to be read and small enough to
    say the opposite of its record. So what is quoted is not the block but the
    contiguous range that governs it: the sentence it sits in, and a neighbour
    that qualifies it. Where the rule wanted more than the context limit allows,
    the quote carries `context_incomplete` and an `expand` that names the block
    range it was reaching for — it is a passage to read further from, not
    complete evidence.

    The expand carries the revision of the text these offsets were measured in.
    The triggers drop a record's blocks when its text changes, but the rebuild
    brings the same indices back over the new text, so the revision is what
    refuses a rewritten record rather than serving it under the old range.
    """
    text, block_rows = entry
    ranked = rank_blocks(text, block_rows, query_bits, query_grams, query_vec)
    index = ranked[0][0]
    spans = [(row[1], row[2]) for row in block_rows]
    start, end, complete = blocks.context_range(text, spans, index)
    quote: dict = {
        "content": text[start:end],
        "block": {"index": index, "of": len(block_rows), "span": [start, end]},
    }
    if not complete:
        first = next(i for i, (s, e) in enumerate(spans) if s == start)
        last = next(i for i, (s, e) in enumerate(spans) if e == end)
        wanted = [max(0, first - 1), min(len(spans) - 1, last + 1)]
        quote["context_incomplete"] = True
        quote["expand"] = {
            "ref": claim.ref,
            "block": wanted,
            "revision": blocks.text_revision(text),
        }
    return quote


def _quote(
    claim: _Candidate, node_sets: dict, query_vec, query_grams: set[str], cap: int,
    not_current: frozenset[str] | set[str] = frozenset(),
    node_orders: dict[str, list[int]] | None = None,
    block_sets: dict | None = None,
    query_bits: bytes | None = None,
) -> dict:
    """The quoted text for one claim, cut as the preview tier cuts.

    A record with a current block set is quoted at block granularity; one with a
    current node set and no blocks is quoted from its best node, as before; one
    with neither is quoted from its start. A quote that is cut and did not come
    from a node is only the record's start, not the part that matched;
    `node_unavailable` says so and why. A record quoted whole needs no such
    note, whether or not it has nodes.
    """
    block_entry = (block_sets or {}).get(claim.ref)
    if block_entry is not None:
        quote = _block_quote(claim, block_entry, query_bits, query_grams, query_vec)
        content = quote["content"]
        if cap > 0 and len(content) > cap:
            quote["content_len"] = len(content)
            quote["content"] = content[:cap]
            quote["content_truncated"] = True
            span_start, span_end = quote["block"]["span"]
            quote["block"]["span"] = [span_start, span_start + cap]
            # Cut, so what is shown is a prefix of the context rather than the
            # context: the same treatment a cut node gets, and the same reason.
            quote["context_incomplete"] = True
            # bug-466: the shown text starts at the governing range's first block, so
            # the range is what expand names -- the best block alone did not return
            # the rest of what was cut. The same [first, last] form the incomplete
            # path gives, which get_contents takes.
            starts = [row[1] for row in block_entry[1]]
            ends = [row[2] for row in block_entry[1]]
            quote.setdefault(
                "expand",
                {
                    "ref": claim.ref,
                    "block": [starts.index(span_start), ends.index(span_end)],
                    "revision": blocks.text_revision(block_entry[0]),
                },
            )
        return quote
    entry = node_sets.get(claim.ref)
    if entry is None:
        quote: dict = {"content": claim.content}
    else:
        text, node_rows = entry
        ranked = rank_nodes(text, node_rows, query_vec, query_grams)
        index, start, end, _ = ranked[0]
        if node_orders is not None:
            node_orders[claim.ref] = [row[0] for row in ranked[:TRACE_NODE_ORDER]]
        quote = {"content": text[start:end], "node": {"index": index, "of": len(node_rows), "span": [start, end]}}
    content = quote["content"]
    if cap > 0 and len(content) > cap:
        quote["content_len"] = len(content)
        quote["content"] = content[:cap]
        quote["content_truncated"] = True
        if "node" in quote:
            start = quote["node"]["span"][0]
            quote["node"]["span"] = [start, start + cap]
            # The quote is the start of a node several times its length. Reading the
            # rest of that node is the cheapest next step, so it is handed over as the
            # argument get_contents takes, rather than left to be assembled from `node`.
            # bug-831: with the revision of the text the node was cut from. A rewrite
            # drops the record's nodes, but the rebuild brings the same indices back
            # over different characters, so the index alone cannot refuse it.
            quote["expand"] = {
                "ref": claim.ref,
                "node": quote["node"]["index"],
                "revision": blocks.text_revision(text),
            }
        else:
            quote["node_unavailable"] = NODES_NOT_CURRENT if claim.ref in not_current else NODES_NONE
    return quote


def _stored_text(claim: _Candidate) -> str:
    """The record's text as stored, so a range into it is one get_contents can serve.

    bug-456: an episode quoted without a block set was measured in recall's display
    string, and every range and expand span landed 10 characters right of the text
    they named. The label rule is excerpts.stored_text, which the recall excerpt uses too.
    """
    return excerpts.stored_text(claim.ref, claim.content)


def _span_expand(ref: str, text: str, start: int, end: int) -> dict:
    """The expand of a raw character span of `text`, carrying the revision of that text.

    Unlike a block or node range, nothing invalidates a raw span when its record is
    rewritten: get_contents checks a revision only when one is given, and without it the
    same offsets would serve a passage of the new text the record never said here.
    """
    return {"ref": ref, "span": [start, end], "revision": blocks.text_revision(text)}


def _filled_quote(
    claim: _Candidate, block_entry: tuple | None, query_bits, query_grams: set[str], cap: int, query_vec=None
) -> dict:
    """An item's head quote: the parts of its record that matched, filled to `cap` (2.6).

    The passages are chosen by `excerpts.select`, the rule the recall excerpt uses, so a
    head quote and a recall excerpt of the same record for the same query are the same
    passages (bug-480: the two carried their own copies, and they had diverged). With a
    current block set (read only while block retrieval is on) the blocks are ranked
    lexically, and by their bits when the query vector has their width; without one the
    record is divided at read time and ranked by shared words. A record no longer than
    the cap is quoted whole, and one that divides into a single block from its start.

    `quote_basis` says which of those it was and `ranges` gives the quoted spans in the
    record's text, in text order; the spans are joined by `excerpts.SEPARATOR`.
    """
    text = block_entry[0] if block_entry is not None else _stored_text(claim)
    if len(text) <= cap:
        return {"content": text, "quote_basis": "whole", "ranges": [[0, len(text)]]}
    basis, ranges, severed, ranked, spans = excerpts.select(
        text, block_entry[1] if block_entry is not None else None, query_bits, query_grams, cap, query_vec
    )
    quote: dict = {"content_len": len(text), "content_truncated": True}
    if basis == "start":
        return {**quote, "content": text[:cap], "quote_basis": "start", "ranges": [[0, cap]],
                "expand": _span_expand(claim.ref, text, 0, len(text))}
    quote.update(content=excerpts.SEPARATOR.join(text[s:e] for s, e in ranges), quote_basis=basis,
                 ranges=[[s, e] for s, e in ranges])
    if severed:
        # The best passage alone was longer than the cap: what is shown is its start.
        start = ranges[0][0]
        end = blocks.context_range(text, spans, ranked[0][0])[1]
        quote["context_incomplete"] = True
        quote["expand"] = _span_expand(claim.ref, text, start, end)
    return quote


def allocate(entries: list[tuple[dict, dict, list[dict]]], budget: int) -> tuple[list[dict], int, bool]:
    """Section 7's one fixed sequence, cut to the budget.

    `entries` are (item, head quote, other quotes most relevant first), in item
    order. The sequence is every head in item order, then each item's first
    remaining excerpt in item order, then each item's second, and so on. The
    response carries the longest prefix of it that fits `budget`: an item whose
    head falls outside is not returned, and an excerpt outside is omitted while its
    claim and ref stay. Because the budget only chooses the prefix length, raising it
    alone never removes an item or an excerpt (invariant 9).

    The first head is always admitted. A budget is never below one head quote
    (resolve_budget, bug-457), so it fits; with the preview tier disabled and
    filling off, the first item is still returned whole rather than returning nothing.

    Returns (items, used characters, whether a head was cut).
    """
    used = 0
    heads = 0
    for position, (_, head, _) in enumerate(entries):
        cost = len(head["content"])
        if position and used + cost > budget:
            break
        used += cost
        heads += 1
    admitted = entries[:heads]
    taken = [0] * heads
    stopped = heads < len(entries)
    rounds = max((len(others) for _, _, others in admitted), default=0)
    for r in range(rounds):
        if stopped:
            break
        for i, (_, _, others) in enumerate(admitted):
            if r >= len(others):
                continue
            cost = len(others[r]["content"])
            if used + cost > budget:
                stopped = True
                break
            used += cost
            taken[i] += 1
    items = []
    for (item, head, others), n in zip(admitted, taken):
        item = dict(item)
        item["content"] = head["content"]
        # An allowlist, so a key a quote grows does not reach the response by
        # accident — and does not fail to reach it by accident either: `block`
        # and `context_incomplete` are here because a reader that cannot see
        # them cannot tell a complete quotation from a severed one.
        for key in (
            "content_len",
            "content_truncated",
            "node",
            "node_unavailable",
            "expand",
            "block",
            "context_incomplete",
            "quote_basis",
            "ranges",
        ):
            if key in head:
                item[key] = head[key]
        # Both are omitted when empty: no excerpts carried, none withheld.
        if n:
            item["excerpts"] = others[:n]
        omitted = len(others) - n
        if omitted:
            item["excerpts_omitted"] = omitted
        items.append(item)
    return items, used, heads < len(entries)


#: config.RECONSTRUCT_SEQUENCE value for the payload sequence ordered across records.
SEQUENCE_EVIDENCE = "evidence"
#: The same order behind a floor of the records shown whole: every short head record first.
SEQUENCE_WHOLE = "whole"


def returned_walk_cuts(walk_cuts: list[set], positions: list[int], returned: int) -> set:
    """The walk's cuts inside the items returned. ``positions`` say which chosen item each
    quoted entry is: under the evidence sequence a returned item need not be one of the
    first, so the cuts are read by position, not by a prefix."""
    return set().union(*(walk_cuts[p] for p in positions[:returned]))


#: bug-972: the blocks the context walks of one record may span, per block of the record,
#: before they stop; the walk that reaches that total still runs. A walk spans at most the
#: blocks within the context limit, and those of a record of short lines that ended no
#: sentence each spanned hundreds. On generated records of prose, code, lists, short lines
#: and notes mixing them, the walks the loop still runs spanned about one block per block,
#: and at most about 11 where qualifiers led the sentences; past the bound the blocks
#: ranked after give no passage. excerpts.fill_ranges bounds its walks by the same factor
#: (bug-1031).
PASSAGE_WALK_FACTOR = 16


def record_passages(
    claim: _Candidate, block_entry: tuple | None, query_bits, query_grams: set[str], query_vec, cap: int,
    divide_short: bool = False,
) -> tuple[str, str, list[tuple]]:
    """The candidate passages of one head record, best first inside the record (2.6.5a1).

    Returns ``(text, basis, passages)``. A passage is ``(start, end, cosine, cut_from)``:
    a block's governing range (``blocks.context_range``), ranked as a head quote ranks
    them (``rank_blocks``, the stored block set when there is one, otherwise the text
    divided at read time), a range overlapping a better one skipped. ``cosine`` is the
    int8 cosine of the block that produced it, or None. A range longer than ``cap`` is
    cut to its first ``cap`` characters and ``cut_from`` names the end it was cut from.
    A record no longer than ``cap`` is one passage, whole; one that divides into a single
    block is its start, as a head quote is. The walks of one record stop once they have
    spanned PASSAGE_WALK_FACTOR blocks per block (bug-972): the walk that reaches that
    total still runs, and the blocks ranked after it are not walked and give no passage.

    ``divide_short`` (mode lite, for every item but the first) divides a record no longer
    than ``cap`` too, when its current block set has two blocks or more: its passages are
    ranked as a longer record's are, and none is cut, since the whole record fits one
    quote. A record of one block stays one passage, whole, and carries that block's
    cosine, so that it competes in the evidence order. A record with no current block set
    stays whole and unscored.
    """
    # The stored text, as a filled head quote measures it (bug-456): an episode is shown with a
    # label its stored summary does not hold, and the spans are offsets into the stored text.
    text = _stored_text(claim) if block_entry is None else block_entry[0]
    if len(text) <= cap and not (divide_short and block_entry is not None and len(block_entry[1]) > 1):
        cosine = None
        if divide_short and block_entry is not None:
            cosines = _int8_cosines(block_entry[1], query_vec)
            cosine = max(cosines) if cosines else None
        return text, "whole", [(0, len(text), cosine, None)]
    if block_entry is not None:
        rows, basis, bits, vec = block_entry[1], "blocks", query_bits, query_vec
    else:
        rows = [(i, s.start, s.end, None) for i, s in enumerate(blocks.segment(text))]
        basis, bits, vec = "lexical", None, None
    if len(rows) <= 1:
        return text, "start", [(0, cap, None, len(text))]
    spans = [(row[1], row[2]) for row in rows]
    ranked = rank_blocks(text, rows, bits, query_grams, vec)
    cosines = _int8_cosines(ranked, vec)
    passages: list[tuple] = []
    # The ranges taken so far, kept sorted. They do not overlap one another, so in that
    # order their ends do not decrease either, and a range overlaps one of them exactly
    # when the last taken range that starts before it ends reaches past its start. One
    # search per block, not a scan of every range taken: a record of one-character
    # sentences divides into thousands of blocks.
    # A governing range always contains its own block, so a block that already lies in a
    # taken range is skipped before its range is computed: that range would overlap and
    # be thrown away, and a record of short lines spent a context walk on every block.
    governed: list[tuple[int, int]] = []
    # bug-972: a walk that is sure to reach a taken range is skipped too, since a walk's
    # range only grows. A walk extends backwards through every block that ends no
    # sentence, so it reaches the taken range before its block when no block from that
    # range's last block on ends a sentence and the context limit allows. A walk that
    # reaches the start of its sentence stops there unless the sentence starts with a
    # qualifier, then extends forwards through every block that ends no sentence, so it
    # reaches the taken range after its block when no block from its sentence's start up
    # to that range ends a sentence either. Every other walk runs, and a record's walks
    # stop once they have spanned PASSAGE_WALK_FACTOR blocks per block.
    starts = [start for start, _ in spans]
    stops = [i for i, (start, end) in enumerate(spans) if blocks._ends_a_sentence(text[start:end])]
    limit, walked = blocks.BLOCK_CONTEXT_CHARS, 0
    for n, row in enumerate(ranked):
        before = bisect.bisect_left(governed, (row[2],))
        if before and governed[before - 1][1] > row[1]:
            continue
        # The first sentence end at or after this block; the one before it is stops[stop - 1].
        stop = bisect.bisect_left(stops, row[0])
        if before:
            last = bisect.bisect_left(starts, governed[before - 1][1]) - 1
            if (not stop or stops[stop - 1] < last) and row[2] - starts[last] <= limit:
                continue
        if before < len(governed):
            first = bisect.bisect_left(starts, governed[before][0])
            begin = stops[stop - 1] + 1 if stop else 0
            if (
                (stop == len(stops) or stops[stop] >= first)
                and spans[first][1] - starts[begin] <= limit
                and not (begin and blocks._starts_with_qualifier(text[starts[begin] : starts[first]]))
            ):
                continue
        if walked >= PASSAGE_WALK_FACTOR * len(spans):
            break
        start, end, _ = blocks.context_range(text, spans, row[0])
        walked += bisect.bisect_left(starts, end) - bisect.bisect_left(starts, start)
        before = bisect.bisect_left(governed, (end,))
        if before and governed[before - 1][1] > start:
            continue
        bisect.insort(governed, (start, end))
        cosine = cosines[n] if cosines is not None else None
        if end - start > cap:
            passages.append((start, start + cap, cosine, end))
        else:
            passages.append((start, end, cosine, None))
    return text, basis, passages


def evidence_order(records: list[list[tuple]]) -> list[tuple[int, int, tuple[int, int, int | None]]]:
    """Every passage of every record in one order (docs/EVIDENCE_ALLOCATION_DESIGN.md §3).

    ``records[i]`` are the passages of the i-th item's head record, best first inside it
    (``record_passages``). Reciprocal-rank fusion of three ranks: the record's place in
    the item order, the passage's place inside its record, and its block's int8 cosine
    among every passage that has one (a passage without one ranks after them all; with
    none at all the list is left out). Ties go to the earlier record, then the earlier
    text. Returns ``(record, passage, (record rank, inside rank, cosine rank))`` in order.
    """
    flat = [(i, j, p) for i, passages in enumerate(records) for j, p in enumerate(passages)]
    if not flat:
        return []
    record_ranks = _shared_ranks([-float(i) for i, _, _ in flat])
    inside_ranks = [j for _, j, _ in flat]
    lists = [record_ranks, inside_ranks]
    cosine_ranks: list[int | None] = [None] * len(flat)
    if any(p[2] is not None for _, _, p in flat):
        cosine_ranks = _shared_ranks([p[2] if p[2] is not None else float("-inf") for _, _, p in flat])
        lists.append(cosine_ranks)
    k = config.RRF_K
    # fsum, not sum: equal terms in another order must give an equal score on every
    # Python. 3.11's sum() adds left to right and rounds them a unit apart; 3.12's
    # compensated sum() does not, so the tie rule decided on one and not the other.
    fused = [math.fsum(1.0 / (k + 1 + ranks[n]) for ranks in lists) for n in range(len(flat))]
    order = sorted(range(len(flat)), key=lambda n: (-fused[n], flat[n][0], flat[n][2][0]))
    return [(flat[n][0], flat[n][1], (record_ranks[n], inside_ranks[n], cosine_ranks[n])) for n in order]


def whole_order(records: list[list[tuple]], whole: list[bool]) -> list[tuple[int, int, tuple[int, int, int | None]]]:
    """``evidence_order`` behind a floor of the records shown whole.

    ``whole[i]`` says the i-th record is no longer than a quote, so ``record_passages``
    gives it as one passage, the record itself. Those records come first, in item order;
    every passage of a longer record follows in ``evidence_order``. The budget still cuts
    a prefix, so raising it never removes a passage.

    The floor is drawn by length, not by rank. A short record costs no more than its own
    text, and where it holds an answer it is usually the whole of it: without the floor,
    the budget went to the second and third passages of the first long records and the
    items it dropped were the short records that held the answer. A long record holds
    its answer in one passage among several, and those passages still compete across
    records on how close they are: a floor of every record's best passage spent the
    budget one passage deep on every long record, which lost the answers that sat in a
    second passage and, on a store of long records only, the depth the evidence order
    gives the first records (docs/EVIDENCE_ALLOCATION_DESIGN.md section 4).
    """
    order = evidence_order(records)
    firsts = sorted((entry for entry in order if whole[entry[0]]), key=lambda entry: entry[0])
    return firsts + [entry for entry in order if not whole[entry[0]]]


def whole_floor(records: list[tuple], floor_items: int, first_only: bool) -> list[bool]:
    """Which of ``records`` (``record_passages`` results, in item order) join the floor of
    the "whole" sequence: a record quoted whole among the first ``floor_items`` items.

    Without ``first_only`` (every call but mode lite) the floor holds every record quoted
    whole within the reach. With it (mode lite) a record still whole after the first item
    is one of two kinds. A record of one block carries that block's cosine and is left to
    the evidence order, where it competes as a passage does. A record with no block set
    has no score to compete with and keeps its place in the floor, so a store with no
    block index answers as the floor of every short record does. The first item's record
    is never divided and carries no score, so it always joins the floor.
    """
    return [
        basis == "whole" and i < floor_items and (not first_only or passages[0][2] is None)
        for i, (_, basis, passages) in enumerate(records)
    ]


def held_long_last(
    order: list[tuple], n_window: int, records: list[tuple], limit: int = PRO_HELD_LONG_RECORD_CHARS
) -> list[tuple]:
    """Pro's payload sequence with the later passages of held items whose record is longer
    than ``limit`` stored characters moved after every other passage, each part in its own
    order. Such an item's first passage in ``order`` keeps its place or moves up, so a cap
    that quotes the record in the fused order still quotes it.

    ``order`` holds ``(item, passage, cost)`` entries; items below ``n_window`` are the
    window's and the rest are held. ``records[i][0]`` is item ``i``'s stored text. The
    result depends on the stored texts and the fused order only, never on the budget, so
    the response is still the longest prefix of a sequence the budget does not shape
    (invariant 9).
    """
    later, seen = set(), set()
    for k, (i, _, _) in enumerate(order):
        if i >= n_window and len(records[i][0]) > limit:
            if i in seen:
                later.add(k)
            seen.add(i)
    if not later:
        return order
    return [e for k, e in enumerate(order) if k not in later] + [e for k, e in enumerate(order) if k in later]


def _step_costs(order: list[tuple], records: list[list[tuple]]):
    """What each step of ``order`` adds to its record's quote, one step at a time.

    A quote shows a record's ranges with touching ranges as one and the rest joined by
    the separator (excerpts.fill). The passages of one record do not overlap
    (``record_passages`` skips a range that overlaps a better one), so a new range can
    only join the shown run that ends where it starts and the one that starts where it
    ends. Keeping each record's runs by their two ends makes a step constant time;
    re-joining the record's whole quote at every step made a record of thousands of
    one-character passages quadratic, and the cut repeats it at every budget it tries.
    """
    separator = len(excerpts.SEPARATOR)
    # Per record: {run end: run start}, {run start: run end}.
    runs: dict[int, tuple[dict[int, int], dict[int, int]]] = {}
    for i, j, _ in order:
        start, end = records[i][j][:2]
        by_end, by_start = runs.setdefault(i, ({}, {}))
        before = len(by_start)
        low, high = start, end
        left = by_end.pop(start, None)
        if left is not None:
            del by_start[left]
            low = left
        right = by_start.pop(end, None)
        if right is not None:
            del by_end[right]
            high = right
        by_start[low], by_end[high] = high, low
        yield (end - start) + separator * (max(0, len(by_start) - 1) - max(0, before - 1))


def cut_sequence(
    order: list[tuple], records: list[list[tuple]], budget: int
) -> tuple[dict[int, list[int]], int]:
    """The longest prefix of ``order`` that fits ``budget`` (invariant 9's form).

    Each passage costs what it adds to its record's quote, separator included, so the
    sum is exactly the characters the quotes carry. The first passage is always taken.
    Returns ``({record: [passage, ...] in order taken}, characters used)``.
    """
    taken: dict[int, list[int]] = {}
    used = 0
    for position, ((i, j, _), cost) in enumerate(zip(order, _step_costs(order, records))):
        if position and used + cost > budget:
            break
        used += cost
        taken.setdefault(i, []).append(j)
    return taken, used


def sequence_costs(order: list[tuple], records: list[list[tuple]]) -> list[int]:
    """What each step of ``order`` adds to the quotes, as ``cut_sequence`` counts it.

    A passage's cost depends only on the passages of its record before it in the
    order, so the costs do not depend on the budget: ``cut_sequence`` at a budget
    takes the longest prefix whose running sum fits (the first always).
    """
    return list(_step_costs(order, records))


def excerpt_costs(others: list[list[dict]]) -> list[int]:
    """The excerpts' place in the payload sequence: each item's first excerpt in item
    order, then each item's second, and so on (``allocate``), as character costs."""
    costs = []
    for r in range(max((len(o) for o in others), default=0)):
        costs.extend(len(o[r]["content"]) for o in others if r < len(o))
    return costs


def _settle_tokens(out: dict) -> int:
    """Set ``out["used_tokens"]`` to the tokens of ``out`` itself, that field included.

    The count of a number's own digits is part of the count, so the value is found by
    iterating: a JSON integer below 1,000 is one token here and one up to 999,999 is two,
    so the count moves by at most one step and settles within three passes.

    The response is tokenized once. The split pattern cuts a run of digits into pieces of
    at most three digits that never join the text on either side (``tokens._PATTERN``),
    so the count with any value in the field is the count with 0 there, less the tokens
    of "0", plus the tokens of the value's digits. Each pass adds those up instead of
    tokenizing the whole response again: the passes and the value they settle on are
    the same, and a capped response, searched for the longest prefix that fits, is
    tokenized a third as often.
    """
    out["used_tokens"] = 0
    rest = tokens.count_json(out) - tokens.count("0")
    for _ in range(4):
        n = rest + tokens.count(str(out["used_tokens"]))
        if n == out["used_tokens"]:
            return n
        out["used_tokens"] = n
    raise RuntimeError("reconstruct: used_tokens did not settle")  # pragma: no cover


def sequence_quote(claim: _Candidate, text: str, basis: str, passages: list[tuple], taken: list[int]) -> dict:
    """A head quote made of the passages the sequence took, in text order (2.6.5a1).

    The same shape as a filled head quote: ``content``, ``quote_basis``, ``ranges``, and
    ``content_len``/``content_truncated`` when the record is longer than the quote. A
    passage cut from a longer range carries ``context_incomplete`` and an ``expand``
    naming the range; a record quoted from its start carries the ``expand`` a filled
    head quote gives it.
    """
    chosen = [passages[j] for j in taken]
    ranges = excerpts._joined(sorted((p[0], p[1]) for p in chosen))
    quote: dict = {
        "content": excerpts.SEPARATOR.join(text[s:e] for s, e in ranges),
        "quote_basis": basis,
        "ranges": [[s, e] for s, e in ranges],
    }
    if basis == "whole":
        return quote
    quote.update(content_len=len(text), content_truncated=True)
    cut = next((p for p in sorted(chosen) if p[3] is not None), None)
    if cut is not None:
        if basis != "start":
            quote["context_incomplete"] = True
        quote["expand"] = _span_expand(claim.ref, text, cut[0], cut[3])
    return quote


async def do_reconstruct(
    agent_id: str,
    query: str,
    count: int | None = None,
    top_k: int | None = None,
    max_hops: int | None = None,
    max_evidence: int | None = None,
    deep: bool = False,
    channel: str = "",
    project_id: str | None = None,
    source_id: str = "",
    session_key: str = "",
    trace: bool = False,
    budget: int | None = None,
    time_cue: dict | None = None,
    lite: bool = False,
    mode: str | None = None,
    envelope: dict | None = None,
    trace_sink: dict | None = None,
) -> dict:
    """Assemble recall items from the candidate pool the recall process produced.

    `count` bounds only how many items come back. The breadth bounds — `top_k`,
    `max_hops`, `max_evidence` — are declared separately and are never derived
    from it (invariant 7): `top_k` is handed to the retrieval as its response
    count, so changing `count` alone leaves the candidate id set untouched.

    `mode` ("lite" or "pro", see MODE_CAPS) caps the tokens of the returned JSON;
    `lite=True` is `mode="lite"`. `envelope` holds the fields the tool boundary adds
    to the response after this returns, so that the cap counts them too.
    """
    # Imported here rather than at module scope: memory_handlers imports the
    # config and database modules this one uses, and a top-level import would
    # make the pair mutually importable depending on which the server touches
    # first.
    from . import cue as _time_cue
    from . import providers
    from .memory_handlers import RECALL_LIBRARY_MAX_LIMIT

    if mode is not None and (lite or mode not in MODE_NAMES):
        message = (
            "pass mode or lite, not both: lite=true is mode \"lite\""
            if lite
            else f"mode must be one of {sorted(MODE_NAMES)}"
        )
        return error_response(message, items=[], returned_count=0)
    # Half of a surrogate pair cannot be bound as text, so the first search that
    # bound it raised and the call answered with no items field at all.
    surrogate = lone_surrogate_issue(
        agent_id=agent_id, query=query, channel=channel, project_id=project_id, source_id=source_id
    )
    if surrogate:
        return error_response(surrogate, items=[], returned_count=0)
    if lite:
        mode = MODE_LITE
    if mode == MODE_FULL:
        mode = None
    # The providers this reconstruction runs with, read once (cpersona/providers.py).
    p = providers.active()
    # The time cue (docs/RECALL_PROCESS_DESIGN.md §2) is the candidate recall's: it
    # orders the candidate pool this reconstruction reads. Read here as well, so a cue
    # that cannot be read is refused rather than taken for an empty candidate pool.
    try:
        parsed_cue = p.cue_interpreter.parse(time_cue)
    except _time_cue.TimeCueError as exc:
        return error_response(str(exc), items=[], returned_count=0)
    effective_count, count_policy = resolve_count(count, mode=mode)
    # Lite's budget is the server's default for the mode, not a request: `budget` stays
    # what the caller sent, so `requested_budget` and budget_policy say who chose it.
    mode_budget = LITE_BUDGET if mode == MODE_LITE else None
    # Pro names no character budget: its cap bounds the payload. A budget the caller
    # or an operator names still applies, under the cap.
    uncapped = mode == MODE_PRO and budget is None and config.RECONSTRUCT_FORCED_BUDGET is None
    sequence = SEQUENCE_WHOLE if mode else config.RECONSTRUCT_SEQUENCE
    effective_budget, budget_policy = resolve_budget(budget, effective_count, mode_budget)
    bounds_top_k = config.RECONSTRUCT_TOP_K if top_k is None else max(1, int(top_k))
    # bug-437: report the effective retrieval bound, not only the larger request.
    effective_top_k = min(bounds_top_k, RECALL_LIBRARY_MAX_LIMIT)
    candidate_bound_clamped = effective_top_k < bounds_top_k
    requested_hops = config.RECONSTRUCT_MAX_HOPS if max_hops is None else max(0, int(max_hops))
    # bug-459: the walk visits every entity within the hops, so its cost grows with
    # the connected graph. It shares traverse's ceiling so one read stays bounded
    # (invariant 4); a lowered value is the one bounds.max_hops states, and it keeps
    # `bounds` in the compact response.
    bounds_max_hops = min(requested_hops, associations.TRAVERSE_MAX_HOPS)
    hops_lowered = bounds_max_hops < requested_hops
    requested_evidence = config.RECONSTRUCT_MAX_EVIDENCE if max_evidence is None else max(1, int(max_evidence))
    # The evidence bound is the walk's per-entity read limit and the claims an item
    # keeps, and structure() is quadratic in those claims. It shares traverse's
    # per-entity ceiling, the same read, so one call stays bounded however many records
    # mention an entity; the ceiling also keeps the read's LIMIT inside SQLite's integer
    # range. A lowered value is reported as a lowered max_hops is.
    bounds_max_evidence = min(requested_evidence, associations.TRAVERSE_MAX_LIMIT)
    bound_lowered = hops_lowered or bounds_max_evidence < requested_evidence

    # The recall log (recall_log.py) records the trace of a call that did not ask for
    # one: the call runs traced, the caller receives exactly the untraced response, and
    # the trace goes to `trace_sink` instead.
    traced = trace or trace_sink is not None

    def _shaped(response: dict) -> dict:
        """The response as the caller receives it without the trace: compact, and under a
        mode its cap fields. The trace is an audit and is not held to the cap."""
        out = _compact({k: v for k, v in response.items() if k != "trace"}, bound_lowered=bound_lowered, mode=mode)
        if mode:
            notices = {key: out.pop(key) for key in _SESSION_NOTICES if key in out}
            out.update(envelope or {})
            out["cap"] = MODE_CAPS[mode]
            _settle_tokens(out)
            # After the count, so the cap cuts the same prefix with a notice as without.
            out.update(notices)
        return out

    # Stage 1: the declared names and aliases of the entities the query mentions go
    # to the lexical arm only. With none, retrieval is called exactly as before.
    cue_terms, cue_report = await associations.query_terms(
        agent_id, query, project_id=project_id, channel=channel
    )
    # bug-474 / bug-494: the candidate recall runs with this reconstruction's provider
    # set and the cue it already read, and hands back the query vector it embedded.
    recalled_vec: list = []
    # bug-832: whether the gate refused every row it was handed. gate_fallback says so
    # only where the rescue runs, which the default configuration never does.
    gate_seen: dict = {}
    recall_result = await p.reconstruct_candidates.candidates(
        agent_id,
        query,
        effective_top_k,  # the candidate depth — NOT `count` (invariant 7)
        keyword_seats=MODE_KEYWORD_SEATS,
        **({"extra_block_seats": MODE_EXTRA_BLOCK_SEATS[mode]} if mode in MODE_EXTRA_BLOCK_SEATS else {}),
        **({"extra_keyword_seats": MODE_EXTRA_KEYWORD_SEATS[mode]} if mode in MODE_EXTRA_KEYWORD_SEATS else {}),
        **({"depth_seats": MODE_DEPTH_SEATS[mode]} if mode in MODE_DEPTH_SEATS else {}),
        deep=deep,
        channel=channel,
        project_id=project_id,
        source_id=source_id,
        session_key=session_key,
        **({"lexical_terms": cue_terms} if cue_terms else {}),
        # The recall trace of the call this reconstruction rests on
        # (docs/RECALL_PROCESS_DESIGN.md §1.1), returned as trace.recall.
        **({"trace": True} if traced else {}),
        **({"time_cue": parsed_cue} if parsed_cue is not None else {}),
        providers_=p,
        query_vec_out=recalled_vec,
        gate_out=gate_seen,
    )
    messages = recall_result.get("messages", [])
    below_gate = bool(recall_result.get("gate_fallback") or gate_seen.get("refused_all"))

    # do_recall emits its ranked list reversed (most relevant LAST), so that a
    # consumer trimming a payload keeps the valuable end. Rank 0 is most relevant.
    total = len(messages)
    candidates = [
        _Candidate(m, rank=total - 1 - i)
        for i, m in enumerate(messages)
        if isinstance(m.get("ref"), str) and ":" in m["ref"]
    ]

    bounds: dict = {"top_k": bounds_top_k, "max_hops": bounds_max_hops, "max_evidence": bounds_max_evidence}
    if candidate_bound_clamped:
        bounds["effective_top_k"] = effective_top_k
    # Retrieval handed back exactly as many rows as it was allowed to. Whether more
    # lay beyond is not known here, so this is "reached", never "omitted". Counted
    # over the rows inside recall's limit only: the reserved rows and the held seats
    # sit beside it (bug-465), so counting them read a short retrieval as a full one.
    within_limit = sum(1 for m in messages if m.get("match_reason", {}).get("admission") != "reservation")
    if within_limit >= effective_top_k:
        bounds["reached"] = [BOUND_TOP_K]
    response: dict = {
        "items": [],
        "requested_count": count,
        "effective_count": effective_count,
        "returned_count": 0,
        "count_policy": count_policy,
        "requested_budget": budget,
        "effective_budget": effective_budget,
        "used_budget": 0,
        "budget_policy": budget_policy,
        "bounds": bounds,
    }

    response["reconstruction"] = {
        "policy": "v1", "candidate_count": len(candidates),
        "cluster_count": 0, "selected_count": 0,
        "excluded_without_provenance": total - len(candidates),
    }
    # bug-436: do_recall has already marked these notices as delivered to this
    # session. Forward them even when no candidate survives reconstruction.
    for notice in _NOTICES:
        if notice in recall_result:
            response[notice] = recall_result[notice]
    if recall_result.get("gate_fallback"):
        response["gate_fallback"] = True
    if traced:
        response["trace"] = {"candidate_refs": [c.ref for c in candidates], "clusters": []}
        if cue_report:
            response["trace"]["cues"] = cue_report
        if "trace" in recall_result:
            response["trace"]["recall"] = recall_result["trace"]
    if not candidates:
        response["shortfall_reason"] = (
            "count_zero" if effective_count == 0 else (
                SHORTFALL_BELOW_QUALITY_THRESHOLD
                if below_gate
                else SHORTFALL_NO_RELEVANT_EVIDENCE
            )
        )
        if config.ABSTENTION_ENABLED:
            try:
                from . import abstention as _abstention

                _adv_empty = response.get("advisory")
                _degraded_empty = bool(
                    isinstance(_adv_empty, dict)
                    and _adv_empty.get("degraded")
                    and _adv_empty.get("severity") == "fault"
                )
                response["abstention"] = _abstention.evaluate_evidence_coverage(
                    query=query,
                    evidence_texts=[],
                    term_doc_freqs={},
                    corpus_size=0,
                    degraded=_degraded_empty,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("reconstruct: abstention signal skipped: %s", type(exc).__name__)
        if trace:
            if mode:
                shaped = _shaped(response)
                response.update(mode=mode, cap=shaped["cap"], used_tokens=shaped["used_tokens"])
            return response
        if trace_sink is not None:
            trace_sink["trace"] = response["trace"]
        return _shaped(response)

    spans = await _read_candidates(agent_id, candidates)

    pool_refs = [c.ref for c in candidates]
    links = await associations.record_links(agent_id, pool_refs, project_id=project_id, channel=channel)
    uf = p.reconstructor.bundle(candidates, spans, links)
    grouped: dict[int, list[int]] = {}
    for i in range(len(candidates)):
        grouped.setdefault(uf.find(i), []).append(i)
    clusters = [sorted(members) for _, members in sorted(grouped.items())]
    response["reconstruction"]["cluster_count"] = len(clusters)
    if traced:
        response["trace"]["clusters"] = [[candidates[i].ref for i in group] for group in clusters]

    why_by_ref = {candidates[i].ref: uf.why[i] for i in uf.why}

    # Item order is fixed before the walk: most relevant cluster first. Ranks are
    # distinct, so the order is total. The walk runs on the items the window
    # holds, in that order, so what it adds to an item does not depend on `count`
    # (an earlier item is always in the window when a later one is).
    ordered = sorted(clusters, key=lambda group: min(candidates[i].rank for i in group))
    # The window is filled by clusters the gate admitted a row of. A cluster of
    # reserved rows only never competes for it: a reserved row has no gate score,
    # so ranking it among admitted rows would put it last and a full window would
    # never reach it, and with room to spare it would take a place the gate did not
    # grant. It gets the place recall gives it instead (docs/BLOCK_REACH_DESIGN.md
    # §5): beside the window, after it, up to the same fixed bound, displacing
    # nothing. A cluster the window left out that holds a reserved row is eligible
    # for those places too, because the row is there only for the reservation. The
    # bound is recall's: it reserved at most blocks.BLOCK_RESERVATION rows (and the
    # extra block places a mode asked for), and a held cluster holds at least one of them.
    window = [group for group in ordered if any(not candidates[i].reserved for i in group)][:effective_count]
    in_window = {id(group) for group in window}
    held = (
        [group for group in ordered if id(group) not in in_window and any(candidates[i].reserved for i in group)]
        if effective_count > 0
        else []
    )
    chosen = window + held
    if held and not uncapped:
        # The default budget fits one head per item of the window; the held places
        # are items too, so the default is taken for both. A budget the caller or an
        # operator named is not widened (resolve_budget takes it as given) -- it
        # bounds the payload, and the held items, being last, are cut first -- in item
        # order. Under a mode a held item with a short record joins the floor of records
        # shown whole and can be quoted before a window item's passage (bug-580, below).
        effective_budget, budget_policy = resolve_budget(budget, effective_count + len(held), mode_budget)
        response["effective_budget"], response["budget_policy"] = effective_budget, budget_policy
    # Under a mode the walk is not followed: its evidence would count against the
    # mode's token cap and could shorten the prefix of items, where the walk is
    # promised to change no item. traverse reads the same relations on request.
    graph = None if mode else await associations.walk_graph(
        agent_id,
        [candidates[i].ref for group in chosen for i in group],
        pool_refs,
        max_hops=bounds_max_hops,
        per_entity=bounds_max_evidence,
        project_id=project_id,
        channel=channel,
        source_id=source_id,
    )
    reached, walk_cuts = p.reconstructor.walk(chosen, candidates, graph, bounds_max_hops)
    providers.check_walk(reached, chosen, graph.rows if graph is not None else {})

    by_ref = {c.ref: c for c in candidates}
    item_rows: list[tuple[list[_Candidate], list[tuple]]] = []
    for members, walked in zip(chosen, reached):
        rows = [candidates[i] for i in members]
        extra = []
        for ref, label, hops in walked:
            row = _Candidate(graph.rows[ref], rank=len(by_ref))
            row.context = graph.rows[ref]["context"]
            by_ref[row.ref] = row
            extra.append((row, label, hops))
        item_rows.append((rows, extra))

    def structured(position: int, evidence: int) -> dict:
        """The item at `position`, keeping at most `evidence` claims."""
        rows, extra = item_rows[position]
        item, _ = p.reconstructor.structure(rows, why_by_ref, spans, evidence, extra, links)
        providers.check_structure(item, {row.ref for row in rows} | {row.ref for row, _, _ in extra})
        if position >= len(window):
            # Said in the words recall uses for the same row, so one reading covers both.
            item["admission"] = "reservation"
        return item

    selected = [structured(position, bounds_max_evidence) for position in range(len(item_rows))]

    # Quote the selected items. Nodes are read only now, after the items and their
    # order are fixed, so the tree cannot change what comes back.
    entries_claims = []
    for item in selected:
        head = by_ref[item["head_ref"]]
        others = sorted(
            (by_ref[claim["ref"]] for claim in item["claims"] if claim["ref"] != item["head_ref"]),
            key=_relevance_key,
        )
        entries_claims.append((item, head, others))
    all_claims = [c for _, head, others in entries_claims for c in (head, *others)]
    head_cap = config.RECONSTRUCT_QUOTE_CHARS
    # bug-495: a filled head quote never reads nodes, so under the default head cap
    # only the other claims' node sets are read -- reading the heads' as well cost a
    # read of their embeddings, and a query embedding nothing used.
    node_claims = [c for _, head, others in entries_claims for c in ((head,) if head_cap <= 0 else ()) + tuple(others)]
    # Blocks are read behind the same switch that lets the block arm run: off
    # means the index may exist and nothing reads it, and quoting is a read.
    block_claims = all_claims if blocks.retrieval_enabled() else []
    node_sets, not_current, block_sets = (
        await _current_sets(agent_id, node_claims, block_claims) if (node_claims or block_claims) else ({}, set(), {})
    )
    query_vec = None
    if node_sets or block_sets:
        # The vector the candidate recall embedded; asked for again only where that
        # recall produced none (a remote search answers for itself).
        query_vec = np.asarray(recalled_vec[0], dtype=np.float32) if recalled_vec else await _query_vector(query)
    if (node_sets or block_sets) and query_vec is None:
        response["quote_selection"] = QUOTE_LEXICAL_ONLY
    # The same vector, quantised the way a stored block is. One embedding call,
    # two representations: a block holds the sign of each dimension, and nothing
    # else about the query is needed to rank against it.
    query_bits = (
        blocks.pack_bits(query_vec.tolist()) if (block_sets and query_vec is not None) else None
    )
    query_grams = _trigrams(query)
    cap = config.RECALL_PREVIEW_CHARS
    # Unmeasured facts stay in the trace until an answer-reader evaluation shows a
    # reader uses them: the order the nodes of each quoted record ranked in (the best
    # few indices only -- the fused values are not calibrated across records), so the runner-up
    # is a place to read next, not a confidence.
    # Kept per entry, so the trace lists the entries a response quotes, as it always has.
    entry_orders: list[dict | None] = [({} if traced else None) for _ in entries_claims]

    # What the budget does not shape is quoted once: every item's other claims, and,
    # outside the evidence sequences, every head. Which of them a response carries is
    # the only thing the budget chooses (invariant 9).
    in_sequence = head_cap > 0 and sequence in (SEQUENCE_EVIDENCE, SEQUENCE_WHOLE)
    head_quotes: list[dict | None] = [None] * len(entries_claims)
    other_quotes: list[list[dict]] = []
    for position, (_, head, others) in enumerate(entries_claims):
        if not in_sequence:
            head_quotes[position] = (
                _filled_quote(
                    head, block_sets.get(head.ref), query_bits, query_grams, _head_cap_at(position), query_vec
                )
                if head_cap > 0
                else _quote(
                    head, node_sets, query_vec, query_grams, cap, not_current, entry_orders[position],
                    block_sets, query_bits,
                )
            )
        other_quotes.append(
            [
                {
                    "ref": c.ref,
                    **_quote(
                        c, node_sets, query_vec, query_grams, cap, not_current, entry_orders[position],
                        block_sets, query_bits,
                    ),
                }
                for c in others
            ]
        )
    if in_sequence:
        # Mode lite quotes only the first item's record whole; the records of later items
        # are divided (record_passages, divide_short) and their passages compete in the
        # evidence order. Every other call keeps the floor of short records (pro: the first
        # PRO_WHOLE_FLOOR_ITEMS items). Measured on unused questions of a private pack of real
        # agent memories, lite answered more questions than with the floor of every short
        # record, and on questions the memories cannot answer it did not fall below pro.
        first_only = mode == MODE_LITE
        records = [
            record_passages(
                head, block_sets.get(head.ref), query_bits, query_grams, query_vec, head_cap,
                divide_short=first_only and position > 0,
            )
            for position, (_, head, _) in enumerate(entries_claims)
        ]
        record_sets = [passages for _, _, passages in records]
        if sequence == SEQUENCE_WHOLE:
            # bug-580: the floor takes held items too, deliberately. A held item whose
            # record is short is quoted whole after the window's short records and ahead
            # of the passages of its longer ones, so it can leave out a window item the
            # call would otherwise have returned. That is the order the registered tests
            # of 2.6.9 (lite and pro) and 2.6.13 (pro) measured; held items after every
            # window passage would leave lite's 2,800 characters almost nothing for the
            # keyword seat, whose record the window does not hold. Pro's 15 default items
            # put its held items past the first 10 the floor reaches.
            floor_items = PRO_WHOLE_FLOOR_ITEMS if mode == MODE_PRO else len(records)
            order = whole_order(record_sets, whole_floor(records, floor_items, first_only))
        else:
            order = evidence_order(record_sets)
        if mode == MODE_PRO:
            order = held_long_last(order, len(window), records)
        # The payload sequence: every passage in `order`, then the excerpts. An excerpt
        # follows every passage (bug fixed in 2.6.8): when the excerpts took what the
        # passages left of the budget, a larger budget that took one more passage
        # could take an excerpt away, against invariant 9.
        steps = sequence_costs(order, record_sets) + excerpt_costs(other_quotes)
    else:
        steps = [len(q["content"]) for q in head_quotes] + excerpt_costs(other_quotes)
    breakpoints = []
    for step in steps:
        breakpoints.append((breakpoints[-1] if breakpoints else 0) + step)
    if uncapped:
        # Everything the sequence holds; the cap decides how much of it is returned.
        effective_budget = breakpoints[-1] if breakpoints else 0
        budget_policy = {"source": "server_default", "clamped": False, "reason": "bounded_by_the_cap"}
        response["effective_budget"], response["budget_policy"] = effective_budget, budget_policy

    _prepared_abstention = None
    _adv_main = response.get("advisory")
    _degraded_flag = bool(
        isinstance(_adv_main, dict)
        and _adv_main.get("degraded")
        and _adv_main.get("severity") == "fault"
    )
    if config.ABSTENTION_ENABLED:
        try:
            from . import abstention as _abstention

            _cand_head_refs = [
                item.get("head_ref")
                for item, _, _ in entries_claims
                if isinstance(item, dict) and item.get("head_ref")
            ]
            async with connection() as _adb:
                _prepared_abstention = await _abstention.prepare_reconstruct_abstention(
                    _adb,
                    agent_id=agent_id,
                    channel=channel,
                    project_id=project_id,
                    source_id=source_id,
                    query=query,
                    candidate_refs=_cand_head_refs,
                    query_vec=(recalled_vec[0] if recalled_vec else None),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("reconstruct: abstention preparation skipped: %s", type(exc).__name__)
            _prepared_abstention = None

    def assemble(budget_chars: int, evidence: dict[int, int] | None = None) -> tuple[dict, list[int]]:
        """The response at a character budget, the longest prefix of the sequence that fits,
        and which entries it quoted.

        `evidence` lowers the claims kept by the items at the given positions (a mode's
        cap, below); an excerpt of a claim the lower bound drops goes with it.
        """
        item_at = [item for item, _, _ in entries_claims]
        quotes_at = other_quotes
        if evidence:
            quotes_at = list(other_quotes)
            for i, kept in evidence.items():
                item_at[i] = structured(i, kept)
                refs = {claim["ref"] for claim in item_at[i]["claims"]}
                quotes_at[i] = [quote for quote in other_quotes[i] if quote["ref"] in refs]
        out = dict(response)
        out["bounds"] = {k: (list(v) if isinstance(v, list) else v) for k, v in bounds.items()}
        out["reconstruction"] = dict(response["reconstruction"])
        out["effective_budget"] = budget_chars
        if traced:
            out["trace"] = dict(response["trace"])
        # Which of entries_claims the quoted entries are: all of them, unless the evidence
        # sequence (2.6.5a1) left an item with no passage inside the budget.
        positions = list(range(len(entries_claims)))
        allowance = budget_chars
        entries = []
        if in_sequence:
            taken, used_passages = cut_sequence(order, record_sets, budget_chars)
            positions = sorted(taken)
            if sum(len(js) for js in taken.values()) < len(order):
                # Excerpts follow every passage, so none is carried while one is left out.
                allowance = used_passages
            for i in positions:
                text, basis, passages = records[i]
                head_quote = sequence_quote(entries_claims[i][1], text, basis, passages, taken[i])
                entries.append((item_at[i], head_quote, quotes_at[i]))
            if traced:
                picked = {(i, j) for i, js in taken.items() for j in js}
                out["trace"]["sequence"] = {
                    "mode": sequence,
                    "candidates": len(order),
                    "taken": [
                        {
                            "ref": entries_claims[i][1].ref,
                            "span": list(records[i][2][j][:2]),
                            "ranks": {"record": ranks[0], "inside": ranks[1], "cosine": ranks[2]},
                        }
                        for i, j, ranks in order
                        if (i, j) in picked
                    ],
                }
        else:
            entries = [(item, head_quotes[i], quotes_at[i]) for i, item in enumerate(item_at)]
        items, used_budget, budget_cut = p.reconstructor.allocate(entries, allowance)
        providers.check_allocation(entries, items, used_budget, allowance, budget_cut)
        out["used_budget"] = used_budget

        # Only items that are returned count: a cut inside an item the window or the
        # budget left out is not something this response withheld from its reader.
        returned_cuts = returned_walk_cuts(walk_cuts, positions, len(items))
        omitted = [
            name
            for name, cut in (
                (BOUND_EVIDENCE, any("claims_omitted" in item for item in items)),
                (BOUND_HOPS, BOUND_HOPS in returned_cuts),
            )
            if cut
        ]
        if omitted:
            out["bounds"]["omitted"] = omitted
        # The graph read holds a bounded number of records per reached entity. When
        # one had more, the evidence bound was met without knowing what lay beyond.
        if BOUND_EVIDENCE in returned_cuts and BOUND_EVIDENCE not in out["bounds"].get("reached", []):
            out["bounds"].setdefault("reached", []).append(BOUND_EVIDENCE)

        out["items"] = items
        out["returned_count"] = len(items)
        out["reconstruction"]["selected_count"] = len(items)
        held_returned = sum(1 for item in items if item.get("admission") == "reservation")
        providers.check_reconstruct_count(
            len(items), held_returned, effective_count,
            blocks.BLOCK_RESERVATION + _time_cue.MAX_SEATS + (far_seats.SEATS if far_seats.enabled() else 0)
            + MODE_KEYWORD_SEATS + MODE_EXTRA_BLOCK_SEATS.get(mode, 0)
            + MODE_EXTRA_KEYWORD_SEATS.get(mode, 0) + MODE_DEPTH_SEATS.get(mode, 0),
        )
        if held_returned:
            # Beside the window, not in it: returned_count may exceed effective_count by this.
            out["reserved_count"] = held_returned
        if len(held) > held_returned:
            # Held items come last in item order, so a budget that cuts heads in item order
            # cuts them first (under a mode see bug-580 where the floor is drawn). Not a
            # short window, but a bound dropped them, and invariant 4 says which bound.
            out["reserved_omitted"] = len(held) - held_returned
        if effective_count == 0:
            out["shortfall_reason"] = "count_zero"
        # A held item does not fill the window, so a short window is judged without them.
        if len(items) - held_returned < effective_count:
            # bug-464: `budget_cut` is true when allocate cut any head, a held one
            # included, and a held item cut by the budget is already reported as
            # reserved_omitted. The budget made the window short only when it cut one of
            # the window's own items.
            window_cut = len(items) - held_returned < len(window)
            out["shortfall_reason"] = (
                SHORTFALL_BUDGET_EXHAUSTED
                if window_cut
                else SHORTFALL_BELOW_QUALITY_THRESHOLD
                if below_gate
                else SHORTFALL_EXHAUSTED_CANDIDATES
            )
        if _prepared_abstention is not None:
            try:
                from . import abstention as _abstention

                _primary_items = items[: max(1, effective_count)]
                out["abstention"] = _abstention.evaluate_prepared_abstention(
                    _prepared_abstention,
                    items=_primary_items,
                    degraded=_degraded_flag,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("reconstruct: abstention evaluation skipped: %s", type(exc).__name__)
        return out, positions

    final, quoted = assemble(effective_budget)
    shaped = None
    if mode:
        # The cap: the longest prefix of the payload sequence whose returned JSON fits.
        # A prefix is named by the budget that ends at it, so the search runs over
        # those budgets, from the one the character budget allows down to the first
        # step, which is always taken.
        limit = MODE_CAPS[mode]
        ends = [b for b in breakpoints if b <= effective_budget] or breakpoints[:1] or [effective_budget]
        # bug-988: a prefix longer than the cap can hold is over it untokenized. The search
        # tries the same budgets in the same order; the first step is always tried.
        ceiling = limit * MODE_CHARS_PER_TOKEN
        shaped = _shaped(final) if len(ends) == 1 or ends[-1] <= ceiling else None
        if shaped is None or shaped["used_tokens"] > limit:
            # `final` is the prefix of the last end: a budget past it adds no step.
            fits: tuple[dict, list[int], dict] | None = None
            low, high = 0, len(ends) - 2
            while low <= high:
                middle = (low + high) // 2
                if middle and ends[middle] > ceiling:
                    high = middle - 1
                    continue
                attempt, attempt_quoted = assemble(ends[middle])
                attempt_shaped = _shaped(attempt)
                if attempt_shaped["used_tokens"] <= limit:
                    fits, low = (attempt, attempt_quoted, attempt_shaped), middle + 1
                else:
                    high = middle - 1
            if fits is None:
                # Not even the first step fits. Its item's claims are not steps of the
                # sequence -- max_evidence bounds them, not the cap -- so a bundled burst
                # can outgrow the cap around a short passage. Keep the most claims that
                # fit, the cut said in claims_omitted as max_evidence's is, rather than
                # refuse. The prefix stays at the first step: a longer one could hold
                # an item a larger cap, fitting without the cut, would not.
                first = assemble(ends[0])[1]
                retained = max((len(entries_claims[i][0]["claims"]) for i in first), default=1)
                low, high = 1, retained - 1
                while low <= high:
                    middle = (low + high) // 2
                    attempt, attempt_quoted = assemble(ends[0], {i: middle for i in first})
                    attempt_shaped = _shaped(attempt)
                    if attempt_shaped["used_tokens"] <= limit:
                        fits, low = (attempt, attempt_quoted, attempt_shaped), middle + 1
                    else:
                        high = middle - 1
            if fits is None:
                smallest = _shaped(assemble(ends[0], {i: 1 for i in first})[0])
                passage = sum(tokens.count_json(item["content"]) for item in smallest["items"])
                if passage > limit:
                    detail = f"the first passage alone is {passage} tokens, over mode {mode!r}'s cap of {limit} tokens"
                else:
                    # Say what does not fit: the passage does, so naming it would send
                    # the caller after the wrong bound.
                    notices = [key for key in _NOTICES if key in smallest and key not in _SESSION_NOTICES]
                    detail = (
                        f"the smallest response is {smallest['used_tokens']} tokens, over mode {mode!r}'s cap of "
                        f"{limit} tokens: the first passage is {passage} tokens, and the rest is its head claim "
                        "and the response's own fields"
                        + (f", notices included ({', '.join(notices)})" if notices else "")
                    )
                # The candidate recall has marked its notices as told to this session,
                # so a refusal that dropped them would lose them for the session.
                return error_response(
                    CAP_BELOW_MINIMUM,
                    detail=detail,
                    items=[],
                    returned_count=0,
                    mode=mode,
                    cap=limit,
                    **{key: response[key] for key in _NOTICES if key in response},
                )
            final, quoted, shaped = fits
    if traced:
        node_orders: dict[str, list[int]] = {}
        for position in quoted:
            node_orders.update(entry_orders[position] or {})
        if node_orders:
            final["trace"]["node_order"] = node_orders
        # The coverage ledger over the records the items cite (docs/RECALL_PROCESS_DESIGN.md
        # §1.5). Recorded only; a ledger that cannot be built is reported, never raised.
        cited = [
            ref
            for item in final["items"]
            for ref in (item.get("head_ref"), *(c.get("ref") for c in item.get("claims", [])),
                        *(x.get("ref") for x in item.get("excerpts", []) if isinstance(x, dict)))
        ]
        try:
            final["trace"]["coverage"] = await coverage.for_refs(agent_id, query, cited)
        except Exception as exc:  # noqa: BLE001
            logger.warning("reconstruct trace: coverage ledger not built: %s", type(exc).__name__)
            final["trace"]["coverage"] = {"error": type(exc).__name__}
        if trace:
            if mode:
                # Every field, and not held to the cap: `used_tokens` is what the same call
                # returns without the trace.
                final.update(mode=mode, cap=shaped["cap"], used_tokens=shaped["used_tokens"])
            return final
        trace_sink["trace"] = final["trace"]
    return shaped if mode else _shaped(final)
