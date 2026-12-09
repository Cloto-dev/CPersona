"""The part of a record that matched a query, under a character cap.

A recall row's `content` is cut to the preview tier as a pure prefix: the start
of the record, whatever the query asked. Where the answer sits past that cut the
row arrives and the answer does not. Measured on LongMemEval with an answer
reader, the preview's first 500 characters answered 260 of 500 questions and the
full records 351; this excerpt, filled to 800 characters, answered 341.

The excerpt is made from the pieces the reconstruction exit quotes with: the
record's blocks, ranked by `reconstruct.rank_blocks` (lexical overlap fused with
closeness to the query vector), each extended to the range that governs it by
`blocks.context_range`. What is new here is only the filling: governing ranges
are taken in ranking order while they fit the cap without overlapping, and are
shown in text order, so the excerpt reads forwards. Ranges that touch are shown
as one passage; only ranges with text between them are joined by a separator
(2.6.4: the separator used to fall between two neighbouring blocks too, cutting a
sentence that ran across them). The context walks of one record stop once they have
spanned `reconstruct.PASSAGE_WALK_FACTOR` blocks per block of the record (2.7.0a2):
the walk that reaches that total still runs, and the blocks ranked after it are not
walked and give no range.

Which blocks, and how they were ranked, is stated in `basis`:

  blocks   the record's current block set, ranked lexically, and by closeness
           when the query was embedded at their width: the cosine of the stored
           int8 vectors when every block has one, else the bits (bug-467: without
           such a vector the set is ranked lexically alone and is still reported
           as `blocks`, because the division is the stored one)
  lexical  divided at read time (no current block set), ranked lexically only
  start    the record divides into one block, so its start is shown

A stored block set is read only while block retrieval is on, as the quotation
reads it: off means the index may exist and nothing reads it (bug-469).

Everything here is deterministic and calls no model: the query vector is the one
the recall already embedded.
"""
from __future__ import annotations

import bisect
from types import SimpleNamespace

from cpersona import blocks, nodes

#: Joins the governing ranges an excerpt shows where text lies between them.
SEPARATOR = " … "


def fill(text: str, spans: list[tuple[int, int]], ranked: list[tuple], cap: int) -> str:
    """Governing ranges of ``ranked`` blocks, in that order, while they fit ``cap``.

    ``spans`` partition ``text``; ``ranked`` are block rows (index first), best
    first. A range overlapping one already taken is skipped. The best range alone
    being longer than the cap is cut to the cap rather than dropped, so an
    excerpt is never empty. The ranges are shown in text order.
    """
    return SEPARATOR.join(text[s:e] for s, e in fill_ranges(text, spans, ranked, cap)[0])


def fill_ranges(
    text: str, spans: list[tuple[int, int]], ranked: list[tuple], cap: int
) -> tuple[list[tuple[int, int]], bool]:
    """The ranges `fill` shows, in text order, and whether the best one was cut to the cap.

    The walks of one record stop once they have spanned reconstruct.PASSAGE_WALK_FACTOR
    blocks per block (bug-1031): the walk that reaches that total still runs, and the
    blocks ranked after it are not walked and give no range.
    """
    from cpersona import reconstruct

    # The ranges taken so far, kept sorted, as reconstruct.record_passages keeps them
    # (bug-705). They do not overlap, so a range overlaps one of them exactly when the
    # last taken range that starts before its end reaches past its start: one search
    # per block, not a scan of every range taken. A governing range always contains
    # its own block, so a block already inside a taken range is skipped before its
    # range is computed: that range would overlap and be thrown away, and a record of
    # many short lines paid a context walk for every block (bug-790).
    chosen: list[tuple[int, int]] = []
    used = 0
    # bug-1031: a walk that is sure to reach a taken range is skipped too, by the rule
    # record_passages follows (bug-972), and a record's walks stop once they have
    # spanned PASSAGE_WALK_FACTOR blocks per block. With the cap raised, a record of
    # short lines threw away a walk of hundreds of blocks for nearly every block.
    starts = [start for start, _ in spans]
    stops = [i for i, (start, end) in enumerate(spans) if blocks._ends_a_sentence(text[start:end])]
    limit, walked = blocks.BLOCK_CONTEXT_CHARS, 0
    for row in ranked:
        block_start, block_end = spans[row[0]]
        before = bisect.bisect_left(chosen, (block_end,))
        if before and chosen[before - 1][1] > block_start:
            continue
        # The first sentence end at or after this block; the one before it is stops[stop - 1].
        stop = bisect.bisect_left(stops, row[0])
        if before:
            last = bisect.bisect_left(starts, chosen[before - 1][1]) - 1
            if (not stop or stops[stop - 1] < last) and block_end - starts[last] <= limit:
                continue
        if before < len(chosen):
            first = bisect.bisect_left(starts, chosen[before][0])
            begin = stops[stop - 1] + 1 if stop else 0
            if (
                (stop == len(stops) or stops[stop] >= first)
                and spans[first][1] - starts[begin] <= limit
                and not (begin and blocks._starts_with_qualifier(text[starts[begin] : starts[first]]))
            ):
                continue
        if walked >= reconstruct.PASSAGE_WALK_FACTOR * len(spans):
            break
        start, end, _ = blocks.context_range(text, spans, row[0])
        walked += bisect.bisect_left(starts, end) - bisect.bisect_left(starts, start)
        before = bisect.bisect_left(chosen, (end,))
        if before and chosen[before - 1][1] > start:
            continue
        # A range that touches one already taken joins it and costs no separator.
        touching = any(start == e or end == s for s, e in chosen)
        cost = (end - start) + (len(SEPARATOR) if chosen and not touching else 0)
        if used + cost > cap:
            if not chosen:
                return [(start, start + cap)], True
            break
        bisect.insort(chosen, (start, end))
        used += cost
    return _joined(chosen), False


def _joined(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """``ranges`` (sorted, not overlapping) with every pair that touches made one."""
    out: list[tuple[int, int]] = []
    for start, end in ranges:
        if out and start == out[-1][1]:
            out[-1] = (out[-1][0], end)
        else:
            out.append((start, end))
    return out


#: How recall shows an episode: this label, then the stored summary. Offsets into an
#: episode are measured in the summary alone.
EPISODE_LABEL = "[Episode] "


def stored_text(ref: str, shown: str) -> str:
    """The record's text as stored, from the text a recall row shows."""
    if ref.startswith("ep:") and shown.startswith(EPISODE_LABEL):
        return shown[len(EPISODE_LABEL):]
    return shown


def select(
    text: str, stored_rows: list | None, query_bits, query_grams: set[str], cap: int, query_vec=None
) -> tuple[str, list[tuple[int, int]], bool, list[tuple], list[tuple[int, int]]]:
    """The passages of ``text`` to show: ``(basis, ranges, severed, ranked, spans)``.

    One rule for the recall excerpt and the reconstruct head quote (bug-480: each
    carried its own copy, and they had diverged). ``stored_rows`` is the record's
    current block set, or None to divide the text at read time. ``basis`` is
    'start' when the record divides into one block; its range is then the start.
    """
    from cpersona import reconstruct

    if stored_rows is not None:
        rows, basis, bits, vec = stored_rows, "blocks", query_bits, query_vec
    else:
        divided = blocks.segment(text)
        rows = [(i, s.start, s.end, None) for i, s in enumerate(divided)]
        basis, bits, vec = "lexical", None, None
    if len(rows) <= 1:
        return "start", [(0, min(cap, len(text)))], len(text) > cap, [], []
    spans = [(row[1], row[2]) for row in rows]
    ranked = reconstruct.rank_blocks(text, rows, bits, query_grams, vec)
    ranges, severed = fill_ranges(text, spans, ranked, cap)
    return basis, ranges, severed, ranked, spans


async def for_refs(
    agent_id: str, refs: list[str], query: str, query_vec, cap: int, texts: dict[str, str] | None = None
) -> dict[str, dict]:
    """``ref -> {"excerpt", "basis"}`` for the recall rows named by ``refs``.

    ``query_vec`` is the vector the recall embedded, or None when it has none;
    without it a stored block set is still ranked, lexically. Refs whose record
    is gone are left out.

    ``texts`` maps a ref to the text its recall row already carries (bug-491: each
    record without a current block set was read again, one SELECT per ref, on a
    connection of its own). A ref it leaves out is read, in one query per kind.
    """
    # Imported here: reconstruct imports this package's recall path lazily, and
    # this module is imported by it.
    from cpersona import reconstruct
    from cpersona.database import connection

    parsed = []
    for ref in refs:
        kind, _, number = ref.partition(":")
        if kind in nodes.PARENT_TEXT and number.isdigit():
            parsed.append(SimpleNamespace(ref=ref, kind=kind, row_id=int(number)))
    block_sets = await reconstruct._current_block_sets(agent_id, parsed) if blocks.retrieval_enabled() else {}
    known = {ref: stored_text(ref, shown) for ref, shown in (texts or {}).items() if shown}
    unread = [p for p in parsed if p.ref not in block_sets and p.ref not in known]
    if unread:
        async with connection() as db:
            for kind, (table, column) in nodes.PARENT_TEXT.items():
                ids = [p.row_id for p in unread if p.kind == kind]
                for offset in range(0, len(ids), 500):
                    batch = ids[offset : offset + 500]
                    marks = ",".join("?" for _ in batch)
                    for row_id, text in await db.execute_fetchall(
                        f"SELECT id, {column} FROM {table} WHERE agent_id = ? AND id IN ({marks})",
                        [agent_id, *batch],
                    ):
                        if text:
                            known[f"{kind}:{row_id}"] = text

    query_bits = blocks.pack_bits(list(query_vec)) if query_vec is not None else None
    grams = reconstruct._trigrams(query)
    out: dict[str, dict] = {}
    for p in parsed:
        if p.ref in block_sets:
            text, stored_rows = block_sets[p.ref]
        elif p.ref in known:
            text, stored_rows = known[p.ref], None
        else:
            continue
        basis, ranges, _, _, _ = select(text, stored_rows, query_bits, grams, cap, query_vec)
        out[p.ref] = {"excerpt": SEPARATOR.join(text[s:e] for s, e in ranges), "basis": basis}
    return out
