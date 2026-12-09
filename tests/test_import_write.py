"""``cpersona import --write``: a run's records written to a store through its local service.

The command is run against the local service's app as the server builds it, so a
record here goes the whole way: the command's choice of operations, the write
route, the tools, the rows. What is pinned is which rows a run may touch and
which it must leave, since the command edits and deletes by row.
"""

import asyncio
import contextlib
import json

import httpx
import pytest
import pytest_asyncio

from cpersona import acl, config, database, known_stores, server, service, session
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

    def _ask(self, method, route, **request):
        async def ask():
            headers = {"host": LOCAL_HOST, "Authorization": f"Bearer {TOKEN}"}
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url=f"http://{LOCAL_HOST}") as http:
                response = await http.request(method, f"/api/v1/{route}", headers=headers, **request)
            return response.status_code, response.json()

        if route == "batch":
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
                return cli.main([str(arg) for arg in args])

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
        lines = self.out.read_text(encoding="utf-8").splitlines()[1:]
        return {json.loads(line)["id"]: json.loads(line)["row_id"] for line in lines}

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
    stage.files(edited=_note("After."), renamed=None, dropped=None, fresh=_note("New."))
    stage.files(**{"renamed-to": _note("Moves.")})
    code, report = await stage.run(day="2026-12-08", previous=True)
    assert code == 0
    assert (report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (1, 2, 1)
    assert report["write"]["refused"] == [] and report["write"]["already_there"] == 0
    rows = await stage.rows()
    assert sorted(rows) == [
        "memory-index:edited", "memory-index:fresh", "memory-index:renamed", "memory-index:same",
    ]
    # Rewritten in place: the row is the one the first run wrote.
    assert rows["memory-index:edited"]["id"] == first["memory-index:edited"]["id"]
    assert rows["memory-index:edited"]["content"].endswith("After.")
    assert "2026-12-08" in rows["memory-index:edited"]["content"]
    # Moved: the row is kept under the id it had, and says where the record is now.
    moved = rows["memory-index:renamed"]
    assert moved["id"] == first["memory-index:renamed"]["id"]
    assert moved["content"].startswith(f"[renamed-to] (indexed from {SOURCE}, renamed-to.md, 2026-12-08)")
    # Untouched: no operation named it, in the run or in the check before it.
    assert rows["memory-index:same"] == first["memory-index:same"]
    named = [op.get("id", op.get("memory_id")) for ops, _dry in stage.store.sent for op in ops]
    assert "memory-index:same" not in named and first["memory-index:same"]["id"] not in named, named
    assert stage.noted() == {
        "memory-index:edited": rows["memory-index:edited"]["id"],
        "memory-index:fresh": rows["memory-index:fresh"]["id"],
        "memory-index:renamed-to": moved["id"],
        "memory-index:same": first["memory-index:same"]["id"],
    }


@pytest.mark.asyncio
async def test_a_file_that_names_rows_of_another_store_edits_and_deletes_none_of_them(stage):
    stage.files(edited=_note("Before."), dropped=_note("Goes."))
    await stage.run()
    ours = await stage.rows()
    # The earlier run's file, pointing at rows that are not those records': what a
    # file kept from another store, or from before the rows were replaced, does.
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
    # The edited record found its own row again by asking the store; the dropped
    # one's row could not be confirmed, so it is still there and listed.
    assert rows["memory-index:edited"]["id"] == ours["memory-index:edited"]["id"]
    assert rows["memory-index:edited"]["content"].endswith("After.")
    assert "memory-index:dropped" in rows
    assert report["write"]["deleted"] == 0
    (refused,) = report["write"]["refused"]
    assert (refused["ref"], refused["op"]) == ("dropped.md", "delete") and "not this record's" in refused["why"]


@pytest.mark.asyncio
async def test_a_run_that_read_no_records_deletes_nothing(stage):
    stage.files(a=_note("A."), b=_note("B."))
    await stage.run()
    before = await stage.rows()
    stage.files(a=None, b=None)
    stage.store.sent.clear()
    code, report = await stage.run(previous=True, out=False)
    assert code == 0
    assert await stage.rows() == before
    assert stage.store.ops("delete") == []
    assert report["write"]["deleted"] == 0
    assert [item["op"] for item in report["write"]["refused"]] == ["delete", "delete"]
    assert all("read no records" in item["why"] for item in report["write"]["refused"])


@pytest.mark.asyncio
async def test_a_locked_row_is_left_and_listed_and_stays_to_be_written(stage):
    stage.files(edited=_note("Before."), other=_note("Other."))
    await stage.run()
    row = (await stage.rows())["memory-index:edited"]
    await server.registry._handlers["lock_memory"]({"agent_id": AGENT, "memory_id": row["id"]})
    stage.files(edited=_note("After."))
    code, report = await stage.run(previous=True)
    assert code == 0
    assert (await stage.rows())["memory-index:edited"]["content"] == row["content"]
    (refused,) = report["write"]["refused"]
    assert (refused["ref"], refused["op"]) == ("edited.md", "update")
    # Not noted as written, so the next run does not take the record for done.
    assert stage.noted()["memory-index:edited"] is None
    await server.registry._handlers["unlock_memory"]({"agent_id": AGENT, "memory_id": row["id"]})
    code, report = await stage.run(previous=True)
    assert report["write"]["rewritten"] == 1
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
    first_file = stage.out.read_text(encoding="utf-8")
    code, report = await stage.run(previous=True, out=False)
    assert code == 0
    # The store confirmed the row and then refused to delete it: not counted as deleted.
    assert report["write"]["deleted"] == 0
    (refused,) = report["write"]["refused"]
    assert (refused["ref"], refused["op"]) == ("dropped.md", "delete") and "locked" in refused["why"]
    assert (await stage.rows())["memory-index:dropped"] == row
    stage.out.write_text(first_file, encoding="utf-8")
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"]) == (0, 1)
    assert [(item["ref"], item["op"]) for item in said["refused"]] == [("dropped.md", "delete")]
    assert list(await stage.rows()) == ["memory-index:dropped"]


# ---- Rows the store held before the run


@pytest.mark.asyncio
async def test_a_row_stored_by_hand_under_the_same_id_is_never_taken_over(stage):
    by_hand = await stage.by_hand("memory-index:kept", "[kept] the full memory, as the agent wrote it")
    stage.files(kept=_note("A shorter note in the file."), new=_note("New."))
    for previous in (False, True):
        code, report = await stage.run(previous=previous)
        assert code == 0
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
        # As an agent following the onboarding skill writes it: no folder named.
        "no-folder": {"imported_from": {"source": SOURCE, "mode": "index"}},
        "no-origin": {"imported_from": "index"},
        "ours": {"imported_from": origin},
    }
    ids = {}
    for name, metadata in cases.items():
        ids[name] = await stage.by_hand(f"memory-index:{name}", f"what the store holds for {name}", metadata)
        stage.files(**{name: _note(f"What the file says for {name}.")})
    code, report = await stage.run()
    assert code == 0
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
        assert code == 0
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
    # The rows stay the records': the file goes on naming them.
    assert stage.noted() == {
        "memory-index:edited": first["memory-index:edited"]["id"],
        "memory-index:fresh": rows["memory-index:fresh"]["id"],
        "memory-index:same": first["memory-index:same"]["id"],
    }
    # And without the file, a run finds the rows and leaves their text.
    stage.out.unlink()
    code, report = await stage.run(mode="import", day="2026-12-09")
    assert (report["write"]["added"], report["write"]["already_there"]) == (0, 3)
    assert {key: (await stage.rows())[key] for key in first if key != "memory-index:dropped"} == {
        key: first[key] for key in first if key != "memory-index:dropped"
    }


# ---- A dry run, a paused store, a service that goes away


@pytest.mark.asyncio
async def test_a_dry_run_changes_nothing_and_says_what_a_write_would_do(stage):
    stage.files(edited=_note("Before."), dropped=_note("Goes."))
    await stage.run()
    before = await stage.rows()
    noted = stage.noted()
    stage.files(edited=_note("After."), dropped=None, fresh=_note("New."))
    code, report = await stage.run("--dry-run", previous=True)
    assert code == 0
    assert report["write"]["dry_run"] is True
    assert (report["write"]["added"], report["write"]["rewritten"], report["write"]["deleted"]) == (1, 1, 1)
    assert report["written"] == 0
    assert await stage.rows() == before
    assert all(dry for _ops, dry in stage.store.sent[1:])
    # The file it leaves names no row for what was not written.
    assert stage.noted() == {"memory-index:edited": None, "memory-index:fresh": None}
    assert noted["memory-index:edited"] is not None
    code, said = await stage.command(
        stage.root, "--profile", PROFILE, "--write", "--agent", AGENT, "--dry-run", "--previous", stage.out
    )
    assert "would be written to" in said and "1 added" in said
    assert said.rstrip().endswith("Nothing was written to CPersona: --dry-run asks the store what a write would do.")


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
    code, would = await stage.command("--remove", stage.out, "--agent", AGENT, "--dry-run", "--json")
    assert (code, would["dry_run"], would["deleted"], would["rows_named"]) == (0, True, 2, 4)
    assert len(await stage.rows()) == 3
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT)
    assert code == 0 and f"deleted from {database.DB_PATH}: 2" in said
    rows = await stage.rows()
    assert list(rows) == ["memory-index:kept"] and rows["memory-index:kept"]["id"] == by_hand
    # A second time there is nothing of the run's left, and nothing else is touched.
    code, again = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, again["deleted"]) == (0, 0)
    assert len(again["refused"]) == 4
    assert list(await stage.rows()) == ["memory-index:kept"]


@pytest.mark.asyncio
async def test_remove_does_not_delete_a_row_that_is_no_longer_the_records(stage):
    stage.files(a=_note("A."))
    await stage.run()
    other = await stage.by_hand("hand:1", "kept by hand")
    header, line = stage.out.read_text(encoding="utf-8").splitlines()
    stage.out.write_text(header + "\n" + json.dumps({**json.loads(line), "row_id": other}) + "\n", encoding="utf-8")
    code, said = await stage.command("--remove", stage.out, "--agent", AGENT, "--json")
    assert (code, said["deleted"]) == (0, 0)
    assert sorted(await stage.rows()) == ["hand:1", "memory-index:a"]


# ---- Without --write


@pytest.mark.asyncio
async def test_a_run_that_only_reads_keeps_the_rows_of_records_that_did_not_change(stage):
    stage.files(same=_note("Stays."), edited=_note("Before."))
    await stage.run()
    noted = stage.noted()
    stage.store.sent.clear()
    stage.files(edited=_note("After."))
    code, report = await stage.run(write=False, previous=True)
    assert code == 0 and report["write"] is None and report["written"] == 0
    assert stage.store.sent == [] and stage.store.rows_read == []
    # Written over the earlier file: the unchanged record still names its row,
    # and the changed one names none, since its row holds the old text.
    assert stage.noted() == {"memory-index:edited": None, "memory-index:same": noted["memory-index:same"]}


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
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    first.write_bytes(b"")
    second.write_bytes(b"")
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

    def request(method, url, **kwargs):
        seen.append((method, url, kwargs))
        return httpx.Response(200, json={"ok": True, "dry_run": True, "results": [{"ok": True}]})

    monkeypatch.setattr(httpx, "request", request)
    assert store.send([{"op": "delete", "memory_id": 1}], True) == [{"ok": True}]
    ((method, url, kwargs),) = seen
    assert (method, url) == ("POST", "http://127.0.0.1:5/api/v1/batch")
    assert kwargs["json"] == {"agent_id": AGENT, "dry_run": True, "ops": [{"op": "delete", "memory_id": 1}]}
    assert kwargs["headers"] == {"Authorization": "Bearer service-token"}
    assert kwargs["trust_env"] is False
    assert store.send([], False) == [] and len(seen) == 1


@pytest.mark.parametrize("first", [httpx.ConnectError("refused"), httpx.Response(503, json={"stopping": True})])
def test_a_request_none_of_which_was_run_is_sent_once_more(monkeypatch, first):
    reader = _Reader()
    store = _service_store(monkeypatch, reader)
    answers = [first, httpx.Response(200, json={"results": [{"ok": True}]})]

    def request(method, url, **kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(httpx, "request", request)
    assert store.send([{"op": "delete", "memory_id": 1}], False) == [{"ok": True}]
    # The service is found again for the second try: the first one's may be gone.
    assert reader.connects == 2 and answers == []


@pytest.mark.parametrize(
    ("answers", "said"),
    [
        ([httpx.ConnectError("refused"), httpx.ConnectError("refused")], "did not answer"),
        ([httpx.ReadTimeout("slow")], "did not answer"),
        ([httpx.Response(503, json={}), httpx.Response(503, json={"error": "stopping"})], "answered 503: stopping"),
        ([httpx.Response(400, json={"ok": False, "error": "ops must be a list; nothing was run"})], "answered 400: ops must"),
        ([httpx.Response(200, json={"results": []})], "answered 200: not as the write route answers"),
        ([httpx.Response(200, content=b"<html>")], "answered 200: not as the write route answers"),
    ],
)
def test_an_answer_that_is_not_the_routes_stops_the_run(monkeypatch, answers, said):
    store = _service_store(monkeypatch, _Reader())
    left = list(answers)

    def request(method, url, **kwargs):
        answer = left.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(httpx, "request", request)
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

    def request(method, url, **kwargs):
        seen.append((method, url))
        return answers[kwargs["params"]["id"]]

    monkeypatch.setattr(httpx, "request", request)
    assert store.row(7) == {"id": 7, "agent_id": AGENT, "content": "mine"}
    assert store.row(8) is None and store.row(9) is None
    with pytest.raises(write.WriteError, match="answered 403: This client has no grants"):
        store.row(10)
    assert set(seen) == {("GET", "http://127.0.0.1:5/api/v1/memory")}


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
    outcome = write.write(run, records, _Scripted(lambda op, dry: answers[op["id"]]))
    assert outcome.added == 0 and outcome.already_there == 0
    assert [(item["ref"], item["why"]) for item in outcome.refused] == [
        ("a.md", "duplicate (unique index)"), ("b.md", "empty after sanitization"), ("c.md", "the handler broke"),
    ]
    assert [record.row_id for record in records] == [None, None, None]


def test_a_run_that_names_no_folder_takes_no_row_as_its_own():
    # As a caller of this module that builds a Run by hand may leave it.
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07")
    record = Record(id="a", ref="a.md", text="new text", content_hash=content_hash("new text"))
    held = {"content": "(indexed)\nold text", "metadata": json.dumps({"imported_from": {"source": "Notes", "mode": "index", "root": ""}})}

    class Store(_Scripted):
        def row(self, row_id):
            return held

    store = Store(lambda op, dry: {"ok": True, "result": "skipped", "id": 5})
    outcome = write.write(run, [record], store)
    assert [op["op"] for ops, _dry in store.sent for op in ops] == ["add"]
    assert outcome.rewritten == 0 and record.row_id is None
    assert [item["op"] for item in outcome.refused] == ["add"]


def test_the_earlier_row_of_a_moved_record_is_the_one_it_moved_from():
    run = Run("Notes", "notes", 1, MODE_INDEX, "2026-12-07")
    old = Record(id="old", ref="old.md", text="same text", content_hash=content_hash("same text"), row_id=41)
    previous = plan.read_records(json.dumps(run.header()) + "\n" + json.dumps(old.to_json(run)) + "\n")
    now = [Record(id="new", ref="new.md", text="same text", content_hash=content_hash("same text"))]
    changes = plan.compare(previous, now)
    assert write.earlier_rows(previous, changes, now) == {"new": previous["old"]}
    # Moved is changed: the row holds the old place, so it is not carried as written.
    write.carry_rows(now, write.earlier_rows(previous, changes, now))
    assert now[0].row_id is None
