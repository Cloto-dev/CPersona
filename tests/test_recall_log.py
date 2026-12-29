"""The recall log (2.6.17): each real recall's trace, kept beside the store.

Off, nothing is written. On, every recall and reconstruct writes one row, the
response the caller receives is exactly the one it receives with the log off
(the log runs the call traced and takes the trace out), a paused session writes
nothing, the log keeps the newest CPERSONA_RECALL_LOG_SIZE rows, and no stored
text reaches it.

Where the server's setting does not say, the choice the store's owner made for the
store does, from the next recall; without one the log is off.

A question that is deleted (by the trim, with its agent, or by the owner, who can delete
them all) is gone from the bytes of the files too.
"""

import asyncio
import functools
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import pytest_asyncio

from cpersona import checks, config, recall_log, server, session, tool_surface
from cpersona._vendored_mcp_common import fileperms
from cpersona.database import get_db

TEXT = "the zebracorn ledger moved to the north vault on tuesday"
# Shares every word with TEXT but the marker, so the bag-of-words test embedding
# (conftest) passes the gate and the record comes back, while the marker is never
# in the query and can only reach the log from the stored text.
QUERY = "the ledger moved to the north vault on tuesday"
AGENT = "agent.recall-log"


@pytest_asyncio.fixture
async def store(fake_embedding_client):
    session.reset_pauses_for_tests()
    db = await get_db()
    for table in ("memories", "episodes", "profiles", "pending_memory_tasks"):
        await db.execute(f"DELETE FROM {table}")
    await db.commit()
    path = recall_log.log_path()
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)
    for i, text in enumerate([TEXT, "the weekly sync is on monday", "lunch order: noodles", "the ledger audit is due friday"]):
        r = await server.do_store_boundary(AGENT, None, content=text)
        assert r.get("result") == "stored", r
    return db


@pytest.fixture
def log_on(monkeypatch):
    monkeypatch.setattr(config, "RECALL_LOG", True)
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 200)


def _rows() -> list[dict]:
    path = recall_log.log_path()
    if not os.path.exists(path):
        return []
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM recall_log ORDER BY id")]
    finally:
        conn.close()


async def _forget_recalls(db) -> None:
    # A recall raises recall_count, which the confidence order reads; reset it so two
    # calls compared for equality start from the same store.
    await db.execute("UPDATE memories SET recall_count = 0, last_recalled_at = NULL")
    await db.commit()


async def _recall(**kw):
    return await server.do_recall_boundary(
        AGENT, QUERY, kw.pop("limit", 5), kw.pop("deep", False), "", [], None, "", **kw
    )


async def _reconstruct(**kw):
    return await server.do_reconstruct_boundary(
        AGENT, QUERY, kw.pop("count", 3), None, None, None, False, "", None, "", **kw
    )


@pytest.mark.asyncio
async def test_off_writes_nothing(store):
    await _recall()
    await _reconstruct()
    assert not os.path.exists(recall_log.log_path())


@pytest.mark.asyncio
async def test_each_call_writes_one_row_with_its_trace(store, log_on):
    r = await _recall()
    assert "trace" not in r and r["messages"]  # something was returned, so `returned` is not trivially empty
    rows = _rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["tool"] == "recall" and row["agent_id"] == AGENT and row["query"] == QUERY and row["deep"] == 0
    assert json.loads(row["returned"]) == [m["ref"] for m in r["messages"]]
    trace = recall_log.read_trace(row["trace"])
    assert "arms" in trace and trace["scope"]["agent_id"] == AGENT

    c = await _reconstruct()
    assert "trace" not in c and c["items"]
    rows = _rows()
    assert [x["tool"] for x in rows] == ["recall", "reconstruct"]
    assert json.loads(rows[1]["returned"]) == [i["head_ref"] for i in c["items"]]
    assert "recall" in recall_log.read_trace(rows[1]["trace"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "lite"])
async def test_the_response_is_the_same_with_the_log_on(store, monkeypatch, mode):
    db = store
    await _forget_recalls(db)
    off_recall = await _recall()
    await _forget_recalls(db)
    off_reconstruct = await _reconstruct(mode=mode)
    monkeypatch.setattr(config, "RECALL_LOG", True)
    await _forget_recalls(db)
    on_recall = await _recall()
    await _forget_recalls(db)
    on_reconstruct = await _reconstruct(mode=mode)
    assert len(_rows()) == 2 and off_recall["messages"] and off_reconstruct["items"]
    assert json.dumps(on_recall, sort_keys=True) == json.dumps(off_recall, sort_keys=True)
    assert json.dumps(on_reconstruct, sort_keys=True) == json.dumps(off_reconstruct, sort_keys=True)


@pytest.mark.asyncio
async def test_a_caller_that_asks_for_the_trace_still_gets_it(store, log_on):
    r = await _recall(trace=True)
    c = await _reconstruct(trace=True)
    assert "trace" in r and "trace" in c
    rows = _rows()
    assert recall_log.read_trace(rows[0]["trace"]) == json.loads(json.dumps(r["trace"], default=str))
    assert recall_log.read_trace(rows[1]["trace"]) == json.loads(json.dumps(c["trace"], default=str))


@pytest.mark.asyncio
async def test_a_paused_session_writes_nothing(store, log_on):
    session.pause_for("paused-session", True, 600)
    await _recall(session_key="paused-session")
    await _reconstruct(session_key="paused-session")
    assert _rows() == []
    await _recall(session_key="another-session")
    assert len(_rows()) == 1


@pytest.mark.asyncio
async def test_the_log_keeps_the_newest_rows(store, log_on, monkeypatch):
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 3)
    for _ in range(5):
        await _recall()
    rows = _rows()
    assert len(rows) == 3
    assert [r["id"] for r in rows] == [3, 4, 5]


@pytest.mark.asyncio
async def test_no_stored_text_reaches_the_log(store, log_on):
    r = await _recall(limit=10)
    assert any("zebracorn" in m.get("content", "") for m in r["messages"])  # the record was returned
    await _reconstruct(count=5)
    for row in _rows():
        written = json.dumps(recall_log.read_trace(row["trace"])) + row["args"] + row["returned"] + row["query"]
        assert "zebracorn" not in written


@pytest.mark.asyncio
async def test_a_deep_recall_is_marked(store, log_on):
    await _recall(deep=True)
    assert _rows()[0]["deep"] == 1


@pytest.mark.asyncio
async def test_a_failed_write_does_not_fail_the_recall(store, log_on, monkeypatch):
    def broken(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(recall_log, "_connect", broken)
    r = await _recall()
    assert r["messages"]
    assert not os.path.exists(recall_log.log_path())


def test_the_log_is_a_private_file_the_health_check_knows():
    path = recall_log.log_path()
    assert path == f"{config.DB_PATH}.recall-log.db"
    assert {path, f"{path}-wal", f"{path}-shm"} <= {p.path for p in checks.owned_paths()}


# ---- Who turns it on ---------------------------------------------------------------------


@pytest.fixture
def setting_unset(monkeypatch):
    """No setting of the server's, and what is beside its store put back afterwards."""
    monkeypatch.setattr(config, "RECALL_LOG", None)
    path = tool_surface.record_path()
    before = open(path).read() if os.path.exists(path) else None
    tool_surface._reset()
    recall_log.choose(None, config.DB_PATH)
    yield
    if before is None:
        os.remove(path)
    else:
        with open(path, "w") as handle:
            handle.write(before)
    tool_surface._reset()


@pytest.fixture
def in_use(monkeypatch, tmp_path, setting_unset):
    """A store in use that nothing is recorded of, as this server's; returns its path."""
    path = str(tmp_path / "store.db")
    with open(path, "wb") as handle:
        handle.write(b"what a store in use holds")
    monkeypatch.setattr(config, "DB_PATH", path)
    return path


def _beside(path: str) -> dict:
    with open(f"{path}.tool-surface.json", encoding="utf-8") as handle:
        return json.load(handle)


@pytest.mark.parametrize(
    "setting, own, decided",
    [
        (True, False, (True, "server")),
        (False, True, (False, "server")),
        (True, None, (True, "server")),
        (False, None, (False, "server")),
        (None, True, (True, "store_choice")),
        (None, False, (False, "store_choice")),
        (None, None, (False, "default")),
    ],
)
def test_the_servers_setting_comes_before_the_owners_choice_and_without_either_it_is_off(in_use, monkeypatch, setting, own, decided):
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 7)
    monkeypatch.setattr(config, "RECALL_LOG", setting)
    assert recall_log.choose(own, in_use) is True  # kept also while the setting decides
    assert recall_log.decision(in_use) == decided
    assert recall_log.enabled() is recall_log.recalls_kept(in_use) is decided[0]
    assert recall_log.described(in_use) == {
        "recalls": decided[0], "writes": True, "decided_by": decided[1], "store_choice": own, "recalls_kept": 7,
        "recalls_held": 0,
        "newest_recall": 0,
    }
    assert _beside(in_use).get("record_recalls") is own


@pytest.mark.asyncio
async def test_the_owners_choice_counts_from_the_next_recall_and_off_leaves_the_rows(store, setting_unset):
    await _recall()
    assert _rows() == []
    assert recall_log.choose(True, config.DB_PATH) is True
    await _recall()
    await _reconstruct()
    kept = _rows()
    assert [r["tool"] for r in kept] == ["recall", "reconstruct"]
    for off in (False, None):
        assert recall_log.choose(True, config.DB_PATH) and recall_log.choose(off, config.DB_PATH)
        await _recall()
        await _reconstruct()
        assert _rows() == kept, off


@pytest.mark.asyncio
async def test_a_paused_session_writes_nothing_whatever_the_owner_chose(store, setting_unset):
    assert recall_log.choose(True, config.DB_PATH) is True
    session.pause_for("paused-session", True, 600)
    await _recall(session_key="paused-session")
    await _reconstruct(session_key="paused-session")
    assert _rows() == []
    await _recall(session_key="another-session")
    assert len(_rows()) == 1


def test_a_choice_made_in_one_process_is_seen_by_another(in_use):
    env = {k: v for k, v in os.environ.items() if k != "CPERSONA_RECALL_LOG"}

    def in_another(own: str) -> str:
        code = (
            "import sys; from cpersona import recall_log; "
            f"print(recall_log.enabled(), recall_log.choose({own}, sys.argv[1]), recall_log.enabled())"
        )
        ran = subprocess.run(
            [sys.executable, "-c", code, in_use], env={**env, "CPERSONA_DB_PATH": in_use}, capture_output=True, text=True, timeout=60
        )
        assert ran.returncode == 0, ran.stderr
        return ran.stdout.strip()

    assert recall_log.enabled() is False
    assert in_another("True") == "False True True"
    assert recall_log.enabled() is True
    assert recall_log.choose(False, in_use) is True
    assert in_another("None") == "False True False"
    assert recall_log.decision(in_use) == (False, "default")


def test_the_choices_of_an_owner_and_the_told_at_leave_each_other_alone(in_use, monkeypatch):
    monkeypatch.setattr(config, "TOOL_SURFACE", "")
    kept = {"store": "existing", "told_at": "2026-12-01T00:00:00+00:00", "a_later_versions": [1]}
    with open(f"{in_use}.tool-surface.json", "w") as handle:
        json.dump(kept, handle)
    assert recall_log.choose(True, in_use) and tool_surface.choose("default")
    assert _beside(in_use) == {**kept, "record_recalls": True, "chosen": "default"}
    assert recall_log.choose(None, in_use) is True
    assert _beside(in_use) == {**kept, "chosen": "default"}  # cleared, not kept as a null
    assert recall_log.choose(False, in_use) and tool_surface.choose(None)
    assert _beside(in_use) == {**kept, "record_recalls": False}
    # A choice about recalls is none about the tool list, whose notice goes on.
    assert tool_surface.store_choice() == "" and tool_surface.notice() is not None
    assert _beside(in_use)["record_recalls"] is False


def test_a_choice_belongs_to_the_store_it_was_made_for(in_use, tmp_path):
    tool_surface.store_was_created()  # this server's store is a new one
    other = str(tmp_path / "other.db")
    with open(other, "wb") as handle:
        handle.write(b"a store that was there before")
    assert recall_log.choose(True, other) is True
    assert _beside(other) == {"store": "existing", "record_recalls": True}
    assert _beside(in_use) == {"store": "new"}
    assert recall_log.described(other)["recalls"] is True
    assert recall_log.described(in_use)["store_choice"] is None and recall_log.enabled() is False
    assert recall_log.choose(False, in_use) is True
    assert recall_log.decision(other) == (True, "store_choice")
    # And whether a store is new is read from that store: this one is still to be created.
    later = str(tmp_path / "later.db")
    assert recall_log.choose(True, later) is True
    assert _beside(later) == {"store": "new", "record_recalls": True}
    empty = tmp_path / "empty.db"
    empty.touch()  # opened, and nothing written to it yet
    assert recall_log.choose(True, str(empty)) is True
    assert _beside(str(empty)) == {"store": "new", "record_recalls": True}


@pytest.mark.parametrize("before", [None, False])
def test_a_choice_that_was_not_written_changes_nothing_in_this_process(in_use, monkeypatch, before):
    assert recall_log.choose(before, in_use) is True
    was, decided = _beside(in_use), recall_log.decision(in_use)

    def refused(fd):
        raise OSError("the lock could not be taken")

    monkeypatch.setattr(fileperms, "lock_file", refused)
    assert recall_log.choose(True, in_use) is False
    assert _beside(in_use) == was
    assert recall_log.decision(in_use) == decided and recall_log.enabled() is False


@pytest.mark.parametrize("damaged", [1, 0, 1.0, "true", None, [True], {"recalls": True}])
def test_only_true_and_false_are_a_choice(in_use, damaged):
    with open(f"{in_use}.tool-surface.json", "w") as handle:
        json.dump({"store": "existing", "record_recalls": damaged}, handle)
    assert recall_log.decision(in_use) == (False, "default")
    assert recall_log.described(in_use)["store_choice"] is None
    if damaged is not None:
        with pytest.raises(ValueError):
            recall_log.choose(damaged, in_use)
    assert _beside(in_use) == {"store": "existing", "record_recalls": damaged}


def test_a_store_held_in_memory_keeps_no_recalls(in_use, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    before = sorted(os.listdir(tmp_path))
    monkeypatch.setattr(config, "DB_PATH", ":memory:")
    assert recall_log.choose(True, ":memory:") is True
    assert recall_log.enabled() is False
    said = recall_log.described(":memory:")
    assert (said["recalls"], said["writes"], said["store_choice"]) == (False, False, True)
    assert sorted(os.listdir(tmp_path)) == before


def test_a_store_named_without_its_directory_keeps_its_choice_beside_it(in_use, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert recall_log.choose(True, "store.db") is True
    assert _beside(in_use)["record_recalls"] is True and recall_log.enabled() is True


def test_the_choice_is_read_again_only_when_the_file_changed(in_use, monkeypatch):
    assert recall_log.choose(True, in_use) is True
    real, reads = tool_surface._read, []
    monkeypatch.setattr(tool_surface, "_read", lambda path: reads.append(path) or real(path))
    assert [recall_log.enabled() for _ in range(5)] == [True] * 5
    assert reads == []
    with open(f"{in_use}.tool-surface.json", "w") as handle:
        json.dump({"store": "existing", "record_recalls": False}, handle)
    assert [recall_log.enabled() for _ in range(5)] == [False] * 5
    assert len(reads) == 1


def _on_a_worker(step):
    """``step`` begun on a thread of its own, as the API reads the history; the thread and what it returned."""
    answered = []
    worker = threading.Thread(target=lambda: answered.append(step()), daemon=True)
    worker.start()
    return worker, answered


def test_a_page_being_read_does_not_put_back_a_choice_made_meanwhile(in_use, monkeypatch):
    """The page's thread has read the file that says on when the owner's off replaces it."""
    with open(f"{in_use}.tool-surface.json", "w") as handle:
        json.dump({"store": "existing", "chosen": "full", "record_recalls": True}, handle)
    tool_surface._reset()  # nor has this process read the file yet
    real_read, real_publish = tool_surface._read, tool_surface._publish
    has_read, may_go_on = threading.Event(), threading.Event()

    def slow_read(path):
        found = real_read(path)
        if threading.current_thread() is not threading.main_thread():
            has_read.set()
            may_go_on.wait(1)  # not for ever: the choice waits for this thread
        return found

    def publish(*args, **kwargs):
        may_go_on.set()
        worker.join(10)
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(tool_surface, "_read", slow_read)
    monkeypatch.setattr(tool_surface, "_publish", publish)
    worker, answered = _on_a_worker(lambda: recall_log.described(in_use)["store_choice"])
    assert has_read.wait(10)
    assert recall_log.choose(False, in_use) is True
    worker.join(10)
    assert answered == [True]
    assert _beside(in_use) == {"store": "existing", "chosen": "full", "record_recalls": False}
    assert recall_log.enabled() is False
    assert recall_log.described(in_use)["store_choice"] is False


@pytest.mark.parametrize("step", ["_publish", "_keep"])
def test_a_choice_is_not_told_to_another_thread_until_it_is_written(in_use, monkeypatch, step):
    """Asked while the write is failing, and once it has failed and the choice is being taken back."""
    assert recall_log.choose(False, in_use) is True
    real, asked = getattr(tool_surface, step), []

    def ask_meanwhile():
        worker, answered = _on_a_worker(lambda: recall_log.decision(in_use))
        asked.append((worker, answered))
        worker.join(0.5)  # it is made to wait, so not for ever

    def fails(*args, **kwargs):
        if step == "_publish":
            ask_meanwhile()
            return False
        monkeypatch.setattr(tool_surface, "_publish", lambda *a, **k: False)
        kept = real(*args, **kwargs)
        ask_meanwhile()
        return kept

    monkeypatch.setattr(tool_surface, step, fails)
    assert recall_log.choose(True, in_use) is False
    [(worker, answered)] = asked
    worker.join(10)
    assert answered == [(False, "store_choice")]


@pytest.mark.parametrize("before, after", [(True, False), (False, True), (None, True), (True, None)])
def test_an_answer_does_not_contradict_itself_when_a_choice_is_made_meanwhile(in_use, monkeypatch, before, after):
    """The choice changes the moment it has been read: the answer is what held before it, whole."""
    assert recall_log.choose(before, in_use) is True
    whole = recall_log.described(in_use)
    real, reads = tool_surface.owners_choice, []

    def read_then_changed(*args):
        own = real(*args)
        if not reads:
            reads.append(own)
            assert recall_log.choose(after, in_use) is True
        return own

    monkeypatch.setattr(tool_surface, "owners_choice", read_then_changed)
    assert recall_log.described(in_use) == whole
    assert reads == [before]
    assert recall_log.described(in_use)["store_choice"] is after


def test_each_choice_leaves_one_line_in_the_servers_log(in_use, caplog):
    caplog.set_level("INFO", logger=tool_surface.__name__)
    for own in (True, False, None):
        recall_log.choose(own, in_use)
    assert [r.getMessage() for r in caplog.records if r.levelname == "INFO"] == [
        "recall log: the store's own choice to record recalls is now true (it was none)",
        "recall log: the store's own choice to record recalls is now false (it was true)",
        "recall log: the store's own choice to record recalls is now none (it was false)",
    ]


# ---- What is deleted ---------------------------------------------------------------------


def _marked(name: str) -> str:
    """A question longer than a page of the file, so that some of it is kept outside its row's own page."""
    return f"<{name}> " * 1200


def _asked(name: str, agent: str = AGENT) -> dict:
    return {
        "tool": "recall", "agent_id": agent, "project_id": "", "channel": "", "deep": False, "query": _marked(name),
        "args": {}, "returned": [], "ms": 1.0, "trace": {},
    }


def _ask(name: str, agent: str = AGENT) -> None:
    assert recall_log.write(**_asked(name, agent)) is True


def _on_disk(*names: str) -> set[str]:
    """Which of these questions can be read in the bytes of the log's files."""
    path = Path(recall_log.log_path())
    held = b"".join(p.read_bytes() for p in path.parent.glob(f"{path.name}*"))
    return {name for name in names if f"<{name}>".encode() in held}


def _questions() -> list[str]:
    return [r["query"].split(">")[0][1:] for r in _rows()]


@pytest.fixture
def held_open(in_use):
    """The log, open in another connection that does nothing: SQLite then leaves the
    write-ahead log beside the file, which it removes when the last connection closes."""
    _ask("first")
    other = sqlite3.connect(recall_log.log_path())
    other.execute("SELECT count(*) FROM recall_log").fetchall()
    yield other
    other.close()


async def _trim(monkeypatch) -> None:
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 2)
    _ask("newest", "someone-else")


async def _delete_the_agent(_monkeypatch) -> None:
    assert await recall_log.purge_agent(AGENT) == 2


async def _clear(_monkeypatch) -> None:
    assert await recall_log.clear_recalls(config.DB_PATH) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delete, stay",
    [(_trim, ["other", "newest"]), (_delete_the_agent, ["other"]), (_clear, [])],
    ids=["trim", "agent", "clear"],
)
async def test_a_deleted_question_cannot_be_read_in_the_files(held_open, monkeypatch, caplog, delete, stay):
    _ask("second")
    _ask("other", "someone-else")
    names = ("first", "second", "other", "newest")
    assert _on_disk(*names) == {"first", "second", "other"}
    await delete(monkeypatch)
    assert _questions() == stay
    assert _on_disk(*names) == set(stay)
    assert os.path.getsize(f"{recall_log.log_path()}-wal") == 0  # there, so the other connection was no help
    assert caplog.records == []


@pytest.mark.parametrize("seed", [24, 73, 104])
def test_no_copy_of_a_trimmed_question_stays_where_its_row_was_moved_from(in_use, monkeypatch, seed):
    # Short questions beside traces of many sizes: SQLite moves such rows between pages as
    # the oldest go, and some versions of it (3.53.1, not 3.55.0) leave a copy behind that
    # secure_delete does not overwrite. With these seeds one is left within 30 recalls.
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 10)
    chance = random.Random(seed)
    for n in range(30):
        trace = {"x": chance.randbytes(chance.randint(100, 800)).hex()}
        row = {**_asked(""), "trace": trace, "query": f"<q{n:02d}> " + "x" * chance.randint(0, 150)}
        assert recall_log.write(**row) is True
        read = {int(q) for q in re.findall(rb"<q(\d\d)>", Path(recall_log.log_path()).read_bytes())}
        assert read == set(range(max(0, n - 9), n + 1))


@pytest.mark.asyncio
async def test_a_recall_is_answered_before_a_full_log_is_written_anew(in_use, monkeypatch, caplog):
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 2)
    _ask("first")
    _ask("second")
    begun, go_on = threading.Event(), threading.Event()
    write_anew = recall_log._write_anew

    def held(conn, until):
        begun.set()
        assert go_on.wait(20)
        write_anew(conn, until)

    monkeypatch.setattr(recall_log, "_write_anew", held)
    try:
        # Answered while the rewrite is held: it would not return if it waited for that.
        await asyncio.wait_for(recall_log.keep_recall(**_asked("third")), 10)
        assert await asyncio.to_thread(begun.wait, 10)
        assert _questions() == ["second", "third"]
    finally:
        go_on.set()
    await recall_log._off_loop(lambda: None, recall_log._writer)  # the rewrite has ended
    assert _on_disk("first", "second", "third") == {"second", "third"}
    assert caplog.records == []


def test_a_process_that_is_ending_writes_the_file_anew_itself(in_use, monkeypatch, caplog):
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 1)
    ended = ThreadPoolExecutor(max_workers=1)
    ended.shutdown()
    monkeypatch.setattr(recall_log, "_writer", ended)
    done = []
    write_anew = recall_log._write_anew
    monkeypatch.setattr(recall_log, "_write_anew", lambda conn, until: (done.append(1), write_anew(conn, until)))
    assert recall_log.write(**_asked("first"), after=recall_log._soon) is True
    assert done == []  # nothing was trimmed
    assert recall_log.write(**_asked("second"), after=recall_log._soon) is True
    assert done == [1]
    assert _on_disk("first", "second") == {"second"}
    assert caplog.records == []


@pytest.fixture
def left_by_an_earlier_version(held_open, monkeypatch):
    """A full log whose file still holds the text of a question that an earlier version
    deleted; returns the job that a recall which was just written left, to write it anew."""
    _ask("also")
    _ask("second", "someone-else")
    held_open.execute("PRAGMA secure_delete = OFF")
    with held_open:
        held_open.execute("DELETE FROM recall_log WHERE agent_id = ?", (AGENT,))
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 1)
    jobs = []
    assert recall_log.write(**_asked("third"), after=jobs.append) is True
    assert _questions() == ["third"] and _on_disk("first", "also")  # the new row took the place of one of them
    return jobs.pop()


def test_writing_the_file_anew_after_a_trim_waits_for_one_that_is_let_go_in_time(
    left_by_an_earlier_version, monkeypatch, caplog
):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 20.0)
    holder = sqlite3.connect(recall_log.log_path(), check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    letting_go = threading.Timer(1.3, holder.rollback)  # past a wait of one second, whatever is left
    letting_go.start()
    try:
        left_by_an_earlier_version()
    finally:
        letting_go.join()
        holder.close()
    assert _on_disk("first", "also", "third") == {"third"} and _questions() == ["third"]
    assert caplog.records == []


def test_writing_the_file_anew_after_a_trim_gives_up_on_one_that_is_not(left_by_an_earlier_version, monkeypatch, caplog):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 1.1)
    holder = sqlite3.connect(recall_log.log_path())
    holder.execute("BEGIN IMMEDIATE")
    trimming = threading.Thread(target=left_by_an_earlier_version, daemon=True)
    trimming.start()
    trimming.join(10)
    gave_up = not trimming.is_alive()
    holder.close()
    trimming.join(10)
    assert gave_up and "not written anew after a deletion: OperationalError" in caplog.text
    assert _questions() == ["third"]


@pytest.mark.asyncio
async def test_a_recall_does_not_wait_for_ever_for_a_file_that_is_held(held_open, monkeypatch, caplog):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 1.1)
    held_open.execute("BEGIN IMMEDIATE")
    try:
        await asyncio.wait_for(recall_log.keep_recall(**_asked("second")), 10)
    finally:
        held_open.rollback()
    assert _questions() == ["first"] and "recall log not written: OperationalError" in caplog.text


def test_a_recall_is_written_whatever_becomes_of_the_file_before_it_is_written_anew(in_use, monkeypatch, caplog):
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 1)
    _ask("first")

    def broken_meanwhile(job):
        Path(recall_log.log_path()).write_bytes(b"not a database, whatever its name says" * 100)
        job()  # as in a process that is ending, which has no other thread to give it to

    assert recall_log.write(**_asked("second"), after=broken_meanwhile) is True
    assert [r.getMessage() for r in caplog.records] == ["history file not written anew after a deletion: DatabaseError"]


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", ["agent", "clear", "trim"])
async def test_what_an_earlier_version_deleted_goes_with_the_next_deletion(held_open, monkeypatch, delete):
    # As 2.6 and 2.7.0b1 delete: the row is gone and its text is not.
    _ask("also")
    _ask("second", "someone-else")
    held_open.execute("PRAGMA secure_delete = OFF")
    with held_open:
        held_open.execute("DELETE FROM recall_log WHERE agent_id = ?", (AGENT,))
    assert _questions() == ["second"] and _on_disk("first", "also") == {"first", "also"}
    if delete == "agent":
        assert await recall_log.purge_agent(AGENT) == 0
        assert _on_disk("first", "also", "second") == {"second"}
    elif delete == "clear":
        assert await recall_log.clear_recalls(config.DB_PATH) == 1
        assert _on_disk("first", "also", "second") == set()
    else:
        monkeypatch.setattr(config, "RECALL_LOG_SIZE", 1)
        _ask("newest")
        assert _on_disk("first", "also", "second", "newest") == {"newest"}


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", ["agent", "clear"])
@pytest.mark.parametrize("held", ["BEGIN IMMEDIATE", "BEGIN"], ids=["writing", "reading"])
async def test_a_deletion_waits_for_a_file_that_is_let_go_in_time(held_open, monkeypatch, caplog, held, delete):
    for wait in ("LOCK_WAIT_SECONDS", "PURGE_WAIT_SECONDS"):
        monkeypatch.setattr(recall_log, wait, 20.0)
    holder = sqlite3.connect(recall_log.log_path(), check_same_thread=False)
    holder.execute(held)
    holder.execute("SELECT count(*) FROM recall_log").fetchall()
    letting_go = threading.Timer(0.3, holder.rollback)
    letting_go.start()
    try:
        if delete == "agent":
            assert await recall_log.purge_agent(AGENT) == 1
        else:
            assert await recall_log.clear_recalls(config.DB_PATH) == 1
    finally:
        letting_go.join()
        holder.close()
    assert _questions() == [] and _on_disk("first") == set()
    assert os.path.getsize(f"{recall_log.log_path()}-wal") == 0
    assert caplog.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", ["agent", "clear"])
async def test_the_id_of_a_deleted_recall_is_never_given_to_another(in_use, delete):
    # A list read before the deletion opens its rows by id.
    for name, agent in (("first", "someone-else"), ("second", AGENT), ("third", AGENT)):
        _ask(name, agent)
    columns = list(_rows()[0])
    for later in ("fourth", "fifth"):
        before = _rows()
        for _ in range(2):  # the second finds none of the ids the first has retired
            if delete == "agent":
                await recall_log.purge_agent(AGENT)
            else:
                await recall_log.clear_recalls(in_use)
            assert _rows() == [r for r in before if delete == "agent" and r["agent_id"] != AGENT]  # as they were
        # As a 2.6 server that shares the file writes it, naming no id.
        with sqlite3.connect(recall_log.log_path()) as conn:
            named = ", ".join(columns[1:])
            conn.execute(
                f"INSERT INTO recall_log ({named}) VALUES ({', '.join('?' * (len(columns) - 1))})",
                [before[-1][c] for c in columns[1:]],
            )
        conn.close()
        _ask(later)
        rows = _rows()
        assert [r["id"] for r in rows[-2:]] == [before[-1]["id"] + 1, before[-1]["id"] + 2]
        assert list(rows[-1]) == columns


@pytest.mark.asyncio
async def test_the_trim_counts_rows_where_ids_are_missing(in_use, monkeypatch):
    monkeypatch.setattr(config, "RECALL_LOG_SIZE", 3)
    _ask("first", "someone-else")
    _ask("second")
    _ask("third")
    assert await recall_log.purge_agent(AGENT) == 2
    for name in ("fourth", "fifth"):
        _ask(name)
    assert _questions() == ["first", "fourth", "fifth"]
    _ask("sixth")
    assert _questions() == ["fourth", "fifth", "sixth"]


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", ["agent", "clear"])
async def test_while_the_file_is_being_read_the_deletion_counts_and_its_text_goes_with_the_next_row(
    held_open, monkeypatch, caplog, delete
):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(recall_log, "PURGE_WAIT_SECONDS", 0.1)
    held_open.execute("BEGIN")
    held_open.execute("SELECT count(*) FROM recall_log").fetchall()
    if delete == "agent":
        assert await recall_log.purge_agent(AGENT) == 1
    else:
        assert await recall_log.clear_recalls(config.DB_PATH) == 1
    assert _questions() == [] and _on_disk("first") == {"first"}
    assert "stays in its write-ahead log until the next row is written" in caplog.text
    held_open.rollback()
    _ask("second")
    assert _on_disk("first", "second") == {"second"}


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["VACUUM", "PRAGMA wal_checkpoint(TRUNCATE)"])
async def test_rows_that_are_written_or_deleted_are_not_reported_lost_for_what_follows(in_use, monkeypatch, caplog, failing):
    class Refusing(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == failing:
                raise sqlite3.OperationalError("database or disk is full")
            return super().execute(sql, *args)

    connect = sqlite3.connect
    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", functools.partial(connect, factory=Refusing))
        _ask("first")
        _ask("second", "someone-else")
        if failing == "VACUUM":  # a row that pushes none out does not have the file written anew
            assert caplog.records == []
        assert await recall_log.purge_agent(AGENT) == 1
        assert await recall_log.clear_recalls(in_use) == 1
        _ask("trimmed")
        patched.setattr(config, "RECALL_LOG_SIZE", 1)
        _ask("newest")
    assert _questions() == ["newest"] and "not purged" not in caplog.text and "not cleared" not in caplog.text
    if failing == "VACUUM":  # what this version deletes is overwritten without it
        assert _on_disk("first", "second", "trimmed", "newest") == {"newest"}
    assert "history file" in caplog.text


@pytest.mark.asyncio
async def test_clearing_takes_the_rows_still_waiting_and_leaves_the_later_ones(in_use):
    _ask("kept before")
    release = threading.Event()
    recall_log._writer.submit(release.wait, 10)
    try:
        jobs = [
            asyncio.ensure_future(job)
            for job in (
                recall_log.keep_recall(**_asked("answered before")),
                recall_log.clear_recalls(in_use),
                recall_log.keep_recall(**_asked("answered after")),
            )
        ]
        await asyncio.sleep(0.05)
        assert _questions() == ["kept before"]
    finally:
        release.set()
    assert (await asyncio.gather(*jobs))[1] == 2
    assert _questions() == ["answered after"]


@pytest.mark.asyncio
async def test_clearing_up_to_a_recall_leaves_the_later_ones(in_use):
    for query in ("first", "second", "third"):
        _ask(query)
    assert await recall_log.clear_recalls(in_use, 0) == 0
    assert await recall_log.clear_recalls(in_use, 2) == 2
    assert _questions() == ["third"]
    assert await recall_log.clear_recalls(in_use, 2) == 0
    _ask("fourth")
    assert recall_log.described(in_use)["newest_recall"] == 4
    assert await recall_log.clear_recalls(in_use, 2**63 - 1) == 2


@pytest.mark.asyncio
async def test_a_file_that_is_held_is_not_cleared_and_says_so(held_open, monkeypatch, caplog):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.05)
    held_open.execute("BEGIN IMMEDIATE")
    assert await recall_log.clear_recalls(config.DB_PATH) is None
    held_open.rollback()
    assert _questions() == ["first"] and "recalls not cleared" in caplog.text
    assert await recall_log.clear_recalls(config.DB_PATH) == 1


@pytest.mark.asyncio
async def test_a_clearing_nobody_waits_for_any_more_still_says_that_it_failed(held_open, monkeypatch, caplog):
    monkeypatch.setattr(recall_log, "LOCK_WAIT_SECONDS", 0.3)
    held_open.execute("BEGIN IMMEDIATE")
    clearing = asyncio.ensure_future(recall_log.clear_recalls(config.DB_PATH))
    await asyncio.sleep(0.05)
    clearing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await clearing
    await recall_log._off_loop(lambda: None, recall_log._writer)  # the clearing has ended
    held_open.rollback()
    assert _questions() == ["first"] and "recalls not cleared: OperationalError" in caplog.text


@pytest.mark.asyncio
async def test_clearing_a_store_without_a_log_makes_none(in_use):
    assert await recall_log.clear_recalls(in_use) == 0
    assert await recall_log.clear_recalls(":memory:") == 0
    assert not os.path.exists(recall_log.log_path())
    # Made by a first write that failed: a file with no table in it.
    Path(recall_log.log_path()).touch()
    assert await recall_log.clear_recalls(in_use) == 0
    assert recall_log.described(in_use)["recalls_held"] == 0


def test_the_recalls_held_are_the_rows_there_are_and_a_file_that_cannot_be_read_has_no_number(in_use):
    for n, agent in enumerate((AGENT, "someone-else"), 1):
        _ask("one more", agent)
        said = recall_log.described(in_use)
        assert (said["recalls_held"], said["newest_recall"]) == (n, n)
    assert asyncio.run(recall_log.purge_agent(AGENT)) == 1
    said = recall_log.described(in_use)
    assert (said["recalls_held"], said["newest_recall"]) == (1, 2)
    Path(recall_log.log_path()).write_bytes(b"not a database, whatever its name says" * 100)
    said = recall_log.described(in_use)
    assert not {"recalls_held", "newest_recall"} & said.keys() and said["recalls_kept"] == 200
