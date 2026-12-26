"""``cpersona import --write``: a run's records written to a store through its local service.

The command is run against the local service's app as the server builds it, so a
record here goes the whole way: the command's choice of operations, the write
route, the tools, the rows. What is pinned is which rows a run may touch and
which it must leave, since the command edits and deletes by row.
"""

import asyncio
import contextlib
import json
import os
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from cpersona import acl, config, database, known_stores, server, service, session
from cpersona._vendored_mcp_common import service_proof
from cpersona.dashboard import client, graph, overall, remote
from cpersona.database import get_db
from cpersona.importer import cli, plan, write
from cpersona.importer.records import MODE_IMPORT, MODE_INDEX, Record, Run, content_hash, root_mark

TOKEN = "bearer-for-tests"
PORT = 48779
LOCAL_HOST = f"127.0.0.1:{PORT}"
AGENT = "notes-agent"
SOURCE = "Claude Code auto-memory"
PROFILE = "claude-code-auto-memory"


#: The command's own choice of store, before the stage replaces it with the app in this process.
_COMMANDS_STORE = cli._store


def _note(body, modified="2026-11-07T01:02:03Z"):
    stamp = f"metadata:\n  modified: {modified}\n" if modified else ""
    return f"---\nname: A note\n{stamp}---\n{body}\n"


class AppStore(write.ServiceStore):
    """The service's store with its requests handed to the app in this process."""

    def __init__(self, app, loop, db_path, agent_id):
        self.app, self.loop, self.db_path, self.agent_id = app, loop, db_path, agent_id
        self.sent: list[tuple[list[dict], bool]] = []
        self.rows_read: list[int] = []
        self.fail_after: int | None = None
        self.body_limit: int | None = None

    def _ask(self, method, route, **request):
        async def ask():
            headers = {"host": LOCAL_HOST, "Authorization": f"Bearer {TOKEN}"}
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url=f"http://{LOCAL_HOST}") as http:
                response = await http.request(method, f"/api/v1/{route}", headers=headers, **request)
            return response.status_code, response.json()

        if route == "batch":
            if self.body_limit is not None and len(json.dumps(request["json"])) > self.body_limit:
                return 413, None
            if self.fail_after is not None and len(self.sent) >= self.fail_after:
                raise write.WriteError("the CPersona service did not answer: gone")
            self.sent.append((request["json"]["ops"], request["json"]["dry_run"]))
        else:
            self.rows_read.append(request["params"]["id"])
        return asyncio.run_coroutine_threadsafe(ask(), self.loop).result(timeout=30)

    def ops(self, name, dry_run=False):
        return [op for ops, dry in self.sent if dry is dry_run for op in ops if op["op"] == name]


@pytest_asyncio.fixture
async def stage(monkeypatch, tmp_path):
    conn = await get_db()
    for table in ("memories", "episodes"):
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    remote.clear()
    graph.clear_cache()
    overall.clear_cache()
    monkeypatch.setattr(config, "DB_PATH", database.DB_PATH)
    session.reset_pauses_for_tests()

    async def endpoint(scope, receive, send):  # pragma: no cover - never reached
        raise AssertionError("the import command reached the MCP endpoint")

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    app = server._build_local_service_app(TOKEN, PORT, endpoint, lifespan, server._Activity(), lambda: None, lambda: False)
    store = AppStore(app, asyncio.get_running_loop(), database.DB_PATH, AGENT)
    monkeypatch.setattr(cli, "_store", lambda args: (store, ""))
    root = tmp_path / "memory"
    root.mkdir()
    yield Stage(conn, store, root, tmp_path)
    acl.activate(None)
    session.reset_pauses_for_tests()


class Stage:
    def __init__(self, conn, store, root, tmp_path):
        self.conn, self.store, self.root, self.tmp = conn, store, root, tmp_path
        self.out = tmp_path / "run.jsonl"

    def files(self, **texts):
        for name, text in texts.items():
            path = self.root / f"{name}.md"
            if text is None:
                path.unlink()
            else:
                path.write_text(text, encoding="utf-8")

    async def run(self, *more, day="2026-12-07", write=True, out=True, previous=False, mode=None):
        args = [str(self.root), "--profile", PROFILE, "--date", day, "--json"]
        if write:
            args += ["--write", "--agent", AGENT]
        if out:
            args += ["--out", str(self.out)]
        if previous:
            args += ["--previous", str(self.out)]
        if mode:
            args += ["--mode", mode]
        return await self.command(*args, *more)

    async def command(self, *args):
        """(exit code, what was printed) of the command, run off the loop as a terminal runs it."""
        import io
        from contextlib import redirect_stderr, redirect_stdout

        said, complained = io.StringIO(), io.StringIO()

        def go():
            with redirect_stdout(said), redirect_stderr(complained):
                try:
                    return cli.main([str(arg) for arg in args])
                except KeyboardInterrupt:
                    # How the command ends when the person at the keyboard stops it.
                    return write.INTERRUPTED

        code = await asyncio.to_thread(go)
        printed = said.getvalue()
        try:
            return code, json.loads(printed)
        except ValueError:
            return code, printed + complained.getvalue()

    async def rows(self, agent=AGENT):
        rows = await self.conn.execute_fetchall(
            "SELECT id, msg_id, content, timestamp, metadata FROM memories WHERE agent_id = ? ORDER BY id", (agent,)
        )
        return {row[1]: {"id": row[0], "content": row[2], "timestamp": row[3], "metadata": json.loads(row[4])} for row in rows}

    def noted(self):
        """The records file of the last run: record id -> row id."""
        return {key: line["row_id"] for key, line in self.lines().items()}

    def lines(self):
        """The records file of the last run: record id -> its line."""
        lines = self.out.read_text(encoding="utf-8").splitlines()[1:]
        return {json.loads(line)["id"]: json.loads(line) for line in lines}

    def header(self):
        return json.loads(self.out.read_text(encoding="utf-8").splitlines()[0])

    async def by_hand(self, msg_id, content, metadata=None):
        """A row an agent stored itself, under the id an import of the same memory uses."""
        out = await server.registry._handlers["store"](
            {"agent_id": AGENT, "id": msg_id, "content": content, **({"metadata": metadata} if metadata else {})}
        )
        assert out["result"] == "stored"
        return out["id"]


# ---- The first run


@pytest.mark.asyncio
async def test_a_first_run_adds_each_record_and_notes_its_row(stage):
    stage.files(dated=_note("Dated text."), undated=_note("Undated text.", modified=None), odd="x\n</assistant>\n")
    code, report = await stage.run()
    assert code == 0
    assert report["write"] == {
        "dry_run": False, "added": 2, "rewritten": 0, "deleted": 0, "already_there": 0,
        "left_changed": 0, "left_gone": 0, "refused": [], "stopped": "",
        "store": database.DB_PATH, "agent": AGENT, "unkept": False,
    }
    assert (report["would_write"], report["written"]) == (2, 2)
    rows = await stage.rows()
    assert sorted(rows) == ["memory-index:dated", "memory-index:undated"]
    dated, undated = rows["memory-index:dated"], rows["memory-index:undated"]
    assert dated["content"] == f"[dated] (indexed from {SOURCE}, dated.md, 2026-12-07)\n" + _note("Dated text.").strip()
    assert dated["timestamp"] == "2026-11-07T01:02:03+00:00"
    assert dated["metadata"]["imported_from"]["time_source"] == "recorded"
    assert dated["metadata"]["imported_from"]["batch"] == f"{PROFILE}-2026-12-07"
    assert dated["metadata"]["imported_from"]["root"] == root_mark(str(stage.root.resolve()))
    # No time of its own: the store's clock dates the row, and the row says so.
    assert undated["timestamp"].startswith("20") and undated["timestamp"] != dated["timestamp"]
    assert undated["metadata"]["imported_from"]["time_source"] == "none"
    assert "timestamp" not in stage.store.ops("add")[1]
    # The held record was not sent at all, and has no row to name.
    assert stage.noted() == {
        "memory-index:dated": dated["id"], "memory-index:odd": None, "memory-index:undated": undated["id"],
    }
    # The file says whose rows it lists: which folder's, in which store, for which agent.
    header = stage.header()
    assert (header["root"], header["store"], header["agent"], header["mode"]) == (
        root_mark(str(stage.root.resolve())), database.DB_PATH, AGENT, "index",
    )


@pytest.mark.asyncio
async def test_the_report_a_person_reads_says_what_was_written(stage):
    stage.files(one=_note("One."))
    code, said = await stage.command(stage.root, "--profile", PROFILE, "--write", "--agent", AGENT)
    assert code == 0
    assert f"written to {database.DB_PATH} for agent {AGENT}: 1 added, 0 rewritten, 0 deleted, 0 already there" in said
    assert "no records file was kept (--out)" in said
    assert "Nothing was written" not in said


@pytest.mark.asyncio
async def test_records_go_a_batch_at_a_time(stage, monkeypatch):
    monkeypatch.setattr(write, "BATCH_SIZE", 2)
    stage.files(**{f"n{index}": _note(f"Note {index}.") for index in range(5)})
    code, report = await stage.run()
    assert (code, report["write"]["added"]) == (0, 5)
    assert [len(ops) for ops, _dry in stage.store.sent] == [2, 2, 1]
    assert len(await stage.rows()) == 5


# ---- A rebuild from the earlier run's file (index mode)


@pytest.mark.asyncio
async def test_a_rebuild_rewrites_moves_adds_and_deletes_by_the_rows_the_earlier_run_noted(stage):
    stage.files(same=_note("Stays."), edited=_note("Before."), renamed=_note("Moves."), dropped=_note("Goes."))
    await stage.run()
    first = await stage.rows()
    stage.store.sent.clear()
    stage.store.rows_read.clear()
    stage.files(edited=_note("After."), renamed=None, dropped=None, fresh=_note("New."))
    stage.files(**{"renamed-to": _note("Moves.")})
    code, report = await stage.run(day="2026-12-08", previous=True)
    assert code == 0
    # A file that moved is a record that is gone and one that is new.
    assert (report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (2, 1, 2)
    # The one row that holds what its file says is counted, with or without the earlier file.
    assert report["write"]["refused"] == [] and report["write"]["already_there"] == 1
    rows = await stage.rows()
    assert sorted(rows) == [
        "memory-index:edited", "memory-index:fresh", "memory-index:renamed-to", "memory-index:same",
    ]
    # Rewritten in place: the row is the one the first run wrote.
    assert rows["memory-index:edited"]["id"] == first["memory-index:edited"]["id"]
    assert rows["memory-index:edited"]["content"].endswith("After.")
    assert "2026-12-08" in rows["memory-index:edited"]["content"]
    # Moved: a row of its own under the id of its new place, and the old row is gone.
    moved = rows["memory-index:renamed-to"]
    assert moved["id"] not in {row["id"] for row in first.values()}
    assert moved["content"].startswith(f"[renamed-to] (indexed from {SOURCE}, renamed-to.md, 2026-12-08)")
    assert moved["content"].endswith("Moves.")
    # Untouched: read, and no operation named it.
    assert rows["memory-index:same"] == first["memory-index:same"]
    named = [op.get("id", op.get("memory_id")) for ops, dry in stage.store.sent if not dry for op in ops]
    assert "memory-index:same" not in named and first["memory-index:same"]["id"] not in named, named
    assert stage.noted() == {key: row["id"] for key, row in rows.items()}
    # Every row the file named was read before anything was decided about it.
    assert sorted(stage.store.rows_read) == sorted(row["id"] for row in first.values())


@pytest.mark.asyncio
async def test_a_file_that_names_other_rows_edits_and_deletes_none_of_them(stage):
    stage.files(edited=_note("Before."), dropped=_note("Goes."))
    await stage.run()
    ours = await stage.rows()
    # The earlier run's file, pointing at rows that are not those records': what a
    # file does once the store was brought back from a backup and its rows
    # numbered anew.
    theirs = [await stage.by_hand(f"hand:{n}", f"a memory kept by hand {n}") for n in range(2)]
    lines = stage.out.read_text(encoding="utf-8").splitlines()
    swapped = [lines[0]]
    for line, row_id in zip(lines[1:], theirs):
        swapped.append(json.dumps({**json.loads(line), "row_id": row_id}))
    stage.out.write_text("\n".join(swapped) + "\n", encoding="utf-8")
    stage.files(edited=_note("After."), dropped=None)
    code, report = await stage.run(day="2026-12-08", previous=True)
    assert code == 0
    rows = await stage.rows()
    assert rows["hand:0"]["content"] == "a memory kept by hand 0"
    assert rows["hand:1"]["content"] == "a memory kept by hand 1"
    # The rows the file named were read and found to be something else, so both
    # records found their own rows again by asking the store: one was written
    # over, the other deleted.
    assert rows["memory-index:edited"]["id"] == ours["memory-index:edited"]["id"]
    assert rows["memory-index:edited"]["content"].endswith("After.")
    assert sorted(rows) == ["hand:0", "hand:1", "memory-index:edited"]
    assert (report["write"]["rewritten"], report["write"]["deleted"], report["write"]["refused"]) == (1, 1, [])
    assert stage.noted() == {"memory-index:edited": ours["memory-index:edited"]["id"]}


@pytest.mark.asyncio
async def test_a_run_that_read_no_records_deletes_nothing(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    before = await stage.rows()
    noted = stage.noted()
    stage.files(a=None, b=None)
    stage.store.sent.clear()
    code, report = await stage.run(previous=True)
    assert code == 1
    assert await stage.rows() == before
    assert stage.store.ops("delete") == []
    assert report["write"]["deleted"] == 0
    assert [item["op"] for item in report["write"]["refused"]] == ["delete", "delete"]
    assert all("read no records" in item["why"] for item in report["write"]["refused"])
    # The file written over the earlier one still lists both rows, so the run
    # can be removed, or finished once the folder is back.
    assert stage.noted() == noted
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"]) == (0, 2)
    assert await stage.rows() == {}


@pytest.mark.asyncio
async def test_a_locked_row_is_left_and_listed_and_stays_to_be_written(stage):
    stage.files(edited=_note("Before."), other=_note("Other."))
    await stage.run()
    row = (await stage.rows())["memory-index:edited"]
    await server.registry._handlers["lock_memory"]({"agent_id": AGENT, "memory_id": row["id"]})
    earlier = stage.lines()["memory-index:edited"]
    stage.files(edited=_note("After."))
    code, report = await stage.run(previous=True)
    # Something asked for was not done, and the command's exit says so.
    assert code == 1
    assert (await stage.rows())["memory-index:edited"]["content"] == row["content"]
    (refused,) = report["write"]["refused"]
    assert (refused["ref"], refused["op"]) == ("edited.md", "update")
    # The file keeps the line of what the row holds, so the next run sees the
    # record as changed again.
    assert stage.lines()["memory-index:edited"] == earlier
    await server.registry._handlers["unlock_memory"]({"agent_id": AGENT, "memory_id": row["id"]})
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["rewritten"]) == (0, 1)
    after = (await stage.rows())["memory-index:edited"]
    assert after["id"] == row["id"] and after["content"].endswith("After.")
    assert stage.noted()["memory-index:edited"] == row["id"]


@pytest.mark.asyncio
async def test_a_locked_row_whose_record_is_gone_is_kept_and_listed(stage):
    stage.files(kept=_note("Stays."), dropped=_note("Goes."))
    await stage.run()
    row = (await stage.rows())["memory-index:dropped"]
    await server.registry._handlers["lock_memory"]({"agent_id": AGENT, "memory_id": row["id"]})
    stage.files(dropped=None)
    code, report = await stage.run(previous=True)
    assert code == 1
    # The row is this record's, and the store refused to delete it: not counted as deleted.
    assert report["write"]["deleted"] == 0
    (refused,) = report["write"]["refused"]
    assert (refused["ref"], refused["op"]) == ("dropped.md", "delete") and "locked" in refused["why"]
    assert (await stage.rows())["memory-index:dropped"] == row
    # The file goes on listing the row, so nothing forgets it.
    assert stage.noted()["memory-index:dropped"] == row["id"]
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"]) == (1, 1)
    assert [(item["ref"], item["op"]) for item in said["refused"]] == [("dropped.md", "delete")]
    assert list(await stage.rows()) == ["memory-index:dropped"]
    assert stage.noted() == {"memory-index:dropped": row["id"]}
    # Once it is unlocked, the next run deletes it.
    await server.registry._handlers["unlock_memory"]({"agent_id": AGENT, "memory_id": row["id"]})
    stage.files(kept=_note("Stays."))
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["deleted"]) == (0, 1, 1)
    assert list(await stage.rows()) == ["memory-index:kept"]


# ---- Rows the store held before the run


@pytest.mark.asyncio
async def test_a_row_stored_by_hand_under_the_same_id_is_never_taken_over(stage):
    by_hand = await stage.by_hand("memory-index:kept", "[kept] the full memory, as the agent wrote it")
    stage.files(kept=_note("A shorter note in the file."), new=_note("New."))
    for previous in (False, True):
        code, report = await stage.run(previous=previous)
        assert code == 1
        rows = await stage.rows()
        assert rows["memory-index:kept"] == {
            "id": by_hand, "content": "[kept] the full memory, as the agent wrote it",
            "timestamp": rows["memory-index:kept"]["timestamp"], "metadata": {},
        }
        (refused,) = report["write"]["refused"]
        assert (refused["ref"], refused["op"]) == ("kept.md", "add") and f"row {by_hand}" in refused["why"]
        assert stage.noted()["memory-index:kept"] is None
        assert stage.store.ops("update") == [] and stage.store.ops("delete") == []
    # Nor when its file goes: the earlier run's file never named the row.
    stage.files(kept=None)
    code, report = await stage.run(previous=True)
    assert "memory-index:kept" in await stage.rows()
    assert report["write"]["deleted"] == 0


@pytest.mark.asyncio
async def test_without_the_earlier_file_a_run_finds_the_rows_an_earlier_run_wrote(stage):
    stage.files(same=_note("Stays."), edited=_note("Before."))
    await stage.run()
    first = await stage.rows()
    stage.out.unlink()
    stage.store.sent.clear()
    stage.files(edited=_note("After."))
    # On a later day: the first line of what this run would store differs for
    # every record, and only the one whose text changed is written again.
    code, report = await stage.run(day="2026-12-20")
    assert code == 0
    assert (report["write"]["added"], report["write"]["already_there"], report["write"]["rewritten"]) == (0, 1, 1)
    rows = await stage.rows()
    assert rows["memory-index:edited"]["id"] == first["memory-index:edited"]["id"]
    assert rows["memory-index:edited"]["content"].endswith("After.")
    assert rows["memory-index:same"] == first["memory-index:same"]
    # The unchanged row was read, not written again.
    assert [op["memory_id"] for op in stage.store.ops("update")] == [first["memory-index:edited"]["id"]]
    assert stage.noted() == {key: row["id"] for key, row in rows.items()}


@pytest.mark.asyncio
async def test_a_row_is_taken_as_an_earlier_runs_only_for_the_same_folder_source_and_mode(stage):
    origin = {"source": SOURCE, "mode": "index", "root": root_mark(str(stage.root.resolve()))}
    cases = {
        "other-source": {"imported_from": {**origin, "source": "Another tool"}},
        "other-mode": {"imported_from": {**origin, "mode": "import"}},
        "other-folder": {"imported_from": {**origin, "root": root_mark("/another/folder")}},
        # As an agent following the setup skill's moving-memories steps writes it: no folder named.
        "no-folder": {"imported_from": {"source": SOURCE, "mode": "index"}},
        "no-origin": {"imported_from": "index"},
        "ours": {"imported_from": origin},
    }
    ids = {}
    for name, metadata in cases.items():
        ids[name] = await stage.by_hand(f"memory-index:{name}", f"what the store holds for {name}", metadata)
        stage.files(**{name: _note(f"What the file says for {name}.")})
    code, report = await stage.run()
    assert code == 1
    rows = await stage.rows()
    for name in ("other-source", "other-mode", "other-folder", "no-folder", "no-origin"):
        assert rows[f"memory-index:{name}"]["content"] == f"what the store holds for {name}", name
        assert stage.noted()[f"memory-index:{name}"] is None
    assert rows["memory-index:ours"]["content"].endswith("What the file says for ours.")
    assert stage.noted()["memory-index:ours"] == ids["ours"]
    assert sorted(item["ref"] for item in report["write"]["refused"]) == [
        "no-folder.md", "no-origin.md", "other-folder.md", "other-mode.md", "other-source.md",
    ]


@pytest.mark.asyncio
async def test_two_folders_with_a_file_of_the_same_name_do_not_write_over_each_other(stage):
    # Two projects' memory folders hold files of the same names, so their
    # records carry the same ids.
    stage.files(shared=_note("What the first folder says."))
    await stage.run()
    first = await stage.rows()
    first_out = stage.out.read_text(encoding="utf-8")
    other = Stage(stage.conn, stage.store, stage.tmp / "elsewhere" / "memory", stage.tmp)
    other.root.mkdir(parents=True)
    other.out = stage.tmp / "other.jsonl"
    other.files(shared=_note("What the second folder says."), own=_note("Only in the second."))
    for previous in (False, True):
        code, report = await other.run(previous=previous)
        assert code == 1
        rows = await stage.rows()
        assert rows["memory-index:shared"] == first["memory-index:shared"]
        (refused,) = report["write"]["refused"]
        assert (refused["ref"], refused["op"]) == ("shared.md", "add")
        assert other.noted() == {"memory-index:own": rows["memory-index:own"]["id"], "memory-index:shared": None}
    # The second folder's file never named the row, so losing the file there deletes nothing of the first's.
    other.files(shared=None)
    await other.run(previous=True)
    assert (await stage.rows())["memory-index:shared"] == first["memory-index:shared"]
    assert stage.out.read_text(encoding="utf-8") == first_out


@pytest.mark.asyncio
async def test_a_row_of_another_agent_is_not_this_runs(stage):
    theirs = await server.registry._handlers["store"](
        {"agent_id": "someone-else", "content": "theirs", "metadata": {"imported_from": {"source": SOURCE, "mode": "index"}}}
    )
    mine = await stage.by_hand("hand:mine", "mine")
    # Off the loop, as the command asks: the store answers on this loop.
    assert await asyncio.to_thread(stage.store.row, theirs["id"]) is None
    assert await asyncio.to_thread(stage.store.row, 999_999) is None
    assert (await asyncio.to_thread(stage.store.row, mine))["content"] == "mine"


# ---- Import mode: the store's copy is the original


@pytest.mark.asyncio
async def test_after_an_import_a_later_run_only_adds(stage):
    stage.files(edited=_note("Before."), dropped=_note("Goes."), same=_note("Stays."))
    await stage.run(mode="import")
    first = await stage.rows()
    assert first["memory-index:edited"]["content"].startswith(f"[edited] (imported from {SOURCE}, 2026-12-07)")
    stage.store.sent.clear()
    stage.files(edited=_note("After."), dropped=None, fresh=_note("New."))
    code, report = await stage.run(mode="import", previous=True, day="2026-12-08")
    assert code == 0
    assert (report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (1, 0, 0)
    assert (report["write"]["left_changed"], report["write"]["left_gone"]) == (1, 1)
    rows = await stage.rows()
    assert {key: rows[key] for key in first} == first
    assert stage.store.ops("update") == [] and stage.store.ops("delete") == []
    # The rows stay, so the file goes on listing them: the one whose record
    # changed as it was written, and the one whose record is gone.
    assert stage.noted() == {
        "memory-index:edited": first["memory-index:edited"]["id"],
        "memory-index:fresh": rows["memory-index:fresh"]["id"],
        "memory-index:same": first["memory-index:same"]["id"],
        "memory-index:dropped": first["memory-index:dropped"]["id"],
    }
    assert "Before." in stage.lines()["memory-index:edited"]["text"]
    # And without the file, a run finds the rows and leaves their text. The one
    # whose record changed is counted as that, and its line says what the row holds.
    stage.out.unlink()
    code, report = await stage.run(mode="import", day="2026-12-09")
    assert (report["write"]["added"], report["write"]["already_there"], report["write"]["left_changed"]) == (0, 2, 1)
    line = stage.lines()["memory-index:edited"]
    assert (line["row_id"], line["text"].endswith("Before.")) == (first["memory-index:edited"]["id"], True)
    assert first["memory-index:edited"]["content"] == line["provenance_line"] + "\n" + line["text"]
    code, report = await stage.run(mode="import", previous=True, day="2026-12-10")
    assert (report["write"]["added"], report["write"]["left_changed"]) == (0, 1)
    assert {key: (await stage.rows())[key] for key in first if key != "memory-index:dropped"} == {
        key: first[key] for key in first if key != "memory-index:dropped"
    }


# ---- A dry run, a paused store, a service that goes away


@pytest.mark.asyncio
async def test_a_dry_run_changes_nothing_and_says_what_a_write_would_do(stage):
    stage.files(edited=_note("Before."), dropped=_note("Goes."))
    await stage.run()
    before = await stage.rows()
    kept = stage.out.read_bytes()
    stamp = stage.out.stat().st_mtime_ns
    stage.store.sent.clear()
    stage.files(edited=_note("After."), dropped=None, fresh=_note("New."))
    code, report = await stage.run("--dry-run", previous=True)
    assert code == 0
    assert report["write"]["dry_run"] is True
    assert (report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (1, 1, 1)
    assert report["written"] == 0
    assert await stage.rows() == before
    assert stage.store.sent and all(dry for _ops, dry in stage.store.sent)
    # Nothing is changed, the records file included: it is what later runs act on.
    assert stage.out.read_bytes() == kept and stage.out.stat().st_mtime_ns == stamp
    other = stage.tmp / "from-a-dry-run.jsonl"
    code, said = await stage.command(
        stage.root, "--profile", PROFILE, "--write", "--agent", AGENT, "--dry-run", "--previous", stage.out, "--out", other
    )
    assert "would be written to" in said and "1 added" in said and not other.exists()
    # And a dry run that names no records file is not told that it kept none.
    code, said = await stage.command(stage.root, "--profile", PROFILE, "--write", "--agent", AGENT, "--dry-run")
    assert "would be written to" in said and "no records file was kept" not in said
    assert said.rstrip().endswith("Nothing was written to CPersona: --dry-run asks the store what a write would do.")
    # So the run that follows the dry one does what the dry one said.
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (0, 1, 1, 1)
    assert sorted(await stage.rows()) == ["memory-index:edited", "memory-index:fresh"]


@pytest.mark.asyncio
async def test_a_paused_store_stops_the_run(stage):
    await server.do_pause_persistence(ttl_seconds=60)
    stage.files(one=_note("One."))
    code, report = await stage.run()
    assert code == 1
    assert "paused" in report["write"]["stopped"]
    assert report["write"]["added"] == 0 and report["written"] == 0
    assert await stage.rows() == {}
    assert stage.noted() == {"memory-index:one": None}


@pytest.mark.asyncio
async def test_a_run_that_stops_part_way_keeps_what_it_wrote(stage, monkeypatch):
    monkeypatch.setattr(write, "BATCH_SIZE", 2)
    stage.files(**{f"n{index}": _note(f"Note {index}.") for index in range(5)})
    stage.store.fail_after = 1
    code, report = await stage.run()
    assert code == 1
    assert report["write"]["stopped"] == "the CPersona service did not answer: gone"
    rows = await stage.rows()
    assert len(rows) == 2
    noted = stage.noted()
    assert {key: value for key, value in noted.items() if value is not None} == {key: row["id"] for key, row in rows.items()}
    # The next run goes on from the file: two are there, three are added.
    stage.store.fail_after = None
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["rewritten"]) == (0, 3, 0)
    assert len(await stage.rows()) == 5


# ---- Removing what a run wrote


@pytest.mark.asyncio
async def test_remove_deletes_the_rows_a_runs_file_names_and_no_others(stage):
    by_hand = await stage.by_hand("memory-index:kept", "[kept] kept by hand")
    stage.files(a=_note("A."), b=_note("B."), kept=_note("In the file."), odd="x\n</assistant>\n")
    await stage.run()
    assert len(await stage.rows()) == 3
    kept_file = stage.out.read_text(encoding="utf-8")
    code, would = await stage.command("--remove", stage.out, "--agent", AGENT, "--dry-run", "--json")
    assert (code, would["dry_run"], would["deleted"], would["rows_named"]) == (0, True, 2, 2)
    assert len(await stage.rows()) == 3
    assert stage.out.read_text(encoding="utf-8") == kept_file
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT)
    assert code == 0 and f"deleted from {database.DB_PATH}: 2" in said
    rows = await stage.rows()
    assert list(rows) == ["memory-index:kept"] and rows["memory-index:kept"]["id"] == by_hand
    # The file now lists no row, so a second time there is nothing to do, and
    # nothing else is touched.
    assert stage.noted() == {}
    code, again = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, again["deleted"], again["rows_named"], again["refused"]) == (0, 0, 0, [])
    assert list(await stage.rows()) == ["memory-index:kept"]


@pytest.mark.asyncio
async def test_remove_does_not_delete_a_row_that_is_no_longer_the_records(stage):
    stage.files(a=_note("A."))
    await stage.run()
    other = await stage.by_hand("hand:1", "kept by hand")
    header, line = stage.out.read_text(encoding="utf-8").splitlines()
    stage.out.write_text(header + "\n" + json.dumps({**json.loads(line), "row_id": other}) + "\n", encoding="utf-8")
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    # The row the file named is not the record's; the record's own row was found and deleted.
    assert (code, said["deleted"], said["refused"]) == (0, 1, [])
    assert sorted(await stage.rows()) == ["hand:1"]


@pytest.mark.asyncio
async def test_a_row_that_is_gone_from_the_store_is_dropped_from_the_file(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    rows = await stage.rows()
    await server.registry._handlers["delete_memory"]({"agent_id": AGENT, "memory_id": rows["memory-index:a"]["id"]})
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"]) == (1, 1)
    (refused,) = said["refused"]
    assert (refused["ref"], refused["op"]) == ("a.md", "delete") and "holds no row" in refused["why"]
    assert await stage.rows() == {} and stage.noted() == {}


# ---- Without --write


@pytest.mark.asyncio
async def test_a_run_that_only_reads_keeps_the_rows_of_records_that_did_not_change(stage):
    stage.files(same=_note("Stays."), edited=_note("Before."))
    await stage.run()
    noted = stage.noted()
    stage.store.sent.clear()
    stage.store.rows_read.clear()
    stage.files(edited=_note("After."))
    code, report = await stage.run(write=False, previous=True)
    assert code == 0 and report["write"] is None and report["written"] == 0
    assert stage.store.sent == [] and stage.store.rows_read == []
    # Written over the earlier file, it says what it said: the store did not
    # change. The changed record keeps the line of what its row holds.
    assert stage.noted() == noted
    assert "Before." in stage.lines()["memory-index:edited"]["text"]
    assert (stage.header()["store"], stage.header()["agent"]) == (database.DB_PATH, AGENT)
    # And a write from that file rewrites the row.
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["rewritten"], report["write"]["added"]) == (0, 1, 0)


# ---- What the command is given


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["ROOT", "--profile", PROFILE, "--dry-run"], "--dry-run goes with --write or --remove"),
        (["ROOT", "--profile", PROFILE, "--write"], "--agent says whose memories"),
        (["ROOT", "--profile", PROFILE, "--agent", AGENT], "--agent goes with --write or --remove"),
        (["ROOT", "--remove", "FILE", "--agent", AGENT], "takes no folder"),
        (["--remove", "FILE", "--agent", AGENT, "--write"], "takes no folder and no --write"),
        (["--remove", "FILE"], "--agent says whose memories"),
        (["--profile", PROFILE], "a folder and --profile are needed"),
        (["ROOT"], "a folder and --profile are needed"),
        (["--remove", "MISSING", "--agent", AGENT], "MISSING"),
        (["ROOT", "--profile", PROFILE, "--remote"], "--remote goes with --write or --remove"),
        (["ROOT", "--profile", PROFILE, "--write", "--agent", AGENT, "--remote", "--db", "FILE"], "give one"),
    ],
)
async def test_arguments_that_do_not_go_together_end_the_command(stage, args, said):
    stage.files(a=_note("A."))
    await stage.run()
    before = await stage.rows()
    stage.store.sent.clear()
    filled = [{"ROOT": str(stage.root), "FILE": str(stage.out), "MISSING": str(stage.tmp / "MISSING")}.get(a, a) for a in args]
    code, printed = await stage.command(*filled)
    assert code == 2 and said in printed
    assert await stage.rows() == before and stage.store.sent == []


def test_the_store_is_the_one_named_and_never_a_guess_among_several(tmp_path, monkeypatch):
    tmp_path = tmp_path.resolve()
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    first.write_bytes(b"")
    second.write_bytes(b"")
    link = tmp_path / "link.db"
    os.symlink(second, link)
    # One spelling of a store, however it is named: a records file names the store by it.
    assert cli._database(str(link)) == (str(second), "")
    monkeypatch.delenv("CPERSONA_DB_PATH", raising=False)
    monkeypatch.setattr(known_stores, "known", lambda: [{"path": str(first)}, {"path": str(second)}])
    assert cli._database(str(second)) == (str(second), "")
    chosen, why = cli._database(None)
    assert chosen == "" and "which store?" in why and str(first) in why and str(second) in why
    monkeypatch.setenv("CPERSONA_DB_PATH", str(second))
    assert cli._database(None) == (str(second), "")
    assert cli._database(str(first)) == (str(first), "")
    monkeypatch.delenv("CPERSONA_DB_PATH")
    monkeypatch.setattr(known_stores, "known", lambda: [{"path": str(first)}])
    assert cli._database(None) == (str(first), "")
    monkeypatch.setattr(known_stores, "known", lambda: [])
    assert cli._database(None)[0] == "" and "none" in cli._database(None)[1]
    assert cli._database(str(tmp_path / "absent.db")) == ("", f"{tmp_path / 'absent.db'} is not a store: no such file")


# ---- The service the records are sent to


class _Reader:
    def __init__(self, url="http://127.0.0.1:5/mcp/"):
        self.connects = 0
        self.url = url

    def connect(self):
        self.connects += 1
        return service.Service("key", self.url, "service-token", 1, False)


def _service_store(monkeypatch, reader):
    monkeypatch.setattr(client, "reader_for", lambda db_path, environ=None: reader)
    return write.ServiceStore("/stores/one.db", AGENT)


def test_a_store_without_a_known_service_is_not_written_to(monkeypatch):
    with pytest.raises(write.WriteError, match="settings that service runs with are not known"):
        _service_store(monkeypatch, None)

    def unusable(db_path, environ=None):
        raise known_stores.UnusableNote("the list is not private")

    monkeypatch.setattr(client, "reader_for", unusable)
    with pytest.raises(write.WriteError, match="the list is not private"):
        write.ServiceStore("/stores/one.db", AGENT)


def test_a_request_goes_to_the_stores_service_with_its_token_and_no_proxy(monkeypatch):
    reader = _Reader()
    store = _service_store(monkeypatch, reader)
    seen = []

    def request(method, url, token, **kwargs):
        seen.append((method, url, token, kwargs))
        return httpx.Response(200, json={"ok": True, "dry_run": True, "results": [{"ok": True}]})

    # Through the proving client (cpersona/_vendored_mcp_common/service_proof.py), which proves each
    # connection and never uses a proxy named in the environment: either would
    # otherwise hand the service's token and the records to another program.
    monkeypatch.setattr(service_proof, "request", request)
    assert store.send([{"op": "delete", "memory_id": 1}], True) == [{"ok": True}]
    ((method, url, token, kwargs),) = seen
    assert (method, url, token) == ("POST", "http://127.0.0.1:5/api/v1/batch", "service-token")
    assert kwargs["json"] == {"agent_id": AGENT, "dry_run": True, "ops": [{"op": "delete", "memory_id": 1}]}
    assert store.send([], False) == [] and len(seen) == 1


@pytest.mark.parametrize(
    "first",
    [
        httpx.ConnectError("refused"),
        # The proof of the connection was not answered in time: nothing else was sent.
        httpx.ConnectTimeout("the proof was not answered in time"),
        httpx.Response(503, json={"stopping": True}),
    ],
)
def test_a_request_none_of_which_was_run_is_sent_once_more(monkeypatch, first):
    reader = _Reader()
    store = _service_store(monkeypatch, reader)
    answers = [first, httpx.Response(200, json={"results": [{"ok": True}]})]

    def request(method, url, token, **kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(service_proof, "request", request)
    assert store.send([{"op": "delete", "memory_id": 1}], False) == [{"ok": True}]
    # The service is found again for the second try: the first one's may be gone.
    assert reader.connects == 2 and answers == []


@pytest.mark.parametrize(
    ("answers", "said"),
    [
        ([httpx.ConnectError("refused"), httpx.ConnectError("refused")], "did not answer"),
        ([httpx.ReadTimeout("slow")], "did not answer"),
        ([httpx.ReadTimeout("slow")], "did not answer: slow$"),
        # An exception without text is named by its kind, not left as a sentence that stops.
        ([httpx.ConnectError(""), httpx.ConnectError("")], "did not answer: ConnectError$"),
        ([httpx.Response(503, json={}), httpx.Response(503, json={"error": "stopping"})], "answered 503: stopping"),
        ([httpx.Response(401, json={"error": "unauthorized"})], "answered 401: unauthorized"),
        ([httpx.Response(200, json={"results": []})], "answered 200: not as the write route answers"),
        ([httpx.Response(200, content=b"<html>")], "answered 200: not as the write route answers"),
    ],
)
def test_an_answer_that_is_not_the_routes_stops_the_run(monkeypatch, answers, said):
    store = _service_store(monkeypatch, _Reader())
    left = list(answers)

    def request(method, url, token, **kwargs):
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(service_proof, "request", request)
    with pytest.raises(write.WriteError, match=said):
        store.send([{"op": "delete", "memory_id": 1}], False)
    # A request that may have been run is not sent again.
    assert left == []


def test_a_service_that_cannot_be_started_stops_the_run(monkeypatch):
    class Unreachable(_Reader):
        def connect(self):
            raise service.ServiceError("no service directory")

    store = _service_store(monkeypatch, Unreachable())
    with pytest.raises(write.WriteError, match="could not be used: no service directory"):
        store.send([{"op": "delete", "memory_id": 1}], False)


def test_reading_a_row_asks_the_read_api(monkeypatch):
    store = _service_store(monkeypatch, _Reader())
    answers = {
        7: httpx.Response(200, json={"id": 7, "agent_id": AGENT, "content": "mine"}),
        8: httpx.Response(200, json={"id": 8, "agent_id": "other", "content": "theirs"}),
        9: httpx.Response(404, json={"ok": False, "error": "No memory with that id."}),
        10: httpx.Response(403, json={"ok": False, "error": "This client has no grants."}),
    }
    seen = []

    def request(method, url, token, **kwargs):
        seen.append((method, url))
        return answers[kwargs["params"]["id"]]

    monkeypatch.setattr(service_proof, "request", request)
    assert store.row(7) == {"id": 7, "agent_id": AGENT, "content": "mine"}
    assert store.row(8) is None and store.row(9) is None
    with pytest.raises(write.WriteError, match="answered 403: This client has no grants"):
        store.row(10)
    assert set(seen) == {("GET", "http://127.0.0.1:5/api/v1/memory")}


# ---- A remote server the records are sent to


REMOTE = "https://server.example/team/mcp"


def _remote_store(answer, seen=None, url=REMOTE, token="server-token"):
    def handle(request):
        if seen is not None:
            seen.append(request)
        return answer(request) if callable(answer) else answer

    return write.RemoteStore(url, token, AGENT, transport=httpx.MockTransport(handle))


@pytest.mark.parametrize(
    ("url", "token", "said"),
    [
        ("http://server.example/mcp", "server-token", "not the server's https address"),
        ("", "server-token", "not the server's https address"),
        ("https:///mcp", "server-token", "not the server's https address"),
        (REMOTE, "", "CPERSONA_AUTH_TOKEN is not set"),
    ],
)
def test_a_remote_server_is_written_to_only_over_https_and_with_its_token(url, token, said):
    seen = []
    with pytest.raises(write.WriteError, match=said):
        _remote_store(httpx.Response(200), seen, url=url, token=token)
    assert seen == []


def test_a_request_goes_to_the_remote_servers_api_with_its_token():
    seen = []
    store = _remote_store(httpx.Response(200, json={"ok": True, "results": [{"ok": True}]}), seen)
    assert store.send([{"op": "delete", "memory_id": 1}], True) == [{"ok": True}]
    (request,) = seen
    assert (request.method, str(request.url)) == ("POST", "https://server.example/team/api/v1/batch")
    assert request.headers["authorization"] == "Bearer server-token"
    assert json.loads(request.content) == {"agent_id": AGENT, "dry_run": True, "ops": [{"op": "delete", "memory_id": 1}]}
    # A records file names the server, never the credentials a URL may carry.
    assert store.db_path == "https://server.example/team"
    assert _remote_store(httpx.Response(200), url="https://me:secret@server.example/mcp?x=1").db_path == "https://server.example"


def test_a_remote_servers_redirect_is_not_followed():
    seen = []
    store = _remote_store(httpx.Response(307, headers={"location": "https://elsewhere.example/api/v1/batch"}), seen)
    with pytest.raises(write.WriteError, match="answered 307 with another address, which is not followed"):
        store.send([{"op": "delete", "memory_id": 1}], False)
    assert [str(request.url.host) for request in seen] == ["server.example"]


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        # A server whose API has no write route (an earlier one).
        (httpx.Response(404, json={"ok": False, "error": "not found"}), "answered 404, not as its write route answers"),
        # A server that does not serve the API: the path is its MCP endpoint's.
        (
            httpx.Response(406, json={"jsonrpc": "2.0", "id": "server-error", "error": {"code": -32600, "message": "Not Acceptable"}}),
            "answered 406, not as its write route answers",
        ),
        (httpx.Response(400, json={"jsonrpc": "2.0", "error": {"code": -32700}}), "answered 400, not as its write route answers"),
        (httpx.Response(200, content=b"<html>"), "answered 200, not as its write route answers"),
        (httpx.Response(401, json={"error": "unauthorized"}), "answered 401, not as its write route answers"),
        # The route refuses with "ok": false and nothing else that is false.
        (httpx.Response(400, json={"ok": 0, "error": "x"}), "answered 400, not as its write route answers"),
    ],
)
def test_an_answer_that_is_not_the_remote_routes_stops_the_run_with_what_to_check(answer, said):
    store = _remote_store(answer)
    with pytest.raises(write.WriteError, match=said) as raised:
        store.send([{"op": "delete", "memory_id": 1}], False)
    # Not taken for the route's refusal of the request, which would send it again in halves.
    assert not isinstance(raised.value, write.NotRun)
    assert "CPERSONA_HTTP_WRITE_ROUTE" in str(raised.value)


@pytest.mark.parametrize("kind", ["local", "remote"])
def test_only_the_routes_own_refusal_is_a_request_to_send_in_halves(monkeypatch, kind):
    refusal = httpx.Response(400, json={"ok": False, "error": "ops[0]: id is too long; nothing was run"})
    other = httpx.Response(400, json={"jsonrpc": "2.0", "error": {"code": -32700, "message": "Parse error"}})
    stores = []
    for answer in (refusal, other):
        if kind == "remote":
            stores.append(_remote_store(answer))
        else:
            store = _service_store(monkeypatch, _Reader())
            monkeypatch.setattr(service_proof, "request", lambda method, url, token, answer=answer, **kwargs: answer)
            stores.append(store)
            with pytest.raises(write.NotRun if answer is refusal else write.WriteError) as raised:
                store.send([{"op": "delete", "memory_id": 1}], False)
            assert isinstance(raised.value, write.NotRun) is (answer is refusal)
    if kind == "remote":
        with pytest.raises(write.NotRun, match="id is too long"):
            stores[0].send([{"op": "delete", "memory_id": 1}], False)
        with pytest.raises(write.WriteError) as raised:
            stores[1].send([{"op": "delete", "memory_id": 1}], False)
        assert not isinstance(raised.value, write.NotRun)


def test_reading_a_row_on_a_remote_server():
    answers = {
        7: httpx.Response(200, json={"id": 7, "agent_id": AGENT, "content": "mine"}),
        # Another agent's row, whichever way its name sorts against this one's.
        8: httpx.Response(200, json={"id": 8, "agent_id": "another-agent", "content": "theirs"}),
        9: httpx.Response(404, json={"ok": False, "error": "No memory with that id."}),
        10: httpx.Response(403, json={"ok": False, "error": "This connection is scoped per user."}),
        11: httpx.Response(406, json={"jsonrpc": "2.0", "error": {"code": -32600}}),
        # A proxy in front of the server that has nothing at the path.
        12: httpx.Response(404, content=b"<html>Not Found</html>"),
        13: httpx.Response(404, json={"ok": 0}),
        # The route's own failure is not a row that is gone.
        14: httpx.Response(500, json={"ok": False, "error": "the store is locked"}),
    }
    seen = []
    store = _remote_store(lambda request: answers[int(request.url.params["id"])], seen)
    assert "another-agent" < AGENT
    assert store.row(7)["content"] == "mine" and store.row(8) is None and store.row(9) is None
    with pytest.raises(write.WriteError, match="answered 404, not as its read API answers"):
        store.row(13)
    with pytest.raises(write.WriteError, match="answered 500: the store is locked$"):
        store.row(14)
    with pytest.raises(write.WriteError, match="answered 403: This connection is scoped per user"):
        store.row(10)
    # Not a row that is gone: a server without the read API says nothing about the row.
    with pytest.raises(write.WriteError, match="answered 406, not as its read API answers"):
        store.row(11)
    with pytest.raises(write.WriteError, match="answered 404, not as its read API answers"):
        store.row(12)
    assert {(request.method, request.url.path) for request in seen} == {("GET", "/team/api/v1/memory")}


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        # The route's own failure: what it said, not the advice for a server without the route.
        (httpx.Response(500, json={"ok": False, "error": "the store is locked"}), "answered 500: the store is locked$"),
        # Results are taken from an answer that is a success and has one for each operation.
        (httpx.Response(500, json={"results": [{"ok": True}]}), "answered 500: not as the write route answers$"),
        (httpx.Response(200, json={"results": [{"ok": True}, {"ok": True}]}), "answered 200: not as the write route answers$"),
        (httpx.Response(200, json={"results": []}), "answered 200: not as the write route answers$"),
        # A reason that is not text is not quoted.
        (httpx.Response(500, json={"ok": False, "error": {"code": 5}}), "answered 500: not as the write route answers$"),
    ],
)
def test_a_remote_answer_of_the_route_that_is_not_a_success_stops_the_run(answer, said):
    with pytest.raises(write.WriteError, match=said) as raised:
        _remote_store(answer).send([{"op": "delete", "memory_id": 1}], False)
    assert not isinstance(raised.value, write.NotRun)
    assert "CPERSONA_HTTP_WRITE_ROUTE" not in str(raised.value)


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_remote_request_a_proxy_stopped_waiting_for_is_not_taken_for_a_missing_route(status):
    # A proxy that ends a long request answers for the server, which may go on
    # running it: the run stops, and the records it sent are left to the next run.
    with pytest.raises(write.WriteError, match=f"answered {status}: it, or a proxy in front of it, did not finish") as raised:
        _remote_store(httpx.Response(status, content=b"<html>Gateway Timeout</html>")).send([{"op": "delete", "memory_id": 1}], False)
    assert not isinstance(raised.value, write.NotRun)
    assert "may have run" in str(raised.value) and "CPERSONA_HTTP_WRITE_ROUTE" not in str(raised.value)
    with pytest.raises(write.WriteError, match=f"answered {status}: it, or a proxy in front of it, did not finish the request$"):
        _remote_store(httpx.Response(status, content=b"<html>Bad Gateway</html>")).row(7)
    # The route's own answer with that status says what it says.
    with pytest.raises(write.WriteError, match=f"answered {status}: stopping$"):
        _remote_store(httpx.Response(status, json={"ok": False, "error": "stopping"})).send([{"op": "delete", "memory_id": 1}], False)


def test_a_remote_refusal_whose_reason_is_not_text_is_sent_in_halves_without_quoting_it():
    with pytest.raises(write.NotRun, match="does not take it: bad request$"):
        _remote_store(httpx.Response(400, json={"ok": False, "error": {"code": 5}})).send([{"op": "delete", "memory_id": 1}], False)


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (httpx.ConnectError("connection refused"), "the server did not answer: connection refused$"),
        (httpx.ReadTimeout(""), "the server did not answer: ReadTimeout$"),
    ],
)
def test_a_remote_server_that_does_not_answer_stops_the_run(error, said):
    def handle(request):
        raise error

    with pytest.raises(write.WriteError, match=said):
        _remote_store(handle).send([{"op": "delete", "memory_id": 1}], False)


@pytest.mark.asyncio
async def test_a_remote_server_that_is_not_named_ends_the_command_before_anything_is_read(stage, monkeypatch):
    monkeypatch.setattr(cli, "_store", _COMMANDS_STORE)
    monkeypatch.delenv("CPERSONA_REMOTE_URL", raising=False)
    monkeypatch.setenv("CPERSONA_AUTH_TOKEN", TOKEN)
    stage.files(a=_note("A."))
    code, printed = await stage.run("--remote")
    assert code == 2 and "not the server's https address" in printed and "Traceback" not in printed


class _AppTransport(httpx.BaseTransport):
    """The network, as far as an app in this process on its loop: the command runs off the loop."""

    def __init__(self, app, loop):
        self.app, self.loop = app, loop

    def handle_request(self, request):
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="https://server.example") as http:
                answer = await http.request(
                    request.method, request.url.raw_path.decode(), headers=dict(request.headers), content=request.read()
                )
            return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)

        return asyncio.run_coroutine_threadsafe(go(), self.loop).result(timeout=30)


@pytest.mark.asyncio
async def test_the_command_writes_to_a_remote_server_and_rebuilds_from_it(stage, monkeypatch):
    # The server opens the write route, and serves no dashboard: the command needs none.
    monkeypatch.setattr(config, "HTTP_WRITE_ROUTE", True)
    monkeypatch.setattr(config, "DASHBOARD_REMOTE", False)

    async def endpoint(scope, receive, send):  # pragma: no cover - never reached
        raise AssertionError("the import command reached the MCP endpoint")

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield

    app = server._build_http_app(TOKEN, endpoint, lifespan)
    transport = _AppTransport(app, asyncio.get_running_loop())
    sent = []
    real = write.RemoteStore

    def remote_store(url, token, agent_id):
        made = real(url, token, agent_id, transport=transport)
        sent.append((url, token))
        return made

    monkeypatch.setattr(cli, "_store", _COMMANDS_STORE)
    monkeypatch.setattr(write, "RemoteStore", remote_store)
    monkeypatch.setenv("CPERSONA_REMOTE_URL", "https://server.example/mcp")
    monkeypatch.setenv("CPERSONA_AUTH_TOKEN", TOKEN)
    stage.files(a=_note("A first."), b=_note("B first."))
    code, report = await stage.run("--remote")
    assert code == 0, report
    assert report["write"]["added"] == 2 and report["write"]["store"] == "https://server.example"
    assert stage.header()["store"] == "https://server.example"
    rows = await stage.rows()
    assert sorted(row["content"].splitlines()[-1] for row in rows.values()) == ["A first.", "B first."]
    # A later run reads the rows it noted from the server, and writes over the one that changed.
    stage.files(a=_note("A again."))
    code, report = await stage.run("--remote", previous=True)
    assert (code, report["write"]["rewritten"], report["write"]["added"]) == (0, 1, 0), report
    assert sorted(row["content"].splitlines()[-1] for row in (await stage.rows()).values()) == ["A again.", "B first."]
    assert sent == [("https://server.example/mcp", TOKEN)] * 2
    # The same file is not acted on against a store on this machine: its rows are the server's.
    monkeypatch.setattr(cli, "_store", lambda args: (stage.store, ""))
    code, printed = await stage.run(previous=True)
    assert code == 2 and "lists rows of store https://server.example" in printed


# ---- The choice of operations, on records made by hand


class _Scripted:
    """A store that answers from a script and keeps what it was sent."""

    def __init__(self, answer):
        self.answer, self.sent = answer, []

    def send(self, ops, dry_run):
        self.sent.append((ops, dry_run))
        return [self.answer(op, dry_run) for op in ops]

    def row(self, row_id):  # pragma: no cover - not reached by these scripts
        raise AssertionError("no row is read")


def test_an_answer_without_a_row_is_not_noted_as_one():
    run = Run("Notes", "notes", 1, MODE_IMPORT, "2026-12-07")
    records = [Record(id=key, ref=f"{key}.md", text=key, content_hash=content_hash(key)) for key in ("a", "b", "c")]
    answers = {
        "a": {"ok": True, "result": "skipped", "reason": "duplicate (unique index)"},
        "b": {"ok": False, "result": "rejected", "reason": "empty after sanitization"},
        "c": {"ok": False, "error": "the handler broke"},
    }
    outcome, lines = write.write(run, records, _Scripted(lambda op, dry: answers[op["id"]]))
    assert outcome.added == 0 and outcome.already_there == 0
    assert [line["row_id"] for line in lines] == [None, None, None]
    assert [(item["ref"], item["why"]) for item in outcome.refused] == [
        ("a.md", "duplicate (unique index)"), ("b.md", "empty after sanitization"), ("c.md", "the handler broke"),
    ]
    assert [record.row_id for record in records] == [None, None, None]


def test_a_run_that_names_no_folder_takes_no_row_as_its_own():
    # As a caller of this module that builds a Run by hand may leave it.
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07")
    record = Record(id="a", ref="a.md", text="new text", content_hash=content_hash("new text"))
    held = {
        "msg_id": "a",
        "content": "(indexed)\nold text",
        "metadata": json.dumps({"imported_from": {"source": "Notes", "mode": "index", "root": ""}}),
    }

    class Store(_Scripted):
        def row(self, row_id):
            return held

    store = Store(lambda op, dry: {"ok": True, "result": "skipped", "id": 5})
    outcome, _lines = write.write(run, [record], store)
    assert [op["op"] for ops, _dry in store.sent for op in ops] == ["add"]
    assert outcome.rewritten == 0 and record.row_id is None
    assert [item["op"] for item in outcome.refused] == ["add"]


# ---- What an independent review found the first version of this doing


def _swap_rows(stage, one, other):
    """Make the records file name each of two records' rows for the other."""
    head, *lines = stage.out.read_text(encoding="utf-8").splitlines()
    lines = [json.loads(line) for line in lines]
    by_id = {line["id"]: line for line in lines}
    by_id[one]["row_id"], by_id[other]["row_id"] = by_id[other]["row_id"], by_id[one]["row_id"]
    stage.out.write_text("\n".join([head, *(json.dumps(line) for line in lines)]) + "\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_a_file_that_names_another_records_row_of_the_same_folder_is_put_right(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    first = await stage.rows()
    right = stage.noted()
    _swap_rows(stage, "memory-index:a", "memory-index:b")
    # Nothing changed in the folder: the store is asked, and the file names the right rows again.
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["rewritten"], report["write"]["already_there"]) == (0, 0, 0, 2)
    assert await stage.rows() == first and stage.noted() == right


@pytest.mark.asyncio
async def test_a_gone_record_is_deleted_by_its_own_row_not_by_the_row_the_file_names(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    first = await stage.rows()
    _swap_rows(stage, "memory-index:a", "memory-index:b")
    stage.files(b=None)
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["deleted"]) == (0, 1)
    # The file named a's row for b. The row deleted is the one that carries b's id.
    assert await stage.rows() == {"memory-index:a": first["memory-index:a"]}


@pytest.mark.asyncio
async def test_a_memory_stored_by_hand_under_a_gone_records_id_is_not_deleted(stage):
    stage.files(kept=_note("Stays."), dropped=_note("Goes."))
    await stage.run()
    rows = await stage.rows()
    # The run's row is deleted, and an agent stores its own memory under that id with the same words.
    await server.registry._handlers["delete_memory"]({"agent_id": AGENT, "memory_id": rows["memory-index:dropped"]["id"]})
    line = stage.lines()["memory-index:dropped"]
    stored = await server.registry._handlers["store"](
        {"agent_id": AGENT, "id": "memory-index:dropped", "content": line["provenance_line"] + "\n" + line["text"]}
    )
    assert stored["result"] == "stored"
    by_hand = (await stage.rows())["memory-index:dropped"]
    stage.files(dropped=None)
    code, report = await stage.run(previous=True)
    assert code == 1 and report["write"]["deleted"] == 0
    (refused,) = report["write"]["refused"]
    assert (refused["ref"], refused["op"]) == ("dropped.md", "delete") and "holds no row" in refused["why"]
    assert (await stage.rows())["memory-index:dropped"] == by_hand
    # Nothing of this folder is there for the record, so the file stops listing it.
    assert stage.noted() == {"memory-index:kept": rows["memory-index:kept"]["id"]}


@pytest.mark.parametrize("mode", [MODE_INDEX, MODE_IMPORT])
@pytest.mark.asyncio
async def test_a_file_from_a_run_that_only_read_is_no_claim_that_the_store_holds_anything(stage, mode):
    stage.files(a=_note("A."), b=_note("B."))
    code, report = await stage.run(write=False, mode=mode)
    assert stage.noted() == {"memory-index:a": None, "memory-index:b": None}
    code, report = await stage.run(previous=True, mode=mode)
    assert (code, report["write"]["added"]) == (0, 2)
    assert sorted(await stage.rows()) == ["memory-index:a", "memory-index:b"]


@pytest.mark.asyncio
async def test_after_an_import_a_file_that_only_moved_is_not_imported_again(stage):
    stage.files(a=_note("Text."), other=_note("Other."))
    await stage.run(mode="import")
    first = await stage.rows()
    lines = stage.lines()
    stage.files(a=None, b=_note("Text."))
    for _again in range(2):
        code, report = await stage.run(mode="import", previous=True)
        # Both are there: the file that did not move, and the text of the one that did.
        assert (code, report["write"]["added"], report["write"]["already_there"]) == (0, 0, 2)
        assert (report["write"]["left_changed"], report["write"]["left_gone"]) == (0, 1)
        assert await stage.rows() == first
        # The row is where it was imported, under the name it had then.
        assert stage.lines()["memory-index:a"] == lines["memory-index:a"]
        assert stage.noted()["memory-index:b"] is None
    # A row belongs to a name here too: edited under its new name, the file is a
    # file the store has not seen, and it is imported.
    stage.files(b=_note("Text, edited."))
    code, report = await stage.run(mode="import", previous=True)
    assert (code, report["write"]["added"], report["write"]["left_changed"]) == (0, 1, 0)
    rows = await stage.rows()
    assert {key: rows[key] for key in first} == first and rows["memory-index:b"]["content"].endswith("Text, edited.")


@pytest.mark.asyncio
async def test_a_record_the_store_cut_short_is_not_rewritten_on_every_run(stage):
    stage.files(long=_note("y" * (config.MAX_CONTENT_LENGTH + 100)), padded=_note("Ends in blank lines.\n\n\n"))
    code, report = await stage.run(out=False)
    assert (code, report["write"]["added"]) == (0, 2)
    first = await stage.rows()
    assert len(first["memory-index:long"]["content"]) == config.MAX_CONTENT_LENGTH
    # Without the earlier file every record is settled with the store, on another day.
    code, report = await stage.run(out=False, day="2026-12-08")
    assert (code, report["write"]["rewritten"], report["write"]["already_there"]) == (0, 0, 2)
    assert await stage.rows() == first
    # A change past the cut changes nothing the store keeps; one before it does.
    stage.files(long=_note("z" + "y" * (config.MAX_CONTENT_LENGTH + 99)))
    code, report = await stage.run(out=False, day="2026-12-09")
    assert (code, report["write"]["rewritten"], report["write"]["already_there"]) == (0, 1, 1)


@pytest.mark.asyncio
async def test_a_row_deleted_in_the_store_is_written_again_where_the_source_is_the_original(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    first = await stage.rows()
    await server.registry._handlers["delete_memory"]({"agent_id": AGENT, "memory_id": first["memory-index:a"]["id"]})
    stage.store.sent.clear()
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["rewritten"]) == (0, 1, 0)
    rows = await stage.rows()
    assert sorted(rows) == ["memory-index:a", "memory-index:b"]
    assert rows["memory-index:b"] == first["memory-index:b"]
    assert stage.noted() == {key: row["id"] for key, row in rows.items()}
    # Each row the file names was read, and nothing but the missing record was sent.
    assert sorted(stage.store.rows_read) == sorted(row["id"] for row in first.values())
    assert [(len(ops), dry) for ops, dry in stage.store.sent] == [(1, False)]


@pytest.mark.asyncio
async def test_a_row_edited_in_the_store_is_written_over_where_the_source_is_the_original(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    first = await stage.rows()
    row_id = first["memory-index:a"]["id"]
    await server.registry._handlers["update_memory"](
        {"agent_id": AGENT, "memory_id": row_id, "content": "something an agent wrote over it"}
    )
    code, report = await stage.run(previous=True, day="2026-12-08")
    assert (code, report["write"]["rewritten"], report["write"]["added"]) == (0, 1, 0)
    rows = await stage.rows()
    assert rows["memory-index:a"]["id"] == row_id and rows["memory-index:a"]["content"].endswith("A.")
    assert rows["memory-index:b"] == first["memory-index:b"]


@pytest.mark.asyncio
async def test_a_row_deleted_in_the_store_stays_deleted_after_an_import(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run(mode="import")
    first = await stage.rows()
    await server.registry._handlers["delete_memory"]({"agent_id": AGENT, "memory_id": first["memory-index:a"]["id"]})
    stage.store.sent.clear()
    code, report = await stage.run(mode="import", previous=True)
    # The store's copy is the original, and its owner deleted it.
    assert (code, report["write"]["added"]) == (0, 0)
    assert sorted(await stage.rows()) == ["memory-index:b"]
    assert stage.store.sent == []


@pytest.mark.asyncio
async def test_a_file_that_moves_gets_a_row_under_its_new_id_and_the_old_row_is_deleted(stage):
    stage.files(a=_note("The first memory."), other=_note("Other."))
    await stage.run(day="2026-12-01")
    first = await stage.rows()
    stage.files(a=None, b=_note("The first memory."))
    code, report = await stage.run(previous=True, day="2026-12-02")
    assert (code, report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (0, 1, 0, 1)
    rows = await stage.rows()
    assert sorted(rows) == ["memory-index:b", "memory-index:other"]
    assert rows["memory-index:b"]["id"] != first["memory-index:a"]["id"]
    assert rows["memory-index:b"]["content"].startswith(f"[b] (indexed from {SOURCE}, b.md, 2026-12-02)")
    assert stage.noted() == {key: row["id"] for key, row in rows.items()}
    # The record is its place from here on: runs that change nothing, an edit, a deletion.
    await stage.run(previous=True, day="2026-12-03")
    assert await stage.rows() == rows
    stage.files(b=_note("The first memory, edited."))
    code, report = await stage.run(previous=True, day="2026-12-04")
    assert (code, report["write"]["added"], report["write"]["rewritten"]) == (0, 0, 1)
    edited = await stage.rows()
    assert edited["memory-index:b"]["id"] == rows["memory-index:b"]["id"]
    stage.files(b=None)
    code, report = await stage.run(previous=True, day="2026-12-05")
    assert (code, report["write"]["deleted"]) == (0, 1)
    assert sorted(await stage.rows()) == ["memory-index:other"]


@pytest.mark.parametrize("with_file", [True, False])
@pytest.mark.asyncio
async def test_a_new_file_under_a_moved_files_old_name_leaves_the_moved_memorys_row_alone(stage, with_file):
    stage.files(a=_note("The first memory."))
    await stage.run()
    stage.files(a=None, b=_note("The first memory."))
    await stage.run(previous=True)
    moved = (await stage.rows())["memory-index:b"]
    # A file of the old name appears again. It is another memory, with a row of its own.
    stage.files(a=_note("A second memory."))
    if not with_file:
        # The earlier run's file was lost: every record is settled with the store.
        stage.out.unlink()
    code, report = await stage.run(previous=with_file)
    assert (code, report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (0, 1, 0, 0)
    rows = await stage.rows()
    assert rows["memory-index:b"] == moved
    assert rows["memory-index:a"]["content"].endswith("A second memory.")
    assert stage.noted() == {key: row["id"] for key, row in rows.items()}
    # Each file's row follows that file alone.
    stage.files(b=None, a=_note("A second memory, edited."))
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["rewritten"], report["write"]["deleted"]) == (0, 1, 1)
    (left,) = (await stage.rows()).values()
    assert left["id"] == rows["memory-index:a"]["id"] and left["content"].endswith("A second memory, edited.")


@pytest.mark.asyncio
async def test_two_files_that_trade_names_each_keep_the_row_of_their_name(stage):
    stage.files(a=_note("One."), b=_note("Two."))
    await stage.run()
    first = await stage.rows()
    stage.files(a=_note("Two."), b=_note("One."))
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["rewritten"], report["write"]["added"], report["write"]["deleted"]) == (0, 2, 0, 0)
    rows = await stage.rows()
    assert {key: row["id"] for key, row in rows.items()} == {key: row["id"] for key, row in first.items()}
    assert rows["memory-index:a"]["content"].endswith("Two.") and rows["memory-index:b"]["content"].endswith("One.")


@pytest.mark.asyncio
async def test_a_moved_file_whose_old_row_is_locked_is_added_and_the_old_row_is_listed(stage):
    stage.files(a=_note("Kept under lock."))
    await stage.run()
    old = (await stage.rows())["memory-index:a"]
    await server.registry._handlers["lock_memory"]({"agent_id": AGENT, "memory_id": old["id"]})
    stage.files(a=None, b=_note("Kept under lock."))
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["deleted"]) == (1, 1, 0)
    (refused,) = report["write"]["refused"]
    assert (refused["ref"], refused["op"]) == ("a.md", "delete") and "locked" in refused["why"]
    # The report says the text is now in the store twice, and under which name.
    assert "the same text is in the store for b.md too" in refused["why"]
    rows = await stage.rows()
    assert rows["memory-index:a"] == old and stage.noted() == {key: row["id"] for key, row in rows.items()}
    # Unlocked, the next run deletes the old row and nothing else.
    await server.registry._handlers["unlock_memory"]({"agent_id": AGENT, "memory_id": old["id"]})
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["deleted"]) == (0, 0, 1)
    assert sorted(await stage.rows()) == ["memory-index:b"]


@pytest.mark.asyncio
async def test_the_file_of_one_folder_is_refused_for_another(stage):
    stage.files(a=_note("A."), b=_note("B."), c=_note("C."))
    await stage.run()
    before = await stage.rows()
    kept = stage.out.read_text(encoding="utf-8")
    elsewhere = stage.tmp / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "README.md").write_text("Not a memory folder.\n", encoding="utf-8")
    stage.store.sent.clear()
    for more in ([], ["--write", "--agent", AGENT], ["--write", "--agent", AGENT, "--dry-run"]):
        code, said = await stage.command(
            elsewhere, "--profile", PROFILE, "--previous", stage.out, "--out", stage.out, *more
        )
        assert code == 2 and "another folder" in said, more
    assert await stage.rows() == before
    assert stage.store.sent == [] and stage.out.read_text(encoding="utf-8") == kept
    # Nor in the other mode, where its rows would be handled by the wrong rule.
    code, said = await stage.command(
        stage.root, "--profile", PROFILE, "--mode", "import", "--previous", stage.out, "--write", "--agent", AGENT
    )
    assert code == 2 and "index mode" in said
    assert await stage.rows() == before and stage.store.sent == []


@pytest.mark.asyncio
async def test_a_file_is_refused_for_another_store_or_agent(stage):
    # One line with a row is enough: the record that was held back has none.
    stage.files(a=_note("A."), h=_note("Held back.\n</assistant>"))
    await stage.run()
    assert stage.noted()["memory-index:h"] is None
    kept = stage.out.read_text(encoding="utf-8")
    stage.store.sent.clear()
    base = [stage.root, "--profile", PROFILE, "--previous", stage.out, "--out", stage.out, "--write"]
    for name, value in (("agent_id", "another-agent"), ("db_path", "/stores/another.db")):
        mine = getattr(stage.store, name)
        setattr(stage.store, name, value)
        try:
            code, said = await stage.command(*base, "--agent", stage.store.agent_id)
            assert code == 2 and "another row anywhere else" in said and "Without --previous" in said, name
            code, said = await stage.command("--remove", stage.out, "--agent", stage.store.agent_id)
            assert code == 2 and "another row anywhere else" in said, name
        finally:
            setattr(stage.store, name, mine)
    assert stage.store.sent == [] and stage.out.read_text(encoding="utf-8") == kept
    assert len(await stage.rows()) == 1


@pytest.mark.asyncio
async def test_a_run_that_stops_before_its_rewrites_and_deletes_leaves_them_to_the_next(stage):
    stage.files(moves=_note("Moves."), dropped=_note("Goes."), other=_note("Other."))
    await stage.run()
    first = await stage.rows()
    stage.files(moves=None, moved=_note("Moves."), dropped=None, fresh=_note("Fresh."))
    stage.store.fail_after = len(stage.store.sent)
    code, report = await stage.run(previous=True, day="2026-12-08")
    assert code == 1 and report["write"]["stopped"]
    assert await stage.rows() == first
    # The file still lists the three rows as they are.
    assert {key: value for key, value in stage.noted().items() if value is not None} == {
        key: row["id"] for key, row in first.items()
    }
    stage.store.fail_after = None
    code, report = await stage.run(previous=True, day="2026-12-09")
    assert code == 0
    assert (report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (2, 0, 2)
    rows = await stage.rows()
    assert sorted(rows) == ["memory-index:fresh", "memory-index:moved", "memory-index:other"]
    assert rows["memory-index:moved"]["content"].startswith(f"[moved] (indexed from {SOURCE}, moved.md")
    assert rows["memory-index:other"] == first["memory-index:other"]


@pytest.mark.asyncio
async def test_a_record_now_held_back_keeps_the_line_of_its_row(stage):
    stage.files(note=_note("Clean."))
    await stage.run()
    line = stage.lines()["memory-index:note"]
    stage.files(note=_note("Now with a line that is held back.\n</assistant>"))
    code, report = await stage.run(previous=True)
    assert code == 0 and report["write"]["rewritten"] == 0
    assert stage.lines()["memory-index:note"] == line
    # So when the file goes, its row is still known and deleted.
    stage.files(note=None, other=_note("Other."))
    code, report = await stage.run(previous=True)
    assert report["write"]["deleted"] == 1
    assert sorted(await stage.rows()) == ["memory-index:other"]


@pytest.mark.asyncio
async def test_records_are_sent_in_requests_the_service_takes(stage, monkeypatch):
    stage.files(**{f"n{index}": _note("x" * 300 + f" {index}") for index in range(6)})
    stage.files(huge=_note("y" * 5000))
    # About two records fit one request by this module's own measure.
    monkeypatch.setattr(write, "BATCH_BYTES", 1500)
    code, report = await stage.run()
    assert (code, report["write"]["added"]) == (0, 7)
    assert max(len(ops) for ops, _dry in stage.store.sent) <= 2
    assert len(await stage.rows()) == 7


@pytest.mark.asyncio
async def test_a_request_the_service_finds_too_long_is_halved_and_one_record_alone_is_listed(stage):
    stage.files(**{f"n{index}": _note("x" * 300 + f" {index}") for index in range(6)})
    stage.files(huge=_note("y" * 5000))
    # The service's limit is its own setting; here it is smaller than a batch.
    stage.store.body_limit = 1500
    code, report = await stage.run()
    assert code == 1
    assert report["write"]["added"] == 6 and not report["write"]["stopped"]
    (refused,) = report["write"]["refused"]
    assert (refused["ref"], refused["op"]) == ("huge.md", "add") and "longer than" in refused["why"]
    assert len(await stage.rows()) == 6
    assert stage.noted()["memory-index:huge"] is None


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (httpx.Response(413, json={"error": "payload_too_large"}), "longer than the store's service takes"),
        (httpx.Response(400, json={"ok": False, "error": "ops[0]: id is too long; nothing was run"}), "id is too long"),
    ],
)
def test_a_request_refused_before_any_of_it_ran_is_told_apart(monkeypatch, answer, said):
    store = _service_store(monkeypatch, _Reader())
    monkeypatch.setattr(service_proof, "request", lambda method, url, token, **kwargs: answer)
    with pytest.raises(write.NotRun, match=said):
        store.send([{"op": "delete", "memory_id": 1}], False)


@pytest.mark.asyncio
async def test_what_the_access_table_refuses_is_not_a_run_that_went_well(stage):
    acl.activate(acl.AclConfig(grants_by_client={"local": {AGENT: acl.PERM_READ}}, token_entries=()))
    stage.files(a=_note("A."))
    code, report = await stage.run()
    assert code == 1 and report["write"]["added"] == 0
    assert [item["op"] for item in report["write"]["refused"]] == ["add"]
    assert await stage.rows() == {}


@pytest.mark.asyncio
async def test_a_failed_write_of_the_records_file_leaves_the_earlier_one(stage, monkeypatch):
    stage.files(a=_note("A."))
    await stage.run()
    kept = stage.out.read_text(encoding="utf-8")
    stage.files(b=_note("B."))
    real = json.dumps
    calls = {"n": 0}

    def dumps(value, **kwargs):
        if kwargs.get("ensure_ascii") is False and isinstance(value, dict) and value.get("id") == "memory-index:b":
            calls["n"] += 1
            raise OSError("disk full")
        return real(value, **kwargs)

    monkeypatch.setattr(cli.json, "dumps", dumps)
    with pytest.raises(OSError, match="disk full"):
        await stage.run(previous=True)
    assert calls["n"] == 1
    assert stage.out.read_text(encoding="utf-8") == kept
    assert sorted(path.name for path in stage.tmp.iterdir() if path.name.startswith("run.jsonl")) == ["run.jsonl"]


# ---- What a second review found: files that are there, files that were edited, requests of one bad record


@pytest.mark.asyncio
async def test_a_file_that_is_there_and_cannot_be_read_keeps_its_row(stage):
    stage.files(note=_note("Readable."), other=_note("Other."), blank=_note("Soon empty."))
    await stage.run()
    first = await stage.rows()
    # Saved again in another encoding, and emptied: both files are still in the folder.
    (stage.root / "note.md").write_bytes(_note("Caf\u00e9.").encode("latin-1"))
    (stage.root / "blank.md").write_text("", encoding="utf-8")
    code, report = await stage.run(previous=True)
    assert code == 1 and report["write"]["deleted"] == 0
    assert sorted((item["ref"], item["op"]) for item in report["write"]["refused"]) == [
        ("blank.md", "delete"), ("note.md", "delete"),
    ]
    assert all("was not read" in item["why"] for item in report["write"]["refused"])
    assert await stage.rows() == first
    assert stage.noted() == {key: row["id"] for key, row in first.items()}
    # Readable again, the record is its row's once more; gone for good, the row is deleted.
    stage.files(note=_note("Readable."), blank=None)
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["deleted"], report["write"]["rewritten"], report["write"]["added"]) == (0, 1, 0, 0)
    assert sorted(await stage.rows()) == ["memory-index:note", "memory-index:other"]


@pytest.mark.asyncio
async def test_a_file_of_a_run_that_read_the_folder_under_another_name_is_refused(stage):
    from cpersona.importer import markdown_tree

    stage.files(keep=_note("Keep."), dropped=_note("Goes."))
    await stage.run()
    before, kept = await stage.rows(), stage.out.read_text(encoding="utf-8")
    shipped = Path(markdown_tree.__file__).parent / "profiles" / f"{PROFILE}.json"
    renamed = stage.tmp / "profile.json"
    renamed.write_text(json.dumps({**json.loads(shipped.read_text()), "source": "Another name"}), encoding="utf-8")
    stage.files(dropped=None)
    stage.store.sent.clear()
    code, said = await stage.command(
        stage.root, "--profile", renamed, "--write", "--agent", AGENT, "--out", stage.out, "--previous", stage.out
    )
    assert code == 2 and "'Another name'" in said and "the rows carry the first name" in said
    assert await stage.rows() == before and stage.out.read_text(encoding="utf-8") == kept and stage.store.sent == []


@pytest.mark.asyncio
async def test_remove_refuses_a_file_that_does_not_say_whose_rows_it_names(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    before = await stage.rows()
    head, *lines = stage.out.read_text(encoding="utf-8").splitlines()
    for missing in ("root", "source", "mode"):
        header = {key: value for key, value in json.loads(head).items() if key != missing}
        stage.out.write_text("\n".join([json.dumps(header), *lines]) + "\n", encoding="utf-8")
        kept = stage.out.read_text(encoding="utf-8")
        code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
        assert code == 2 and "Nothing was deleted" in said, missing
        assert await stage.rows() == before and stage.out.read_text(encoding="utf-8") == kept


@pytest.mark.asyncio
async def test_a_record_the_route_does_not_take_is_listed_and_the_rest_is_written(stage):
    long_name = "n" * 250
    stage.files(a=_note("A."), b=_note("B."), **{long_name: _note("Its id is longer than the route takes.")})
    code, report = await stage.run()
    assert code == 1 and not report["write"]["stopped"]
    assert report["write"]["added"] == 2
    (refused,) = report["write"]["refused"]
    assert (refused["ref"], refused["op"]) == (f"{long_name}.md", "add") and "does not take it" in refused["why"]
    assert sorted(await stage.rows()) == ["memory-index:a", "memory-index:b"]
    # The run after it deletes what is gone: it does not stop at that record either.
    stage.files(a=None)
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["deleted"], report["write"]["stopped"]) == (1, 1, "")
    assert sorted(await stage.rows()) == ["memory-index:b"]


@pytest.mark.asyncio
async def test_a_file_that_lists_rows_is_not_written_over_by_a_run_that_was_not_given_it(stage):
    stage.files(a=_note("A."), dropped=_note("Goes."))
    await stage.run()
    before, kept = await stage.rows(), stage.out.read_text(encoding="utf-8")
    stage.files(dropped=None)
    stage.store.sent.clear()
    other = stage.tmp / "other.jsonl"
    other.write_text(kept, encoding="utf-8")
    for more in ([], ["--write", "--agent", AGENT], ["--write", "--agent", AGENT, "--previous", other]):
        code, said = await stage.command(stage.root, "--profile", PROFILE, "--out", stage.out, *more)
        assert code == 2 and "Give it to this run as --previous" in said, more
    assert await stage.rows() == before and stage.out.read_text(encoding="utf-8") == kept and stage.store.sent == []
    # A file that lists no row, or is no records file, is written over as before.
    for text in ("notes of my own\n", kept.splitlines()[0] + "\n"):
        stage.out.write_text(text, encoding="utf-8")
        code, _report = await stage.run(write=False)
        assert code == 0 and stage.noted() == {"memory-index:a": None}
    # And the file given as --previous under another spelling of its path is the same file.
    stage.out.write_text(kept, encoding="utf-8")
    link = stage.tmp / "link.jsonl"
    os.symlink(stage.out, link)
    code, report = await stage.command(
        stage.root, "--profile", PROFILE, "--json", "--write", "--agent", AGENT, "--out", stage.out, "--previous", link
    )
    assert (code, report["write"]["deleted"]) == (0, 1)


@pytest.mark.asyncio
async def test_a_run_without_the_earlier_file_notes_the_rows_it_found_even_when_it_stops(stage):
    stage.files(same=_note("Same."), edited=_note("Before."))
    await stage.run(out=False)
    first = await stage.rows()
    stage.files(edited=_note("After."))
    code, report = await stage.run("--dry-run")
    assert (code, report["write"]["already_there"], report["write"]["rewritten"]) == (0, 1, 1)
    assert await stage.rows() == first and not stage.out.exists()
    # A run that stops after finding the rows notes them, each with what it holds.
    stage.store.fail_after = len(stage.store.sent) + 1
    code, report = await stage.run()
    assert code == 1 and report["write"]["stopped"] and report["write"]["rewritten"] == 0
    stage.store.fail_after = None
    assert stage.noted() == {key: row["id"] for key, row in first.items()}
    assert stage.lines()["memory-index:edited"]["text"].endswith("Before.")
    assert stage.lines()["memory-index:same"]["text"].endswith("Same.")
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"]) == (0, 2)


@pytest.mark.asyncio
async def test_a_file_of_another_folder_that_names_no_row_is_refused_too(stage):
    stage.files(a=_note("A."))
    await stage.run(write=False)
    elsewhere = stage.tmp / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "b.md").write_text(_note("A."), encoding="utf-8")
    code, said = await stage.command(elsewhere, "--profile", PROFILE, "--previous", stage.out, "--write", "--agent", AGENT)
    assert code == 2 and "another folder" in said
    assert await stage.rows() == {}


@pytest.mark.asyncio
async def test_rows_of_records_that_never_had_one_are_not_carried_as_gone(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run(write=False)
    stage.files(b=None)
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["deleted"]) == (0, 1, 0)
    assert list(stage.noted()) == ["memory-index:a"]


@pytest.mark.asyncio
async def test_the_records_file_is_moved_into_place_and_not_written_through(stage):
    stage.files(a=_note("A."))
    await stage.run()
    with open(stage.out, encoding="utf-8") as reader:
        stage.files(b=_note("B."))
        await stage.run(previous=True)
        # A reader that had the earlier file open still reads the whole of it.
        assert [json.loads(line).get("id") for line in reader.read().splitlines()[1:]] == ["memory-index:a"]
    assert sorted(stage.noted()) == ["memory-index:a", "memory-index:b"]


@pytest.mark.parametrize(
    ("line", "said"),
    [
        ('{"ref": "a.md"}', "line 2 is not a record"),
        ("[1, 2]", "line 2 is not a record"),
        ('"text"', "line 2 is not a record"),
        ('{"id": "x", "ref": "a.md", "content_hash": "h", "text": "t", "provenance_line": "p", "row_id": true}', "not a number"),
        ('{"id": "x", "ref": "a.md", "content_hash": "h", "text": "t", "provenance_line": "p", "row_id": "7"}', "not a number"),
    ],
)
@pytest.mark.asyncio
async def test_a_records_file_with_a_line_that_is_not_a_record_ends_the_command(stage, line, said):
    stage.files(a=_note("A."))
    await stage.run()
    before = await stage.rows()
    head = stage.out.read_text(encoding="utf-8").splitlines()[0]
    stage.out.write_text(f"{head}\n{line}\n", encoding="utf-8")
    stage.store.sent.clear()
    for command in (
        [stage.root, "--profile", PROFILE, "--previous", stage.out, "--write", "--agent", AGENT],
        ["--remove", stage.out, "--agent", AGENT],
    ):
        code, complained = await stage.command(*command)
        assert code == 2 and said in complained
    assert await stage.rows() == before and stage.store.sent == []


def test_a_records_file_that_repeats_an_id_is_not_one():
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07", root="sha256:folder")
    line = json.dumps(Record(id="a", ref="a.md", text="t", content_hash=content_hash("t"), row_id=3).to_json(run))
    with pytest.raises(plan.FormatError, match="line 3 repeats the id a"):
        plan.read_file("\n".join([json.dumps(run.header()), line, line]))
    with pytest.raises(plan.FormatError, match="first line is not an object"):
        plan.read_file("[]\n" + line)


def test_a_folder_gets_one_mark_however_its_path_is_spelled(tmp_path, monkeypatch):
    folder = tmp_path.resolve() / "Notes" / "Mémoire"
    folder.mkdir(parents=True)
    kept = cli._as_its_parents_spell_it(folder)
    assert kept == str(folder)
    # A file system that ignores case opens the folder under another spelling too.
    real_listdir, real_samefile = os.listdir, os.path.samefile
    typed = folder.parent.parent / "notes" / "MÉMOIRE"

    def samefile(one, other):
        return str(one).lower() == str(other).lower() or real_samefile(one, other)

    monkeypatch.setattr(cli.os.path, "samefile", samefile)
    monkeypatch.setattr(cli.os, "listdir", lambda path: real_listdir(str(path).replace("/notes", "/Notes")))
    assert cli._as_its_parents_spell_it(typed) == kept
    # A part no folder lists stays as typed.
    assert cli._as_its_parents_spell_it(folder / "nowhere") == str(folder / "nowhere")


def test_a_question_the_store_did_not_answer_does_not_drop_a_line():
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07", root="sha256:folder")
    gone = Record(id="gone", ref="gone.md", text="t", content_hash=content_hash("t"), row_id=5).to_json(run)
    kept = Record(id="kept", ref="kept.md", text="k", content_hash=content_hash("k"))
    answers = {"gone": {"ok": False, "error": "write access is not granted"}}

    def answer(op, dry):
        return answers.get(op.get("id"), {"ok": True, "result": "would_store" if dry else "stored", "id": 9})

    store = _Scripted(answer)
    store.row = lambda row_id: None  # the row the file names is not there
    outcome, lines = write.write(run, [kept], store, previous={"gone": gone})
    assert [(item["ref"], item["op"], item["why"]) for item in outcome.refused] == [
        ("gone.md", "delete", "write access is not granted"),
    ]
    assert [line["id"] for line in lines] == ["kept", "gone"]
    # Answered that it holds no such record, the line names nothing and is dropped.
    answers["gone"] = {"ok": True, "result": "would_store", "dry_run": True}
    outcome, lines = write.write(run, [kept], store, previous={"gone": gone})
    assert [line["id"] for line in lines] == ["kept"] and "holds no row" in outcome.refused[0]["why"]


def test_a_row_holds_a_record_when_all_but_the_day_it_was_written_is_the_same():
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07", root="sha256:folder")
    record = Record(id="a", ref="a.md", text="The text.\n", content_hash=content_hash("The text.\n"))
    as_kept = run.content(record).strip()
    assert write._holds_text({"content": as_kept}, run, record)
    assert write._holds_text({"content": as_kept.replace("2026-12-07", "2026-11-01")}, run, record)
    # Another place under the same id, another source name, another text: not the same.
    assert not write._holds_text({"content": as_kept.replace("a.md", "sub/a.md")}, run, record)
    assert not write._holds_text({"content": as_kept.replace("Notes", "Other notes")}, run, record)
    assert not write._holds_text({"content": as_kept + " And more."}, run, record)
    assert not write._holds_text({"content": "The text."}, run, record)


@pytest.mark.asyncio
async def test_a_line_catches_up_with_a_row_written_by_a_run_whose_file_was_not_kept(stage):
    stage.files(a=_note("Before."))
    await stage.run()
    stage.files(a=_note("After."))
    code, report = await stage.run(previous=True, out=False)
    assert (code, report["write"]["rewritten"]) == (0, 1)
    assert stage.lines()["memory-index:a"]["text"].endswith("Before.")
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["rewritten"], report["write"]["added"]) == (0, 0, 0)
    assert stage.lines()["memory-index:a"]["text"].endswith("After.")


@pytest.mark.asyncio
async def test_a_text_already_imported_is_not_imported_again_from_another_place(stage):
    stage.files(a=_note("The first memory."))
    await stage.run(mode="import")
    first = await stage.rows()
    # The file moves, and another takes its name.
    stage.files(a=_note("A second memory."), b=_note("The first memory."))
    code, report = await stage.run(mode="import", previous=True)
    assert (code, report["write"]["added"], report["write"]["already_there"], report["write"]["left_changed"]) == (0, 0, 1, 1)
    assert await stage.rows() == first


@pytest.mark.asyncio
async def test_a_line_stops_naming_a_row_that_turned_out_not_to_be_the_records(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    rows = await stage.rows()
    await server.registry._handlers["delete_memory"]({"agent_id": AGENT, "memory_id": rows["memory-index:a"]["id"]})
    await server.registry._handlers["store"]({"agent_id": AGENT, "id": "memory-index:a", "content": "kept by hand"})
    code, report = await stage.run(previous=True)
    assert code == 1 and [(item["ref"], item["op"]) for item in report["write"]["refused"]] == [("a.md", "add")]
    assert stage.noted() == {"memory-index:a": None, "memory-index:b": rows["memory-index:b"]["id"]}
    assert (await stage.rows())["memory-index:a"]["content"] == "kept by hand"


# ---- What a third review found: profiles other than the shipped one, and links


def _custom_profile(stage, **changes):
    from cpersona.importer import markdown_tree

    shipped = Path(markdown_tree.__file__).parent / "profiles" / f"{PROFILE}.json"
    path = stage.tmp / "custom-profile.json"
    path.write_text(json.dumps({**json.loads(shipped.read_text()), **changes}), encoding="utf-8")
    return path


async def _custom_run(stage, profile, *more):
    args = [stage.root, "--profile", profile, "--date", "2026-12-07", "--json", "--write", "--agent", AGENT]
    if stage.out.exists():
        args += ["--previous", stage.out]
    return await stage.command(*args, "--out", stage.out, *more)


@pytest.mark.asyncio
async def test_an_id_two_files_give_is_written_for_neither(stage):
    profile = _custom_profile(stage, id_fields=["id"])
    (stage.root / "p.md").write_text("---\nid: note-x\nname: P\n---\nThe original memory.\n", encoding="utf-8")
    (stage.root / "q.md").write_text("---\nid: note-q\nname: Q\n---\nAnother.\n", encoding="utf-8")
    code, report = await _custom_run(stage, profile)
    assert (code, report["write"]["added"]) == (0, 2)
    first = await stage.rows()
    # A copy of the file, which sorts before it, gives the same id.
    (stage.root / "a.md").write_text("---\nid: note-x\nname: A\n---\nA copy from the same template.\n", encoding="utf-8")
    for more in ([], ["--dry-run"]):
        code, report = await _custom_run(stage, profile, *more)
        assert code == 1 and report["write"]["rewritten"] == 0 and report["write"]["added"] == 0
        refused, other = report["write"]["refused"]
        assert (refused["ref"], refused["op"]) == ("a.md", "update") and "more than one file gives the id note-x" in refused["why"]
        # The file that was passed over is named too, with why.
        assert (other["ref"], other["op"]) == ("p.md", "add") and "same id as an earlier record (note-x)" in other["why"]
        assert await stage.rows() == first
        assert stage.noted() == {key: row["id"] for key, row in first.items()}
    # And a first run of such a folder adds neither.
    stage.out.unlink()
    await stage.conn.execute("DELETE FROM memories")
    await stage.conn.commit()
    code, report = await _custom_run(stage, profile)
    assert code == 1 and report["write"]["added"] == 1
    assert [(item["ref"], item["op"]) for item in report["write"]["refused"]] == [("a.md", "add"), ("p.md", "add")]
    assert sorted(await stage.rows()) == ["note-q"]
    # Once one of the two gives another id, both are written.
    (stage.root / "a.md").write_text("---\nid: note-a\nname: A\n---\nA copy from the same template.\n", encoding="utf-8")
    code, report = await _custom_run(stage, profile)
    assert (code, report["write"]["added"]) == (0, 2)


@pytest.mark.asyncio
async def test_a_file_cut_at_headings_that_cannot_be_read_keeps_all_its_rows(stage):
    profile = _custom_profile(stage, split="heading", id="notes:{relpath}#{anchor}")
    text = "## One\nThe first, caf\u00e9.\n\n## Two\nThe second.\n"
    (stage.root / "a.md").write_text(text, encoding="utf-8")
    (stage.root / "b.md").write_text("## Other\nAnother file.\n", encoding="utf-8")
    (stage.root / "c.md").write_text("## Goes\nA file that is removed.\n", encoding="utf-8")
    code, report = await _custom_run(stage, profile)
    assert (code, report["write"]["added"]) == (0, 4)
    first = await stage.rows()
    (stage.root / "a.md").write_bytes(text.encode("latin-1"))
    (stage.root / "c.md").unlink()
    code, report = await _custom_run(stage, profile)
    # Its rows stay, and so does the row of the file that is gone: what a.md holds now is not known.
    assert code == 1 and report["write"]["deleted"] == 0
    refused = {item["ref"]: item["why"] for item in report["write"]["refused"]}
    assert sorted(refused) == ["a.md#one", "a.md#two", "c.md#goes"]
    assert "a.md is in the folder and was not read (not UTF-8 text)" in refused["c.md#goes"]
    assert await stage.rows() == first and stage.noted() == {key: row["id"] for key, row in first.items()}
    # Read again, the run finishes: the section and the file that are gone are deleted.
    (stage.root / "a.md").write_text("## One\nThe first, caf\u00e9.\n", encoding="utf-8")
    code, report = await _custom_run(stage, profile)
    assert (code, report["write"]["deleted"]) == (0, 2)
    assert sorted(await stage.rows()) == ["notes:a.md#one", "notes:b.md#other"]


def test_the_file_a_record_was_cut_from_is_found_by_its_last_mark():
    unread = {"a#b.md": "not UTF-8 text", "c.md": "empty"}
    assert write._unread_file("a#b.md", unread) == "a#b.md"
    assert write._unread_file("a#b.md#one", unread) == "a#b.md"
    assert write._unread_file("c.md#two", unread) == "c.md"
    assert write._unread_file("d.md", unread) is None and write._unread_file("d.md#c.md", unread) is None


@pytest.mark.asyncio
async def test_a_records_file_named_through_a_link_is_written_where_the_link_points(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    link = stage.tmp / "latest.jsonl"
    os.symlink(stage.out, link)
    stage.files(b=None, c=_note("C."))
    code, report = await stage.command(
        stage.root, "--profile", PROFILE, "--json", "--write", "--agent", AGENT, "--out", link, "--previous", link
    )
    assert (code, report["write"]["added"], report["write"]["deleted"]) == (0, 1, 1)
    assert link.is_symlink() and sorted(stage.noted()) == ["memory-index:a", "memory-index:c"]
    # So the file itself goes on being the one to give the next run.
    stage.files(c=None)
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["deleted"]) == (0, 1)
    assert sorted(await stage.rows()) == ["memory-index:a"]


@pytest.mark.skipif(os.name == "nt", reason="mode bits are not kept on this file system")
@pytest.mark.asyncio
async def test_a_records_file_that_was_there_keeps_the_mode_its_owner_gave_it(stage):
    stage.files(a=_note("A."))
    await stage.run()
    assert stage.out.stat().st_mode & 0o777 == 0o600
    os.chmod(stage.out, 0o640)
    stage.files(b=_note("B."))
    await stage.run(previous=True)
    assert stage.out.stat().st_mode & 0o777 == 0o640


@pytest.mark.asyncio
async def test_the_folders_mark_is_made_from_the_spelling_its_parents_hold(stage, monkeypatch):
    stage.files(a=_note("A."))
    monkeypatch.setattr(cli, "_as_its_parents_spell_it", lambda path: "/the/spelling/kept")
    await stage.run()
    assert stage.header()["root"] == root_mark("/the/spelling/kept")


@pytest.mark.asyncio
async def test_a_file_whose_lines_name_no_row_is_written_over(stage):
    stage.files(a=_note("A."))
    await stage.run(write=False)
    assert stage.noted() == {"memory-index:a": None}
    code, report = await stage.run()
    assert (code, report["write"]["added"]) == (0, 1)
    assert stage.noted()["memory-index:a"] is not None


# ---- What a consultation and a third review found: stops, moves that cannot be finished, texts held twice


@pytest.mark.asyncio
async def test_a_run_that_stops_while_looking_for_rows_leaves_the_file_naming_them(stage):
    stage.files(a=_note("A."), b=_note("B."), c=_note("C."))
    await stage.run()
    first = await stage.rows()
    # The store was brought back from a backup: every number in the file is off.
    head, *lines = stage.out.read_text(encoding="utf-8").splitlines()
    lines = [{**json.loads(line), "row_id": json.loads(line)["row_id"] + 1000} for line in lines]
    stage.out.write_text("\n".join([head, *(json.dumps(line) for line in lines)]) + "\n", encoding="utf-8")
    stale = stage.noted()
    stage.store.fail_after = len(stage.store.sent)
    code, report = await stage.run(previous=True)
    assert code == 1 and report["write"]["stopped"]
    stage.store.fail_after = None
    # Nothing was answered, so nothing is forgotten: the file names what it named.
    assert stage.noted() == stale
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"], said["refused"]) == (0, 3, [])
    assert await stage.rows() == {} and len(first) == 3


def test_the_writes_before_a_pause_are_noted():
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07", root="sha256:folder")
    records = [Record(id=name, ref=f"{name}.md", text=name, content_hash=content_hash(name)) for name in "abc"]
    answers = {
        "a": {"ok": True, "result": "stored", "id": 11},
        "b": {"ok": True, "result": "stored", "id": "no-persist", "persisted": False},
        "c": {"ok": True, "result": "stored", "id": 13},
    }
    outcome, lines = write.write(run, records, _Scripted(lambda op, dry: answers[op["id"]]))
    assert "persistence is paused" in outcome.stopped and outcome.added == 1
    # The paused operation is why the run stopped, not something the store refused.
    assert outcome.refused == []
    assert [line["row_id"] for line in lines] == [11, None, None]
    # The answer after the paused one was not read, and a pause can end between two operations:
    # that record may have a row, and its line says so. The paused one has none.
    assert [line.get("unanswered", False) for line in lines] == [False, False, True]


@pytest.mark.asyncio
async def test_a_file_moved_to_a_name_the_store_will_not_take_keeps_its_old_row(stage):
    long_name = "n" * 250
    stage.files(a=_note("Kept by hand elsewhere."), b=_note("Too long a name next."), other=_note("Other."))
    await stage.run()
    first = await stage.rows()
    await server.registry._handlers["store"]({"agent_id": AGENT, "id": "memory-index:taken", "content": "by hand"})
    # One file moves to a name an agent's own memory holds, the other to a name the route refuses.
    stage.files(a=None, taken=_note("Kept by hand elsewhere."), b=None, **{long_name: _note("Too long a name next.")})
    code, report = await stage.run(previous=True)
    assert code == 1 and (report["write"]["added"], report["write"]["deleted"]) == (0, 0)
    refused = {(item["ref"], item["op"]): item["why"] for item in report["write"]["refused"]}
    assert sorted(refused) == [
        ("a.md", "delete"), ("b.md", "delete"), (f"{long_name}.md", "add"), ("taken.md", "add"),
    ]
    assert "its text is also that of taken.md, which could not be written" in refused[("a.md", "delete")]
    assert f"its text is also that of {long_name}.md" in refused[("b.md", "delete")]
    rows = await stage.rows()
    assert {key: rows[key] for key in first} == first and rows["memory-index:taken"]["content"] == "by hand"
    assert {key: value for key, value in stage.noted().items() if value} == {key: row["id"] for key, row in first.items()}
    # A record that is simply gone is deleted in the same run.
    stage.files(other=None)
    code, report = await stage.run(previous=True)
    assert code == 1 and report["write"]["deleted"] == 1
    assert "memory-index:other" not in await stage.rows()


@pytest.mark.asyncio
async def test_nothing_is_deleted_while_a_file_that_may_be_the_record_cannot_be_read(stage):
    stage.files(a=_note("Moves and changes encoding."), gone=_note("Goes."), other=_note("Other."))
    await stage.run()
    first = await stage.rows()
    stage.files(a=None, gone=None)
    (stage.root / "b.md").write_bytes(_note("Moves and changes encoding, caf\u00e9.").encode("latin-1"))
    code, report = await stage.run(previous=True)
    assert code == 1 and report["write"]["deleted"] == 0
    refused = {(item["ref"], item["op"]): item["why"] for item in report["write"]["refused"]}
    assert sorted(refused) == [("a.md", "delete"), ("b.md", "add"), ("gone.md", "delete")]
    # The file that was not read is listed for itself, and as the reason nothing is deleted.
    assert "the file was not read (not UTF-8 text); nothing is written for it" in refused[("b.md", "add")]
    for name in ("a.md", "gone.md"):
        assert "b.md is in the folder and was not read (not UTF-8 text)" in refused[(name, "delete")]
    assert await stage.rows() == first and stage.noted() == {key: row["id"] for key, row in first.items()}
    # An empty file and a link out of the folder hold no record, and hold nothing up.
    (stage.root / "b.md").write_text("", encoding="utf-8")
    outside = stage.tmp / "outside.md"
    outside.write_text(_note("Elsewhere."), encoding="utf-8")
    os.symlink(outside, stage.root / "c.md")
    code, report = await stage.run("--dry-run", previous=True)
    assert (code, report["write"]["deleted"], report["write"]["refused"]) == (0, 2, [])
    (stage.root / "c.md").unlink()
    # Once it can be read, the run finishes: the file is added and what is gone is deleted.
    stage.files(b=_note("Moves and changes encoding."))
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["deleted"]) == (0, 1, 2)
    assert sorted(await stage.rows()) == ["memory-index:b", "memory-index:other"]


@pytest.mark.asyncio
async def test_an_unread_file_that_has_a_row_of_its_own_does_not_hold_up_deletions(stage):
    stage.files(a=_note("A."), gone=_note("Goes."), other=_note("Other."))
    await stage.run()
    stage.files(gone=None)
    (stage.root / "a.md").write_text("", encoding="utf-8")
    code, report = await stage.run(previous=True)
    assert code == 1 and report["write"]["deleted"] == 1
    assert [(item["ref"], item["op"]) for item in report["write"]["refused"]] == [("a.md", "delete")]
    assert sorted(await stage.rows()) == ["memory-index:a", "memory-index:other"]


@pytest.mark.asyncio
async def test_two_files_with_one_text_are_one_memory_to_an_import(stage):
    stage.files(a=_note("The same text."), b=_note("The same text."), c=_note("Another."))
    for previous in (False, True):
        code, report = await stage.run(mode="import", previous=previous)
        counted = (report["write"]["added"], report["write"]["already_there"])
        assert (code, counted) == (0, (0, 3) if previous else (2, 1))
        assert sorted(await stage.rows()) == ["memory-index:a", "memory-index:c"]


@pytest.mark.asyncio
async def test_a_line_catches_up_with_a_place_written_by_a_run_whose_file_was_not_kept(stage):
    profile = _custom_profile(stage, id_fields=["id"])
    (stage.root / "p.md").write_text("---\nid: note-x\nname: P\n---\nThe memory.\n", encoding="utf-8")
    code, report = await _custom_run(stage, profile)
    assert (code, report["write"]["added"]) == (0, 1)
    # The file is renamed and keeps the id it gives itself: the same record at another place.
    (stage.root / "p.md").rename(stage.root / "q.md")
    args = [stage.root, "--profile", profile, "--date", "2026-12-08", "--json", "--write", "--agent", AGENT]
    code, report = await stage.command(*args, "--previous", stage.out)
    assert (code, report["write"]["rewritten"], report["write"]["added"], report["write"]["deleted"]) == (0, 1, 0, 0)
    assert stage.lines()["note-x"]["ref"] == "p.md"
    code, report = await stage.command(*args, "--previous", stage.out, "--out", stage.out)
    assert (code, report["write"]["rewritten"], report["write"]["already_there"]) == (0, 0, 1)
    assert stage.lines()["note-x"]["ref"] == "q.md"


@pytest.mark.asyncio
async def test_the_report_says_what_a_move_does_to_the_row(stage):
    stage.files(a=_note("Text."))
    await stage.run()
    stage.files(a=None, b=_note("Text."))
    code, said = await stage.command(stage.root, "--profile", PROFILE, "--previous", stage.out)
    assert "1 moved" in said and "A row belongs to a name" in said
    stage.files(b=None, a=_note("Text."))
    code, said = await stage.command(stage.root, "--profile", PROFILE, "--previous", stage.out)
    assert "0 moved" in said and "A row belongs to a name" not in said


@pytest.mark.asyncio
async def test_a_file_moved_onto_a_name_whose_row_is_locked_keeps_its_old_row(stage):
    stage.files(a=_note("Memory one."), b=_note("Memory two."))
    await stage.run()
    first = await stage.rows()
    await server.registry._handlers["lock_memory"]({"agent_id": AGENT, "memory_id": first["memory-index:b"]["id"]})
    # a.md is moved over b.md: its text is now b.md's, and b.md's row cannot be written.
    stage.files(a=None, b=_note("Memory one."))
    code, report = await stage.run(previous=True)
    assert code == 1 and (report["write"]["rewritten"], report["write"]["deleted"]) == (0, 0)
    refused = {(item["ref"], item["op"]): item["why"] for item in report["write"]["refused"]}
    assert sorted(refused) == [("a.md", "delete"), ("b.md", "update")]
    assert "its text is also that of b.md, which could not be written" in refused[("a.md", "delete")]
    assert await stage.rows() == first and stage.noted() == {key: row["id"] for key, row in first.items()}
    # Unlocked, the next run finishes the move.
    await server.registry._handlers["unlock_memory"]({"agent_id": AGENT, "memory_id": first["memory-index:b"]["id"]})
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["rewritten"], report["write"]["deleted"]) == (0, 1, 1)
    rows = await stage.rows()
    assert sorted(rows) == ["memory-index:b"] and rows["memory-index:b"]["content"].endswith("Memory one.")


@pytest.mark.asyncio
async def test_a_file_moved_to_an_id_two_files_give_keeps_its_old_row(stage):
    (stage.root / "two").mkdir()
    (stage.root / "two" / "x.md").write_text(_note("Another."), encoding="utf-8")
    stage.files(old=_note("The memory."))
    profile = _custom_profile(stage, include=["**/*.md"])
    code, report = await _custom_run(stage, profile)
    assert (code, report["write"]["added"]) == (0, 2)
    first = await stage.rows()
    assert sorted(first) == ["memory-index:old", "memory-index:x"]
    # The file moves to a folder where its name gives the id another file has.
    (stage.root / "one").mkdir()
    (stage.root / "old.md").rename(stage.root / "one" / "x.md")
    code, report = await _custom_run(stage, profile)
    assert code == 1 and (report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (0, 0, 0)
    refused = {(item["ref"], item["op"]): item["why"] for item in report["write"]["refused"]}
    assert sorted(refused) == [("old.md", "delete"), ("one/x.md", "update"), ("two/x.md", "add")]
    # The file that was passed over is why nothing is deleted, and the report says which it is.
    assert "two/x.md is in the folder and was not read (same id as an earlier record" in refused[("old.md", "delete")]
    assert await stage.rows() == first


# ---- What a fourth review found: texts two files share, files that cannot be read, answers that were lost


@pytest.mark.parametrize("why", ["an id an agent holds", "a name the route refuses"])
@pytest.mark.asyncio
async def test_a_text_two_files_share_is_imported_from_the_second_when_the_first_is_not_taken(stage, why):
    first = "a" * 250 if why == "a name the route refuses" else "a"
    if why == "an id an agent holds":
        await server.registry._handlers["store"]({"agent_id": AGENT, "id": "memory-index:a", "content": "by hand"})
    stage.files(**{first: _note("The shared text."), "b": _note("The shared text."), "c": _note("The shared text.")})
    code, dry = await stage.run("--dry-run", mode="import")
    code, report = await stage.run(mode="import")
    # The first is refused, the second is imported, and the third is the memory the second already is.
    assert code == 1 and (report["write"]["added"], report["write"]["already_there"]) == (1, 1)
    assert [(item["ref"], item["op"]) for item in report["write"]["refused"]] == [(f"{first}.md", "add")]
    assert {key: dry["write"][key] for key in ("added", "already_there")} == {"added": 1, "already_there": 1}
    rows = await stage.rows()
    assert rows["memory-index:b"]["content"].endswith("The shared text.") and "memory-index:c" not in rows
    assert stage.noted()["memory-index:b"] == rows["memory-index:b"]["id"] and stage.noted()["memory-index:c"] is None


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_read_and_has_no_row_is_listed_and_ends_the_run_with_1(stage):
    stage.files(a=_note("The first memory."))
    await stage.run()
    # The file moves to a name under which it cannot be read, and its old name is used again.
    (stage.root / "b.md").write_bytes(_note("The first memory, café.").encode("latin-1"))
    stage.files(a=_note("Another memory."))
    for mode_args in (["--dry-run"], []):
        code, report = await stage.run(*mode_args, previous=True)
        # The name's row holds what the name's file says now, and the report says which file is not in the store.
        assert code == 1 and report["write"]["rewritten"] == 1
        (refused,) = report["write"]["refused"]
        assert (refused["ref"], refused["op"]) == ("b.md", "add")
        assert refused["why"] == "the file was not read (not UTF-8 text); nothing is written for it"
    # After an import too, a file that could not be brought in is not passed over in silence.
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert code == 0
    stage.out.unlink()
    code, report = await stage.run(mode="import")
    assert code == 1 and report["write"]["added"] == 1
    assert [(item["ref"], item["op"]) for item in report["write"]["refused"]] == [("b.md", "add")]


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_read_holds_deletions_up_whatever_the_earlier_file_says_of_it(stage):
    # One file was held back in the earlier run (a line without a row), one has a row.
    stage.files(a=_note("Goes."), h=_note("Held back.\n</assistant>"), r=_note("Has a row."), other=_note("Other."))
    code, report = await stage.run()
    first = await stage.rows()
    assert stage.noted()["memory-index:h"] is None and stage.noted()["memory-index:r"] is not None
    for name in ("h", "r"):
        saved = (stage.root / f"{name}.md").read_bytes()
        stage.files(a=None)
        (stage.root / f"{name}.md").write_bytes(_note("Goes, café.").encode("latin-1"))
        code, report = await stage.run(previous=True)
        assert code == 1 and report["write"]["deleted"] == 0
        refused = {(item["ref"], item["op"]): item["why"] for item in report["write"]["refused"]}
        assert f"{name}.md is in the folder and was not read (not UTF-8 text)" in refused[("a.md", "delete")]
        assert await stage.rows() == first
        (stage.root / f"{name}.md").write_bytes(saved)
        stage.files(a=_note("Goes."))
        await stage.run(previous=True)
        assert await stage.rows() == first


@pytest.mark.asyncio
async def test_an_emptied_file_that_has_a_row_is_left_changed_after_an_import_and_nothing_is_refused(stage):
    stage.files(a=_note("A."), b=_note("B."), c=_note("C."))
    await stage.run(mode="import")
    first = await stage.rows()
    (stage.root / "a.md").write_text("", encoding="utf-8")
    (stage.root / "b.md").write_bytes(_note("B, café.").encode("latin-1"))
    code, report = await stage.run(mode="import", previous=True)
    # The store's copy is the original: nothing is done to it, so nothing is refused.
    assert (code, report["write"]["refused"]) == (0, [])
    assert (report["write"]["left_changed"], report["write"]["left_gone"], report["write"]["already_there"]) == (2, 0, 1)
    assert await stage.rows() == first and stage.noted() == {key: row["id"] for key, row in first.items()}


async def _a_run_whose_answer_is_lost(stage, monkeypatch):
    """A write run whose first request the service carried out, and whose answer never came."""
    real = stage.store._ask
    lost = []

    def ask(method, route, **request):
        answer = real(method, route, **request)
        if route == "batch" and not request["json"]["dry_run"] and not lost:
            lost.append(route)
            raise write.WriteError("the CPersona service did not answer: ReadTimeout")
        return answer

    monkeypatch.setattr(stage.store, "_ask", ask)
    code, report = await stage.run()
    monkeypatch.setattr(stage.store, "_ask", real)
    assert code == 1 and report["write"]["stopped"] and lost
    return report


@pytest.mark.asyncio
async def test_remove_finds_the_rows_of_a_run_whose_answer_was_lost(stage, monkeypatch):
    stage.files(a=_note("A."), b=_note("B."), h=_note("Held back.\n</assistant>"))
    await _a_run_whose_answer_is_lost(stage, monkeypatch)
    assert sorted(await stage.rows()) == ["memory-index:a", "memory-index:b"]
    assert stage.noted() == {"memory-index:a": None, "memory-index:b": None, "memory-index:h": None}
    # The file says for which records the answer is missing.
    assert {key: line.get("unanswered", False) for key, line in stage.lines().items()} == {
        "memory-index:a": True, "memory-index:b": True, "memory-index:h": False,
    }
    sent = len(stage.store.sent)
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--dry-run", "--json")
    assert (code, said["deleted"], said["rows_named"]) == (0, 2, 2) and len(await stage.rows()) == 2
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"], said["refused"]) == (0, 2, [])
    assert await stage.rows() == {} and stage.noted() == {}
    # The record that was held back was never sent, and is not asked for.
    asked = [op["id"] for ops, _dry in stage.store.sent[sent:] for op in ops if op["op"] == "add"]
    assert sorted(set(asked)) == ["memory-index:a", "memory-index:b"]


@pytest.mark.asyncio
async def test_the_row_of_a_lost_answer_is_deleted_when_its_file_is_gone_before_the_next_run(stage, monkeypatch):
    stage.files(a=_note("A."), b=_note("B."))
    await _a_run_whose_answer_is_lost(stage, monkeypatch)
    stage.files(a=None)
    code, report = await stage.run(previous=True)
    # The row the lost answer left is found and deleted; nothing is refused for a line that named no row.
    assert (code, report["write"]["deleted"], report["write"]["already_there"]) == (0, 1, 1)
    assert sorted(await stage.rows()) == ["memory-index:b"] and sorted(stage.noted()) == ["memory-index:b"]
    # A line without a row is asked for only when its answer is missing: one that a run
    # which only read wrote, or one of a record that was held back, is dropped unasked.
    stage.files(c=_note("C."), h=_note("Held back.\n</assistant>"))
    await stage.run(write=False, previous=True)
    stage.files(c=None, h=None)
    sent = len(stage.store.sent)
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["deleted"], report["write"]["refused"]) == (0, 0, [])
    assert sorted(stage.noted()) == ["memory-index:b"]
    assert [op for ops, _dry in stage.store.sent[sent:] for op in ops if op["op"] == "add"] == []


@pytest.mark.parametrize("where", ["a folder", "under a folder that is not there", "a link into a folder that is not there"])
@pytest.mark.asyncio
async def test_a_records_file_that_cannot_be_written_ends_the_command_before_anything_is_sent(stage, where):
    stage.files(a=_note("A."))
    out = stage.tmp / "out-here"
    if where == "a folder":
        out.mkdir()
    elif where == "under a folder that is not there":
        out = stage.tmp / "missing" / "run.jsonl"
    else:
        os.symlink(stage.tmp / "missing" / "run.jsonl", out)
    code, said = await stage.command(
        stage.root, "--profile", PROFILE, "--write", "--agent", AGENT, "--out", out
    )
    assert code == 2 and "--out" in said and stage.store.sent == [] and await stage.rows() == {}


@pytest.mark.asyncio
async def test_a_run_whose_records_are_all_held_back_still_deletes_what_is_gone(stage):
    stage.files(a=_note("A."), gone=_note("Goes."))
    await stage.run()
    stage.files(a=_note("A.\n</assistant>"), gone=None)
    code, report = await stage.run(previous=True)
    # The folder was read: that is the evidence a deletion needs.
    assert (code, report["write"]["deleted"]) == (0, 1)
    assert sorted(await stage.rows()) == ["memory-index:a"]


@pytest.mark.asyncio
async def test_the_companion_files_a_mac_writes_on_other_volumes_are_not_read(stage):
    stage.files(a=_note("A."), gone=_note("Goes."))
    await stage.run()
    # An AppleDouble file: binary, and named after the file it goes with.
    (stage.root / "._a.md").write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        " + b"\xb0\xff" * 32)
    stage.files(gone=None)
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["deleted"], report["write"]["refused"]) == (0, 0, 1, [])
    assert report["skipped"] == []


@pytest.mark.asyncio
async def test_the_row_of_a_lost_answer_stays_while_its_file_is_there_and_cannot_be_read(stage, monkeypatch):
    stage.files(a=_note("A."), b=_note("B."))
    await _a_run_whose_answer_is_lost(stage, monkeypatch)
    rows = await stage.rows()
    assert sorted(rows) == ["memory-index:a", "memory-index:b"]
    # Emptied, the file is there: its line stays, and the row it may stand for is not looked for and deleted.
    (stage.root / "a.md").write_text("", encoding="utf-8")
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["deleted"], report["write"]["refused"]) == (0, 0, [])
    assert await stage.rows() == rows and stage.noted() == {"memory-index:a": None, "memory-index:b": rows["memory-index:b"]["id"]}
    # Written again, it finds its row.
    stage.files(a=_note("A."))
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["added"], report["write"]["already_there"]) == (0, 0, 2)
    assert stage.noted() == {key: row["id"] for key, row in rows.items()}


@pytest.mark.asyncio
async def test_a_text_two_files_share_is_imported_when_the_firsts_row_holds_another_text(stage):
    stage.files(a=_note("As it was."))
    await stage.run(mode="import")
    stage.out.unlink()
    # Without the earlier file the first is found in the store, holding what it said then.
    stage.files(a=_note("As it is now."), b=_note("As it is now."))
    code, report = await stage.run(mode="import")
    assert (code, report["write"]["added"], report["write"]["left_changed"], report["write"]["already_there"]) == (0, 1, 1, 0)
    rows = await stage.rows()
    assert rows["memory-index:a"]["content"].endswith("As it was.") and rows["memory-index:b"]["content"].endswith("As it is now.")


# ---- What a fifth review found: a missing answer is noted, not guessed


@pytest.mark.parametrize("then", ["no records are read", "a file cannot be read", "after an import", "a run only reads"])
@pytest.mark.asyncio
async def test_a_line_whose_answer_is_missing_stays_until_the_store_has_been_asked(stage, monkeypatch, then):
    mode = "import" if then == "after an import" else "index"
    stage.files(a=_note("A."), b=_note("B."))
    real = stage.store._ask
    lost = []

    def ask(method, route, **request):
        answer = real(method, route, **request)
        if route == "batch" and not request["json"]["dry_run"] and not lost:
            lost.append(route)
            raise write.WriteError("the CPersona service did not answer: ReadTimeout")
        return answer

    monkeypatch.setattr(stage.store, "_ask", ask)
    code, report = await stage.run(mode=mode)
    monkeypatch.setattr(stage.store, "_ask", real)
    assert code == 1 and len(await stage.rows()) == 2
    # The files go before the store was asked again, in a run that deletes nothing.
    stage.files(a=None, b=None)
    if then == "a file cannot be read":
        stage.files(keep=_note("Keep."))
        (stage.root / "c.md").write_bytes(_note("C, café.").encode("latin-1"))
    elif then == "after an import":
        stage.files(keep=_note("Keep."))
    await stage.run(mode=mode, previous=True, write=then != "a run only reads")
    lines = stage.lines()
    assert lines["memory-index:a"]["unanswered"] is True and lines["memory-index:b"]["unanswered"] is True
    # So the undo still finds the rows.
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert said["deleted"] >= 2 and not {"memory-index:a", "memory-index:b"} & set(await stage.rows())


@pytest.mark.asyncio
async def test_a_missing_answer_is_remembered_when_the_record_is_held_back_since(stage, monkeypatch):
    stage.files(a=_note("A."), b=_note("B."))
    await _a_run_whose_answer_is_lost(stage, monkeypatch)
    stage.files(b=_note("B.\n</assistant>"))
    code, report = await stage.run(previous=True)
    assert code == 0 and stage.noted()["memory-index:b"] is None
    assert stage.lines()["memory-index:b"]["unanswered"] is True and "unanswered" not in stage.lines()["memory-index:a"]
    sent = len(stage.store.sent)
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"]) == (0, 2) and await stage.rows() == {}
    # The store is asked by the record's id; the text, which is held back now, is not sent.
    asked = [op for ops, _dry in stage.store.sent[sent:] for op in ops if op["op"] == "add"]
    assert [op["id"] for op in asked] == ["memory-index:b"] and "</assistant>" not in json.dumps(asked)


@pytest.mark.asyncio
async def test_the_file_of_a_run_that_only_read_removes_nothing(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run(mode="import")
    first = await stage.rows()
    plan_only = stage.tmp / "plan.jsonl"
    code, said = await stage.command(stage.root, "--profile", PROFILE, "--mode", "import", "--out", plan_only)
    assert code == 0
    sent = len(stage.store.sent)
    for more in (["--dry-run"], []):
        code, said = await stage.command("--remove", plan_only, "--agent", AGENT, "--json", *more)
        assert (code, said["deleted"], said["rows_named"]) == (0, 0, 0)
    assert await stage.rows() == first and stage.store.sent[sent:] == []


def test_a_line_whose_answer_is_missing_stays_when_the_store_does_not_say():
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07", root="sha256:folder")
    kept = Record(id="kept", ref="kept.md", text="kept", content_hash=content_hash("kept"))
    gone = {**Record(id="gone", ref="gone.md", text="gone", content_hash=content_hash("gone")).to_json(run), "unanswered": True}

    def answer(op, dry):
        if op["id"] == "gone":
            return {"ok": False, "error": "the store is busy"}
        return {"ok": True, "result": "stored", "id": 7}

    store = _Scripted(answer)
    store.row = lambda row_id: None
    outcome, lines = write.write(run, [kept], store, previous={"gone": gone})
    assert [(item["ref"], item["op"]) for item in outcome.refused] == [("gone.md", "delete")]
    assert [(line["id"], line.get("unanswered", False)) for line in lines] == [("kept", False), ("gone", True)]
    # And when the store says that it holds nothing, the line goes without a word.
    store = _Scripted(lambda op, dry: {"ok": True, "result": "would_store" if dry else "stored", "id": 7})
    store.row = lambda row_id: None
    outcome, lines = write.write(run, [kept], store, previous={"gone": gone})
    assert outcome.refused == [] and [line["id"] for line in lines] == ["kept"]


@pytest.mark.asyncio
async def test_a_record_the_route_never_took_is_forgotten_with_its_file(stage):
    long_name = "n" * 250
    stage.files(a=_note("A."), **{long_name: _note("Never taken.")})
    code, report = await stage.run()
    assert code == 1 and stage.noted()[f"memory-index:{long_name}"] is None
    stage.files(**{long_name: None})
    code, report = await stage.run(previous=True)
    # The store refused it: no answer is missing, so there is nothing to ask and nothing refused.
    assert (code, report["write"]["refused"], report["write"]["deleted"]) == (0, [], 0)
    assert sorted(stage.noted()) == ["memory-index:a"]


@pytest.mark.asyncio
async def test_a_text_two_files_share_is_one_memory_when_the_store_is_found_holding_the_first(stage):
    stage.files(a=_note("The shared text."))
    await stage.run(mode="import")
    stage.out.unlink()
    stage.files(b=_note("The shared text."))
    code, report = await stage.run(mode="import")
    assert (code, report["write"]["added"], report["write"]["already_there"]) == (0, 0, 2)
    assert sorted(await stage.rows()) == ["memory-index:a"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder this user cannot write to")
@pytest.mark.asyncio
async def test_a_records_file_in_a_folder_that_cannot_be_written_to_ends_the_command_first(stage):
    stage.files(a=_note("A."))
    locked = stage.tmp / "read-only"
    locked.mkdir()
    os.chmod(locked, 0o500)
    try:
        code, said = await stage.command(
            stage.root, "--profile", PROFILE, "--write", "--agent", AGENT, "--out", locked / "run.jsonl"
        )
    finally:
        os.chmod(locked, 0o700)
    assert code == 2 and "cannot be written to" in said and stage.store.sent == [] and await stage.rows() == {}


@pytest.mark.asyncio
async def test_a_missing_answer_is_settled_by_whatever_the_store_says_next(stage, monkeypatch):
    # One id is an agent's own memory, so the store skips it; the other is written. Neither answer arrives.
    await server.registry._handlers["store"]({"agent_id": AGENT, "id": "memory-index:a", "content": "by hand"})
    stage.files(a=_note("A."), b=_note("B as it was."))
    real = stage.store._ask
    lost = []

    def ask(method, route, **request):
        answer = real(method, route, **request)
        if route == "batch" and not request["json"]["dry_run"] and not lost:
            lost.append(route)
            raise write.WriteError("the CPersona service did not answer: ReadTimeout")
        return answer

    monkeypatch.setattr(stage.store, "_ask", ask)
    await stage.run(mode="import")
    monkeypatch.setattr(stage.store, "_ask", real)
    assert {key: line.get("unanswered") for key, line in stage.lines().items()} == {
        "memory-index:a": True, "memory-index:b": True,
    }
    # The next run is answered: one row is not the record's, the other holds what the file said then.
    stage.files(b=_note("B as it is now."))
    code, report = await stage.run(mode="import", previous=True)
    assert code == 1 and [(item["ref"], item["op"]) for item in report["write"]["refused"]] == [("a.md", "add")]
    assert report["write"]["left_changed"] == 1
    lines = stage.lines()
    assert "unanswered" not in lines["memory-index:a"] and "unanswered" not in lines["memory-index:b"]
    assert lines["memory-index:a"]["row_id"] is None and lines["memory-index:b"]["row_id"] is not None


# ---- What a sixth review found: answers that arrived and were not read


@pytest.mark.asyncio
async def test_the_answers_after_a_row_that_could_not_be_read_are_noted_as_missing(stage, monkeypatch):
    stage.files(b=_note("B."))
    await stage.run(out=False)  # b's row is there, and no file names it
    stage.files(a=_note("A."), c=_note("C."))
    real = stage.store.row
    reads = []

    def row(row_id):
        reads.append(row_id)
        if len(reads) == 1:
            raise write.WriteError("the CPersona service did not answer: gone")
        return real(row_id)

    # One request adds a and c and finds b; the read of b's row fails, and the run stops there.
    monkeypatch.setattr(stage.store, "row", row)
    code, report = await stage.run()
    monkeypatch.setattr(stage.store, "row", real)
    assert code == 1 and report["write"]["stopped"] and sorted(await stage.rows()) == [
        "memory-index:a", "memory-index:b", "memory-index:c",
    ]
    lines = stage.lines()
    assert lines["memory-index:a"]["row_id"] is not None and "unanswered" not in lines["memory-index:a"]
    # b was not settled and c's answer was not read: neither has a number, and both may have a row.
    for key in ("memory-index:b", "memory-index:c"):
        assert lines[key]["row_id"] is None and lines[key]["unanswered"] is True
    # So the undo of the stopped run finds all three.
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--dry-run", "--json")
    assert (code, said["deleted"]) == (0, 3)
    # And the next run settles them: the rows are found, and no answer is missing any more.
    stage.files(c=None)
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["deleted"], report["write"]["already_there"]) == (0, 1, 2)
    rows = await stage.rows()
    assert stage.noted() == {key: row["id"] for key, row in rows.items()} and sorted(rows) == ["memory-index:a", "memory-index:b"]
    assert all("unanswered" not in line for line in stage.lines().values())


# ---- A run the person at the keyboard stops is a run that stopped


def _stopped(call):
    """What the call returns. An interrupt that leaves it fails the test, and does not end the test run."""
    try:
        return call()
    except KeyboardInterrupt:
        pytest.fail("the interrupt left the writer, which then noted nothing")


def _interrupted_at(request: int, row_reads: int = 0):
    """A store that takes requests of two until the one numbered ``request``, or until a row is read."""
    taken: list[str] = []
    seen = {"requests": 0}

    class Store:
        def send(self, ops, dry_run):
            seen["requests"] += 1
            if seen["requests"] == request:
                raise KeyboardInterrupt
            taken.extend(op.get("id", "") for op in ops)
            return [
                {"ok": True, "result": "skipped", "id": 7} if row_reads and op["id"] == "r1"
                else {"ok": True, "result": "stored", "id": 100 + int(op["id"][1:])}
                for op in ops
            ]

        def row(self, row_id):
            raise KeyboardInterrupt

    return Store(), taken


def test_an_interrupted_run_notes_what_it_did_and_what_it_does_not_know(monkeypatch):
    monkeypatch.setattr(write, "BATCH_SIZE", 2)
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07", root="sha256:folder")
    records = [Record(id=f"r{n}", ref=f"r{n}.md", text=f"t{n}", content_hash=content_hash(f"t{n}")) for n in range(5)]
    # Interrupted while the second request is with the service.
    store, taken = _interrupted_at(2)
    outcome, lines = _stopped(lambda: write.write(run, records, store))
    assert outcome.stopped == "interrupted" and outcome.added == 2 and taken == ["r0", "r1"]
    assert [(line["row_id"], line.get("unanswered", False)) for line in lines] == [
        (100, False), (101, False), (None, True), (None, True), (None, False),
    ]
    # Interrupted while a row is read to settle the second answer of the first request.
    records = [Record(id=f"r{n}", ref=f"r{n}.md", text=f"t{n}", content_hash=content_hash(f"t{n}")) for n in range(5)]
    store, taken = _interrupted_at(0, row_reads=1)
    outcome, lines = _stopped(lambda: write.write(run, records, store))
    assert outcome.stopped == "interrupted" and outcome.added == 1
    assert [(line["row_id"], line.get("unanswered", False)) for line in lines] == [
        (100, False), (None, True), (None, False), (None, False), (None, False),
    ]


def test_an_interrupted_removal_leaves_the_lines_it_did_not_get_to():
    header = {"source": "Notes", "mode": MODE_INDEX, "root": "sha256:folder"}
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07", root="sha256:folder")
    record = Record(id="r0", ref="r0.md", text="t0", content_hash=content_hash("t0"))
    line = {**record.to_json(run), "row_id": 5}
    store, _taken = _interrupted_at(0)
    outcome, left = _stopped(lambda: write.remove(header, [line], store))
    assert outcome.stopped == "interrupted" and outcome.interrupted and outcome.deleted == 0 and left == [line]

    class Unreachable:
        def send(self, ops, dry_run):
            raise write.WriteError("the CPersona service did not answer: gone")

        def row(self, row_id):
            raise write.WriteError("the CPersona service did not answer: gone")

    # A removal the store stops is a stop, and not an interrupt: the command exits with its code.
    outcome, left = write.remove(header, [line], Unreachable())
    assert "did not answer" in outcome.stopped and not outcome.interrupted and left == [line]


@pytest.mark.asyncio
async def test_the_command_keeps_the_records_file_of_a_run_that_was_interrupted(stage, monkeypatch):
    stage.files(a=_note("A."), b=_note("B."))
    real = stage.store._ask

    def ask(method, route, **request):
        answer = real(method, route, **request)
        if route == "batch" and not request["json"]["dry_run"]:
            raise KeyboardInterrupt  # the service ran the request, and the answer was never read
        return answer

    monkeypatch.setattr(stage.store, "_ask", ask)
    code, report = await stage.run()
    monkeypatch.setattr(stage.store, "_ask", real)
    # It says what it did, keeps the file, and then ends as an interrupted command does:
    # a script that runs it for one folder after another stops there too.
    assert code == write.INTERRUPTED and report["write"]["stopped"] == "interrupted"
    assert all(line["unanswered"] is True for line in stage.lines().values()) and len(await stage.rows()) == 2
    # The next run finishes from that file, and the undo finds the rows.
    code, report = await stage.run(previous=True)
    assert (code, report["write"]["already_there"]) == (0, 2)
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"]) == (0, 2) and await stage.rows() == {}


@pytest.mark.asyncio
async def test_the_command_ends_as_interrupted_when_a_removal_is_stopped(stage, monkeypatch):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    noted = stage.noted()
    real = stage.store._ask

    def ask(method, route, **request):
        if route == "batch" and not request["json"]["dry_run"]:
            raise KeyboardInterrupt
        return real(method, route, **request)

    monkeypatch.setattr(stage.store, "_ask", ask)
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    monkeypatch.setattr(stage.store, "_ask", real)
    assert code == write.INTERRUPTED and said["stopped"] == "interrupted" and said["deleted"] == 0
    # Nothing was deleted, and the file still names both rows.
    assert stage.noted() == noted and len(await stage.rows()) == 2

    # Stopped by the store instead, the same removal ends with the exit code of a run that stopped.
    def gone(method, route, **request):
        if route == "batch" and not request["json"]["dry_run"]:
            raise write.WriteError("the CPersona service did not answer: gone")
        return real(method, route, **request)

    monkeypatch.setattr(stage.store, "_ask", gone)
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    monkeypatch.setattr(stage.store, "_ask", real)
    assert code == 1 and "did not answer" in said["stopped"] and stage.noted() == noted


def test_answers_that_arrived_and_could_not_be_read_are_noted_as_missing(monkeypatch):
    monkeypatch.setattr(write, "BATCH_SIZE", 2)
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07", root="sha256:folder")
    records = [Record(id=f"r{n}", ref=f"r{n}.md", text=f"t{n}", content_hash=content_hash(f"t{n}")) for n in range(3)]

    class Unreadable(list):
        def __iter__(self):
            raise KeyboardInterrupt  # stopped between the service's answer and the reading of it

    class Store:
        def send(self, ops, dry_run):
            return Unreadable({"ok": True, "result": "stored", "id": 7} for _op in ops)

        def row(self, row_id):
            return None

    outcome, lines = _stopped(lambda: write.write(run, records, Store()))
    assert outcome.stopped == "interrupted" and outcome.interrupted and outcome.added == 0
    # The first request was run. The second was never sent.
    assert [(line["row_id"], line.get("unanswered", False)) for line in lines] == [
        (None, True), (None, True), (None, False),
    ]
