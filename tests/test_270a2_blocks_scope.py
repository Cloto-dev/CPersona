"""Regression tests: what one record's text can cost the server that holds it.

  bug-971  The divider cut after every full-width sentence mark and every line
           break and nothing joined the pieces again, so the number of blocks a
           record divided into had no bound but its length: a 16,000-character
           record of one-character sentences became 16,000 block rows and 250
           embedding requests on the one queue every agent shares. The cap is
           applied inside the divider, so the builder, the backfill, the health
           check and the read-time division all see the same bounded division.

  bug-976  Settling an end of the confidence span chronologically excluded each
           stamp the caller cannot parse (one SQLite reads, such as 30 February)
           and asked the whole window again, so N such stamps cost N statements
           of about N rows each on the read connection every agent shares, and
           the exclusion list grew past SQLite's bound-parameter limit.

Each test states the correct behaviour and was seen to fail on the unfixed code for
the reason named above, except where a docstring says it guards the fix instead.
"""

import bisect

import pytest
from test_blocks_build import _TempDB

from cpersona import blocks, config, database, generation, memory_handlers, scope_stats, utils
from cpersona.isolation import isolation_where

#: The most blocks one record may divide into. Written out rather than read from the
#: module, so the bound is pinned here and moving it is a decision a test sees.
CAP = 512

AGENT = "agent.u08"


def _assert_partition(text, spans, node_bounds=()):
    assert blocks.covers(text, spans), "the blocks no longer partition the text"
    assert all(s.end - s.start <= blocks.MAX_BLOCK_CHARS for s in spans), "a block exceeds the length limit"
    ends = {s.end for s in spans}
    crossed = [b for b in node_bounds if 0 < b < len(text) and b not in ends]
    assert not crossed, f"a block crosses the node end at {crossed[:3]}"


# --------------------------------------------------------------------------
# bug-971: the divider
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "。" * 16000,
        "a\n" * 8000,
        "x. " * 5333,
        "- 項目\n" * 3200,
        "あ。" * (CAP + 1),
        # A short block left over just before a sentence of the full length: joining
        # the two would pass the length limit.
        "。" * (CAP + 2) + "a" * (blocks.MAX_BLOCK_CHARS - 1) + "。",
    ],
    ids=[
        "full-width-marks",
        "line-breaks",
        "half-width-sentences",
        "list-items",
        "one-past-the-cap",
        "full-length-sentence",
    ],
)
def test_bug_971_one_record_divides_into_at_most_the_cap(text):
    spans = blocks.segment(text)
    assert len(spans) <= CAP, f"{len(spans)} blocks for one record of {len(text)} characters; the cap is {CAP}"
    _assert_partition(text, spans)


def test_bug_971_a_division_at_the_cap_is_left_as_the_structure_drew_it():
    """Guards the fix from below: a record that divides into exactly the cap keeps
    every block the structure drew, so no record under the cap changes. The pieces
    are of two lengths, so a join that ran at the cap would change them."""
    text = "あ。。" * (CAP // 2)
    drawn = [blocks.BlockSpan(i + d, i + e) for i in range(0, len(text), 3) for d, e in ((0, 2), (2, 3))]
    assert len(drawn) == CAP
    assert blocks.segment(text) == drawn


@pytest.mark.parametrize("every", [250, 100], ids=["64-nodes", "160-nodes"])
def test_bug_971_joining_never_crosses_a_node_end(every):
    """Node ends cut joined blocks short, so with 160 nodes the first join still
    leaves more than the cap and the division must be joined further. A record whose
    node ends keep it past the cap even at the length limit is in
    test_bug_971_a_division_that_stays_past_the_cap_ends_at_the_full_join."""
    text = "。" * 16000
    node_bounds = tuple(range(every, 16000, every))
    spans = blocks.segment(text, node_bounds=node_bounds)
    assert len(spans) <= CAP, f"{len(spans)} blocks; the cap is {CAP}"
    _assert_partition(text, spans, node_bounds)


@pytest.mark.parametrize(
    "piece, count",
    [("あ。", CAP + 1), ("- 項目\n", CAP + 1), ("a\n", 2 * CAP - 1), ("Yes. ", 600)],
    ids=["sentences", "list-items", "line-breaks", "half-width-sentences"],
)
def test_bug_971_a_division_past_the_cap_is_joined_only_as_far_as_the_cap_needs(monkeypatch, piece, count):
    """A record less than twice past the cap is joined into blocks of at most two of the
    pieces the structure drew, not into blocks of the length limit: a long list keeps
    blocks that each say one or two things, which is what a block is for."""
    text = piece * count
    joined = blocks.segment(text)
    assert len(joined) <= CAP, f"{len(joined)} blocks for one record of {len(text)} characters; the cap is {CAP}"
    _assert_partition(text, joined)

    monkeypatch.setattr(blocks, "MAX_BLOCKS_PER_RECORD", 10**9)
    drawn = [s.end for s in blocks.segment(text)]
    assert CAP < len(drawn) < 2 * CAP, "the structure alone must draw between the cap and twice it"
    assert {s.end for s in joined} <= set(drawn), "a joined block ends where the structure drew no boundary"
    widest = max(bisect.bisect_right(drawn, s.end) - bisect.bisect_right(drawn, s.start) for s in joined)
    assert widest <= 2, (
        f"a block joins {widest} of the {len(drawn)} pieces the structure drew: "
        "the division was joined further than the cap needs"
    )


def _runs(*runs):
    """Consecutive blocks from the start of the text, given as ``(length, count)`` runs."""
    out, pos = [], 0
    for length, count in runs:
        for _ in range(count):
            out.append(blocks.BlockSpan(pos, pos + length))
            pos += length
    return out


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "text, node_bounds, expected",
    [
        # 616 nodes of 26 one-character sentences or fewer: one block per node.
        ("。" * 16000, tuple(range(26, 16000, 26)), _runs((26, 615), (10, 1))),
        # Sentences of 370 characters: no two fit in one block.
        (("z" * 369 + "。") * 541, (), _runs((370, 541))),
        # One-character sentences ahead of those: they join up to the length limit,
        # which the first, shorter join does not reach.
        ("。" * 7390 + ("z" * 369 + "。") * 541, (), _runs((739, 10), (370, 541))),
    ],
    ids=["many-nodes", "long-record", "long-record-with-a-joinable-head"],
)
def test_bug_971_a_division_that_stays_past_the_cap_ends_at_the_full_join(text, node_bounds, expected):
    """Guards the fix where the cap cannot be met: a record with so many node ends, or
    so long, that blocks of the length limit still outnumber the cap. Its division is
    joined as far as the length limit and the node ends allow, no further and no less,
    and then the join stops: a join that never stops would not return, which the
    timeout turns into a failure. The long record of 370-character sentences divides
    the same way before the fix, because nothing in it can be joined."""
    assert len(expected) > CAP
    assert blocks.covers(text, expected)
    spans = blocks.segment(text, node_bounds=node_bounds)
    assert spans == expected, (
        f"{len(spans)} blocks where joining up to the length limit gives {len(expected)}"
    )


def test_bug_971_a_joined_block_is_forced_exactly_when_its_last_piece_was(monkeypatch):
    """A short sentence left over before a sentence too long for one block joins the
    first piece the length limit cut from that sentence. The joined block ends on that
    forced boundary, so it is forced, and a block whose last piece ends on structure is
    not."""
    text = "あ。" * (CAP + 1) + "a" * 400 + "、" + "a" * 400 + "。"
    joined = blocks.segment(text)
    assert len(joined) <= CAP, f"{len(joined)} blocks for one record of {len(text)} characters; the cap is {CAP}"
    _assert_partition(text, joined)

    monkeypatch.setattr(blocks, "MAX_BLOCKS_PER_RECORD", 10**9)
    drawn = blocks.segment(text)
    assert len(drawn) > CAP
    pieces = {s: [p for p in drawn if s.start < p.end <= s.end] for s in joined}
    assert any(not ps[0].forced and ps[-1].forced for ps in pieces.values()), (
        "no joined block ends on a forced piece after one that is not"
    )
    wrong = [(s, ps[-1].forced) for s, ps in pieces.items() if s.forced != ps[-1].forced]
    assert not wrong, f"a joined block's forced flag differs from its last piece's: {wrong[:2]}"


class _CountingClient:
    """The suite's deterministic client, counting the requests and the texts it gets."""

    def __init__(self, inner):
        self.inner = inner
        self.requests = 0
        self.texts = 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def embed(self, texts):
        self.requests += 1
        self.texts += len(texts)
        return await self.inner.embed(texts)


@pytest.mark.asyncio
async def test_bug_971_a_store_of_one_character_sentences_builds_a_bounded_set(monkeypatch, fake_embedding_client):
    from cpersona import vector

    monkeypatch.setattr(config, "BLOCK_BUILD_ENABLED", True)
    counting = _CountingClient(fake_embedding_client)
    monkeypatch.setattr(vector, "_embedding_client", counting)
    text = "。" * 16000
    async with _TempDB() as tmp:
        result = await memory_handlers.do_store(AGENT, {"content": text})
        assert result["blocks"] == {"status": "queued"}
        before = counting.requests, counting.texts
        await tmp.drain()
        requests, texts = counting.requests - before[0], counting.texts - before[1]

        rows = await tmp.rows(parent_id=result["id"])
        assert len(rows) <= CAP, f"one 16,000-character store wrote {len(rows)} block rows"
        assert texts <= CAP, f"the build embedded {texts} spans"
        assert requests <= -(-CAP // blocks._EMBED_BATCH), f"the build made {requests} embedding requests"
        assert rows and rows[0][1] == 0 and rows[-1][2] == len(text)

        # The bounded set is current, so neither the sweep nor the health check
        # builds it again.
        db = await database.get_db()
        assert await blocks._blocks_current(db, "mem", result["id"], len(text), generation.block_keys())
        stale = await blocks.records_without_current_blocks(db, isolation_where(agent_id=AGENT))
        assert stale == []


# --------------------------------------------------------------------------
# bug-976: the confidence span
# --------------------------------------------------------------------------

GOOD_LO = "2026-03-01T00:00:00+00:00"
GOOD_HI = "2026-08-01T00:00:00+00:00"

#: Unreadable stamps in the "many" case.
MANY = 600


def _page() -> int:
    """Rows the span reader takes per round trip. The reader before the fix had no
    pages, so it reads as 0 there and the tests still run to their own assertions."""
    return getattr(scope_stats, "_SETTLE_PAGE", 0)


class _CountingDb:
    """The read connection, noting every statement the span read issues."""

    def __init__(self, db):
        self._conn = db
        self.statements: list[tuple[str, int]] = []

    async def execute_fetchall(self, sql, params=()):
        self.statements.append((sql, len(params)))
        return await self._conn.execute_fetchall(sql, params)

    def execute(self, sql, params=()):
        self.statements.append((sql, len(params)))
        return self._conn.execute(sql, params)

    def window(self):
        """The statements that settle an end chronologically: ``(count, most parameters)``."""
        settling = [n for sql, n in self.statements if "ORDER BY julianday" in sql]
        return len(settling), max(settling, default=0)


async def _span_with(unreadable: list[str]):
    async with _TempDB():
        db = await database.get_db()
        for i, ts in enumerate([GOOD_LO, "2026-05-01T00:00:00+00:00", GOOD_HI, *unreadable]):
            await db.execute(
                "INSERT INTO memories (agent_id, content, source, metadata, timestamp) VALUES (?, ?, '{}', '{}', ?)",
                (AGENT, f"row {i}", ts),
            )
        await db.commit()
        scope_stats.clear()
        counting = _CountingDb(db)
        span = await scope_stats.get_span(counting, AGENT)
        scope_stats.clear()
        return span, counting.window()


def _thirtieths(year: int, n: int) -> list[str]:
    # 30 February: SQLite reads it as 2 March, the package's parser not at all.
    stamps = [f"{year}-02-30T00:{i // 60:02d}:{i % 60:02d}+00:00" for i in range(n)]
    assert all(utils._parse_timestamp_utc(s) is None for s in stamps)
    return stamps


@pytest.mark.asyncio
@pytest.mark.parametrize("year", [1970, 2099], ids=["oldest-end", "newest-end"])
async def test_bug_976_unreadable_stamps_do_not_multiply_the_settling_statements(year):
    # More than two of the reader's pages, so a re-run per page is seen as well as a
    # re-run per stamp.
    assert MANY > 2 * _page()
    few_span, (few, few_params) = await _span_with(_thirtieths(year, 4))
    many_span, (many, many_params) = await _span_with(_thirtieths(year, MANY))

    assert few_span == many_span == (GOOD_LO, GOOD_HI)
    assert many == few <= 4, (
        f"{few} settling statements with 4 unreadable stamps, {many} with {MANY}: "
        "the window was asked again as the unreadable stamps grew"
    )
    assert many_params == few_params, (
        f"the settling statement grew from {few_params} to {many_params} bound parameters"
    )


@pytest.mark.asyncio
async def test_bug_976_the_span_is_still_settled_chronologically():
    """Guards the fix: with mixed offsets the text order and the time order disagree at
    both ends, and an unreadable stamp sits chronologically past each true end. The span
    is still the chronological one (bug-286) and never an unreadable stamp."""
    oldest = "2026-03-01T03:00:00+09:00"  # 2026-02-28T18:00Z, after GOOD_LO as text
    newest = "2026-07-31T23:00:00-05:00"  # 2026-08-01T04:00Z, before GOOD_HI as text
    async with _TempDB():
        db = await database.get_db()
        stamps = [
            "2026-03-01T00:00:00+00:00",
            oldest,
            "2026-02-28T17:00:00+00:00 ",  # trailing space: SQLite reads it, the parser does not
            "2026-08-01T00:00:00+00:00",
            newest,
            "2026-08-01T05:00:00+00:00 ",
        ]
        for i, ts in enumerate(stamps):
            await db.execute(
                "INSERT INTO memories (agent_id, content, source, metadata, timestamp) VALUES (?, ?, '{}', '{}', ?)",
                (AGENT, f"row {i}", ts),
            )
        await db.commit()
        scope_stats.clear()
        assert await scope_stats.get_span(db, AGENT) == (oldest, newest)
        scope_stats.clear()


@pytest.mark.asyncio
async def test_bug_976_the_span_is_settled_past_a_page_of_unreadable_stamps():
    """Guards the fix: more than a page of unreadable stamps sits chronologically past
    each true end, which has a mixed offset, so the window must be read on past its
    first page to reach it. The span is the chronological one, as before the fix."""
    oldest = "2026-03-01T03:00:00+09:00"  # 2026-02-28T18:00Z
    newest = "2026-07-31T23:00:00-05:00"  # 2026-08-01T04:00Z
    n = 300
    assert n > _page()
    # Trailing space: SQLite reads it, the parser does not.
    before_oldest = [f"2026-02-28T{i // 60:02d}:{i % 60:02d}:00+00:00 " for i in range(n)]
    after_newest = [f"2026-08-01T{5 + i // 60:02d}:{i % 60:02d}:00+00:00 " for i in range(n)]
    assert not any(utils._parse_timestamp_utc(s) for s in before_oldest + after_newest)
    async with _TempDB():
        db = await database.get_db()
        stamps = [GOOD_LO, oldest, GOOD_HI, newest, *before_oldest, *after_newest]
        for i, ts in enumerate(stamps):
            await db.execute(
                "INSERT INTO memories (agent_id, content, source, metadata, timestamp) VALUES (?, ?, '{}', '{}', ?)",
                (AGENT, f"row {i}", ts),
            )
        await db.commit()
        scope_stats.clear()
        assert await scope_stats.get_span(db, AGENT) == (oldest, newest)
        scope_stats.clear()
