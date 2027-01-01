"""Tests for per-call ``reconstruct(..., adjacency_seconds=...)`` override."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cpersona import builtin_providers, config, database, memory_handlers, reconstruct, server, vector


def test_bundle_respects_adjacency_seconds_override_and_zero():
    t0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 1, 0, 0, 5, tzinfo=timezone.utc)
    c0 = reconstruct._Candidate(
        {"ref": "mem:1", "content": "alpha port 5432", "timestamp": t0.isoformat(), "source": {"type": "chat", "id": "u1"}},
        rank=0,
    )
    c1 = reconstruct._Candidate(
        {"ref": "mem:2", "content": "alpha cache 300s", "timestamp": t1.isoformat(), "source": {"type": "chat", "id": "u1"}},
        rank=1,
    )
    c0.context = ("", "active")
    c1.context = ("", "active")
    uf60 = builtin_providers.Reconstructor().bundle([c0, c1], {}, [], adjacency_seconds=60)
    assert uf60.find(0) == uf60.find(1)

    uf0 = builtin_providers.Reconstructor().bundle([c0, c1], {}, [], adjacency_seconds=0)
    assert uf0.find(0) != uf0.find(1)


def test_reconstruct_schema_and_validation_for_adjacency_seconds():
    tool = next(t for t in server.registry._tools if t.name == "reconstruct")
    prop = tool.inputSchema["properties"]["adjacency_seconds"]
    assert prop["type"] == "integer"
    assert prop["minimum"] == 0
    assert prop["maximum"] == reconstruct.MAX_ADJACENCY_SECONDS == 86400

    async def run():
        for bad in (-1, True, False, reconstruct.MAX_ADJACENCY_SECONDS + 1):
            res = await reconstruct.do_reconstruct("a1", "alpha", adjacency_seconds=bad)
            assert "error" in res and res["returned_count"] == 0

    asyncio.run(run())


def test_reconstruct_e2e_adjacency_override_and_bounds(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "adj.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    monkeypatch.setattr(config, "EMBEDDING_MODE", "none")
    monkeypatch.setattr(vector, "_embedding_client", None)

    async def run():
        await database.close_db()
        await database.init_db()
        try:
            src = {"type": "chat", "id": "user:1"}
            for txt in (
                "Alpha service database port 5432",
                "Alpha service cache TTL 300 seconds",
                "Alpha service backup keeps 7 snapshots",
            ):
                await memory_handlers.do_store("a1", {"content": txt, "source": src}, channel="active")

            r60 = await reconstruct.do_reconstruct(
                "a1", "Alpha service", count=5, channel="active", adjacency_seconds=60
            )
            r0 = await reconstruct.do_reconstruct(
                "a1", "Alpha service", count=5, channel="active", adjacency_seconds=0
            )
            rmax = await reconstruct.do_reconstruct(
                "a1",
                "Alpha service",
                count=5,
                channel="active",
                adjacency_seconds=reconstruct.MAX_ADJACENCY_SECONDS,
            )
            assert r60["returned_count"] == 1
            assert r0["returned_count"] >= 2
            assert r0["returned_count"] > r60["returned_count"]
            assert "error" not in rmax
            assert rmax["returned_count"] == 1
        finally:
            await database.close_db()

    asyncio.run(run())


def test_the_tool_passes_the_window_on_and_the_log_keeps_it(monkeypatch):
    asked: list = []

    async def answer(agent_id, query, **kwargs):
        asked.append(kwargs["adjacency_seconds"])
        kwargs["trace_sink"]["trace"] = {}
        return {"items": [], "returned_count": 0}

    kept: list = []

    async def keep(**row):
        kept.append(row["args"])

    monkeypatch.setattr(server, "do_reconstruct", answer)
    monkeypatch.setattr(server.recall_log, "enabled", lambda: True)
    monkeypatch.setattr(server.recall_log, "keep_recall", keep)

    async def run():
        for window in ({}, {"adjacency_seconds": 0}, {"adjacency_seconds": 90}):
            await server.do_reconstruct_boundary("a1", "alpha", 3, None, None, None, False, "", None, "", **window)

    asyncio.run(run())
    assert asked == [None, 0, 90]
    assert [args.get("adjacency_seconds", "not asked") for args in kept] == ["not asked", 0, 90]


def test_only_a_window_of_the_range_is_taken():
    """What is refused says what is taken, without a search."""

    async def run(window):
        return await reconstruct.do_reconstruct("a1", "alpha", adjacency_seconds=window)

    for bad in (-1, 86401, True, 1.0, "60"):
        answer = asyncio.run(run(bad))
        assert "between 0 and 86400" in answer["error"], bad
        assert answer["items"] == []


def test_the_window_decides_which_records_stay_together(monkeypatch):
    """Two windows can make as many items of other records, so a count would not tell them
    apart. Records stored at 0, 60 and 90 seconds, in every order the search may give them."""
    from itertools import permutations

    monkeypatch.setattr(config, "RECONSTRUCT_ADJACENCY_SECONDS", 60)
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def together(order, window) -> set[str]:
        rows = []
        for rank, (name, second) in enumerate(order):
            row = {
                "ref": f"mem:{second + 1}", "content": f"note {name}", "source": {"type": "chat", "id": "u1"},
                "timestamp": (start + timedelta(seconds=second)).isoformat(),
            }
            rows.append(reconstruct._Candidate(row, rank=rank))
            rows[-1].context = ("", "active")
        joined = builtin_providers.Reconstructor().bundle(rows, {}, [], adjacency_seconds=window)
        items: dict[int, str] = {}
        for i, (name, _second) in enumerate(order):
            items[joined.find(i)] = items.get(joined.find(i), "") + name
        return {"".join(sorted(names)) for names in items.values()}

    for order in permutations((("A", 0), ("B", 60), ("C", 90))):
        assert together(order, None) == {"AB", "C"}
        assert together(order, 59) == {"A", "BC"}
        assert together(order, 0) == {"A", "B", "C"}
