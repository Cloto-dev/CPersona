"""Regression tests for the 2.5.12b2 fix pass — the admin/calibration handlers.

Each of these was reproduced live on the b1 tree first and then re-measured with
cpersona/admin_handlers.py stashed alone, so what makes them regression tests is
measured rather than asserted.

The second pass (2026-09-07) added the eight remaining admin_handlers findings --
bug-343, bug-345, bug-346, bug-347, bug-349, bug-350, bug-365 and bug-367 -- to this
module rather than to one of its own, so the suite's module count (and with it the
published quality-assurance figures) does not move for a fix pass.

Three of those arrived with probes that assumed a shape the fix could not take, and were
rewritten as invariants before being adopted; each says so at its own section.

Two carry a note about where the fix landed:

  bug-323  the four posts stay non-fatal -- the local change is already committed
           and a failed index is not a failed delete. What is pinned is that the
           shortfall is *said*, at a level that is on.
  bug-395  and bug-396 arrived without probes, so the two tests below were written
           against the measurement in their registry entries rather than adapted
           from one.
"""

import os
import tempfile

os.environ.setdefault("CPERSONA_DB_PATH", os.path.join(tempfile.mkdtemp(), "test_2512b2_handlers.db"))
os.environ.setdefault("CPERSONA_EMBEDDING_MODE", "none")

import asyncio  # noqa: E402
import base64  # noqa: E402
import datetime  # noqa: E402
import glob  # noqa: E402
import inspect  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import math  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402
import struct  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
import tracemalloc  # noqa: E402

import aiosqlite  # noqa: E402
import httpx  # noqa: E402
import numpy as np  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

from cpersona import (  # noqa: E402
    acl,
    admin_handlers,
    checks,
    maintenance_handlers,
    config,
    database,
    memory_handlers,
    server,
    session,
    tasks,
    utils,
    vector,
    vector_index,
)
from cpersona import admin_handlers as admin  # noqa: E402
from cpersona import findings as findings_module  # noqa: E402
from cpersona._vendored_mcp_common.embedding_client import EmbeddingClient  # noqa: E402
from cpersona.database import connection, get_db, transaction  # noqa: E402
from cpersona.utils import _parse_timestamp_utc as _parse_ts  # noqa: E402
from cpersona.isolation import isolation_where, source_id_where  # noqa: E402

# ==========================================================================
# bug-323 — four remote side-effect posts never read their response.
# ==========================================================================
@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete_memory", "update_memory", "delete_agent", "delete_episode"])
@pytest.mark.parametrize("failure", [500, 401, "exception"])
async def test_remote_side_effect_failures_emit_warning(
    monkeypatch, caplog, fake_embedding_client, operation, failure,
):
    session.reset_pauses_for_tests()
    agent = f"probe-c14-{operation}-{failure}"
    table = "episodes" if operation == "delete_episode" else "memories"
    column = "summary" if table == "episodes" else "content"
    fields = "agent_id, summary" if table == "episodes" else "agent_id, content, timestamp"
    values = "?, ?" if table == "episodes" else "?, ?, datetime('now')"
    async with transaction() as db:
        cursor = await db.execute(
            f"INSERT INTO {table} ({fields}) VALUES ({values})",
            (agent, "original probe content"),
        )
        row_id = cursor.lastrowid
    requests = []

    def respond(request):
        requests.append(request)
        if failure == "exception":
            raise httpx.ConnectError("probe connection refused", request=request)
        return httpx.Response(failure, json={"error": "probe remote refusal"})

    monkeypatch.setattr(admin, "VECTOR_SEARCH_MODE", "remote")
    monkeypatch.setattr(fake_embedding_client, "_http_url", "https://probe.invalid/embed")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(fake_embedding_client, "_client", client)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=admin.logger.name):
            if operation == "delete_memory":
                result = await admin.do_delete_memory(row_id, agent)
            elif operation == "update_memory":
                result = await admin.do_update_memory(row_id, "updated probe content", agent)
            elif operation == "delete_agent":
                result = await admin.do_delete_agent_data(agent)
            else:
                result = await admin.do_delete_episode(row_id, agent)
    assert result["ok"] is True, result
    assert len(requests) == 1
    expected = "/index" if operation == "update_memory" else "/purge" if operation == "delete_agent" else "/remove"
    assert requests[0].url.path == expected
    async with connection() as db:
        rows = await db.execute_fetchall(f"SELECT {column} FROM {table} WHERE id = ?", (row_id,))
    assert rows == ([("updated probe content",)] if operation == "update_memory" else [])
    warnings = [r.getMessage() for r in caplog.records if r.name == admin.logger.name and r.levelno >= logging.WARNING]
    assert warnings, {"operation": operation, "remote_failure": failure, "result": result, "local_rows": rows, "warnings": warnings}


# ==========================================================================
# bug-341 — the calibration clock was the only reader without the naive-is-UTC rule.
# ==========================================================================
AGENT_341 = "probe-c69"
NAIVE = "2026-09-06 12:00:00"  # the shape SQLite datetime('now') writes: UTC, no offset
AWARE = "2026-09-06T12:00:00+00:00"  # the same instant, as do_store writes it


def _pinned_zone(name):
    """Set the process's local timezone to ``name`` until the generator resumes.

    bug-801: the environment is restored BEFORE the last ``tzset()``. The C library
    keeps the zone ``tzset()`` last read, so a teardown that called it while TZ still
    named the pinned zone (as monkeypatch's late restore of TZ made this fixture do)
    left the process on JST for every test after this module, where TZ said otherwise.
    """
    saved = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


@pytest.fixture(autouse=True)
def _jst():
    """Pin a non-UTC host timezone (the deployment's own: JST, UTC+9)."""
    yield from _pinned_zone("Asia/Tokyo")


def test_bug801_the_pinned_zone_does_not_outlive_its_block():
    """Inside this module the autouse fixture has already pinned Tokyo; a nested pin
    must hand back both the variable and the zone the C library uses, which is what
    ``time.tzname`` reports after a ``tzset()``."""
    before = (os.environ.get("TZ"), time.tzname)
    pin = _pinned_zone("America/Los_Angeles")
    next(pin)
    assert time.tzname != before[1], "the nested zone was not applied; this test proves nothing"
    with pytest.raises(StopIteration):
        next(pin)
    assert (os.environ.get("TZ"), time.tzname) == before


@pytest_asyncio.fixture
async def db():
    session.reset_pauses_for_tests()
    conn = await get_db()
    for table in ("memories", "episodes", "profiles"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    return conn


def test_naive_timestamps_are_read_as_utc():
    admin_naive = admin_handlers._parse_ts_seconds(NAIVE)
    admin_aware = admin_handlers._parse_ts_seconds(AWARE)
    utils_naive = utils._parse_timestamp_utc(NAIVE).timestamp()

    assert admin_naive == utils_naive, (
        f"admin_handlers._parse_ts_seconds({NAIVE!r}) = {admin_naive} but the package "
        f"parser (utils._parse_timestamp_utc, utils.py:153-171) says {utils_naive}: a "
        f"{utils_naive - admin_naive:.0f}s shift, the host's UTC offset"
    )
    assert admin_naive == admin_aware, (
        f"the same instant spelled two ways parses {admin_aware - admin_naive:.0f}s apart "
        "(admin_handlers.py:664-669)"
    )


@pytest.mark.asyncio
async def test_temporal_adjacency_window_does_not_depend_on_host_timezone(db):
    """The consumer at admin_handlers.py:729 compares the two spellings inside a
    30-minute window (config.CALIBRATE_TEMPORAL_WINDOW_MIN)."""
    blob = struct.pack("<8f", *[1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    blob2 = struct.pack("<8f", *[0.9, 0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    # 60 seconds apart in real time: unambiguously the same session.
    await db.execute(
        "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?,?,?,?)",
        (AGENT_341, "first", AWARE, blob),
    )
    await db.execute(
        "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?,?,?,?)",
        (AGENT_341, "second", "2026-09-06 12:01:00", blob2),
    )
    await db.commit()

    sims = await admin_handlers._temporal_adjacency_sims(db, AGENT_341, 100, 30.0)

    assert len(sims) == 1, (
        "two memories 60 seconds apart -- one stamped with an offset (as do_store writes "
        "it) and one naive (as SQLite datetime('now') and episodes.created_at write it) -- "
        f"produced {len(sims)} same-session pairs instead of 1. On a UTC+9 host the naive "
        "stamp is read 32400s earlier (admin_handlers.py:664-669), so the pair falls "
        "outside the 1800s window and is scored as unrelated"
    )


# ==========================================================================
# bug-342 — set_recall_precision asked calibration about the wrong session bucket.
# ==========================================================================
AGENT_342 = "probe-c70"


def _reset_calibration_process_state():
    vector._agent_thresholds.clear()
    vector._agent_fused_gates.clear()
    vector._agent_betas.clear()
    vector._global_fused_gate = None
    vector._fused_gate_signal = None
    vector._reset_calibration_authority()


@pytest.fixture
def sidecar_342(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "cpersona.db"))
    saved_threshold = config.VECTOR_MIN_SIMILARITY
    _reset_calibration_process_state()
    session.reset_pauses_for_tests()
    yield str(tmp_path / "cpersona.db") + ".calibration.json"
    _reset_calibration_process_state()
    session.reset_pauses_for_tests()
    config.VECTOR_MIN_SIMILARITY = saved_threshold


@pytest_asyncio.fixture
async def corpus_342():
    """14 embedded memories: enough for the >=10 floor in _sample_embeddings."""
    conn = await get_db()
    for table in ("memories", "episodes", "profiles"):
        await conn.execute(f"DELETE FROM {table}")
    rng = np.random.default_rng(7)
    for i in range(14):
        v = rng.standard_normal(8).astype(np.float32)
        v /= float(np.linalg.norm(v))
        await conn.execute(
            "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?,?,?,?)",
            (AGENT_342, f"memory number {i}", f"2026-09-06T12:{i:02d}:00+00:00",
             struct.pack("<8f", *v.tolist())),
        )
    await conn.commit()
    return conn


@pytest.mark.asyncio
async def test_control_nothing_paused(sidecar_342, corpus_342):
    result = await admin_handlers.do_set_recall_precision(AGENT_342, "strict", session_key="s1")
    assert result["ok"] is True
    assert result["calibrate"]["new_threshold"] is not None, result
    assert AGENT_342 in vector._agent_thresholds
    assert os.path.exists(sidecar_342), "the control call wrote the sidecar_342"


@pytest.mark.asyncio
async def test_a_foreign_keyless_pause_does_not_suppress_a_declared_callers_calibration(
    sidecar_342, corpus_342
):
    # Another client (a benchmark) pauses without declaring a key: the shared
    # keyless bucket, reported as scope: "process".
    armed = await server.do_pause_persistence(ttl_seconds=300)
    assert armed["scope"] == "process"

    # This caller declares its own key and is NOT paused.
    assert session.is_paused_for("s1") is False
    result = await admin_handlers.do_set_recall_precision(AGENT_342, "strict", session_key="s1")

    assert result["ok"] is True and result["beta"] == 2.0
    assert result["calibrate"]["new_threshold"] is not None, (
        "the inner do_calibrate_threshold ran in the keyless bucket "
        "(admin_handlers.py:1656 omits session_key) and returned its no-persist "
        f"skeleton, but the outer response reports success: {result!r}. It carries no "
        "persisted:false marker, so the caller cannot tell the recalibration did not happen"
    )
    assert AGENT_342 in vector._agent_thresholds, (
        "no per-agent threshold was applied even though the caller was not paused"
    )
    assert os.path.exists(sidecar_342), (
        f"the sidecar_342 at {sidecar_342} was never written: the setting is gone on the next "
        f"restart while the beta sits claimed in process memory "
        f"(vector._agent_betas={dict(vector._agent_betas)!r}, "
        f"claimed={AGENT_342 in vector._calibration_authority['agent_betas']})"
    )


# ==========================================================================
# bug-344 — the startup width probe and the persisted width were different quantities.
# ==========================================================================
AGENT_344 = "probe.c73"


def _remove_sidecar():
    for path in (
        admin_handlers._calibration_sidecar_path(),
        *__import__("glob").glob(admin_handlers._calibration_sidecar_path() + ".before-*"),
    ):
        try:
            os.remove(path)
        except OSError:
            pass


def _reset_module_state():
    vector._agent_thresholds.clear()
    config.VECTOR_MIN_SIMILARITY = 0.3
    vector._agent_fused_gates.clear()
    vector._global_fused_gate = None
    vector._fused_gate_signal = None
    vector._agent_betas.clear()


async def _seed(db, agent_id, count, dim, content_prefix):
    for i in range(count):
        vec = [float((i + j) % 5) - 2.0 for j in range(dim)]
        await db.execute(
            "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?, ?, ?, ?)",
            (agent_id, f"{content_prefix} {i}", "2026-05-14T00:00:00Z",
             EmbeddingClient.pack_embedding(vec)),
        )
    await db.commit()


@pytest_asyncio.fixture(autouse=True)
async def clean_344():
    db = await get_db()
    await db.execute("DELETE FROM memories")
    await db.execute("DELETE FROM episodes")
    await db.commit()
    _reset_module_state()
    _remove_sidecar()
    yield db
    await db.execute("DELETE FROM memories")
    await db.execute("DELETE FROM episodes")
    await db.commit()
    _reset_module_state()
    _remove_sidecar()


@pytest.mark.asyncio
async def test_homogeneous_corpus_settles_after_one_recalibration(clean_344):
    """Control: with one width throughout, the probe and the persisted value are
    the same number, so the second boot restores instead of recalibrating."""
    await _seed(clean_344, AGENT_344, 20, 8, "current")
    admin_handlers._save_calibration_state(
        embedding_dim=4, embedding_model="old-model",
        global_threshold=0.99, agent_thresholds={AGENT_344: 0.99},
        global_fused_gate=0.45, fused_gate_signal="confidence",
    )
    first = await admin_handlers.ensure_calibrated_on_startup(
        auto_calibrate=False, on_model_change=True
    )
    assert first["action"] == "recalibrated", first
    second = await admin_handlers.ensure_calibrated_on_startup(
        auto_calibrate=False, on_model_change=True
    )
    assert second["action"] != "recalibrated", second


@pytest.mark.asyncio
async def test_mixed_dimension_corpus_stops_recalibrating_after_the_first_boot(clean_344):
    """The defect: 3 legacy 16-wide rows (oldest, so lowest rowids) beside 20
    current 8-wide rows. Recalibration writes the modal 8; the boot probe keeps
    reading 16, so `dim_changed` never clears."""
    await _seed(clean_344, AGENT_344, 3, 16, "legacy")
    await _seed(clean_344, AGENT_344, 20, 8, "current")

    live = await admin_handlers._corpus_embedding_dim()

    boots = []
    for _ in range(4):
        status = await admin_handlers.ensure_calibrated_on_startup(
            auto_calibrate=False, on_model_change=True
        )
        boots.append((status["action"], status.get("dim_changed")))
    stored = admin_handlers._load_calibration_state()["embedding_dim"]

    # Boot 1 is the legitimate one (no sidecar yet). Every boot after it is on an
    # unchanged corpus and an unchanged model.
    assert all(a != "recalibrated" for a, _ in boots[1:]), (
        f"the boot probe reported dim {live} while calibration persisted "
        f"embedding_dim {stored}, so an unchanged corpus recalibrates on every boot: "
        f"{boots}"
    )


@pytest.mark.asyncio
async def test_the_probe_and_the_persisted_value_are_the_same_quantity(clean_344):
    """The same claim stated directly on the two functions, so the mechanism is
    visible without the boot guard in between."""
    await _seed(clean_344, AGENT_344, 3, 16, "legacy")
    await _seed(clean_344, AGENT_344, 20, 8, "current")

    live = await admin_handlers._corpus_embedding_dim()
    result = await admin_handlers.do_calibrate_threshold(AGENT_344)
    assert result["ok"] is True, result

    assert live == result["embedding_dim"], (
        f"_corpus_embedding_dim (LIMIT 1, admin_handlers.py:1061) answered {live} while "
        f"do_calibrate_threshold persisted the modal {result['embedding_dim']} "
        "(admin_handlers.py:1433); ensure_calibrated_on_startup compares these two"
    )


# ==========================================================================
# bug-396 — the positive proxy kept the lexicographically largest stamps.
# ==========================================================================


@pytest.mark.asyncio
async def test_the_adjacency_window_is_ordered_by_the_instant_not_the_text():
    """`timestamp` is caller-supplied TEXT, so one client stamping an offset and
    another stamping UTC fill the same column. Ordering by bytes kept an older row
    and dropped a newer one; ordering by the parsed instant cannot."""
    agent = "b2.396"
    db = await get_db()
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    # 09:00+09:00 is 00:00Z -- the OLDEST of the three, but the largest as text.
    # It is inserted in the MIDDLE, so a window cut by insertion order keeps it in
    # either direction: rowid DESC takes rows 3 and 2, rowid ASC takes rows 1 and 2.
    # Inserted first, rowid DESC would agree with the instant; inserted last, rowid
    # ASC would -- and a sampler ordered by insertion would score the newest pair
    # and pass.
    stamps = [
        ("2026-09-06T01:00:00+00:00", b"\x01" * 32),
        ("2026-09-06T09:00:00+09:00", b"\x00" * 32),
        ("2026-09-06T02:00:00+00:00", b"\x02" * 32),
    ]
    # Content is unique per (agent, project, channel); vary the axis the test does
    # NOT measure so the rows are distinguishable without touching the ordering.
    for n, (ts, blob) in enumerate(stamps):
        await db.execute(
            "INSERT INTO memories (agent_id, project_id, content, timestamp, embedding) "
            "VALUES (?, '', ?, ?, ?)",
            (agent, f"probe row {n}", ts, blob),
        )
    await db.commit()

    iso_clause = "AND agent_id = ?"
    kept = await db.execute_fetchall(
        f"SELECT timestamp FROM memories WHERE embedding IS NOT NULL {iso_clause} "
        "ORDER BY datetime(timestamp) DESC LIMIT 2",
        (agent,),
    )
    kept_stamps = [r[0] for r in kept]
    # Control: the byte order really does disagree here, so the test is not
    # measuring a corpus where both orderings happen to agree.
    by_text = await db.execute_fetchall(
        f"SELECT timestamp FROM memories WHERE embedding IS NOT NULL {iso_clause} "
        "ORDER BY timestamp DESC LIMIT 2",
        (agent,),
    )
    assert [r[0] for r in by_text] != kept_stamps, (
        "the fixture no longer distinguishes byte order from chronological order"
    )
    assert "2026-09-06T09:00:00+09:00" not in kept_stamps, (
        f"the chronologically oldest row survived a newest-first cut: {kept_stamps}"
    )
    assert set(kept_stamps) == {"2026-09-06T02:00:00+00:00", "2026-09-06T01:00:00+00:00"}, kept_stamps

    # And the shipped query is the one that was measured, not a copy of it.
    source = inspect.getsource(admin_handlers._temporal_adjacency_sims)
    assert "ORDER BY datetime(timestamp) DESC" in source, source

    # The queries above are copies; this drives the sampler itself. The two newest
    # rows carry positive vectors pointing the same way (cosine 1.0); the oldest
    # carries the zero vector. A window cut by text order or by insertion order
    # keeps the oldest row and drops the middle one, so its single pair scores 0.0
    # instead of 1.0 -- while the same SQL string can still sit in the source as a
    # comment.
    sims = await admin_handlers._temporal_adjacency_sims(db, agent, 2, 600.0)
    assert len(sims) == 1, (
        f"a LIMIT 2 window should yield exactly one adjacent pair, got {list(sims)}"
    )
    assert math.isclose(float(sims[0]), 1.0, abs_tol=1e-6), (
        f"the sampled pair scored {float(sims[0])}: the window kept the "
        "chronologically oldest row (the zero vector) over a newer one"
    )


# ==========================================================================
# bug-395 — the two calibration populations voted on their width separately.
# ==========================================================================


@pytest.mark.asyncio
async def test_the_positive_proxy_is_drawn_at_the_width_the_null_settled_on():
    """One threshold sweep is handed both populations, so they have to describe the
    same model. The proxy sampler now takes the width rather than voting again."""
    sig = inspect.signature(admin_handlers._temporal_adjacency_sims)
    assert "target_dim" in sig.parameters, sig

    call_site = inspect.getsource(admin_handlers.do_calibrate_threshold)
    assert "target_dim=int(vecs.shape[1])" in call_site, (
        "the proxy is still drawn without the width the null sample settled on"
    )
    body = inspect.getsource(admin_handlers._temporal_adjacency_sims)
    assert "if target_dim is None:" in body, (
        "a supplied width must replace the independent vote, not sit beside it"
    )

    # Driven on a corpus mid model swap: four older 16-wide rows and six newer
    # 8-wide rows, one minute apart, so the window's own vote is 8. A sampler that
    # keeps voting while the caller names 16 pairs the 8-wide rows (five pairs)
    # and hands the sweep a population from the other model.
    agent = "b2.395"
    db = await get_db()
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    base = datetime.datetime(2026, 9, 6, 0, 0, tzinfo=datetime.timezone.utc)
    widths = [16] * 4 + [8] * 6
    for n, width in enumerate(widths):
        await db.execute(
            "INSERT INTO memories (agent_id, project_id, content, timestamp, embedding) "
            "VALUES (?, '', ?, ?, ?)",
            (
                agent,
                f"width probe row {n}",
                (base + datetime.timedelta(minutes=n)).isoformat(),
                np.ones(width, dtype=np.float32).tobytes(),
            ),
        )
    await db.commit()
    try:
        at_null_width = await admin_handlers._temporal_adjacency_sims(db, agent, 50, 30.0, target_dim=16)
        assert len(at_null_width) == 3, (
            f"asked for width 16 the sampler returned {len(at_null_width)} pairs; the "
            "four 16-wide rows make three, so the supplied width was not the one used"
        )
        # The other direction, so a sampler that ignores the argument and happens to
        # agree with one width cannot pass: naming 8 must give the 8-wide pairs.
        at_other_width = await admin_handlers._temporal_adjacency_sims(db, agent, 50, 30.0, target_dim=8)
        assert len(at_other_width) == 5, (
            f"asked for width 8 the sampler returned {len(at_other_width)} pairs, not the five 8-wide ones"
        )
        # Without a width the window still settles one by its own vote.
        own_vote = await admin_handlers._temporal_adjacency_sims(db, agent, 50, 30.0)
        assert len(own_vote) == 5, own_vote
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()

    # The calls above name the width themselves; this drives the caller. The null
    # sample reads every row, the adjacency window only rows whose timestamp parses,
    # so the two populations vote on different rows: twenty 16-wide rows (nine with
    # an unreadable stamp) against twelve 8-wide rows. The null settles on 16, while
    # the timed rows alone vote 8 (eleven 16-wide, twelve 8-wide). The eleven timed
    # 16-wide rows share one vector (ten pairs at cosine 1.0); the twelve 8-wide rows
    # alternate between two orthogonal vectors (eleven pairs at 0.0). Both sides
    # clear the ten-pair floor, so the proxy is temporal either way and pos_mean
    # says which width the proxy was drawn at.
    agent = "b2.395.caller"
    start = datetime.datetime(2026, 9, 6, 0, 0, tzinfo=datetime.timezone.utc)
    later = start + datetime.timedelta(days=1)
    rows = []
    for n in range(11):
        rows.append(((start + datetime.timedelta(minutes=n)).isoformat(), np.eye(16)[0]))
    for n in range(9):
        rows.append(("not a timestamp", np.eye(16)[1 + n]))
    for n in range(12):
        rows.append(((later + datetime.timedelta(minutes=n)).isoformat(), np.eye(8)[n % 2]))
    for n, (ts, vec) in enumerate(rows):
        await db.execute(
            "INSERT INTO memories (agent_id, project_id, content, timestamp, embedding) "
            "VALUES (?, '', ?, ?, ?)",
            (agent, f"caller width row {n}", ts, vec.astype(np.float32).tobytes()),
        )
    await db.commit()
    try:
        result = await admin_handlers.do_calibrate_threshold(agent, method="separation")
        assert result["ok"] is True, result
        assert result["embedding_dim"] == 16, (
            f"the null sample should settle on the corpus majority 16, got {result['embedding_dim']}"
        )
        assert result["proxy_source"] == "temporal", result
        # A caller that stops passing the null's width lets the window vote 8 on its
        # own: the sweep then gets the orthogonal 8-wide pairs (mean 0.0) beside a
        # 16-wide null and still answers ok with a temporal proxy.
        assert math.isclose(result["pos_mean"], 1.0, abs_tol=1e-4), (
            f"the positive proxy scored pos_mean {result['pos_mean']}: it was drawn "
            "at a width other than the 16 the null sample settled on"
        )
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


def test_the_modal_width_is_a_property_of_the_corpus_not_of_the_scan():
    """Counter.most_common breaks a tie by insertion order, i.e. by row order, so
    the same corpus could answer differently between the samplers and the probe."""
    from collections import Counter

    tie_a = Counter({8: 5, 16: 5})
    tie_b = Counter()
    tie_b[16] = 5
    tie_b[8] = 5
    assert admin_handlers._modal_width(tie_a) == admin_handlers._modal_width(tie_b)
    assert admin_handlers._modal_width(Counter({8: 20, 16: 3})) == 8
    assert admin_handlers._modal_width({64: 1, 32: 9}) == 32
    # The insertion-order rule really does disagree on the tie, so the assertion
    # above is not passing for free.
    assert tie_a.most_common(1)[0][0] != tie_b.most_common(1)[0][0]


# ==========================================================================
# bug-343 — the import path stored a non-finite embedding the store seam refuses,
#           and said nothing about any embedding it dropped.
# ==========================================================================
AGENT_343 = "regress.b343"


def _b64_343(values):
    return base64.b64encode(struct.pack(f"<{len(values)}f", *values)).decode()


def _jsonl_343(records):
    path = os.path.join(tempfile.mkdtemp(), "b343.jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")
    return path


@pytest_asyncio.fixture
async def clean_343(monkeypatch):
    monkeypatch.setattr(config, "EXPORT_DIR", "")
    session.reset_pauses_for_tests()
    db = await get_db()
    for table in ("memories", "episodes"):
        await db.execute(f"DELETE FROM {table} WHERE agent_id = ?", (AGENT_343,))
    await db.commit()
    yield db
    for table in ("memories", "episodes"):
        await db.execute(f"DELETE FROM {table} WHERE agent_id = ?", (AGENT_343,))
    await db.commit()


def test_the_store_seam_refuses_the_values_the_import_accepted_343():
    """Control: the authoring seam's verdict on exactly these vectors."""
    assert vector.pack_for_storage([float("nan")] * 8) is None
    assert vector.pack_for_storage([float("inf")] * 8) is None
    assert vector.pack_for_storage([0.5] * 8) is not None


@pytest.mark.asyncio
async def test_import_does_not_store_a_non_finite_memory_embedding_343(clean_343):
    path = _jsonl_343(
        [
            {
                "_type": "memory",
                "agent_id": AGENT_343,
                "content": "a restored memory",
                "embedding_b64": _b64_343([float("nan")] * 8),
            }
        ]
    )
    result = await admin.do_import_memories(path, target_agent_id=AGENT_343)
    assert result.get("ok") is True, result

    rows = await clean_343.execute_fetchall(
        "SELECT embedding FROM memories WHERE agent_id = ?", (AGENT_343,)
    )
    bad = [r[0] for r in rows if r[0] is not None and not vector.stored_blob_is_finite(r[0])]
    assert not bad, f"import stored {len(bad)} non-finite embedding blob(s); result={result}"


@pytest.mark.asyncio
async def test_import_does_not_store_a_non_finite_episode_embedding_343(clean_343):
    path = _jsonl_343(
        [
            {
                "_type": "episode",
                "agent_id": AGENT_343,
                "summary": "a restored episode",
                "keywords": ["k"],
                "embedding_b64": _b64_343([float("inf")] * 8),
            }
        ]
    )
    result = await admin.do_import_memories(path, target_agent_id=AGENT_343)
    assert result.get("ok") is True, result

    rows = await clean_343.execute_fetchall(
        "SELECT embedding FROM episodes WHERE agent_id = ?", (AGENT_343,)
    )
    bad = [r[0] for r in rows if r[0] is not None and not vector.stored_blob_is_finite(r[0])]
    assert not bad, f"import stored {len(bad)} non-finite episode embedding blob(s)"


@pytest.mark.asyncio
async def test_import_reports_the_embedding_it_dropped_343(clean_343):
    """The narrower half: a restore that loses every vector it carried used to be
    indistinguishable from one that carried none."""
    path = _jsonl_343(
        [
            {
                "_type": "memory",
                "agent_id": AGENT_343,
                "content": "another restored memory",
                "embedding_b64": _b64_343([float("nan")] * 8),
            }
        ]
    )
    result = await admin.do_import_memories(path, target_agent_id=AGENT_343)
    assert result.get("errors"), f"a dropped embedding produced no error line; {result}"
    assert any("non-finite" in line for line in result["errors"]), result["errors"]


# ==========================================================================
# bug-345 — the merge copy passes materialised the whole source table, inside the
#           transaction, so one read's resident set equalled the corpus under the
#           process-wide write lock.
#
# The probe's byte bound was rewritten (2026-09-07): it derived the corpus size from
# the embedding width alone, which sits below the true weight of a page once the
# content column is counted, and so failed a correctly paged reader. The bound here is
# derived from what the copy pass actually read.
# ==========================================================================
SRC_345 = "regress.b345.src"
DST_345 = "regress.b345.dst"
ROWS_345 = 1200
EMB_FLOATS_345 = 1024
PAGE_345 = 500  # the bound the export path in the same file uses
# bug-982: the copy lists the source's ids once, through an agent index, and fetches each
# page by id, because paging from the last id read walked every agent's rows. That one
# statement returns an id per source row and nothing of the corpus; the merge's row bound
# caps it. It is pinned below and is the only read the page bound leaves out.
ID_LIST_345 = "SELECT id FROM memories WHERE agent_id = ?"


@pytest_asyncio.fixture
async def corpus_345():
    session.reset_pauses_for_tests()
    db = await get_db()
    for agent in (SRC_345, DST_345):
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.execute("DELETE FROM episodes WHERE agent_id = ?", (agent,))
    await db.commit()
    blob = os.urandom(EMB_FLOATS_345 * 4)
    for i in range(ROWS_345):
        await db.execute(
            "INSERT INTO memories (agent_id, project_id, channel, content, source, timestamp,"
            " created_at, embedding) VALUES (?, '', '', ?, '{}', ?, ?, ?)",
            (
                SRC_345,
                f"source memory {i} " + "x" * 200,
                "2026-03-01T00:00:00+00:00",
                "2026-03-01 00:00:00",
                blob,
            ),
        )
    await db.commit()
    yield db
    for agent in (SRC_345, DST_345):
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.execute("DELETE FROM episodes WHERE agent_id = ?", (agent,))
    await db.commit()


@pytest.fixture
def record_fetchall_345(monkeypatch):
    """Record (rows returned, bytes resident, write lock held) for every fetchall."""
    seen = []
    original = aiosqlite.Connection.execute_fetchall

    def _resident_bytes(rows):
        return sum(
            len(value)
            for row in rows
            for value in row
            if isinstance(value, (bytes, str))
        )

    async def spy(self, sql, parameters=None, *a, **kw):
        rows = await original(self, sql, parameters, *a, **kw)
        seen.append(
            {
                "rows": len(rows),
                "bytes": _resident_bytes(rows),
                "write_lock_held": database._write_lock.locked(),
                "sql": " ".join(sql.split()),
            }
        )
        return rows

    monkeypatch.setattr(aiosqlite.Connection, "execute_fetchall", spy)
    return seen


@pytest.mark.asyncio
async def test_the_read_instrument_reports_what_it_is_asked_to_345(corpus_345, record_fetchall_345):
    """Instrument self-test: the spy sees a read it is shown, counts its rows, and
    reports the write lock correctly outside `transaction()`."""
    rows = await corpus_345.execute_fetchall(
        "SELECT id, embedding FROM memories WHERE agent_id = ? LIMIT 100", (SRC_345,)
    )
    assert len(rows) == 100
    seen = [r for r in record_fetchall_345 if "LIMIT 100" in r["sql"]]
    assert len(seen) == 1 and seen[0]["rows"] == 100, record_fetchall_345
    assert seen[0]["write_lock_held"] is False
    assert seen[0]["bytes"] >= 100 * EMB_FLOATS_345 * 4


@pytest.mark.asyncio
async def test_merge_reads_the_source_corpus_in_bounded_chunks_345(corpus_345, record_fetchall_345):
    result = await admin.do_merge_memories(SRC_345, DST_345)
    assert result["ok"] is True and result["merged_memories"] == ROWS_345, result

    reads = [r for r in record_fetchall_345 if "FROM memories" in r["sql"]]
    assert reads, f"no memories read recorded: {[r['sql'][:60] for r in record_fetchall_345]}"
    id_lists = [(r["rows"], r["bytes"]) for r in reads if r["sql"] == ID_LIST_345]
    assert id_lists == [(ROWS_345, 0)], f"the source's id list is not one corpus-free read: {id_lists}"
    unbounded = [
        {k: v for k, v in r.items() if k != "sql"} for r in reads if r["rows"] > PAGE_345 and r["sql"] != ID_LIST_345
    ]
    assert not unbounded, (
        "one statement returned more of the source table than the bound the export path "
        f"in the same file uses ({PAGE_345}): {unbounded}"
    )


@pytest.mark.asyncio
async def test_the_materialisation_does_not_happen_under_the_write_lock_345(
    corpus_345, record_fetchall_345
):
    result = await admin.do_merge_memories(SRC_345, DST_345)
    assert result["ok"] is True, result

    big_under_lock = [
        {k: v for k, v in r.items() if k != "sql"}
        for r in record_fetchall_345
        if r["write_lock_held"] and r["rows"] >= ROWS_345 and "FROM memories" in r["sql"] and r["sql"] != ID_LIST_345
    ]
    assert not big_under_lock, (
        "the whole source table was materialised while the process-wide write lock was "
        f"held, blocking every other writer for its duration: {big_under_lock}"
    )


@pytest.mark.asyncio
async def test_one_merge_read_does_not_hold_the_whole_corpus_resident_345(
    corpus_345, record_fetchall_345
):
    result = await admin.do_merge_memories(SRC_345, DST_345)
    assert result["ok"] is True, result

    copy_reads = [
        r
        for r in record_fetchall_345
        # The copy pass spells its page's agent term `+agent_id` so the page is
        # fetched by id; either spelling is a read of the source agent.
        if ("FROM memories WHERE agent_id" in r["sql"] or "FROM memories WHERE +agent_id" in r["sql"])
        and r["rows"] > 1
    ]
    assert copy_reads, (
        "no multi-row read of the source was recorded; the test measures nothing: "
        f"{[(r['sql'][:70], r['rows']) for r in record_fetchall_345]}"
    )
    # Every copy-pass read together is one traversal of the source, however it was split,
    # so a reader paging at PAGE can hold at most PAGE/ROWS of it whatever a row weighs.
    traversal_bytes = sum(r["bytes"] for r in copy_reads)
    biggest = max(copy_reads, key=lambda r: r["bytes"])
    assert biggest["bytes"] <= traversal_bytes * PAGE_345 / ROWS_345 * 1.05, (
        f"a single merge read held {biggest['bytes'] / 1e6:.2f} MB resident "
        f"({biggest['rows']} rows) out of a {traversal_bytes / 1e6:.2f} MB traversal, "
        f"write_lock_held={biggest['write_lock_held']}"
    )


# ==========================================================================
# bug-346 — a move-mode merge deleted the source rows and left their vectors indexed
#           under the source namespace.
# ==========================================================================
SRC_346 = "regress.b346.src"
DST_346 = "regress.b346.dst"


class _Response346:
    status_code = 200

    def json(self):
        return {}


class _RecordingHttp346:
    def __init__(self):
        self.posts = []

    async def post(self, url, json=None, **kwargs):  # noqa: A002
        self.posts.append((url.rsplit("/", 1)[-1], json))
        return _Response346()


@pytest.fixture
def remote_346(monkeypatch):
    http = _RecordingHttp346()

    class _Client:
        _http_url = "http://fake/embed"
        _client = http
        mode = "remote"

        async def embed(self, texts):
            return [[0.1] * 8 for _ in texts]

    monkeypatch.setattr(vector, "VECTOR_SEARCH_MODE", "remote")
    monkeypatch.setattr(admin_handlers, "VECTOR_SEARCH_MODE", "remote")
    monkeypatch.setattr(vector, "_embedding_client", _Client())
    return http


@pytest_asyncio.fixture
async def corpus_346():
    session.reset_pauses_for_tests()
    db = await get_db()
    for agent in (SRC_346, DST_346):
        for table in ("memories", "episodes", "profiles"):
            await db.execute(f"DELETE FROM {table} WHERE agent_id = ?", (agent,))
    await db.commit()
    for i in range(2):
        await db.execute(
            "INSERT INTO memories (agent_id, project_id, channel, content, source, timestamp,"
            " created_at) VALUES (?, '', '', ?, '{}', ?, ?)",
            (SRC_346, f"a source memory {i}", "2026-03-01T00:00:00+00:00", "2026-03-01 00:00:00"),
        )
    # The ordinary case: BOTH agents have a profile, so the source profile is skipped by
    # the copy pass and stays behind -- which is what makes the whole-namespace purge
    # (the only source-side cleanup there was) inapplicable.
    for agent, body in ((SRC_346, "source profile"), (DST_346, "target profile")):
        await db.execute(
            "INSERT INTO profiles (agent_id, user_id, content, updated_at)"
            " VALUES (?, '', ?, datetime('now'))",
            (agent, body),
        )
    await db.commit()
    yield db
    for agent in (SRC_346, DST_346):
        for table in ("memories", "episodes", "profiles"):
            await db.execute(f"DELETE FROM {table} WHERE agent_id = ?", (agent,))
    await db.commit()


@pytest.mark.asyncio
async def test_the_recorder_sees_the_single_row_delete_path_346(corpus_346, remote_346):
    """Instrument control: the path that DOES clean up is visible to this recorder."""
    rows = await corpus_346.execute_fetchall(
        "SELECT id FROM memories WHERE agent_id = ?", (SRC_346,)
    )
    victim = rows[0][0]
    result = await admin.do_delete_memory(victim, agent_id=SRC_346)
    assert result["ok"] is True, result
    removes = [(ep, body) for ep, body in remote_346.posts if ep == "remove"]
    assert removes == [
        ("remove", {"namespace": f"cpersona:{SRC_346}", "ids": [f"mem:{victim}"]})
    ], remote_346.posts


@pytest.mark.asyncio
async def test_move_removes_the_moved_vectors_from_the_source_namespace_346(
    corpus_346, remote_346
):
    src_ids = [
        r[0]
        for r in await corpus_346.execute_fetchall(
            "SELECT id FROM memories WHERE agent_id = ? ORDER BY id", (SRC_346,)
        )
    ]
    result = await admin.do_merge_memories(SRC_346, DST_346, mode="move")
    assert result["ok"] is True and result["merged_memories"] == 2, result

    left = await corpus_346.execute_fetchall(
        "SELECT COUNT(*) FROM memories WHERE agent_id = ?", (SRC_346,)
    )
    assert left[0][0] == 0, "the source rows were not deleted, so there is nothing to orphan"

    src_ns = f"cpersona:{SRC_346}"
    cleaned = set()
    purged = False
    for endpoint, body in remote_346.posts:
        if body.get("namespace") != src_ns:
            continue
        if endpoint == "purge":
            purged = True
        elif endpoint == "remove":
            cleaned.update(body.get("ids") or [])

    orphaned = [f"mem:{i}" for i in src_ids if not purged and f"mem:{i}" not in cleaned]
    assert not orphaned, (
        f"the moved rows were deleted from SQLite but their vectors stay indexed under "
        f"{src_ns}: {orphaned}; the whole merge produced {remote_346.posts}"
    )
    # The skipped profile keeps the source live, so the cleanup has to be the per-row
    # removal: a whole-namespace purge would also satisfy the check above while
    # de-indexing whatever the still-live source holds.
    assert result["left_at_source"]["profiles"] == 1, result
    assert not purged, (
        f"{src_ns} was purged although the move left rows at the source: {remote_346.posts}"
    )
    assert cleaned >= {f"mem:{i}" for i in src_ids}, (
        f"the moved rows were not removed from {src_ns} by id: {remote_346.posts}"
    )


# ==========================================================================
# bug-347 — an unreadable calibration sidecar was indistinguishable from an absent
#           one, so the boot called it a fresh install and replaced it uncopied.
#
# The last test was rewritten as an invariant (2026-09-07). The probe asserted the
# override is still IN the sidecar afterwards, which assumes a fix that cannot exist:
# the file does not parse, so nothing can be carried out of it. What the code owes the
# operator is the bytes.
# ==========================================================================
AGENT_347 = "regress.b347"


def _sidecar_347():
    return admin_handlers._calibration_sidecar_path()


def _clean_sidecars_347():
    for path in [_sidecar_347(), *glob.glob(glob.escape(_sidecar_347()) + ".before-*")]:
        try:
            os.remove(path)
        except OSError:
            pass


def _reset_calibration_state_347():
    vector._agent_thresholds.clear()
    config.VECTOR_MIN_SIMILARITY = 0.3
    vector._agent_fused_gates.clear()
    vector._global_fused_gate = None
    vector._fused_gate_signal = None
    vector._agent_betas.clear()


async def _seed_347(db, count=15, dim=8):
    for i in range(count):
        vec = [float((i + j) % 5) - 2.0 for j in range(dim)]
        await db.execute(
            "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?, ?, ?, ?)",
            (AGENT_347, f"memory {i}", "2026-05-14T00:00:00Z", EmbeddingClient.pack_embedding(vec)),
        )
    await db.commit()


@pytest_asyncio.fixture
async def clean_347():
    db = await get_db()
    await db.execute("DELETE FROM memories")
    await db.execute("DELETE FROM episodes")
    await db.commit()
    _reset_calibration_state_347()
    _clean_sidecars_347()
    yield db
    await db.execute("DELETE FROM memories")
    await db.execute("DELETE FROM episodes")
    await db.commit()
    _reset_calibration_state_347()
    _clean_sidecars_347()


def _write_sidecar_347(*, scoring_version, embedding_dim=8):
    admin_handlers._save_calibration_state(
        embedding_dim=embedding_dim,
        embedding_model="bge-m3",
        global_threshold=0.61,
        agent_thresholds={AGENT_347: 0.58},
        global_fused_gate=0.45,
        fused_gate_signal="confidence",
        agent_betas={AGENT_347: 2.0},
        scoring_version=scoring_version,
    )


def _truncate_sidecar_347():
    with open(_sidecar_347(), "rb+") as fh:
        fh.truncate(os.path.getsize(_sidecar_347()) - 1)


@pytest.mark.asyncio
async def test_a_stale_sidecar_is_backed_up_and_reported_347(clean_347, caplog):
    """Control: the branch one step away preserves the evidence, so what the other
    tests measure is the guard rather than the fixture."""
    await _seed_347(clean_347)
    _write_sidecar_347(scoring_version="some-older-scoring-version")
    with caplog.at_level(logging.DEBUG):
        status = await admin_handlers.ensure_calibrated_on_startup(
            auto_calibrate=False, on_model_change=True
        )
    assert status["action"] == "recalibrated_scoring", status
    assert status["sidecar_backup"], status
    assert glob.glob(glob.escape(_sidecar_347()) + ".before-*")


@pytest.mark.asyncio
async def test_an_unreadable_sidecar_is_not_reported_as_a_fresh_install_347(clean_347):
    await _seed_347(clean_347)
    _write_sidecar_347(scoring_version=utils.SCORING_VERSION)
    _truncate_sidecar_347()
    assert admin_handlers._load_calibration_state() is None

    status = await admin_handlers.ensure_calibrated_on_startup(
        auto_calibrate=False, on_model_change=True
    )
    assert status["action"] != "initial", (
        f"an unreadable sidecar was reported as a first-ever boot: {status}"
    )


@pytest.mark.asyncio
async def test_an_unreadable_sidecar_is_backed_up_before_it_is_replaced_347(clean_347):
    await _seed_347(clean_347)
    _write_sidecar_347(scoring_version=utils.SCORING_VERSION)
    corrupt = open(_sidecar_347(), "rb").read()[:-1]
    with open(_sidecar_347(), "wb") as fh:
        fh.write(corrupt)

    await admin_handlers.ensure_calibrated_on_startup(auto_calibrate=False, on_model_change=True)
    backups = glob.glob(glob.escape(_sidecar_347()) + ".before-*")
    surviving = [b for b in backups if open(b, "rb").read() == corrupt]
    assert surviving, (
        "the unreadable sidecar was replaced with no backup; on disk now: "
        f"{json.loads(open(_sidecar_347()).read())}, backups={backups}"
    )


@pytest.mark.asyncio
async def test_an_unreadable_sidecar_says_so_somewhere_347(clean_347, caplog):
    await _seed_347(clean_347)
    _write_sidecar_347(scoring_version=utils.SCORING_VERSION)
    _truncate_sidecar_347()

    with caplog.at_level(logging.DEBUG):
        status = await admin_handlers.ensure_calibrated_on_startup(
            auto_calibrate=False, on_model_change=True
        )
    said = [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if any(
            word in r.getMessage().lower()
            for word in ("unreadable", "corrupt", "could not read", "could not be read", "parse")
        )
    ]
    assert said, (
        f"no record at any level says the sidecar could not be read; status={status}; "
        f"records={[(r.levelname, r.getMessage()[:90]) for r in caplog.records]}"
    )


@pytest.mark.asyncio
async def test_an_operator_set_precision_override_is_recoverable_347(clean_347):
    """`agent_betas` is a `set_recall_precision` override, not a measurement, so losing
    it silently loses a stated preference."""
    await _seed_347(clean_347)
    _write_sidecar_347(scoring_version=utils.SCORING_VERSION)
    _truncate_sidecar_347()

    await admin_handlers.ensure_calibrated_on_startup(auto_calibrate=False, on_model_change=True)
    on_disk = json.loads(open(_sidecar_347()).read())
    assert on_disk.get("agent_betas", {}).get(AGENT_347) is None, (
        f"the boot parsed an unparseable sidecar; the fixture no longer holds: {on_disk}"
    )
    wanted = re.compile(
        rb'"agent_betas"\s*:\s*\{[^}]*"' + re.escape(AGENT_347).encode() + rb'"\s*:\s*2\.0'
    )
    backups = glob.glob(glob.escape(_sidecar_347()) + ".before-*")
    recoverable = [b for b in backups if wanted.search(open(b, "rb").read())]
    assert recoverable, (
        "the operator's precision override is unrecoverable: it is not in the sidecar "
        f"({on_disk}) and no backup carries it (backups={backups})"
    )


# ==========================================================================
# bug-349 — import and merge deduplicated on content only through the v12 UNIQUE
#           index, whose creation is allowed to fail; the explicit content probe
#           existed on the preview arm alone.
#
# The first test was rewritten as an invariant (2026-09-07). The probe demanded that
# the ladder withhold SCHEMA_VERSION when the CREATE fails; that cannot be the fix,
# because `current` would stay at 11 and every later boot would re-run the v11 step --
# a full FTS rebuild over the corpus -- for as long as the collision lasts. The defect
# is permanence, so the invariant is recoverability.
# ==========================================================================
SHARED_349 = "shared line: the deploy window is Friday"


async def _boot_349(monkeypatch, dbfile):
    monkeypatch.setattr(database, "DB_PATH", dbfile)
    database._db = None  # orphan-waiver: entry-point reset (tests/test_harness_2500.py:41-49)
    return await database.get_db()


async def _shutdown_349():
    if database._db is not None:
        await database._db.close()
        database._db = None


async def _index_names_349(db) -> set:
    rows = await db.execute_fetchall(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'memories'"
    )
    return {r[0] for r in rows}


async def _legacy_db_with_locked_duplicates_349(monkeypatch, dbfile):
    """A pre-v12 database holding two LOCKED rows with identical
    (agent_id, project_id, channel, content) -- the state the v12 migration cannot
    collapse, because it never deletes a locked row."""
    db = await _boot_349(monkeypatch, dbfile)
    await db.execute("DROP " + "INDEX IF EXISTS idx_memories_dedup_content")
    await db.execute("DELETE FROM schema_version")
    await db.execute("INSERT INTO schema_version (version) VALUES (11)")
    for _ in range(2):
        await db.execute(
            "INSERT INTO memories (agent_id, project_id, channel, content, source, "
            "timestamp, locked) VALUES ('legacy', '', '', ?, '{}', '', 1)",
            (SHARED_349,),
        )
    await db.commit()
    await _shutdown_349()
    return await _boot_349(monkeypatch, dbfile)  # the ladder runs again over that state


@pytest.mark.asyncio
async def test_a_blocked_dedup_index_is_created_once_the_blocker_is_gone_349(tmp_path, monkeypatch):
    saved = database._db
    dbfile = str(tmp_path / "legacy.db")
    try:
        db = await _legacy_db_with_locked_duplicates_349(monkeypatch, dbfile)
        assert "idx_memories_dedup_content" not in await _index_names_349(db), (
            "the fixture no longer reproduces a blocked index"
        )
        stamped = (await db.execute_fetchall("SELECT MAX(version) FROM schema_version"))[0][0]

        # The operator clears the collision the way check_health's duplicate_content
        # repair would: unlock the pair and drop the later row.
        await db.execute("UPDATE memories SET locked = 0 WHERE agent_id = 'legacy'")
        await db.execute(
            "DELETE FROM memories WHERE agent_id = 'legacy' AND id NOT IN "
            "(SELECT MIN(id) FROM memories WHERE agent_id = 'legacy')"
        )
        await db.commit()
        await _shutdown_349()

        db = await _boot_349(monkeypatch, dbfile)
        assert "idx_memories_dedup_content" in await _index_names_349(db), (
            "the dedup index the ladder could not create is still missing after the "
            f"collision was cleared and the server restarted; schema_version={stamped}, "
            f"indexes={sorted(await _index_names_349(db))}"
        )
    finally:
        await _shutdown_349()
        database._db = saved


@pytest.mark.asyncio
async def test_import_is_idempotent_without_the_dedup_index_349(tmp_path, monkeypatch):
    """The import tool is advertised idempotentHint."""
    saved = database._db
    session.reset_pauses_for_tests()
    monkeypatch.setattr(config, "EXPORT_DIR", "")
    try:
        db = await _legacy_db_with_locked_duplicates_349(monkeypatch, str(tmp_path / "legacy.db"))
        assert "idx_memories_dedup_content" not in await _index_names_349(db), "precondition"

        export = tmp_path / "one.jsonl"
        export.write_text(
            json.dumps({"_type": "header", "version": "cpersona-export/1.0"})
            + "\n"
            + json.dumps(
                {
                    "_type": "memory",
                    "agent_id": "importee",
                    "project_id": "",
                    "channel": "",
                    "msg_id": "",
                    "content": "a line imported twice",
                    "source": "{}",
                    "timestamp": "",
                    "metadata": "{}",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        first = await admin.do_import_memories(str(export))
        preview = await admin.do_import_memories(str(export), dry_run=True)
        second = await admin.do_import_memories(str(export))
        rows = await db.execute_fetchall(
            "SELECT COUNT(*) FROM memories WHERE agent_id = 'importee'"
        )
        assert rows[0][0] == 1, (
            f"re-importing the same export duplicated the row (count={rows[0][0]}). "
            f"first={first}, preview={preview}, second={second} -- the preview predicted "
            "a skip the real run did not perform"
        )
    finally:
        await _shutdown_349()
        database._db = saved


@pytest.mark.asyncio
async def test_merge_strategy_skip_without_the_dedup_index_349(tmp_path, monkeypatch):
    saved = database._db
    session.reset_pauses_for_tests()
    try:
        db = await _legacy_db_with_locked_duplicates_349(monkeypatch, str(tmp_path / "legacy.db"))
        assert "idx_memories_dedup_content" not in await _index_names_349(db), "precondition"

        for agent in ("src", "dst"):
            await db.execute(
                "INSERT INTO memories (agent_id, project_id, channel, content, source, "
                "timestamp) VALUES (?, '', '', 'shared line', '{}', '')",
                (agent,),
            )
        await db.commit()

        preview = await admin.do_merge_memories("src", "dst", dry_run=True)
        real = await admin.do_merge_memories("src", "dst")
        rows = await db.execute_fetchall(
            "SELECT COUNT(*) FROM memories WHERE agent_id = 'dst' AND content = 'shared line'"
        )
        assert rows[0][0] == 1, (
            f"strategy='skip' copied a duplicate into the target (count={rows[0][0]}). "
            f"preview={preview}, real={real}"
        )
    finally:
        await _shutdown_349()
        database._db = saved


# ==========================================================================
# bug-350 — two concurrent exports to one path shared a temp file named after the
#           process, publishing a torn, mixed-agent backup under ok:true.
# ==========================================================================
ROWS_350 = 700


@pytest_asyncio.fixture
async def corpus_350():
    session.reset_pauses_for_tests()
    db = await get_db()
    for agent in ("regress.b350.A", "regress.b350.B"):
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    await db.commit()
    for agent in ("regress.b350.A", "regress.b350.B"):
        for i in range(ROWS_350):
            await db.execute(
                "INSERT INTO memories (agent_id, content, timestamp) VALUES (?, ?, ?)",
                (agent, f"{agent} row {i} " + "x" * 80, "2026-01-01T00:00:00Z"),
            )
    await db.commit()
    yield db
    for agent in ("regress.b350.A", "regress.b350.B"):
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    await db.commit()


@pytest.mark.asyncio
async def test_two_concurrent_exports_to_one_path_do_not_corrupt_the_backup_350(
    corpus_350, tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "EXPORT_DIR", "")
    out = str(tmp_path / "backup.jsonl")

    results = await asyncio.gather(
        admin.do_export_memories("regress.b350.A", out),
        admin.do_export_memories("regress.b350.B", out),
        return_exceptions=True,
    )
    raised = [r for r in results if isinstance(r, BaseException)]

    agents = set()
    memory_records = 0
    torn = 0
    header = None
    with open(out, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                torn += 1
                continue
            if record.get("_type") == "header":
                header = record
            elif record.get("_type") == "memory":
                memory_records += 1
                agents.add(record.get("agent_id"))

    observed = (
        f"published file: header={header and {k: header[k] for k in ('agent_id', 'memory_count')}}, "
        f"{memory_records} memory records from agents {sorted(agents)}, {torn} torn line(s); "
        f"call results={results}"
    )
    assert not raised, f"an export call raised: {[repr(r) for r in raised]}; {observed}"
    assert torn == 0, f"published backup has {torn} unparseable line(s); {observed}"
    assert header is not None, f"published backup has no header line; {observed}"
    assert agents == {header["agent_id"]}, (
        f"published backup mixes agents {sorted(agents)} while its header claims "
        f"{header['agent_id']!r}; {observed}"
    )
    assert memory_records == header["memory_count"], (
        f"published backup holds {memory_records} memory records but its header declares "
        f"memory_count={header['memory_count']}; {observed}"
    )


# ==========================================================================
# bug-365 — under a pause, import and merge answered requests that could never have
#           succeeded with a success-shaped skipped response.
# ==========================================================================
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["missing", "outside", "directory", "oversized", "same", "mode", "strategy"]
)
async def test_paused_invalid_requests_return_real_errors_365(tmp_path, monkeypatch, case):
    session.reset_pauses_for_tests()
    root = tmp_path / "exports"
    root.mkdir()
    monkeypatch.setattr(config, "EXPORT_DIR", str(root))
    monkeypatch.setattr(config, "MAX_IMPORT_BYTES", 4)
    large = root / "large.jsonl"
    large.write_text("12345")
    calls = {
        "missing": (admin.do_import_memories, (str(root / "absent.jsonl"),), {}),
        "outside": (admin.do_import_memories, (str(tmp_path / "outside.jsonl"),), {}),
        "directory": (admin.do_import_memories, (str(root),), {}),
        "oversized": (admin.do_import_memories, (str(large),), {}),
        "same": (admin.do_merge_memories, ("same", "same"), {}),
        "mode": (admin.do_merge_memories, ("a", "b"), {"mode": "bogus"}),
        "strategy": (admin.do_merge_memories, ("a", "b"), {"strategy": "bogus"}),
    }
    fn, args, kwargs = calls[case]
    control = await fn(*args, **kwargs)
    assert control["ok"] is False, control
    session.pause_for(session.TRANSPORT_KEY, False, 60)
    try:
        paused = await fn(*args, **kwargs)
        preview = await fn(*args, **kwargs, dry_run=True)
    finally:
        session.reset_pauses_for_tests()
    assert preview == control, (preview, control)
    assert paused == control, {"case": case, "unpaused": control, "paused": paused}


# ==========================================================================
# bug-367 — the by-id write handlers told a caller, in their error strings, whether a
#           row it may not see exists and whether it is locked.
# ==========================================================================
@pytest.mark.asyncio
async def test_foreign_ids_and_lock_states_are_indistinguishable_367(tmp_path):
    session.reset_pauses_for_tests()
    db = await get_db()
    await db.execute("DELETE FROM memories WHERE agent_id = 'b367.alpha'")
    ids = []
    for locked in (0, 1):
        cur = await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp, locked) "
            "VALUES ('b367.alpha', ?, '{}', '2026-01-01', ?)",
            (f"foreign row {locked}", locked),
        )
        ids.append(cur.lastrowid)
    await db.commit()

    path = tmp_path / "acl.json"
    path.write_text(
        json.dumps(
            {"clients": [{"client_id": "B", "token": "probe-token", "grants": {"beta": "read-write"}}]}
        )
    )
    path.chmod(0o600)
    acl.activate(acl.load_config(str(path)))
    token = acl.set_principal(acl.Principal("B"))
    observed = {}
    try:
        for name in ("delete_memory", "update_memory", "lock_memory", "unlock_memory"):
            handler = getattr(admin_handlers, f"do_{name}")

            async def adapter(arguments, _handler=handler):
                return await _handler(**arguments)

            guarded = acl._wrap(name, adapter)
            responses = []
            for memory_id in [*ids, 999999]:
                arguments = {"memory_id": memory_id, "agent_id": "beta"}
                if name == "update_memory":
                    arguments["content"] = "replacement"
                response = await guarded(arguments)
                assert response["ok"] is False, response
                responses.append(re.sub(r"Memory \d+", "Memory <id>", response["error"]))
            observed[name] = responses
        rows = await db.execute_fetchall(
            "SELECT content, locked FROM memories WHERE agent_id = 'b367.alpha' ORDER BY id"
        )
        assert [tuple(row) for row in rows] == [("foreign row 0", 0), ("foreign row 1", 1)]
        assert all(len(set(errors)) == 1 for errors in observed.values()), observed
    finally:
        acl.reset_principal(token)
        acl.activate(None)
        session.reset_pauses_for_tests()
        await db.execute("DELETE FROM memories WHERE agent_id = 'b367.alpha'")
        await db.commit()


@pytest.mark.asyncio
async def test_an_unscoped_caller_still_gets_the_specific_message_367():
    """The ambiguity is owed to a caller that named an agent. An unscoped call has no
    ownership predicate to hide behind, so collapsing it would remove diagnosis without
    closing any boundary."""
    session.reset_pauses_for_tests()
    db = await get_db()
    await db.execute("DELETE FROM memories WHERE agent_id = 'b367.solo'")
    cur = await db.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp, locked) "
        "VALUES ('b367.solo', 'a locked row', '{}', '2026-01-01', 1)"
    )
    locked_id = cur.lastrowid
    await db.commit()
    try:
        assert "locked" in (await admin.do_delete_memory(locked_id))["error"]
        assert "not found" in (await admin.do_delete_memory(999999))["error"]
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = 'b367.solo'")
        await db.commit()


# ==========================================================================
# The third pass (2026-09-07): the checks.py findings. Four of them share one
# shape -- a guard that turned a failure into an empty finding list, so a check
# that could not run answered exactly what a check that ran and found nothing
# answers. The runner already synthesises a crashed-check finding for whatever
# escapes; these tests pin that the failures reach it.
# ==========================================================================
class _RaisingOn:
    """Delegating connection proxy that fails one specific query."""

    def __init__(self, real, needle: str):
        self._real = real
        self._needle = needle
        self.raised = 0

    async def execute_fetchall(self, sql, params=()):
        if self._needle in sql:
            self.raised += 1
            raise sqlite3.OperationalError("database disk image is malformed")
        return await self._real.execute_fetchall(sql, params)

    async def execute(self, sql, params=()):
        if self._needle in sql:
            self.raised += 1
            raise sqlite3.OperationalError("database disk image is malformed")
        return await self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest_asyncio.fixture
async def clean_checks_db():
    session.reset_pauses_for_tests()
    conn = await get_db()
    for table in ("memories", "episodes", "profiles"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    return conn


# --------------------------------------------------------------------------
# bug-354 — a critical check that could not verify reported itself verified.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_failed_embedding_dimension_check_is_reported(clean_checks_db, fake_embedding_client):
    proxy = _RaisingOn(clean_checks_db, "length(embedding) !=")

    issues, summary = await checks.run_health_checks(
        proxy, "", False, checks=["embedding_dimension"]
    )

    assert proxy.raised, "the test did not reach the query it meant to break"
    assert issues, (
        "the dimension count query raised and check_embedding_dimension answered []; "
        f"run_health_checks produced issues={issues!r} summary={summary!r}. The check is "
        "registered critical, so a run that could not verify it must not report what a "
        "verified-healthy run reports"
    )
    assert summary["critical"] or summary["warn"], (
        f"severity summary {summary!r} counts nothing, so checks.health_status returns "
        f"{checks.health_status(summary)!r} for a critical check that never ran"
    )


@pytest.mark.asyncio
async def test_an_unreachable_backend_still_skips_the_dimension_check(clean_checks_db, monkeypatch):
    """The other half of the fix: only the probe keeps its silent skip.

    An unreachable embedding backend is check_embedding_backend's finding. If the
    guard had been removed outright, every health run taken while the backend was
    down would have gained a crashed-check warning for this check as well -- a
    behaviour change dressed as a bug fix.
    """
    class _DeadClient:
        async def embed(self, texts):
            raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(vector, "_embedding_client", _DeadClient())
    issues, summary = await checks.run_health_checks(
        clean_checks_db, "", False, checks=["embedding_dimension"]
    )
    assert issues == [], issues
    assert summary == {"critical": 0, "warn": 0, "info": 0}, summary


# --------------------------------------------------------------------------
# bug-355 — an unreadable schema version read as a current schema.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_an_unreadable_schema_version_is_reported(tmp_path):
    """The report-only maintenance path skips boot migrations, so it can meet a
    database that has no schema_version table at all."""
    path = tmp_path / "no-schema-version.db"
    conn = await aiosqlite.connect(str(path))
    try:
        await conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, content TEXT)")
        await conn.commit()
        with pytest.raises(sqlite3.OperationalError):
            await conn.execute_fetchall("SELECT MAX(version) FROM schema_version")

        issues, summary = await checks.run_health_checks(conn, "", False, checks=["schema_version"])
    finally:
        await conn.close()

    assert issues, (
        "the schema_version query raised 'no such table' and check_schema_version "
        f"returned []; issues={issues!r} summary={summary!r}. A critical check that could "
        "not read its own bookkeeping table is indistinguishable from one that read a "
        "current schema"
    )
    assert checks.health_status(summary) != "healthy", (
        f"health_status({summary!r}) = {checks.health_status(summary)!r}"
    )


# --------------------------------------------------------------------------
# bug-380 — one guard over two counts threw away the count that succeeded.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_failed_metadata_query_reports_the_check_as_crashed(clean_checks_db):
    """A metadata count that raises gives check_crashed with the query's error and
    no invalid_json finding: the check has no guard around its counts, so the
    source count it already took is not reported."""
    db = clean_checks_db
    agent = "b380.agent"
    await db.execute(
        "INSERT INTO memories (agent_id, content, source, metadata, timestamp) "
        "VALUES (?, 'a row', 'not json', '{}', '2026-01-01T00:00:00+00:00')",
        (agent,),
    )
    await db.commit()
    try:
        # Control: the corruption IS detected when both queries succeed.
        found = await checks.check_invalid_json(db, agent, False)
        assert found and found[0]["bad_source"] == 1, found

        proxy = _RaisingOn(db, "json_valid(metadata) = 0")
        issues, summary = await checks.run_health_checks(proxy, agent, False, checks=["invalid_json"])

        assert proxy.raised, "the test did not reach the query it meant to break"
        assert issues, (
            "with one invalid-source row present and the metadata count raising, "
            f"check_invalid_json discarded the count it already had; issues={issues!r} "
            f"summary={summary!r} -- neither the stored corruption nor the query failure "
            "is reported"
        )
        # A guard that swallows the metadata failure and answers with a zeroed
        # source count still returns a non-empty list, but it tells the operator the
        # source column is clean when one row was counted bad.
        understated = [i for i in issues if "bad_source" in i and i["bad_source"] != 1]
        assert not understated, (
            f"the answer reports a source count other than the one row counted: {issues!r}"
        )
        # The check says it could not finish -- with the failing query's error -- so
        # the run cannot read as a verified answer about that row.
        carried = [i for i in issues if i.get("bad_source") == 1]
        crashed = [
            i
            for i in issues
            if i.get("type") == "check_crashed"
            and i.get("check_name") == "invalid_json"
            and "malformed" in i.get("detail", "")
        ]
        assert carried or crashed, (
            "neither the source finding nor the metadata query failure survived into "
            f"the answer: issues={issues!r} summary={summary!r}"
        )
        # The answer is the crash alone: the source count already taken is not
        # carried, and no invalid_json finding is built from a partial count.
        assert crashed, f"the metadata query failure is not reported: issues={issues!r}"
        invalid_json = [i for i in issues if i.get("type") == "invalid_json"]
        assert not carried and not invalid_json, (
            "a failed metadata count produced an invalid_json finding instead of only "
            f"check_crashed: issues={issues!r} summary={summary!r}"
        )
        assert issues == crashed, f"only the crashed-check finding is expected: issues={issues!r}"
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-326 — an absent full-text table read as a build without the command.
#
# The probe's fourth assertion named check_schema_objects as the check that had
# to see the missing table. That check walks sqlite_master for indexes and
# triggers; giving it a virtual table means giving it a table kind whose repair
# is DROP + CREATE + rebuild, which is machinery rather than a fix. It was
# rewritten as the invariant it was protecting: the health run must name the
# absent index, whichever check sees it.
# --------------------------------------------------------------------------
@pytest_asyncio.fixture
async def fts_db():
    db = await get_db()
    await db.execute("DELETE FROM memories")
    await db.commit()
    saved = vector._embedding_client
    vector._embedding_client = None
    yield db
    vector._embedding_client = saved
    # Restore the virtual table whatever the test did: the connection is shared.
    await db.executescript(database.FTS_SQL)
    await db.execute("INSERT INTO memories_fts(memories_fts) VALUES('rebuild')")
    await db.commit()


async def _seed_and_drop_fts(db):
    await db.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp) "
        "VALUES ('b326.agent', 'photosynthesis chloroplast', '{}', '2026-01-01T00:00:00+00:00')"
    )
    await db.commit()
    # SQLite does not remove triggers whose bodies merely reference the table, so
    # dropping the index alone is the state the check has to recognise.
    await db.execute("DROP TABLE memories_fts")
    await db.commit()


@pytest.mark.asyncio
async def test_missing_fts_table_is_reported_as_an_issue(fts_db):
    await _seed_and_drop_fts(fts_db)
    assert checks.FTS_ENABLED is True

    issues = await checks.check_fts_integrity(fts_db, "", fix=False)
    assert issues, "check_fts_integrity reported no issue for an ABSENT memories_fts table"


@pytest.mark.asyncio
async def test_fix_rebuilds_the_missing_fts_table(fts_db):
    await _seed_and_drop_fts(fts_db)

    await checks.check_fts_integrity(fts_db, "", fix=True)
    await fts_db.commit()
    present = await fts_db.execute_fetchall(
        "SELECT name FROM sqlite_master WHERE name = 'memories_fts'"
    )
    assert present, "after check_fts_integrity(fix=True) the memories_fts table is still absent"


@pytest.mark.asyncio
async def test_the_health_run_names_the_absent_fts_table(fts_db):
    await _seed_and_drop_fts(fts_db)

    issues, summary = await checks.run_health_checks(
        fts_db, "", False, checks=["fts_integrity", "schema_objects"]
    )
    assert any(
        i.get("table") == "memories" or i.get("object") == "memories_fts" for i in issues
    ), f"no health check named the absent memories_fts; issues={issues}"
    assert checks.health_status(summary) != "healthy", (
        f"health_status({summary!r}) = {checks.health_status(summary)!r} for a database "
        "whose memories full-text index no longer exists"
    )


@pytest.mark.asyncio
async def test_keyword_recall_does_not_raise_when_fts_table_is_absent(fts_db):
    """The read-path consequence: the keyword channel must degrade to its LIKE
    fallback rather than take the whole recall down with it."""
    await _seed_and_drop_fts(fts_db)

    try:
        rows = await memory_handlers._search_memories_keyword(
            fts_db, "b326.agent", "photosynthesis", 10
        )
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"keyword recall raised {type(exc).__name__}: {exc}")
    assert [r["content"] for r in rows] == ["photosynthesis chloroplast"]


# --------------------------------------------------------------------------
# bug-328 — the short-content repair bound one host parameter per matching row.
#
# The probe carried a second arm that lowered SQLITE_LIMIT_VARIABLE_NUMBER on the
# live connection to 32 and required the repair to fit inside it, i.e. to read the
# limit at run time. No chunked path in this codebase does that -- vector's
# scattered `IN (...)` widths are compile-time constants sized under the 999 floor
# -- so that arm asserted a shape the fix does not take. It is restated below as
# the property that makes the ceiling unreachable: no single statement binds more
# than one chunk's worth.
# --------------------------------------------------------------------------
class _RecordingExecute:
    """Delegating proxy that records the host-parameter count of each statement."""

    def __init__(self, real):
        self._real = real
        self.binds: list[tuple[str, int]] = []
        self.statements: list[tuple[str, int]] = []  # (sql, host-parameter count)

    async def execute(self, sql, params=()):
        self.binds.append((sql.split()[0].upper(), len(params)))
        self.statements.append((sql, len(params)))
        return await self._real.execute(sql, params)

    async def execute_fetchall(self, sql, params=()):
        self.binds.append((sql.split()[0].upper(), len(params)))
        self.statements.append((sql, len(params)))
        return await self._real.execute_fetchall(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.asyncio
async def test_short_content_repair_survives_a_corpus_past_the_variable_ceiling():
    """Every repair row stays short while exceeding the native bind ceiling."""
    session.reset_pauses_for_tests()
    db = await get_db()
    agent = "b328.ceiling"
    ceiling = await db._execute(db._conn.getlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    count = ceiling + 1
    # Decimal content stops being short at 100000 on higher-ceiling SQLite builds.
    # The repair spans this agent's channels; use that axis for dedup uniqueness
    # while keeping every row eligible for the five-character content predicate.
    await db.executemany(
        "INSERT INTO memories (agent_id, channel, content, source, timestamp) "
        "VALUES (?, ?, 'short', '{}', '2026-01-01T00:00:00+00:00')",
        [(agent, str(i)) for i in range(count)],
    )
    await db.commit()
    try:
        seeded, min_length, max_length = (await db.execute_fetchall(
            "SELECT COUNT(*), MIN(LENGTH(TRIM(content))), MAX(LENGTH(TRIM(content))) "
            "FROM memories WHERE agent_id = ?", (agent,),
        ))[0]
        assert seeded == count > ceiling
        assert min_length == max_length == 5
        result = await checks.deep_short_content(db, agent, fix=True)
        await db.commit()
        remaining = (
            await db.execute_fetchall(
                "SELECT COUNT(*) FROM memories WHERE agent_id = ?", (agent,)
            )
        )[0][0]
        assert result["count"] == count, result
        assert result["fixed"] == count, {"result": result, "remaining": remaining}
        assert remaining == 0, {"result": result, "remaining": remaining}
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


@pytest.mark.asyncio
async def test_short_content_repair_never_binds_more_than_a_chunk_per_statement():
    session.reset_pauses_for_tests()
    db = await get_db()
    agent = "b328.chunks"
    # Read through getattr so the assertions below fail on the defect rather than
    # on the constant's absence -- a red that only says "the fix is not applied"
    # measures nothing about the behaviour.
    chunk = getattr(checks, "_SHORT_CONTENT_DELETE_CHUNK", 500)
    count = chunk * 2 + 200
    await db.executemany(
        "INSERT INTO memories (agent_id, content, source, timestamp) "
        "VALUES (?, ?, '{}', '2026-01-01T00:00:00+00:00')",
        [(agent, str(i)) for i in range(count)],
    )
    await db.commit()
    spy = _RecordingExecute(db)
    try:
        result = await checks.deep_short_content(spy, agent, fix=True)
        await db.commit()
        deletes = [n for verb, n in spy.binds if verb == "DELETE"]
        assert deletes, spy.binds
        # The defect itself: one host parameter per matching row, in one statement.
        assert max(deletes) < count, deletes
        assert max(deletes) <= chunk, deletes
        assert sum(deletes) == count, deletes
        assert result["fixed"] == count, result
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-358 — the non-finite scan materialised every stored vector.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [1_000, 4_000])
async def test_nonfinite_scan_must_not_materialize_the_whole_corpus(rows):
    session.reset_pauses_for_tests()
    db = await get_db()
    agent = f"b358.agent{rows}"
    dim = 768  # the shipped width (jina-v5-nano)
    blob = EmbeddingClient.pack_embedding([0.001 * (i % 100) for i in range(dim)])
    corpus_bytes = len(blob) * rows
    await db.executemany(
        "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES (?,?,?,?)",
        [(agent, f"row {i}", "2026-08-01T00:00:00+00:00", blob) for i in range(rows)],
    )
    await db.commit()
    try:
        tracemalloc.start()
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
        issues, _ = await checks.run_health_checks(
            db, agent_id=agent, fix=False, checks=["nonfinite_embedding"]
        )
        peak = tracemalloc.get_traced_memory()[1] - base
        tracemalloc.stop()

        assert issues == [] or issues[0]["count"] == 0, issues
        budget = corpus_bytes // 4
        assert peak < budget, (
            f"{rows} rows x {len(blob)} bytes = {corpus_bytes} stored; peak allocation "
            f"during the check was {peak} ({peak / corpus_bytes:.2f}x the corpus, budget "
            f"{budget}). A paged read stays flat as the corpus grows."
        )
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-377 — calibration staleness decided on a floored day count.
# --------------------------------------------------------------------------
def _write_calibration_sidecar(calibrated_at: str) -> None:
    with open(admin._calibration_sidecar_path(), "w") as fh:
        json.dump(
            {
                "embedding_dim": 8,
                "embedding_model": "bge-m3",
                "global_threshold": 0.5,
                "agent_thresholds": {},
                "global_fused_gate": 0.4,
                "agent_fused_gates": {},
                "fused_gate_signal": "confidence",
                "agent_betas": {},
                "scoring_version": utils.SCORING_VERSION,
                "calibrated_at": calibrated_at,
            },
            fh,
        )


def _calibrated_ago(**kw) -> str:
    import datetime as _dt

    return (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(**kw)).isoformat()


@pytest_asyncio.fixture
async def sidecar_agent(tmp_path, monkeypatch):
    session.reset_pauses_for_tests()
    db = await get_db()
    agent = "b377.agent"
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    await db.commit()
    monkeypatch.setattr(
        admin, "_calibration_sidecar_path",
        lambda: os.path.join(str(tmp_path), "sidecar.calibration.json"),
    )
    yield db, agent
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "age, label",
    [
        ({"days": 90, "seconds": 1}, "one second past the threshold"),
        ({"days": 90, "hours": 23, "minutes": 59}, "the far end of the old blind window"),
        ({"days": 91}, "the control, one whole day older"),
    ],
)
async def test_a_calibration_past_the_threshold_is_stale(
    sidecar_agent, fake_embedding_client, age, label,
):
    db, agent = sidecar_agent
    _write_calibration_sidecar(_calibrated_ago(**age))

    result = await checks.deep_calibration_staleness(db, agent, fix=False)

    assert result["status"] == "stale", (
        f"{label}: got {result!r}. The threshold is "
        f"{checks.CALIBRATION_STALE_DAYS} days, and an age past it is past it whatever "
        "the floored day count says"
    )


@pytest.mark.asyncio
async def test_a_calibration_inside_the_threshold_is_still_ok(sidecar_agent, fake_embedding_client):
    """The other direction: deciding on seconds must not make a fresh sidecar stale."""
    db, agent = sidecar_agent
    _write_calibration_sidecar(_calibrated_ago(days=89, hours=23))

    result = await checks.deep_calibration_staleness(db, agent, fix=False)
    assert result["status"] == "ok", result
    assert result["age_days"] == 89, result  # the report keeps the readable day count


# --------------------------------------------------------------------------
# bug-378 — the SQL detector and the shared verdict disagreed under a second.
# --------------------------------------------------------------------------
@pytest_asyncio.fixture
async def frozen_boundary_db(monkeypatch):
    """The reference instant is frozen only so the row and the boundary are not
    decided by two different readings of the wall clock."""
    session.reset_pauses_for_tests()
    conn = await get_db()
    agent = "b378.agent"
    frozen = datetime.datetime(2026, 6, 1, 0, 0, 0, 100000, tzinfo=datetime.timezone.utc)
    await conn.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    await conn.commit()
    monkeypatch.setattr(
        checks, "future_timestamp_boundary", lambda: utils.future_timestamp_boundary(now=frozen)
    )
    yield conn, agent, frozen
    await conn.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    await conn.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("excess", [0.8, 2])
async def test_a_row_past_the_allowance_is_found_at_either_precision(frozen_boundary_db, excess):
    conn, agent, frozen = frozen_boundary_db
    skew = config.FUTURE_TIMESTAMP_SKEW_SECONDS
    stamp = (frozen + datetime.timedelta(seconds=skew + excess)).isoformat()

    verdict = utils.future_timestamp_issue(stamp, now=frozen)
    assert verdict is not None and verdict["ahead_by_seconds"] > skew, verdict

    await conn.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp) VALUES (?, ?, '{}', ?)",
        (agent, f"ahead by {excess}", stamp),
    )
    await conn.commit()
    issues, _ = await checks.run_health_checks(
        conn, agent_id=agent, fix=False, checks=["future_timestamp"]
    )
    assert issues and issues[0]["type"] == "future_timestamp", (
        f"the shared policy says this row is {verdict['ahead_by_seconds']}s ahead of a "
        f"{skew}s allowance, and the health check found {issues!r} "
        f"(boundary={utils.future_timestamp_boundary(now=frozen)!r}, row={stamp!r})"
    )


@pytest.mark.asyncio
async def test_a_row_inside_the_allowance_is_still_not_flagged(frozen_boundary_db):
    """The boundary itself is accepted -- the precision fix must not move the line."""
    conn, agent, frozen = frozen_boundary_db
    stamp = (frozen + datetime.timedelta(seconds=config.FUTURE_TIMESTAMP_SKEW_SECONDS)).isoformat()
    assert utils.future_timestamp_issue(stamp, now=frozen) is None

    await conn.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp) VALUES (?, ?, '{}', ?)",
        (agent, "exactly at the boundary", stamp),
    )
    await conn.commit()
    issues, _ = await checks.run_health_checks(
        conn, agent_id=agent, fix=False, checks=["future_timestamp"]
    )
    assert issues == [], issues


# --------------------------------------------------------------------------
# bug-379 — a failed re-embed was byte-identical to a repair never attempted.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_failed_reembed_is_visible_in_the_result(clean_checks_db, fake_embedding_client):
    db = clean_checks_db
    agent = "b379.agent"
    assert checks._blobs_are_stored(), "this configuration stores no local blobs"
    await db.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp) "
        "VALUES (?, 'a row with no vector', '{}', '2026-01-01T00:00:00+00:00')",
        (agent,),
    )
    await db.commit()
    try:
        # Control: the same check without fix, i.e. no repair was even attempted.
        reported = await checks.check_null_embedding(db, agent, False)
        assert len(reported) == 1 and reported[0]["type"] == "null_embedding"

        # Now with fix=True, where the embedding succeeds and the guarded UPDATE fails.
        proxy = _RaisingOn(db, "UPDATE memories SET embedding")
        repaired = await checks.check_null_embedding(proxy, agent, True)

        assert proxy.raised, "the test did not reach the UPDATE it meant to break"
        iso = isolation_where(agent_id=agent)
        still_null = (
            await db.execute_fetchall(
                f"SELECT COUNT(*) FROM memories WHERE embedding IS NULL{iso.and_clause}",
                iso.params,
            )
        )[0][0]
        assert still_null == 1, "the repair did not actually fail"
        assert repaired != reported, (
            f"check_null_embedding(fix=True) whose repair WRITE raised returned {repaired!r}, "
            f"byte-for-byte the fix=False result {reported!r}: nothing distinguishes 'the "
            "repair failed' from 'no repair was attempted'"
        )
        assert repaired[0]["re_embedded"] == 0, repaired
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-361 — a repair that raised part way through was committed half done.
#
# The fault is injected with a SQLite trigger that raises ABORT on the SECOND of
# check_invalid_json's two repair statements. ABORT backs out only the statement
# that hit it, so what the first one wrote is still in the transaction that then
# commits -- which is the row state these tests refuse.
# --------------------------------------------------------------------------
_B361_AGENT = "b361.agent"
_B361_TRIGGER = "b361_block_metadata_repair"


async def _b361_row(db):
    rows = await db.execute_fetchall(
        "SELECT source, metadata FROM memories WHERE agent_id = ?", (_B361_AGENT,)
    )
    return rows[0]


@pytest_asyncio.fixture
async def broken_json_row():
    session.reset_pauses_for_tests()
    db = await get_db()
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (_B361_AGENT,))
    await db.execute(
        "INSERT INTO memories (agent_id, content, source, metadata, timestamp, created_at,"
        " locked) VALUES (?, ?, ?, ?, ?, ?, 0)",
        (_B361_AGENT, "a row whose two JSON columns are both invalid", "not json",
         "also not json", "2026-03-01T00:00:00+00:00", "2026-03-01 00:00:00"),
    )
    await db.commit()
    yield db
    await db.execute(f"DROP TRIGGER IF EXISTS {_B361_TRIGGER}")
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (_B361_AGENT,))
    await db.commit()


async def _b361_arm_trigger(db):
    """Fail only the metadata repair — the SECOND statement of the same check."""
    await db.execute(f"DROP TRIGGER IF EXISTS {_B361_TRIGGER}")
    await db.execute(
        f"CREATE TRIGGER {_B361_TRIGGER} BEFORE UPDATE OF metadata ON memories"
        " FOR EACH ROW WHEN NEW.metadata = '{}' AND OLD.agent_id = '" + _B361_AGENT + "'"
        " BEGIN SELECT RAISE(ABORT, 'test: metadata repair refused'); END"
    )
    await db.commit()


@pytest.mark.asyncio
async def test_the_repair_fixes_both_columns_when_nothing_fails(broken_json_row):
    """Control: without the injected fault the check repairs both columns."""
    out = await maintenance_handlers.do_check_health(
        _B361_AGENT, fix=True, checks=["invalid_json"]
    )
    assert out["fixed"] is True, out
    assert await _b361_row(broken_json_row) == ("{}", "{}")


@pytest.mark.asyncio
async def test_a_failed_repair_leaves_no_half_written_row(broken_json_row):
    """`transaction()` documents itself as the rollback boundary for a failed
    multi-statement write. A repair that raised must leave the row as it was --
    and the rest of the run must still commit, which is why this is a savepoint
    and not a re-raise."""
    await _b361_arm_trigger(broken_json_row)

    out = await maintenance_handlers.do_check_health(
        _B361_AGENT, fix=True, checks=["invalid_json"]
    )
    crashed = [i for i in out["issues"] if i.get("type") == "check_crashed"]
    assert crashed, f"the injected fault never fired, so this proves nothing: {out}"

    source, metadata = await _b361_row(broken_json_row)
    assert (source, metadata) == ("not json", "also not json"), (
        f"the row was committed half-repaired: source={source!r} metadata={metadata!r}"
    )


@pytest.mark.asyncio
async def test_the_run_wide_transaction_still_owns_the_end_of_the_run(broken_json_row):
    """The per-check savepoints must not turn one run into per-check commits.

    The run-level savepoint is deliberately never released -- releasing an
    OUTERMOST savepoint commits -- so an exception escaping `transaction()` still
    discards every repair the run made, exactly as it did before the savepoints
    existed.
    """
    db = broken_json_row
    with pytest.raises(RuntimeError):
        async with transaction() as tdb:
            await checks.run_health_checks(
                tdb, agent_id=_B361_AGENT, fix=True, checks=["invalid_json"]
            )
            raise RuntimeError("the caller failed after the repairs")

    source, metadata = await _b361_row(db)
    assert (source, metadata) == ("not json", "also not json"), (
        f"a repair survived a rolled-back transaction: source={source!r} metadata={metadata!r}"
    )


# --------------------------------------------------------------------------
# bug-376 — the classification cap treated an exhaustive scan as truncated.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("offenders, converged", [(3, True), (2, True), (4, False)])
async def test_a_scan_that_returns_exactly_the_cap_is_exhaustive(
    monkeypatch, clean_checks_db, offenders, converged,
):
    """With the cap at three: two and three offenders are both exhaustive scans,
    four is genuinely truncated. Three is the boundary the strict comparison got
    wrong, and it is the one a converged fix run lands on."""
    db = clean_checks_db
    agent = f"b376.agent{offenders}"
    monkeypatch.setattr(checks, "INVALID_SOURCE_CLASSIFY_CAP", 3)
    for i in range(offenders):
        await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp, locked) "
            'VALUES (?, ?, \'"claude-code"\', ?, 0)',
            (agent, f"row {i}", "2026-01-01T00:00:00+00:00"),
        )
    await db.commit()
    try:
        found = await checks.check_invalid_source_type(db, agent, fix=False)
        assert found, "the fixture did not produce an invalid_source_type finding"
        issue = found[0]
        if converged:
            assert "classified" not in issue, issue
            assert issue["repairable"] is not None, issue
        else:
            assert issue["classified"] == 3, issue
            assert issue["repairable"] is None, issue
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-384 — a non-finite row silently removed pairs from the merge candidates.
# --------------------------------------------------------------------------
def _b384_blob(values):
    return struct.pack(f"<{len(values)}f", *values)


@pytest.mark.asyncio
async def test_a_non_finite_stored_blob_is_not_silently_dropped(clean_checks_db):
    db = clean_checks_db
    agent = "b384.agent"
    good = _b384_blob([1.0, 0.0, 0.0, 0.01])
    corrupt = _b384_blob([1.0, 0.0, math.nan, 0.02])  # the same row, one corrupt component
    assert vector.stored_blob_is_finite(corrupt) is False, "test precondition"
    for content, blob in (("the cat sat", good), ("the cat sat.", corrupt)):
        await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp, embedding) "
            "VALUES (?, ?, '{}', '2026-01-01T00:00:00+00:00', ?)",
            (agent, content, blob),
        )
    await db.commit()
    try:
        result = await checks.deep_near_duplicate(db, agent, fix=False)
        assert "skipped" in result, (
            f"a row holds a non-finite embedding and the check returned {result} -- no pair, "
            "no error, and nothing saying it could not compare one. The mixed-width branch "
            "beside it does disclose its own refusal"
        )
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


@pytest.mark.asyncio
async def test_an_infinity_blob_does_not_poison_unrelated_pairs(clean_checks_db):
    """Bound, not reproduction: this one already passed before the fix.

    An infinite component makes the row's norm inf and its unit vector 0/NaN, but
    the finite pair beside it survived -- measured on the shipped code, which is
    what bounds the finding to pairs involving the bad row. It is here so the
    finiteness filter cannot regress the case it was added next to.
    """
    db = clean_checks_db
    agent = "b384.infinity"
    rows = [
        ("the cat sat", _b384_blob([1.0, 0.0, 0.0, 0.01])),
        ("the cat sat.", _b384_blob([1.0, 0.0, 0.0, 0.02])),
        ("unrelated but broken", _b384_blob([math.inf, 0.0, 0.0, 0.0])),
    ]
    for content, blob in rows:
        await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp, embedding) "
            "VALUES (?, ?, '{}', '2026-01-01T00:00:00+00:00', ?)",
            (agent, content, blob),
        )
    await db.commit()
    try:
        result = await checks.deep_near_duplicate(db, agent, fix=False)
        assert result["pairs"] == 1, (
            "the finite near-duplicate pair was lost once a row with an infinite "
            f"component entered the same matrix: {result}"
        )
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


@pytest.mark.asyncio
async def test_a_finite_corpus_still_reports_its_pair_and_says_nothing_extra(clean_checks_db):
    """Control: the filter must not add a refusal note to a corpus that has none."""
    db = clean_checks_db
    agent = "b384.control"
    for content, blob in (
        ("the cat sat", _b384_blob([1.0, 0.0, 0.0, 0.01])),
        ("the cat sat.", _b384_blob([1.0, 0.0, 0.0, 0.02])),
    ):
        await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp, embedding) "
            "VALUES (?, ?, '{}', '2026-01-01T00:00:00+00:00', ?)",
            (agent, content, blob),
        )
    await db.commit()
    try:
        result = await checks.deep_near_duplicate(db, agent, fix=False)
        assert result["pairs"] == 1, result
        assert "skipped" not in result, result
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# ==========================================================================
# The memory_handlers findings.
# ==========================================================================

# --------------------------------------------------------------------------
# bug-403 — `deep` halving the calibrated fused gate was never executed.
#
# The one test that pinned the published claim ran with no global gate and an
# empty per-agent table, so `gate is None` and only the `min_score * 0.5` half
# was exercised. Deleting the line left every calibrated deployment answering
# `deep=true` exactly as it answers a normal recall, with the suite green.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_deep_halves_the_calibrated_fused_gate(monkeypatch, clean_checks_db, fake_embedding_client):
    agent = "b403.agent"
    db = clean_checks_db
    for index in range(40):
        await memory_handlers.do_store(agent, {"content": f"filler row {index} gardening soil"})
    await memory_handlers.do_store(agent, {"content": "quantum tunnelling diodes"})
    try:
        # Read the row's own gate score first, so the gate is placed against a
        # measured value rather than a guessed one.
        baseline = await memory_handlers.do_recall(agent, "quantum diodes tunnelling", limit=10)
        scored = [m for m in baseline["messages"] if m.get("match_reason")]
        assert scored, f"nothing came back scored, so there is no gate score to sit above: {baseline}"
        target = scored[0]
        signal = target["match_reason"]["signal"]
        score = target["match_reason"]["score"]

        # A gate just above the row: refused at deep=false, admitted at deep=true,
        # where the same gate is halved.
        monkeypatch.setattr(config, "FUSED_GATE_ENABLED", True)
        monkeypatch.setattr(memory_handlers.config, "FUSED_GATE_ENABLED", True)
        monkeypatch.setitem(vector._agent_fused_gates, agent, score * 1.2)
        monkeypatch.setattr(vector, "_fused_gate_signal", signal)

        shallow = await memory_handlers.do_recall(agent, "quantum diodes tunnelling", limit=10)
        deep = await memory_handlers.do_recall(agent, "quantum diodes tunnelling", limit=10, deep=True)

        shallow_contents = {m["content"] for m in shallow["messages"]}
        deep_contents = {m["content"] for m in deep["messages"]}
        assert target["content"] not in shallow_contents, (
            f"a gate at {score * 1.2} did not refuse a row scoring {score}: {shallow}"
        )
        assert target["content"] in deep_contents, (
            f"deep=true did not halve the calibrated gate ({score * 1.2} -> {score * 0.6}) for a "
            f"row scoring {score}, so the halving is unobserved on any calibrated install: {deep}"
        )
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-405 — under rank-sum fusion the episode keyword channel never returned a
# row, so the sign it applies to bm25 was unverified. Drop the minus and the
# normaliser scores the worst-matching episode 1.0 and the best 0.0.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_rsf_episode_channel_ranks_the_stronger_bm25_higher(
    monkeypatch, clean_checks_db, fake_embedding_client,
):
    agent = "b405.agent"
    db = clean_checks_db
    monkeypatch.setattr(memory_handlers, "RECALL_MODE", "rsf")
    # The vector channel is switched off for this one, and that is the point: with
    # it on, cosine separates these two episodes by itself (0.79 against 0.29) and
    # the fused order is the same whichever sign the keyword channel applies -- the
    # measurement would pass on the mutant. Verified by mutation both ways.
    monkeypatch.setattr(vector, "_embedding_client", None)
    strong = "photosynthesis photosynthesis photosynthesis in chloroplast membranes"
    weak = "a note that mentions photosynthesis once, mostly about unrelated tooling"
    await memory_handlers.do_archive_episode(agent, [], summary=strong, keywords="photosynthesis")
    await memory_handlers.do_archive_episode(agent, [], summary=weak, keywords="tooling")
    try:
        # Read the fused list before the quality gate: the claim is about the order
        # the channel produces, and gating one of the two rows out would make the
        # comparison unavailable rather than false.
        fused = await memory_handlers._recall_rsf(
            db, agent, "photosynthesis", 10, False, "", set(),
        )
        episodes = [r for r in fused if str(r.get("content", "")).startswith("[Episode]")]
        assert len(episodes) == 2, (
            "the rank-sum episode keyword channel returned fewer than both episodes, so "
            f"the sign it applies to bm25 is still unobserved: {[r.get('content') for r in fused]}"
        )
        assert episodes[0]["content"] == f"[Episode] {strong}", (
            "the weaker lexical match outranked the stronger one, which is what dropping "
            "the negation on bm25 does -- bm25 is better when more negative, so an "
            f"un-negated channel normalises the worst match to 1.0: {[r['content'] for r in episodes]}"
        )
    finally:
        await db.execute("DELETE FROM episodes WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-416 — `_minmax_norm`'s all-None branch, the one the LIKE fallback lands
# on, never executed. It is a crash guard and a scoring decision at once:
# delete it and recall raises out of min(); return 0.0 and every exact
# substring match casts a zero keyword vote and is pushed under the gate.
# --------------------------------------------------------------------------
def test_minmax_norm_gives_an_all_none_channel_a_full_vote():
    assert memory_handlers._minmax_norm({("mem", 1): None, ("mem", 2): None}) == {
        ("mem", 1): 1.0,
        ("mem", 2): 1.0,
    }


@pytest.mark.asyncio
async def test_rsf_like_fallback_still_casts_a_full_keyword_vote(
    monkeypatch, clean_checks_db, fake_embedding_client,
):
    """A two-character term can never match a trigram index, so the FTS query is
    empty and the keyword channel comes back from the LIKE fallback with every
    bm25 None -- the all-None branch, which no test reached at all.

    What this pins is that the branch is reached and the row survives end to end.
    It does NOT pin the 1.0-against-0.0 decision: measured by mutation, a 0.0 vote
    still leaves this row above the adaptive gate on a corpus this small, and a
    corpus tuned until it did not would be pinning the gate's arithmetic rather
    than the normaliser. The scoring half is pinned directly, one test above.
    """
    agent = "b416.agent"
    db = clean_checks_db
    monkeypatch.setattr(memory_handlers, "RECALL_MODE", "rsf")
    await memory_handlers.do_store(agent, {"content": "the release is tagged v9 for the rollout"})
    for index in range(10):
        await memory_handlers.do_store(agent, {"content": f"unrelated filler row {index}"})
    try:
        assert memory_handlers._build_fts_query("v9") == "", (
            "the query no longer forces the LIKE fallback, so this exercises the wrong branch"
        )
        out = await memory_handlers.do_recall(agent, "v9", limit=10)
        contents = [m["content"] for m in out["messages"]]
        assert "the release is tagged v9 for the rollout" in contents, (
            "the exact substring match did not survive the quality gate. The all-None "
            "channel must normalise to a full 1.0 vote, not 0.0, or every LIKE-fallback "
            f"hit is pushed under the gate: {out}"
        )
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-318 — the recall-count read bound one parameter per result id.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_recall_count_read_is_chunked_like_its_sibling():
    """Its width came from the fused result list before truncation, not from the
    caller's limit, while the sibling on the same pass was already chunked."""
    session.reset_pauses_for_tests()
    db = await get_db()
    spy = _RecordingExecute(db)
    results = [{"id": n, "content": f"row {n}"} for n in range(1, 1002)]
    # CONFIDENCE_ENABLED is what populates recall_counts, and it ships false, so the
    # read under test only runs with it on.
    monkeypatch_confidence = memory_handlers.CONFIDENCE_ENABLED
    memory_handlers.CONFIDENCE_ENABLED = True
    try:
        await memory_handlers._apply_recall_scoring(
            spy, "b318.agent", results, False, project_id="", channel="", query="a query",
        )
    finally:
        memory_handlers.CONFIDENCE_ENABLED = monkeypatch_confidence
    widths = [n for sql, n in spy.statements if "recall_count" in sql]
    assert widths, [sql for sql, _ in spy.statements]
    assert max(widths) <= vector._ID_FETCH_CHUNK, (
        f"the recall-count read bound {max(widths)} host parameters for {len(results)} "
        "results; the bound belongs to the pair of reads on this pass, not to how many "
        "rows a caller asked for"
    )
    assert sum(widths) == len(results), (
        f"the chunks do not cover every result id: {widths} for {len(results)} results"
    )


# --------------------------------------------------------------------------
# bug-331 — the get_contents budget counted one field of the item it returns.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_get_contents_budget_counts_the_whole_item(clean_checks_db):
    db = clean_checks_db
    agent = "b331.agent"
    big_source = json.dumps({"type": "User", "id": "u", "name": "n" * 7_800})
    refs = []
    for index in range(20):
        cur = await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) "
            "VALUES (?, ?, ?, '2026-01-01T00:00:00+00:00')",
            (agent, f"tiny {index}", big_source),
        )
        refs.append(f"mem:{cur.lastrowid}")
    await db.commit()
    try:
        out = await memory_handlers.do_get_contents(agent, refs)
        size = len(json.dumps(out["items"], ensure_ascii=False))
        assert size <= memory_handlers.GET_CONTENTS_MAX_CHARS * 1.1, (
            f"the response carried {size} characters against a "
            f"{memory_handlers.GET_CONTENTS_MAX_CHARS}-character budget, because only "
            "`content` was charged while `source` rode outside the cap entirely"
        )
        assert out.get("deferred"), (
            f"the budget never fired, so the rest of the batch was served rather than "
            f"deferred: {out.get('count')} items, deferred={out.get('deferred')}"
        )
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-332 — a failed remote index push was reported only at debug level.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_store_remote_index_failure_is_visible(monkeypatch, fake_embedding_client, caplog):
    calls = []

    async def unavailable_index(request):
        calls.append(str(request.url))
        return httpx.Response(500, request=request)

    monkeypatch.setattr(memory_handlers, "VECTOR_SEARCH_MODE", "remote")
    monkeypatch.setattr(memory_handlers, "STORE_BLOB", True)
    monkeypatch.setattr(fake_embedding_client, "_http_url", "http://b332.invalid/embed")
    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable_index)) as http:
        monkeypatch.setattr(fake_embedding_client, "_client", http)
        with caplog.at_level(logging.DEBUG, logger=memory_handlers.__name__):
            result = await memory_handlers.do_store(
                "b332.agent", {"content": "embedded locally, remote index unavailable"}
            )
    records = [r for r in caplog.records if r.name == memory_handlers.__name__]
    warnings = [r.getMessage() for r in records if r.levelno >= logging.WARNING]
    assert result["ok"] and result["result"] == "stored"
    assert calls == ["http://b332.invalid/index"]
    assert warnings, (
        "the row is in the database and not in the index, and `embedded` is the OR of "
        "the two surfaces so it says nothing about the shortfall. Non-fatal is not the "
        f"same as unreported: {[(r.levelname, r.getMessage()) for r in records]}"
    )


# --------------------------------------------------------------------------
# bug-335 — the injected profile row set the autocut gap it was measured against.
# --------------------------------------------------------------------------
def test_autocut_does_not_cut_every_memory_for_the_profile_row():
    """The profile carries no cosine, so under confidence it takes the strictly
    higher time-decay-only branch and sorts above every real hit. The step down to
    the first memory is then the largest gap in the list."""
    rows = [
        {"id": -1, "content": "[Profile] the user prefers Japanese", "_confidence_score": 0.8385},
        {"id": 11, "content": "memory one", "_confidence_score": 0.52},
        {"id": 12, "content": "memory two", "_confidence_score": 0.48},
        {"id": 13, "content": "memory three", "_confidence_score": 0.45},
    ]
    cut = memory_handlers._autocut(list(rows))
    assert [r["content"] for r in cut] != ["[Profile] the user prefers Japanese"], (
        "autocut returned the profile row alone: the gap it measured was between a "
        "row scored on one branch and rows scored on another"
    )
    assert cut == rows, cut


def test_autocut_still_cuts_a_real_gap_with_a_profile_row_present():
    """The other direction: excluding the sentinel from the measurement must not
    disable the cut for the rows that ARE comparable."""
    rows = [
        {"id": -1, "content": "[Profile] the user prefers Japanese", "_confidence_score": 0.83},
        {"id": 11, "content": "memory one", "_confidence_score": 0.80},
        {"id": 12, "content": "memory two", "_confidence_score": 0.78},
        {"id": 13, "content": "memory three", "_confidence_score": 0.10},
    ]
    cut = memory_handlers._autocut(list(rows))
    contents = [r["content"] for r in cut]
    assert "memory three" not in contents, contents
    assert "[Profile] the user prefers Japanese" in contents, (
        "the profile row is not a retrieval result and is not what the cut is about; "
        f"it must survive wherever the cut lands: {contents}"
    )


# --------------------------------------------------------------------------
# bug-336 / bug-317 — the source_id filter folded ASCII case, so a recall scoped
# to one principal returned another's rows; the contiguous index resolved the
# same axis case-sensitively, so the two arms disagreed and the SQL side was the
# permissive one.
# --------------------------------------------------------------------------
_B336_ALICE = "discord:Alice"
_B336_BOB = "discord:alice"


@pytest_asyncio.fixture
async def two_principals(clean_checks_db):
    db = clean_checks_db
    agent = "b336.agent"
    for uid, content in ((_B336_ALICE, "alpha secret plan Alice"), (_B336_BOB, "beta secret plan bob")):
        await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) VALUES (?, ?, ?, ?)",
            (agent, content, json.dumps({"type": "User", "id": uid}), "2026-01-01T00:00:00+00:00"),
        )
    await db.commit()
    yield db, agent
    await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["secret", ""])
async def test_source_id_filter_is_case_sensitive(two_principals, query):
    """Both arms that carry the clause: the keyword search and the empty-query
    recency read. `source_id` is published as a per-user restriction, so two
    principals differing only in ASCII case must not see each other's rows."""
    db, agent = two_principals
    rows = await memory_handlers._search_memories_keyword(
        db, agent, query, 10, source_id=_B336_ALICE
    )
    assert [r["content"] for r in rows] == ["alpha secret plan Alice"], (
        f"the {_B336_ALICE} filter also returned {_B336_BOB}'s row: "
        f"{[r['content'] for r in rows]}"
    )


@pytest.mark.asyncio
async def test_the_shared_source_predicate_is_case_sensitive(two_principals):
    """The predicate itself, through the helper every arm now builds it with."""
    db, agent = two_principals
    src = source_id_where(_B336_ALICE)
    rows = await db.execute_fetchall(
        f"SELECT content FROM memories WHERE agent_id = ?{src.and_clause} ORDER BY id",
        (agent, *src.params),
    )
    assert [r[0] for r in rows] == ["alpha secret plan Alice"], (
        f"the shared predicate matched both spellings: {[r[0] for r in rows]}"
    )


@pytest.mark.asyncio
async def test_a_source_id_with_like_wildcards_is_still_matched_literally(clean_checks_db):
    """The old predicate escaped `%` and `_`; equality needs no escaping, and the
    literal match must survive the change of operator."""
    db = clean_checks_db
    agent = "b336.wildcards"
    for uid, content in (("discord:100%_x", "the literal one"), ("discord:100AB", "the wildcard bait")):
        await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) VALUES (?, ?, ?, ?)",
            (agent, content, json.dumps({"type": "User", "id": uid}), "2026-01-01T00:00:00+00:00"),
        )
    await db.commit()
    try:
        rows = await memory_handlers._search_memories_keyword(
            db, agent, "", 10, source_id="discord:100%_x"
        )
        assert [r["content"] for r in rows] == ["the literal one"], [r["content"] for r in rows]
    finally:
        await db.execute("DELETE FROM memories WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-369 — the episode span was the lexical min and max of the raw stamps.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_episode_span_is_chosen_by_instant_not_byte_order(clean_checks_db, fake_embedding_client):
    db = clean_checks_db
    agent = "b369.agent"
    # The first entry is an hour EARLIER, written in a different offset, so its
    # byte sequence sorts above the later one.
    history = [
        {"role": "user", "content": "first", "timestamp": "2026-03-01T10:00:00+09:00"},
        {"role": "assistant", "content": "second", "timestamp": "2026-03-01T02:00:00+00:00"},
    ]
    await memory_handlers.do_archive_episode(agent, history, summary="a session")
    try:
        rows = await db.execute_fetchall(
            "SELECT start_time, end_time FROM episodes WHERE agent_id = ?", (agent,)
        )
        start, end = rows[0]
        assert _parse_ts(start) < _parse_ts(end), (
            f"the stored span starts after it ends: start={start!r} end={end!r}. Byte "
            "order equals chronological order only while every stamp carries the same "
            "offset, and this value is written into the row and never recomputed"
        )
        assert start == "2026-03-01T10:00:00+09:00", start  # the ORIGINAL string, not a rewrite
    finally:
        await db.execute("DELETE FROM episodes WHERE agent_id = ?", (agent,))
        await db.commit()


@pytest.mark.asyncio
async def test_a_same_offset_history_is_the_control(clean_checks_db, fake_embedding_client):
    db = clean_checks_db
    agent = "b369.control"
    history = [
        {"role": "user", "content": "first", "timestamp": "2026-03-01T01:00:00+00:00"},
        {"role": "assistant", "content": "second", "timestamp": "2026-03-01T02:00:00+00:00"},
    ]
    await memory_handlers.do_archive_episode(agent, history, summary="a session")
    try:
        rows = await db.execute_fetchall(
            "SELECT start_time, end_time FROM episodes WHERE agent_id = ?", (agent,)
        )
        assert tuple(rows[0]) == ("2026-03-01T01:00:00+00:00", "2026-03-01T02:00:00+00:00"), rows[0]
    finally:
        await db.execute("DELETE FROM episodes WHERE agent_id = ?", (agent,))
        await db.commit()


# --------------------------------------------------------------------------
# bug-370 — the malformed-entry report said "merged" for entries that were dropped.
#
# The probe asserted the other resolution: that such an entry BE merged. That
# would mean inventing content for an entry that carries none, so what was wrong
# is the report, and the tests below pin the report against what happened.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry, fields",
    [
        ({"role": "user", "content": 12345, "name": "alice"}, ["content"]),
        ("just a string", ["<entry>"]),
    ],
)
async def test_an_entry_with_no_usable_content_is_reported_as_dropped(
    clean_checks_db, fake_embedding_client, entry, fields,
):
    out = await memory_handlers.do_recall_with_context(
        "b370.agent", "anything", external_context=[entry], limit=5
    )
    report = out.get("context_field_issues")
    assert report is not None, f"warn mode did not report the malformed entry: {out}"
    assert report["entries"] == [{"index": 0, "fields": fields}], report
    merged = [m for m in out["messages"] if m.get("context_type") == "conversation"]
    assert merged == [], merged
    assert "dropped" in report["note"], (
        f"the entry reached neither messages nor the exclusion list, and the report "
        f"still says it was merged: {report}"
    )


@pytest.mark.asyncio
async def test_an_entry_with_bad_metadata_is_still_reported_as_merged(
    clean_checks_db, fake_embedding_client,
):
    """Control: the case the original note was true for."""
    out = await memory_handlers.do_recall_with_context(
        "b370.agent",
        "anything",
        external_context=[{"role": "user", "content": "the deploy is approved", "name": 12345}],
        limit=5,
    )
    report = out["context_field_issues"]
    assert report["entries"] == [{"index": 0, "fields": ["name"]}], report
    assert "merged without them" in report["note"], report
    merged = [m["content"] for m in out["messages"] if m.get("context_type") == "conversation"]
    assert merged == ["the deploy is approved"], out


# --------------------------------------------------------------------------
# bug-394 — the episode-session boundary was chosen by byte order over a TEXT
# column, so a row spelling the separator differently won whatever instant it
# named. Every row this server writes uses a space; import and merge write the
# record's own value with no format validation, and 'T' sorts above ' '.
#
# The registry entry deferred this as a scoring change. Re-judged per finding:
# datetime() answers the same normalised form for both spellings, so on a corpus
# whose rows already agree the boundary is unchanged -- the ordering only moves
# where it was already wrong. The import-seam validation named as the other half
# is a decision about what an import may carry and is not made here.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_episode_boundary_is_chosen_by_instant_not_separator(clean_checks_db):
    db = clean_checks_db
    agent = "b394.agent"
    # Same date; the earlier instant is the one whose bytes sort higher.
    rows = [("2026-09-06 10:00:00", "the later session"), ("2026-09-06T09:00:00", "an imported row")]
    for created_at, summary in rows:
        await db.execute(
            "INSERT INTO episodes (agent_id, summary, created_at) VALUES (?, ?, ?)",
            (agent, summary, created_at),
        )
    await db.commit()
    try:
        boundary = await memory_handlers._get_episode_boundary_ts(db, agent)
        assert boundary == _parse_ts("2026-09-06 10:00:00"), (
            f"the boundary is {boundary}, the EARLIER of the two rows. It was chosen by "
            "byte order over a TEXT column, where 'T' sorts above ' ' at column 10, so "
            "one imported row moved which memories count as this session"
        )
    finally:
        await db.execute("DELETE FROM episodes WHERE agent_id = ?", (agent,))
        await db.commit()


@pytest.mark.asyncio
async def test_a_uniformly_spelled_corpus_gets_the_same_boundary(clean_checks_db):
    """The no-change half: every row this server writes carries the space form, and
    for those the answer is what it always was."""
    db = clean_checks_db
    agent = "b394.control"
    for created_at in ("2026-09-06 09:00:00", "2026-09-06 10:00:00", "2026-09-05 23:00:00"):
        await db.execute(
            "INSERT INTO episodes (agent_id, summary, created_at) VALUES (?, 's', ?)",
            (agent, created_at),
        )
    await db.commit()
    try:
        boundary = await memory_handlers._get_episode_boundary_ts(db, agent)
        assert boundary == _parse_ts("2026-09-06 10:00:00"), boundary
    finally:
        await db.execute("DELETE FROM episodes WHERE agent_id = ?", (agent,))
        await db.commit()


# ==========================================================================
# The server.py pass (2026-09-07). Ten findings on the one module that is both
# the tool surface and the startup wiring, so the sections below split into the
# descriptions a caller reads and the lines nothing observed.
#
# Four arrived with probes that assumed a shape the fix could not take and were
# rewritten as invariants first; each says so where it sits.
# ==========================================================================


# --------------------------------------------------------------------------
# bug-362 / bug-364 — two numbers typed into a tool description beside the
# registry that already renders others: a per-run bound an order of magnitude
# off the enforced cap, and an option list naming six of eight registered
# checks. Both are pinned against their source rather than against a literal,
# so the next check to be registered cannot ship undiscoverable.
# --------------------------------------------------------------------------
def _tool(name):
    return next(t for t in server.registry._tools if t.name == name)


def test_the_advertised_repair_bound_is_the_enforced_one():
    described = _tool("check_health").description
    assert f"classifies at most {checks.INVALID_SOURCE_CLASSIFY_CAP} rows" in described, described
    assert "classifies at most 1000 rows" not in described


def test_the_deep_check_option_list_is_the_registry():
    spec = _tool("deep_check").inputSchema["properties"]["checks"]["description"]
    for name in checks.DEEP_CHECK_NAMES:
        assert name in spec, (name, spec)
    # And the sentence names no check that is not registered — the direction a
    # hand-typed list fails in second, once a check is renamed rather than added.
    advertised = {n.strip() for n in spec.split("Options:", 1)[1].split(",")}
    assert advertised == set(checks.DEEP_CHECK_NAMES), advertised ^ set(checks.DEEP_CHECK_NAMES)


# --------------------------------------------------------------------------
# bug-363 — check_health's description promises that every response echoes the
# checks it ran, and the rejection built for an unknown name was the one path
# without the field. A caller following the contract either raised on the
# missing key or recorded an empty run, which is what a legitimately empty
# subset also looks like.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_rejected_check_name_still_says_what_ran(clean_checks_db):
    rejected = await maintenance_handlers.do_check_health(checks=["empty_contnet"])
    assert rejected["ok"] is False
    assert rejected["unknown_checks"] == ["empty_contnet"]
    assert rejected["checks_run"] == [], rejected
    accepted = await maintenance_handlers.do_check_health(checks=["empty_content"])
    assert accepted["checks_run"] == ["empty_content"], accepted


# --------------------------------------------------------------------------
# bug-371 — the boot notice and the maintenance finding for "no local vectors"
# both stated the risk as a remote /search outage, without asking whether the
# remote arm was armed at all. With no endpoint configured — the shape an
# api-mode embedding configuration leaves — there is no arm to lose: no row
# holds a vector anywhere, permanently rather than during a fault.
#
# The probe asserted that the finding escalate above `info`. That would move a
# static per-kind severity and with it the checkup gate's exit code on a
# deployment that boots today, so it was rewritten as the invariant the surface
# actually owes: say which arm is missing. The second half is the setting that
# produced the state — read unvalidated, it had a third spelling neither
# consumer recognises (the class of bug-321, on the setting beside it).
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_no_fallback_finding_names_the_arm_that_is_missing(
    clean_checks_db, fake_embedding_client, monkeypatch
):
    assert fake_embedding_client._http_url in (None, ""), fake_embedding_client._http_url
    for module in (memory_handlers, checks):
        monkeypatch.setattr(module, "VECTOR_SEARCH_MODE", "remote")
        monkeypatch.setattr(module, "STORE_BLOB", False)
    await memory_handlers.do_store("b371.agent", {"content": "the migration plan was approved"})

    issues = await checks.check_vector_fallback_config(clean_checks_db)
    assert len(issues) == 1, issues
    hint = issues[0]["hint"]
    assert "no remote /search endpoint is configured" in hint, hint
    assert "not during an outage" in hint, hint


@pytest.mark.asyncio
async def test_an_armed_remote_still_reads_as_an_outage_risk(
    clean_checks_db, fake_embedding_client, monkeypatch
):
    """The control: with the endpoint present the original sentence is the true one."""
    monkeypatch.setattr(fake_embedding_client, "_http_url", "http://embed.test/embed", raising=False)
    for module in (memory_handlers, checks):
        monkeypatch.setattr(module, "VECTOR_SEARCH_MODE", "remote")
        monkeypatch.setattr(module, "STORE_BLOB", False)
    await memory_handlers.do_store("b371.armed", {"content": "a row with a remote index"})

    issues = await checks.check_vector_fallback_config(clean_checks_db)
    assert len(issues) == 1, issues
    assert "a remote /search outage" in issues[0]["hint"], issues[0]["hint"]


def test_the_vector_search_mode_is_one_of_the_two_its_consumers_test_for():
    """The remote push tests `== "remote"` exactly and the local write gate tests
    `== "local"` exactly, so any third spelling stores no local BLOB and takes no
    remote push either. Read in a subprocess: the setting resolves at import."""
    read = "import cpersona.config as c; print(c.VECTOR_SEARCH_MODE)"
    for spelling, expected in (
        ("Remote", "remote"),
        (" remote ", "remote"),
        ("LOCAL", "local"),
        ("remoote", "local"),  # unreadable falls back to the documented default
        ("", "local"),
    ):
        env = dict(os.environ, CPERSONA_VECTOR_SEARCH_MODE=spelling)
        out = subprocess.run(
            [sys.executable, "-c", read], env=env, capture_output=True, text=True, check=True
        ).stdout.strip()
        assert out == expected, (spelling, out)


# --------------------------------------------------------------------------
# bug-387 / bug-398 — two published input schemas refused the shapes their own
# descriptions promise the seam folds. The SDK validates arguments against
# inputSchema before dispatch, so in both cases the documented behaviour was
# unreachable over MCP while the handler behind it worked: recall_with_context's
# fail-soft reading of a non-string field (and with it the `warn` default and
# the `off` setting of CPERSONA_EXTERNAL_CONTEXT_MODE), and store's folding of a
# bare role word or a null source. bug-398 is the defect bug-233 removed from
# the child field, still standing on the parent.
#
# Both admit shapes that are refused today and refuse nothing that works, so the
# widening restores documented behaviour without moving any caller already served.
# --------------------------------------------------------------------------
def test_the_recall_boundary_admits_what_the_handler_reads_as_absent():
    jsonschema = pytest.importorskip("jsonschema")
    assert config.EXTERNAL_CONTEXT_MODE == "warn", config.EXTERNAL_CONTEXT_MODE
    call = {
        "agent_id": "b387.agent",
        "query": "the migration plan",
        "external_context": [
            {"role": "user", "content": "when was it approved", "timestamp": 1735689600}
        ],
    }
    jsonschema.validate(instance=call, schema=_tool("recall_with_context").inputSchema)


@pytest.mark.asyncio
async def test_the_reported_entry_is_still_merged(clean_checks_db):
    out = await memory_handlers.do_recall_with_context(
        "b387.agent",
        "the migration plan",
        external_context=[
            {"role": "user", "content": "when was it approved", "timestamp": 1735689600}
        ],
    )
    assert "messages" in out, out  # bug-232: a failing recall still carries messages
    issues = out.get("context_field_issues")
    assert issues and issues["entries"] == [{"index": 0, "fields": ["timestamp"]}], out


def test_the_store_boundary_admits_the_source_shapes_the_seam_folds():
    jsonschema = pytest.importorskip("jsonschema")
    schema = _tool("store").inputSchema
    for source in ("user", "assistant", None, {"type": "user", "id": "u1"}, {}):
        jsonschema.validate(
            instance={"agent_id": "a", "message": {"content": "hi", "source": source}},
            schema=schema,
        )
    # A shape outside the documented set still fails the declaration it belongs to.
    with pytest.raises(jsonschema.exceptions.ValidationError):
        jsonschema.validate(
            instance={"agent_id": "a", "message": {"content": "hi", "source": 7}},
            schema=schema,
        )


# --------------------------------------------------------------------------
# bug-391 — get_session_findings told a caller that a finding's `kind` is the
# registry name check_health(checks=[kind]) re-runs, and offered an escalation
# tier as the example. The tiers this seam mints are not registry names and
# check_health refuses every name outside the registry, so the one documented
# follow-up errored on exactly the findings an operator most wants to re-check.
#
# The probe asserted that every kind re-run. Making the tiers re-runnable would
# widen what the `checks` argument admits; carrying a second name would add a
# key to a documented response. The name that re-runs already ships on every
# finding as `check`, so the description is what was wrong.
# --------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_every_delivered_finding_carries_a_name_check_health_accepts(clean_checks_db):
    await memory_handlers.do_store("b391.agent", {"content": "a memory with no embedding client"})
    pulled = await maintenance_handlers.do_get_session_findings()
    assert pulled["findings"], pulled

    refused = {}
    for finding in pulled["findings"]:
        assert "check" in finding, finding
        result = await maintenance_handlers.do_check_health(checks=[finding["check"]])
        if not result.get("ok", True) or result.get("unknown_checks"):
            refused[finding["kind"]] = (finding["check"], result.get("error"))
    assert refused == {}, refused

    kinds = {f["kind"] for f in pulled["findings"]}
    tiers = sorted(kinds - set(checks.HEALTH_CHECK_NAMES))
    assert tiers, f"vacuous — no escalation tier was delivered: {sorted(kinds)}"
    described = _tool("get_session_findings").description
    assert "check_health(checks=[kind])" not in described, tiers
    assert "check_health(checks=[kind])" not in (findings_module.__doc__ or "")


# --------------------------------------------------------------------------
# bug-407 / bug-408 / bug-409 — three production wiring lines that no assertion
# could observe. Each is the only place its feature is turned on, and each stays
# green when deleted: the pairwise fail-closed switch (only the class consuming
# it was tested), the alias ledger activation (the per-subject tests activate it
# themselves), and the operating context's Soft layer (the suite pins the sidecar
# off before any import, so the registry is always built with instructions=None).
#
# bug-408's entry also asks for a startup invariant refusing to serve when
# per-subject clients are configured with no ledger active. That adds a refusal
# to a configuration that boots today, which a fix release does not get to do;
# what closes the measured gap — deleting the block leaves the suite green — is
# the observation below.
# --------------------------------------------------------------------------
def _oauth_on(monkeypatch):
    monkeypatch.setattr(config, "OAUTH_RESOURCE", "https://memory.example.test/mcp")
    monkeypatch.setattr(config, "OAUTH_AUTHORIZATION_SERVERS", "https://issuer.example.test")
    monkeypatch.setattr(config, "OAUTH_SCOPES", "")
    monkeypatch.setattr(config, "OAUTH_JWKS_URI", "")


def _acl_config_file(tmp_path, clients):
    path = tmp_path / "acl.json"
    path.write_text(json.dumps({"clients": clients}), encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.mark.parametrize(
    "clients, expected",
    [
        ([{"client_id": "idp", "token": None, "grants": {"*": "read"}, "per_subject": True}], True),
        ([{"client_id": "a", "token": "t", "grants": {"*": "read"}}], False),
    ],
    ids=["per-subject", "static-token"],
)
def test_the_pairwise_switch_is_derived_from_the_acl(monkeypatch, tmp_path, clients, expected):
    _oauth_on(monkeypatch)
    acl_config = acl.load_config(str(_acl_config_file(tmp_path, clients)))
    verifier = server._oauth_verifier(server._oauth_discovery(), acl_config)
    assert verifier is not None
    assert verifier._require_public_subject is expected, (clients, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "clients, ledger_expected",
    [
        ([{"client_id": "idp", "token": None, "grants": {"*": "read-write"}, "per_subject": True}], True),
        ([{"client_id": "a", "token": "t", "grants": {"*": "read"}}], False),
    ],
    ids=["per-subject", "static-token"],
)
async def test_startup_activates_the_alias_ledger_for_a_per_subject_acl(
    monkeypatch, tmp_path, clients, ledger_expected
):
    """Drive main() through startup and stop before it serves: a transport that
    raises in place of serving stops it after the wiring block, which is the window
    this needs. (An unknown transport name used to be that vehicle; it is now
    refused before startup begins.)"""
    previous_config, previous_ledger = acl.active_config(), acl.active_ledger()
    acl.activate(None)
    acl.activate_ledger(None)
    # main() installs a MemoryTaskQueue and only stops it on the way out; without
    # this the started queue outlives the test, and a later test that reads
    # tasks._task_queue without setting it (blocks.building_enabled, for one) sees
    # a queue it never set up.
    monkeypatch.setattr(tasks, "_task_queue", None)
    try:
        monkeypatch.setenv("CPERSONA_ACL_FILE", str(_acl_config_file(tmp_path, clients)))
        monkeypatch.setenv("CPERSONA_ALIAS_LEDGER_PATH", str(tmp_path / "alias_ledger.json"))
        monkeypatch.setenv("CPERSONA_TRANSPORT", "streamable-http")
        monkeypatch.setenv("CPERSONA_AUTH_TOKEN", "t")
        monkeypatch.setattr(server, "install_mgp_validation_filter", lambda: None)

        async def _noop():
            pass

        async def _stop_instead_of_serving():
            raise ValueError("Unknown transport: stopped in place of serving")

        monkeypatch.setattr(server, "_run_http_server", _stop_instead_of_serving)

        monkeypatch.setattr(server, "init_db", _noop)
        monkeypatch.setattr(server, "close_db", _noop)
        with pytest.raises(ValueError, match="Unknown transport"):
            await server.main()

        assert (acl.active_ledger() is not None) is ledger_expected, acl.active_ledger()
    finally:
        acl.activate(previous_config)
        acl.activate_ledger(previous_ledger)


@pytest.mark.parametrize(
    "enabled, expect_text",
    [("on", True), ("off", False)],
    ids=["sidecar-on", "kill-switch"],
)
def test_a_populated_sidecar_reaches_the_initialize_response(tmp_path, enabled, expect_text):
    """tests/conftest.py pins the sidecar off before any import, so server.registry is
    built with instructions=None in every run of this suite and nothing in it can see
    the keyword. Read the registry in a subprocess, where the sidecar is on."""
    sidecar = tmp_path / "operating-context.toml"
    sidecar.write_text(
        '\nversion = 1\ncontext_revision = "2026-07-18.1"\n\n'
        '[instructions]\nsummary = """\nCPersona operating context (rev 2026-07-18.1).\n"""\n\n'
        '[registry]\nproject_ids = ["", "acme-app"]\nenforce = "warn"\n',
        encoding="utf-8",
    )
    read = (
        "import cpersona.server as s; "
        "print((s.registry.server.create_initialization_options().instructions or '').strip() "
        "or 'NONE')"
    )
    env = dict(
        os.environ,
        CPERSONA_OPERATING_CONTEXT=enabled,
        CPERSONA_OPERATING_CONTEXT_PATH=str(sidecar),
        CPERSONA_DB_PATH=str(tmp_path / "b409.db"),
        CPERSONA_EMBEDDING_MODE="none",
    )
    out = subprocess.run(
        [sys.executable, "-c", read], env=env, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert ("rev 2026-07-18.1" in out) is expect_text, out


# ---------------------------------------------------------------------------
# bug-425: the sanitiser existed and one line went around it.
#
# `embed_with_outcome` logged the raw exception and only then built the safe
# evidence for the caller. httpx puts the request URL inside its own message,
# so an endpoint configured with credentials in the userinfo or the query
# string was clean in the returned error and verbatim in the log — the copy an
# operator ships to a log collector.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_embed_keeps_endpoint_credentials_out_of_the_log(caplog):
    def handler(request):
        return httpx.Response(500, text="boom")

    client = EmbeddingClient(
        mode="api",
        api_url="https://user:s3cretpw@api.example/v1/embeddings?key=qsecret",
        api_key="k",
        model="m",
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    with caplog.at_level(logging.WARNING):
        vectors, outcome = await client.embed_with_outcome(["x"])

    assert vectors is None and outcome.attempted and not outcome.ok
    # The returned value was already sanitised before this fix; it is the control
    # that says the sanitiser works, so a log assertion that passed because the
    # whole line vanished would not look the same as this.
    assert "s3cretpw" not in outcome.error and "qsecret" not in outcome.error, outcome.error
    assert "POST" in outcome.error and "api.example" in outcome.error, outcome.error
    assert "s3cretpw" not in caplog.text and "qsecret" not in caplog.text, caplog.text
    assert "Embedding request failed" in caplog.text, "the failure stopped being reported at all"


# ==========================================================================
# bug-337 — the purge walked the database, the calibration sidecar and the
# remote namespace, but not the contiguous index, so the embeddings and the
# agent / source identifiers of everything it deleted stayed on disk under a
# tool whose contract is that all of the agent's data is gone. Nothing in the
# running server rebuilds that file, so the residue outlived the delete.
# ==========================================================================
AGENT_337 = "probe-c49-tenant"
OTHER_337 = "probe-c49-keeper"


def _vec_337(seed: int, dim: int = 8) -> bytes:
    return np.random.default_rng(seed).standard_normal(dim).astype(np.float32).tobytes()


@pytest_asyncio.fixture
async def clean_337():
    conn = await get_db()

    async def _wipe():
        await conn.execute("DELETE FROM memories WHERE agent_id IN (?, ?)", (AGENT_337, OTHER_337))
        await conn.commit()
        for table in vector_index.INDEXED_TABLES:
            path = vector_index.index_path(table)
            if os.path.exists(path):
                os.unlink(path)

    await _wipe()
    yield conn
    await _wipe()


async def _insert_337(db, agent, seed, source_id):
    await db.execute(
        "INSERT INTO memories (agent_id, project_id, channel, content, source, timestamp,"
        " created_at, embedding) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            agent,
            "probe-c49-project",
            "probe-c49-channel",
            f"secret content {seed}",
            json.dumps({"type": "User", "id": source_id}),
            "2026-03-01T00:00:00+00:00",
            "2026-03-01 00:00:0%d" % seed,
            _vec_337(seed),
        ),
    )


@pytest.mark.asyncio
async def test_delete_agent_data_leaves_no_identifiers_in_the_local_index(clean_337):
    for seed, src in ((1, "discord:Alice"), (2, "discord:Bob")):
        await _insert_337(clean_337, AGENT_337, seed, src)
    await _insert_337(clean_337, OTHER_337, 3, "discord:Carol")
    await clean_337.commit()

    await vector_index.start_logging()
    built = await vector_index.build_index(clean_337, "memories")
    assert built.get("built"), built
    path = vector_index.index_path("memories")
    before = open(path, "rb").read()
    # The control: without this the assertion below could pass on an index that
    # never held the agent in the first place.
    assert AGENT_337.encode() in before and b"discord:Alice" in before

    result = await admin.do_delete_agent_data(agent_id=AGENT_337)
    assert result["ok"] and result["deleted_memories"] == 2, result

    residue = open(path, "rb").read() if os.path.exists(path) else b""
    leaked = [t for t in (AGENT_337.encode(), b"discord:Alice", b"discord:Bob") if t in residue]
    assert not leaked, f"{path} still names {leaked} after a purge that reported ok ({len(residue)} bytes)"


@pytest.mark.asyncio
async def test_delete_agent_data_leaves_no_embedding_bytes_in_the_local_index(clean_337):
    await _insert_337(clean_337, AGENT_337, 7, "discord:Alice")
    await clean_337.commit()
    await vector_index.start_logging()
    await vector_index.build_index(clean_337, "memories")
    path = vector_index.index_path("memories")
    assert _vec_337(7) in open(path, "rb").read(), "the index did not capture the embedding"

    await admin.do_delete_agent_data(agent_id=AGENT_337)

    residue = open(path, "rb").read() if os.path.exists(path) else b""
    assert _vec_337(7) not in residue, f"the deleted row's float32 embedding is still in {path}"


@pytest.mark.asyncio
async def test_a_delete_that_matched_nothing_keeps_the_operators_index(clean_337):
    """The other side of the fix: the index is dropped by a purge, not by a call.

    Rebuilding is an operator action, so a delete naming an agent with no rows
    must not cost them the file — otherwise anyone able to call the tool could
    keep the server on the live scan indefinitely.
    """
    await _insert_337(clean_337, OTHER_337, 4, "discord:Carol")
    await clean_337.commit()
    await vector_index.start_logging()
    await vector_index.build_index(clean_337, "memories")
    path = vector_index.index_path("memories")
    before = open(path, "rb").read()

    result = await admin.do_delete_agent_data(agent_id=AGENT_337)
    assert result["ok"] and result["deleted_memories"] == 0, result

    assert os.path.exists(path), "a delete that removed no rows dropped the index anyway"
    assert open(path, "rb").read() == before


# ==========================================================================
# bug-392 — a refused profile write answered on the success axis.
# ==========================================================================
#
# docs/behavior-contracts.md section 10 gives every caller one rule: branch on
# `ok is false`. Both refusal branches returned true, so a caller following it
# recorded a stale profile as saved -- and that profile is the id=-1 sentinel row
# injected into every recall response, so the staleness is not confined to the
# caller's bookkeeping. `store` -- the sanitiser seam this path explicitly shares,
# and whose boundary states its own outcome -- calls these same two inputs a
# rejection. The probe originally asserted the whole dict; it is written as the
# one axis the contract names, so a later addition to the response cannot break it.


@pytest.mark.asyncio
async def test_an_empty_profile_is_refused_on_the_axis_callers_are_told_to_read(db):
    result = await admin_handlers.do_update_profile("bug392-agent", "")
    assert result["ok"] is False, result
    assert result["profiles_updated"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["   ", "\n\n", "\t ", "[Memory from alice] "])
async def test_a_profile_that_sanitises_away_is_refused_the_same_way(db, blank):
    """The destructive half of bug-188 stays fixed; what moved is only the verdict."""
    await admin_handlers.do_update_profile("bug392-agent", "a genuinely useful profile")

    result = await admin_handlers.do_update_profile("bug392-agent", blank)

    assert result["ok"] is False, result
    assert result["profiles_updated"] == 0
    assert await admin_handlers.do_get_profile("bug392-agent") == {
        "profile": "a genuinely useful profile"
    }


@pytest.mark.asyncio
async def test_a_real_profile_write_is_still_a_success(db):
    result = await admin_handlers.do_update_profile("bug392-agent", "a genuinely useful profile")
    assert result["ok"] is True
    assert result["profiles_updated"] == 1


@pytest.mark.asyncio
async def test_a_paused_profile_write_is_a_skip_and_not_a_refusal(db):
    """The one branch that must NOT move: no-persist is nothing going wrong.

    It is also the branch that decides whether the change is safe for the queue
    drain, which routes any ok:false back into the retry path (bug-090).
    """
    key = "bug392-pause-key"
    session.pause_for(key, declared=True, ttl_seconds=60)
    try:
        result = await admin_handlers.do_update_profile("bug392-agent", "text", session_key=key)
        assert result["ok"] is True, result
    finally:
        session.reset_pauses_for_tests()


# ==========================================================================
# bug-393 — the inert queue branch dropped the retry state it advertises.
# ==========================================================================
#
# Three published surfaces promise it unconditionally: the tool description
# ("pending tasks, retry config"), docs/tools.md ("Depth and retry state") and
# docs/architecture.md ("reports depth and retries"). The disabled branch was a
# two-key literal, so an operator running with the queue off could not read the
# retry configuration from the tool that advertises it -- and a dashboard reading
# those keys broke on that deployment only. The constants are module-level and
# exist whether or not a queue runs.


@pytest.mark.asyncio
async def test_the_disabled_queue_still_reports_the_retry_state(monkeypatch):
    monkeypatch.setattr(tasks, "_task_queue", None)

    result = await admin_handlers.do_get_queue_status()

    assert result["enabled"] is False
    assert result["max_retries"] == config.TASK_MAX_RETRIES
    assert result["retry_delay"] == config.TASK_RETRY_DELAY


@pytest.mark.asyncio
async def test_both_queue_branches_answer_on_the_same_keys(monkeypatch, db):
    """What the finding is about is the difference between the two shapes."""
    monkeypatch.setattr(tasks, "_task_queue", None)
    inert = await admin_handlers.do_get_queue_status()

    class _LiveQueue:
        async def get_status(self):
            return {
                "enabled": True,
                "pending": 0,
                "max_retries": config.TASK_MAX_RETRIES,
                "retry_delay": config.TASK_RETRY_DELAY,
            }

    monkeypatch.setattr(tasks, "_task_queue", _LiveQueue())
    monkeypatch.setattr(admin_handlers, "TASK_QUEUE_ENABLED", True)
    live = await admin_handlers.do_get_queue_status()

    assert set(inert) == set(live), f"inert={sorted(inert)} live={sorted(live)}"

    # The stand-in above only restates the keys by hand. The running branch returns
    # whatever the real queue's get_status builds, so a key dropped or renamed there
    # leaves the two deployments answering on different shapes while the stand-in
    # still agrees with the inert literal.
    monkeypatch.setattr(tasks, "_task_queue", tasks.MemoryTaskQueue())
    real = await admin_handlers.do_get_queue_status()

    assert real["enabled"] is True, real
    assert set(inert) == set(real), f"inert={sorted(inert)} real queue={sorted(real)}"


# ==========================================================================
# bug-420 — get_profile was read by no test at all.
# ==========================================================================
#
# The tool is documented as returning the accumulated profile, and the row it
# reads is the one injected into every recall response. Replacing its return with
# an empty profile left the whole suite green, so the common read path after a
# successful update_profile was unobserved.


@pytest.mark.asyncio
async def test_get_profile_returns_what_update_profile_stored(db):
    await admin_handlers.do_update_profile("bug420-agent", "the accumulated profile")

    assert await admin_handlers.do_get_profile("bug420-agent") == {
        "profile": "the accumulated profile"
    }


@pytest.mark.asyncio
async def test_get_profile_answers_empty_for_an_agent_that_has_none(db):
    """The other half: an empty answer must mean absence, not the read failing open."""
    await admin_handlers.do_update_profile("bug420-agent", "the accumulated profile")

    assert await admin_handlers.do_get_profile("bug420-other-agent") == {"profile": ""}


# ==========================================================================
# bug-385 (documentation half) — the row cap is published where a caller reads.
# ==========================================================================
#
# `limit` is clamped to a row ceiling that appeared on no surface: not in the
# schema, not in the description, and not in the response, which carries
# budget_chars only when the bug-255 CHARACTER budget bites. A caller applying the
# ordinary "count < limit means end of data" rule stopped at the cap and could not
# tell a capped answer from a complete one.
#
# What is closed here is the half that adds nothing to the contract: the ceiling
# is one named constant, the clamp and the description render the same value, and
# the sentence that said no row is dropped now says which bound it is speaking of.
# Declaring `maximum` in the schema (which would refuse calls that succeed today)
# and attaching a truncation marker to the response (a new field in a documented
# shape) both change what the published surface promises, so they stay open.
# 2.6.0b2 added the marker (`budget_rows`, tests/test_bug385_row_cap_marker.py);
# `maximum` is still not declared.
#
# The assertion is on "<N> rows" rather than the bare number: the preview cap's
# own default is 500, so `"500" in description` passed before the fix.


@pytest.mark.parametrize(
    "tool_name,cap",
    [
        ("list_memories", admin_handlers.LIST_MEMORIES_MAX_ROWS),
        ("list_episodes", admin_handlers.LIST_EPISODES_MAX_ROWS),
    ],
)
def test_the_row_cap_is_published_in_the_description_that_clamps_by_it(tool_name, cap):
    assert f"{cap} rows" in _tool(tool_name).description, _tool(tool_name).description


def test_the_published_cap_is_the_one_the_handler_clamps_by():
    """Renders from the constant, so the two cannot drift apart silently."""
    source = inspect.getsource(admin_handlers.do_list_memories)
    assert "_clamp_limit(limit, LIST_MEMORIES_MAX_ROWS)" in source, source
    source = inspect.getsource(admin_handlers.do_list_episodes)
    assert "_clamp_limit(limit, LIST_EPISODES_MAX_ROWS)" in source, source


# ==========================================================================
# bug-423 / bug-424 — the OpenAI-compatible embedding path.
#
# Both live in the vendored copy of the shared client, which has diverged from
# the library it was vendored from: the defect lines exist only in this copy,
# so the fix lands here. They are in this module rather than a new one so the
# suite's module count, and with it the published quality-assurance figures,
# does not move for a fix pass.
#
# bug-423  `data` was walked with enumerate and each `embedding` appended in
#          arrival order, while the API documents `index` as the position in
#          the input list and promises nothing about the order items arrive
#          in. An out-of-order answer therefore stored one text's vector
#          against a different text with ok=true -- the count matched and
#          every vector was well-formed, so nothing downstream could see it.
# bug-424  `float(value)` raises OverflowError for an int too large for
#          float64, and OverflowError is an ArithmeticError, which is not in
#          the boundary's except tuple. It escaped `embed_with_outcome`
#          instead of becoming the documented failed EmbedOutcome, so the
#          caller's store path aborted rather than storing the row unvectored.
# ==========================================================================


def _api_client(handler):
    client = EmbeddingClient(
        mode="api",
        api_url="https://api.example/v1/embeddings",
        api_key="k",
        model="m",
    )
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


def _api_answering(items):
    def handler(request):
        return httpx.Response(200, json={"data": items})

    return handler


@pytest.mark.asyncio
async def test_an_out_of_order_api_answer_pairs_each_text_with_its_own_vector():
    vectors, outcome = await _api_client(
        _api_answering(
            [
                {"index": 1, "embedding": [0.0, 1.0]},
                {"index": 0, "embedding": [1.0, 0.0]},
            ]
        )
    ).embed_with_outcome(["first", "second"])

    assert outcome.ok, outcome
    # The api path L2-normalises, so these unit vectors come back unchanged.
    assert vectors[0] == pytest.approx([1.0, 0.0]), vectors
    assert vectors[1] == pytest.approx([0.0, 1.0]), vectors


@pytest.mark.asyncio
async def test_an_in_order_api_answer_still_lands_where_it_always_did():
    """Control: the ordinary case is what the fix must not move."""
    vectors, outcome = await _api_client(
        _api_answering(
            [
                {"index": 0, "embedding": [1.0, 0.0]},
                {"index": 1, "embedding": [0.0, 1.0]},
            ]
        )
    ).embed_with_outcome(["first", "second"])

    assert outcome.ok, outcome
    assert vectors[0] == pytest.approx([1.0, 0.0]), vectors
    assert vectors[1] == pytest.approx([0.0, 1.0]), vectors


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "items,why",
    [
        (
            [{"embedding": [1.0, 0.0]}, {"embedding": [0.0, 1.0]}],
            "no index at all: the correspondence cannot be established",
        ),
        (
            [
                {"index": 0, "embedding": [1.0, 0.0]},
                {"index": 0, "embedding": [0.0, 1.0]},
            ],
            "a duplicated index leaves one input unanswered",
        ),
        (
            [
                {"index": 0, "embedding": [1.0, 0.0]},
                {"index": 7, "embedding": [0.0, 1.0]},
            ],
            "an index outside 0..n-1 names no input",
        ),
        (
            [
                {"index": "0", "embedding": [1.0, 0.0]},
                {"index": "1", "embedding": [0.0, 1.0]},
            ],
            "a string is not a position",
        ),
        (
            [
                {"index": False, "embedding": [1.0, 0.0]},
                {"index": True, "embedding": [0.0, 1.0]},
            ],
            "bool is an int subclass and would otherwise index slots 0 and 1",
        ),
    ],
)
async def test_an_api_answer_whose_indices_are_not_a_permutation_is_refused(items, why):
    vectors, outcome = await _api_client(_api_answering(items)).embed_with_outcome(
        ["first", "second"]
    )

    assert vectors is None, f"{why}: {vectors}"
    assert outcome.attempted and not outcome.ok, f"{why}: {outcome}"
    assert "index" in outcome.error, f"{why}: {outcome.error}"


@pytest.mark.asyncio
async def test_an_integer_too_large_for_float64_stays_inside_the_failure_boundary():
    def handler(request):
        # Written as bytes because json.dumps of this int is the point: JSON has
        # no integer ceiling, so a body may carry more digits than float64 holds.
        return httpx.Response(
            200,
            content=b'{"data": [{"index": 0, "embedding": [1' + b"0" * 400 + b', 1.0]}]}',
        )

    vectors, outcome = await _api_client(handler).embed_with_outcome(["x"])

    assert vectors is None, vectors
    assert outcome.attempted and not outcome.ok, outcome
    assert "float64" in outcome.error, outcome.error
