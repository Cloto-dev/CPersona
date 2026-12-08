"""Regression tests: calibration and merge bounds.

  bug-982   merge_memories held the process-wide write lock while it walked the
            whole source agent, with no bound on the size of that agent, so one
            call could stall every other writer for as long as the source took.
  bug-983   calibrate_threshold kept its sample-sized similarity arrays (the
            O(n^2) matrix, its upper triangle and the embedding sample) alive
            through the long simulate-query phase, so calibrations running at
            the same time each held hundreds of MB at once.
  bug-1015  the stored recall gates were restored and carried whatever signal
            they were measured on, and the calibration fingerprint ignored the
            recall mode and the confidence ordering, so a calibration of one agent
            switched the shared gate signal and put other agents' gates to work on
            a score scale they were not measured on.
"""

import asyncio
import os
import pathlib
import time
import weakref

import pytest
import pytest_asyncio

from cpersona import admin_handlers as admin
from cpersona import associations, config, database, folders, memory_handlers, session, vector
from cpersona._vendored_mcp_common.embedding_client import EmbeddingClient
from cpersona.database import get_db
from cpersona.utils import SCORING_VERSION

SOURCE = "regress.u12.source"
TARGET = "regress.u12.target"
AGENT_A = "regress.u12.a"
AGENT_B = "regress.u12.b"
AGENT_C = "regress.u12.c"
AGENTS = (SOURCE, TARGET, AGENT_A, AGENT_B, AGENT_C)


async def _clear(db) -> None:
    # Whole tables, as the calibration suite clears them: the startup guard compares the
    # sidecar with the width of the whole store, which another test's rows would move.
    for table in ("memories", "episodes"):
        await db.execute(f"DELETE FROM {table}")
    marks = ",".join("?" * len(AGENTS))
    for table in ("profiles", "entities", "relations", "folders"):
        await db.execute(f"DELETE FROM {table} WHERE agent_id IN ({marks})", AGENTS)
    await db.commit()


def _remove_sidecar() -> None:
    try:
        os.remove(admin._calibration_sidecar_path())
    except OSError:
        pass


@pytest_asyncio.fixture
async def clean(monkeypatch):
    # A restore or a global calibration moves the store-wide threshold.
    monkeypatch.setattr(config, "VECTOR_MIN_SIMILARITY", config.VECTOR_MIN_SIMILARITY)
    session.reset_pauses_for_tests()
    vector.reset_calibration_for_tests()
    _remove_sidecar()
    db = await get_db()
    await _clear(db)
    yield db
    await _clear(db)
    vector.reset_calibration_for_tests()
    _remove_sidecar()


async def _memories(db, agent_id: str, count: int) -> None:
    for i in range(count):
        await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) VALUES (?, ?, '{}', 't')",
            (agent_id, f"memory {i} of {agent_id}"),
        )
    await db.commit()


async def _embedded(db, agent_id: str, count: int, dim: int = 8) -> None:
    for i in range(count):
        vec = [float((i + j) % 5) - 1.5 for j in range(dim)]
        norm = sum(x * x for x in vec) ** 0.5
        vec = [x / norm for x in vec]
        await db.execute(
            "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?, ?, ?, ?)",
            (agent_id, f"memory {i}", "2026-05-14T00:00:00Z", EmbeddingClient.pack_embedding(vec)),
        )
    await db.commit()


async def _count(db, agent_id: str) -> int:
    rows = await db.execute_fetchall("SELECT COUNT(*) FROM memories WHERE agent_id = ?", (agent_id,))
    return rows[0][0]


# --- bug-982 ---------------------------------------------------------------

_COPY_STEPS = ["_merge_memory_rows", "_merge_episode_rows", "_merge_profile_rows", "read_graph", "read_tree"]


def _copy_steps(monkeypatch) -> list[str]:
    """Record each copy step a merge runs, calling through to it.

    A refusal must come before all of them. A merge that copies the whole source and then
    rolls back leaves the target just as empty, but it has held the write lock for the
    whole copy, which is what the bound is there to prevent."""
    ran: list[str] = []
    for module, name in (
        (admin, "_merge_memory_rows"),
        (admin, "_merge_episode_rows"),
        (admin, "_merge_profile_rows"),
        (associations, "read_graph"),
        (folders, "read_tree"),
    ):

        async def spy(*args, _real=getattr(module, name), _name=name, **kwargs):
            ran.append(_name)
            return await _real(*args, **kwargs)

        monkeypatch.setattr(module, name, spy)
    return ran


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["copy", "move"])
async def test_bug_982_merge_refuses_a_source_over_the_row_bound(clean, monkeypatch, mode):
    db = clean
    monkeypatch.setattr(admin, "MERGE_MAX_SOURCE_ROWS", 5, raising=False)
    await _memories(db, SOURCE, 6)
    ran = _copy_steps(monkeypatch)

    res = await admin.do_merge_memories(SOURCE, TARGET, mode=mode)

    assert res["ok"] is False, f"a merge of a source over the row bound was not refused: {res}"
    assert ran == [], f"the refused merge ran copy steps under the write lock first: {ran}"
    assert "5" in res["error"], res
    assert await _count(db, TARGET) == 0, "the refused merge copied rows"
    assert await _count(db, SOURCE) == 6, "the refused merge removed source rows"


@pytest.mark.asyncio
async def test_bug_982_a_preview_reports_the_same_refusal(clean, monkeypatch):
    db = clean
    monkeypatch.setattr(admin, "MERGE_MAX_SOURCE_ROWS", 5, raising=False)
    await _memories(db, SOURCE, 6)
    ran = _copy_steps(monkeypatch)

    res = await admin.do_merge_memories(SOURCE, TARGET, dry_run=True)

    assert res["ok"] is False, f"the preview did not report the refusal a real merge gets: {res}"
    assert ran == [], f"the refused preview walked the source first: {ran}"


@pytest.mark.asyncio
async def test_bug_982_a_source_at_the_bound_still_merges(clean, monkeypatch):
    db = clean
    monkeypatch.setattr(admin, "MERGE_MAX_SOURCE_ROWS", 5, raising=False)
    await _memories(db, SOURCE, 5)
    ran = _copy_steps(monkeypatch)

    res = await admin.do_merge_memories(SOURCE, TARGET)

    assert res["ok"] is True and res["merged_memories"] == 5, res
    assert await _count(db, TARGET) == 5
    # The spies the refusal tests read are on the path a merge takes.
    assert ran == _COPY_STEPS, ran


@pytest.mark.asyncio
async def test_bug_982_declarations_count_toward_the_bound(clean, monkeypatch):
    db = clean
    monkeypatch.setattr(admin, "MERGE_MAX_SOURCE_ROWS", 5, raising=False)
    await _memories(db, SOURCE, 2)
    for i in range(4):
        await db.execute(
            "INSERT INTO entities (agent_id, name, normalized, declared_by, created_at)"
            " VALUES (?, ?, ?, 'test', 't')",
            (SOURCE, f"Entity {i}", f"entity {i}"),
        )
    await db.commit()

    res = await admin.do_merge_memories(SOURCE, TARGET)

    assert res["ok"] is False, f"a source whose declarations pass the bound was merged: {res}"
    assert await _count(db, TARGET) == 0


async def _entity(db, agent_id: str) -> int:
    cur = await db.execute(
        "INSERT INTO entities (agent_id, name, normalized, declared_by, created_at)"
        " VALUES (?, 'Entity', 'entity', 'agent', 't')",
        (agent_id,),
    )
    return cur.lastrowid


async def _folder(db, agent_id: str, i: int = 0) -> int:
    cur = await db.execute(
        "INSERT INTO folders (agent_id, name, normalized, declared_by, created_at)"
        " VALUES (?, ?, ?, 'agent', 't')",
        (agent_id, f"Folder {i}", f"folder {i}"),
    )
    return cur.lastrowid


async def _six_episodes(db) -> None:
    for i in range(6):
        await db.execute("INSERT INTO episodes (agent_id, summary) VALUES (?, ?)", (SOURCE, f"episode {i}"))


async def _six_profiles(db) -> None:
    for i in range(6):
        await db.execute(
            "INSERT INTO profiles (agent_id, user_id, content) VALUES (?, ?, ?)", (SOURCE, f"user{i}", f"profile {i}")
        )


async def _entity_and_five_aliases(db) -> None:
    entity_id = await _entity(db, SOURCE)
    for i in range(5):
        await db.execute(
            "INSERT INTO entity_aliases (entity_id, alias, normalized) VALUES (?, ?, ?)",
            (entity_id, f"Alias {i}", f"alias {i}"),
        )


async def _entity_and_five_mentions(db) -> None:
    entity_id = await _entity(db, SOURCE)
    for i in range(5):
        await db.execute(
            "INSERT INTO entity_mentions (entity_id, ref, declared_by, created_at) VALUES (?, ?, 'agent', 't')",
            (entity_id, f"mem:{987650 + i}"),
        )


async def _entity_and_five_relations(db) -> None:
    entity_id = await _entity(db, SOURCE)
    for i in range(5):
        await db.execute(
            "INSERT INTO relations (agent_id, subject_kind, subject_id, predicate, object_kind, object_id,"
            " declared_by, declared_at) VALUES (?, 'entity', ?, ?, 'entity', ?, 'agent', 't')",
            (SOURCE, entity_id, f"relates {i}", entity_id),
        )


async def _six_folders(db) -> None:
    for i in range(6):
        await _folder(db, SOURCE, i)


async def _folder_and_five_members(db) -> None:
    folder_id = await _folder(db, SOURCE)
    for i in range(5):
        await db.execute(
            "INSERT INTO folder_members (ref, folder_id, declared_by, declared_at) VALUES (?, ?, 'agent', 't')",
            (f"mem:{987650 + i}", folder_id),
        )


async def _target_rows(db) -> int:
    total = 0
    for table in ("memories", "episodes", "profiles", "entities", "relations", "folders"):
        rows = await db.execute_fetchall(f"SELECT COUNT(*) FROM {table} WHERE agent_id = ?", (TARGET,))
        total += rows[0][0]
    return total


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "seed",
    [
        _six_episodes,
        _six_profiles,
        _entity_and_five_aliases,
        _entity_and_five_mentions,
        _entity_and_five_relations,
        _six_folders,
        _folder_and_five_members,
    ],
    ids=["episodes", "profiles", "entity_aliases", "entity_mentions", "relations", "folders", "folder_members"],
)
async def test_bug_982_every_table_the_merge_reads_counts_toward_the_bound(clean, monkeypatch, seed):
    # Six source rows, of which at most one sits in another table: a count that leaves
    # this table out sees five or fewer and lets the merge run.
    db = clean
    monkeypatch.setattr(admin, "MERGE_MAX_SOURCE_ROWS", 5, raising=False)
    await seed(db)
    await db.commit()
    ran = _copy_steps(monkeypatch)

    res = await admin.do_merge_memories(SOURCE, TARGET)

    assert res["ok"] is False, f"a source whose rows in this table pass the bound was merged: {res}"
    assert ran == [], f"the refused merge ran copy steps under the write lock first: {ran}"
    assert await _target_rows(db) == 0, "the refused merge copied rows"


_FOREIGN_ROWS = 4000


async def _merge_steps(conn, mode: str, dry_run: bool) -> tuple[int, dict]:
    """A merge of SOURCE into TARGET, and the hundreds of SQLite virtual machine
    instructions it ran on ``conn``."""
    steps = 0

    def tick():
        nonlocal steps
        steps += 1
        return 0

    await conn.set_progress_handler(tick, 100)
    try:
        res = await admin.do_merge_memories(SOURCE, TARGET, mode=mode, dry_run=dry_run)
    finally:
        await conn.set_progress_handler(None, 100)
    return steps, res


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode, dry_run", [("copy", False), ("move", False), ("copy", True)], ids=["copy", "move", "preview"]
)
async def test_bug_982_a_merge_reads_the_source_and_not_the_whole_store(clean, mode, dry_run):
    # The copy runs under the write lock, so its reads decide how long every other
    # writer waits. Rows of an agent the merge does not read must cost it nothing.
    db = clean
    conn = await database._get_read_db() if dry_run else db

    async def merge() -> int:
        for table in ("memories", "episodes"):
            await db.execute(f"DELETE FROM {table} WHERE agent_id IN (?, ?)", (SOURCE, TARGET))
        await db.commit()
        await _memories(db, SOURCE, 2)
        await db.executemany("INSERT INTO episodes (agent_id, summary) VALUES (?, ?)", [(SOURCE, "e0"), (SOURCE, "e1")])
        await db.commit()
        steps, res = await _merge_steps(conn, mode, dry_run)
        assert res["ok"] is True and (res["merged_memories"], res["merged_episodes"]) == (2, 2), res
        return steps

    alone = await merge()
    await db.executemany(
        "INSERT INTO memories (agent_id, content, source, timestamp) VALUES (?, ?, '{}', 't')",
        [(AGENT_C, f"memory {i} of another agent") for i in range(_FOREIGN_ROWS)],
    )
    await db.executemany(
        "INSERT INTO episodes (agent_id, summary) VALUES (?, ?)",
        [(AGENT_C, f"episode {i} of another agent") for i in range(_FOREIGN_ROWS)],
    )
    await db.commit()
    beside = await merge()

    # Reading a row takes several instructions; less than one per row of the other
    # agent means the merge did not read them.
    assert (beside - alone) * 100 < _FOREIGN_ROWS, (
        f"a two-row merge ran {(beside - alone) * 100} more SQLite instructions beside "
        f"{2 * _FOREIGN_ROWS} rows of another agent ({alone * 100} alone): it walks the whole store"
    )


@pytest.mark.asyncio
async def test_bug_982_reading_by_id_keeps_the_source_order_across_pages(clean, monkeypatch):
    # Every agent index lists these rows newest id first: created_at rises with the id
    # (the indexes on it are descending) while timestamp, msg_id and content fall. The
    # copy must still write the target in the source's id order, as paging from the
    # last id read did.
    db = clean
    monkeypatch.setattr(admin, "_MERGE_READ_CHUNK", 2)
    for i in range(6):
        await db.execute(
            "INSERT INTO memories (agent_id, msg_id, content, source, timestamp, created_at)"
            " VALUES (?, ?, ?, '{}', ?, ?)",
            (SOURCE, f"m{9 - i}", f"memory {9 - i}", f"2026-01-0{9 - i}T00:00:00Z", f"2026-02-0{i + 1} 00:00:00"),
        )
        await db.execute(
            "INSERT INTO episodes (agent_id, summary, created_at) VALUES (?, ?, ?)",
            (SOURCE, f"episode {9 - i}", f"2026-02-0{i + 1} 00:00:00"),
        )
    await db.commit()

    res = await admin.do_merge_memories(SOURCE, TARGET)

    assert res["ok"] is True and (res["merged_memories"], res["merged_episodes"]) == (6, 6), res
    for table, column in (("memories", "content"), ("episodes", "summary")):
        source = await db.execute_fetchall(f"SELECT {column} FROM {table} WHERE agent_id = ? ORDER BY id", (SOURCE,))
        target = await db.execute_fetchall(f"SELECT {column} FROM {table} WHERE agent_id = ? ORDER BY id", (TARGET,))
        assert target == source, f"the merge wrote the {table} in another order than the source's: {target}"


def test_bug_982_the_tool_description_states_the_bound():
    from cpersona import server

    description = next(t for t in server.registry._tools if t.name == "merge_memories").description
    assert f"{admin.MERGE_MAX_SOURCE_ROWS:,}" in description, (
        f"the merge_memories description does not state the row bound: {description}"
    )
    assert "export_memories" in description and "import_memories" in description, description


@pytest.mark.parametrize("page", ["tools.md", "tools.ja.md"])
def test_bug_982_the_tools_page_states_the_bound_the_code_applies(page):
    # The pages spell the number out, so nothing else ties them to the constant.
    text = (pathlib.Path(__file__).resolve().parent.parent / "docs" / page).read_text(encoding="utf-8")
    row = next(line for line in text.splitlines() if line.startswith("| `merge_memories` |"))
    assert f"{admin.MERGE_MAX_SOURCE_ROWS:,}" in row, f"docs/{page} states another merge bound than the code: {row}"


# --- bug-983 ---------------------------------------------------------------


class _Watch:
    """Weak references to the sample-sized arrays a calibration builds: the O(n^2)
    similarity matrix and its upper triangle, and the embedding sample."""

    def __init__(self, monkeypatch):
        self.matrices: list[weakref.ref] = []
        self.samples: list[weakref.ref] = []
        self.matrices_at_build: list[int] = []
        self.alive_at_gate: list[tuple[int, int]] = []
        real_null = admin._null_distribution
        real_sample = admin._sample_embeddings

        def null_distribution(vecs):
            self.matrices_at_build.append(_alive(self.matrices))
            sim_matrix, pairwise_sims = real_null(vecs)
            self.matrices += [weakref.ref(sim_matrix), weakref.ref(pairwise_sims)]
            # A real matrix takes hundreds of milliseconds to build and reduce; a test
            # sample takes microseconds. Holding the arrays a while keeps that window
            # open, so builds that may run side by side (in worker threads, say) are
            # seen overlapping rather than missing each other by luck. On the event
            # loop this blocks every other calibration, as the real build does.
            time.sleep(0.05)
            return sim_matrix, pairwise_sims

        async def sample_embeddings(db, agent_id, sample_n):
            vecs, error = await real_sample(db, agent_id, sample_n)
            if vecs is not None:
                self.samples.append(weakref.ref(vecs))
            return vecs, error

        async def gate_phase(*args, **kwargs):
            self.alive_at_gate.append((_alive(self.matrices), _alive(self.samples)))
            await asyncio.sleep(0)
            return None

        monkeypatch.setattr(admin, "_null_distribution", null_distribution)
        monkeypatch.setattr(admin, "_sample_embeddings", sample_embeddings)
        monkeypatch.setattr(admin, "_calibrate_fused_gate_median", gate_phase)
        monkeypatch.setattr(config, "FUSED_GATE_ENABLED", True)


def _alive(refs) -> int:
    return sum(1 for ref in refs if ref() is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["percentile", "separation"])
async def test_bug_983_sample_arrays_are_released_before_the_gate_phase(clean, monkeypatch, method):
    watch = _Watch(monkeypatch)
    await _embedded(clean, AGENT_A, 15)

    res = await admin.do_calibrate_threshold(AGENT_A, method=method)

    assert res["ok"] is True, res
    matrices, samples = watch.alive_at_gate[0]
    assert (matrices, samples) == (0, 0), (
        f"{matrices} similarity arrays and {samples} embedding samples were still held "
        "when the simulate-query phase began"
    )


@pytest.mark.asyncio
async def test_bug_983_concurrent_calibrations_hold_one_similarity_matrix_at_a_time(clean, monkeypatch):
    watch = _Watch(monkeypatch)
    for agent_id in (AGENT_A, AGENT_B, AGENT_C):
        await _embedded(clean, agent_id, 15)

    results = await asyncio.gather(
        *(admin.do_calibrate_threshold(a, method="separation") for a in (AGENT_A, AGENT_B, AGENT_C))
    )

    assert all(r["ok"] for r in results), results
    assert len(watch.matrices_at_build) == 3
    assert watch.matrices_at_build == [0, 0, 0], (
        "a calibration built its similarity matrix while another calibration still "
        f"held its own: arrays alive at each build {watch.matrices_at_build}"
    )


# --- bug-1015 --------------------------------------------------------------


def _gate_mode(monkeypatch, mode: str = "rrf", confidence_orders: bool = False) -> None:
    monkeypatch.setattr(config, "RECALL_MODE", mode)
    monkeypatch.setattr(memory_handlers, "RECALL_MODE", mode)
    monkeypatch.setattr(memory_handlers, "CONFIDENCE_ENABLED", confidence_orders)
    monkeypatch.setattr(memory_handlers, "CONFIDENCE_ORDERING", "legacy" if confidence_orders else "fusion")
    monkeypatch.setattr(config, "FUSED_GATE_ENABLED", True)


def test_bug_1015_fingerprint_follows_the_recall_mode_and_confidence_ordering(monkeypatch):
    _gate_mode(monkeypatch, "rrf")
    default = memory_handlers.calibration_fingerprint()
    # A sidecar written at the defaults stays valid.
    assert default == SCORING_VERSION

    _gate_mode(monkeypatch, "rsf")
    rsf = memory_handlers.calibration_fingerprint()
    assert rsf != default, "a change of recall mode left the calibration fingerprint unchanged"

    _gate_mode(monkeypatch, "cascade")
    assert memory_handlers.calibration_fingerprint() not in (default, rsf)

    _gate_mode(monkeypatch, "rrf", confidence_orders=True)
    legacy = memory_handlers.calibration_fingerprint()
    assert legacy != default, "confidence ordering the gate left the calibration fingerprint unchanged"
    assert legacy != rsf

    # Confidence returned beside each row gates nothing, so it is not a change.
    _gate_mode(monkeypatch, "rrf")
    monkeypatch.setattr(memory_handlers, "CONFIDENCE_ENABLED", True)
    assert memory_handlers.calibration_fingerprint() == default


def _sidecar_with_gate_of(signal: str | None) -> None:
    """A sidecar holding agent B's gate and the global fallback gate, both measured on
    ``signal``, stamped with the live fingerprint (as one written before the
    fingerprint carried the recall mode is)."""
    admin._save_calibration_state(
        embedding_dim=8,
        embedding_model="test",
        global_threshold=0.31,
        agent_thresholds={AGENT_B: 0.52},
        global_fused_gate=0.45,
        agent_fused_gates={AGENT_B: 0.4},
        fused_gate_signal=signal,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_signal, confidence_orders, restored",
    [
        ("rsf", False, False),
        (None, False, False),
        ("rrf", False, True),
        # Where confidence orders recall, the live signal is confidence, not the mode:
        # its gates are kept, and a gate of the mode's fused score is another scale.
        ("confidence", True, True),
        ("rrf", True, False),
    ],
)
async def test_bug_1015_restore_ignores_gates_of_another_signal(
    clean, monkeypatch, stored_signal, confidence_orders, restored
):
    _gate_mode(monkeypatch, "rrf", confidence_orders=confidence_orders)
    live = "confidence" if confidence_orders else "rrf"
    _sidecar_with_gate_of(stored_signal)

    await admin.ensure_calibrated_on_startup(auto_calibrate=False, on_model_change=False)

    assert vector._agent_thresholds.get(AGENT_B) == 0.52, "the cosine threshold was not restored"
    if restored:
        assert vector._get_fused_gate(AGENT_B) == 0.4 and vector._fused_gate_signal == live, (
            f"a gate measured on the live {live} signal was not restored"
        )
        assert vector._global_fused_gate == 0.45, "the global gate of the live signal was not restored"
    else:
        assert vector._get_fused_gate(AGENT_B) is None, (
            f"a gate measured on the {stored_signal} signal was restored under the {live} signal"
        )
        # Every agent without a gate of its own falls back to this one.
        assert vector._global_fused_gate is None, (
            f"the global gate measured on the {stored_signal} signal was restored under the {live} signal"
        )
        assert vector._fused_gate_signal is None


def _measured_gate(monkeypatch, signal: str) -> None:
    async def gate_phase(*args, **kwargs):
        return {"threshold": 0.02, "signal": signal, "beta": 1.0}

    monkeypatch.setattr(admin, "_calibrate_fused_gate_median", gate_phase)


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_first", [False, True])
async def test_bug_1015_a_calibration_does_not_relabel_gates_of_another_signal(clean, monkeypatch, restore_first):
    _gate_mode(monkeypatch, "rrf")
    _sidecar_with_gate_of("rsf")
    if restore_first:
        await admin.ensure_calibrated_on_startup(auto_calibrate=False, on_model_change=False)
    await _embedded(clean, AGENT_A, 15)
    _measured_gate(monkeypatch, "rrf")

    res = await admin.do_calibrate_threshold(AGENT_A)

    assert res["ok"] is True and res["sidecar_persisted"] is True, res
    assert vector._fused_gate_signal == "rrf"
    assert vector._get_fused_gate(AGENT_A) == 0.02
    assert vector._get_fused_gate(AGENT_B) is None, (
        "agent B's rsf-scale gate is applied under the rrf signal after agent A was calibrated"
    )
    assert vector._global_fused_gate is None, "the rsf-scale global gate is applied under the rrf signal"
    stored = admin._load_calibration_state()
    assert stored["fused_gate_signal"] == "rrf"
    assert AGENT_B not in stored["agent_fused_gates"], (
        f"agent B's rsf-scale gate was written under the rrf signal: {stored['agent_fused_gates']}"
    )
    assert stored["global_fused_gate"] is None, (
        f"the rsf-scale global gate was written under the rrf signal: {stored['global_fused_gate']}"
    )
    # Agent B's cosine threshold does not depend on the gate signal and is kept.
    assert stored["agent_thresholds"].get(AGENT_B) == 0.52
