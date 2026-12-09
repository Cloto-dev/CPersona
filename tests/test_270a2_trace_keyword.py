"""A recall trace and the keyword arms, as one agent's caller meets them.

Two kinds of defect, found in 2.7.0a1:

1. Statistics the trace carried were computed over every agent in the store,
   so a caller whose grant reaches one agent could read through them how other
   agents' records changed (bug-958: the full-text arms' raw bm25; bug-1007: the
   keyword_ranking report; bug-993: block_source.changed_records). Such a
   caller now receives no field whose value another agent's rows move; a caller
   that reads every agent keeps the trace as it was.
2. The keyword arms' work grew with the query, which is the caller's (bug-969:
   one OR'd phrase per distinct token or trigram, and phrases as long as the
   query; bug-987: the LIKE fallback matching the whole query as one pattern).
   Each is now bounded by a constant, pinned here at the bound itself.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile

import pytest
import pytest_asyncio

from cpersona import acl, block_index, config, database, session
from cpersona import memory_handlers as mh
from cpersona.database import get_db

AGENT = "agent.u04-own"
OTHER = "agent.u04-other"
SOURCE = '{"type": "User", "id": "u"}'
STAMP = "2026-12-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def _clean_pauses():
    session.reset_pauses_for_tests()
    yield
    session.reset_pauses_for_tests()


@pytest_asyncio.fixture
async def clean_db():
    db = await get_db()
    for table in ("memories", "episodes", "profiles", "pending_memory_tasks"):
        await db.execute(f"DELETE FROM {table}")
    await db.commit()
    yield db
    for table in ("memories", "episodes", "profiles", "pending_memory_tasks"):
        await db.execute(f"DELETE FROM {table}")
    await db.commit()


async def _memories(db, agent, contents):
    await db.executemany(
        "INSERT INTO memories (agent_id, project_id, channel, content, source, timestamp)"
        " VALUES (?, '', '', ?, ?, ?)",
        [(agent, c, SOURCE, STAMP) for c in contents],
    )
    await db.commit()


async def _episodes(db, agent, summaries):
    await db.executemany(
        "INSERT INTO episodes (agent_id, project_id, channel, summary, keywords, start_time)"
        " VALUES (?, '', '', ?, '', ?)",
        [(agent, s, STAMP) for s in summaries],
    )
    await db.commit()


@contextlib.contextmanager
def _caller(monkeypatch, grants):
    """Run the block as an ACL client holding ``grants``."""
    config_ = acl.AclConfig(grants_by_client={"client": grants}, token_entries=(("client-token", "client"),))
    monkeypatch.setattr(acl, "_active_config", config_)
    token = acl.set_principal(acl.Principal("client"))
    try:
        yield
    finally:
        acl.reset_principal(token)


ONE_AGENT = {AGENT: acl.PERM_WRITE}
EVERY_AGENT_READ = {"*": acl.PERM_READ}


async def _trace(query, limit=5):
    out = await mh.do_recall(AGENT, query, limit=limit, trace=True)
    assert "error" not in out, out
    return out["trace"]


# --------------------------------------------------------------------------
# bug-958: the full-text arms' raw bm25 is scored over every agent's rows
# --------------------------------------------------------------------------
PROBE = "zqxnonce"


async def _probe_store(db):
    """The caller's own rows: one memory and one episode hold the probe phrase."""
    await _memories(db, AGENT, [f"the {PROBE} note"] + [f"ordinary filler memory {n}" for n in range(20)])
    await _episodes(db, AGENT, [f"we spoke about {PROBE}"] + [f"ordinary filler episode {n}" for n in range(20)])


async def _other_agent_holds_the_probe(db):
    await _memories(db, OTHER, [f"{PROBE} held elsewhere {n}" for n in range(4)])
    await _episodes(db, OTHER, [f"{PROBE} spoken of elsewhere {n}" for n in range(4)])


def _fts_arms(trace):
    return {name: trace["arms"][name] for name in ("memory_keyword", "episode_fts")}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rrf", "rsf", "cascade"])
async def test_bug_958_a_one_agent_caller_reads_no_score_another_agent_moves(
    clean_db, fake_embedding_client, monkeypatch, mode
):
    monkeypatch.setattr(mh, "RECALL_MODE", mode)
    await _probe_store(clean_db)
    with _caller(monkeypatch, ONE_AGENT):
        before = _fts_arms(await _trace(PROBE))
    assert before["memory_keyword"] and before["episode_fts"], f"the probe rows are found by keyword: {before}"
    await _other_agent_holds_the_probe(clean_db)
    with _caller(monkeypatch, ONE_AGENT):
        after = _fts_arms(await _trace(PROBE))
    assert after == before, (
        "a caller whose grant reaches one agent read full-text scores that moved when another agent "
        f"stored the phrase: before {before}, after {after}"
    )


@pytest.mark.asyncio
async def test_bug_958_the_recall_trace_inside_a_reconstruct_trace_withholds_them_too(
    clean_db, fake_embedding_client, monkeypatch
):
    from cpersona import reconstruct

    monkeypatch.setattr(mh, "RECALL_MODE", "rrf")
    await _probe_store(clean_db)

    async def arms():
        with _caller(monkeypatch, ONE_AGENT):
            out = await reconstruct.do_reconstruct(AGENT, PROBE, trace=True)
        return _fts_arms(out["trace"]["recall"])

    before = await arms()
    assert before["memory_keyword"], before
    await _other_agent_holds_the_probe(clean_db)
    after = await arms()
    assert after == before, f"reconstruct's trace.recall moved with another agent's rows: {before} -> {after}"


@pytest.mark.asyncio
@pytest.mark.parametrize("grants", [None, EVERY_AGENT_READ], ids=["no-acl", "read-on-every-agent"])
async def test_bug_958_a_caller_that_reads_every_agent_keeps_the_raw_scores(
    clean_db, fake_embedding_client, monkeypatch, grants
):
    """The control: the setup does move the scores, and the operator still reads them."""
    monkeypatch.setattr(mh, "RECALL_MODE", "rrf")
    await _probe_store(clean_db)
    scope = _caller(monkeypatch, grants) if grants is not None else contextlib.nullcontext()
    with scope:
        before = _fts_arms(await _trace(PROBE))
    await _other_agent_holds_the_probe(clean_db)
    with _caller(monkeypatch, grants) if grants is not None else contextlib.nullcontext():
        after = _fts_arms(await _trace(PROBE))
    for arms in (before, after):
        for name, rows in arms.items():
            assert rows and all(isinstance(r.get("raw"), float) for r in rows), (name, rows)
    assert after["memory_keyword"][0]["raw"] != before["memory_keyword"][0]["raw"]
    assert after["episode_fts"][0]["raw"] != before["episode_fts"][0]["raw"]


@pytest.mark.asyncio
async def test_bug_958_a_one_agent_caller_keeps_the_scores_no_other_agent_moves(
    clean_db, fake_embedding_client, monkeypatch
):
    """Only the full-text arms' scores are withheld: the vector arm's cosine is the
    caller's own row against its own query, and stays."""
    monkeypatch.setattr(mh, "RECALL_MODE", "rrf")
    await mh.do_store(AGENT, {"content": PROBE, "source": {"System": "test"}})
    with _caller(monkeypatch, ONE_AGENT):
        trace = await _trace(PROBE)
    near = trace["arms"]["vector_near"]
    assert near and all(isinstance(r.get("raw"), float) for r in near), near
    assert all("raw" not in r for r in trace["arms"]["memory_keyword"]), trace["arms"]["memory_keyword"]


# --------------------------------------------------------------------------
# bug-1007: keyword_ranking classifies phrases over every agent's rows
# --------------------------------------------------------------------------
async def _ranking_store(db):
    await _memories(db, AGENT, ["zqxwv decided first"] + [f"ordinary filler {n}" for n in range(3)])


async def _other_agent_makes_the_trigram_common(db):
    await _memories(db, OTHER, [f"pass the salt {n}" for n in range(10)])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["rrf", "cascade"])
async def test_bug_1007_a_one_agent_caller_reads_no_ranking_report_another_agent_moves(
    clean_db, fake_embedding_client, monkeypatch, mode
):
    monkeypatch.setattr(mh, "RECALL_MODE", mode)
    await _ranking_store(clean_db)
    with _caller(monkeypatch, ONE_AGENT):
        before = (await _trace("zqxwv pas")).get("keyword_ranking")
    await _other_agent_makes_the_trigram_common(clean_db)
    with _caller(monkeypatch, ONE_AGENT):
        after = (await _trace("zqxwv pas")).get("keyword_ranking")
    assert after == before, (
        "a caller whose grant reaches one agent read a common-phrase report that appeared when another "
        f"agent stored rows: before {before}, after {after}"
    )


@pytest.mark.asyncio
async def test_bug_1007_a_caller_that_reads_every_agent_keeps_the_report(clean_db, fake_embedding_client, monkeypatch):
    monkeypatch.setattr(mh, "RECALL_MODE", "rrf")
    await _ranking_store(clean_db)
    await _other_agent_makes_the_trigram_common(clean_db)
    with _caller(monkeypatch, EVERY_AGENT_READ):
        report = (await _trace("zqxwv pas")).get("keyword_ranking")
    assert report and report[0]["left_out"] == 1 and report[0]["phrases"] == 2, report


# --------------------------------------------------------------------------
# bug-993: block_source.changed_records counts every agent's changed records
# --------------------------------------------------------------------------
BLOCK_INSERT = (
    "INSERT INTO record_blocks (parent_kind, parent_id, block_index, agent_id, project_id,"
    " channel, start_char, end_char, forced_boundary, embedding_bits, embedding_model)"
    " VALUES ('mem', ?, 0, ?, '', '', 0, 1, 0, ?, ?)"
)


@contextlib.asynccontextmanager
async def _scratch_database():
    saved = (database._db, database.DB_PATH, config.DB_PATH)
    directory = tempfile.mkdtemp()
    database._db = None
    database.DB_PATH = config.DB_PATH = os.path.join(directory, "u04.db")
    block_index._cache.clear()
    try:
        yield await database.get_db()
    finally:
        await database.close_db()
        database._db, database.DB_PATH, config.DB_PATH = saved
        block_index._cache.clear()
        shutil.rmtree(directory, ignore_errors=True)


async def _another_agent_writes_a_record(db):
    """A record of the other agent changes after the build: its blocks are logged."""
    width, model = (await db.execute_fetchall("SELECT length(embedding_bits), embedding_model FROM record_blocks LIMIT 1"))[0]
    cursor = await db.execute(
        "INSERT INTO memories (agent_id, content, timestamp) VALUES (?, 'elsewhere', ?)", (OTHER, STAMP)
    )
    await db.execute(BLOCK_INSERT, (cursor.lastrowid, OTHER, b"\x00" * width, model))
    await db.commit()


async def _block_setup(monkeypatch, db):
    from cpersona import admin_handlers, nodes, tasks

    monkeypatch.setattr(config, "BLOCK_BUILD_ENABLED", True)
    monkeypatch.setattr(config, "BLOCK_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(config, "BLOCK_INDEX_ENABLED", True)
    queue = tasks.MemoryTaskQueue()
    queue._running = True
    monkeypatch.setattr(tasks, "_task_queue", queue)
    for text in ("filler " * 300 + "\n\n" + "zzarquon nebulite was decided against", "zzarquon nebulite"):
        await mh.do_store(AGENT, {"content": text})
    await queue._drain(admin_handlers, mh, nodes)
    assert (await db.execute_fetchall("SELECT COUNT(*) FROM record_blocks"))[0][0] > 0
    assert (await block_index.build_block_index())["built"]


@pytest.mark.asyncio
async def test_bug_993_a_one_agent_caller_reads_no_count_of_other_agents_changes(monkeypatch, fake_embedding_client):
    async with _scratch_database() as db:
        await _block_setup(monkeypatch, db)
        # bug-1029: such a caller gets no block_source at all, so the file read is
        # confirmed through a caller that reads every agent.
        with _caller(monkeypatch, EVERY_AGENT_READ):
            assert (await _trace("zzarquon nebulite", limit=3))["block_source"]["source"] == "file"
        with _caller(monkeypatch, ONE_AGENT):
            before = (await _trace("zzarquon nebulite", limit=3)).get("block_source")
        await _another_agent_writes_a_record(db)
        with _caller(monkeypatch, ONE_AGENT):
            after = (await _trace("zzarquon nebulite", limit=3)).get("block_source")
    assert after == before, (
        "a caller whose grant reaches one agent read a changed-record count that rose when another agent "
        f"wrote: before {before}, after {after}"
    )


@pytest.mark.asyncio
async def test_bug_993_a_caller_that_reads_every_agent_keeps_the_count(monkeypatch, fake_embedding_client):
    async with _scratch_database() as db:
        await _block_setup(monkeypatch, db)
        await _another_agent_writes_a_record(db)
        with _caller(monkeypatch, EVERY_AGENT_READ):
            source = (await _trace("zzarquon nebulite", limit=3))["block_source"]
    assert source == {"source": "file", "changed_records": 1, "live_rows": 0}, source


# --------------------------------------------------------------------------
# bug-969: the MATCH expression is bounded by a constant, not by the query
# --------------------------------------------------------------------------
PHRASE_CAP = 256  # the query's phrases the expression ORs at most
CHAR_CAP = 1024  # the characters of the query the expression is built from
LIKE_CAP = 256  # the longest term the LIKE fallback matches


class _Statements:
    """A database double that answers every statement with no row and keeps them."""

    def __init__(self):
        self.seen: list[tuple[str, tuple]] = []

    async def execute_fetchall(self, sql, params=()):
        self.seen.append((sql, tuple(params)))
        return []

    def matched(self) -> list[str]:
        return [params[0] for sql, params in self.seen if " MATCH ?" in sql]

    def like_patterns(self) -> list[str]:
        return [p for sql, params in self.seen if " LIKE ?" in sql for p in params if isinstance(p, str) and p.startswith("%")]


def _distinct_cjk(n: int) -> str:
    """A run of n distinct CJK ideographs: n - 2 distinct trigrams."""
    return "".join(chr(0x4E00 + i) for i in range(n))


def _phrases_in(expression: str) -> int:
    return expression.count('" OR "') + 1 if expression else 0


@pytest.mark.asyncio
@pytest.mark.parametrize("trigrams", [PHRASE_CAP - 1, PHRASE_CAP, PHRASE_CAP + 1])
async def test_bug_969_the_expression_ors_at_most_the_cap_of_query_phrases(trigrams):
    query = _distinct_cjk(trigrams + 2)
    expected = min(trigrams, PHRASE_CAP)
    assert len(mh._fts_recall_phrases(query)) == expected
    assert _phrases_in(mh._build_fts_recall_query(query)) == expected
    memories, episodes = _Statements(), _Statements()
    await mh._search_memories_keyword(memories, AGENT, query, 10)
    await mh._search_episodes_fts(episodes, AGENT, query, 10)
    for arm, db in (("memory keyword", memories), ("episode", episodes)):
        (expression,) = db.matched()
        assert _phrases_in(expression) == expected, (
            f"the {arm} arm ORed {_phrases_in(expression)} phrases for a query of {trigrams} trigrams"
        )


def test_bug_969_declared_terms_are_kept_past_the_query_cap():
    phrases = mh._fts_recall_phrases(_distinct_cjk(PHRASE_CAP + 50), ["Miz Eye"])
    assert len(phrases) == PHRASE_CAP + 1 and phrases[-1] == '"Miz Eye"', phrases[-3:]


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [CHAR_CAP - 1, CHAR_CAP, CHAR_CAP + 1])
async def test_bug_969_the_expression_reads_at_most_the_cap_of_query_characters(length):
    query = "q" * length
    expected = ['"' + "q" * min(length, CHAR_CAP) + '"']
    assert mh._fts_recall_phrases(query) == expected
    memories, episodes = _Statements(), _Statements()
    await mh._search_memories_keyword(memories, AGENT, query, 10)
    await mh._search_episodes_fts(episodes, AGENT, query, 10)
    for arm, db in (("memory keyword", memories), ("episode", episodes)):
        (expression,) = db.matched()
        assert len(expression) == min(length, CHAR_CAP) + 2, (
            f"the {arm} arm's expression is {len(expression)} characters for a query of {length}"
        )


@pytest.mark.asyncio
async def test_bug_969_a_long_query_still_finds_what_its_first_phrases_hold(clean_db):
    await _memories(clean_db, AGENT, [f"{_distinct_cjk(5)}の話", "別の話です"])
    async with mh.connection() as db:
        rows = await mh._search_memories_keyword(db, AGENT, _distinct_cjk(5_000), 10)
    assert [r["content"] for r in rows] == [f"{_distinct_cjk(5)}の話"]


# --------------------------------------------------------------------------
# bug-987: the LIKE fallback's pattern is bounded by a constant
# --------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("fts", [True, False], ids=["fts-found-nothing", "fts-off"])
@pytest.mark.parametrize("length", [LIKE_CAP - 1, LIKE_CAP, LIKE_CAP + 1])
async def test_bug_987_the_like_fallback_matches_terms_up_to_the_cap(monkeypatch, fts, length):
    monkeypatch.setattr(mh, "FTS_ENABLED", fts)
    query = "a" * (length - 1) + "b"
    db = _Statements()
    await mh._search_memories_keyword(db, AGENT, query, 10)
    patterns = db.like_patterns()
    if length <= LIKE_CAP:
        assert patterns == [f"%{query}%"], patterns
    else:
        assert not patterns, f"a LIKE pattern of {max(map(len, patterns))} characters was handed to SQLite"


@pytest.mark.asyncio
async def test_bug_987_a_short_term_still_matches_beside_a_long_query(clean_db, monkeypatch):
    """Leaving the long query's pattern out keeps the others of the statement."""
    monkeypatch.setattr(mh, "FTS_ENABLED", False)
    await _memories(clean_db, AGENT, ["the kestrel nests on the tower", "an unrelated row"])
    async with mh.connection() as db:
        long_query = await mh._search_memories_keyword(db, AGENT, "k" * (LIKE_CAP + 1), 10, extra_terms=["ke"])
    assert [r["content"] for r in long_query] == ["the kestrel nests on the tower"]


@pytest.mark.asyncio
async def test_bug_987_a_term_at_the_cap_is_still_matched(clean_db, monkeypatch):
    monkeypatch.setattr(mh, "FTS_ENABLED", False)
    held = "k" * (LIKE_CAP - 1) + "z"
    await _memories(clean_db, AGENT, [f"before {held} after", "an unrelated row"])
    async with mh.connection() as db:
        rows = await mh._search_memories_keyword(db, AGENT, held, 10)
    assert [r["content"] for r in rows] == [f"before {held} after"]
