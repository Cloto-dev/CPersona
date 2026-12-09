"""CPERSONA_RECONSTRUCT_WHOLE_RECORDS=first: only the first item's record is quoted whole.

"first-lite" is "first" for mode lite and "short" for every other call.

Under the "whole" sequence (and so every mode) a record no longer than a quote is
quoted whole and joins the floor. With "first", the records of later items are divided
into passages when their block set has two blocks or more; a later record of one block
stays whole but carries that block's cosine and is left to the evidence order; a later
record with no block set has no score and keeps its place in the floor. The setting is
read only under the "whole" sequence, and "short" (the default) changes nothing.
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
@pytest.mark.parametrize("value, divided_after_first", [("short", False), ("first", True)])
async def test_only_the_records_after_the_first_item_are_divided(monkeypatch, value, divided_after_first):
    await _store(monkeypatch)
    monkeypatch.setattr(config, "RECONSTRUCT_WHOLE_RECORDS", value)
    seen = _spy(monkeypatch)
    await R.do_reconstruct(AGENT, "apples orchard", count=3, mode="lite")
    assert len(seen["divide"]) >= 3, seen
    assert seen["divide"] == [False] + [divided_after_first] * (len(seen["divide"]) - 1), seen


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lite", "pro"])
async def test_under_first_only_the_first_item_and_unscored_records_join_the_floor(monkeypatch, mode):
    await _store(monkeypatch)
    monkeypatch.setattr(config, "RECONSTRUCT_WHOLE_RECORDS", "first")
    # The calls' own records are replaced, in item order, by: the first item's short
    # record, a later record of one scored block, a later record with no block set,
    # and a divided record. Only the first and the unscored one may join the floor.
    fake = [
        ("a" * 10, "whole", [(0, 10, None, None)]),
        ("b" * 10, "whole", [(0, 10, 0.5, None)]),
        ("c" * 10, "whole", [(0, 10, None, None)]),
        ("d" * 20, "blocks", [(0, 10, 0.9, None), (10, 20, 0.1, None)]),
    ]
    fake += [("e" * 10, "whole", [(0, 10, None, None)])] * 30
    seen = _spy(monkeypatch, fake)
    await R.do_reconstruct(AGENT, "apples orchard", count=3, mode=mode)
    n = len(seen["divide"])
    assert n >= 4, seen
    assert seen["whole"][:4] == [True, False, True, False], seen
    reach = R.PRO_WHOLE_FLOOR_ITEMS if mode == "pro" else n
    assert seen["whole"][4:] == [i < reach for i in range(4, n)], seen


def _fake_records():
    return [
        ("a" * 10, "whole", [(0, 10, None, None)]),
        ("b" * 10, "whole", [(0, 10, 0.5, None)]),
        ("c" * 10, "whole", [(0, 10, None, None)]),
        ("d" * 20, "blocks", [(0, 10, 0.9, None), (10, 20, 0.1, None)]),
    ] + [("e" * 10, "whole", [(0, 10, None, None)])] * 30


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, same_as", [("lite", "first"), ("pro", "short")])
async def test_first_lite_is_first_for_lite_and_short_for_pro(monkeypatch, mode, same_as):
    await _store(monkeypatch)
    got = {}
    for value in ("first", "short", "first-lite"):
        monkeypatch.setattr(config, "RECONSTRUCT_WHOLE_RECORDS", value)
        seen = _spy(monkeypatch, _fake_records())
        response = await R.do_reconstruct(AGENT, "apples orchard", count=3, mode=mode)
        got[value] = (seen["divide"], seen["whole"], response)
    # The two settings it chooses between answer this call differently, so the match is not empty.
    assert got["first"][:2] != got["short"][:2]
    assert got["first-lite"] == got[same_as]


@pytest.mark.asyncio
async def test_under_short_every_short_record_joins_the_floor_as_before(monkeypatch):
    await _store(monkeypatch)
    monkeypatch.setattr(config, "RECONSTRUCT_WHOLE_RECORDS", "short")
    fake = [
        ("a" * 10, "whole", [(0, 10, None, None)]),
        ("b" * 10, "whole", [(0, 10, 0.5, None)]),
        ("c" * 10, "whole", [(0, 10, None, None)]),
        ("d" * 20, "blocks", [(0, 10, 0.9, None), (10, 20, 0.1, None)]),
    ] + [("e" * 10, "whole", [(0, 10, None, None)])] * 30
    seen = _spy(monkeypatch, fake)
    await R.do_reconstruct(AGENT, "apples orchard", count=3, mode="lite")
    assert seen["whole"][:4] == [True, True, True, False], seen


@pytest.mark.asyncio
async def test_first_is_not_read_outside_the_whole_sequence(monkeypatch):
    await _store(monkeypatch)
    monkeypatch.setattr(config, "RECONSTRUCT_WHOLE_RECORDS", "first")
    monkeypatch.setattr(config, "RECONSTRUCT_SEQUENCE", "evidence")
    seen = _spy(monkeypatch)
    await R.do_reconstruct(AGENT, "apples orchard", count=3)
    assert seen["divide"] and not any(seen["divide"]), seen
    assert seen["whole"] is None


@pytest.mark.asyncio
async def test_short_is_the_response_of_today(monkeypatch):
    await _store(monkeypatch)
    monkeypatch.setattr(config, "RECONSTRUCT_WHOLE_RECORDS", "short")
    short = await R.do_reconstruct(AGENT, "apples orchard", count=3, mode="lite")
    # The store's records have no block set, so "first" leaves every one of them whole
    # and unscored in the floor: a store with no block index answers as before.
    monkeypatch.setattr(config, "RECONSTRUCT_WHOLE_RECORDS", "first")
    assert await R.do_reconstruct(AGENT, "apples orchard", count=3, mode="lite") == short


def test_the_setting_accepts_its_words_and_falls_back_on_anything_else(monkeypatch):
    for raw, expected in [(None, "short"), ("", "short"), ("first", "first"), (" FIRST ", "first"), ("top", "short"),
                          ("first-lite", "first-lite"), (" First-Lite ", "first-lite"), ("first_lite", "short")]:
        if raw is None:
            monkeypatch.delenv("CPERSONA_RECONSTRUCT_WHOLE_RECORDS", raising=False)
        else:
            monkeypatch.setenv("CPERSONA_RECONSTRUCT_WHOLE_RECORDS", raw)
        assert config._parse_choice(
            "CPERSONA_RECONSTRUCT_WHOLE_RECORDS", "short", config.RECONSTRUCT_WHOLE_RECORDS_CHOICES
        ) == expected


def test_the_default_is_short():
    import os
    # The value the module read at import, with nothing set: today's floor.
    assert os.environ.get("CPERSONA_RECONSTRUCT_WHOLE_RECORDS", "") == ""
    assert config.RECONSTRUCT_WHOLE_RECORDS == "short"


# --- whole_floor: the floor's members, over more items than the floor reaches ---

def _records():
    unscored = ("x", "whole", [(0, 1, None, None)])
    scored = ("y", "whole", [(0, 1, 0.5, None)])
    divided = ("zz", "blocks", [(0, 1, 0.9, None), (1, 2, 0.1, None)])
    return [unscored, scored, unscored, divided] + [unscored] * 11 + [scored]


def test_whole_floor_under_short_takes_every_whole_record_within_the_reach():
    recs = _records()
    assert R.whole_floor(recs, 10, False) == [i < 10 and i != 3 for i in range(len(recs))]
    assert R.whole_floor(recs, len(recs), False) == [i != 3 for i in range(len(recs))]


def test_whole_floor_under_first_leaves_scored_records_out_and_keeps_the_reach():
    recs = _records()
    want = [i < 10 and recs[i][1] == "whole" and recs[i][2][0][2] is None for i in range(len(recs))]
    assert R.whole_floor(recs, 10, True) == want
    assert want[:4] == [True, False, True, False] and want[10:] == [False] * 6
