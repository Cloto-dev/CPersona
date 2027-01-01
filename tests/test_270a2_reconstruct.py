"""Bounds on what one reconstruct call computes for the records it quotes (2.7.0a2).

* bug-972: the candidate passages of a long record are found by one context walk per
  ranked block (``blocks.context_range``). A walk that reaches a range already taken
  is thrown away, and on a record of short lines nearly every walk did: each spanned
  hundreds of blocks, so one record of the content cap cost millions of steps on the
  event loop. The steps are counted here as the blocks every computed range spans.
* bug-988: a ``mode="pro"`` call names no character budget, so its payload sequence is
  every passage of every head record. The whole of it was assembled and tokenized
  before the cap's search began, and the search tokenized prefixes of it again. The
  characters tokenized at once are bounded here by what the cap can hold.
"""

import bisect
import random

import pytest
import pytest_asyncio

from cpersona import blocks, config, session, tokens, utils
from cpersona import memory_handlers as M
from cpersona import reconstruct as R
from cpersona.database import get_db

AGENT = "u270a2-reconstruct"

#: The record of bug-972: a matching first line, then short lines that end no sentence.
SHORT_LINES = "zebra1\n" + "x\n" * 7990
#: The same lines with the matching one further in, so the walks of the first lines go
#: forward from the start of the record into the range the matching line takes.
FROM_THE_START = "x\n" * 1450 + "zebra\n" + "x\n" * 6500
#: Sentences each led by a qualifier: every walk follows the qualifiers past the
#: sentence ends, which no shortcut can rule out without walking.
QUALIFIED = ("zebra x." + " but x." * 2300)[:16000]


class _Claim:
    def __init__(self, content):
        self.ref, self.kind, self.content = "mem:1", "mem", content


class _Walks:
    """Counts the blocks every computed governing range spans: the steps of its walk."""

    def __init__(self, monkeypatch):
        self.blocks = 0
        self.calls = 0
        self._starts: dict[int, tuple[list, list[int]]] = {}
        real = blocks.context_range

        def spy(text, spans, index, *rest):
            out = real(text, spans, index, *rest)
            held = self._starts.get(id(spans))
            if held is None:
                # The spans are kept with their starts, so their id is not reused.
                held = self._starts[id(spans)] = (spans, [s for s, _ in spans])
            starts = held[1]
            self.calls += 1
            self.blocks += bisect.bisect_left(starts, out[1]) - bisect.bisect_left(starts, out[0])
            return out

        monkeypatch.setattr(blocks, "context_range", spy)


def _reference(text: str, rows: list[tuple], ranked: list[tuple], cap: int) -> list[tuple]:
    """record_passages' loop as 2.7.0a1 ran it: every range that is not skipped
    because its own block is already taken is computed."""
    spans = [(row[1], row[2]) for row in rows]
    passages: list[tuple] = []
    governed: list[tuple[int, int]] = []
    for row in ranked:
        before = bisect.bisect_left(governed, (row[2],))
        if before and governed[before - 1][1] > row[1]:
            continue
        start, end, _ = blocks.context_range(text, spans, row[0])
        before = bisect.bisect_left(governed, (end,))
        if before and governed[before - 1][1] > start:
            continue
        bisect.insort(governed, (start, end))
        passages.append((start, start + cap, None, end) if end - start > cap else (start, end, None, None))
    return passages


# --- bug-972: the context walks of a record ----------------------------------------


@pytest.mark.parametrize("text", [SHORT_LINES, FROM_THE_START], ids=["short_lines", "from_the_start"])
@pytest.mark.parametrize("stored", [False, True], ids=["divided", "block_set"])
def test_bug_972_short_lines_walk_each_block_about_once(monkeypatch, text, stored):
    """A record of the content cap made of short lines: every walk the old loop threw
    away is one that was sure to reach a taken range, so the walks span about one
    block per block of the record, not hundreds."""
    # A block set stored before the per-record block cap (bug-971) still holds every
    # short line as a block, and the walk bound must hold for it: divide without the cap.
    monkeypatch.setattr(blocks, "MAX_BLOCKS_PER_RECORD", len(text))
    rows = [(i, s.start, s.end, None) for i, s in enumerate(blocks.segment(text))]
    assert len(rows) > 7000 and len(text) <= 16000
    walks = _Walks(monkeypatch)
    entry = (text, rows) if stored else None
    _, basis, passages = R.record_passages(_Claim(text), entry, None, R._trigrams("zebra"), None, 800)
    assert basis == ("blocks" if stored else "lexical") and passages
    assert walks.blocks <= 2 * len(rows), f"the walks spanned {walks.blocks} blocks for {len(rows)} blocks"


def test_bug_972_walks_a_shortcut_cannot_rule_out_stop_at_a_bound(monkeypatch):
    """Walks that follow qualifiers past sentence ends are run; their total stays
    within sixteen blocks per block of the record (plus the last walk started). Most
    of them overlap a taken range and are thrown away; the passages kept are the first
    ones the old loop gave, in its order."""
    rows = [(i, s.start, s.end, None) for i, s in enumerate(blocks.segment(QUALIFIED))]
    grams = R._trigrams("zebra")
    expected = _reference(QUALIFIED, rows, R.rank_blocks(QUALIFIED, rows, None, grams, None), 800)
    walks = _Walks(monkeypatch)
    _, _, passages = R.record_passages(_Claim(QUALIFIED), None, None, grams, None, 800)
    assert walks.blocks <= 16 * len(rows) + blocks.BLOCK_CONTEXT_CHARS, (walks.blocks, len(rows))
    assert passages and passages == expected[: len(passages)], (passages[:3], expected[:3])


def _lines(rng, make, n):
    out: list[str] = []
    while sum(map(len, out)) < n:
        out.append(make(rng))
    return "".join(out)[:n]


_WORDS = "alpha beta gamma delta kiwi orchard rollback release deploy note item plan".split()


def _sentence(rng):
    words = " ".join(rng.choice(_WORDS) for _ in range(rng.randint(3, 14)))
    return words.capitalize() + rng.choice([".", ".", "?", "!"])


_KINDS = {
    "short_lines": lambda rng, n: ("zebra1\n" + "x\n" * n)[:n],
    "short_lines_inside": lambda rng, n: ("x\n" * (n // 4) + "zebra\n" + "x\n" * n)[:n],
    "word_list": lambda rng, n: _lines(rng, lambda r: f"{r.choice(_WORDS)}\n", n),
    "key_values": lambda rng, n: _lines(rng, lambda r: f"{r.choice(_WORDS)}: {r.randint(0, 99)}\n", n),
    "code": lambda rng, n: _lines(
        rng, lambda r: "    " * r.randint(0, 3) + f"{r.choice(_WORDS)} = f({r.randint(0, 9)})\n", n
    ),
    "prose": lambda rng, n: _lines(rng, lambda r: _sentence(r) + r.choice([" ", " ", "\n\n"]), n),
    "lists_after_sentences": lambda rng, n: _lines(
        rng, lambda r: _sentence(r) + "\n" + "".join(f"- {r.choice(_WORDS)}\n" for _ in range(r.randint(2, 60))), n
    ),
    "qualified": lambda rng, n: _lines(
        rng,
        lambda r: r.choice(["However, ", "but ", "Except ", "ただし、", ""]) + _sentence(r) + r.choice([" ", "\n"]),
        n,
    ),
    "terminators": lambda rng, n: ("zebra" + "。" * n)[:n],
    "japanese": lambda rng, n: _lines(
        rng, lambda r: "".join(r.choice("あいうえおかきくけこ") for _ in range(r.randint(2, 30))) + r.choice("。、！\n"), n
    ),
}


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_bug_972_passages_are_unchanged_below_the_bound(monkeypatch, kind):
    """The old loop and the new one give the same passages on generated records, for
    the order a query ranks the blocks in and for orders no query would give."""
    rng = random.Random(f"bug-972/{kind}")
    for size in (1200, 3000):
        text = _KINDS[kind](rng, size)
        rows = [(i, s.start, s.end, None) for i, s in enumerate(blocks.segment(text))]
        assert len(rows) > 1, kind
        orders = [
            R.rank_blocks(text, rows, None, R._trigrams(query), None)
            for query in ("zebra", "kiwi orchard", text[rows[len(rows) // 2][1] : rows[len(rows) // 2][2]])
        ]
        shuffled = list(rows)
        rng.shuffle(shuffled)
        orders += [shuffled, list(reversed(rows))]
        for order in orders:
            expected = _reference(text, rows, order, 800)
            monkeypatch.setattr(R, "rank_blocks", lambda *args, order=order: order)
            _, _, passages = R.record_passages(_Claim(text), None, None, set(), None, 800)
            monkeypatch.undo()
            assert passages == expected, f"{kind} at {size} characters"


def test_bug_972_a_sentence_led_by_a_qualifier_is_walked(monkeypatch):
    """A walk that reaches the start of a sentence led by a qualifier goes on back into
    the sentence before, and from there the context limit can stop it short of the
    range taken after it, so it must run. Here it gives the second passage; skipping
    it moved that passage behind the ones the lines after the taken range give."""
    text = "x" * 699 + "." + " However y\n" + "z\n" * 1200 + "zebra\n" + "q\n" * 800
    rows = [(i, s.start, s.end, None) for i, s in enumerate(blocks.segment(text))]
    assert text[rows[1][1] : rows[1][2]].startswith(" However")
    zebra = next(row for row in rows if text[row[1] : row[2]].startswith("zebra"))
    order = [zebra] + [row for row in rows if row[0] not in (0, zebra[0])] + [rows[0]]
    expected = _reference(text, rows, order, 800)
    assert expected[1][0] == 0, expected[:3]
    monkeypatch.setattr(R, "rank_blocks", lambda *args: order)
    _, _, passages = R.record_passages(_Claim(text), None, None, set(), None, 800)
    assert passages == expected


# --- end to end --------------------------------------------------------------------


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


async def _store(texts: list[str]) -> None:
    for i, text in enumerate(texts):
        out = await M.do_store(AGENT, {"content": text, "source": {"type": "User", "id": f"writer-{i}"}})
        assert out["result"] == "stored" and not out.get("truncated"), out


@pytest.mark.asyncio
async def test_bug_972_pro_call_over_short_line_records_walks_linearly(clean_db, monkeypatch):
    """The claim's shape end to end: records of short lines quoted by a mode call."""
    texts = [f"zebra{i}\n" + "x\n" * 7990 for i in range(3)]
    await _store(texts)
    walks = _Walks(monkeypatch)
    result = await R.do_reconstruct(AGENT, "zebra", mode="pro")
    assert len(result.get("items", [])) == len(texts), result
    total = sum(len(blocks.segment(text)) for text in texts)
    assert walks.blocks <= 2 * total, f"the walks spanned {walks.blocks} blocks for {total}"


# --- bug-988: what a mode call tokenizes --------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "records, length, content_cap",
    [(8, 15900, None), (10, 31800, 32000)],
    ids=["content_cap", "raised_content_cap"],
)
async def test_bug_988_pro_tokenizes_no_more_than_its_cap_can_hold(clean_db, monkeypatch, records, length, content_cap):
    """Records of one-character sentences make a Pro sequence of 120,000 characters
    and more (over 300,000 where an operator raised the content cap, so the search's
    first budgets lie past the ceiling too). No text tokenized is longer than the
    cap's 5,000 tokens at 16 characters a token plus the response's own fields, and
    the answer still fills the cap."""
    if content_cap:
        monkeypatch.setattr(utils, "MAX_CONTENT_LENGTH", content_cap)
    texts = ["zebra" + chr(0x4E00 + i) + "。" * length for i in range(records)]
    await _store(texts)
    tokenized: list[int] = []
    real = tokens.count

    def count(text):
        tokenized.append(len(text))
        return real(text)

    monkeypatch.setattr(tokens, "count", count)
    result = await R.do_reconstruct(AGENT, "zebra", mode="pro")
    assert result.get("items") and result["used_tokens"] <= result["cap"] == 5000, result
    assert max(tokenized) <= 5000 * 16 + 10_000, f"{max(tokenized)} characters tokenized at once"


def _prose(rng, n):
    return _lines(rng, lambda r: _sentence(r) + r.choice([" ", " ", "\n\n"]), n)


_STORES = {
    # Long records: the sequence runs far past the ceiling and the cap cuts it.
    "long_prose": lambda rng: [f"zebra {i}. " + _prose(rng, rng.randint(6000, 15000)) for i in range(15)]
    + [f"zebra note {i}." for i in range(4)],
    "lists_and_code": lambda rng: [
        f"zebra {i}\n" + _KINDS[rng.choice(["key_values", "code", "lists_after_sentences", "word_list"])](rng, 15000)
        for i in range(15)
    ],
    "terminators": lambda rng: ["zebra" + chr(0x4E00 + i) + "。" * 15900 for i in range(8)],
    # Short records: the whole sequence is under the ceiling.
    "short": lambda rng: [f"zebra {i}. " + _prose(rng, rng.randint(200, 3000)) for i in range(15)],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("store", sorted(_STORES))
async def test_bug_988_pro_answer_is_unchanged_by_the_ceiling(clean_db, monkeypatch, store):
    """The same Pro call with the ceiling and without it returns the same response on
    generated stores, whether or not its sequence runs past the ceiling. Each call has
    a session of its own, so both carry the notices a first call is told; the one a
    store's user is told once, whichever call comes first, is left out of both."""
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", False)
    await _store(_STORES[store](random.Random(f"bug-988/{store}")))
    bounded = await R.do_reconstruct(AGENT, "zebra kiwi orchard", mode="pro", session_key="bounded")
    tokenized: list[int] = []
    real = tokens.count
    monkeypatch.setattr(tokens, "count", lambda text: tokenized.append(len(text)) or real(text))
    monkeypatch.setattr(R, "MODE_CHARS_PER_TOKEN", 10**9)
    unbounded = await R.do_reconstruct(AGENT, "zebra kiwi orchard", mode="pro", session_key="unbounded")
    assert bounded.get("items") and bounded == unbounded
    # The long stores do reach past the ceiling, so the comparison is not empty.
    assert (max(tokenized) > 5000 * 16) == (store != "short"), max(tokenized)
