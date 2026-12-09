"""The key-field and timestamp bounds that bug-1017, bug-1018 and bug-1000 add.

store bounds the caller's id, channel and project_id at MAX_KEY_FIELD_LENGTH and
its timestamp at MAX_TIMESTAMP_LENGTH, because each key is written into the row and
into the indexes keyed on it. These tests pin the same bound on the fields that were
left out of it.

bug-1017: store never bounded agent_id, nor did the other write paths that take
one (update_profile, declare_associations, organize_folders, the merge and import
targets).

bug-1018: archive_episode bounded channel and project_id but not agent_id.

bug-1000: archive_episode stored the history's timestamps as start_time /
end_time at any length.
"""

import json

import pytest
import pytest_asyncio

from cpersona import admin_handlers, associations, memory_handlers, server, session
from cpersona.config import MAX_KEY_FIELD_LENGTH, MAX_TIMESTAMP_LENGTH
from cpersona.database import get_db

TABLES = (
    "memories", "episodes", "profiles", "pending_memory_tasks", "entities",
    "entity_aliases", "entity_mentions", "relations", "folder_members", "folders",
)
LONG = "a" * (MAX_KEY_FIELD_LENGTH + 1)
AT_BOUND = "b" * MAX_KEY_FIELD_LENGTH


@pytest_asyncio.fixture
async def db():
    session.reset_pauses_for_tests()
    conn = await get_db()
    for table in TABLES:
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    yield conn
    session.reset_pauses_for_tests()


@pytest.fixture
def embedded(fake_embedding_client, monkeypatch) -> list[list[str]]:
    """Every batch of texts sent to the embedding backend, in order."""
    calls: list[list[str]] = []
    real_embed = fake_embedding_client.embed

    async def recording_embed(texts):
        calls.append(list(texts))
        return await real_embed(texts)

    monkeypatch.setattr(fake_embedding_client, "embed", recording_embed)
    return calls


async def _count(db, table: str, agent_id: str) -> int:
    rows = await db.execute_fetchall(f"SELECT COUNT(*) FROM {table} WHERE agent_id = ?", (agent_id,))
    return rows[0][0]


def _names_the_bound(text: str, field: str, length: int) -> bool:
    return f"{field} too long ({length} chars, max {MAX_KEY_FIELD_LENGTH})" in text


# ---------------------------------------------------------------------------
# bug-1017: store and the other agent_id write paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_1017_store_refuses_agent_id_past_the_key_bound(db):
    res = await memory_handlers.do_store(LONG, {"content": "short"})
    assert res["ok"] is False and res["result"] == "rejected", res
    assert _names_the_bound(res["reason"], "agent_id", len(LONG)), res
    assert await _count(db, "memories", LONG) == 0

    # The bound itself is accepted: only what exceeds it is refused.
    res = await memory_handlers.do_store(AT_BOUND, {"content": "short"})
    assert res["result"] == "stored", res
    assert await _count(db, "memories", AT_BOUND) == 1


@pytest.mark.asyncio
async def test_bug_1017_store_boundary_refuses_before_the_associations_rider(db):
    res = await server.do_store_boundary(
        LONG, content="short", associations={"entities": [{"name": "Ada"}]}
    )
    assert res["ok"] is False and res["result"] == "rejected", res
    assert await _count(db, "memories", LONG) == 0
    assert await _count(db, "entities", LONG) == 0


@pytest.mark.asyncio
async def test_bug_1017_update_profile_refuses_agent_id_past_the_key_bound(db):
    res = await admin_handlers.do_update_profile(LONG, profile="likes tea")
    assert res["ok"] is False and res["profiles_updated"] == 0, res
    assert _names_the_bound(res["reason"], "agent_id", len(LONG)), res
    assert await _count(db, "profiles", LONG) == 0

    res = await admin_handlers.do_update_profile(AT_BOUND, profile="likes tea")
    assert res["ok"] is True and res["profiles_updated"] == 1, res
    assert await _count(db, "profiles", AT_BOUND) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["agent_id", "channel", "project_id"])
async def test_bug_1017_declare_associations_refuses_key_fields_past_the_bound(db, field):
    keys = {"agent_id": "decl", "channel": "", "project_id": ""}
    keys[field] = LONG
    res = await server.do_declare_associations_boundary(
        keys["agent_id"],
        associations={"entities": [{"name": "Ada"}], "relations": [
            {"subject": "Ada", "predicate": "knows", "object": "Bob"}
        ]},
        channel=keys["channel"],
        project_id=keys["project_id"],
    )
    assert res["ok"] is False and res["result"] == "rejected", res
    assert _names_the_bound(res["error"], field, len(LONG)), res
    assert res["entities"] == [] and res["relations"] == [], res
    rows = await db.execute_fetchall("SELECT COUNT(*) FROM entities")
    assert rows[0][0] == 0
    rows = await db.execute_fetchall("SELECT COUNT(*) FROM relations")
    assert rows[0][0] == 0


@pytest.mark.asyncio
async def test_bug_1017_declare_associations_accepts_keys_at_the_bound(db):
    res = await server.do_declare_associations_boundary(
        AT_BOUND,
        associations={"entities": [{"name": "Ada"}]},
        channel=AT_BOUND,
        project_id=AT_BOUND,
    )
    assert res["ok"] is True and res["result"] == "declared", res
    assert await _count(db, "entities", AT_BOUND) == 1


@pytest.mark.asyncio
async def test_bug_1017_declare_associations_lets_a_retract_through_past_the_bound(db):
    # Only a declaration is refused. A retract deletes the caller's own rows and
    # writes none, so an agent whose id is already past the bound can still take
    # back what it declared.
    report = await associations.declare(
        LONG, {"relations": [{"subject": "Ada", "predicate": "knows", "object": "Bob"}]}
    )
    assert len(report["relations"]) == 1, report
    res = await server.do_declare_associations_boundary(LONG, retract={"relations": report["relations"]})
    assert res["ok"] is True and res["retracted"]["relations"] == 1, res
    assert await _count(db, "relations", LONG) == 0


@pytest.mark.asyncio
async def test_bug_1017_declare_associations_refuses_a_declaration_that_also_retracts(db):
    # A retract does not carry a declaration past the bound: a call that declares
    # anything, relations alone included, is refused whole, so nothing it names is
    # declared and nothing it would retract is retracted.
    report = await associations.declare(
        LONG, {"relations": [{"subject": "Ada", "predicate": "knows", "object": "Bob"}]}
    )
    assert len(report["relations"]) == 1, report
    res = await server.do_declare_associations_boundary(
        LONG,
        associations={"relations": [{"subject": "Cleo", "predicate": "knows", "object": "Dan"}]},
        retract={"relations": report["relations"]},
    )
    assert res["ok"] is False and res["result"] == "rejected", res
    kept = [row[0] for row in await db.execute_fetchall("SELECT id FROM relations WHERE agent_id = ?", (LONG,))]
    assert kept == report["relations"], kept
    named = await db.execute_fetchall(
        "SELECT name FROM entities WHERE agent_id = ? AND name IN ('Cleo', 'Dan')", (LONG,)
    )
    assert named == [], named


@pytest.mark.asyncio
async def test_bug_1017_organize_folders_refuses_agent_id_past_the_key_bound(db):
    ops = [{"op": "create", "path": ["design"]}]
    res = await server.do_organize_folders_boundary(LONG, ops)
    assert res["ok"] is False, res
    assert _names_the_bound(res["error"], "agent_id", len(LONG)), res
    assert res["applied"] == [] and res["dropped"] == [], res
    assert await _count(db, "folders", LONG) == 0

    res = await server.do_organize_folders_boundary(AT_BOUND, ops)
    assert res["ok"] is True and len(res["applied"]) == 1, res
    assert await _count(db, "folders", AT_BOUND) == 1


@pytest.mark.asyncio
async def test_bug_1017_merge_refuses_target_agent_id_past_the_key_bound(db):
    stored = await memory_handlers.do_store("merge-src", {"content": "one memory"})
    assert stored["result"] == "stored", stored
    await admin_handlers.do_update_profile("merge-src", profile="a profile")

    res = await admin_handlers.do_merge_memories("merge-src", LONG)
    assert res["ok"] is False, res
    assert _names_the_bound(res["error"], "target_agent_id", len(LONG)), res
    assert await _count(db, "memories", LONG) == 0
    assert await _count(db, "profiles", LONG) == 0

    res = await admin_handlers.do_merge_memories("merge-src", AT_BOUND)
    assert res["ok"] is True and res["merged_memories"] == 1, res
    assert await _count(db, "memories", AT_BOUND) == 1


@pytest.mark.asyncio
async def test_bug_1017_import_refuses_target_agent_id_past_the_key_bound(db, tmp_path):
    path = tmp_path / "in.jsonl"
    path.write_text(
        json.dumps({"_type": "memory", "agent_id": "orig", "content": "restored text", "msg_id": "m1"}) + "\n",
        encoding="utf-8",
    )
    res = await admin_handlers.do_import_memories(str(path), target_agent_id=LONG)
    assert res["ok"] is False, res
    assert _names_the_bound(res["error"], "target_agent_id", len(LONG)), res
    assert await _count(db, "memories", LONG) == 0

    res = await admin_handlers.do_import_memories(str(path), target_agent_id=AT_BOUND)
    assert res["ok"] is True and res["imported_memories"] == 1, res
    assert await _count(db, "memories", AT_BOUND) == 1


# ---------------------------------------------------------------------------
# bug-1018: archive_episode's agent_id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_1018_archive_episode_refuses_agent_id_past_the_key_bound(db, embedded):
    res = await memory_handlers.do_archive_episode(LONG, [], summary="a short summary")
    assert res["ok"] is False and res["episode_id"] is None, res
    assert _names_the_bound(res["error"], "agent_id", len(LONG)), res
    assert await _count(db, "episodes", LONG) == 0
    # Refused before the summary is sent to the embedding backend.
    assert embedded == [], embedded

    res = await memory_handlers.do_archive_episode(AT_BOUND, [], summary="a short summary")
    assert res["ok"] is True and isinstance(res["episode_id"], int), res
    assert await _count(db, "episodes", AT_BOUND) == 1
    assert ["a short summary"] in embedded, embedded


# ---------------------------------------------------------------------------
# bug-1000: the episode's history timestamps
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history",
    [
        # Nothing parses, so the span is chosen by byte order and the long stamp is both ends.
        [{"timestamp": "x" * (MAX_TIMESTAMP_LENGTH + 1)}],
        # A stamp that parses can be long too: fromisoformat reads any number of
        # fractional digits, and the parseable stamps are the ones the span keeps.
        [
            {"timestamp": "2026-01-01T00:00:00+00:00"},
            {"timestamp": "2026-01-02T00:00:00." + "1" * MAX_TIMESTAMP_LENGTH + "+00:00"},
        ],
        # The long stamp is the earliest and the latest is short, so only the start
        # is past the cap: both ends are judged, not just the end.
        [
            {"timestamp": "2026-01-01T00:00:00." + "1" * MAX_TIMESTAMP_LENGTH + "+00:00"},
            {"timestamp": "2026-01-02T00:00:00+00:00"},
        ],
        # The span picks its stamps by instant, not by place in the list: the long
        # stamp is the earliest instant but neither the first nor the last entry.
        [
            {"timestamp": "2026-01-02T00:00:00+00:00"},
            {"timestamp": "2026-01-01T00:00:00." + "1" * MAX_TIMESTAMP_LENGTH + "+00:00"},
            {"timestamp": "2026-01-03T00:00:00+00:00"},
        ],
    ],
    ids=["unparseable", "parseable", "parseable-start", "parseable-middle"],
)
async def test_bug_1000_archive_episode_refuses_history_timestamp_past_the_cap(db, embedded, history):
    res = await memory_handlers.do_archive_episode("ep-ts", history, summary="a short summary")
    assert res["ok"] is False and res["episode_id"] is None, res
    assert "timestamp too long" in res["error"] and f"max {MAX_TIMESTAMP_LENGTH}" in res["error"], res
    assert await _count(db, "episodes", "ep-ts") == 0
    # Refused before the summary is sent to the embedding backend.
    assert embedded == [], embedded


@pytest.mark.asyncio
async def test_bug_1000_archive_episode_keeps_stamps_at_the_cap(db, embedded):
    stamp = "y" * MAX_TIMESTAMP_LENGTH
    res = await memory_handlers.do_archive_episode("ep-ts", [{"timestamp": stamp}], summary="a short summary")
    assert res["ok"] is True, res
    # The recorder sees this path's embedding, so the refusals' empty record means something.
    assert ["a short summary"] in embedded, embedded
    rows = await db.execute_fetchall(
        "SELECT start_time, end_time FROM episodes WHERE id = ?", (res["episode_id"],)
    )
    assert rows == [(stamp, stamp)]


@pytest.mark.asyncio
async def test_bug_1000_archive_episode_judges_only_the_stamps_the_row_keeps(db):
    # A stamp nothing parses takes no part in choosing the span while another one
    # parses, so it is never stored and its length is not refused.
    short = "2026-01-02T00:00:00+00:00"
    res = await memory_handlers.do_archive_episode(
        "ep-ts", [{"timestamp": short}, {"timestamp": "x" * 5000}], summary="a short summary"
    )
    assert res["ok"] is True, res
    rows = await db.execute_fetchall(
        "SELECT start_time, end_time FROM episodes WHERE id = ?", (res["episode_id"],)
    )
    assert rows == [(short, short)]
