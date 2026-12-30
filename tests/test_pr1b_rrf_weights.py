"""Tests for configurable RRF arm weights (CPERSONA_RRF_VECTOR_WEIGHT / KEYWORD_WEIGHT)."""

from __future__ import annotations

import asyncio
import importlib
import math
from pathlib import Path

from cpersona import config, database, memory_handlers, utils, vector


def test_default_calibration_fingerprint_precision_and_overflow_guards(monkeypatch):
    monkeypatch.setattr(memory_handlers, "PRIOR_FAR_WEIGHT", 1.0)
    monkeypatch.setattr(memory_handlers, "RRF_VECTOR_WEIGHT", 1.0)
    monkeypatch.setattr(memory_handlers, "RRF_KEYWORD_WEIGHT", 1.0)
    monkeypatch.setattr(memory_handlers, "RECALL_MODE", "rrf")
    monkeypatch.setattr(memory_handlers, "CONFIDENCE_ENABLED", False)
    assert memory_handlers.calibration_fingerprint() == utils.SCORING_VERSION

    try:
        # All-zero weights reset to (1.0, 1.0)
        monkeypatch.setenv("CPERSONA_RRF_VECTOR_WEIGHT", "0.0")
        monkeypatch.setenv("CPERSONA_RRF_KEYWORD_WEIGHT", "0.0")
        importlib.reload(config)
        assert config.RRF_VECTOR_WEIGHT == 1.0 and config.RRF_KEYWORD_WEIGHT == 1.0

        # Non-finite inputs reset to finite defaults
        monkeypatch.setenv("CPERSONA_RRF_VECTOR_WEIGHT", "nan")
        monkeypatch.setenv("CPERSONA_RRF_KEYWORD_WEIGHT", "inf")
        importlib.reload(config)
        assert math.isfinite(config.RRF_VECTOR_WEIGHT) and math.isfinite(config.RRF_KEYWORD_WEIGHT)

        # Finite input whose derived RRF_MAX_SCALE overflows (2.0 * 1e308 -> inf) resets safely
        monkeypatch.setenv("CPERSONA_RRF_VECTOR_WEIGHT", "1.0")
        monkeypatch.setenv("CPERSONA_RRF_KEYWORD_WEIGHT", "1e308")
        importlib.reload(config)
        assert config.RRF_VECTOR_WEIGHT == 1.0 and config.RRF_KEYWORD_WEIGHT == 1.0
        assert math.isfinite(config.RRF_MAX_SCALE) and config.RRF_MAX_SCALE > 0.0
    finally:
        monkeypatch.delenv("CPERSONA_RRF_VECTOR_WEIGHT", raising=False)
        monkeypatch.delenv("CPERSONA_RRF_KEYWORD_WEIGHT", raising=False)
        importlib.reload(config)

    # Full-precision fingerprint avoids 6-significant-digit collisions
    monkeypatch.setattr(memory_handlers, "RRF_VECTOR_WEIGHT", 0.12345671)
    fp1 = memory_handlers.calibration_fingerprint()
    monkeypatch.setattr(memory_handlers, "RRF_VECTOR_WEIGHT", 0.12345672)
    fp2 = memory_handlers.calibration_fingerprint()
    assert fp1 != fp2 and fp1 != utils.SCORING_VERSION


def test_heuristic_quality_gate_is_scale_invariant(monkeypatch):
    """Uniformly scaling both RRF weights (1.0, 1.0) -> (1e-6, 1e-6) must preserve gate verdict."""
    verdicts: list[int] = []
    try:
        for scale in (1.0, 1e-6):
            monkeypatch.setenv("CPERSONA_RRF_VECTOR_WEIGHT", repr(scale))
            monkeypatch.setenv("CPERSONA_RRF_KEYWORD_WEIGHT", repr(scale))
            importlib.reload(config)
            assert math.isfinite(config.RRF_MAX_SCALE) and config.RRF_MAX_SCALE > 0.0
            monkeypatch.setattr(memory_handlers, "RRF_VECTOR_WEIGHT", config.RRF_VECTOR_WEIGHT)
            monkeypatch.setattr(memory_handlers, "RRF_KEYWORD_WEIGHT", config.RRF_KEYWORD_WEIGHT)
            monkeypatch.setattr(memory_handlers, "RRF_MAX_SCALE", config.RRF_MAX_SCALE)
            row = {"id": 1, "content": "x", "_rrf_score": scale / (config.RRF_K + 1)}
            admitted = memory_handlers._apply_quality_gate([row], 0.2, 500)
            verdicts.append(len(admitted))
    finally:
        monkeypatch.delenv("CPERSONA_RRF_VECTOR_WEIGHT", raising=False)
        monkeypatch.delenv("CPERSONA_RRF_KEYWORD_WEIGHT", raising=False)
        importlib.reload(config)
    assert verdicts == [1, 1]


def test_two_lane_rank_reversal_degraded_fts_and_zero_vector_skip(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "rrf.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    monkeypatch.setattr(vector, "_embedding_client", None)
    monkeypatch.setattr(memory_handlers, "RECALL_MODE", "rrf")
    monkeypatch.setattr(memory_handlers, "FTS_ENABLED", True)
    monkeypatch.setattr(memory_handlers, "CONFIDENCE_ENABLED", False)
    monkeypatch.setattr(memory_handlers, "PRIOR_AGE_RATE", 0.0)
    monkeypatch.setattr(memory_handlers, "PRIOR_FAR_WEIGHT", 1.0)
    monkeypatch.setattr(config, "FUSED_GATE_ENABLED", False)

    async def run():
        await database.close_db()
        await database.init_db()
        try:
            m1 = await memory_handlers.do_store("a1", {"content": "unique_rrf_canary_9911 primary database host"})
            m2 = await memory_handlers.do_store("a1", {"content": "semantic_only_doc secondary cache configuration"})
            id1, id2 = m1["id"], m2["id"]

            # 1. Degraded single-arm FTS rank-1 survives quality gate even at w_kw=0.10
            monkeypatch.setattr(memory_handlers, "RRF_VECTOR_WEIGHT", 1.0)
            monkeypatch.setattr(memory_handlers, "RRF_KEYWORD_WEIGHT", 0.10)
            monkeypatch.setattr(memory_handlers, "RRF_MAX_SCALE", (1.0 + 0.2) / (memory_handlers.RRF_K + 1))
            res = await memory_handlers.do_recall("a1", "unique_rrf_canary_9911", limit=5)
            assert len(res["messages"]) >= 1

            # 2. Real 2-lane fusion: doc_vec ranks #1 in vector only; doc_kw ranks #1 in keyword + #20 in vector.
            async def _fake_vec(db, agent_id, query, depth, **kw):
                rows = [
                    {"id": id2, "_rid": ("mem", id2), "content": "semantic_only_doc", "_cosine": 0.92, "timestamp": "2026-01-01T00:00:00Z"},
                ]
                for idx in range(1000, 1019):
                    rows.append({"id": idx, "_rid": ("mem", idx), "content": f"filler {idx}", "_cosine": 0.50, "timestamp": "2026-01-01T00:00:00Z"})
                rows.append({"id": id1, "_rid": ("mem", id1), "content": "unique_rrf_canary_9911 primary database host", "_cosine": 0.45, "timestamp": "2026-01-01T00:00:00Z"})
                return rows

            monkeypatch.setattr(vector, "_embedding_client", object())
            monkeypatch.setattr(memory_handlers, "_search_vector", _fake_vec)

            monkeypatch.setattr(memory_handlers, "RRF_VECTOR_WEIGHT", 1.0)
            monkeypatch.setattr(memory_handlers, "RRF_KEYWORD_WEIGHT", 1.0)
            monkeypatch.setattr(memory_handlers, "RRF_MAX_SCALE", 3.0 / (memory_handlers.RRF_K + 1))
            eq = await memory_handlers.do_recall("a1", "unique_rrf_canary_9911", limit=5)
            top_eq = eq["messages"][-1]["ref"]

            monkeypatch.setattr(memory_handlers, "RRF_VECTOR_WEIGHT", 1.0)
            monkeypatch.setattr(memory_handlers, "RRF_KEYWORD_WEIGHT", 0.10)
            monkeypatch.setattr(memory_handlers, "RRF_MAX_SCALE", 1.2 / (memory_handlers.RRF_K + 1))
            vec_heavy = await memory_handlers.do_recall("a1", "unique_rrf_canary_9911", limit=5)
            top_vec = vec_heavy["messages"][-1]["ref"]
            assert top_eq == f"mem:{id1}" and top_vec == f"mem:{id2}"

            # 3. With RRF_VECTOR_WEIGHT=0, _search_vector must NOT even be invoked
            called = {"vec": 0}

            async def _boom(*a, **kw):
                called["vec"] += 1
                return []

            monkeypatch.setattr(memory_handlers, "_search_vector", _boom)
            monkeypatch.setattr(memory_handlers, "RRF_VECTOR_WEIGHT", 0.0)
            monkeypatch.setattr(memory_handlers, "RRF_KEYWORD_WEIGHT", 1.0)
            monkeypatch.setattr(memory_handlers, "RRF_MAX_SCALE", 2.0 / (memory_handlers.RRF_K + 1))
            res2 = await memory_handlers.do_recall("a1", "unique_rrf_canary_9911", limit=5)
            assert called["vec"] == 0
            assert len(res2["messages"]) >= 1
        finally:
            await database.close_db()

    asyncio.run(run())
