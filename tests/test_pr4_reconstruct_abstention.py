"""Tests for opt-in Latin/CJK lexical IDF-coverage abstention on ``reconstruct``."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path

import aiosqlite

from cpersona import abstention, config, database, memory_handlers, reconstruct, vector


def test_isolation_like_escape_rejected_rids_and_branches(monkeypatch):
    blob = struct.pack("<4f", 1.0, 0.0, 0.0, 0.0)

    async def run():
        async with aiosqlite.connect(":memory:") as db:
            await db.execute(
                "CREATE TABLE memories (id INTEGER PRIMARY KEY, agent_id TEXT, project_id TEXT, channel TEXT, source TEXT, content TEXT, embedding BLOB, embedding_model TEXT NOT NULL DEFAULT '')"
            )
            await db.execute(
                "CREATE TABLE episodes (id INTEGER PRIMARY KEY, agent_id TEXT, project_id TEXT, channel TEXT, summary TEXT, embedding BLOB, embedding_model TEXT NOT NULL DEFAULT '')"
            )
            await db.execute(
                "INSERT INTO memories VALUES (1, 'a1', '', 'active', ?, 'alpha system port 5432 myXvar', ?, 'wrong-model')",
                ('{"id":"chat:u1"}', blob),
            )
            await db.execute(
                "INSERT INTO memories VALUES (2, 'a1', '', 'active', ?, 'beta service my_var value 10', ?, 'text-embedding-3-small')",
                ('{"id":"chat:u1"}', blob),
            )
            await db.commit()

            items = [{"head_ref": "mem:1", "content": "alpha system port 5432 myXvar"}]
            res1 = await abstention.compute_reconstruct_abstention(
                db, agent_id="a1", channel="active", project_id="", source_id="chat:u1",
                query="alpha quantum_metric", items=items,
            )
            await db.execute(
                "INSERT INTO memories VALUES (3, 'a1', 'other_proj', 'active', ?, 'quantum_metric 999', NULL, '')",
                ('{"id":"chat:u1"}',),
            )
            await db.execute(
                "INSERT INTO memories VALUES (4, 'a1', '', 'active', ?, 'quantum_metric 888', NULL, '')",
                ('{"id":"chat:u2"}',),
            )
            await db.commit()

            res2 = await abstention.compute_reconstruct_abstention(
                db, agent_id="a1", channel="active", project_id="", source_id="chat:u1",
                query="alpha quantum_metric", items=items,
            )
            assert res1["idf_coverage"] == res2["idf_coverage"]
            assert res1["decision"] == res2["decision"]

            monkeypatch.setattr(config, "EMBEDDING_MODE", "api")
            monkeypatch.setattr(config, "EMBEDDING_MODEL", "text-embedding-3-small")
            monkeypatch.setattr(config, "EMBEDDING_MODEL_MODE", "reject")
            prep = await abstention.prepare_reconstruct_abstention(
                db, agent_id="a1", channel="active", project_id="", source_id="chat:u1",
                query="my_var", candidate_refs=["mem:1", "mem:2"], query_vec=[1.0, 0.0, 0.0, 0.0],
            )
            assert prep.corpus_size == 2
            assert prep.term_doc_freqs["my_var"] == 1
            assert "mem:1" not in prep.sim_by_ref
            assert "mem:2" in prep.sim_by_ref

            n_rows, dfs_huge = await abstention._single_pass_table_dfs(
                db,
                "memories",
                "content",
                agent_id=None,
                channel="",
                project_id=None,
                source_id="",
                include_source=False,
                terms_lower=["a" * 50000],
            )
            assert n_rows == 4 and dfs_huge == [0]
            assert abstention.extract_query_terms("a" * 50000) == []

        deg_empty = abstention.evaluate_evidence_coverage(
            query="alpha", evidence_texts=[], term_doc_freqs={}, corpus_size=0, degraded=True
        )
        assert deg_empty["decision"] == "strong" and deg_empty["reason"] == "no_evidence"

        deg_nonempty = abstention.evaluate_evidence_coverage(
            query="alpha", evidence_texts=["alpha"], term_doc_freqs={}, corpus_size=1, degraded=True
        )
        assert deg_nonempty["decision"] == "caution" and deg_nonempty["reason"] == "embedding_degraded"

        unassessed = abstention.evaluate_evidence_coverage(
            query="これは どうですか？", evidence_texts=["something"], term_doc_freqs={}, corpus_size=1
        )
        assert unassessed["decision"] == "unassessed"

        cjk = abstention.evaluate_evidence_coverage(
            query="サーバの消費電力は？",
            evidence_texts=["サーバの稼働状態は正常"],
            term_doc_freqs={"サーバ": 1, "消費電力": 0},
            corpus_size=10,
        )
        assert cjk["kanji_coverage"] == 0.0 and cjk["decision"] == "strong"

    asyncio.run(run())


def test_reconstruct_abstention_off_by_default_and_respects_mode_lite_cap(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "abst.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    monkeypatch.setattr(config, "EMBEDDING_MODE", "none")
    monkeypatch.setattr(vector, "_embedding_client", None)

    async def run():
        await database.close_db()
        await database.init_db()
        try:
            await memory_handlers.do_store("a1", {"content": "Alpha database primary port is 5432 on host node1"}, channel="active")

            monkeypatch.setattr(config, "ABSTENTION_ENABLED", False)
            r_off = await reconstruct.do_reconstruct("a1", "Alpha database port 5432", count=3, channel="active")
            assert "abstention" not in r_off

            monkeypatch.setattr(config, "ABSTENTION_ENABLED", True)
            r_on = await reconstruct.do_reconstruct("a1", "Alpha database port 5432", mode="lite", channel="active")
            assert r_on["abstention"]["decision"] == "pass"
            assert r_on["used_tokens"] <= r_on["cap"]

            r_empty = await reconstruct.do_reconstruct("a1", "nonexistent_quantum_xyz999", mode="lite", channel="active")
            assert r_empty["abstention"]["decision"] == "strong"
            assert r_empty["abstention"]["reason"] == "no_evidence"
            assert r_empty["used_tokens"] <= r_empty["cap"]

            huge_word = "a" * 50000
            await memory_handlers.do_store("a1", {"content": f"record containing {huge_word[:60]}"}, channel="active")
            r_huge = await reconstruct.do_reconstruct("a1", huge_word, count=3, channel="active")
            assert "error" not in r_huge
            assert "abstention" in r_huge
            assert r_huge["abstention"]["decision"] in ("unassessed", "strong")

            r_mixed = await reconstruct.do_reconstruct("a1", f"Alpha {huge_word}", count=3, channel="active")
            assert "error" not in r_mixed and r_mixed["returned_count"] >= 1
            assert r_mixed["abstention"]["decision"] == "pass"

            async def _boom(*a, **kw):
                raise RuntimeError("abstention_boom")

            monkeypatch.setattr(abstention, "prepare_reconstruct_abstention", _boom)
            r_safe = await reconstruct.do_reconstruct("a1", "Alpha database port 5432", count=3, channel="active")
            assert "error" not in r_safe and r_safe["returned_count"] >= 1
            assert "abstention" not in r_safe
        finally:
            await database.close_db()

    asyncio.run(run())
