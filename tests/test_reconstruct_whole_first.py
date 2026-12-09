"""Mode lite quotes only the first item's record whole.

Under the "whole" sequence (every mode) a record no longer than a quote is quoted whole
and joins the floor. In mode lite, the records of later items are divided into passages
when their block set has two blocks or more; a later record of one block stays whole but
carries that block's cosine and is left to the evidence order; a later record with no
block set has no score and keeps its place in the floor. Mode pro, and a call without a
mode, keep the floor of every short record within their reach.
"""
import numpy as np
import pytest

from cpersona import config
from cpersona import reconstruct as R
from tests.test_2618_held_short_record_floor import _store
from tests.test_keyword_seats import AGENT, _fresh  # noqa: F401


def _claim(text):
    return R._Candidate({"ref": "mem:1", "content": text}, rank=0)


def _short_record():
    text = "First sentence here. Second sentence there. Third one."
    a, b = text.index("Second"), text.index("Third")
    far = np.array([0, 127, 0, 0], dtype=np.int8).tobytes()   # cosine 0 with the query
    near = np.array([127, 0, 0, 0], dtype=np.int8).tobytes()  # cosine 1
    mid = np.array([90, 90, 0, 0], dtype=np.int8).tobytes()   # cosine about 0.707
    rows = [(0, 0, a, None, far), (1, a, b, None, near), (2, b, len(text), None, mid)]
    q = np.zeros(4, dtype=np.float32)
    q[0] = 1.0
    return text, rows, q


# --- record_passages ---

def test_a_short_record_is_whole_and_unscored_without_divide_short():
    text, rows, q = _short_record()
    assert R.record_passages(_claim(text), (text, rows), None, set(), q, 800) == (
        text, "whole", [(0, len(text), None, None)]
    )


def test_divide_short_divides_a_short_record_of_several_blocks_into_scored_passages():
    text, rows, q = _short_record()
    got_text, basis, passages = R.record_passages(_claim(text), (text, rows), None, set(), q, 800, divide_short=True)
    assert (got_text, basis) == (text, "blocks")
    assert len(passages) >= 1
    assert all(0 <= s < e <= len(text) for s, e, _, _ in passages)
    # No passage is the whole record and none is cut: the record fits one quote.
    assert all((s, e) != (0, len(text)) for s, e, _, _ in passages)
    assert all(cut is None for _, _, _, cut in passages)
    assert all(c is not None for _, _, c, _ in passages)
    # The closest block leads.
    assert passages[0][2] == pytest.approx(1.0, abs=1e-6)
    assert passages[0][0] <= text.index("Second") < passages[0][1]


def test_divide_short_leaves_a_record_of_one_block_whole_with_its_cosine():
    text = "One sentence only."
    vec = np.array([90, 90, 0, 0], dtype=np.int8).tobytes()
    q = np.zeros(4, dtype=np.float32)
    q[0] = 1.0
    got = R.record_passages(_claim(text), (text, [(0, 0, len(text), None, vec)]), None, set(), q, 800, divide_short=True)
    assert got[:2] == (text, "whole")
    assert got[2][0][:2] == (0, len(text)) and got[2][0][3] is None
    assert got[2][0][2] == pytest.approx(0.7071, abs=1e-3)


def test_divide_short_leaves_a_record_without_a_block_set_whole_and_unscored():
    text, _, q = _short_record()
    assert R.record_passages(_claim(text), None, None, set(), q, 800, divide_short=True) == (
        text, "whole", [(0, len(text), None, None)]
    )


def test_divide_short_does_not_change_a_record_longer_than_a_quote():
    text, rows, q = _short_record()
    assert R.record_passages(_claim(text), (text, rows), None, set(), q, 30, divide_short=True) == R.record_passages(
        _claim(text), (text, rows), None, set(), q, 30
    )


# --- the call: who is divided, and who joins the floor ---

def _spy(monkeypatch, fake_records=None):
    seen = {"divide": [], "whole": None}
    real_passages, real_order = R.record_passages, R.whole_order

    def passages(claim, *args, divide_short=False, **kwargs):
        seen["divide"].append(divide_short)
        if fake_records is not None:
            return fake_records[len(seen["divide"]) - 1]
        return real_passages(claim, *args, divide_short=divide_short, **kwargs)

    def order(records, whole):
        seen["whole"] = list(whole)
        return real_order(records, whole)

    monkeypatch.setattr(R, "record_passages", passages)
    monkeypatch.setattr(R, "whole_order", order)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, divided_after_first", [("lite", True), ("pro", False)])
async def test_only_lite_divides_the_records_after_the_first_item(monkeypatch, mode, divided_after_first):
    await _store(monkeypatch)
    seen = _spy(monkeypatch)
    await R.do_reconstruct(AGENT, "apples orchard", count=3, mode=mode)
    assert len(seen["divide"]) >= 3, seen
    assert seen["divide"] == [False] + [divided_after_first] * (len(seen["divide"]) - 1), seen


def _fake_records():
    # In item order: the first item's short record, a later record of one scored block,
    # a later record with no block set, a divided record, then short unscored records.
    return [
        ("a" * 10, "whole", [(0, 10, None, None)]),
        ("b" * 10, "whole", [(0, 10, 0.5, None)]),
        ("c" * 10, "whole", [(0, 10, None, None)]),
        ("d" * 20, "blocks", [(0, 10, 0.9, None), (10, 20, 0.1, None)]),
    ] + [("e" * 10, "whole", [(0, 10, None, None)])] * 30


@pytest.mark.asyncio
async def test_in_lite_only_the_first_item_and_unscored_records_join_the_floor(monkeypatch):
    await _store(monkeypatch)
    seen = _spy(monkeypatch, _fake_records())
    await R.do_reconstruct(AGENT, "apples orchard", count=3, mode="lite")
    n = len(seen["divide"])
    assert n >= 4, seen
    assert seen["whole"][:4] == [True, False, True, False], seen
    # Lite's floor reaches every item.
    assert seen["whole"][4:] == [True] * (n - 4), seen


@pytest.mark.asyncio
async def test_pro_keeps_every_short_record_within_its_reach_in_the_floor(monkeypatch):
    await _store(monkeypatch)
    seen = _spy(monkeypatch, _fake_records())
    await R.do_reconstruct(AGENT, "apples orchard", count=3, mode="pro")
    n = len(seen["divide"])
    assert n >= 4, seen
    assert seen["whole"][:4] == [True, True, True, False], seen
    assert seen["whole"][4:] == [i < R.PRO_WHOLE_FLOOR_ITEMS for i in range(4, n)], seen


@pytest.mark.asyncio
async def test_a_call_without_a_mode_keeps_the_floor_of_short_records(monkeypatch):
    await _store(monkeypatch)
    monkeypatch.setattr(config, "RECONSTRUCT_SEQUENCE", "whole")
    seen = _spy(monkeypatch, _fake_records())
    await R.do_reconstruct(AGENT, "apples orchard", count=3)
    assert seen["divide"] and not any(seen["divide"]), seen
    assert seen["whole"][:4] == [True, True, True, False], seen


@pytest.mark.asyncio
async def test_the_evidence_sequence_divides_nothing_and_has_no_floor(monkeypatch):
    await _store(monkeypatch)
    monkeypatch.setattr(config, "RECONSTRUCT_SEQUENCE", "evidence")
    seen = _spy(monkeypatch)
    await R.do_reconstruct(AGENT, "apples orchard", count=3)
    assert seen["divide"] and not any(seen["divide"]), seen
    assert seen["whole"] is None


@pytest.mark.asyncio
async def test_without_a_block_index_lite_answers_as_the_floor_of_every_short_record(monkeypatch):
    await _store(monkeypatch)
    # The store's records have no block set, so lite leaves every one of them whole and
    # unscored in the floor: a store with no block index answers as it did before.
    lite = await R.do_reconstruct(AGENT, "apples orchard", count=3, mode="lite")
    real_passages, real_floor = R.record_passages, R.whole_floor
    monkeypatch.setattr(R, "record_passages", lambda *a, divide_short=False, **k: real_passages(*a, **k))
    monkeypatch.setattr(R, "whole_floor", lambda records, floor_items, first_only: real_floor(records, floor_items, False))
    assert await R.do_reconstruct(AGENT, "apples orchard", count=3, mode="lite") == lite


# --- whole_floor: the floor's members, over more items than the floor reaches ---

def _records():
    unscored = ("x", "whole", [(0, 1, None, None)])
    scored = ("y", "whole", [(0, 1, 0.5, None)])
    divided = ("zz", "blocks", [(0, 1, 0.9, None), (1, 2, 0.1, None)])
    return [unscored, scored, unscored, divided] + [unscored] * 11 + [scored]


def test_whole_floor_without_first_only_takes_every_whole_record_within_the_reach():
    recs = _records()
    assert R.whole_floor(recs, 10, False) == [i < 10 and i != 3 for i in range(len(recs))]
    assert R.whole_floor(recs, len(recs), False) == [i != 3 for i in range(len(recs))]


def test_whole_floor_with_first_only_leaves_scored_records_out_and_keeps_the_reach():
    recs = _records()
    want = [i < 10 and recs[i][1] == "whole" and recs[i][2][0][2] is None for i in range(len(recs))]
    assert R.whole_floor(recs, 10, True) == want
    assert want[:4] == [True, False, True, False] and want[10:] == [False] * 6
