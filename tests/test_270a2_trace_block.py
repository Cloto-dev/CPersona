"""A recall trace's block_source, as one agent's caller meets it (bug-1029).

Which read served the block arm is decided by the block change log and the
block index file, and every agent's writes move both: once the records changed
since the build pass the bound on rows read live, the read goes to SQLite
(``live_bound``), and a rebuild, which the queue starts after block writes of
any agent, starts the counts again. So the source, its reason and
``live_rows`` all could change when another agent wrote. A
caller whose grant does not reach every agent now receives no block_source at
all, whatever read served it; a caller that reads every agent keeps it as it
was. The answer is the same either way.

The bound is lowered for these tests so that a few records of another agent
pass it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import jsonschema
import pytest

from cpersona import block_index, config, reconstruct, recall_trace, session
from cpersona import memory_handlers as mh
from tests.test_270a2_trace_keyword import (
    AGENT,
    BLOCK_INSERT,
    EVERY_AGENT_READ,
    ONE_AGENT,
    OTHER,
    STAMP,
    _block_setup,
    _caller,
    _scratch_database,
)

QUERY = "zzarquon nebulite"
BOUND = 2  # LIVE_ROW_BOUND for these tests
TRACE_SCHEMA = jsonschema.Draft202012Validator(json.loads(
    (Path(__file__).resolve().parents[1] / "docs/schemas/recall-trace-v2.schema.json").read_text()
))


@pytest.fixture(autouse=True)
def _clean_pauses():
    session.reset_pauses_for_tests()
    yield
    session.reset_pauses_for_tests()


async def _traced(kind):
    """The answer's refs and the trace of the recall that produced it."""
    if kind == "recall":
        out = await mh.do_recall(AGENT, QUERY, limit=3, trace=True)
        assert "error" not in out, out
        return [m["ref"] for m in out["messages"]], out["trace"]
    out = await reconstruct.do_reconstruct(AGENT, QUERY, count=2, trace=True)
    assert "error" not in out, out
    return [item["head_ref"] for item in out["items"]], out["trace"]["recall"]


async def _other_agent_writes(db, n):
    """``n`` records of the other agent change after the build: their blocks are logged."""
    width, model = (await db.execute_fetchall("SELECT length(embedding_bits), embedding_model FROM record_blocks LIMIT 1"))[0]
    for _ in range(n):
        cursor = await db.execute(
            "INSERT INTO memories (agent_id, content, timestamp)"
            " VALUES (?, 'elsewhere ' || (SELECT COUNT(*) FROM memories), ?)", (OTHER, STAMP)
        )
        await db.execute(BLOCK_INSERT, (cursor.lastrowid, OTHER, b"\x00" * width, model))
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["recall", "reconstruct"])
async def test_bug_1029_a_one_agent_caller_reads_no_block_source_another_agent_moves(
    monkeypatch, fake_embedding_client, kind
):
    monkeypatch.setattr(block_index, "LIVE_ROW_BOUND", BOUND)
    async with _scratch_database() as db:
        await _block_setup(monkeypatch, db)
        with _caller(monkeypatch, ONE_AGENT):
            answer_before, before = await _traced(kind)
        with _caller(monkeypatch, EVERY_AGENT_READ):
            assert (await _traced(kind))[1]["block_source"]["source"] == "file"
        # Each of the other agent's changed records is a row the live read counts.
        await _other_agent_writes(db, BOUND + 1)
        with _caller(monkeypatch, EVERY_AGENT_READ):
            assert (await _traced(kind))[1]["block_source"] == {"source": "sqlite", "reason": "live_bound"}
        with _caller(monkeypatch, ONE_AGENT):
            answer_after, after = await _traced(kind)
    assert after.get("block_source") == before.get("block_source"), (
        "a caller whose grant reaches one agent read which read served the block arm, and it moved when "
        f"another agent wrote: before {before.get('block_source')}, after {after.get('block_source')}"
    )
    assert "block_source" not in before and "block_source" not in after, (before, after)
    assert answer_after == answer_before and answer_before, (answer_before, answer_after)


@pytest.mark.asyncio
async def test_bug_1029_a_caller_that_reads_every_agent_keeps_block_source(monkeypatch, fake_embedding_client):
    monkeypatch.setattr(block_index, "LIVE_ROW_BOUND", BOUND)
    async with _scratch_database() as db:
        await _block_setup(monkeypatch, db)
        traces = []
        with _caller(monkeypatch, EVERY_AGENT_READ):
            answer, trace = await _traced("recall")
            traces.append(trace)
            assert trace["block_source"] == {"source": "file", "changed_records": 0, "live_rows": 0}
            await _other_agent_writes(db, BOUND)
            at_bound, trace = await _traced("recall")
            traces.append(trace)
            assert trace["block_source"] == {"source": "file", "changed_records": BOUND, "live_rows": 0}
            await _other_agent_writes(db, 1)
            past_bound, trace = await _traced("recall")
            traces.append(trace)
            assert trace["block_source"] == {"source": "sqlite", "reason": "live_bound"}
        with _caller(monkeypatch, ONE_AGENT):
            traces.append((await _traced("recall"))[1])
    assert answer == at_bound == past_bound and answer, (answer, at_bound, past_bound)
    # The published schema accepts the field where it is given and its absence where it is not.
    assert [[e.message for e in TRACE_SCHEMA.iter_errors(t)] for t in traces] == [[]] * 4


@pytest.mark.asyncio
async def test_bug_1029_no_read_of_the_block_arm_reaches_a_one_agent_caller(monkeypatch, fake_embedding_client):
    """Off, no file, the file, the bound passed, and a read that raised: none is
    returned to a one-agent caller, and every one is to a caller that reads every agent."""
    monkeypatch.setattr(block_index, "LIVE_ROW_BOUND", BOUND)
    seen: dict[str, tuple] = {}

    async def both(state):
        with _caller(monkeypatch, ONE_AGENT):
            scoped = (await _traced("recall"))[1].get("block_source")
        with _caller(monkeypatch, EVERY_AGENT_READ):
            whole = (await _traced("recall"))[1].get("block_source")
        seen[state] = (scoped, whole)

    async with _scratch_database() as db:
        await _block_setup(monkeypatch, db)
        await both("file")
        monkeypatch.setattr(config, "BLOCK_INDEX_ENABLED", False)
        await both("off")
        monkeypatch.setattr(config, "BLOCK_INDEX_ENABLED", True)
        await _other_agent_writes(db, BOUND + 1)
        await both("live_bound")

        async def raises(*args, **kwargs):
            raise RuntimeError("the file could not be read")

        with monkeypatch.context() as m:
            m.setattr(block_index, "examined", raises)
            await both("error")
        os.remove(block_index.index_path())  # the scratch database's own file
        await both("no_file")

    assert {state: whole.get("reason", whole["source"]) for state, (_, whole) in seen.items()} == {
        "file": "file", "off": "off", "live_bound": "live_bound", "error": "error", "no_file": "no_file",
    }, seen
    assert {state: scoped for state, (scoped, _) in seen.items()} == dict.fromkeys(seen), seen


REASONS = (
    "off", "no_file", "unusable", "width", "no_log", "logging_off", "generation",
    "newer_than_snapshot", "pruned", "schema_changed", "live_bound", "unholdable_value", "error",
)


@pytest.mark.parametrize("source, fields", [
    ("file", {"changed_records": 3, "live_rows": 1}),
    *[("sqlite", {"reason": reason}) for reason in REASONS],
], ids=["file", *REASONS])
def test_bug_1029_the_recorder_keeps_block_source_for_a_corpus_wide_caller_only(source, fields):
    scoped = recall_trace.TraceRecorder(corpus_wide=False)
    scoped.block_source(source, **fields)
    assert "block_source" not in scoped.data, scoped.data["block_source"]
    whole = recall_trace.TraceRecorder(corpus_wide=True)
    whole.block_source(source, **fields)
    assert whole.data["block_source"] == {"source": source, **fields}
