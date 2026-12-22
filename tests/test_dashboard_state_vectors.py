"""What the store's state says about its vectors (``/api/state``, ``/api/v1/state``).

Pinned here:

- the records with a vector counted under each model label, with how the label
  compares with the model embedding now (current, legacy, mismatched, or unknown
  while this process has not learned what embeds);
- the records that have blocks and nodes, counted once per record and label,
  under the same four judgements;
- the four index files beside the store, each in the state the health check
  would give it, with its size, its rows and how far behind the store it is;
- what a viewer who reads only some agents is told: their own counts, and nothing
  that describes every agent's records at once (the files, the index files);
- that the state reads no index file's rows, and is computed few at a time, as
  the dashboard's other heavy requests are.

Each test runs on a database of its own, so the index files it builds beside it
are not seen by any other test.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import shutil
import sqlite3
import tempfile
import types
from pathlib import Path

import numpy as np
import pytest

from cpersona import acl, block_index, coarse_index, config, database, generation, vector_index
from cpersona._vendored_mcp_common.embedding_client import BackendIdentity, EmbedOutcome
from cpersona.dashboard import store, web
from cpersona.dashboard.scope import Scope

FP = "1:" + "a" * 64
OTHER = "1:" + "b" * 64
LEGACY = "legacy-model"
DIM = 8
DOCS = Path(__file__).resolve().parents[1] / "docs"
INDEX_NAMES = ["memories_vecindex", "episodes_vecindex", "memories_coarseindex", "blocks_index"]


@contextlib.asynccontextmanager
async def _database():
    """A database of its own, with its index files beside it, gone afterwards."""
    saved = (database._db, database.DB_PATH, config.DB_PATH)
    directory = tempfile.mkdtemp()
    database._db = None
    database.DB_PATH = config.DB_PATH = os.path.join(directory, "state.db")
    caches = (vector_index._cache, coarse_index._cache, block_index._cache)
    for cache in caches:
        cache.clear()
    try:
        yield await database.get_db()
    finally:
        await database.close_db()
        database._db, database.DB_PATH, config.DB_PATH = saved
        for cache in caches:
            cache.clear()
        shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def setup(monkeypatch):
    """A deployment that names its model (the legacy key) and reads every index file."""
    monkeypatch.setattr(config, "EMBEDDING_MODE", "http")
    monkeypatch.setattr(config, "EMBEDDING_MODEL_CONFIGURED", True)
    monkeypatch.setattr(config, "EMBEDDING_MODEL", LEGACY)
    monkeypatch.setattr(config, "FAR_SEATS_ENABLED", False)
    monkeypatch.setattr(config, "CUE_COARSE_MODE", "auto")
    monkeypatch.setattr(config, "BLOCK_INDEX_ENABLED", True)
    monkeypatch.setattr(config, "BLOCK_RETRIEVAL_ENABLED", True)


class _Named:
    """A backend that reports its fingerprint, as CEmbedding does."""

    async def capabilities_with_outcome(self):
        identity = BackendIdentity(fingerprint=FP, fields={"model": "m"}, incomplete=())
        return identity, EmbedOutcome(attempted=True, ok=True)


def _vec(seed: int, dim: int = DIM) -> bytes:
    v = np.random.default_rng(seed).standard_normal(dim).astype(np.float32)
    return (v / np.linalg.norm(v)).tobytes()


async def _memory(db, *, agent="a", label="", embedding=True, seed=0, dim=DIM) -> int:
    cur = await db.execute(
        "INSERT INTO memories (agent_id, content, timestamp, embedding, embedding_model)"
        " VALUES (?, ?, '2026-10-01T00:00:00+00:00', ?, ?)",
        (agent, f"memory {seed}", _vec(seed, dim) if embedding else None, label),
    )
    await db.commit()
    return cur.lastrowid


async def _episode(db, *, agent="a", label="", seed=0) -> int:
    cur = await db.execute(
        "INSERT INTO episodes (agent_id, summary, embedding, embedding_model) VALUES (?, ?, ?, ?)",
        (agent, f"episode {seed}", _vec(seed), label),
    )
    await db.commit()
    return cur.lastrowid


async def _blocks(db, kind, parent_id, labels, *, agent="a"):
    for i, label in enumerate(labels):
        await db.execute(
            "INSERT INTO record_blocks (parent_kind, parent_id, block_index, agent_id, start_char, end_char,"
            " embedding_bits, embedding_model) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, parent_id, i, agent, i * 10, i * 10 + 10, bytes([i + 1]), label),
        )
    await db.commit()


async def _nodes(db, kind, parent_id, labels):
    for i, label in enumerate(labels):
        await db.execute(
            "INSERT INTO record_nodes (parent_kind, parent_id, node_index, start_char, end_char, token_count,"
            " window, embedding, embedding_model) VALUES (?, ?, ?, ?, ?, 10, 512, ?, ?)",
            (kind, parent_id, i, i * 10, i * 10 + 10, _vec(i), label),
        )
    await db.commit()


def _state(path=None, scope=None) -> dict:
    path = path or database.DB_PATH
    conn = store.open_store(path)
    try:
        if scope is not None:
            scope.apply(conn)
        return store.state(conn, path, scope)
    finally:
        conn.close()


def _indexes(**kw) -> dict:
    out = _state(**kw)["indexes"]
    assert [e["name"] for e in out] == INDEX_NAMES
    return {e["name"]: e for e in out}


def _label(label, n, status, key="count"):
    return {"label": label, key: n, "status": status}


def _doc(page: str) -> str:
    """A documentation page with its line breaks read as spaces."""
    return re.sub(r"\s+", " ", (DOCS / page).read_text(encoding="utf-8"))


# ---- Model labels


@pytest.mark.asyncio
async def test_each_label_is_counted_with_how_it_compares_with_the_model_embedding_now(setup):
    async with _database() as db:
        seed = 0
        for label, n in ((FP, 3), ("", 2), (LEGACY, 2), (OTHER, 1)):
            for _ in range(n):
                seed += 1
                await _memory(db, label=label, seed=seed)
        # A label beside no vector labels nothing: the row is not counted under it.
        await _memory(db, label=OTHER, embedding=False)
        # A label is counted across the widths its vectors have.
        await _memory(db, label=FP, seed=99, dim=DIM * 2)
        await _episode(db, label=OTHER, seed=1)
        await _episode(db, label=OTHER, seed=2)
        await _episode(db, label=FP, seed=3)

        out = _state()
        assert out["memories"] == {"total": 10, "without_embedding": 1}
        assert out["episodes"] == {"total": 3, "without_embedding": 0}
        # Nothing learned about the backend: no label is judged, as the server judges none.
        # Most first; two labels with as many rows, by label.
        assert out["by_model"]["memories"] == [
            _label(FP, 4, "unknown"), _label("", 2, "unknown"), _label(LEGACY, 2, "unknown"), _label(OTHER, 1, "unknown"),
        ]

        await generation.refresh(_Named())
        out = _state()
        assert out["by_model"]["memories"] == [
            _label(FP, 4, "current"), _label("", 2, "legacy"), _label(LEGACY, 2, "legacy"), _label(OTHER, 1, "mismatched"),
        ]
        assert out["by_model"]["episodes"] == [_label(OTHER, 2, "mismatched"), _label(FP, 1, "current")]


# ---- Blocks and nodes


@pytest.mark.asyncio
async def test_blocks_and_nodes_are_counted_once_per_record_and_label(setup, tmp_path):
    async with _database() as db:
        m1, m2, m3, m4, m5, m6, m7 = [await _memory(db, seed=i) for i in range(7)]
        e1 = await _episode(db)
        await _blocks(db, "mem", m1, [FP, FP, FP])
        await _blocks(db, "mem", m2, [LEGACY, LEGACY])
        await _blocks(db, "mem", m3, [OTHER, OTHER])
        await _blocks(db, "mem", m4, [FP, OTHER])  # one record under two labels
        await _blocks(db, "ep", e1, [FP, FP])
        # Labels that sort before the current key and after the legacy one: neither is either.
        await _blocks(db, "mem", m6, ["", ""])
        await _blocks(db, "mem", m7, ["zz-model"])
        await _nodes(db, "mem", m1, [FP, FP])
        await _nodes(db, "ep", e1, [OTHER, OTHER, OTHER])
        assert m5  # a record with neither

        # Before the backend is asked, the keys this process holds are the configured
        # name, which a builder uses only until it asks: no label is judged, as for
        # memories, rather than the blocks made under the backend's fingerprint
        # reading as another model's.
        derived = _state()["derived"]
        assert derived["blocks"]["by_model"] == [
            _label(FP, 3, "unknown", "records"), _label(OTHER, 2, "unknown", "records"),
            _label("", 1, "unknown", "records"), _label(LEGACY, 1, "unknown", "records"),
            _label("zz-model", 1, "unknown", "records"),
        ]
        assert derived["nodes"]["by_model"] == [_label(FP, 1, "unknown", "records"), _label(OTHER, 1, "unknown", "records")]

        await generation.refresh(_Named())
        assert _state()["derived"] == {
            "total_records": 8,
            "blocks": {
                "total_with_blocks": 7,
                "by_model": [
                    _label(FP, 3, "current", "records"), _label(OTHER, 2, "mismatched", "records"),
                    _label("", 1, "mismatched", "records"), _label(LEGACY, 1, "legacy", "records"),
                    _label("zz-model", 1, "mismatched", "records"),
                ],
            },
            "nodes": {
                "total_with_nodes": 2,
                "by_model": [_label(FP, 1, "current", "records"), _label(OTHER, 1, "mismatched", "records")],
            },
        }

        # A database without either table reports none of it, rather than failing,
        # and still reports the other.
        for dropped, kept, total in (("record_nodes", "blocks", 7), ("record_blocks", "nodes", 2)):
            copy = str(tmp_path / f"without_{dropped}.db")
            with contextlib.closing(sqlite3.connect(database.DB_PATH)) as src, contextlib.closing(sqlite3.connect(copy)) as dst:
                src.backup(dst)
                dst.execute(f"DROP TABLE {dropped}")
                dst.commit()
            derived = _state(copy)["derived"]
            gone = "nodes" if kept == "blocks" else "blocks"
            assert derived[gone] == {f"total_with_{gone}": 0, "by_model": []}
            assert derived[kept][f"total_with_{kept}"] == total


async def _one_record_per_label(db, labels) -> None:
    """A memory, a block and a node under each label, each on a record of its own."""
    for seed, label in enumerate(labels):
        record = await _memory(db, label=label, seed=seed)
        await _blocks(db, "mem", record, [label])
        await _nodes(db, "mem", record, [label])


def _statuses(out: dict) -> dict[str, dict[str, str]]:
    lists = {"memories": out["by_model"]["memories"], **{k: out["derived"][k]["by_model"] for k in ("blocks", "nodes")}}
    return {name: {row["label"]: row["status"] for row in rows} for name, rows in lists.items()}


@pytest.mark.asyncio
async def test_a_transport_that_names_its_model_has_every_label_judged_without_a_fingerprint(setup, monkeypatch):
    # The api transport sends its model with every request, so the model is known and
    # no fingerprint is ever learned: "unknown" there would never go away.
    monkeypatch.setattr(config, "EMBEDDING_MODE", "api")
    async with _database() as db:
        await _one_record_per_label(db, (LEGACY, "", OTHER))
        assert generation.fingerprint() is None
        assert _statuses(_state()) == {
            "memories": {LEGACY: "current", "": "legacy", OTHER: "mismatched"},
            "blocks": {LEGACY: "current", "": "mismatched", OTHER: "mismatched"},
            "nodes": {LEGACY: "current", "": "mismatched", OTHER: "mismatched"},
        }


@pytest.mark.asyncio
async def test_an_empty_label_is_legacy_only_where_its_writer_wrote_one(setup, monkeypatch):
    # Over HTTP with no model configured, blocks were written with no label and nodes
    # with the default name, so each accepts what the other calls another model's.
    monkeypatch.setattr(config, "EMBEDDING_MODEL_CONFIGURED", False)
    async with _database() as db:
        await _one_record_per_label(db, (FP, "", LEGACY))
        await generation.refresh(_Named())
        assert _statuses(_state()) == {
            "memories": {FP: "current", "": "legacy", LEGACY: "mismatched"},
            "blocks": {FP: "current", "": "legacy", LEGACY: "mismatched"},
            "nodes": {FP: "current", "": "mismatched", LEGACY: "legacy"},
        }
        # With one configured, blocks were written with it, and an empty label is neither's.
        monkeypatch.setattr(config, "EMBEDDING_MODEL_CONFIGURED", True)
        assert _statuses(_state()) == {
            "memories": {FP: "current", "": "legacy", LEGACY: "legacy"},
            "blocks": {FP: "current", "": "mismatched", LEGACY: "legacy"},
            "nodes": {FP: "current", "": "mismatched", LEGACY: "legacy"},
        }

    # The design doc tells a reader the same.
    doc = _doc("LOCAL_SERVICE_DESIGN.md")
    assert "An empty label is `legacy` on every memory and episode" in doc
    assert "on a block only over HTTP with no model configured, and never on a node" in doc


# ---- Who sees what


@pytest.mark.asyncio
async def test_a_viewer_of_some_agents_gets_their_counts_and_nothing_about_every_agent(setup):
    async with _database() as db:
        a = await _memory(db, agent="a", label=FP, seed=1)
        b = await _memory(db, agent="b", label=OTHER, seed=2)
        eb = await _episode(db, agent="b", label=OTHER)
        await _blocks(db, "mem", a, [FP, FP], agent="a")
        await _blocks(db, "mem", b, [OTHER, OTHER], agent="b")
        await _nodes(db, "ep", eb, [OTHER, OTHER])

        code, out = web.answer(database.DB_PATH, "/api/state", {}, "state.db", Scope({"a": acl.PERM_READ}))
        assert code == 200
        assert out["by_model"] == {"memories": [_label(FP, 1, "unknown")], "episodes": []}
        assert out["derived"]["total_records"] == 1
        assert out["derived"]["blocks"]["by_model"] == [_label(FP, 1, "unknown", "records")]
        assert out["derived"]["nodes"] == {"total_with_nodes": 0, "by_model": []}
        # The index files hold every agent's rows, as the files' sizes describe every agent's.
        assert "indexes" not in out and "files" not in out

        # With every agent readable, all of it is there: the checks above can fail.
        code, everyone = web.answer(database.DB_PATH, "/api/state", {}, "state.db", Scope({"*": acl.PERM_READ}))
        assert code == 200
        assert [e["name"] for e in everyone["indexes"]] == INDEX_NAMES and "files" in everyone
        assert everyone["derived"]["total_records"] == 3
        assert {r["label"] for r in everyone["by_model"]["memories"]} == {FP, OTHER}


# ---- The index files


async def _corpus(db, memories: int = 5, episodes: int = 5) -> dict:
    ids = {"mem": [await _memory(db, seed=i) for i in range(memories)]}
    ids["ep"] = [await _episode(db, seed=100 + i) for i in range(episodes)]
    # Logged as a running server logs them, so the build starts past the clock's zero.
    await block_index.start_logging()
    await _blocks(db, "mem", ids["mem"][0], [FP, FP, FP])
    return ids


async def _build(db) -> None:
    """What the operator command and the server's queue do: every file built."""
    await vector_index.start_logging()
    for table in ("memories", "episodes"):
        assert (await vector_index.build_index(db, table))["built"]
    assert (await coarse_index.build_coarse_index(db, "memories"))["built"]
    await vector_index.prune_log()
    assert (await block_index.build_block_index())["built"]


def _path(name: str) -> str:
    suffix = dict((n, s) for n, _, s in store.INDEXES)[name]
    return database.DB_PATH + suffix


@pytest.mark.asyncio
async def test_each_index_file_is_reported_as_the_health_check_would_report_it(setup):
    async with _database() as db:
        for name, entry in _indexes().items():
            assert entry["status"] == "absent" and entry["bytes"] is None and entry["rows"] is None, name

        ids = await _corpus(db)
        await _build(db)
        files = _indexes()
        for name, rows in (("memories_vecindex", 5), ("episodes_vecindex", 5), ("memories_coarseindex", 5)):
            assert files[name] == {
                "name": name, "table": files[name]["table"], "status": "ok", "bytes": os.path.getsize(_path(name)),
                "rows": rows, "dim": DIM, "rows_read_exactly": 0, "changes_since_build": None, "reason": None,
            }
        assert files["episodes_vecindex"]["table"] == "episodes"
        assert files["blocks_index"] == {
            "name": "blocks_index", "table": "record_blocks", "status": "ok",
            "bytes": os.path.getsize(_path("blocks_index")), "rows": 3, "dim": None,
            "rows_read_exactly": None, "changes_since_build": 0, "reason": None,
        }

        # One row past the watermark is read exactly on every query: still within
        # the fifth of the file (5 rows) the health check allows before it reports.
        await _memory(db, seed=50)
        files = _indexes()
        for name in ("memories_vecindex", "memories_coarseindex"):
            assert (files[name]["status"], files[name]["rows_read_exactly"]) == ("ok", 1), name
        # A row the file holds whose vector changed is read exactly too.
        await db.execute("UPDATE episodes SET embedding = ? WHERE id = ?", (_vec(7), ids["ep"][0]))
        await _blocks(db, "mem", ids["mem"][1], [FP])
        await db.commit()
        files = _indexes()
        assert (files["episodes_vecindex"]["status"], files["episodes_vecindex"]["rows_read_exactly"]) == ("ok", 1)
        assert (files["blocks_index"]["status"], files["blocks_index"]["changes_since_build"]) == ("ok", 1)
        # Counted from the build, however many the log held before it.
        built = block_index.load_block_index(_path("blocks_index"), arrays=False).built_seq
        assert built > 2
        await _blocks(db, "mem", ids["mem"][2], [FP] * (built + 1))
        assert _indexes()["blocks_index"]["changes_since_build"] == built + 2

        # A second row past it is more than a fifth of the file.
        await _memory(db, seed=51)
        files = _indexes()
        for name in ("memories_vecindex", "memories_coarseindex"):
            assert (files[name]["status"], files[name]["rows_read_exactly"]) == ("tail_grown", 2), name

        # The change logs turned off: no file can vouch for its rows.
        await vector_index.stop_logging(db)
        await block_index.stop_logging(db)
        await db.commit()
        files = _indexes()
        for name in ("memories_vecindex", "episodes_vecindex", "memories_coarseindex"):
            assert files[name]["status"] == "log_refused", name
            assert files[name]["reason"] == vector_index.LOG_REFUSALS["logging_off"]
            assert files[name]["rows_read_exactly"] is None
        assert files["blocks_index"]["status"] == "behind"

        # A vector of another width: the files of that table are not used, whatever the log says.
        await _memory(db, seed=52, dim=DIM * 2)
        files = _indexes()
        assert files["memories_vecindex"]["status"] == "dimension_drift"
        assert files["memories_coarseindex"]["status"] == "dimension_drift"
        assert files["episodes_vecindex"]["status"] == "log_refused"


@pytest.mark.asyncio
async def test_a_file_has_grown_a_tail_past_a_fifth_of_its_rows_however_many_it_has(setup):
    async with _database() as db:
        await _corpus(db, memories=10)
        await _build(db)
        for seed, status in ((50, "ok"), (51, "ok"), (52, "tail_grown")):
            await _memory(db, seed=seed)
            entry = _indexes()["memories_vecindex"]
            assert (entry["status"], entry["rows_read_exactly"]) == (status, seed - 49)


@pytest.mark.asyncio
async def test_a_file_whose_table_holds_only_another_width_has_drifted(setup):
    # Every vector made again by a model of another width: none of the file's is left.
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        await db.execute("UPDATE memories SET embedding = ?", (_vec(1, DIM * 2),))
        await db.commit()
        files = _indexes()
        assert files["memories_vecindex"]["status"] == "dimension_drift"
        assert files["memories_coarseindex"]["status"] == "dimension_drift"
        assert files["episodes_vecindex"]["status"] == "ok"


@pytest.mark.asyncio
async def test_a_store_whose_schema_has_changed_many_times_still_reads_its_block_file(setup):
    async with _database() as db:
        await _corpus(db)
        await db.execute("PRAGMA schema_version = 1000")
        await _build(db)
        assert _indexes()["blocks_index"]["status"] == "ok"


@pytest.mark.asyncio
async def test_a_block_file_newer_than_its_store_is_behind_by_no_changes(setup, tmp_path):
    # An earlier copy of the store put back beside the files built since.
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        copy = _copy(database.DB_PATH, tmp_path / "restored")
        with contextlib.closing(sqlite3.connect(copy)) as conn:
            conn.execute("UPDATE block_log_clock SET head = 0, pruned_through = 0")
            conn.commit()
        entry = _indexes(path=copy)["blocks_index"]
        assert (entry["status"], entry["changes_since_build"]) == ("behind", 0)


def test_the_log_is_read_one_id_past_the_bound_and_no_further(monkeypatch):
    # One more than the bound tells a store at it from one past it.
    monkeypatch.setattr(vector_index, "MAX_CHANGED_IDS", 5)
    built = types.SimpleNamespace(built_seq=3)
    assert vector_index.changes_params(built, "memories") == (3, vector_index.LOG_KINDS["memories"], 6)


@pytest.mark.asyncio
async def test_a_file_that_does_not_hold_together_is_unusable_and_its_path_is_not_told(setup):
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        path = _path("episodes_vecindex")
        with open(path, "r+b") as fh:
            fh.truncate(os.path.getsize(path) - 1)
        os.unlink(_path("blocks_index"))
        os.mkdir(_path("blocks_index"))  # cannot even be opened as a file
        files = _indexes()
        for name in ("episodes_vecindex", "blocks_index"):
            entry = files[name]
            assert entry["status"] == "unusable", name
            assert entry["rows"] is None
            assert os.path.basename(_path(name)) in entry["reason"]
            assert os.path.dirname(database.DB_PATH) not in entry["reason"]
        assert files["memories_vecindex"]["status"] == "ok"


def _copy(source: str, directory) -> str:
    """The store at ``source`` and its index files, copied into ``directory``."""
    os.makedirs(directory, exist_ok=True)
    copy = os.path.join(directory, "state.db")
    with contextlib.closing(sqlite3.connect(source)) as src, contextlib.closing(sqlite3.connect(copy)) as dst:
        src.backup(dst)
    for _, _, suffix in store.INDEXES:
        shutil.copy(source + suffix, copy + suffix)
    return copy


@pytest.mark.asyncio
async def test_a_path_an_os_error_spells_with_doubled_backslashes_is_not_told_either(setup, tmp_path):
    # An OS error quotes the file with repr(), which doubles every backslash, so
    # the plain path never occurs in it on Windows. A folder whose name holds
    # backslashes gives the same spelling here.
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        copy = _copy(database.DB_PATH, tmp_path / "Users\\someone\\private")
        os.unlink(copy + ".blocks.blockindex")
        os.mkdir(copy + ".blocks.blockindex")
        reason = _indexes(path=copy)["blocks_index"]["reason"]
        assert "state.db.blocks.blockindex" in reason
        assert "someone" not in reason and str(tmp_path) not in reason


@pytest.mark.asyncio
async def test_a_header_that_parses_but_lacks_a_field_makes_that_file_unusable_and_nothing_else(setup):
    # The loaders turn most bad headers into IndexUnusable, but not every field:
    # recall falls back to the scan on any failure, and the state must not fail
    # whole on one file, taking the counts and calibration down with it.
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        path = _path("episodes_vecindex")
        with open(path, "r+b") as fh:
            raw = fh.read()
            assert raw.count(b'"watermark"') == 1
            fh.seek(0)
            fh.write(raw.replace(b'"watermark"', b'"watermarX"'))
        code, out = web.answer(database.DB_PATH, "/api/state", {}, "state.db", Scope({"*": acl.PERM_READ}))
        assert code == 200
        files = {e["name"]: e for e in out["indexes"]}
        assert files["episodes_vecindex"]["status"] == "unusable"
        assert files["episodes_vecindex"]["reason"] == "state.db.episodes.vecindex: KeyError('watermark')"
        assert files["memories_vecindex"]["status"] == "ok"
        assert out["memories"]["total"] == 5 and "calibration" in out


@pytest.mark.asyncio
async def test_a_schema_change_since_the_build_leaves_every_file_unread(setup, tmp_path):
    # A trigger dropped and made again could have missed writes, so recall reads
    # no file built before the schema changed, whatever the change logs say.
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        assert {e["status"] for e in _indexes().values()} == {"ok"}

        # A store whose schema reads older than the files' (an earlier backup put
        # back beside them) is as different as a newer one.
        copy = _copy(database.DB_PATH, tmp_path / "restored")
        with contextlib.closing(sqlite3.connect(copy)) as conn:
            cookie = conn.execute("PRAGMA schema_version").fetchone()[0]
            conn.execute(f"PRAGMA schema_version = {cookie - 1}")
        files = _indexes(path=copy)
        assert files["blocks_index"]["status"] == "behind"
        assert files["memories_vecindex"]["reason"] == vector_index.LOG_REFUSALS["schema_changed"]

        await db.execute("CREATE TABLE schema_moved (x)")
        await db.commit()
        files = _indexes()
        assert files["blocks_index"]["status"] == "behind"
        assert files["blocks_index"]["changes_since_build"] == 0  # the clock alone would say current
        for name in ("memories_vecindex", "episodes_vecindex", "memories_coarseindex"):
            assert files[name]["status"] == "log_refused", name
            assert files[name]["reason"] == vector_index.LOG_REFUSALS["schema_changed"]


@pytest.mark.asyncio
async def test_the_state_reads_no_index_files_rows_and_keeps_none_of_them(setup, monkeypatch):
    # A file's state needs its header and size. Mapping it, or reading it whole as
    # Windows does, and keeping it in the loaders' caches would hold every agent's
    # vectors in the process for as long as it runs, for one look at the page.
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        for cache in (vector_index._cache, coarse_index._cache, block_index._cache):
            cache.clear()

        def refused(*args, **kwargs):
            raise AssertionError("an index file's rows were read")

        monkeypatch.setattr(np, "memmap", refused)
        monkeypatch.setattr(np, "fromfile", refused)
        files = _indexes()
        assert {e["status"] for e in files.values()} == {"ok"}
        assert files["memories_vecindex"]["rows"] == 5 and files["blocks_index"]["rows"] == 3
        assert not vector_index._cache and not coarse_index._cache and not block_index._cache


@pytest.mark.asyncio
async def test_a_header_only_load_states_the_file_and_holds_no_array(setup):
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        pairs = [
            (vector_index.load_index("memories", _path("memories_vecindex")),
             vector_index.load_index("memories", _path("memories_vecindex"), arrays=False)),
            (coarse_index.load_coarse_index("memories", _path("memories_coarseindex")),
             coarse_index.load_coarse_index("memories", _path("memories_coarseindex"), arrays=False)),
            (block_index.load_block_index(_path("blocks_index")),
             block_index.load_block_index(_path("blocks_index"), arrays=False)),
        ]
        # What a caller leaves out is said by name.
        for load, args in (
            (vector_index.load_index, ("memories", _path("memories_vecindex"))),
            (coarse_index.load_coarse_index, ("memories", _path("memories_coarseindex"))),
            (block_index.load_block_index, (_path("blocks_index"),)),
        ):
            with pytest.raises(TypeError):
                load(*args, False)
    for whole, header in pairs:
        for field in dataclasses.fields(whole):
            value = getattr(whole, field.name)
            if isinstance(value, np.ndarray):
                assert getattr(header, field.name) is None, field.name
            else:
                assert getattr(header, field.name) == value, field.name


def test_the_state_is_computed_few_at_a_time_as_the_other_heavy_requests_are(monkeypatch, tmp_path):
    # Its labels read every vector, so a client asking it over and over must
    # wait for a turn like one asking for the overview.
    class NoTurn:
        def acquire(self, blocking=True, timeout=None):
            return False

        def release(self):
            raise AssertionError("no turn was taken")

    monkeypatch.setattr(web, "_heavy_turns", NoTurn())
    assert web.answer(str(tmp_path / "none.db"), "/api/state", {}, "none.db")[0] == 429


def test_the_dashboard_page_dates_the_states_turn_after_the_release_that_lacks_it():
    # 2.7.0b1 answers the state without a turn, so the list the page dates to that
    # release must not name it, and the page must still say it waits for one since.
    dated, since = re.search(r"\*\*Load\*\* \(2\.7\.0b1\): (.*?) are computed (.*?) - \*\*", _doc("dashboard.md")).groups()
    in_b1 = {"the overview": "/api/overview", "a search": "/api/search", "a network picture": "/api/graph", "a map": "/api/map"}
    listed = re.search(r"\((.*)\)", dated).group(1).split(", ")
    assert listed == list(in_b1)
    assert web.HEAVY_ROUTES == {*in_b1.values(), "/api/state"}
    assert "After 2.7.0b1, the store's state is one of these requests too" in since


@pytest.mark.asyncio
async def test_a_file_no_setting_reads_is_reported_disabled_with_its_size(setup, monkeypatch):
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        monkeypatch.setattr(config, "CUE_COARSE_MODE", "OFF".lower())  # as the setting is read
        monkeypatch.setattr(config, "BLOCK_INDEX_ENABLED", False)
        files = _indexes()
        for name in ("memories_coarseindex", "blocks_index"):
            assert files[name]["status"] == "disabled", name
            assert files[name]["bytes"] == os.path.getsize(_path(name))
            assert files[name]["rows"] is None
        # The contiguous files have no setting of their own.
        assert files["memories_vecindex"]["status"] == "ok"
        # Either coarse reader alone reads the file.
        monkeypatch.setattr(config, "FAR_SEATS_ENABLED", True)
        assert _indexes()["memories_coarseindex"]["status"] == "ok"
        monkeypatch.setattr(config, "FAR_SEATS_ENABLED", False)
        monkeypatch.setattr(config, "CUE_COARSE_MODE", "on")
        assert _indexes()["memories_coarseindex"]["status"] == "ok"
        monkeypatch.setattr(config, "BLOCK_INDEX_ENABLED", True)
        monkeypatch.setattr(config, "BLOCK_RETRIEVAL_ENABLED", False)
        assert _indexes()["blocks_index"]["status"] == "disabled"


@pytest.mark.asyncio
async def test_a_database_without_the_change_logs_has_files_that_cannot_vouch_for_their_rows(setup, tmp_path):
    # A database an older release migrated last, read by the dashboard, which never
    # migrates: the logs' tables are not there to ask.
    async with _database() as db:
        await _corpus(db)
        await _build(db)
        copy = str(tmp_path / "old.db")
        with contextlib.closing(sqlite3.connect(database.DB_PATH)) as src, contextlib.closing(sqlite3.connect(copy)) as dst:
            src.backup(dst)
            dst.execute("DROP TABLE vector_log_clock")
            dst.execute("DROP TABLE block_log_clock")
            dst.commit()
        for _, _, suffix in store.INDEXES:
            shutil.copy(database.DB_PATH + suffix, copy + suffix)
        files = _indexes(path=copy)
        for name in ("memories_vecindex", "episodes_vecindex", "memories_coarseindex"):
            assert files[name]["status"] == "log_refused", name
            assert files[name]["reason"] == vector_index.LOG_REFUSALS["no_log"]
        assert files["blocks_index"]["status"] == "behind"
        assert files["blocks_index"]["changes_since_build"] is None
