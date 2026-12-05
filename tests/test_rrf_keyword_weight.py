"""The weight of the memory keyword vote in the RRF fusion (CPERSONA_RRF_KEYWORD_WEIGHT).

The weight prices the memory keyword list's vote and nothing else, and every place
that assumed one keyword vote is worth 1 / (RRF_K + 1) reads the weighted vote
instead: the single-arm cap of the heuristic gate, and the lookup of rows the local
vector scan could not rank.
"""

import pytest

from cpersona import memory_handlers
from cpersona.database import get_db

AGENT = "agent.rrf-keyword-weight"


def _row(i, cosine=None):
    row = {"id": i, "content": f"row {i}", "source": "{}", "timestamp": "2026-09-01T00:00:00+00:00", "_rid": ("mem", i)}
    if cosine is not None:
        row["_cosine"] = cosine
    return row


def _arms(near, keyword):
    async def search(db, agent_id, query, depth, **kwargs):
        return near

    async def lexical(*args):
        return [], keyword

    return search, lexical


@pytest.mark.asyncio
@pytest.mark.parametrize("weight", [1.0, 0.5])
async def test_the_weight_prices_only_the_keyword_vote(fake_embedding_client, monkeypatch, weight):
    monkeypatch.setattr(memory_handlers, "RRF_KEYWORD_WEIGHT", weight)
    search, lexical = _arms([_row(1, 0.9), _row(2, 0.8)], [_row(2), _row(3)])
    monkeypatch.setattr(memory_handlers, "_search_vector", search)
    monkeypatch.setattr(memory_handlers, "_lexical_arms", lexical)
    out = await memory_handlers._recall_rrf(await get_db(), AGENT, "q", 10, False)
    score = {r["id"]: r["_rrf_score"] for r in out if r["id"] > 0}
    k = memory_handlers.RRF_K
    assert score[1] == pytest.approx(1.0 / (k + 1)), "a vector vote moved"
    assert score[2] == pytest.approx(1.0 / (k + 2) + weight / (k + 1))
    assert score[3] == pytest.approx(weight / (k + 2))


def _gate(rows):
    # min_score 0.9 puts the heuristic threshold (0.9 x three votes) above any one vote,
    # so only the single-arm cap can admit a row.
    return {r["id"] for r in memory_handlers._apply_quality_gate(rows, 0.9, 1000)}


def _single(i, score, kind="mem"):
    return {"id": i, "content": "x", "_rrf_score": score, "_rrf_single_arm": True, "_rid": (kind, i)}


@pytest.mark.parametrize("weight", [1.0, 0.5])
def test_the_single_arm_cap_is_one_vote_at_the_lists_weight(monkeypatch, weight):
    monkeypatch.setattr(memory_handlers, "RRF_KEYWORD_WEIGHT", weight)
    k = memory_handlers.RRF_K
    rows = [
        _single(1, weight / (k + 1)),  # the memory keyword list's first place
        _single(2, weight / (k + 2)),  # its second place
        _single(3, 1.0 / (k + 1), "ep"),  # the episode list's first place (weight 1)
        _single(4, 1.0 / (k + 2), "ep"),  # its second place
    ]
    assert _gate(rows) == {1, 3}


class _Db:
    def __init__(self):
        self.asked = {}

    async def execute_fetchall(self, sql, ids):
        table = "memories" if "FROM memories" in sql else "episodes"
        self.asked[table] = set(ids)
        return [(i,) for i in ids]


@pytest.mark.asyncio
@pytest.mark.parametrize("weight", [1.0, 0.5])
async def test_a_first_place_keyword_row_without_a_vector_is_looked_up(fake_embedding_client, weight, monkeypatch):
    monkeypatch.setattr(memory_handlers, "RRF_KEYWORD_WEIGHT", weight)
    k = memory_handlers.RRF_K
    first, second = _single(1, weight / (k + 1)), _single(2, weight / (k + 2))
    for r in (first, second):
        del r["_rrf_single_arm"]
    db = _Db()
    await memory_handlers._mark_single_arm_rows(db, [(("mem", 1), first), (("mem", 2), second)], query_embedded=True)
    assert db.asked == {"memories": {1}}
    assert first.get("_rrf_single_arm") is True and "_rrf_single_arm" not in second
