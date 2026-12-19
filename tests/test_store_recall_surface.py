"""Agent-facing response polish for do_store and do_recall (v2.5.2).

Both changes are strictly additive on top of the existing JSON shapes so any
existing agent that ignores unknown keys keeps working; these tests pin the
NEW keys so a future refactor cannot silently drop them (which is how the
original items were requested — the internal signals were
already computed but discarded before the response, and the id was already
in hand from the INSERT but not echoed).

Two areas covered:

(2) do_store success responses carry the inserted row id and an ``embedded``
    flag that reports whether any embedding surface was actually populated
    (local blob or remote index push). Dedup skips echo the pre-existing
    row's id when the SELECT probe already has it (the OR IGNORE fallback
    stays id-less by design; see the branch comment).

(3) do_recall messages carry ``match_reason = {"signal": ..., "score": ...,
    ...breakdown}`` for scored rows, so agents can tell WHY a row surfaced
    instead of guessing from opaque ``confidence``. Unscored cascade rows
    omit the key. The pre-existing ``confidence`` field's shape is
    unchanged (2.6.0 owns any scoring reshape per charter §5).
"""

import contextlib

import pytest
import pytest_asyncio

from cpersona import session
from cpersona import memory_handlers
from cpersona.database import get_db


@pytest_asyncio.fixture
async def clean_db():
    """A freshly-truncated DB, mirroring the fixture in test_audit_2439.py.

    Also resets sqlite_sequence so id assertions below (memory #1, memory #2)
    are stable regardless of collection order — the whole suite shares one
    DB singleton, and a prior test's inserts otherwise shift AUTOINCREMENT.
    """
    session.reset_pauses_for_tests()
    db = await get_db()
    for table in ("memories", "episodes", "profiles", "pending_memory_tasks"):
        await db.execute(f"DELETE FROM {table}")
    await db.execute(
        "DELETE FROM sqlite_sequence WHERE name IN "
        "('memories','episodes','profiles','pending_memory_tasks')"
    )
    await db.commit()
    return db


# ---------------------------------------------------------------------------
# (2) do_store: id + embedded on success, id echo on dedup skip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_store_success_returns_id_matching_db_row(clean_db):
    """The success response's ``id`` must be the actual row id, so the caller
    can chain (e.g. update_memory) without a follow-up SELECT."""
    db = clean_db
    res = await memory_handlers.do_store(
        "a1", {"content": "first message", "source": {"type": "User"}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    assert res["result"] == "stored", res
    assert "id" in res, res
    row = await db.execute_fetchall("SELECT id, content FROM memories WHERE id = ?", (res["id"],))
    assert len(row) == 1 and row[0][1] == "first message"


@pytest.mark.asyncio
async def test_store_embedded_false_under_mode_none(clean_db):
    """Under the hermetic default (CPERSONA_EMBEDDING_MODE=none — see conftest),
    ``vector._embedding_client`` stays None so no local blob is produced and no
    remote push happens. ``embedded`` MUST be false — an agent using it to
    decide whether to fall back to keyword-only retrieval would otherwise
    silently over-trust an unembedded corpus."""
    res = await memory_handlers.do_store(
        "a1", {"content": "unembedded row", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    assert res["result"] == "stored", res
    assert res["embedded"] is False, res


@pytest.mark.asyncio
async def test_store_embedded_true_when_local_blob_present(clean_db, fake_embedding_client):
    """With the deterministic fake embedding client wired (mode == 'local' path
    in the current default), the store path packs a blob and the INSERT persists
    it — ``embedded`` MUST report true so the recall side's vector branch is
    trustable."""
    res = await memory_handlers.do_store(
        "a1", {"content": "embedded row", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    assert res["result"] == "stored", res
    assert res["embedded"] is True, res


@pytest.mark.asyncio
async def test_store_dedup_content_echoes_existing_id(clean_db):
    """The content-dedup skip response MUST echo the pre-existing row's id,
    so an idempotent write path (e.g. a retry on transient error) can pick
    up the row it collided with."""
    first = await memory_handlers.do_store(
        "a1", {"content": "shared content", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    assert first["result"] == "stored", first
    dup = await memory_handlers.do_store(
        "a1", {"content": "shared content", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    assert dup["result"] == "skipped" and dup.get("reason") == "duplicate content", dup
    assert dup.get("id") == first["id"], dup


@pytest.mark.asyncio
async def test_store_dedup_msg_id_echoes_existing_id(clean_db):
    """The msg_id-dedup skip response MUST also echo the pre-existing row's id."""
    first = await memory_handlers.do_store(
        "a1", {"id": "m-1", "content": "row A", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    assert first["result"] == "stored", first
    dup = await memory_handlers.do_store(
        "a1", {"id": "m-1", "content": "row B", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    assert dup["result"] == "skipped" and dup.get("reason") == "duplicate msg_id", dup
    assert dup.get("id") == first["id"], dup


@pytest.mark.asyncio
async def test_concurrent_unique_index_loser_reports_skipped(clean_db, monkeypatch):
    """bug-194: the third dedup outcome — the OR IGNORE / rowcount==0 backstop.

    The two branches above answer from a SELECT probe, so they can echo the
    existing id. This one fires only when another writer landed the same row
    AFTER those probes ran and BEFORE this INSERT (the bug-010 TOCTOU window),
    and it stays id-less by design: recovering the id would need a fresh SELECT
    through the very window that was just lost. That asymmetry is a contract
    callers key on ("id is optional under result='skipped'"), and nothing
    exercised it — the SELECT probes are WIDER than the UNIQUE indexes (γ-visible
    vs exact-bucket, bug-106), so no ordinary input can reach this branch.

    So the race is simulated: the first entry into do_store's write seam commits
    the colliding row through a separate transaction, then hands the real seam
    back. do_store's own INSERT OR IGNORE then genuinely finds the row present
    and reports rowcount 0 — the real statement, against the real index.
    """
    db = clean_db
    indexes = await db.execute_fetchall(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_memories_dedup_content'"
    )
    assert indexes, "the v12 dedup UNIQUE index is missing; this branch cannot be reached"
    # The name is not the precondition — UNIQUE is. An earlier test that replaced
    # this index with a non-UNIQUE one of the same name used to satisfy a
    # name-only check and then surface here as `INSERT OR IGNORE` reporting
    # 'stored', which reads as a bug in do_store rather than as a missing
    # constraint.
    assert "UNIQUE" in (indexes[0][0] or "").upper(), (
        "idx_memories_dedup_content exists but is not UNIQUE, so INSERT OR IGNORE "
        f"has nothing to conflict with and this branch cannot be reached: {indexes[0][0]!r}"
    )

    content = "the row that loses the insert race"
    real_transaction = memory_handlers.transaction
    entries = {"n": 0}

    @contextlib.asynccontextmanager
    async def racing_transaction():
        if entries["n"] == 0:
            entries["n"] = 1
            # The write lock is not reentrant, so the interloper's write has to
            # complete in its own scope before do_store's begins.
            async with real_transaction() as racer:
                await racer.execute(
                    "INSERT INTO memories (agent_id, project_id, msg_id, content, source,"
                    " timestamp, metadata, channel) VALUES (?, '', '', ?, '{}', 't', '{}', '')",
                    ("a1", content),
                )
        async with real_transaction() as inner:
            yield inner

    monkeypatch.setattr(memory_handlers, "transaction", racing_transaction)
    res = await memory_handlers.do_store(
        "a1", {"content": content, "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )

    assert entries["n"] == 1, "the race was never armed — do_store did not take the write seam"
    assert res.get("result") == "skipped", res
    assert res.get("ok") is True, res
    assert "unique index" in res.get("reason", ""), res
    assert "id" not in res, (
        "the OR IGNORE fallback must stay id-less — echoing an id here would mean "
        "re-entering the TOCTOU window this branch exists to absorb"
    )
    rows = await db.execute_fetchall(
        "SELECT COUNT(*) FROM memories WHERE agent_id = 'a1' AND content = ?", (content,)
    )
    assert rows[0][0] == 1, "the losing INSERT must not have duplicated the row"


# ---------------------------------------------------------------------------
# (3) do_recall: match_reason on scored rows, absent on unscored, confidence unchanged
# ---------------------------------------------------------------------------


class _FakeDB:
    """Answers exactly the queries do_recall / _apply_recall_scoring issue in the
    scoring loop. Modelled on test_do_recall_response._FakeDB.

    ``memory_count`` is returned as 500 so the adaptive gate is permissive
    enough for the scored rows below to pass through untouched — this test is
    about the response shape, not the gate.
    """

    def __init__(self):
        self.executed: list[str] = []

    async def execute_fetchall(self, sql, params=()):
        s = " ".join(sql.split())
        if s.startswith("SELECT MIN(timestamp), MAX(timestamp)"):
            return [("2026-07-22T10:00:00+00:00", "2026-07-22T12:00:00+00:00")]
        if s.startswith("SELECT id, recall_count, last_recalled_at"):
            return [(1, 0, ""), (2, 0, ""), (3, 0, "")]
        if s.startswith("SELECT COUNT(*)"):
            return [(500,)]
        if s.startswith("SELECT created_at FROM episodes"):
            return []
        return []

    async def execute(self, sql, params=()):
        self.executed.append(" ".join(sql.split()))
        return None

    async def commit(self):
        return None


def _install_fake_recall(monkeypatch, rows, mode="rsf", confidence=True):
    """Patch the seam CMs + the mode's retrieval driver so do_recall runs its
    real scoring / response loop on the caller's synthetic ``rows``. Same
    pattern as test_do_recall_response._patch."""
    import contextlib

    fake = _FakeDB()

    # One double stands in for both seams, and the write seam takes a keyword
    # (transaction(scope_stats_neutral=...)). Accepting and ignoring it keeps the
    # double honest: a signature that refuses it turns the recall-count bump into a
    # TypeError the handler swallows as "non-fatal", i.e. a silently skipped write.
    @contextlib.asynccontextmanager
    async def fake_cm(**_seam_kwargs):
        yield fake

    async def fake_driver(db, agent_id, query, limit, deep, channel="", exclude_set=None,
                          project_id=None, source_id="", query_vec_out=None):
        # Deep-copy so the do_recall scoring pipeline mutates OUR list, not the
        # test's constant — otherwise a second recall in the same test would
        # see leftover _confidence_score / _rid entries.
        import copy
        return copy.deepcopy(rows)

    monkeypatch.setattr(memory_handlers, "connection", fake_cm)
    monkeypatch.setattr(memory_handlers, "transaction", fake_cm)
    monkeypatch.setattr(memory_handlers, "CONFIDENCE_ENABLED", confidence)
    monkeypatch.setattr(memory_handlers, "CONFIDENCE_ORDERING", "legacy")  # the pre-2.6.0a7 confidence ordering
    monkeypatch.setattr(memory_handlers, "RECALL_MODE", mode)
    if mode == "rsf":
        monkeypatch.setattr(memory_handlers, "_recall_rsf", fake_driver)
    elif mode == "rrf":
        monkeypatch.setattr(memory_handlers, "_recall_rrf", fake_driver)
    else:
        monkeypatch.setattr(memory_handlers, "_recall_cascade", fake_driver)
    return fake


@pytest.mark.asyncio
async def test_recall_scored_row_carries_match_reason_with_signal(monkeypatch):
    """Fusion-scored rows (rsf mode + CONFIDENCE_ENABLED) must expose
    match_reason. Under confidence-on, _gate_score's precedence gives
    signal='confidence' — that's the branch the runtime quality gate would
    key on, so agents get the same explanation as the gate."""
    rows = [
        {"id": 1, "content": "vector rich match", "source": {"System": "t"},
         "timestamp": "2026-07-22T12:00:00+00:00",
         "_cosine": 0.82, "_rsf_score": 0.82, "_rid": ("mem", 1)},
        {"id": 2, "content": "second match", "source": {"System": "t"},
         "timestamp": "2026-07-22T11:30:00+00:00",
         "_cosine": 0.55, "_rsf_score": 0.55, "_rid": ("mem", 2)},
    ]
    _install_fake_recall(monkeypatch, rows, mode="rsf", confidence=True)
    out = await memory_handlers.do_recall("agent.t", "vector rich match", limit=5)
    msgs = out["messages"]
    assert len(msgs) == 2, msgs
    for m in msgs:
        mr = m.get("match_reason")
        assert mr is not None, m
        # Confidence takes precedence over rsf/cosine in _gate_score.
        assert mr["signal"] == "confidence", mr
        assert isinstance(mr["score"], (int, float)) and 0.0 <= mr["score"] <= 1.0, mr
        # Breakdown carries the cosine / rsf the ranking layer produced. These
        # are agent-facing signals — pinning them here catches an accidental
        # pop-before-expose refactor.
        assert "cosine" in mr and mr["cosine"] > 0.0, mr
        assert "rsf" in mr and mr["rsf"] > 0.0, mr
        # rrf was never on these rows, so it must NOT be fabricated.
        assert "rrf" not in mr, mr


@pytest.mark.asyncio
async def test_recall_confidence_off_signal_reports_underlying_fused_branch(monkeypatch):
    """With CONFIDENCE_ENABLED=False, _gate_score's precedence chain falls
    through to the fused signal actually present on the row (rsf here) — so
    agents see the branch the gate keys on in this deployment, not a stale
    'confidence' answer from a config it isn't running."""
    rows = [
        {"id": 1, "content": "rsf-only row", "source": {"System": "t"},
         "timestamp": "2026-07-22T12:00:00+00:00",
         "_cosine": 0.7, "_rsf_score": 0.7, "_rid": ("mem", 1)},
    ]
    _install_fake_recall(monkeypatch, rows, mode="rsf", confidence=False)
    out = await memory_handlers.do_recall("agent.t", "rsf-only row", limit=5)
    msgs = out["messages"]
    assert len(msgs) == 1, msgs
    mr = msgs[0]["match_reason"]
    # With confidence off, rsf wins the precedence.
    assert mr["signal"] == "rsf", mr
    assert mr["score"] == pytest.approx(mr["rsf"]), mr
    # And the agent-facing confidence dict is not fabricated either.
    assert "confidence" not in msgs[0], msgs[0]


@pytest.mark.asyncio
async def test_recall_unscored_row_omits_match_reason(monkeypatch):
    """A cascade-style row with no fusion score AND no cosine (episode/keyword
    stage, confidence off) has no signal for _gate_score to key on. The key
    MUST be omitted so an agent can distinguish 'no signal at all' from
    'signal happened to be zero'."""
    rows = [
        {"id": 1, "content": "unscored keyword row", "source": {"System": "t"},
         "timestamp": "2026-07-22T12:00:00+00:00"},
    ]
    _install_fake_recall(monkeypatch, rows, mode="cascade", confidence=False)
    out = await memory_handlers.do_recall("agent.t", "unscored keyword row", limit=5)
    msgs = out["messages"]
    assert len(msgs) == 1, msgs
    assert "match_reason" not in msgs[0], msgs[0]


@pytest.mark.asyncio
async def test_recall_confidence_field_shape_unchanged(monkeypatch):
    """Charter §5: any scoring semantics reshape lives in 2.6.0. The 2.5.2
    additive changes MUST NOT touch the ``confidence`` dict's keys or nesting
    — a rename here would break every agent that already reads it."""
    rows = [
        {"id": 1, "content": "shape-pin row", "source": {"System": "t"},
         "timestamp": "2026-07-22T12:00:00+00:00",
         "_cosine": 0.82, "_rsf_score": 0.82, "_rid": ("mem", 1)},
    ]
    _install_fake_recall(monkeypatch, rows, mode="rsf", confidence=True)
    out = await memory_handlers.do_recall("agent.t", "shape-pin row", limit=5)
    msg = out["messages"][0]
    conf = msg.get("confidence")
    assert isinstance(conf, dict) and "score" in conf, conf
    assert isinstance(conf["score"], (int, float)) and 0.0 <= conf["score"] <= 1.0, conf


# ---------------------------------------------------------------------------
# (b1-1, 2.5.2b1 CONTRACT BREAK) do_store returns a discriminated outcome
#
# Pre-b1 every branch returned ok=True and signalled non-writes with an
# easily-missed ``skipped: true``; a refusal was indistinguishable from a
# success for the caller who checks the obvious field. These tests pin the
# replacement: ``result`` is present on every response, and ``ok`` tracks the
# verdict.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_content_is_rejected_not_reported_ok(clean_db):
    """The regression that motivated the break: a store that wrote nothing
    used to answer ok=True."""
    res = await memory_handlers.do_store("a1", {"content": "", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"})
    assert res["result"] == "rejected", res
    assert res["ok"] is False, res
    assert res["reason"] == "empty content"
    assert "id" not in res, "a rejection must not hand back an id"
    rows = await clean_db.execute_fetchall("SELECT COUNT(*) FROM memories")
    assert rows[0][0] == 0


@pytest.mark.asyncio
async def test_content_that_sanitizes_to_empty_is_rejected(clean_db):
    """Same verdict for content that survives the caller but not the sanitizer
    — the row would have been empty, so nothing is written."""
    res = await memory_handlers.do_store(
        "a1", {"content": "[Memory from 2026-01-01] ", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    assert res["result"] == "rejected" and res["ok"] is False, res
    assert res["reason"] == "empty after sanitization"


@pytest.mark.asyncio
async def test_dedup_is_skipped_not_rejected(clean_db):
    """Dedup is the third verdict, deliberately distinct from a rejection:
    nothing was written and nothing is wrong, because the memory is already
    there. ok stays True and the pre-existing id comes back."""
    first = await memory_handlers.do_store(
        "a1", {"content": "same", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    dup = await memory_handlers.do_store(
        "a1", {"content": "same", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"}
    )
    assert first["result"] == "stored" and first["ok"] is True
    assert dup["result"] == "skipped" and dup["ok"] is True, dup
    assert dup["id"] == first["id"]


@pytest.mark.asyncio
async def test_paused_persistence_is_a_skip_distinguishable_by_persisted(clean_db):
    """The no-persist branch is a skip too, so ``result`` alone cannot tell it
    from a dedup hit — ``persisted`` is the discriminator, and it must stay."""
    session.pause_for(session.TRANSPORT_KEY, False, 120)
    try:
        res = await memory_handlers.do_store("a1", {"content": "paused", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"})
    finally:
        session.reset_pauses_for_tests()
    assert res["result"] == "skipped", res
    assert res["persisted"] is False, res
    assert res["embedded"] is False


@pytest.mark.asyncio
async def test_every_store_outcome_carries_result(clean_db, monkeypatch):
    """Totality: the discriminator is only useful if no branch omits it —
    including the operating-context gate, which lives in the boundary layer
    above the handler and used to answer in a shape of its own."""
    from cpersona import operating_context, server

    stored = await memory_handlers.do_store("a1", {"content": "row", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"})
    skipped = await memory_handlers.do_store("a1", {"content": "row", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"})
    rejected = await memory_handlers.do_store("a1", {"content": "", "source": {}, "timestamp": "2026-07-22T00:00:00+00:00"})
    assert [r["result"] for r in (stored, skipped, rejected)] == ["stored", "skipped", "rejected"]

    monkeypatch.setattr(
        operating_context, "check_project_id", lambda *a, **k: ("", None, "unknown project_id 'nope'")
    )
    gated = await server.do_store_boundary("a1", {"content": "row2"}, project_id="nope")
    assert gated["result"] == "rejected" and gated["ok"] is False, gated
    assert gated["reason"] == "unknown project_id 'nope'"
    assert gated["error"] == gated["reason"], "the shared gate shape is kept alongside"
