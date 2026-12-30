"""Tests for asymmetric embedding prefixes, input_type wire hint, cache scoping, and vector generation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct

import aiosqlite
import httpx

from cpersona import checks, config, generation, nodes, vector
from cpersona._vendored_mcp_common.embedding_client import EmbeddingClient, call_embed


def _mock_transport(recorded: list[dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded.append({"path": request.url.path, "body": body})
        if request.url.path.endswith("/count_tokens"):
            infos = [
                {"count": len(t), "window": 20, "truncated": len(t) > 20, "window_end_char": min(len(t), 20)}
                for t in body["texts"]
            ]
            return httpx.Response(200, json={"token_info": infos})
        embs = []
        for t in body["texts"]:
            vec = [0.0] * 4
            for i, b in enumerate(t.encode("utf-8")):
                vec[i % 4] += float((b + i * 7) % 31) + 1.0
            norm = sum(x * x for x in vec) ** 0.5 or 1.0
            embs.append([x / norm for x in vec])
        return httpx.Response(200, json={"embeddings": embs, "dimensions": 4})

    return httpx.MockTransport(handler)


def test_default_symmetric_mode_keeps_exact_cache_and_wire_payload():
    recorded: list[dict] = []

    async def run():
        c = EmbeddingClient(mode="http", http_url="http://127.0.0.1:9999/embed", transport=_mock_transport(recorded))
        await c.initialize()
        try:
            assert c._cache_key("hello") == hashlib.sha256(b"hello").hexdigest()[:16]
            assert c._cache_key("hello", "document") == c._cache_key("hello", "query")
            v1, o1 = await c.embed_with_outcome(["same text"], input_type="document")
            v2, o2 = await c.embed_with_outcome(["same text"], input_type="query")
            assert o1.ok and o2.ok and v1 == v2
            assert o2.attempted is False and c.cache_hits == 1
            assert c.last_outcome == o1
            assert len(recorded) == 1 and "input_type" not in recorded[0]["body"]
        finally:
            await c.close()

        # Legacy 1-arg duck-typed client continues to work via call_embed
        class _LegacyStub:
            async def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

        assert await call_embed(_LegacyStub(), ["x"], input_type="document") == [[1.0, 0.0]]

    asyncio.run(run())


def test_same_non_empty_prefix_shares_typed_cache_without_colliding_with_untyped():
    recorded: list[dict] = []

    async def run():
        c = EmbeddingClient(
            mode="http",
            http_url="http://127.0.0.1:9999/embed",
            transport=_mock_transport(recorded),
            query_prefix="same: ",
            document_prefix="same: ",
        )
        await c.initialize()
        try:
            v_doc, o_doc = await c.embed_with_outcome(["alpha"], input_type="document")
            v_qry, o_qry = await c.embed_with_outcome(["alpha"], input_type="query")
            v_raw, o_raw = await c.embed_with_outcome(["alpha"], input_type=None)
            assert o_doc.ok and o_qry.ok and o_raw.ok
            assert o_qry.attempted is False and v_doc == v_qry
            assert o_raw.attempted is True and v_raw != v_doc
            assert [r["body"]["texts"] for r in recorded] == [["same: alpha"], ["alpha"]]
        finally:
            await c.close()

    asyncio.run(run())


def test_asymmetric_prefixes_input_type_structured_key_and_count_tokens_offset():
    recorded: list[dict] = []

    async def run():
        c = EmbeddingClient(
            mode="http",
            http_url="http://127.0.0.1:9999/embed",
            transport=_mock_transport(recorded),
            query_prefix="query: ",
            document_prefix="passage: ",
            send_input_type=True,
        )
        await c.initialize()
        try:
            assert c._cache_key("query\x00alpha", None) != c._cache_key("alpha", "query")
            assert c._cache_key("alpha", "query") != c._cache_key("alpha", "document")

            v_doc, _ = await c.embed_with_outcome(["alpha"], input_type="document")
            v_qry, _ = await c.embed_with_outcome(["alpha"], input_type="query")
            assert v_doc != v_qry
            assert recorded[0]["body"] == {"texts": ["passage: alpha"], "input_type": "document"}
            assert recorded[1]["body"] == {"texts": ["query: alpha"], "input_type": "query"}

            infos, out = await c.count_tokens_with_outcome(["0123456789abcdef0123456789"], input_type="document")
            assert out.ok and infos is not None and infos[0].truncated and infos[0].window_end_char == 11

            try:
                await c.embed(["x"], input_type="invalid")
                raise AssertionError("expected ValueError")
            except ValueError:
                pass
        finally:
            await c.close()

    asyncio.run(run())


def test_bidirectional_asymmetric_generation_invalidation(monkeypatch):
    generation.reset()
    blob = struct.pack("<4f", 1.0, 0.0, 0.0, 0.0)

    async def run():
        async with aiosqlite.connect(":memory:") as db:
            await db.execute(
                "CREATE TABLE memories (id INTEGER PRIMARY KEY, agent_id TEXT DEFAULT 'a1', project_id TEXT DEFAULT '', channel TEXT DEFAULT '', embedding BLOB, embedding_model TEXT NOT NULL DEFAULT '')"
            )
            await db.execute(
                "CREATE TABLE episodes (id INTEGER PRIMARY KEY, agent_id TEXT DEFAULT 'a1', project_id TEXT DEFAULT '', channel TEXT DEFAULT '', embedding BLOB, embedding_model TEXT NOT NULL DEFAULT '')"
            )
            await db.execute("INSERT INTO memories (id, embedding, embedding_model) VALUES (1, ?, '')", (blob,))

            monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
            monkeypatch.setattr(config, "EMBEDDING_MODEL_MODE", "reject")
            monkeypatch.setattr(config, "EMBEDDING_DOCUMENT_PREFIX", "passage: ")
            monkeypatch.setattr(config, "EMBEDDING_QUERY_PREFIX", "")
            monkeypatch.setattr(config, "EMBEDDING_SEND_INPUT_TYPE", False)

            prim, leg = generation.keys("legacy-model")
            assert prim.startswith("legacy-model+asym:") and leg == prim
            assert generation.has_asymmetric_tag(prim) is True
            assert generation.has_asymmetric_tag("custom+asym:extra") is False
            assert generation.has_asymmetric_tag("custom+asym:aaaaaaaa") is True
            assert nodes.node_set_is_current([(0, 10, True, "legacy-model")], 10, generation.node_keys()) is False
            assert nodes.node_set_is_current([(0, 10, True, generation.node_keys()[0])], 10, generation.node_keys()) is True
            acc = generation.accepted_labels()
            assert acc is not None and "" not in acc

            asym_label = generation.record_keys()[0]
            await db.execute("INSERT INTO memories (id, embedding, embedding_model) VALUES (2, ?, ?)", (blob, asym_label))
            await db.execute("INSERT INTO memories (id, embedding, embedding_model) VALUES (3, ?, 'custom+asym:extra')", (blob,))
            await db.commit()

            rej_on = await vector.rejected_rids(db, [("mem", 1), ("mem", 2), ("mem", 3)])
            assert ("mem", 1) in rej_on and ("mem", 2) not in rej_on and ("mem", 3) in rej_on

            monkeypatch.setattr(config, "EMBEDDING_DOCUMENT_PREFIX", "")
            assert generation.accepted_labels() is None
            rej_off = await vector.rejected_rids(db, [("mem", 1), ("mem", 2), ("mem", 3)])
            assert ("mem", 1) not in rej_off and ("mem", 2) in rej_off and ("mem", 3) not in rej_off

            findings_reject = await checks.check_embedding_model(db, "a1", fix=False)
            assert len(findings_reject) == 1 and findings_reject[0]["count"] == 1
            assert findings_reject[0]["labels"] == [{"label": asym_label, "count": 1}]
            assert findings_reject[0]["mode"] == "reject"

            monkeypatch.setattr(config, "EMBEDDING_MODEL_MODE", "warn")
            findings_warn = await checks.check_embedding_model(db, "a1", fix=False)
            assert len(findings_warn) == 1 and findings_warn[0]["count"] == 1 and findings_warn[0]["mode"] == "warn"

            monkeypatch.setattr(config, "EMBEDDING_MODEL_MODE", "off")
            assert await checks.check_embedding_model(db, "a1", fix=False) == []

    asyncio.run(run())
