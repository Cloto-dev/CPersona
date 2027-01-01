"""Tests for advisory-only CPERSONA_DEGRADED_ADVISORY_THRESHOLD and per-call async isolation."""

from __future__ import annotations

import asyncio
from pathlib import Path

from cpersona import config, database, embedding_service, health, memory_handlers, reconstruct, vector
from cpersona._vendored_mcp_common.embedding_client import EmbedOutcome


def test_default_threshold_2_debounces_first_failure_and_fires_on_second(monkeypatch):
    health._reset()
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", 2)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)

    health.observe_failure("blip 1", attempted=True)
    assert health.is_faulted() is False
    assert health.maybe_advisory("s1", declared=True) is None

    health.observe_failure("blip 2", attempted=True)
    assert health.is_faulted() is True
    adv = health.maybe_advisory("s1", declared=True)
    assert adv is not None and adv["degraded"] is True and adv["severity"] == "fault"


def test_threshold_1_is_advisory_only_and_keeps_bulk_fault_latch_at_2(monkeypatch):
    health._reset()
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", 1)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)

    # First failure surfaces fault advisory, but is_faulted() stays False (bulk backfill does not stop on 1 blip)
    health.observe_failure("first blip", attempted=True)
    assert health.is_faulted() is False
    adv1 = health.maybe_advisory("s1", declared=True)
    assert adv1 is not None and adv1["degraded"] is True and adv1["severity"] == "fault"
    assert "**Notify the user:**" in adv1["runbook"]

    # Second consecutive failure latches is_faulted() = True, without re-sending the full runbook to s1
    health.observe_failure("second blip", attempted=True)
    assert health.is_faulted() is True
    adv2 = health.maybe_advisory("s1", declared=True)
    assert adv2 is not None and adv2["degraded"] is True and adv2["severity"] == "fault"
    assert adv2["runbook"].startswith("Reminder:")

    # Recovery resets both fault latch and advisory episode
    health.observe_ok()
    assert health.is_faulted() is False
    assert health.maybe_advisory("s1", declared=True) is None


def test_threshold_above_2_latches_is_faulted_at_2_while_delaying_advisory(monkeypatch):
    health._reset()
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", 3)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)

    health.observe_failure("blip 1", attempted=True)
    assert health.is_faulted() is False
    assert health.maybe_advisory("s1", declared=True) is None

    # Failure 2 latches is_faulted() for bulk stop, while advisory waits for threshold=3
    health.observe_failure("blip 2", attempted=True)
    assert health.is_faulted() is True
    assert health.maybe_advisory("s1", declared=True) is None

    # Failure 3 emits the full advisory, failure 4 emits the short reminder
    health.observe_failure("blip 3", attempted=True)
    assert health.is_faulted() is True
    adv3 = health.maybe_advisory("s1", declared=True)
    assert adv3 is not None and adv3["degraded"] is True and adv3["severity"] == "fault"
    assert "**Notify the user:**" in adv3["runbook"]

    health.observe_failure("blip 4", attempted=True)
    adv4 = health.maybe_advisory("s1", declared=True)
    assert adv4 is not None and adv4["runbook"].startswith("Reminder:")


def test_threshold_1_isolates_concurrent_async_tasks_and_respects_held(monkeypatch):
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", 1)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)

    async def run():
        health._reset()
        ev_a_failed = asyncio.Event()
        ev_b_done = asyncio.Event()

        async def task_a():
            tok = health.begin_call_scope()
            try:
                health.observe_failure("timeout on task A", attempted=True)
                ev_a_failed.set()
                await ev_b_done.wait()
                return health.maybe_advisory("sessA", declared=True)
            finally:
                health.end_call_scope(tok)

        async def task_b():
            tok = health.begin_call_scope()
            try:
                await ev_a_failed.wait()
                health.observe_ok()
                adv = health.maybe_advisory("sessB", declared=True)
                ev_b_done.set()
                return adv
            finally:
                health.end_call_scope(tok)

        adv_a, adv_b = await asyncio.gather(task_a(), task_b())
        assert adv_a is not None and adv_a["degraded"] is True
        assert "timeout on task A" in (adv_a["evidence"] or "")
        assert adv_b is None

        # Empty evidence in task C must NOT fall back to task D's process-global _evidence
        health._reset()
        ev_c_failed = asyncio.Event()
        ev_d_done = asyncio.Event()

        async def task_c():
            tok = health.begin_call_scope()
            try:
                health.observe_failure(None, attempted=True)
                ev_c_failed.set()
                await ev_d_done.wait()
                return health.maybe_advisory("sessC", declared=True)
            finally:
                health.end_call_scope(tok)

        async def task_d():
            tok = health.begin_call_scope()
            try:
                await ev_c_failed.wait()
                health.observe_failure("task D secret failure", attempted=True)
                ev_d_done.set()
                return health.maybe_advisory("sessD", declared=True)
            finally:
                health.end_call_scope(tok)

        adv_c, adv_d = await asyncio.gather(task_c(), task_d())
        assert adv_c is not None and adv_c["evidence"] is None
        assert "task D secret failure" not in adv_c["runbook"]
        assert "no detail captured" in adv_c["runbook"]
        assert adv_d is not None and adv_d["evidence"] == "task D secret failure"

        # When local embedding service is user-held, threshold=1 must still emit HINT (not fault)
        health._reset()
        monkeypatch.setattr(embedding_service, "held", lambda: True)
        tok = health.begin_call_scope()
        try:
            health.observe_failure("service stopped by user", attempted=False)
            adv_held = health.maybe_advisory("sessHeld", declared=True)
            assert adv_held is not None and adv_held["severity"] == "hint"
            assert adv_held["reason"] == health.HELD_REASON
        finally:
            health.end_call_scope(tok)

    asyncio.run(run())


def test_threshold_1_surfaces_on_first_reconstruct_failure(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "pr2_recon.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", 1)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)

    class _FailingClient:
        mode = "http"

        async def embed_with_outcome(self, texts, *, input_type=None):
            return None, EmbedOutcome(attempted=True, ok=False, error="mode=http / POST failed: ConnectError")

        async def embed(self, texts, *, input_type=None):
            return None

    async def run():
        health._reset()
        await database.close_db()
        await database.init_db()
        try:
            monkeypatch.setattr(vector, "_embedding_client", None)
            await memory_handlers.do_store("a1", {"content": "canary record 551122"})
            monkeypatch.setattr(vector, "_embedding_client", _FailingClient())
            res = await reconstruct.do_reconstruct("a1", "canary record 551122", count=3)
            assert isinstance(res.get("advisory"), dict)
            assert res["advisory"]["degraded"] is True
            assert res["advisory"]["severity"] == "fault"
            assert health.is_faulted() is False
        finally:
            await database.close_db()

    asyncio.run(run())


def test_threshold_1_cached_call_not_polluted_by_concurrent_single_failure(monkeypatch):
    """A scoped call that hits cache (neither ok nor failed) must not inherit a single transient failure."""
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", 1)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)

    async def run():
        health._reset()
        ev_a_failed = asyncio.Event()
        ev_b_done = asyncio.Event()

        async def task_a():
            tok = health.begin_call_scope()
            try:
                health.observe_failure("task A transient error", attempted=True)
                ev_a_failed.set()
                await ev_b_done.wait()
                return health.maybe_advisory("sessA", declared=True)
            finally:
                health.end_call_scope(tok)

        async def task_b_cached():
            tok = health.begin_call_scope()
            try:
                await ev_a_failed.wait()
                # Cache hit: neither observe_ok() nor observe_failure() was called
                adv = health.maybe_advisory("sessB", declared=True)
                ev_b_done.set()
                return adv
            finally:
                health.end_call_scope(tok)

        adv_a, adv_b = await asyncio.gather(task_a(), task_b_cached())
        assert adv_a is not None and adv_a["evidence"] == "task A transient error"
        assert adv_b is None

        # Once globally faulted (2 consecutive failures), a cached call still sees the process fault
        health.observe_failure("second failure latches fault", attempted=True)
        assert health.is_faulted() is True
        tok = health.begin_call_scope()
        try:
            adv_faulted_cached = health.maybe_advisory("sessC", declared=True)
            assert adv_faulted_cached is not None and adv_faulted_cached["severity"] == "fault"
        finally:
            health.end_call_scope(tok)

    asyncio.run(run())


def test_threshold_1_stale_delayed_failure_does_not_consume_new_episode_full_runbook(monkeypatch):
    """A delayed failure from an earlier recovered episode must not consume a new episode's full runbook."""
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", 1)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)

    async def run():
        health._reset()
        ev_a_failed = asyncio.Event()
        ev_c_failed = asyncio.Event()
        ev_a_emitted = asyncio.Event()

        async def task_a_episode1():
            tok = health.begin_call_scope()
            try:
                health.observe_failure("episode 1 blip", attempted=True)
                ev_a_failed.set()
                await ev_c_failed.wait()
                adv = health.maybe_advisory("same_session", declared=True)
                ev_a_emitted.set()
                return adv
            finally:
                health.end_call_scope(tok)

        async def task_b_recovery_and_c_episode2():
            await ev_a_failed.wait()
            health.observe_ok()
            tok = health.begin_call_scope()
            try:
                health.observe_failure("episode 2 outage", attempted=True)
                ev_c_failed.set()
                await ev_a_emitted.wait()
                return health.maybe_advisory("same_session", declared=True)
            finally:
                health.end_call_scope(tok)

        adv_a, adv_c = await asyncio.gather(task_a_episode1(), task_b_recovery_and_c_episode2())
        assert adv_a is not None and adv_a["evidence"] == "episode 1 blip"
        assert adv_c is not None and adv_c["evidence"] == "episode 2 outage"
        # Episode 2 MUST still get the full runbook, not a Reminder consumed by delayed task A
        assert "**Notify the user:**" in adv_c["runbook"]

    asyncio.run(run())


def test_direct_fault_state_with_zero_failures_respects_threshold(monkeypatch):
    """When _state is FAULT directly (e.g. test_the_full_advisory_reaches_each_connection_once),
    threshold <= FAULT_PROMOTE_THRESHOLD emits without requiring _consecutive_failures >= threshold,
    while threshold > FAULT_PROMOTE_THRESHOLD still checks _consecutive_failures."""
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)

    for thresh in (1, health.FAULT_PROMOTE_THRESHOLD):
        health._reset()
        monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", thresh)
        monkeypatch.setattr(health, "_state", health.FAULT)
        monkeypatch.setattr(health, "_severity", "fault")
        first = health.maybe_advisory("connection:aaaa1111", False)
        again = health.maybe_advisory("connection:aaaa1111", False)
        other = health.maybe_advisory("connection:bbbb2222", False)
        assert first is not None and again is not None and other is not None
        assert first["runbook"] != again["runbook"]
        assert other["runbook"] == first["runbook"]

    # threshold > FAULT_PROMOTE_THRESHOLD still gates on _consecutive_failures
    health._reset()
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", health.FAULT_PROMOTE_THRESHOLD + 1)
    monkeypatch.setattr(health, "_state", health.FAULT)
    monkeypatch.setattr(health, "_severity", "fault")
    assert health.maybe_advisory("connection:aaaa1111", False) is None
    monkeypatch.setattr(health, "_consecutive_failures", health.FAULT_PROMOTE_THRESHOLD + 1)
    assert health.maybe_advisory("connection:aaaa1111", False) is not None


def test_threshold_1_delayed_same_episode_failure_after_recovery_does_not_repeat_full_runbook(monkeypatch):
    """If task B already delivered the full runbook for episode 1 and observe_ok() recovered
    before delayed task A from the same episode emits, A must get the Reminder (not a second full runbook)."""
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", 1)
    monkeypatch.setattr(config, "shared_transport", lambda: False)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)

    for session_key, declared in (
        ("sess_same", True),
        ("connection:aaaa1111", False),
        ("", False),
    ):
        async def run(sk=session_key, dec=declared):
            health._reset()
            ev_a_failed = asyncio.Event()
            ev_recovered = asyncio.Event()

            async def task_a():
                tok = health.begin_call_scope()
                try:
                    health.observe_failure("ep1 failure A", attempted=True)
                    ev_a_failed.set()
                    await ev_recovered.wait()
                    return health.maybe_advisory(sk, declared=dec)
                finally:
                    health.end_call_scope(tok)

            async def task_b_and_recover():
                await ev_a_failed.wait()
                tok = health.begin_call_scope()
                try:
                    health.observe_failure("ep1 failure B", attempted=True)
                    adv_b = health.maybe_advisory(sk, declared=dec)
                finally:
                    health.end_call_scope(tok)
                health.observe_ok()
                ev_recovered.set()
                return adv_b

            adv_a, adv_b = await asyncio.gather(task_a(), task_b_and_recover())
            assert adv_b is not None and "**Notify the user:**" in adv_b["runbook"]
            assert adv_a is not None and "Reminder:" in adv_a["runbook"]
            assert "**Notify the user:**" not in adv_a["runbook"]

            # A brand-new episode 2 must still receive a fresh full runbook
            tok2 = health.begin_call_scope()
            try:
                health.observe_failure("ep2 fresh failure", attempted=True)
                adv_ep2 = health.maybe_advisory(sk, declared=dec)
            finally:
                health.end_call_scope(tok2)
            assert adv_ep2 is not None and "**Notify the user:**" in adv_ep2["runbook"]

        asyncio.run(run())


def _plain(monkeypatch, threshold: int, shared: bool = False) -> None:
    health._reset()
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_ENABLED", True)
    monkeypatch.setattr(config, "DEGRADED_ADVISORY_THRESHOLD", threshold)
    monkeypatch.setattr(config, "shared_transport", lambda: shared)
    monkeypatch.setattr(embedding_service, "held", lambda: False)
    monkeypatch.setattr(embedding_service, "starting", lambda: False)


def test_a_recall_whose_request_went_through_in_the_end_is_told_nothing(monkeypatch):
    _plain(monkeypatch, 1)
    scope = health.begin_call_scope()
    try:
        health.observe_failure("the first of its requests", attempted=True)
        health.observe_ok()
        assert health.maybe_advisory("s1", declared=True) is None
    finally:
        health.end_call_scope(scope)


def test_a_failure_of_the_configuration_is_told_as_one(monkeypatch):
    """A recall's own failure keeps its kind, whatever kind another recall saw since."""
    _plain(monkeypatch, 1)
    scope = health.begin_call_scope()
    try:
        health.observe_failure("mode=htpp is not one", attempted=False)
        own = health._recall_saw.get()
        outer = health._recall_saw.set({})
        health.observe_failure("connection refused", attempted=True)
        health._recall_saw.reset(outer)
        assert health._recall_saw.get() is own
        told = health.maybe_advisory("s1", declared=True)
    finally:
        health.end_call_scope(scope)
    assert told["reason"] == health.FAULT_REASONS["misconfigured"]
    assert told["evidence"] == "mode=htpp is not one"
    assert told["runbook"] == health.CONFIG_RUNBOOK_FULL.format(evidence="mode=htpp is not one")


def test_callers_without_a_key_on_a_shared_transport_are_each_told_in_full(monkeypatch):
    """As for a fault of two failures: nobody knows whether this is who was told before."""
    for shared, second_is_full in ((True, True), (False, False)):
        _plain(monkeypatch, 1, shared)
        health.observe_failure("connection refused", attempted=True)
        first, second = health.maybe_advisory(), health.maybe_advisory()
        assert "**Notify the user:**" in first["runbook"]
        assert ("**Notify the user:**" in second["runbook"]) is second_is_full


def test_an_outage_after_a_hint_is_told_in_full(monkeypatch):
    """Who was told that nothing searches by meaning was not told of an outage."""
    _plain(monkeypatch, 2)
    monkeypatch.setattr(health, "_state", health.HINT)
    monkeypatch.setattr(health, "_severity", "hint")
    monkeypatch.setattr(embedding_service, "none_chosen", lambda: False)
    assert health.maybe_advisory("s1", declared=True) is not None
    health.observe_new_backend()
    health.observe_failure("connection refused")
    health.observe_failure("connection refused")
    assert "**Notify the user:**" in health.maybe_advisory("s1", declared=True)["runbook"]


def test_a_higher_threshold_holds_back_outages_only(monkeypatch):
    """That nothing searches by meaning is no failure to be counted."""
    _plain(monkeypatch, 3)
    monkeypatch.setattr(health, "_state", health.HINT)
    monkeypatch.setattr(health, "_severity", "hint")
    monkeypatch.setattr(embedding_service, "none_chosen", lambda: False)
    assert health.maybe_advisory("s1", declared=True)["severity"] == "hint"


def test_two_recalls_at_once_do_not_see_each_others_failure(tmp_path: Path, monkeypatch):
    """Through do_recall itself: the recall that failed is told, and the one beside it is not."""
    db_path = tmp_path / "two.db"
    monkeypatch.setattr(config, "DB_PATH", str(db_path))
    monkeypatch.setattr(database, "DB_PATH", str(db_path))
    _plain(monkeypatch, 1)

    async def run():
        both = asyncio.Event()

        async def search(agent_id, query, limit, **kwargs):
            if query == "fails":
                health.observe_failure("connection refused", attempted=True)
                both.set()
            await both.wait()
            return {"messages": [], "advisory": health.maybe_advisory(query, declared=True)}

        monkeypatch.setattr(memory_handlers, "_do_recall", search)
        return await asyncio.gather(*(memory_handlers.do_recall("a1", query, 3) for query in ("beside", "fails")))

    beside, failed = asyncio.run(run())
    assert failed["advisory"]["severity"] == "fault"
    assert beside["advisory"] is None


def test_the_setting_is_at_least_one_and_two_by_default(monkeypatch):
    import importlib

    try:
        for value, read in ((None, 2), ("1", 1), ("5", 5), ("0", 1), ("-3", 1), ("often", 2)):
            with monkeypatch.context() as env:
                env.delenv("CPERSONA_DEGRADED_ADVISORY_THRESHOLD", raising=False)
                if value is not None:
                    env.setenv("CPERSONA_DEGRADED_ADVISORY_THRESHOLD", value)
                assert importlib.reload(config).DEGRADED_ADVISORY_THRESHOLD == read, value
    finally:
        importlib.reload(config)
