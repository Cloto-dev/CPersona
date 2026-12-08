"""Tests for per-agent recall precision (knob 3, v2.4.29).

Covers the beta resolver, sidecar round-trip of the per-agent override, and the
set_recall_precision handler's resolution / clear / error / no-persist branches —
all without a resident embedding server (do_calibrate_threshold is monkeypatched so
the simulate-query recall pipeline never runs, matching the v2.4.28 lesson that hot-path
calibration must be exercised with a mocked backend rather than skipped).
"""
import os
import tempfile

import pytest

# admin_handlers imports config which needs a DB path; set one (never opened here).
_tmpdir = tempfile.mkdtemp()
os.environ.setdefault("CPERSONA_DB_PATH", os.path.join(_tmpdir, "test_recall_precision.db"))
os.environ.setdefault("CPERSONA_EMBEDDING_MODE", "none")

from cpersona import admin_handlers # noqa: E402
from cpersona import config # noqa: E402
from cpersona import session # noqa: E402
from cpersona import vector # noqa: E402
from cpersona.database import get_db # noqa: E402


@pytest.fixture(autouse=True)
def _reset_state():
    """Isolate every calibration global this module touches (the sidecar round-trip tests
    call _restore_calibration_state, which mutates the fused-gate signal / gates too), so
    nothing leaks into a later test file's do_recall quality gate.

    bug-802: the restore also writes the global threshold (config.VECTOR_MIN_SIMILARITY)
    and claims every axis it restored. Neither was put back, so a recall test that ran
    after this module in the same process scored against a 0.5 floor instead of 0.3,
    and `deep` could no longer admit the weak matches it exists to admit."""
    saved_global = config.FUSED_GATE_BETA
    saved_threshold = config.VECTOR_MIN_SIMILARITY
    _clear()
    yield
    _clear()
    config.FUSED_GATE_BETA = saved_global
    config.VECTOR_MIN_SIMILARITY = saved_threshold


def _clear():
    vector._agent_betas.clear()
    vector._agent_fused_gates.clear()
    vector._global_fused_gate = None
    vector._fused_gate_signal = None
    vector._agent_thresholds.clear()
    vector._reset_calibration_authority()


# ---- beta resolver -------------------------------------------------------------


def test_get_precision_beta_falls_back_to_global():
    config.FUSED_GATE_BETA = 1.0
    assert vector._get_precision_beta("nobody") == 1.0
    config.FUSED_GATE_BETA = 2.0
    assert vector._get_precision_beta("nobody") == 2.0  # un-set agents track the env


def test_get_precision_beta_per_agent_override_wins():
    config.FUSED_GATE_BETA = 1.0
    vector._agent_betas["alice"] = 0.5
    assert vector._get_precision_beta("alice") == 0.5
    assert vector._get_precision_beta("bob") == 1.0  # other agents unaffected


# ---- sidecar round-trip --------------------------------------------------------


def test_sidecar_round_trips_agent_betas():
    admin_handlers._save_calibration_state(
        embedding_dim=1024,
        embedding_model="bge-m3",
        global_threshold=0.5,
        agent_thresholds={"alice": 0.55},
        global_fused_gate=None,
        agent_fused_gates={"alice": 0.45},
        fused_gate_signal="confidence",
        agent_betas={"alice": 2.0, "bob": 0.5},
    )
    state = admin_handlers._load_calibration_state()
    assert state["agent_betas"] == {"alice": 2.0, "bob": 0.5}

    vector._agent_betas.clear()
    admin_handlers._restore_calibration_state(state)
    assert vector._agent_betas == {"alice": 2.0, "bob": 0.5}
    os.remove(admin_handlers._calibration_sidecar_path())


def test_restore_tolerates_pre_v2429_sidecar():
    """A sidecar without the agent_betas key leaves every agent on the global default."""
    vector._agent_betas["pre"] = 9.9  # should be untouched (update with {} is a no-op)
    admin_handlers._restore_calibration_state({"global_threshold": 0.5})
    assert vector._agent_betas == {"pre": 9.9}


# ---- set_recall_precision: resolution / clear / error --------------------------


@pytest.fixture
def _stub_calibrate(monkeypatch):
    """Replace do_calibrate_threshold with a recorder so no embeddings are needed."""
    calls = []

    async def _fake(agent_id="", **kw):
        calls.append(agent_id)
        return {"ok": True, "scope": "per_agent", "new_threshold": 0.42, "fused_gate": {"beta": vector._get_precision_beta(agent_id)}}

    monkeypatch.setattr(admin_handlers, "do_calibrate_threshold", _fake)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("level,beta", [("strict", 2.0), ("balanced", 1.0), ("lenient", 0.5)])
async def test_set_named_precision(_stub_calibrate, level, beta):
    res = await admin_handlers.do_set_recall_precision("alice", level)
    assert res["ok"] is True
    assert res["precision"] == level
    assert res["beta"] == beta
    assert vector._agent_betas["alice"] == beta
    assert _stub_calibrate == ["alice"]  # recalibrated exactly once


@pytest.mark.asyncio
async def test_raw_beta_overrides_named(_stub_calibrate):
    res = await admin_handlers.do_set_recall_precision("alice", precision="strict", beta=1.5)
    assert res["beta"] == 1.5
    # bug-234: the beta wins, so the LABEL follows the beta. Echoing the name the caller
    # sent described a persisted state that is not 'strict' (strict is beta 2.0).
    assert res["precision"] == "custom"
    assert vector._agent_betas["alice"] == 1.5


@pytest.mark.asyncio
async def test_raw_beta_that_hits_a_named_level_gets_that_name(_stub_calibrate):
    """bug-234: the label is derived, so a raw beta equal to a level reads as that level."""
    res = await admin_handlers.do_set_recall_precision("alice", beta=2.0)
    assert res["beta"] == 2.0 and res["precision"] == "strict"


@pytest.mark.asyncio
async def test_set_and_get_agree_on_a_raw_beta_override(_stub_calibrate):
    """bug-234: the write tool and its read-back companion must label one state once.

    The reported divergence: set(precision='strict', beta=3.0) answered 'strict' (so a
    UI rendered the strict pill as selected) while get() derived 'custom' from the stored
    beta — the pill changed on reload with nobody having changed the setting.
    """
    written = await admin_handlers.do_set_recall_precision("alice", precision="strict", beta=3.0)
    read_back = await admin_handlers.do_get_recall_precision("alice")
    assert written["beta"] == read_back["beta"] == 3.0
    assert written["precision"] == read_back["precision"] == "custom"


@pytest.mark.asyncio
async def test_clear_override(_stub_calibrate):
    vector._agent_betas["alice"] = 2.0
    res = await admin_handlers.do_set_recall_precision("alice")  # empty + beta<=0 = clear
    assert res["cleared"] is True
    assert res["precision"] == "default"
    assert "alice" not in vector._agent_betas
    assert _stub_calibrate == ["alice"]  # still recalibrated (back to global beta)


@pytest.mark.asyncio
async def test_unknown_precision_errors_without_calibrating(_stub_calibrate):
    res = await admin_handlers.do_set_recall_precision("alice", "agressive")
    assert res["ok"] is False
    assert "Unknown precision" in res["error"]
    assert "alice" not in vector._agent_betas
    assert _stub_calibrate == []  # no recalibration on a rejected input


@pytest.mark.asyncio
async def test_missing_agent_id_errors(_stub_calibrate):
    res = await admin_handlers.do_set_recall_precision("", "strict")
    assert res["ok"] is False
    assert "agent_id" in res["error"]
    assert _stub_calibrate == []


@pytest.mark.asyncio
async def test_failed_calibration_rolls_back_override(monkeypatch):
    """If calibration can't run (ok=False), the in-memory override must not be left set —
    otherwise it diverges from the sidecar, which do_calibrate_threshold never saved."""
    async def _fail(agent_id="", **kw):
        return {"ok": False, "error": "Need at least 10 embeddings, found 3"}
    monkeypatch.setattr(admin_handlers, "do_calibrate_threshold", _fail)

    res = await admin_handlers.do_set_recall_precision("tiny", "strict")
    assert res["ok"] is False
    assert "tiny" not in vector._agent_betas  # rolled back, no divergence


@pytest.mark.asyncio
async def test_failed_calibration_restores_prior_override(monkeypatch):
    """A failed re-set restores the previous override rather than dropping it."""
    vector._agent_betas["alice"] = 2.0
    async def _fail(agent_id="", **kw):
        return {"ok": False, "error": "boom"}
    monkeypatch.setattr(admin_handlers, "do_calibrate_threshold", _fail)

    res = await admin_handlers.do_set_recall_precision("alice", "lenient")
    assert res["ok"] is False
    assert vector._agent_betas["alice"] == 2.0  # prior value preserved


@pytest.mark.asyncio
async def test_no_persist_skips(_stub_calibrate, monkeypatch):
    monkeypatch.setattr(session, "is_paused_for", lambda key: True)
    res = await admin_handlers.do_set_recall_precision("alice", "strict")
    assert res.get("persisted") is False
    assert "alice" not in vector._agent_betas  # no state change while paused


# ---- get_recall_precision: read-back -------------------------------------------


def test_precision_label_inverts_named_betas():
    assert admin_handlers._precision_label(2.0) == "strict"
    assert admin_handlers._precision_label(1.0) == "balanced"
    assert admin_handlers._precision_label(0.5) == "lenient"
    assert admin_handlers._precision_label(1.5) == "custom"  # raw beta has no named level


@pytest.mark.asyncio
async def test_get_precision_reports_global_default_when_unset():
    config.FUSED_GATE_BETA = 1.0
    res = await admin_handlers.do_get_recall_precision("nobody")
    assert res["ok"] is True
    assert res["overridden"] is False
    assert res["beta"] == 1.0
    assert res["precision"] == "balanced"
    assert res["global_precision"] == "balanced"
    assert res["global_beta"] == 1.0


@pytest.mark.asyncio
async def test_get_precision_reports_per_agent_override():
    config.FUSED_GATE_BETA = 1.0
    vector._agent_betas["alice"] = 2.0
    res = await admin_handlers.do_get_recall_precision("alice")
    assert res["overridden"] is True
    assert res["precision"] == "strict"
    assert res["beta"] == 2.0
    assert res["global_precision"] == "balanced"  # global still the default


@pytest.mark.asyncio
async def test_get_precision_labels_raw_beta_as_custom():
    vector._agent_betas["alice"] = 1.5
    res = await admin_handlers.do_get_recall_precision("alice")
    assert res["overridden"] is True
    assert res["precision"] == "custom"
    assert res["beta"] == 1.5


@pytest.mark.asyncio
async def test_get_precision_missing_agent_id_errors():
    res = await admin_handlers.do_get_recall_precision("")
    assert res["ok"] is False
    assert "agent_id" in res["error"]


@pytest.mark.asyncio
async def test_get_precision_is_read_only_under_no_persist(monkeypatch):
    """Read-back is unaffected by no-persist pause and never mutates state (like recall)."""
    monkeypatch.setattr(session, "is_paused_for", lambda key: True)
    res = await admin_handlers.do_get_recall_precision("nobody")
    assert res["ok"] is True
    assert vector._agent_betas == {}  # pure read, no override created


# ---- the read side: a tuned agent's gate reaching a recall ----------------------
#
# bug-404: everything above exercises the write side and the sidecar round-trip in
# full, and `_clear()` empties the table before every one of them -- so the only
# production reader of a per-agent gate (memory_handlers, on the recall path) was
# never fed a per-agent value. A line-level trace over the whole suite recorded
# `return _agent_fused_gates[agent_id]` as never executed, and replacing the body
# with `return _global_fused_gate` -- which deletes per-agent precision from the
# read path -- left the suite green.


@pytest.mark.asyncio
async def test_a_tuned_agent_reaches_the_gate_with_its_own_value(monkeypatch, fake_embedding_client):
    """Two agents, one corpus each, one query, and the value each recall carries into
    the quality gate. The assertion is the difference between the two, so a reader
    that ignores the per-agent table cannot satisfy it by returning a constant.

    Observed at the seam the gate is handed to rather than at the rows that survive
    it: under this suite's pinned mode=none the candidates come back from the lexical
    cascade unscored, and an unscored row is not something a post-fusion gate filters.
    The defect is a per-agent value never reaching the read path, and this is where
    it would arrive.
    """
    from cpersona import memory_handlers

    tuned, untuned = "precision.tuned", "precision.untuned"
    db = await get_db()
    for agent in (tuned, untuned):
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    await db.commit()
    for agent in (tuned, untuned):
        await memory_handlers.do_store(
            agent, {"content": "the deployment plan was approved on Friday"}
        )

    monkeypatch.setattr(config, "FUSED_GATE_ENABLED", True)
    monkeypatch.setattr(vector, "_fused_gate_signal", "rrf")
    monkeypatch.setattr(vector, "_global_fused_gate", 0.11)
    monkeypatch.setattr(vector, "_agent_fused_gates", {tuned: 0.77})

    seen = []
    real_gate = memory_handlers._apply_quality_gate

    def spy(results, *args, **kwargs):
        seen.append(kwargs.get("gate"))
        return real_gate(results, *args, **kwargs)

    monkeypatch.setattr(memory_handlers, "_apply_quality_gate", spy)

    await memory_handlers.do_recall(tuned, "deployment plan", limit=5)
    await memory_handlers.do_recall(untuned, "deployment plan", limit=5)

    assert seen == [0.77, 0.11], (
        "the recall path did not carry the tuned agent's own gate: the per-agent table "
        f"holds 0.77 for it and the global is 0.11, and the gate saw {seen}"
    )


@pytest.mark.asyncio
async def test_deep_relaxes_the_per_agent_gate_the_way_it_relaxes_the_global_one(
    monkeypatch, fake_embedding_client
):
    """The one arithmetic on the value between the table and the gate."""
    from cpersona import memory_handlers

    agent = "precision.deep"
    monkeypatch.setattr(config, "FUSED_GATE_ENABLED", True)
    monkeypatch.setattr(vector, "_fused_gate_signal", "rrf")
    monkeypatch.setattr(vector, "_agent_fused_gates", {agent: 0.8})

    seen = []
    real_gate = memory_handlers._apply_quality_gate

    def spy(results, *args, **kwargs):
        seen.append(kwargs.get("gate"))
        return real_gate(results, *args, **kwargs)

    monkeypatch.setattr(memory_handlers, "_apply_quality_gate", spy)
    await memory_handlers.do_recall(agent, "anything at all", limit=5, deep=True)
    assert seen == [0.4], seen


# ---- bug-721: the annotation agrees with what a repeated call does ----------------


@pytest.mark.asyncio
async def test_setting_the_same_precision_twice_recalibrates_twice_so_it_is_not_idempotent(_stub_calibrate, monkeypatch):
    import mcp.types as types

    from cpersona import server

    # The default list leaves this tool out; the full one is where a host reads its definition.
    monkeypatch.setattr(config, "TOOL_SURFACE", "full")

    await admin_handlers.do_set_recall_precision("alice", "strict")
    await admin_handlers.do_set_recall_precision("alice", "strict")
    # The fact the annotation has to agree with: each call draws a new calibration.
    assert _stub_calibrate == ["alice", "alice"]

    handler = server.registry.server.request_handlers[types.ListToolsRequest]
    listed = (await handler(types.ListToolsRequest(method="tools/list"))).root
    tool = next(t for t in listed.tools if t.name == "set_recall_precision")
    assert tool.annotations is not None
    assert tool.annotations.idempotentHint is False, (
        "set_recall_precision recalibrates on every call, so a host that retries it on "
        "the strength of idempotentHint can persist a different gate"
    )
