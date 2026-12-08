"""Declaring associative memory (docs/ASSOCIATIVE_MEMORY_DESIGN.md §2).

Normalization is the only processing a declaration receives; an alias resolves
to at most one entity per scope; a record endpoint must be this agent's; a
malformed item is reported and skipped, never a reason to lose the memory a
`store` carried it on; and the whole call is bounded.
"""

import pytest
import pytest_asyncio

from cpersona import associations, server, session
from cpersona.database import get_db

AGENT = "declare-a"


@pytest_asyncio.fixture
async def clean_db():
    session.reset_pauses_for_tests()
    db = await get_db()
    for table in ("memories", "episodes", "profiles", "pending_memory_tasks", "entities",
                  "entity_aliases", "entity_mentions", "relations"):
        await db.execute(f"DELETE FROM {table}")
    await db.execute(
        "DELETE FROM sqlite_sequence WHERE name IN "
        "('memories','episodes','profiles','pending_memory_tasks','entities','relations')"
    )
    await db.commit()
    yield db
    session.reset_pauses_for_tests()


async def _store(content: str, associations_: dict | None = None, agent: str = AGENT, **kw) -> dict:
    return await server.do_store_boundary(agent, {"content": content}, associations=associations_, **kw)


async def _entities(db, agent: str = AGENT) -> dict[str, int]:
    rows = await db.execute_fetchall("SELECT name, id FROM entities WHERE agent_id = ? ORDER BY id", (agent,))
    return {r[0]: r[1] for r in rows}


async def _aliases(db, entity_id: int) -> set[str]:
    rows = await db.execute_fetchall("SELECT alias FROM entity_aliases WHERE entity_id = ?", (entity_id,))
    return {r[0] for r in rows}


async def _mentions(db, entity_id: int) -> set[str]:
    rows = await db.execute_fetchall("SELECT ref FROM entity_mentions WHERE entity_id = ?", (entity_id,))
    return {r[0] for r in rows}


async def _relations(db, agent: str = AGENT) -> list[tuple]:
    return await db.execute_fetchall(
        "SELECT subject_kind, subject_id, predicate, object_kind, object_id, anchor_ref, declared_by "
        "FROM relations WHERE agent_id = ? ORDER BY id",
        (agent,),
    )


# --------------------------------------------------------------------------
# normalization
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "declared, expected",
    [
        ("MizEye", "mizeye"),
        ("  Miz   Eye ", "miz eye"),
        ("ＭｉｚＥｙｅ", "mizeye"),  # full-width → NFKC
        ("ミズアイ", "ミズアイ"),
        ("Straße", "strasse"),  # casefold, not lower
        ("Ｋｉｒａｒｉ　ちゃん", "kirari ちゃん"),  # ideographic space collapses too
    ],
)
def test_normalize_is_nfkc_casefold_and_whitespace_collapse(declared, expected):
    assert associations.normalize(declared) == expected


def test_refs_parse_only_the_two_record_kinds():
    memory_id, episode_id = 12, 3
    assert associations.parse_ref(f"mem:{memory_id}") == ("mem", memory_id)
    assert associations.parse_ref(f" ep:{episode_id} ") == ("ep", episode_id)
    for bad in ("entity:1", "mem:", "mem:x", "12", None, 12):
        assert associations.parse_ref(bad) is None


# --------------------------------------------------------------------------
# riding on store
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_store_rider_registers_entities_aliases_mentions_and_anchored_relations(clean_db):
    res = await _store(
        "Kirari keeps MizEye running",
        {
            "entities": [{"name": "MizEye", "aliases": ["mizeye", "ミズアイ"]}, {"name": "Kirari"}],
            "relations": [{"subject": "Kirari", "predicate": "maintains", "object": "MizEye"}],
        },
    )
    assert res["result"] == "stored", res
    mem_id = res["id"]
    report = res["associations"]
    assert report["dropped"] == []
    names = await _entities(clean_db)
    assert set(names) == {"MizEye", "Kirari"}
    assert [e["name"] for e in report["entities"]] == ["MizEye", "Kirari"]
    assert all(e["created"] for e in report["entities"])
    assert await _aliases(clean_db, names["MizEye"]) == {"mizeye", "ミズアイ"}
    # Both named entities are mentioned by the stored memory.
    assert await _mentions(clean_db, names["MizEye"]) == {f"mem:{mem_id}"}
    assert await _mentions(clean_db, names["Kirari"]) == {f"mem:{mem_id}"}
    assert report["mentions"] == 2
    # The relation is anchored to the memory and its predicate is normalized.
    assert await _relations(clean_db) == [
        ("entity", names["Kirari"], "maintains", "entity", names["MizEye"], f"mem:{mem_id}", "agent")
    ]
    assert len(report["relations"]) == 1


@pytest.mark.asyncio
async def test_a_malformed_declaration_is_reported_and_the_memory_is_still_stored(clean_db):
    res = await _store(
        "still stored",
        {"entities": [{"name": ""}, "not an object", {"name": "Fine", "aliases": "not a list"}], "relations": 3},
    )
    assert res["result"] == "stored", res
    report = res["associations"]
    assert [e["name"] for e in report["entities"]] == ["Fine"]
    reasons = {d["item"]: d["reason"] for d in report["dropped"]}
    assert set(reasons) == {"entities[0]", "entities[1]", "entities[2].aliases", "relations"}
    rows = await clean_db.execute_fetchall("SELECT COUNT(*) FROM memories WHERE agent_id = ?", (AGENT,))
    assert rows[0][0] == 1


@pytest.mark.asyncio
async def test_without_the_rider_store_writes_nothing_to_the_graph(clean_db):
    res = await _store("plain")
    assert res["result"] == "stored" and "associations" not in res
    for table in ("entities", "entity_aliases", "entity_mentions", "relations"):
        assert (await clean_db.execute_fetchall(f"SELECT COUNT(*) FROM {table}"))[0][0] == 0


@pytest.mark.asyncio
async def test_a_dedup_skipped_store_still_declares_against_the_existing_row(clean_db):
    first = await _store("the same text", None)
    second = await _store("the same text", {"entities": [{"name": "Later"}]})
    assert second["result"] == "skipped" and second["id"] == first["id"], second
    names = await _entities(clean_db)
    assert await _mentions(clean_db, names["Later"]) == {f"mem:{first['id']}"}


@pytest.mark.asyncio
async def test_a_rejected_store_declares_nothing(clean_db):
    res = await _store("", {"entities": [{"name": "Orphan"}]})
    assert res["result"] == "rejected" and "associations" not in res
    assert await _entities(clean_db) == {}


# --------------------------------------------------------------------------
# one entity per normalized name, one owner per alias
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_declarations_that_normalize_alike_are_one_entity(clean_db):
    await _store("first", {"entities": [{"name": "MizEye", "aliases": ["ミズアイ"]}]})
    res = await _store("second", {"entities": [{"name": "ＭＩＺＥＹＥ"}, {"name": "ミズアイ"}],
                                  "relations": [{"subject": " mizeye ", "predicate": "is", "object": "MizEye"}]})
    names = await _entities(clean_db)
    assert list(names) == ["MizEye"], names  # the stored name is the first declared form
    assert [e["created"] for e in res["associations"]["entities"]] == [False, False]
    # Resolving the relation's endpoints registered nothing new either.
    (row,) = await _relations(clean_db)
    assert row[:5] == ("entity", names["MizEye"], "is", "entity", names["MizEye"])


@pytest.mark.asyncio
async def test_an_alias_that_already_names_another_entity_in_the_scope_is_dropped(clean_db):
    await _store("one", {"entities": [{"name": "Kirari", "aliases": ["kr"]}]})
    res = await _store("two", {"entities": [{"name": "Kirari Remover", "aliases": ["kr", "remover"]}]})
    report = res["associations"]
    assert [d["item"] for d in report["dropped"]] == ["entities[0].aliases[0]"]
    assert "another entity" in report["dropped"][0]["reason"]
    names = await _entities(clean_db)
    assert await _aliases(clean_db, names["Kirari"]) == {"kr"}
    assert await _aliases(clean_db, names["Kirari Remover"]) == {"remover"}


@pytest.mark.asyncio
async def test_the_same_alias_can_belong_to_different_agents(clean_db):
    await _store("a", {"entities": [{"name": "Kirari", "aliases": ["kr"]}]}, agent="agent-one")
    res = await _store("b", {"entities": [{"name": "Somebody", "aliases": ["kr"]}]}, agent="agent-two")
    assert res["associations"]["dropped"] == []


@pytest.mark.asyncio
async def test_a_project_declaration_reuses_the_agents_global_entity_and_creates_new_ones_in_the_project(clean_db):
    await _store("global", {"entities": [{"name": "MizEye"}]})
    res = await _store("scoped", {"entities": [{"name": "mizeye"}, {"name": "Local"}]}, project_id="proj")
    entities = res["associations"]["entities"]
    assert [(e["name"], e["created"]) for e in entities] == [("mizeye", False), ("Local", True)]
    rows = await clean_db.execute_fetchall(
        "SELECT name, project_id FROM entities WHERE agent_id = ? ORDER BY id", (AGENT,)
    )
    assert rows == [("MizEye", ""), ("Local", "proj")]


# --------------------------------------------------------------------------
# record endpoints and anchors must be this agent's
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_endpoints_must_exist_in_this_agents_store(clean_db):
    mine = await _store("mine")
    theirs = await _store("theirs", agent="someone-else")
    absent = 999_999
    res = await server.do_declare_associations_boundary(
        AGENT,
        {
            "relations": [
                {"subject": f"mem:{mine['id']}", "predicate": "supersedes", "object": f"mem:{mine['id']}"},
                {"subject": f"mem:{theirs['id']}", "predicate": "supersedes", "object": f"mem:{mine['id']}"},
                {"subject": f"mem:{absent}", "predicate": "supersedes", "object": "Named"},
                {"subject": "Named", "predicate": " ", "object": "Named"},
            ]
        },
    )
    assert res["result"] == "declared"
    assert len(res["relations"]) == 1
    items = [d["item"] for d in res["dropped"]]
    assert items == ["relations[1].subject", "relations[2].subject", "relations[3]"]
    assert "not a record of this agent" in res["dropped"][0]["reason"]
    # The entity in the dropped relation's object was never reached, so nothing was registered for it.
    assert await _entities(clean_db) == {}


@pytest.mark.asyncio
async def test_an_anchor_that_is_not_this_agents_record_is_dropped_and_nothing_is_anchored(clean_db):
    theirs = await _store("theirs", agent="someone-else")
    res = await server.do_declare_associations_boundary(
        AGENT,
        {"entities": [{"name": "Kirari"}], "relations": [{"subject": "Kirari", "predicate": "likes", "object": "tea"}]},
        anchor_ref=f"mem:{theirs['id']}",
    )
    assert res["dropped"][0]["item"] == "anchor_ref"
    names = await _entities(clean_db)
    assert await _mentions(clean_db, names["Kirari"]) == set() and res["mentions"] == 0
    (row,) = await _relations(clean_db)
    assert row[5] == ""


@pytest.mark.asyncio
async def test_declare_associations_anchors_to_an_episode_too(clean_db):
    cur = await clean_db.execute(
        "INSERT INTO episodes (agent_id, summary, keywords) VALUES (?, ?, ?)", (AGENT, "a session", "kw")
    )
    await clean_db.commit()
    res = await server.do_declare_associations_boundary(
        AGENT, {"entities": [{"name": "Kirari"}]}, anchor_ref=f"ep:{cur.lastrowid}"
    )
    names = await _entities(clean_db)
    assert await _mentions(clean_db, names["Kirari"]) == {f"ep:{cur.lastrowid}"} and res["mentions"] == 1


# --------------------------------------------------------------------------
# retraction, bounds, pause
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retract_removes_only_this_agents_relations_and_mentions(clean_db):
    mine = await _store("mine", {"entities": [{"name": "Kirari"}],
                                 "relations": [{"subject": "Kirari", "predicate": "likes", "object": "tea"}]})
    theirs = await _store("theirs", {"entities": [{"name": "Kirari"}],
                                     "relations": [{"subject": "Kirari", "predicate": "likes", "object": "tea"}]},
                          agent="someone-else")
    my_entity = (await _entities(clean_db))["Kirari"]
    their_entity = (await _entities(clean_db, "someone-else"))["Kirari"]
    res = await server.do_declare_associations_boundary(
        AGENT,
        retract={
            "relations": [mine["associations"]["relations"][0], theirs["associations"]["relations"][0], "x"],
            "mentions": [
                {"entity": my_entity, "ref": f"mem:{mine['id']}"},
                {"entity": their_entity, "ref": f"mem:{theirs['id']}"},
                {"entity": "bad"},
            ],
        },
    )
    assert res["retracted"] == {"relations": 1, "mentions": 1}
    assert [d["item"] for d in res["dropped"]] == ["retract.relations[2]", "retract.mentions[2]"]
    assert await _relations(clean_db) == []
    assert len(await _relations(clean_db, "someone-else")) == 1
    assert await _mentions(clean_db, my_entity) == set()
    assert await _mentions(clean_db, their_entity) == {f"mem:{theirs['id']}"}


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [True, False])
async def test_retract_refuses_a_json_boolean_as_an_id(clean_db, flag):
    """bug-447: JSON true arrives as a bool, which Python counts as the int 1 (false
    as 0), so `retract` deleted relation 1 and reported nothing."""
    mine = await _store("mine", {"entities": [{"name": "Kirari"}],
                                 "relations": [{"subject": "Kirari", "predicate": "likes", "object": "tea"}]})
    entity = (await _entities(clean_db))["Kirari"]
    # A clean store numbers from 1, so `true` names a real relation and a real entity.
    assert mine["associations"]["relations"] == [1] and entity == 1
    res = await server.do_declare_associations_boundary(
        AGENT, retract={"relations": [flag], "mentions": [{"entity": flag, "ref": f"mem:{mine['id']}"}]}
    )
    assert res["retracted"] == {"relations": 0, "mentions": 0}
    assert [d["item"] for d in res["dropped"]] == ["retract.relations[0]", "retract.mentions[0]"]
    assert len(await _relations(clean_db)) == 1
    assert await _mentions(clean_db, entity) == {f"mem:{mine['id']}"}


# The tools annotated destructive, as declared today. Pinned so that a change to any
# of them is a decision someone makes on purpose. It records the current
# declarations; it is not a review of every tool left off it.
_DESTRUCTIVE_TOOLS = {
    "check_health", "check_update", "declare_associations", "deep_check",
    "delete_agent_data", "delete_episode", "delete_memory", "export_memories",
    "import_memories", "merge_memories", "migrate_channel_axis",
    # The gateway that reaches the destructive tools the default list leaves out.
    "destructive_ops",
}


def test_declare_associations_is_annotated_destructive():
    """bug-458: `retract` deletes relations and mentions, and hosts decide whether to
    ask for approval from destructiveHint, which said False."""
    tool = next(t for t in server.registry._tools if t.name == "declare_associations")
    assert tool.annotations is not None
    assert tool.annotations.destructiveHint is True
    assert tool.annotations.readOnlyHint is False
    assert {t.name for t in server.registry._tools if t.annotations and t.annotations.destructiveHint} == (
        _DESTRUCTIVE_TOOLS
    )


_GRAPH = {"entities": [{"name": "Kirari"}],
          "relations": [{"subject": "Kirari", "predicate": "likes", "object": "tea"}]}


@pytest.mark.asyncio
async def test_an_anchor_with_leading_zeros_is_stored_as_the_record_it_names(clean_db):
    """bug-449: parse_ref accepts `mem:001`, but the anchor was stored as spelled.
    The delete triggers and the walk build `'mem:' || id`, so the mention and the
    relation's anchor were unreachable and outlived their record."""
    target = await _store("the record")
    assert target["id"] == 1
    await server.do_declare_associations_boundary(AGENT, _GRAPH, anchor_ref="mem:001")
    entity = (await _entities(clean_db))["Kirari"]
    assert await _mentions(clean_db, entity) == {"mem:1"}
    assert [r[5] for r in await _relations(clean_db)] == ["mem:1"]

    # Another spelling of the same record is the same mention and the same relation.
    await server.do_declare_associations_boundary(AGENT, _GRAPH, anchor_ref="mem:01")
    assert await _mentions(clean_db, entity) == {"mem:1"}
    assert len(await _relations(clean_db)) == 1

    await clean_db.execute("DELETE FROM memories WHERE id = ?", (target["id"],))
    await clean_db.commit()
    assert await _mentions(clean_db, entity) == set()
    assert await _relations(clean_db) == []


@pytest.mark.asyncio
async def test_retract_finds_a_mention_by_any_spelling_of_its_ref(clean_db):
    target = await _store("the record", _GRAPH)
    entity = (await _entities(clean_db))["Kirari"]
    assert await _mentions(clean_db, entity) == {f"mem:{target['id']}"}
    res = await server.do_declare_associations_boundary(
        AGENT, retract={"mentions": [{"entity": entity, "ref": f"mem:00{target['id']}"}]}
    )
    assert res["retracted"]["mentions"] == 1
    assert await _mentions(clean_db, entity) == set()


@pytest.mark.asyncio
async def test_a_call_is_bounded_and_says_where_it_cut(clean_db):
    many = [{"name": f"E{i}"} for i in range(associations.MAX_ITEMS + 2)]
    res = await server.do_declare_associations_boundary(AGENT, {"entities": many})
    assert len(res["entities"]) == associations.MAX_ITEMS
    # bug-973: the excess of a list is counted in one entry that names the list.
    assert res["dropped"] == [
        {"item": "entities", "reason": f"2 beyond the {associations.MAX_ITEMS}-item bound"}
    ], res["dropped"]


@pytest.mark.asyncio
async def test_a_paused_session_declares_nothing(clean_db):
    session.pause_for("declare-pause", True, 60)
    try:
        res = await server.do_declare_associations_boundary(
            AGENT, {"entities": [{"name": "Kirari"}]}, session_key="declare-pause"
        )
    finally:
        session.reset_pauses_for_tests()
    assert res["result"] == "skipped" and res["persisted"] is False, res
    assert await _entities(clean_db) == {}


# --------------------------------------------------------------------------
# through the registered handler — the path an MCP client takes
# --------------------------------------------------------------------------
#
# The MCP argument validator hands an omitted object argument over as {}, not
# None. The boundary functions default to None, so a test that calls them
# directly never sees what a client sends; these go through the handler.


@pytest.mark.asyncio
async def test_a_store_without_associations_declares_nothing_and_says_nothing(clean_db):
    out = await server.registry._handlers["store"]({"agent_id": AGENT, "message": {"content": "plain memory"}})
    assert out["result"] == "stored"
    assert "associations" not in out, out
    assert await _entities(clean_db) == {}


@pytest.mark.asyncio
async def test_a_store_with_associations_still_declares_through_the_handler(clean_db):
    out = await server.registry._handlers["store"](
        {"agent_id": AGENT, "message": {"content": "mizeye note"},
         "associations": {"entities": [{"name": "MizEye"}]}}
    )
    assert out["associations"]["entities"][0]["name"] == "MizEye"
    assert set(await _entities(clean_db)) == {"MizEye"}


@pytest.mark.asyncio
async def test_declare_associations_without_retract_reports_no_retraction(clean_db):
    out = await server.registry._handlers["declare_associations"](
        {"agent_id": AGENT, "associations": {"entities": [{"name": "MizEye"}]}}
    )
    assert out["result"] == "declared" and "retracted" not in out, out
    empty = await server.registry._handlers["declare_associations"]({"agent_id": AGENT})
    assert empty["entities"] == [] and "retracted" not in empty, empty


@pytest.mark.asyncio
async def test_declare_associations_without_associations_runs_no_declaration(clean_db, monkeypatch):
    """The response of an empty declaration equals the absent one, so it is the call that is pinned.

    An omitted `associations` arrives as {} through the handler. Declaring {} returns the
    same empty lists as not declaring, which is why only a count of the calls can tell
    them apart: the empty declaration is a write transaction that declares nothing.
    """
    calls: list[dict] = []
    real = associations.declare

    async def counting(agent_id, declared, **kwargs):
        calls.append(declared)
        return await real(agent_id, declared, **kwargs)

    monkeypatch.setattr(associations, "declare", counting)
    await server.registry._handlers["declare_associations"](
        {"agent_id": AGENT, "retract": {"relations": []}}
    )
    assert calls == [], f"an omitted associations object still ran a declaration: {calls}"
    await server.registry._handlers["declare_associations"](
        {"agent_id": AGENT, "associations": {"entities": [{"name": "MizEye"}]}}
    )
    assert len(calls) == 1, "the counter did not see a real declaration, so the check above proves nothing"


# --- the tool boundary (bug-475, bug-489) ------------------------------------------


async def _call(name: str, arguments: dict):
    from mcp import types

    handler = server.registry.server.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name=name, arguments=arguments),
    )
    return (await handler(request)).root


@pytest.mark.asyncio
@pytest.mark.parametrize("retract", [[1, 2], "relations", 5])
async def test_a_retract_that_is_not_an_object_is_refused_at_the_boundary(clean_db, retract):
    """bug-475: the report of a malformed retract is the boundary's refusal. The
    handler never sees one -- and would not report it if it did, because the argument
    reader turns a non-object into {} -- so this holds only while the schema says
    `type: object`."""
    result = await _call("declare_associations", {"agent_id": AGENT, "retract": retract})
    assert result.isError is True
    assert result.content[0].text.startswith("Input validation error"), result.content[0].text


def _tool(name: str):
    return next(t for t in server.registry._tools if t.name == name)


def test_declare_associations_describes_its_own_object():
    """bug-489: the property carried store's sentences -- the stored memory, and drops
    reported in associations.dropped -- to a tool whose drops are top-level."""
    declared = _tool("declare_associations").inputSchema["properties"]["associations"]["description"]
    stored = _tool("store").inputSchema["properties"]["associations"]["description"]
    assert "associations.dropped" in stored and "memory is stored" in stored
    assert "associations.dropped" not in declared and "stored" not in declared
    assert "`dropped`" in declared


def test_declare_associations_does_not_restate_the_nested_descriptions():
    """bug-489: the normalization and alias rules are carried by the nested property
    descriptions, which are sent with the tool; the description repeated them."""
    tool = _tool("declare_associations")
    entities = tool.inputSchema["properties"]["associations"]["properties"]["entities"]
    assert "normalization (NFKC" in entities["description"]
    assert "normalization (NFKC" not in tool.description
    assert "second claim on it is dropped" not in tool.description
