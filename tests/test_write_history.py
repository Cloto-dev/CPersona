"""The history of writes (2.7): one row for each call that changed records, without their text.

A row says when, through which tool and which way in, for which agent, which records by
reference and how many. These tests drive the tools as a client reaches them (the
registry's handlers, the gateways, the write routes, the checkup command) and pin what
each leaves, what leaves nothing, that the answers are the ones given without it, and
that no text of any record reaches the file.
"""

import asyncio
import functools
import hashlib
import itertools
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

import pytest
import pytest_asyncio

from cpersona import acl, batch, checks, checkup, coarse_index, config, database, folders, recall_log, server, session, vector
from cpersona.dashboard import store, web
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


def _sent(arguments: dict) -> dict:
    """``arguments`` as a client's request brings them."""
    return json.loads(json.dumps(arguments))


async def _call(tool: str, **arguments) -> dict:
    return await server.registry._handlers[tool](_sent(arguments))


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
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", row["at"])


@pytest.mark.asyncio
async def test_a_row_carries_the_time_its_write_was_made(db):
    def now() -> str:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    before = now()
    await _store("the kettle is blue")
    _log_recall(A)
    after = now()
    conn = sqlite3.connect(recall_log.log_path())
    try:
        recalled = conn.execute("SELECT at FROM recall_log").fetchone()[0]
    finally:
        conn.close()
    assert before <= _rows()[0]["at"] <= after and before <= recalled <= after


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
async def test_a_text_that_was_cut_is_said_to_have_been(db):
    (row,) = await _left("store", agent_id=A, content="y" * (config.MAX_CONTENT_LENGTH + 5))
    assert row["detail"] == {"result": "stored", "truncated": True}
    (row,) = await _left("update_profile", agent_id=A, profile="y" * (config.MAX_PROFILE_LENGTH + 5))
    assert row["detail"] == {"chars_after": config.MAX_PROFILE_LENGTH, "truncated": True}
    long = "z" * (config.MAX_CONTENT_LENGTH + 1)
    (row,) = await _left("archive_episode", agent_id=A, history=[], summary="an evening", keywords=long)
    assert row["detail"] == {"truncated": True}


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
        ("unlock_memory", mem, {"was_locked": False}),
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


@pytest.mark.asyncio
async def test_a_removed_relation_between_records_names_both_and_its_evidence(db):
    memory, seen_in = await _store("a record"), await _store("where it is said")
    evening = (await _call("archive_episode", agent_id=A, history=[], summary="an evening"))["episode_id"]
    declared = {"relations": [{"subject": f"mem:{memory}", "predicate": "came before", "object": f"ep:{evening}"}]}
    (row,) = await _left("declare_associations", agent_id=A, anchor_ref=f"mem:{seen_in}", associations=declared)
    named = [f"mem:{seen_in}", f"mem:{memory}", f"ep:{evening}"]
    assert _said(row)[2:] == (named, 1, {"associations": {"relations": 1}})
    relation = (await db.execute_fetchall("SELECT id FROM relations"))[0][0]
    (row,) = await _left("declare_associations", agent_id=A, retract={"relations": [relation]})
    assert _said(row)[2:] == (named[1:] + named[:1], 1, {"associations": {"retracted": 1}})
    # A relation and a mention taken back in one call.
    declared = {"entities": [{"name": "Ada"}], "relations": [{"subject": "Ada", "predicate": "knows", "object": "Bo"}]}
    said = await _call("declare_associations", agent_id=A, anchor_ref=f"mem:{seen_in}", associations=declared)
    mention = {"entity": said["entities"][0]["id"], "ref": f"mem:{seen_in}"}
    (row,) = await _left(
        "declare_associations", agent_id=A, retract={"relations": said["relations"], "mentions": [mention]}
    )
    assert _said(row)[2:] == ([f"mem:{seen_in}"], 2, {"associations": {"retracted": 2}})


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
async def test_what_a_copy_or_an_import_passed_over_is_counted_whatever_kind_it_was(db, tmp_path):
    for agent in (A, B):
        for i in range(3):
            await _store(f"both have {i}", agent)
        for i in range(2):
            await _call("archive_episode", agent_id=agent, history=[], summary=f"evening {i}")
        await _call("update_profile", agent_id=agent, profile="likes tea")
    file = str(tmp_path / "again.jsonl")
    await _call("export_memories", agent_id=A, output_path=file)
    (row,) = await _left("import_memories", input_path=file)
    assert row["n"] == 1 and row["detail"] == {"counts": {"profiles": 1, "skipped": 5}}  # a profile is written again
    await _store("only the source has this")
    (row,) = await _left("merge_memories", source_agent_id=A, target_agent_id=B)
    assert row["n"] == 1 and row["detail"] == {"mode": "copy", "counts": {"memories": 1, "skipped": 6}}


@pytest.mark.asyncio
async def test_the_folders_an_agent_got_are_in_its_history(db, tmp_path):
    made = await folders.organize(A, [{"op": "create", "path": [name]} for name in ("x", "y", "z")])
    assert len(made["applied"]) == 3
    await folders.organize(B, [{"op": "create", "path": ["y"]}])
    file = str(tmp_path / "folders.jsonl")
    (row,) = await _left("export_memories", agent_id=A, output_path=file)
    assert row["detail"] == {"counts": {"folders": 3}}
    (row,) = await _left("merge_memories", source_agent_id=A, target_agent_id=B)
    assert _said(row)[1:] == (B, [], 2, {"mode": "copy", "counts": {"folders": 2}})  # the third was there
    (row,) = await _left("import_memories", input_path=file, target_agent_id="history-c")
    assert _said(row)[1:] == ("history-c", [], 3, {"counts": {"folders": 3}})


@pytest.mark.asyncio
async def test_a_move_leaves_a_row_for_the_source_while_it_keeps_records(db):
    kept, moved = await _store("both have this"), await _store("only the source has this")
    await _store("both have this", B)
    evening = (await _call("archive_episode", agent_id=A, history=[], summary="an evening"))["episode_id"]
    target, source = await _left("merge_memories", source_agent_id=A, target_agent_id=B, mode="move")
    assert _said(target) == (
        "merge_memories", B, [f"mem:{moved + 2}", f"ep:{evening + 1}"], 2,
        {"mode": "move", "counts": {"memories": 1, "episodes": 1, "skipped": 1}},
    )
    assert _said(source) == (
        "merge_memories", A, [f"mem:{moved}", f"ep:{evening}"], 2,
        {"mode": "move", "moved_out": True, "counts": {"memories": 1, "episodes": 1}},
    )
    assert (target["other_agent_id"], source["other_agent_id"]) == (A, B)
    assert kept < moved and len([r for r in _rows() if r["agent_id"] == A]) == 4  # what it wrote before stays


async def _entities(agent: str) -> list[str]:
    conn = await get_db()
    return [r[0] for r in await conn.execute_fetchall("SELECT name FROM entities WHERE agent_id = ? ORDER BY id", (agent,))]


@pytest.mark.asyncio
async def test_a_move_that_only_clears_its_source_says_so_under_the_target(db):
    named = {"associations": {"entities": [{"name": "Ada"}]}}
    await _call("delete_memory", agent_id=A, memory_id=await _store("to delete"))
    for agent in (A, B):
        await _call("declare_associations", agent_id=agent, **named)
    await _call("merge_memories", source_agent_id=A, target_agent_id=B, mode="move")
    # Nothing was copied, and the source's entity and its history are gone.
    assert (await _entities(A), await _entities(B)) == ([], ["Ada"])
    assert [(r["tool"], r["agent_id"]) for r in _rows()] == [("declare_associations", B), ("merge_memories", B)]
    row = _rows()[-1]
    assert (row["refs"], row["n"], row["detail"], row["other_agent_id"]) == ([], 0, {"mode": "move", "counts": {}}, A)


@pytest.mark.asyncio
async def test_a_move_that_takes_only_folders_from_a_source_that_goes_on_is_in_its_history(db):
    for agent in (A, B):
        await folders.organize(agent, [{"op": "create", "path": ["both"]}])
    # The alias names another entity in the target, so the source keeps its declarations.
    await _call("declare_associations", agent_id=A, associations={"entities": [{"name": "Ada", "aliases": ["Countess"]}]})
    await _call("declare_associations", agent_id=B, associations={"entities": [{"name": "Ada"}, {"name": "Countess"}]})
    rows = await _left("merge_memories", source_agent_id=A, target_agent_id=B, mode="move")
    assert await _entities(A) == ["Ada"]
    assert (await db.execute_fetchall("SELECT count(*) FROM folders WHERE agent_id = ?", (A,)))[0][0] == 0
    assert [_said(r)[1:] for r in rows] == [(A, [], 1, {"mode": "move", "moved_out": True, "counts": {"folders": 1}})]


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
    """For A a record to rewrite, one to delete and three with a bad time; for B one to rewrite."""
    for i in range(3):
        await _insert(A, f"timed {i}", timestamp="nonsense")
    return {
        A: [await _insert(A, "[Memory from bob] hello"), await _insert(A, "  ")],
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
    assert _said(rows["*"]) == ("check_health", "*", [], 3, {"checks": {"invalid_timestamp": 3}})
    assert len(rows) == 3
    assert await _left("check_health", checks=CHECKS, fix=True) == []  # nothing was left to repair


@pytest.mark.asyncio
async def test_a_repair_of_one_agent_leaves_one_row(db):
    ids = await _needs_repair()
    (row,) = await _left("check_health", agent_id=A, checks=CHECKS, fix=True)
    assert _said(row)[1:] == (
        A, [f"mem:{ids[A][0]}", f"mem:{ids[A][1]}"], 5,
        {"checks": {"memory_annotation": 1, "empty_content": 1, "invalid_timestamp": 3}},
    )


@pytest.mark.asyncio
async def test_what_a_repair_only_counted_is_told_after_one_of_many_records(db):
    await _needs_repair()
    await db.executemany(
        "INSERT INTO memories (agent_id, content, source, timestamp) VALUES (?, ?, '{}', '2026-08-01T00:00:00+00:00')",
        [(A, f"[Memory from bob] number {i}") for i in range(299)],
    )
    await db.commit()
    (row,) = await _left("check_health", agent_id=A, checks=CHECKS, fix=True)
    assert row["n"] == 304 and len(row["refs"]) == 100
    assert row["detail"] == {
        "checks": {"memory_annotation": 300, "empty_content": 1, "invalid_timestamp": 3}, "refs_dropped": 201
    }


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


@pytest.mark.asyncio
async def test_a_file_a_repair_built_after_its_commit_is_counted(db, monkeypatch):
    monkeypatch.setattr(vector, "MAX_MEMORIES", 2)
    monkeypatch.setattr(vector, "VECTOR_REACH", 0)
    monkeypatch.setattr(config, "FAR_SEATS_ENABLED", True)
    for i in range(4):
        await _insert(A, f"record {i}", embedding=bytes(28) + bytes([0, 0, 128, 63]))
    try:
        (row,) = await _left("check_health", agent_id=A, checks=["coarse_index"], fix=True)
        assert os.path.exists(coarse_index.index_path("memories"))
    finally:
        if os.path.exists(coarse_index.index_path("memories")):
            os.remove(coarse_index.index_path("memories"))
    assert _said(row) == ("check_health", A, [], 1, {"checks": {"coarse_index": 1}})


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
async def test_a_deep_repair_that_failed_is_not_counted(db, monkeypatch):
    async def raises(*_args, **_kw):
        raise RuntimeError("the check broke")

    monkeypatch.setitem(checks.DEEP_CHECKS, "anonymous_source", raises)
    short = await _insert(A, "ok")
    assert await _left("deep_check", agent_id=A, checks=["anonymous_source"], fix=True) == []
    (row,) = await _left("deep_check", agent_id=A, checks=["anonymous_source", "short_content"], fix=True)
    assert _said(row)[2:] == ([f"mem:{short}"], 1, {"checks": {"short_content": 1}})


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
async def test_a_request_of_one_lock_or_unlock_leaves_the_row_of_its_tool(db):
    memory = await _store("to keep", project_id="p", channel="c")
    for op, was_locked in (("lock", False), ("lock", True), ("unlock", True), ("unlock", False)):
        (row,) = await _batch({"op": op, "memory_id": memory})
        assert _said(row) == (f"{op}_memory", A, [f"mem:{memory}"], 1, {"was_locked": was_locked})
        assert (row["via"], row["actor"], row["project_id"], row["channel"]) == ("batch", AGENT_ACTOR, "p", "c")


@pytest.mark.asyncio
async def test_a_request_that_adds_and_locks_leaves_what_the_store_tool_leaves(db):
    (row,) = await _batch({"op": "add", "content": "to keep", "lock": True})
    ((memory,),) = await db.execute_fetchall("SELECT id FROM memories")
    assert _said(row) == ("store", A, [f"mem:{memory}"], 1, {"result": "stored", "lock": True, "was_locked": False})
    assert row["via"] == "batch"
    # Of several, the lock is part of the add and is not counted as one of its own.
    there = await _store("there already")
    (row,) = await _batch(
        {"op": "add", "content": "another to keep", "lock": True},
        {"op": "add", "content": "there already", "lock": True},  # nothing added, and the lock is a change
        {"op": "add", "content": "to keep", "lock": True},  # there and locked already
    )
    assert _said(row) == ("batch", A, [f"mem:{there + 1}", f"mem:{there}"], 2, {"ops": {"add": 2}})


@pytest.mark.asyncio
async def test_a_request_counts_its_locks_and_its_unlocks(db):
    one, two = await _store("one"), await _store("two")
    (row,) = await _batch(
        {"op": "lock", "memory_id": one},
        {"op": "lock", "memory_id": two},
        {"op": "delete", "memory_id": one},  # refused
        {"op": "unlock", "memory_id": one},
        {"op": "lock", "memory_id": 999},  # refused
    )
    assert _said(row) == ("batch", A, [f"mem:{one}", f"mem:{two}"], 3, {"ops": {"lock": 2, "unlock": 1}})


def test_a_row_can_count_every_operation_of_the_write_route():
    assert recall_log._GROUPS["ops"] == set(batch.OPERATIONS)


@pytest.mark.asyncio
async def test_a_request_that_reached_two_projects_names_neither(db):
    one, two = await _store("one", project_id="p"), await _store("two", project_id="q")
    (row,) = await _batch({"op": "delete", "memory_id": one}, {"op": "delete", "memory_id": two})
    assert (row["n"], row["project_id"]) == (2, "")


@pytest.mark.asyncio
async def test_a_request_that_broke_off_leaves_one_row_of_what_it_did(db):
    with pytest.raises(RuntimeError, match="broke off"):
        async with recall_log.batch():
            for tool in ("update_memory", "delete_memory"):
                async with recall_log.recording(tool, actor=AGENT_ACTOR):
                    recall_log.changed(A, ["mem:1"])
            raise RuntimeError("it broke off")  # before its operations could be counted
    assert [_said(row) for row in _rows()] == [("batch", A, ["mem:1"], 2, {"ops": {"update": 1, "delete": 1}})]


@pytest.mark.asyncio
async def test_a_dry_run_and_a_request_that_changed_nothing_leave_no_row(db):
    memory = await _store("there already")
    ops = [
        {"op": "add", "content": "new"}, {"op": "add", "content": "there already"},
        {"op": "update", "memory_id": memory, "content": "x"}, {"op": "delete", "memory_id": memory},
        {"op": "lock", "memory_id": memory}, {"op": "unlock", "memory_id": memory},
        {"op": "add", "content": "new", "lock": True}, {"op": "add", "content": "there already", "lock": True},
    ]
    assert await _batch(*ops, dry_run=True) == []
    for op in ops:
        assert await _batch(op, dry_run=True) == []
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
    assert len(await _left("store", agent_id=A, content="by a session of its own", session_key="loud")) == 1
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
    _forget_file()
    await _call("delete_memory", agent_id=A, memory_id=999)
    assert not os.path.exists(recall_log.log_path())  # nor is a file made for it


@pytest.mark.asyncio
async def test_a_store_held_in_memory_has_no_history_and_loses_none(db, monkeypatch, caplog):
    with monkeypatch.context() as patched:
        patched.setattr(config, "DB_PATH", ":memory:")
        async with recall_log.recording("update_memory", actor=AGENT_ACTOR):
            recall_log.changed(A, ["mem:1"])
    assert recall_log.dropped() == 0 and caplog.records == []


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
async def test_a_folder_operation_that_changes_nothing_is_not_counted(db):
    memory = await _store("to file")
    # Ids of a store in use, which are not the small numbers Python holds once each.
    await db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('folders', 1000)")
    await db.commit()

    async def organised(*operations) -> list[dict]:
        before = len(_rows())
        async with recall_log.recording("organize_folders", actor=AGENT_ACTOR):
            report = await folders.organize(A, [_sent(operation) for operation in operations])
        assert len(report["applied"]) == len(operations), report
        assert not any("changed" in entry for entry in report["applied"])  # the history's word, not the answer's
        return [_said(row)[2:] for row in _rows()[before:]]

    file = {"op": "file", "ref": f"mem:{memory}", "path": ["letters"]}
    assert await organised({"op": "create", "path": ["letters"]}, {"op": "create", "path": ["yarn"]}, file) == [
        ([f"mem:{memory}"], 3, {"ops": {"add": 2}, "filed": 1})
    ]
    same = (
        {"op": "create", "path": ["letters"]}, file, {"op": "rename", "path": ["letters"], "name": "letters"},
        {"op": "move", "path": ["letters"], "parent": []},
    )
    for operation in same:
        assert await organised(operation) == [], operation
    assert await organised(*same) == []
    # Each of the same three when it does change something.
    assert await organised(*same, {**file, "path": ["yarn"]}) == [([f"mem:{memory}"], 1, {"ops": {}, "filed": 1})]
    assert await organised(file) == [([f"mem:{memory}"], 1, {"ops": {}, "filed": 1})]  # and back again
    assert await organised({"op": "rename", "path": ["letters"], "name": "Letters"}) == [([], 1, {"ops": {"update": 1}})]
    assert await organised({"op": "rename", "path": ["Letters"], "name": "letters"}) == [([], 1, {"ops": {"update": 1}})]
    assert await organised({"op": "move", "path": ["letters"], "parent": ["yarn"]}) == [([], 1, {"ops": {"update": 1}})]
    assert await organised({"op": "move", "path": ["yarn", "letters"], "parent": ["yarn"]}) == []
    assert await organised({"op": "move", "path": ["yarn", "letters"], "parent": []}) == [([], 1, {"ops": {"update": 1}})]
    more = [{"op": "create", "path": [name]} for name in ("one", "two", "three")]
    assert await organised(*more, {**file, "path": ["one"]}) == [([f"mem:{memory}"], 4, {"ops": {"add": 3}, "filed": 1})]
    unfile = {"op": "unfile", "ref": f"mem:{memory}"}
    assert await organised(unfile) == [([f"mem:{memory}"], 1, {"ops": {}})]


@pytest.mark.asyncio
async def test_a_record_filed_as_it_is_stored_is_in_the_row_of_the_store(db):
    await folders.organize(A, [{"op": "create", "path": ["x"]}])

    async def stored(content: str) -> list[dict]:
        before = len(_rows())
        async with recall_log.recording("store", actor=AGENT_ACTOR):  # as with declared folders on
            answer = await server.do_store_boundary(A, None, content=content)
            filed = await folders.file_stored(A, "", f"mem:{answer['id']}", ["x"])
        assert filed == {"filed": True, "folder": ["x"]}
        return _rows()[before:]

    (row,) = await stored("to file")
    assert _said(row)[1:] == (A, ["mem:1"], 1, {"result": "stored", "filed": True})
    assert await stored("to file") == []  # it was there, and in that folder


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
            "a_group": {"empty_content": 1}, "no_group": {"empty_content": 1},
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
    for n, dropped in ((100, {}), (101, {"refs_dropped": 1}), (205, {"refs_dropped": 105})):
        async with recall_log.recording("import_memories", actor=AGENT_ACTOR):
            recall_log.changed(A, [f"mem:{i}" for i in range(n)])
        assert _said(_rows()[-1])[2:] == ([f"mem:{i}" for i in range(100)], n, dropped)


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


def _update(ref: str, *agents: str) -> recall_log._Call:
    call = recall_log._Call("mcp", AGENT_ACTOR)
    for agent in agents or (A,):
        call.changes[agent] = recall_log._Change()
        call.changes[agent].refs, call.changes[agent].n = {ref: None}, 1
    return call


@pytest.mark.asyncio
async def test_what_is_lost_is_counted_by_rows(db, monkeypatch):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.05)
    await _needs_repair()
    await _store("makes the file")
    holder = sqlite3.connect(recall_log.log_path())
    try:
        holder.execute("BEGIN IMMEDIATE")
        await _call("check_health", checks=["memory_annotation"], fix=True)  # a record of A and one of B
    finally:
        holder.close()
    assert recall_log.dropped() == 2
    # Another process counts what it lost itself, from none.
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    asked = [sys.executable, "-c", "from cpersona import recall_log; print(recall_log.dropped())"]
    assert subprocess.run(asked, env=env, capture_output=True, text=True, timeout=60).stdout == "0\n"


@pytest.mark.parametrize("table", ["recall_log", "write_log"])
def test_a_file_another_process_is_making_is_waited_for(db_path_alone, table):
    # SQLite does not wait for the lock while it changes the journal mode of a new file.
    holder = sqlite3.connect(recall_log.log_path(), check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.2, holder.rollback)
    release.start()
    try:
        if table == "recall_log":
            _log_recall(A)
        else:
            _put("write_log", "01")
    finally:
        release.join()
        holder.close()
    assert (_recall_agents(), len(_rows())) == (([A], 0) if table == "recall_log" else ([], 1))


def test_a_file_another_process_is_making_is_not_waited_for_for_ever(db_path_alone):
    holder = sqlite3.connect(recall_log.log_path(), check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    call = _update("mem:1")
    writing = threading.Thread(
        target=recall_log._write_changes, args=("store", call, "", time.monotonic() + 0.2), daemon=True
    )
    writing.start()
    writing.join(10)
    gave_up = not writing.is_alive()
    holder.close()
    writing.join(10)
    assert gave_up and recall_log.dropped() == 1


@pytest.mark.parametrize("failure, waited", [(sqlite3.SQLITE_BUSY, True), (sqlite3.SQLITE_BUSY_RECOVERY, True),
                                             (sqlite3.SQLITE_IOERR, False), (sqlite3.SQLITE_ERROR, False)])
def test_only_a_file_in_use_is_waited_for(db_path_alone, monkeypatch, failure, waited):
    # In use has several codes: another process may be putting the write-ahead log in order.
    failures = [failure] * (3 if waited else 1)

    class Failing(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "PRAGMA journal_mode=WAL" and failures:
                error = sqlite3.OperationalError("it could not be done")
                error.sqlite_errorcode = failures.pop()
                raise error
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", functools.partial(sqlite3.connect, factory=Failing))
    call = _update("mem:1")
    recall_log._write_changes("store", call, "", time.monotonic() + 1)  # tried again soon, and often
    assert failures == [] and recall_log.dropped() == (0 if waited else 1)


@pytest.fixture
def db_path_alone(monkeypatch, tmp_path):
    """A path of the history's own, with no store at it."""
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "alone"))


_FIRST_WRITE = '''
import sys, time
from cpersona import config, recall_log

print("ready", flush=True)
for line in sys.stdin:
    config.DB_PATH, start = line.rstrip("\\n").split("\\t")
    while time.time() < float(start):
        pass
    print(recall_log.write(tool="recall", agent_id="a", project_id="", channel="", deep=False, query="q", args={},
                           returned=[], ms=1.0, trace={}), flush=True)
'''


def test_processes_that_make_the_file_together_each_keep_their_row(tmp_path):
    env = {**os.environ, "CPERSONA_DB_PATH": str(tmp_path / "unused"), "HOME": str(tmp_path), "PYTHONPATH": str(ROOT)}
    servers = [
        subprocess.Popen([sys.executable, "-c", _FIRST_WRITE], env=env, cwd=tmp_path, text=True,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        for _ in range(4)
    ]
    try:
        assert [s.stdout.readline() for s in servers] == ["ready\n"] * 4
        for round_ in range(8):
            start = time.time() + 0.05
            for s in servers:
                s.stdin.write(f"{tmp_path / f'store{round_}'}\t{start}\n")
                s.stdin.flush()
            assert [s.stdout.readline() for s in servers] == ["True\n"] * 4, round_
    finally:
        for s in servers:
            s.communicate(timeout=30)  # the end of its input is the end of it


@pytest.mark.asyncio
async def test_a_call_cancelled_after_its_commit_keeps_its_row(db, monkeypatch):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.05)
    release = threading.Event()
    recall_log._writer.submit(release.wait, 10)
    try:
        storing = asyncio.ensure_future(_call("store", agent_id=A, content="cancelled"))
        while not await db.execute_fetchall("SELECT 1 FROM memories WHERE content = 'cancelled'"):
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.1)  # its row waits its turn, longer than it would wait for the file
        assert not storing.done()
        storing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await storing
    finally:
        release.set()
    await asyncio.to_thread(recall_log._writer.submit(int).result, 10)
    assert [r["tool"] for r in _rows()] == ["store"] and recall_log.dropped() == 0


@pytest.mark.asyncio
async def test_a_row_lost_after_its_call_was_cancelled_is_counted(db, monkeypatch):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.2)
    await _store("makes the file")
    holder = sqlite3.connect(recall_log.log_path())
    try:
        holder.execute("BEGIN IMMEDIATE")
        storing = asyncio.ensure_future(_call("store", agent_id=A, content="cancelled"))
        while not await db.execute_fetchall("SELECT 1 FROM memories WHERE content = 'cancelled'"):
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        storing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await storing
        await asyncio.to_thread(recall_log._writer.submit(int).result, 10)
    finally:
        holder.close()
    assert recall_log.dropped() == 1 and len(_rows()) == 1


@pytest.mark.asyncio
async def test_a_thread_that_takes_no_more_work_fails_no_call_and_is_counted(db, monkeypatch, caplog):
    monkeypatch.setattr(config, "RECALL_LOG", True)
    ended = ThreadPoolExecutor(1)
    ended.shutdown()
    monkeypatch.setattr(recall_log, "_writer", ended)
    await _store("the kettle is blue")
    assert (await _call("recall", agent_id=A, query="kettle"))["messages"]
    assert (await _call("reconstruct", agent_id=A, query="kettle"))["items"]
    assert recall_log.dropped() == 1 and not os.path.exists(recall_log.log_path())  # recalls are not counted
    await asyncio.get_running_loop().shutdown_default_executor()
    assert await recall_log.purge_agent(A) == 0
    assert "not purged" in caplog.text
    assert await recall_log.clear_recalls(database.DB_PATH) is None
    assert "recalls not cleared" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["store", "recall"])
async def test_a_row_waits_for_a_file_that_is_let_go_in_time(db, monkeypatch, tool):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 20.0)
    monkeypatch.setattr(config, "RECALL_LOG", True)
    memory = await _store("the kettle is blue")
    holder = sqlite3.connect(recall_log.log_path(), check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    letting_go = threading.Timer(0.3, holder.rollback)
    letting_go.start()
    try:
        if tool == "store":
            memory = await _store("written while it was held")
        else:
            assert (await _call("recall", agent_id=A, query="kettle"))["messages"]
    finally:
        letting_go.join()
        holder.close()
    if tool == "store":
        assert _rows()[-1]["refs"] == [f"mem:{memory}"] and len(_rows()) == 2
    else:
        assert _recall_agents() == [A]


@pytest.mark.asyncio
async def test_calls_that_meet_a_held_file_together_wait_once(db, monkeypatch):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.1)
    await _store("makes the file")
    holder = sqlite3.connect(recall_log.log_path())
    try:
        holder.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        await asyncio.gather(*(recall_log._keep("update_memory", _update(f"mem:{i}")) for i in range(40)))
        took = time.monotonic() - started
    finally:
        holder.close()
    assert recall_log.dropped() == 40 and 0.05 < took < 1.5  # 4 s, were each to wait in turn
    # What waits for its turn and not for the file is kept, however long the queue.
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.0)
    await asyncio.gather(*(recall_log._keep("update_memory", _update(f"mem:{i}")) for i in range(40)))
    assert recall_log.dropped() == 40 and len(_rows()) == 41


@pytest.mark.asyncio
async def test_the_event_loop_does_not_wait_for_the_file(db, monkeypatch):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.4)
    monkeypatch.setattr(recall_log, "PURGE_WAIT_SECONDS", 0.4)
    monkeypatch.setattr(config, "RECALL_LOG", True)
    await _store("the kettle is blue")
    holder = sqlite3.connect(recall_log.log_path())
    try:
        holder.execute("BEGIN IMMEDIATE")
        for call in (
            _call("store", agent_id=A, content="held"),
            _call("recall", agent_id=A, query="kettle"),
            _call("reconstruct", agent_id=A, query="kettle"),
            recall_log.purge_agent(A),
            _call("delete_agent_data", agent_id=A),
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


def _recording(recalls: bool, held: int = 0, newest: int | None = None) -> dict:
    """What a page says is kept, with the server's setting on or off."""
    return {
        "recalls": recalls, "writes": True, "decided_by": "server", "store_choice": None, "recalls_kept": 200,
        "recalls_held": held, "newest_recall": held if newest is None else newest,
    }


def _get(scope=None, **q):
    q = dict(parse_qsl(urlencode(q), keep_blank_values=True))  # as a request brings them
    code, out = web.answer(database.DB_PATH, "/api/recalls", q, "store.db", scope)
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
        "recording": _recording(True, held=1),
        "dropped": 0,
    }
    assert [r["kind"] for r in _get(kind="write")["rows"]] == ["write"]
    monkeypatch.setattr(config, "RECALL_LOG", False)
    assert _get(kind="write")["recording"] == _recording(False, held=1)


@pytest.mark.parametrize(
    ("ns", "at"),
    [
        (0, "1970-01-01T00:00:00.000000Z"),
        (1_796_000_000_000_001_000, "2026-11-30T00:53:20.000001Z"),
        (1_796_000_000_999_999_999, "2026-11-30T00:53:20.999999Z"),
        (1_796_000_001_000_000_000, "2026-11-30T00:53:21.000000Z"),
    ],
)
def test_the_time_of_a_row_is_the_clocks_to_the_microsecond(monkeypatch, ns, at):
    monkeypatch.setattr(time, "time_ns", lambda: ns)
    assert recall_log._now() == at


@pytest.mark.asyncio
async def test_the_calls_of_one_second_are_in_the_order_they_were_made(db, monkeypatch):
    ticks = itertools.count(1_796_000_000_000_999_000, 1000)  # a microsecond apart
    monkeypatch.setattr(time, "time_ns", lambda: next(ticks))
    for i in range(3):
        await _store(f"the kettle is blue {i}")
        _log_recall(A)
        _log_recall(A)
        await _store(f"the kettle is red {i}")
    rows = _get(kind="all")["rows"]
    assert len({r["at"][:19] for r in rows}) == 1
    assert [r["kind"] for r in rows] == ["write", "recall", "recall", "write"] * 3
    paged, before = [], ""
    while before is not None:
        out = _get(kind="all", limit=1, **({"before": before} if before else {}))
        paged, before = [*paged, *out["rows"]], out["next"]
    assert paged == rows


@pytest.mark.asyncio
async def test_the_pages_make_up_the_whole_history_once_and_in_order(db):
    # Three of each in the same second as earlier versions wrote it, then one of each in the
    # next, of which one pair says when in it.
    for i, second in enumerate(("05", "05", "05", "06", "06", "06.250000")):
        _put("write_log", second, refs=f'["mem:{i}"]')
        _put("recall_log", second)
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
async def test_the_pages_follow_the_time_when_the_clock_was_set_back(db):
    for second in ("07", "03", "05", "03", "09"):
        _put("write_log", second)
        _put("recall_log", second)
    order = [("09", 5), ("07", 1), ("05", 3), ("03", 4), ("03", 2)]
    for kind in ("write", "recall", "all"):
        whole = [
            (f"2026-12-01T00:00:{second}Z", its, i)
            for second in ("09", "07", "05", "03") for its in ("write", "recall") if kind in (its, "all")
            for at, i in order if at == second
        ]
        paged, before = [], "2026-12-01T00:00:10Z|write|1"  # from after everything
        while before:
            out = _get(kind=kind, limit=2, before=before)
            paged += [(r["at"], r["kind"], r["id"]) for r in out["rows"]]
            before = out["next"]
        assert paged == whole, kind


@pytest.mark.asyncio
async def test_a_page_holds_at_most_two_hundred_rows(db):
    for _ in range(201):
        _put("write_log", "05")
    assert len(_get(kind="write", limit=5000)["rows"]) == 200
    assert len(_get(kind="write")["rows"]) == 50
    assert len(_get(kind="write", limit=0)["rows"]) == 1
    for _ in range(51):
        _put("recall_log", "05")
    assert len(_get()["rows"]) == len(store.recalls(database.DB_PATH)["rows"]) == 50  # the answer without a kind
    assert len(recall_log.history(database.DB_PATH, None, lambda *_named: {}, kind="all")["rows"]) == 50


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
async def test_a_recall_that_is_left_out_does_not_end_the_page(db):
    _put("recall_log", "01")
    _put("recall_log", "02", agent_id=B)
    _put("recall_log", "03", query="where is lunch", trace=zlib.compress(b'{"arms": []}'))
    _put("recall_log", "04", agent_id=B, query="where is lunch", trace=zlib.compress(b'{"arms": []}'))

    def ids(scope=None, **q):
        paged, plain = _get(scope, kind="all", **q)["rows"], _get(scope, **q)["rows"]
        assert [r["id"] for r in paged] == [r["id"] for r in plain]
        return [r["id"] for r in plain]

    assert ids(Scope({A: acl.PERM_READ})) == [3, 1]
    assert ids(q="kettle") == ids(q="mem:12") == [2, 1]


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
    # An agent whose name sorts before the word for every agent is one agent all the same.
    _put("write_log", "06", agent_id="#desk")
    assert ids(Scope({"#desk": acl.PERM_READ})) == [("write", 5)] and ids(Scope({A: acl.PERM_READ})) == [("write", 1)]
    # A page that has only hidden rows after it is the last one.
    assert _get(Scope({A: acl.PERM_READ}), kind="all", limit=1)["next"] is None
    assert _get(None, kind="write")["rows"][-1]["client_id"] == "desk"
    assert "client_id" not in _get(Scope({A: acl.PERM_READ, B: acl.PERM_READ}), kind="write")["rows"][-1]


@pytest.mark.asyncio
async def test_only_a_viewer_of_every_agent_is_told_how_many_recalls_are_held(db):
    _log_recall(A)
    _log_recall(B)
    for scope in (None, Scope(None), Scope({"*": acl.PERM_READ})):
        for kind in ("all", "write"):
            assert _get(scope, kind=kind, limit=1)["recording"] == _recording(False, held=2)
    one = _get(Scope({A: acl.PERM_WRITE}), kind="all")
    assert [r["agent_id"] for r in one["rows"]] == [A]
    assert one["recording"] == {k: v for k, v in _recording(False).items() if k not in ("recalls_held", "newest_recall")}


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
    at = "2026-12-01T00:00:01Z"
    assert _get(kind="all", before=f"{at}|write|5")["rows"] == []
    assert _get(kind="all", before=f"{at[:-1]}.250000Z|write|5")["rows"] == []
    for before in (
        "x|write|5", "|recall|5", "2026|write|5", "\x00|write|1", f"{at}\n|write|5", f"{at[:-1]}|write|5",
        f"{at}|all|5", f"{at}||5", f"{at}|write|", f"{at}|write|one", f"{at}|write|-5", f"{at}|write|{2**63}", f"{at}|write|\u00b2",
        f"{at}|write|\u0665", f"{at}|write", f"{at}|write|5|", f"{at}|write|5|junk", f"{at}|write|5\n", "null", " ",
        f"{at[:-1]}.25Z|write|5", f"{at[:-1]}.Z|write|5", f"{at[:-1]},250000Z|write|5",
    ):
        for kind in ("recall", "all"):
            assert _get(kind=kind, before=before)[0] == 400, before


@pytest.mark.asyncio
async def test_without_a_file_a_page_is_empty_and_says_what_is_kept(db):
    assert _get(kind="all") == {"rows": [], "next": None, "recording": _recording(False), "dropped": 0}


@pytest.mark.asyncio
async def test_a_file_whose_first_write_failed_is_read_as_no_file(db):
    # The file is made before SQLite writes the tables into it, which a full disk stops.
    Path(recall_log.log_path()).touch()
    assert _get() == _get(kind="recall") == {"exists": False, "rows": [], "total": 0}
    empty = {"rows": [], "next": None, "recording": _recording(False), "dropped": 0}
    assert _get(kind="all") == _get(kind="write") == empty
    assert web.answer(database.DB_PATH, "/api/recall", {"id": "1"}, "store.db", None)[0] == 404
    assert await recall_log.purge_agent(A) == 0
    await _store("the disk has room again")
    assert len(_get(kind="all")["rows"]) == 1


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
async def test_what_a_call_returned_that_is_no_record_is_shown_and_not_described(db):
    _put("recall_log", "01", returned='["mem:1", null, "profile"]', trace=zlib.compress(b"{}"))
    code, out = web.answer(database.DB_PATH, "/api/recall", {"id": "1"}, "store.db", None)
    assert code == 200 and out["returned"] == ["mem:1", None, "profile"] and list(out["records"]) == ["mem:1"]


@pytest.mark.asyncio
async def test_the_read_api_answers_what_could_not_be_kept(db, monkeypatch):
    def broken(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(recall_log, "_connect", broken)
    await _store("lost")
    assert _get(kind="all")["dropped"] == 1


def test_the_health_check_says_what_the_file_holds():
    (held,) = [p.holds for p in checks.owned_paths() if p.path == recall_log.log_path()]
    assert "records were written" in held and "queries" in held
