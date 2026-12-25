"""The history of writes (2.7): one row for each call that changed records, without their text.

A row says when, through which tool and which way in, for which agent, which records by
reference and how many. These tests drive the tools as a client reaches them (the
registry's handlers, the gateways, the write routes, the checkup command) and pin what
each leaves, what leaves nothing, that the answers are the ones given without it, and
that no text of any record reaches the file.
"""

import asyncio
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
import pytest_asyncio

from cpersona import acl, checks, checkup, config, database, recall_log, server, session
from cpersona.dashboard import web
from cpersona.dashboard.scope import Scope
from cpersona.database import get_db

ROOT = Path(__file__).resolve().parent.parent
A, B = "history-a", "history-b"
AGENT_ACTOR = {"type": "Agent", "id": A, "name": ""}
_TABLES = ("memories", "episodes", "profiles", "entities", "relations", "folders", "pending_memory_tasks")


def _forget_file() -> None:
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(recall_log.log_path() + suffix):
            os.remove(recall_log.log_path() + suffix)


async def _empty(db) -> None:
    for table in _TABLES:
        await db.execute(f"DELETE FROM {table}")
        await db.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
    await db.commit()


@pytest_asyncio.fixture
async def db(monkeypatch, tmp_path):
    session.reset_pauses_for_tests()
    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    monkeypatch.setattr(config, "RECALL_LOG", False)  # the default: the writes are kept all the same
    conn = await get_db()
    await _empty(conn)
    _forget_file()
    yield conn
    acl.activate(None)
    session.reset_pauses_for_tests()
    await _empty(await get_db())  # a test can have closed the one above
    _forget_file()


async def _call(tool: str, **arguments) -> dict:
    return await server.registry._handlers[tool](arguments)


async def _store(content: str, agent: str = A, **more) -> int:
    answer = await _call("store", agent_id=agent, content=content, **more)
    assert answer["result"] == "stored", answer
    return answer["id"]


def _written() -> int:
    """How many rows were ever written, those purged since included."""
    if not os.path.exists(recall_log.log_path()):
        return 0
    conn = sqlite3.connect(recall_log.log_path())
    try:
        return (conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'write_log'").fetchone() or (0,))[0]
    finally:
        conn.close()


def _rows() -> list[dict]:
    """Every row of write_log, oldest first."""
    if not os.path.exists(recall_log.log_path()):
        return []
    conn = sqlite3.connect(recall_log.log_path())
    conn.row_factory = sqlite3.Row
    try:
        found = [dict(r) for r in conn.execute("SELECT * FROM write_log ORDER BY id")]
    finally:
        conn.close()
    for row in found:
        for key in ("actor", "refs", "detail"):
            row[key] = json.loads(row[key])
    return found


async def _left(tool: str, **arguments) -> list[dict]:
    """The rows one call leaves."""
    before = len(_rows())
    answer = await _call(tool, **arguments)
    assert answer.get("ok") is not False, answer
    return _rows()[before:]


def _said(row: dict) -> tuple:
    return row["tool"], row["agent_id"], row["refs"], row["n"], row["detail"]


# ---- What each tool leaves ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_store_leaves_one_row_for_the_record_it_made(db):
    memory = await _store("the kettle is blue", project_id="house", channel="chat")
    (row,) = _rows()
    assert _said(row) == ("store", A, [f"mem:{memory}"], 1, {"result": "stored"})
    assert (row["via"], row["actor"], row["client_id"]) == ("mcp", AGENT_ACTOR, "")
    assert (row["project_id"], row["channel"], row["other_agent_id"]) == ("house", "chat", "")
    assert row["at"].endswith("Z") and len(row["at"]) == 20


@pytest.mark.asyncio
async def test_what_a_store_does_beside_the_record_is_in_its_one_row(db):
    other = await _store("the other record")
    (row,) = await _left(
        "store", agent_id=A, content="the kettle is blue", lock=True,
        associations={
            "entities": [{"name": "Kettle", "aliases": ["pot"]}],
            "relations": [{"subject": "Kettle", "predicate": "seen in", "object": f"mem:{other}"}],
        },
    )
    # The records the relation names are not records this call stored.
    assert _said(row) == (
        "store", A, [f"mem:{other + 1}"], 1,
        {
            "result": "stored", "lock": True, "was_locked": False,
            "associations": {"entities": 1, "aliases": 1, "mentions": 1, "relations": 1},
        },
    )


@pytest.mark.asyncio
async def test_a_store_of_a_record_already_there_leaves_a_row_only_when_a_rider_changed_it(db):
    memory = await _store("said twice")
    again = {"agent_id": A, "content": "said twice"}
    assert await _left("store", **again) == []
    (row,) = await _left("store", **again, lock=True)
    assert _said(row) == (
        "store", A, [f"mem:{memory}"], 1, {"result": "skipped", "duplicate": True, "lock": True, "was_locked": False}
    )
    assert await _left("store", **again, lock=True) == []  # locked already
    named = {"associations": {"entities": [{"name": "Twice"}]}}
    (row,) = await _left("store", **again, **named)
    assert row["detail"] == {"result": "skipped", "duplicate": True, "associations": {"entities": 1, "mentions": 1}}
    assert await _left("store", **again, **named) == []  # declared already


@pytest.mark.asyncio
async def test_an_edit_leaves_the_lengths_on_both_sides_of_it(db, monkeypatch):
    memory = await _store("twelve chars", project_id="house", channel="chat")
    (row,) = await _left("update_memory", memory_id=memory, content="seven..", agent_id=A)
    assert _said(row) == ("update_memory", A, [f"mem:{memory}"], 1, {"chars_before": 12, "chars_after": 7})
    assert (row["project_id"], row["channel"]) == ("house", "chat")
    long = "y" * (config.MAX_CONTENT_LENGTH + 5)
    (row,) = await _left("update_memory", memory_id=memory, content=long, agent_id=A)
    assert row["detail"] == {"chars_before": 7, "chars_after": config.MAX_CONTENT_LENGTH, "truncated": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [A, ""], ids=["named", "unnamed"])
async def test_a_call_by_id_is_under_the_records_owner(db, agent):
    memory = await _store("whose is it", project_id="house", channel="chat")
    episode = (await _call("archive_episode", agent_id=A, history=[], summary="an evening", project_id="p", channel="c"))[
        "episode_id"
    ]
    mem, ep = [f"mem:{memory}"], [f"ep:{episode}"]
    for tool, refs, detail in (
        ("lock_memory", mem, {"was_locked": False}),
        ("lock_memory", mem, {"was_locked": True}),
        ("unlock_memory", mem, {"was_locked": True}),
        ("delete_memory", mem, {}),
        ("delete_episode", ep, {}),
    ):
        key = "episode_id" if refs is ep else "memory_id"
        (row,) = await _left(tool, **{key: int(refs[0].partition(":")[2])}, **({"agent_id": agent} if agent else {}))
        assert _said(row) == (tool, A, refs, 1, detail)
        assert (row["project_id"], row["channel"]) == (("p", "c") if refs is ep else ("house", "chat"))
        assert row["actor"]["id"] == agent


@pytest.mark.asyncio
async def test_an_episode_and_a_profile_leave_a_row_each(db):
    (row,) = await _left("archive_episode", agent_id=A, history=[], summary="an evening", project_id="p", channel="c")
    assert (row["tool"], row["n"], row["detail"], row["project_id"], row["channel"]) == ("archive_episode", 1, {}, "p", "c")
    assert row["refs"] == [f"ep:{(await db.execute_fetchall('SELECT max(id) FROM episodes'))[0][0]}"]
    (row,) = await _left("archive_episode", agent_id=A, history=[], summary="z" * (config.MAX_CONTENT_LENGTH + 1))
    assert row["detail"] == {"truncated": True}
    (row,) = await _left("update_profile", agent_id=A, profile="likes tea")
    assert _said(row) == ("update_profile", A, [], 1, {"chars_after": 9})


@pytest.mark.asyncio
async def test_a_declaration_leaves_what_it_added_and_a_retraction_what_it_removed(db):
    one, two = await _store("record one"), await _store("record two")
    declared = {
        "agent_id": A, "project_id": "p", "channel": "c", "anchor_ref": f"mem:{one}",
        "associations": {
            "entities": [{"name": "Ada", "aliases": ["A."]}],
            "relations": [{"subject": "Ada", "predicate": "wrote", "object": f"mem:{two}"}],
        },
    }
    (row,) = await _left("declare_associations", **declared)
    counts = {"entities": 1, "aliases": 1, "mentions": 1, "relations": 1}
    assert _said(row) == ("declare_associations", A, [f"mem:{one}", f"mem:{two}"], 4, {"associations": counts})
    assert (row["project_id"], row["channel"]) == ("p", "c")
    assert await _left("declare_associations", **declared) == []  # all of it was there

    relation = (await db.execute_fetchall("SELECT id FROM relations"))[0][0]
    entity = (await db.execute_fetchall("SELECT id FROM entities"))[0][0]
    (row,) = await _left("declare_associations", agent_id=A, retract={"relations": [relation]})
    assert _said(row) == ("declare_associations", A, [f"mem:{two}", f"mem:{one}"], 1, {"associations": {"retracted": 1}})
    (row,) = await _left("declare_associations", agent_id=A, retract={"mentions": [{"entity": entity, "ref": f"mem:{one}"}]})
    assert _said(row)[2:] == ([f"mem:{one}"], 1, {"associations": {"retracted": 1}})
    assert await _left("declare_associations", agent_id=A, retract={"relations": [relation]}) == []


async def _seed_two_agents() -> None:
    for agent in (A, B):
        await _store(f"{agent} one", agent)
        await _store(f"{agent} two", agent)
    await _call("archive_episode", agent_id=A, history=[], summary="an evening")
    await _call("update_profile", agent_id=A, profile="likes tea")
    await _call("declare_associations", agent_id=A, associations={
        "entities": [{"name": "Ada", "aliases": ["A."]}],
        "relations": [{"subject": "Ada", "predicate": "knows", "object": "Bo"}],
    })


@pytest.mark.asyncio
async def test_an_export_and_an_import_leave_counts_for_each_agent_and_never_the_file(db, tmp_path):
    await _seed_two_agents()
    file = str(tmp_path / "secret-file-name.jsonl")
    (row,) = await _left("export_memories", agent_id="", output_path=file)
    assert _said(row) == (
        "export_memories", "*", [], 6, {"counts": {"memories": 4, "episodes": 1, "profiles": 1, "entities": 2, "relations": 1}}
    )
    (row,) = await _left("export_memories", agent_id=B, output_path=str(tmp_path / "b.jsonl"))
    assert _said(row) == ("export_memories", B, [], 2, {"counts": {"memories": 2}})

    assert await _left("import_memories", input_path=file, dry_run=True) == []
    assert [r["detail"] for r in await _left("import_memories", input_path=file)] == [
        {"counts": {"profiles": 1, "skipped": 3}}  # the profile is written again; nothing else is
    ]
    assert await _left("import_memories", input_path=str(tmp_path / "b.jsonl")) == []  # all of it was there

    await _empty(db)
    rows = {row["agent_id"]: row for row in await _left("import_memories", input_path=file)}
    assert set(rows) == {A, B}
    assert rows[A]["refs"] == ["mem:1", "mem:2", "ep:1"] and rows[B]["refs"] == ["mem:3", "mem:4"]
    assert rows[A]["detail"] == {
        "counts": {"memories": 2, "episodes": 1, "profiles": 1, "entities": 2, "relations": 1}, "associations": {"aliases": 1}
    }
    assert (rows[A]["n"], rows[B]["n"], rows[B]["detail"]) == (8, 2, {"counts": {"memories": 2}})
    assert "secret-file-name" not in json.dumps(_rows())


@pytest.mark.asyncio
async def test_a_copy_into_another_agent_is_under_the_target_and_names_the_source(db):
    await _seed_two_agents()
    await _store(f"{A} one", B)
    pair = {"source_agent_id": A, "target_agent_id": B}
    assert await _left("merge_memories", **pair, dry_run=True) == []
    (row,) = await _left("merge_memories", **pair)
    copied = await db.execute_fetchall("SELECT max(id) FROM memories")
    assert _said(row) == (
        "merge_memories", B, [f"mem:{copied[0][0]}", "ep:2"], 7,
        {
            "mode": "copy", "associations": {"aliases": 1},
            "counts": {"memories": 1, "episodes": 1, "profiles": 1, "entities": 2, "relations": 1, "skipped": 1},
        },
    )
    assert row["other_agent_id"] == A
    assert await _left("merge_memories", **pair) == []  # nothing was copied


@pytest.mark.asyncio
async def test_a_move_leaves_a_row_for_the_source_while_it_keeps_records(db):
    kept, moved = await _store("both have this"), await _store("only the source has this")
    await _store("both have this", B)
    target, source = await _left("merge_memories", source_agent_id=A, target_agent_id=B, mode="move")
    assert _said(target) == ("merge_memories", B, [f"mem:{moved + 2}"], 1, {"mode": "move", "counts": {"memories": 1, "skipped": 1}})
    assert _said(source) == ("merge_memories", A, [f"mem:{moved}"], 1, {"mode": "move", "moved_out": True, "counts": {"memories": 1}})
    assert (target["other_agent_id"], source["other_agent_id"]) == (A, B)
    assert kept < moved and len([r for r in _rows() if r["agent_id"] == A]) == 3  # its stores stay


def _log_recall(agent: str) -> None:
    assert recall_log.write(
        tool="recall", agent_id=agent, project_id="", channel="", deep=False, query=f"asked by {agent}",
        args={}, returned=["mem:1"], ms=1.0, trace={"arms": ["mem:1"]},
    )


def _recall_agents() -> list[str]:
    conn = sqlite3.connect(recall_log.log_path())
    try:
        return [r[0] for r in conn.execute("SELECT agent_id FROM recall_log ORDER BY id")]
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_move_that_empties_its_source_takes_the_sources_history(db):
    await _store("goes along")
    _log_recall(A)
    _log_recall(B)
    (row,) = [r for r in await _moved_everything() if r["tool"] == "merge_memories"]
    assert (row["agent_id"], row["other_agent_id"], row["detail"]["mode"]) == (B, A, "move")
    assert [r["agent_id"] for r in _rows()] == [B] and _recall_agents() == [B]


async def _moved_everything() -> list[dict]:
    await _call("merge_memories", source_agent_id=A, target_agent_id=B, mode="move")
    return _rows()


@pytest.mark.asyncio
async def test_deleting_an_agent_leaves_one_row_of_counts_and_no_other_trace(db):
    await _seed_two_agents()
    await _call("merge_memories", source_agent_id=A, target_agent_id=B)
    _log_recall(A)
    _log_recall(B)
    await _call("delete_agent_data", agent_id=A)
    (row,) = [r for r in _rows() if r["agent_id"] == A]
    assert _said(row) == (
        "delete_agent_data", A, [], 7, {"counts": {"memories": 2, "episodes": 1, "profiles": 1, "entities": 2, "relations": 1}}
    )
    others = [r for r in _rows() if r["agent_id"] != A]
    assert {r["tool"] for r in others} == {"store", "merge_memories"}
    assert A not in json.dumps(others) and _recall_agents() == [B]


@pytest.mark.asyncio
async def test_deleting_an_agent_from_a_file_an_earlier_version_made_deletes_its_queries(db, caplog):
    conn = sqlite3.connect(recall_log.log_path())
    conn.execute(recall_log._SCHEMA)
    conn.close()
    conn = sqlite3.connect(recall_log.log_path())
    with conn:
        for agent in (A, B):
            conn.execute(
                "INSERT INTO recall_log (at, tool, agent_id, query, args, returned, ms, trace)"
                " VALUES ('2026-01-01T00:00:00Z', 'recall', ?, 'q', '{}', '[]', 1, x'')", (agent,),
            )
    conn.close()
    assert await recall_log.purge_agent(A) == 1 and "not purged" not in caplog.text
    assert _recall_agents() == [B]


# ---- Repairs -----------------------------------------------------------------------------


async def _insert(agent: str, content: str, **columns) -> int:
    values = {"agent_id": agent, "content": content, "source": "{}", "timestamp": "2026-08-01T00:00:00+00:00", **columns}
    conn = await get_db()
    cur = await conn.execute(
        f"INSERT INTO memories ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values())
    )
    await conn.commit()
    return cur.lastrowid


async def _needs_repair() -> dict[str, list[int]]:
    """For A a record to rewrite, one to delete and one with a bad time; for B one to rewrite."""
    return {
        A: [await _insert(A, "[Memory from bob] hello"), await _insert(A, "  "), await _insert(A, "timed", timestamp="nonsense")],
        B: [await _insert(B, "[Memory from bob] hello")],
    }


CHECKS = ["memory_annotation", "empty_content", "invalid_timestamp"]


@pytest.mark.asyncio
async def test_a_repair_of_every_agent_leaves_a_row_for_each_and_one_for_what_names_no_record(db):
    ids = await _needs_repair()
    assert await _left("check_health", checks=CHECKS) == []  # a report repairs nothing
    rows = {row["agent_id"]: row for row in await _left("check_health", checks=CHECKS, fix=True)}
    assert _said(rows[A])[2:] == ([f"mem:{ids[A][0]}", f"mem:{ids[A][1]}"], 2, {"checks": {"memory_annotation": 1, "empty_content": 1}})
    assert _said(rows[B])[2:] == ([f"mem:{ids[B][0]}"], 1, {"checks": {"memory_annotation": 1}})
    assert _said(rows["*"]) == ("check_health", "*", [], 1, {"checks": {"invalid_timestamp": 1}})
    assert len(rows) == 3
    assert await _left("check_health", checks=CHECKS, fix=True) == []  # nothing was left to repair


@pytest.mark.asyncio
async def test_a_repair_of_one_agent_leaves_one_row(db):
    ids = await _needs_repair()
    (row,) = await _left("check_health", agent_id=A, checks=CHECKS, fix=True)
    assert _said(row)[1:] == (
        A, [f"mem:{ids[A][0]}", f"mem:{ids[A][1]}"], 3,
        {"checks": {"memory_annotation": 1, "empty_content": 1, "invalid_timestamp": 1}},
    )


@pytest.mark.asyncio
async def test_a_record_two_repairs_wrote_is_one_record(db):
    # Its annotation goes first, and what is left is still past the cap.
    memory = await _insert(A, "[Memory from bob] " + "x" * (config.MAX_CONTENT_LENGTH + 9))
    (row,) = await _left("check_health", checks=["memory_annotation", "oversized_content"], fix=True)
    assert _said(row)[1:] == (A, [f"mem:{memory}"], 1, {"checks": {"memory_annotation": 1, "oversized_content": 1}})


@pytest.mark.asyncio
async def test_a_repair_that_failed_is_not_counted_and_one_that_committed_before_a_failure_is(db, monkeypatch):
    memory = await _insert(A, "[Memory from bob] hello")
    await _insert(A, "  ")

    async def raises(*_args, **_kw):
        raise RuntimeError("the check broke")

    broken = [c if c.name != "empty_content" else checks.Check(c.name, c.base_severity, True, raises) for c in checks.HEALTH_CHECKS]
    monkeypatch.setattr(checks, "HEALTH_CHECKS", broken)
    monkeypatch.setattr(server.checks_module, "null_embedding_count", raises)
    (row,) = await _left("check_health", checks=["memory_annotation", "empty_content"], fix=True)
    assert _said(row)[2:] == ([f"mem:{memory}"], 1, {"checks": {"memory_annotation": 1}})

    memory = await _insert(A, "[Memory from bob] again")
    from cpersona import maintenance_handlers

    monkeypatch.setattr(maintenance_handlers, "_after_repairs_commit", raises)
    before = len(_rows())
    with pytest.raises(RuntimeError, match="the check broke"):
        await server.registry._handlers["check_health"]({"checks": ["memory_annotation"], "fix": True})
    (row,) = _rows()[before:]
    assert row["refs"] == [f"mem:{memory}"]


def test_what_a_repair_put_right_is_read_from_the_outcome_it_reports():
    from cpersona.maintenance_handlers import _repaired

    def finding(check, **said):
        return _repaired({"type": check, "check": check, "repairable": 9, **said})

    assert finding("stale_pending_tasks") == 9  # no outcome of its own: what it said it could
    assert finding("schema_objects", fixed=True) == 1 and finding("schema_objects", fixed=False) == 0
    assert finding("empty_content", fixed=4) == 4
    assert finding("null_embedding", re_embedded=3) == 3 and finding("null_embedding", re_embedded=0) == 0
    assert finding("coarse_index", rebuilt=False) == 0
    assert finding("timestamp_format_drift", normalized=2) == 2
    assert finding("invalid_source_type", mapped=5) == 5 and finding("missing_blocks", built=6) == 6
    assert finding("sqlite_integrity") == 0  # it has no repair
    assert _repaired({"type": "check_crashed", "check": "empty_content"}) == 0


@pytest.mark.asyncio
async def test_a_deep_repair_leaves_a_row(db):
    short = await _insert(A, "ok")
    await _insert(A, "[Bob] said this", source=json.dumps({"type": "User", "id": "", "name": ""}))
    recoverable = (await _call("deep_check", agent_id=A, checks=["anonymous_source"]))["results"]["anonymous_source"]["recoverable"]
    rows = await _left("deep_check", agent_id=A, checks=["anonymous_source", "short_content"], fix=True)
    (row,) = rows
    want = {"short_content": 1, **({"anonymous_source": recoverable} if recoverable else {})}
    assert _said(row) == ("deep_check", A, [f"mem:{short}"], sum(want.values()), {"checks": want})
    assert await _left("deep_check", agent_id=A, checks=["short_content"]) == []


@pytest.mark.asyncio
async def test_the_checkup_command_is_named_as_the_way_in(db, monkeypatch):
    monkeypatch.setattr(database, "SKIP_BOOT_MIGRATIONS", False)  # put back after the command sets it
    await _needs_repair()
    await _insert(A, "ok")
    args = checkup._build_parser().parse_args(["--agent", A, "--deep", "--json"])
    await checkup._run(args)
    assert _rows() == []
    await get_db()
    args = checkup._build_parser().parse_args(["--agent", A, "--deep", "--fix", "--json"])
    await checkup._run(args)
    rows = _rows()
    assert [row["tool"] for row in rows] == ["check_health", "deep_check"]
    for row in rows:
        assert (row["via"], row["actor"]) == ("checkup", {"type": "System", "id": "checkup", "name": ""})
        assert row["agent_id"] == A


# ---- The ways in -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_gateway_is_named_as_the_way_in_and_leaves_no_row_of_its_own(db):
    memory = await _insert(A, "[Memory from bob] hello")
    (row,) = await _left("write_ops", op="lock_memory", args={"memory_id": memory, "agent_id": A})
    assert (row["tool"], row["via"], row["actor"]["id"]) == ("lock_memory", "gateway", A)
    await _call("write_ops", op="unlock_memory", args={"memory_id": memory, "agent_id": A})
    (row,) = await _left("destructive_ops", op="repair_health", args={"agent_id": A, "checks": ["memory_annotation"]})
    assert (row["tool"], row["via"]) == ("check_health", "gateway")
    assert (await _left("update_profile", agent_id=A, profile="tea"))[0]["via"] == "mcp"  # the gateway's name ended with it


async def _batch(*ops, **more) -> list[dict]:
    before = len(_rows())
    status, answer = await server._batch_writes({"agent_id": A, "ops": list(ops), **more})
    assert status == 200, answer
    return _rows()[before:]


@pytest.mark.asyncio
async def test_a_request_of_several_operations_leaves_one_row(db):
    edited, locked = await _store("to edit"), await _store("to keep", lock=True)
    await _store("there already")
    (row,) = await _batch(
        {"op": "add", "content": "new one"},
        {"op": "add", "content": "there already"},  # answered ok, and nothing was added
        {"op": "update", "memory_id": edited, "content": "edited"},
        {"op": "delete", "memory_id": locked},  # refused
        {"op": "add", "content": "new two"},
    )
    new = [r[0] for r in await db.execute_fetchall("SELECT id FROM memories WHERE content LIKE 'new %' ORDER BY id")]
    assert _said(row) == (
        "batch", A, [f"mem:{new[0]}", f"mem:{edited}", f"mem:{new[1]}"], 3, {"ops": {"add": 2, "update": 1}}
    )
    assert (row["via"], row["actor"]) == ("batch", AGENT_ACTOR)


@pytest.mark.asyncio
async def test_a_request_of_one_operation_leaves_the_row_of_its_tool(db):
    (row,) = await _batch({"op": "add", "content": "alone"}, project_id="p", channel="c")
    assert (row["tool"], row["via"], row["detail"], row["project_id"], row["channel"]) == (
        "store", "batch", {"result": "stored"}, "p", "c"
    )
    # Of two asked for and one done, the request is what is told.
    (row,) = await _batch({"op": "delete", "memory_id": 1}, {"op": "delete", "memory_id": 999})
    assert _said(row) == ("batch", A, ["mem:1"], 1, {"ops": {"delete": 1}})
    assert (row["project_id"], row["channel"]) == ("p", "c")


@pytest.mark.asyncio
async def test_a_request_that_reached_two_projects_names_neither(db):
    one, two = await _store("one", project_id="p"), await _store("two", project_id="q")
    (row,) = await _batch({"op": "delete", "memory_id": one}, {"op": "delete", "memory_id": two})
    assert (row["n"], row["project_id"]) == (2, "")


@pytest.mark.asyncio
async def test_a_dry_run_and_a_request_that_changed_nothing_leave_no_row(db):
    memory = await _store("there already")
    ops = [
        {"op": "add", "content": "new"}, {"op": "add", "content": "there already"},
        {"op": "update", "memory_id": memory, "content": "x"}, {"op": "delete", "memory_id": memory},
    ]
    assert await _batch(*ops, dry_run=True) == []
    assert await _batch(ops[0], dry_run=True) == []
    assert await _batch({"op": "delete", "memory_id": 999}, {"op": "add", "content": "there already"}) == []


@pytest.mark.asyncio
async def test_the_repair_route_is_named_as_the_api(db):
    await _insert(A, "[Memory from bob] hello")
    status, answer = await server._repair(["memory_annotation"], True, False)
    assert status == 200 and _rows() == []
    status, answer = await server._repair(["memory_annotation"], False, False)
    assert status == 200, answer
    assert [(r["tool"], r["via"], r["agent_id"]) for r in _rows()] == [("check_health", "batch", A)]


# ---- What leaves nothing -----------------------------------------------------------------


async def _every_write(memory: int, episode: int, tmp_path, **more) -> dict[str, int]:
    """Each write tool once, on records that are there, with ``more`` among its arguments:
    how many rows each left."""
    left = {}
    for tool, arguments in (
        ("check_health", {"checks": ["memory_annotation"], "fix": True}),
        ("store", {"agent_id": A, "content": "another", "lock": True, "associations": {"entities": [{"name": "Z"}]}}),
        ("update_memory", {"agent_id": A, "memory_id": memory, "content": "changed"}),
        ("lock_memory", {"agent_id": A, "memory_id": memory}),
        ("unlock_memory", {"agent_id": A, "memory_id": memory}),
        ("declare_associations", {"agent_id": A, "associations": {"entities": [{"name": "Y"}]}}),
        ("archive_episode", {"agent_id": A, "history": [], "summary": "another evening"}),
        ("update_profile", {"agent_id": A, "profile": "tea"}),
        ("export_memories", {"agent_id": A, "output_path": str(tmp_path / "out.jsonl")}),
        ("import_memories", {"input_path": str(tmp_path / "out.jsonl"), "target_agent_id": "history-c"}),
        ("deep_check", {"agent_id": A, "checks": ["short_content"], "fix": True}),
        ("delete_memory", {"agent_id": A, "memory_id": memory}),
        ("delete_episode", {"agent_id": A, "episode_id": episode}),
        ("merge_memories", {"source_agent_id": A, "target_agent_id": B, "mode": "move"}),
        ("delete_agent_data", {"agent_id": B}),
    ):
        before = _written()
        await _call(tool, **arguments, **({} if tool == "export_memories" else more))  # it takes no session_key
        left[tool] = _written() - before
    assert left.keys() == recall_log.RECORDED - {"organize_folders"}
    return left


async def _some_records() -> tuple[int, int]:
    memory = await _insert(A, "[Memory from bob] hello")
    await _insert(A, "ok")
    episode = (await _call("archive_episode", agent_id=A, history=[], summary="an evening"))["episode_id"]
    return memory, episode


@pytest.mark.asyncio
async def test_a_paused_session_leaves_no_row_and_the_others_do(db, tmp_path):
    memory, episode = await _some_records()
    session.pause_for("quiet", True, 600)
    left = await _every_write(memory, episode, tmp_path, session_key="quiet")
    assert {tool for tool, n in left.items() if n} == {"export_memories"}
    # A keyless pause is the one an export meets.
    session.pause_for(*session.resolve_session_key(None), 600)
    assert await _left("export_memories", agent_id=A, output_path=str(tmp_path / "out.jsonl")) == []
    session.reset_pauses_for_tests()
    left = await _every_write(memory, episode, tmp_path)
    assert {tool for tool, n in left.items() if n != 1} == set()


@pytest.mark.asyncio
async def test_a_call_that_changed_nothing_leaves_no_row(db):
    memory = await _store("mine", lock=True)
    foreign = await _store("theirs", B)
    before = len(_rows())
    for tool, arguments in (
        ("store", {"agent_id": A, "content": "  "}),
        ("update_memory", {"agent_id": A, "memory_id": memory, "content": "x"}),  # locked
        ("update_memory", {"agent_id": A, "memory_id": 999, "content": "x"}),
        ("delete_memory", {"agent_id": A, "memory_id": memory}),
        ("delete_memory", {"agent_id": A, "memory_id": foreign}),
        ("lock_memory", {"agent_id": A, "memory_id": foreign}),
        ("unlock_memory", {"agent_id": A, "memory_id": 999}),
        ("delete_episode", {"agent_id": A, "episode_id": 999}),
        ("archive_episode", {"agent_id": A, "history": [], "summary": ""}),
        ("update_profile", {"agent_id": A, "profile": " "}),
        ("declare_associations", {"agent_id": A, "associations": {"entities": [{"name": ""}]}}),
        ("store", {"agent_id": A, "content": "half a \ud800 pair"}),
        ("merge_memories", {"source_agent_id": "nobody", "target_agent_id": A}),
        ("recall", {"agent_id": A, "query": "mine"}),
        ("reconstruct", {"agent_id": A, "query": "mine"}),
        ("calibrate_threshold", {"agent_id": A}),
        ("deep_check", {"agent_id": A, "fix": True, "checks": ["short_content"]}),
    ):
        await _call(tool, **arguments)
        assert len(_rows()) == before, tool


@pytest.mark.asyncio
async def test_a_failed_export_leaves_no_row(db, tmp_path, monkeypatch):
    await _store("mine")
    before = len(_rows())

    def full(*_args):
        raise OSError("disk full")

    monkeypatch.setattr("cpersona.admin_handlers.os.replace", full)
    with pytest.raises(OSError):
        await _call("export_memories", agent_id=A, output_path=str(tmp_path / "out.jsonl"))
    assert len(_rows()) == before


@pytest.mark.asyncio
async def test_a_call_the_access_table_refuses_leaves_no_row(db, tmp_path):
    memory = await _store("theirs", B)
    before = len(_rows())
    acl.activate(_table(tmp_path, {A: "read-write"}))
    token = acl.set_principal(acl.Principal(client_id="reader"))
    try:
        answer = await server.registry._handlers["delete_memory"]({"agent_id": B, "memory_id": memory})
        assert answer["ok"] is False and len(_rows()) == before
        await _store("mine")
    finally:
        acl.reset_principal(token)
    assert _rows()[-1]["client_id"] == "reader" and len(_rows()) == before + 1


def _table(tmp_path, grants: dict):
    path = tmp_path / "acl.json"
    path.write_text(json.dumps({"clients": [{"client_id": "reader", "token": "t" * 40, "grants": grants}]}))
    path.chmod(0o600)
    return acl.load_config(str(path))


# ---- The tools it covers -----------------------------------------------------------------


def test_every_tool_that_can_write_is_recorded_or_says_why_not():
    probes = ({}, {"agent_id": A}, {"fix": True}, {"apply": True}, {"source_agent_id": A, "target_agent_id": B, "mode": "move"})
    classified = {**acl.ACL_CLASSIFICATION, **acl.CONDITIONAL_CLASSIFICATION}
    writing = {
        name for name, demands in classified.items()
        if any(required >= acl.PERM_WRITE for probe in probes for _agent, required in demands(probe))
    }
    assert {"store", "check_health", "check_update", "organize_folders"} <= writing  # the probe sees them
    assert writing == recall_log.RECORDED | set(recall_log.EXCLUDED)
    assert not recall_log.RECORDED & set(recall_log.EXCLUDED)


# ---- What a row may hold -----------------------------------------------------------------

MARK = "zebracorn"

_EVERYTHING = '''
import asyncio, sys
from cpersona import server
from cpersona.database import close_db

A, B, MARK, out = "history-a", "history-b", sys.argv[1], sys.argv[2]

async def call(tool, **arguments):
    answer = await server.registry._handlers[tool](arguments)
    assert answer.get("ok") is not False, (tool, answer)
    return answer

async def main():
    memory = (await call("store", agent_id=A, content=f"{MARK} first", metadata={"note": MARK}, source={"type": "User", "id": MARK, "name": MARK},
        lock=True, associations={"entities": [{"name": MARK, "aliases": [f"{MARK} two"]}]}))["id"]
    await call("unlock_memory", agent_id=A, memory_id=memory)
    await call("update_memory", agent_id=A, memory_id=memory, content=f"{MARK} edited")
    episode = (await call("archive_episode", agent_id=A, history=[], summary=f"{MARK} evening", keywords=MARK))["episode_id"]
    await call("update_profile", agent_id=A, profile=MARK)
    await call("declare_associations", agent_id=A, associations={"relations": [{"subject": MARK, "predicate": MARK, "object": f"mem:{memory}"}]})
    folders = {"agent_id": A, "operations": [
        {"op": "create", "path": [MARK]}, {"op": "create", "path": [MARK]}, {"op": "create", "path": ["empty"]},
        {"op": "file", "ref": f"mem:{memory}", "path": [MARK]}, {"op": "file", "ref": f"ep:{episode}", "path": [MARK]},
        {"op": "unfile", "ref": f"ep:{episode}"}, {"op": "rename", "path": ["empty"], "name": "still"},
        {"op": "delete", "path": ["still"]}, {"op": "delete", "path": ["nowhere"]}]}
    await call("organize_folders", **folders)
    await call("organize_folders", agent_id=A, operations=[{"op": "create", "path": [MARK]}])
    await call("store", agent_id=A, content=f"{MARK} filed", folder=[MARK])
    await call("store", agent_id=A, content=f"{MARK} not filed", folder=["nowhere"])
    await call("export_memories", agent_id=A, output_path=f"{out}/{MARK}.jsonl")
    await call("import_memories", input_path=f"{out}/{MARK}.jsonl", target_agent_id=B)
    await call("merge_memories", source_agent_id=A, target_agent_id=f"{B}2")
    await call("store", agent_id=A, content=f"{MARK} " * 9000)
    await call("check_health", fix=True)
    await call("deep_check", agent_id=A, fix=True)
    await call("delete_memory", agent_id=A, memory_id=memory)
    await call("delete_episode", agent_id=A, episode_id=episode)
    await call("store", agent_id="history-d", content=f"{MARK} to go")
    await call("delete_agent_data", agent_id="history-d")
    await close_db()

asyncio.run(main())
'''


@pytest.fixture(scope="module")
def everything(tmp_path_factory):
    """A store of its own that every write tool ran on, with declared folders on, every
    text, name and file name carrying one word."""
    out = tmp_path_factory.mktemp("everything")
    env = {
        **os.environ, "CPERSONA_DB_PATH": str(out / "store.db"), "CPERSONA_DECLARED_FOLDERS": "true", "HOME": str(out),
        "PYTHONPATH": str(ROOT),
    }
    done = subprocess.run(
        [sys.executable, "-c", _EVERYTHING, MARK, str(out)], env=env, cwd=out, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    return out


def test_no_text_of_a_record_nor_its_hash_reaches_the_file(everything):
    conn = sqlite3.connect((everything / "store.db.recall-log.db").as_uri() + "?mode=ro", uri=True)
    tools = {r[0] for r in conn.execute("SELECT tool FROM write_log")}
    conn.close()
    assert tools >= recall_log.RECORDED - {"lock_memory", "check_health", "deep_check"}
    written = b"".join(p.read_bytes() for p in sorted(everything.glob("store.db.recall-log.db*")))
    assert b"write_log" in written and MARK.encode() in (everything / "store.db").read_bytes()
    assert MARK.encode() not in written.lower()
    for text in (MARK, f"{MARK} first", f"{MARK} edited", f"{MARK} evening"):
        digest = hashlib.sha256(text.encode())
        assert digest.digest() not in written and digest.hexdigest().encode() not in written


def test_what_is_done_to_folders_is_counted_without_their_names(everything):
    conn = sqlite3.connect((everything / "store.db.recall-log.db").as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT tool, refs, n, detail FROM write_log ORDER BY id")]
    conn.close()
    (organised,) = [r for r in rows if r["tool"] == "organize_folders"]  # the second call changed nothing
    assert json.loads(organised["refs"]) == ["mem:1", "ep:1"]
    assert organised["n"] == 7  # two made, one renamed, one deleted, two filed, one taken out
    assert json.loads(organised["detail"]) == {"ops": {"add": 2, "update": 1, "delete": 1}, "filed": 2}
    filed = [json.loads(r["detail"]).get("filed") for r in rows if r["tool"] == "store"]
    assert filed[:3] == [None, True, None]
    (copied,) = [r for r in rows if r["tool"] == "merge_memories"]
    assert json.loads(copied["detail"])["counts"]["folders"] == 1


@pytest.mark.asyncio
async def test_what_a_handler_says_beyond_the_list_is_left_out_and_a_preview_says_nothing(db):
    async with recall_log.recording("update_memory", actor=AGENT_ACTOR):
        recall_log.changed(A, ["mem:1"], content="the kettle is blue", mode="the kettle", chars_after=3)
    (row,) = _rows()
    assert (row["detail"], row["n"]) == ({"chars_after": 3}, 1)
    token = session.PREVIEW.set(True)
    try:
        async with recall_log.recording("update_memory", actor=AGENT_ACTOR):
            recall_log.changed(A, ["mem:1"], chars_after=3)
    finally:
        session.PREVIEW.reset(token)
    assert len(_rows()) == 1


def test_a_row_keeps_only_the_named_flags_counts_and_words():
    assert recall_log._kept(
        {
            "result": "stored", "mode": "a sentence", "lock": True, "chars_after": "seven", "text": "x", "content": 3,
            "counts": {"memories": 2, "episodes": 0, "names": 4, "profiles": "x"}, "associations": "Ada",
            "checks": {"empty_content": 1, "short_content": 2, "Ada": 3}, "ops": {"add": 1},
        }
    ) == {
        "result": "stored", "lock": True, "counts": {"memories": 2}, "checks": {"empty_content": 1, "short_content": 2},
        "ops": {"add": 1},
    }


@pytest.mark.asyncio
async def test_a_row_names_the_first_hundred_records_and_counts_them_all(db, tmp_path):
    for i in range(103):
        await _insert(A, f"record {i}")
    (row,) = await _left("merge_memories", source_agent_id=A, target_agent_id=B)
    assert row["refs"] == [f"mem:{i}" for i in range(104, 204)]
    assert (row["n"], row["detail"]["refs_dropped"]) == (103, 3)


@pytest.mark.asyncio
async def test_each_table_keeps_its_own_newest_rows(db, monkeypatch):
    monkeypatch.setattr(recall_log, "WRITES_KEPT", 3)
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 2)
    for i in range(5):
        await _store(f"record {i}")
        _log_recall(A)
    assert [r["refs"] for r in _rows()] == [["mem:3"], ["mem:4"], ["mem:5"]]
    assert _recall_agents() == [A, A]


def test_the_cap_is_five_thousand():
    assert recall_log.WRITES_KEPT == 5000


@pytest.mark.asyncio
async def test_the_id_of_a_purged_row_is_not_used_again(db):
    await _store("mine")
    last = _rows()[-1]["id"]
    await recall_log.purge_agent(A)
    await _store("theirs", B)
    assert _rows()[0]["id"] == last + 1


# ---- What it must not disturb ------------------------------------------------------------


async def _script(tmp_path) -> str:
    """The answers of every write tool, in order, on an empty store."""
    conn = await get_db()
    await _empty(conn)
    answers = []
    handlers = server.registry._handlers

    async def call(tool, **arguments):
        answers.append(await handlers[tool](arguments))
        return answers[-1]

    memory = (await call("store", agent_id=A, content="one", lock=True, associations={"entities": [{"name": "Z", "aliases": ["z2"]}]}))["id"]
    await call("store", agent_id=A, content="one", lock=True)
    await call("unlock_memory", agent_id=A, memory_id=memory)
    await call("update_memory", agent_id=A, memory_id=memory, content="two")
    await call("archive_episode", agent_id=A, history=[], summary="s" * (config.MAX_CONTENT_LENGTH + 1))
    await call("update_profile", agent_id=A, profile="tea")
    await call("declare_associations", agent_id=A, anchor_ref=f"mem:{memory}", associations={"relations": [{"subject": "Z", "predicate": "p", "object": "Q"}]})
    await call("declare_associations", agent_id=A, retract={"relations": [1]})
    await call("export_memories", agent_id=A, output_path=str(tmp_path / "same.jsonl"))
    await call("import_memories", input_path=str(tmp_path / "same.jsonl"), target_agent_id=B)
    await call("write_ops", op="lock_memory", args={"agent_id": A, "memory_id": memory})
    answers.append(await server._batch_writes({"agent_id": A, "ops": [{"op": "add", "content": "[Memory from x] three"}, {"op": "delete", "memory_id": 99}]}))
    await _insert(A, "ok")
    await call("deep_check", agent_id=A, checks=["short_content"], fix=True)
    await call("merge_memories", source_agent_id=A, target_agent_id="history-c", mode="move")
    await call("delete_memory", agent_id="history-c", memory_id=99)
    await call("delete_episode", episode_id=2)
    await call("delete_agent_data", agent_id=B)
    await call("check_health", checks=["empty_content", "memory_annotation"], fix=True)
    # The size of the store's own file grows from one run to the next.
    return re.sub(r'_bytes": \d+', '_bytes": 0', json.dumps(answers, default=str))


@pytest.mark.asyncio
async def test_the_answers_are_the_ones_given_without_a_history(db, tmp_path, monkeypatch):
    kept = await _script(tmp_path)
    assert _written() >= 15
    _forget_file()
    monkeypatch.setattr(recall_log, "changed", lambda *_a, **_kw: None)
    without = await _script(tmp_path)
    assert _rows() == [] and kept == without


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_written_loses_the_row_and_not_the_write(db, monkeypatch, caplog):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.05)
    await _store("before")
    holder = sqlite3.connect(recall_log.log_path())
    try:
        holder.execute("BEGIN IMMEDIATE")
        answer = await _call("store", agent_id=A, content="while it was held")
        assert answer["result"] == "stored" and recall_log.dropped() == 1
        holder.rollback()
    finally:
        holder.close()
    assert len(_rows()) == 1
    _forget_file()
    Path(recall_log.log_path()).write_bytes(b"not a database, whatever its name says" * 100)
    answer = await _call("store", agent_id=A, content="while it was broken")
    assert answer["result"] == "stored" and recall_log.dropped() == 2
    assert "history of a write not kept" in caplog.text and "broken" not in caplog.text


@pytest.mark.asyncio
async def test_the_event_loop_does_not_wait_for_the_file(db, monkeypatch):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.4)
    monkeypatch.setattr(config, "RECALL_LOG", True)
    await _store("the kettle is blue")
    holder = sqlite3.connect(recall_log.log_path())
    try:
        holder.execute("BEGIN IMMEDIATE")
        for call in (
            _call("store", agent_id=A, content="held"),
            _call("recall", agent_id=A, query="kettle"),
            _call("reconstruct", agent_id=A, query="kettle"),
        ):
            loop = asyncio.get_running_loop()
            running, longest, last = asyncio.ensure_future(call), 0.0, loop.time()
            while not running.done():
                await asyncio.sleep(0.005)
                longest, last = max(longest, loop.time() - last), loop.time()
            await running
            assert longest < 0.3, f"the loop stood still for {longest:.2f}s"
    finally:
        holder.close()


def test_the_table_of_recalls_is_the_one_2_6_reads():
    # The statement 2.6 creates the table with; a server of that version reads and
    # writes the same file.
    assert recall_log._SCHEMA == """
CREATE TABLE IF NOT EXISTS recall_log (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    tool TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '',
    deep INTEGER NOT NULL DEFAULT 0,
    query TEXT NOT NULL,
    args TEXT NOT NULL,
    returned TEXT NOT NULL,
    ms REAL NOT NULL,
    trace BLOB NOT NULL
)
"""


@pytest.mark.asyncio
async def test_a_file_with_only_writes_is_one_2_6_can_read(db):
    await _store("mine")
    conn = sqlite3.connect(Path(recall_log.log_path()).as_uri() + "?mode=ro", uri=True)
    try:
        # Its two reads: the list, and one call.
        cols = "id, at, tool, agent_id, project_id, channel, deep, query, returned, ms"
        assert conn.execute(f"SELECT {cols} FROM recall_log ORDER BY id DESC").fetchall() == []
        assert conn.execute("SELECT * FROM recall_log WHERE id = ?", (1,)).fetchone() is None
    finally:
        conn.close()


# ---- Reading it --------------------------------------------------------------------------


def _get(scope=None, **q):
    code, out = web.answer(database.DB_PATH, "/api/recalls", {k: str(v) for k, v in q.items()}, "store.db", scope)
    return out if code == 200 else (code, out)


def _put(table: str, at: str, **columns) -> None:
    """A row with a time of its own."""
    base = (
        {"tool": "recall", "agent_id": A, "query": "where is the kettle", "args": "{}", "returned": '["mem:12"]', "ms": 2.5,
         "trace": zlib.compress(b'{"arms": ["mem:12", "mem:3"]}')}
        if table == "recall_log"
        else {"tool": "store", "via": "mcp", "actor": json.dumps(AGENT_ACTOR), "agent_id": A, "refs": "[]", "n": 1}
    )
    row = {**base, "at": f"2026-12-01T00:00:{at}Z", **columns}
    with recall_log._to_write(recall_log.log_path()) as conn:
        conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


@pytest.mark.asyncio
async def test_a_page_mixes_the_two_by_time_with_what_each_says(db, monkeypatch):
    monkeypatch.setattr(config, "RECALL_LOG", True)
    memory = await _store("the kettle is blue")
    _forget_file()
    _put("write_log", "01", refs=json.dumps([f"mem:{memory}", "ep:9"]), n=2, detail='{"result": "stored"}', project_id="p", channel="c")
    _put("recall_log", "02", project_id="p", channel="c", deep=1)
    out = _get(kind="all")
    assert out == {
        "rows": [
            {
                "kind": "recall", "id": 1, "at": "2026-12-01T00:00:02Z", "tool": "recall", "agent_id": A, "project_id": "p",
                "channel": "c", "deep": True, "query": "where is the kettle", "returned": 1, "ms": 2.5,
            },
            {
                "kind": "write", "id": 1, "at": "2026-12-01T00:00:01Z", "tool": "store", "via": "mcp", "actor": AGENT_ACTOR,
                "agent_id": A, "project_id": "p", "channel": "c", "refs": [f"mem:{memory}", "ep:9"], "n": 2,
                "detail": {"result": "stored"},
                "records": {
                    f"mem:{memory}": {"kind": "mem", "id": memory, "text": "the kettle is blue", "missing": False},
                    "ep:9": {"kind": "ep", "id": 9, "text": None, "missing": True},
                },
            },
        ],
        "next": None,
        "recording": {"recalls": True, "writes": True},
        "dropped": 0,
    }
    assert [r["kind"] for r in _get(kind="write")["rows"]] == ["write"]
    monkeypatch.setattr(config, "RECALL_LOG", False)
    assert _get(kind="write")["recording"] == {"recalls": False, "writes": True}


@pytest.mark.asyncio
async def test_the_pages_make_up_the_whole_history_once_and_in_order(db):
    for i in range(6):  # three of each in the same second, then one of each in the next
        _put("write_log", "05" if i < 3 else "06", refs=f'["mem:{i}"]')
        _put("recall_log", "05" if i < 3 else "06")
    whole = [(r["at"], r["kind"], r["id"]) for r in _get(kind="all", limit=200)["rows"]]
    assert len(set(whole)) == 12 and whole == sorted(whole, reverse=True)
    for size in (1, 2, 5, 12):
        paged, before = [], ""
        while True:
            out = _get(kind="all", limit=size, **({"before": before} if before else {}))
            paged += [(r["at"], r["kind"], r["id"]) for r in out["rows"]]
            assert len(out["rows"]) <= size
            if out["next"] is None:
                break
            before = out["next"]
        assert paged == whole, size
    # Recalls alone, from a cursor, are a page of the same shape.
    out = _get(kind="recall", before=_get(kind="all", limit=1)["next"])
    assert [r["kind"] for r in out["rows"]] == ["recall"] * 6 and out["next"] is None


@pytest.mark.asyncio
async def test_a_page_holds_at_most_two_hundred_rows(db):
    for _ in range(201):
        _put("write_log", "05")
    assert len(_get(kind="write", limit=5000)["rows"]) == 200
    assert len(_get(kind="write")["rows"]) == 50
    assert len(_get(kind="write", limit=0)["rows"]) == 1


@pytest.mark.asyncio
async def test_only_the_first_three_records_are_described(db):
    _put("write_log", "05", refs=json.dumps([f"mem:{i}" for i in range(5)]))
    assert list(_get(kind="write")["rows"][0]["records"]) == ["mem:0", "mem:1", "mem:2"]


@pytest.mark.asyncio
async def test_a_reference_finds_the_writes_that_name_it_and_the_recalls_whose_trace_does(db):
    _put("write_log", "01", refs='["mem:12"]')
    _put("write_log", "02", refs='["mem:1", "ep:12"]')
    _put("recall_log", "03")
    assert [(r["kind"], r["id"]) for r in _get(kind="all", q="mem:12")["rows"]] == [("recall", 1), ("write", 1)]
    assert _get(kind="all", q="mem:12")["rows"][0]["returned_ref"] is True
    assert _get(kind="all", q="mem:3")["rows"][0]["returned_ref"] is False
    assert [(r["kind"], r["id"]) for r in _get(kind="all", q=" mem:1 ")["rows"]] == [("write", 2)]
    # A text can only be in a question.
    assert [r["kind"] for r in _get(kind="all", q="KETTLE")["rows"]] == ["recall"]
    assert _get(kind="write", q="mem")["rows"] == _get(kind="write", q='mem:1", "ep:12')["rows"] == []


@pytest.mark.asyncio
async def test_a_page_of_one_tool_and_of_one_agent_is_full(db):
    for i in range(9):
        _put("write_log", "05", tool="delete_memory" if i % 3 == 0 else "store", agent_id=B if i == 3 else A)
    _put("write_log", "06", tool="merge_memories", agent_id=A, other_agent_id=B)
    _put("recall_log", "07", tool="reconstruct")
    _put("recall_log", "07", agent_id=B)
    first = _get(kind="all", tool="delete_memory", limit=2)
    assert [r["id"] for r in first["rows"]] == [7, 4] and first["next"]
    rest = _get(kind="all", tool="delete_memory", limit=2, before=first["next"])
    assert [r["id"] for r in rest["rows"]] == [1] and rest["next"] is None
    assert [r["tool"] for r in _get(kind="all", tool="merge_memories,reconstruct")["rows"]] == ["reconstruct", "merge_memories"]
    assert [(r["kind"], r["id"]) for r in _get(kind="all", agent=B)["rows"]] == [("recall", 2), ("write", 10), ("write", 4)]
    # The answer without a kind takes the same two.
    assert [r["id"] for r in _get(agent=B)["rows"]] == [2] and [r["id"] for r in _get(tool="reconstruct")["rows"]] == [1]


@pytest.mark.asyncio
async def test_a_viewer_reads_the_writes_of_the_agents_they_read_on_both_sides(db):
    _put("write_log", "01", client_id="desk")
    _put("write_log", "02", agent_id=B)
    _put("write_log", "03", tool="merge_memories", other_agent_id=B)
    _put("write_log", "04", tool="export_memories", agent_id="*")
    _put("recall_log", "05", agent_id=B)

    def ids(scope, **q):
        return [(r["kind"], r["id"]) for r in _get(scope, kind="all", **q)["rows"]]

    whole = [("recall", 1), ("write", 4), ("write", 3), ("write", 2), ("write", 1)]
    assert ids(None) == ids(Scope(None)) == ids(Scope({"*": acl.PERM_READ})) == whole
    assert ids(Scope({A: acl.PERM_READ})) == [("write", 1)]
    assert ids(Scope({A: acl.PERM_READ, B: acl.PERM_READ})) == [("recall", 1), ("write", 3), ("write", 2), ("write", 1)]
    assert ids(Scope({A: acl.PERM_READ}), agent="*") == []
    # A page that has only hidden rows after it is the last one.
    assert _get(Scope({A: acl.PERM_READ}), kind="all", limit=1)["next"] is None
    assert _get(None, kind="write")["rows"][-1]["client_id"] == "desk"
    assert "client_id" not in _get(Scope({A: acl.PERM_READ, B: acl.PERM_READ}), kind="write")["rows"][-1]


@pytest.mark.asyncio
async def test_a_record_the_viewer_cannot_read_is_not_described(db):
    theirs = await _store("theirs alone", B)
    _forget_file()
    _put("write_log", "01", refs=json.dumps([f"mem:{theirs}"]))
    assert _get(kind="write")["rows"][0]["records"][f"mem:{theirs}"]["text"] == "theirs alone"
    assert _get(Scope({A: acl.PERM_READ}), kind="write")["rows"][0]["records"][f"mem:{theirs}"]["missing"] is True


@pytest.mark.asyncio
async def test_a_request_that_is_not_well_formed_is_refused(db):
    await _store("mine")
    for q in ({"kind": "writes"}, {"kind": "all", "before": "yesterday"}, {"kind": "all", "before": "x|all|1"},
              {"kind": "all", "before": "x|write|one"}, {"kind": "all", "before": f"x|write|{2**63}"},
              {"kind": "all", "limit": "many"}):
        assert _get(**q)[0] == 400, q


@pytest.mark.asyncio
async def test_without_a_file_a_page_is_empty_and_says_what_is_kept(db):
    assert _get(kind="all") == {"rows": [], "next": None, "recording": {"recalls": False, "writes": True}, "dropped": 0}


@pytest.mark.asyncio
async def test_a_file_an_earlier_version_made_is_read_as_its_recalls(db):
    conn = sqlite3.connect(recall_log.log_path())
    conn.execute(recall_log._SCHEMA)
    conn.close()
    assert _get(kind="all")["rows"] == [] and _get(kind="write")["rows"] == []


@pytest.mark.asyncio
async def test_the_answer_without_a_kind_is_the_one_it_was(db, monkeypatch):
    # The dashboard's page asks this way. The file of the writes is no log of recalls.
    await _store("mine")
    assert _get(q="", limit=200, offset=0) == {"exists": False, "rows": [], "total": 0}
    _put("recall_log", "09")
    _put("recall_log", "01")  # written later by a clock that was set back
    row = {
        "tool": "recall", "agent_id": A, "project_id": "", "channel": "", "deep": False, "query": "where is the kettle",
        "returned": 1, "ms": 2.5,
    }
    want = {
        "exists": True,
        "rows": [{"id": 2, "at": "2026-12-01T00:00:01Z", **row}, {"id": 1, "at": "2026-12-01T00:00:09Z", **row}],
        "total": 2,
    }
    assert json.dumps(_get()) == json.dumps(want) == json.dumps(_get(kind="recall"))
    assert _get(limit=1, offset=1)["rows"] == want["rows"][1:]
    # Recalls are being kept, though an agent's deletion left none.
    await recall_log.purge_agent(A)
    assert _get()["exists"] is False
    monkeypatch.setattr(config, "RECALL_LOG", True)
    assert _get() == {"exists": True, "rows": [], "total": 0}


@pytest.mark.asyncio
async def test_the_read_api_answers_what_could_not_be_kept(db, monkeypatch):
    def broken(_path):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(recall_log, "_connect", broken)
    await _store("lost")
    assert _get(kind="all")["dropped"] == 1


def test_the_health_check_says_what_the_file_holds():
    (held,) = [p.holds for p in checks.owned_paths() if p.path == recall_log.log_path()]
    assert "records were written" in held and "queries" in held
