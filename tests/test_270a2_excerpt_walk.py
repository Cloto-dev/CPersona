"""The context walks of the excerpt filler (2.7.0a2).

* bug-1031: ``excerpts.fill_ranges`` finds the passages of a recall excerpt and of a
  filled head quote by one context walk per ranked block (``blocks.context_range``).
  A walk that reaches a range already taken is thrown away, and with the cap raised
  above its default nearly every walk on a record of short lines did: each spanned
  hundreds of blocks, so one record cost about a million steps on the event loop.
  The steps are counted here as the blocks every computed range spans.
* bug-972: ``reconstruct.record_passages`` skips its walks by the same rule, and is
  checked here on the records that put the context limit on a skip to the character.
"""

import bisect
import itertools
import random

import pytest
import pytest_asyncio
from test_270a2_reconstruct import _KINDS, _Claim
from test_270a2_reconstruct import _reference as _passages_reference

from cpersona import blocks, config, excerpts, server, session
from cpersona import memory_handlers as M
from cpersona import reconstruct as R
from cpersona.database import get_db

AGENT = "u270a2-excerpt-walk"

#: A matching first line, then short lines that end no sentence.
SHORT_LINES = "zebra1\n" + "x\n" * 7990
#: The same lines with the matching one further in, so the walks of the first lines go
#: forward from the start of the record into the range the matching line takes.
FROM_THE_START = "x\n" * 1450 + "zebra\n" + "x\n" * 6500
#: Sentences each led by a qualifier: every walk follows the qualifiers past the
#: sentence ends, which no shortcut can rule out without walking.
QUALIFIED = ("zebra x." + " but x." * 2300)[:16000]
#: A cap raised above the default of 800 characters.
RAISED = 4000
#: Short lines after a sentence end, and before one: a skip may not treat the
#: sentence end as the end of the run of lines on either side of it.
AFTER_A_SENTENCE_END = "Intro.\n" + "zebra1\n" + "x\n" * 7990
BEFORE_A_SENTENCE_END = "x\n" * 1450 + "zebra\n" + "x\n" * 6500 + "End.\n"
#: A sentence led by a qualifier, then short lines up to the matching one.
QUALIFIER_THEN_LINES = "x" * 699 + "." + " However y\n" + "z\n" * 1200 + "zebra\n" + "q\n" * 800
#: Sentences led by qualifiers on both sides of a second plain sentence.
TWO_CHAINS = "Plain x." + " but x." * 633 + " Plain y." + " but x." * 422


@pytest.fixture(autouse=True)
def _every_line_a_block():
    """Divide without the per-record block cap (bug-971). The walks are bounded on
    records of thousands of blocks, as a block set stored before that cap still holds
    them; the records here are divided that way, so their rows are their lines. Held
    apart from a test's own monkeypatch, which a test may undo."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(blocks, "MAX_BLOCKS_PER_RECORD", 10**9)
        yield


class _Walks:
    """Records the blocks each computed governing range spans: the steps of its walk."""

    def __init__(self, monkeypatch):
        self.walks: list[int] = []
        self._starts: dict[int, tuple[list, list[int]]] = {}
        real = blocks.context_range

        def spy(text, spans, index, *rest):
            out = real(text, spans, index, *rest)
            held = self._starts.get(id(spans))
            if held is None:
                # The spans are kept with their starts, so their id is not reused.
                held = self._starts[id(spans)] = (spans, [s for s, _ in spans])
            starts = held[1]
            self.walks.append(bisect.bisect_left(starts, out[1]) - bisect.bisect_left(starts, out[0]))
            return out

        monkeypatch.setattr(blocks, "context_range", spy)

    @property
    def blocks(self) -> int:
        return sum(self.walks)


def _reference(text: str, spans: list[tuple[int, int]], ranked: list[tuple], cap: int):
    """fill_ranges as 2.7.0a1 ran it: every range that is not skipped because its own
    block is already taken is computed."""
    chosen: list[tuple[int, int]] = []
    used = 0
    for row in ranked:
        block_start, block_end = spans[row[0]]
        before = bisect.bisect_left(chosen, (block_end,))
        if before and chosen[before - 1][1] > block_start:
            continue
        start, end, _ = blocks.context_range(text, spans, row[0])
        before = bisect.bisect_left(chosen, (end,))
        if before and chosen[before - 1][1] > start:
            continue
        touching = any(start == e or end == s for s, e in chosen)
        cost = (end - start) + (len(excerpts.SEPARATOR) if chosen and not touching else 0)
        if used + cost > cap:
            if not chosen:
                return [(start, start + cap)], True
            break
        bisect.insort(chosen, (start, end))
        used += cost
    return excerpts._joined(chosen), False


def _rows(text: str) -> list[tuple]:
    return [(i, s.start, s.end, None) for i, s in enumerate(blocks.segment(text))]


def _inside(ranges, shown) -> bool:
    """Every range of ``ranges`` lies inside one of ``shown``."""
    return all(any(s <= a and b <= e for s, e in shown) for a, b in ranges)


# --- bug-1031: the walks of a record at a raised cap ---------------------------------


@pytest.mark.parametrize(
    "text",
    [SHORT_LINES, FROM_THE_START, AFTER_A_SENTENCE_END, BEFORE_A_SENTENCE_END],
    ids=["short_lines", "from_the_start", "a_sentence_end_before", "a_sentence_end_after"],
)
@pytest.mark.parametrize("stored", [False, True], ids=["divided", "block_set"])
def test_bug_1031_short_lines_at_a_raised_cap_walk_each_block_about_once(monkeypatch, text, stored):
    """A record of the content cap made of short lines, filled to a raised cap: every
    walk the old loop threw away is one that was sure to reach a taken range, so the
    walks span about one block per block of the record, not hundreds, and the excerpt
    is the one the old loop gave."""
    rows = _rows(text)
    assert len(rows) > 7000 and len(text) <= 16000
    grams = R._trigrams("zebra")
    spans = [(row[1], row[2]) for row in rows]
    expected = _reference(text, spans, R.rank_blocks(text, rows, None, grams, None), RAISED)
    walks = _Walks(monkeypatch)
    basis, ranges, severed, _, _ = excerpts.select(text, rows if stored else None, None, grams, RAISED)
    assert basis == ("blocks" if stored else "lexical")
    assert (ranges, severed) == expected
    assert walks.blocks <= 2 * len(rows), f"the walks spanned {walks.blocks} blocks for {len(rows)} blocks"


def test_bug_1031_walks_a_shortcut_cannot_rule_out_stop_at_a_bound(monkeypatch):
    """Walks that follow qualifiers past sentence ends are run; their total stays
    within sixteen blocks per block of the record (plus the last walk started). The
    ranges shown are ones the old loop showed."""
    rows = _rows(QUALIFIED)
    spans = [(row[1], row[2]) for row in rows]
    grams = R._trigrams("zebra")
    expected, _ = _reference(QUALIFIED, spans, R.rank_blocks(QUALIFIED, rows, None, grams, None), RAISED)
    walks = _Walks(monkeypatch)
    _, ranges, severed, _, _ = excerpts.select(QUALIFIED, None, None, grams, RAISED)
    assert walks.blocks <= 16 * len(rows) + max(walks.walks), (walks.blocks, len(rows))
    assert ranges and not severed and _inside(ranges, expected), (ranges, expected)


def _chained(n: int) -> str:
    """A record of ``n`` blocks: a matching sentence, then sentences each led by a qualifier."""
    return "zebra x." + " but x." * (n - 1)


#: The walks of a chained record each span 211 blocks (the context limit over the
#: sentences' 7 characters). 2,110 blocks put the bound of 16 per block on a walk's
#: total exactly; 2,176 blocks put it one block past a walk's total.
@pytest.mark.parametrize("n, short", [(211 * 10, 0), (211 * 10 + 66, 1)], ids=["lands_on_it", "one_short"])
def test_bug_1031_walks_stop_at_sixteen_blocks_per_block(monkeypatch, n, short):
    """The walk that brings the total to sixteen blocks per block of the record still
    gives its range; no block ranked after it is walked. The order is one a block's
    stored vector can give: the matching block, blocks whose walks reach its range,
    then blocks far apart whose ranges overlap nothing."""
    text = _chained(n)
    rows = _rows(text)
    spans = [(row[1], row[2]) for row in rows]
    assert len(rows) == n
    bound = 16 * n
    # The matching block's walk, then walks thrown away, so the first far block's walk
    # brings the total to the bound (or to one block short of it, so the second's does).
    thrown = bound // 211 - 2
    order = [rows[0], *rows[211 : 211 + thrown], *(rows[f] for f in (800, 1100, 1400, 1700))]
    cap = 16000
    # Every row of the order is walked by the old loop, and nothing stops it early.
    reference = _Walks(monkeypatch)
    every, _ = _reference(text, spans, order, cap)
    monkeypatch.undo()
    assert len(reference.walks) == len(order) and len(every) == 5, (len(reference.walks), every)
    done = list(itertools.accumulate(reference.walks, initial=0))
    walked = next(i for i, total in enumerate(done) if total >= bound)
    # The fixture: one walk's total lands on the bound, or one block short of it.
    assert bound - short in done and walked < len(order)
    expected = _reference(text, spans, order[:walked], cap)
    assert len(expected[0]) == 2 + short, expected

    walks = _Walks(monkeypatch)
    out = excerpts.fill_ranges(text, spans, order, cap)
    assert walks.walks == reference.walks[:walked], (len(walks.walks), walked)
    assert out == expected


def test_bug_1031_a_sentence_led_by_a_qualifier_is_walked(monkeypatch):
    """A walk that reaches the start of a sentence led by a qualifier goes on back into
    the sentence before, and from there the context limit can stop it short of the
    range taken after it, so it must run. Here it gives the first range shown;
    skipping it left that range out of the excerpt."""
    text = "x" * 699 + "." + " However y\n" + "z\n" * 1200 + "zebra\n" + "q\n" * 800
    rows = _rows(text)
    spans = [(row[1], row[2]) for row in rows]
    assert text[spans[1][0] : spans[1][1]].startswith(" However")
    zebra = next(row for row in rows if text[row[1] : row[2]].startswith("zebra"))
    order = [zebra] + [row for row in rows if row[0] not in (0, zebra[0])] + [rows[0]]
    expected = _reference(text, spans, order, RAISED)
    assert expected[0][0][0] == 0 and len(expected[0]) == 2, expected
    assert excerpts.fill_ranges(text, spans, order, RAISED) == expected


def _qualifier_case():
    """The record, its rows and an order: the matching block, a z line, then the
    sentence led by the qualifier and the sentence before it. The z line's walk goes
    back to the start of its sentence, ' However y', and on into the sentence before;
    read from the z line alone, the text up to the taken range shows no qualifier."""
    text = QUALIFIER_THEN_LINES
    rows = _rows(text)
    spans = [(row[1], row[2]) for row in rows]
    assert text[spans[1][0] : spans[1][1]].startswith(" However")
    zebra = next(row for row in rows if text[row[1] : row[2]].startswith("zebra"))
    return text, rows, spans, [zebra, rows[385], rows[1], rows[0]]


def test_bug_1031_a_qualifier_is_read_from_the_start_of_the_sentence():
    """The qualifier that keeps a walk running leads the sentence the walk starts in.
    The excerpt is the old loop's, whose first range starts where that sentence does."""
    text, _, spans, order = _qualifier_case()
    expected = _reference(text, spans, order, 16000)
    assert len(expected[0]) == 2 and expected[0][0][0] == spans[1][0], expected
    assert excerpts.fill_ranges(text, spans, order, 16000) == expected


def test_bug_972_record_passages_reads_a_qualifier_from_the_start_of_the_sentence(monkeypatch):
    text, rows, _, order = _qualifier_case()
    expected = _passages_reference(text, rows, order, 800)
    monkeypatch.setattr(R, "rank_blocks", lambda *args: order)
    _, _, passages = R.record_passages(_Claim(text), None, None, set(), None, 800)
    assert passages == expected


def _two_chains_case(monkeypatch):
    """The record, its rows, an order and how many of its blocks are walked before
    the bound stops the walks. The first block's walk takes a range late in the
    record; the blocks ranked next lie before it, led by qualifiers, so each walk runs
    and is thrown away; the block ranked last sits at the start of the record. The old
    loop walks every block of the order and shows a range for the last one too."""
    text = TWO_CHAINS
    rows = _rows(text)
    spans = [(row[1], row[2]) for row in rows]
    plain = 634
    assert len(rows) == 1057 and text[spans[plain][0] : spans[plain][1]] == " Plain y."
    order = [rows[plain + 311], *rows[plain + 1 : plain + 101], rows[1]]
    reference = _Walks(monkeypatch)
    every, _ = _reference(text, spans, order, 16000)
    monkeypatch.undo()
    assert len(reference.walks) == len(order) and len(every) == 2, (len(reference.walks), every)
    done = list(itertools.accumulate(reference.walks, initial=0))
    walked = next(i for i, total in enumerate(done) if total >= 16 * len(rows))
    assert walked < len(order) - 1, walked
    return text, rows, spans, order, reference.walks, walked


def test_bug_1031_walks_with_nothing_taken_before_them_count_toward_the_bound(monkeypatch):
    """The walks of blocks that lie before every taken range count toward the bound as
    the others do: the block at the start of the record is not walked, and gives no range."""
    text, _, spans, order, walks_before, walked = _two_chains_case(monkeypatch)
    expected = _reference(text, spans, order[:walked], 16000)
    assert len(expected[0]) == 1, expected
    walks = _Walks(monkeypatch)
    assert excerpts.fill_ranges(text, spans, order, 16000) == expected
    assert walks.walks == walks_before[:walked], (len(walks.walks), walked)


def test_bug_972_record_passages_counts_walks_with_nothing_taken_before_them(monkeypatch):
    text, rows, _, order, walks_before, walked = _two_chains_case(monkeypatch)
    expected = _passages_reference(text, rows, order[:walked], 800)
    monkeypatch.setattr(R, "rank_blocks", lambda *args: order)
    walks = _Walks(monkeypatch)
    _, _, passages = R.record_passages(_Claim(text), None, None, set(), None, 800)
    assert passages == expected
    assert walks.walks == walks_before[:walked], (len(walks.walks), walked)


# --- the context limit decides a skip, to the character ------------------------------


def _limit_case(side: str, past: int):
    """A record, its rows and an order of two blocks: the first block's walk takes a
    range, and the second block's walk runs through lines that end no sentence towards
    it. The blocks from the second block up to the taken range span the context limit
    plus ``past`` characters, so the walk reaches the range when ``past`` is 0 and stops
    one block short of it when ``past`` is 1.

    backward: lines of 2 characters from the start; the walk of the first line takes
    the limit's worth of them, and a later line walks back towards that range. One line
    of 3 characters between them adds the character.
    forward: a sentence end, then lines; the walk of the last line takes the limit's
    worth of them from the end, and the line after the sentence end walks forward
    towards that range. That line carries the newline before it, so it is 4 characters
    long or 3, which moves the lines after it, and so the taken range, by one character.
    """
    if side == "backward":
        text = "x\n" * 800 + "y" * (1 + past) + "\n" + "x\n" * 1500
    else:
        text = "e.\n" + "y" * (2 - past) + "\n" + "x\n" * (1475 + past)
    rows = _rows(text)
    spans = [(row[1], row[2]) for row in rows]
    starts = [start for start, _ in spans]
    if side == "backward":
        order = [rows[0], rows[1476]]
        taken = blocks.context_range(text, spans, 0)[:2]
        span = spans[1476][1] - starts[bisect.bisect_left(starts, taken[1]) - 1]
    else:
        order = [rows[-1], rows[1]]
        assert blocks._ends_a_sentence(text[spans[0][0] : spans[0][1]]), spans[:2]
        taken = blocks.context_range(text, spans, len(rows) - 1)[:2]
        span = spans[bisect.bisect_left(starts, taken[0])][1] - spans[1][0]
    assert span == blocks.BLOCK_CONTEXT_CHARS + past, (span, blocks.BLOCK_CONTEXT_CHARS)
    # The old loop shows the second walk's range exactly when it stops short.
    shown, _ = _reference(text, spans, order, 16000)
    assert (shown == [taken]) == (past == 0), (shown, taken)
    return text, rows, spans, order


@pytest.mark.parametrize("past", [0, 1], ids=["at_the_limit", "one_past"])
@pytest.mark.parametrize("side", ["backward", "forward"])
def test_bug_1031_the_context_limit_decides_a_skip_to_the_character(monkeypatch, side, past):
    """A walk is skipped only when the context limit lets it reach the taken range.
    Where the blocks up to that range span the limit exactly, the walk would reach it
    and is not run; one character more, and the walk runs and gives a range that
    touches the taken one, so the excerpt is the old loop's either way."""
    text, _, spans, order = _limit_case(side, past)
    expected = _reference(text, spans, order, 16000)
    walks = _Walks(monkeypatch)
    assert excerpts.fill_ranges(text, spans, order, 16000) == expected
    assert len(walks.walks) == 1 + past, walks.walks


@pytest.mark.parametrize("past", [0, 1], ids=["at_the_limit", "one_past"])
@pytest.mark.parametrize("side", ["backward", "forward"])
def test_bug_972_record_passages_skips_by_the_context_limit_to_the_character(monkeypatch, side, past):
    """record_passages skips its walks by the same rule (bug-972), on the same records:
    the walk at the limit is not run, the one a character past it runs and gives its
    passage, and the passages are the old loop's."""
    text, rows, _, order = _limit_case(side, past)
    expected = _passages_reference(text, rows, order, 800)
    monkeypatch.setattr(R, "rank_blocks", lambda *args: order)
    walks = _Walks(monkeypatch)
    _, _, passages = R.record_passages(_Claim(text), None, None, set(), None, 800)
    assert passages == expected
    assert len(walks.walks) == 1 + past, walks.walks


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_bug_1031_excerpts_are_unchanged_below_the_bound(kind):
    """The old loop and the new one give the same excerpt on generated records, at the
    default cap and at raised ones, for the order a query ranks the blocks in and for
    orders no query would give."""
    rng = random.Random(f"bug-1031/{kind}")
    compared = 0
    for size in (1200, 3000, 8000):
        text = _KINDS[kind](rng, size)
        rows = _rows(text)
        assert len(rows) > 1, kind
        spans = [(row[1], row[2]) for row in rows]
        middle = text[rows[len(rows) // 2][1] : rows[len(rows) // 2][2]]
        orders = [R.rank_blocks(text, rows, None, R._trigrams(query), None) for query in ("zebra", "kiwi orchard", middle)]
        shuffled = list(rows)
        rng.shuffle(shuffled)
        orders += [shuffled, list(reversed(rows))]
        # A cap of the record's whole length only below the largest size: the old loop
        # it is compared with walks the short lines at that size for seconds.
        for order in orders:
            for cap in (400, 800, RAISED, 16000) if size < 8000 else (400, 800, RAISED):
                assert excerpts.fill_ranges(text, spans, order, cap) == _reference(text, spans, order, cap), (
                    f"{kind} at {size} characters, cap {cap}"
                )
                compared += 1
    assert compared == 2 * 5 * 4 + 5 * 3


# --- end to end ----------------------------------------------------------------------


@pytest_asyncio.fixture
async def clean_db():
    session.reset_pauses_for_tests()
    db = await get_db()
    for table in ("memories", "episodes", "profiles", "pending_memory_tasks", "entities",
                  "entity_aliases", "entity_mentions", "relations", "record_nodes"):
        await db.execute(f"DELETE FROM {table}")
    await db.execute(
        "DELETE FROM sqlite_sequence WHERE name IN "
        "('memories','episodes','profiles','pending_memory_tasks','entities','relations')"
    )
    await db.commit()
    yield db
    session.reset_pauses_for_tests()


TEXTS = [f"zebra{i}\n" + "x\n" * 7990 for i in range(3)]


async def _store(texts: list[str]) -> None:
    for i, text in enumerate(texts):
        out = await M.do_store(AGENT, {"content": text, "source": {"type": "User", "id": f"writer-{i}"}})
        assert out["result"] == "stored" and not out.get("truncated"), out


@pytest.mark.asyncio
async def test_bug_1031_recall_excerpts_at_a_raised_cap_walk_linearly(clean_db, monkeypatch):
    """A record of short lines, recalled with the excerpt raised to 4,000 characters."""
    await _store(TEXTS[:1])
    monkeypatch.setattr(config, "RECALL_EXCERPT_CHARS", RAISED)
    walks = _Walks(monkeypatch)
    result = await server.do_recall_boundary(AGENT, "zebra", 10, False, "", [], None, "")
    (message,) = result.get("messages", [])
    assert message.get("content_truncated") and len(message.get("excerpt", "")) > 800, message
    total = len(blocks.segment(TEXTS[0]))
    assert walks.blocks <= 2 * total, f"the walks spanned {walks.blocks} blocks for {total}"


@pytest.mark.asyncio
async def test_bug_1031_reconstruct_head_quotes_at_a_raised_size_walk_linearly(clean_db, monkeypatch):
    """The same records quoted by reconstruct with head quotes raised to 4,000 characters."""
    await _store(TEXTS)
    monkeypatch.setattr(config, "RECONSTRUCT_QUOTE_CHARS", RAISED)
    walks = _Walks(monkeypatch)
    result = await R.do_reconstruct(AGENT, "zebra", budget=20000)
    items = result.get("items", [])
    assert len(items) >= 2 and all(len(item["content"]) > 800 for item in items), result
    total = len(items) * len(blocks.segment(TEXTS[0]))
    assert walks.blocks <= 2 * total, f"the walks spanned {walks.blocks} blocks for {total}"
