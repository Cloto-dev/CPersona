"""Associations: traverse lists a relation's anchor only when the call could read
the anchored record.

bug-920: traverse returned a relation's anchor_ref without the readability
filter its mention refs go through, so a source-, project- or channel-scoped
call could list the ref of a record that the same call could not read.
"""

import pytest
import pytest_asyncio

from cpersona import associations, session
from cpersona import memory_handlers as M
from cpersona.database import get_db

AGENT = "u03-assoc"
TABLES = ("memories", "episodes", "profiles", "pending_memory_tasks", "entities",
          "entity_aliases", "entity_mentions", "relations")


@pytest_asyncio.fixture(autouse=True)
async def db():
    session.reset_pauses_for_tests()
    conn = await get_db()
    for table in TABLES:
        await conn.execute(f"DELETE FROM {table}")
    await conn.commit()
    yield conn
    session.reset_pauses_for_tests()


# ---- bug-920 ------------------------------------------------------------------------

async def _mem(content: str, source: str = "u-main", **kw) -> str:
    out = await M.do_store(AGENT, {"content": content, "source": {"type": "User", "id": source, "name": source}}, **kw)
    assert out["result"] == "stored", out
    return f"mem:{out['id']}"


async def _relate_on(anchor: str, subject: str, obj: str, **kw) -> int:
    report = await associations.declare(
        AGENT, {"relations": [{"subject": subject, "predicate": "knows", "object": obj}]},
        anchor_ref=anchor, **kw)
    assert not report["dropped"], report
    return report["relations"][0]


def _anchors(out: dict) -> dict[int, str | None]:
    return {r["id"]: r.get("anchor_ref") for r in out["relations"]}


@pytest.mark.asyncio
async def test_bug_920_anchor_from_another_source_is_not_listed():
    theirs = await _mem("alice and bob met", source="u-111")
    rel = await _relate_on(theirs, "Alice", "Bob")

    other = await associations.traverse(AGENT, "Alice", source_id="u-222")
    # The relation itself stays; only the ref of the unreadable record goes.
    assert rel in _anchors(other), other
    assert _anchors(other)[rel] is None, f"listed a record of another source: {other}"
    assert "mentions" not in {e["name"]: e for e in other["entities"]}["Alice"]

    own = await associations.traverse(AGENT, "Alice", source_id="u-111")
    assert _anchors(own)[rel] == theirs, own
    unfiltered = await associations.traverse(AGENT, "Alice")
    assert _anchors(unfiltered)[rel] == theirs, unfiltered


@pytest.mark.asyncio
async def test_bug_920_anchor_in_another_project_is_not_listed():
    in_q = await _mem("carol bought the shop", project_id="Q")
    in_p = await _mem("carol sold it again", project_id="P")
    rel_q = await _relate_on(in_q, "Carol", "Dave", project_id="P")
    rel_p = await _relate_on(in_p, "Carol", "Erin", project_id="P")

    out = await associations.traverse(AGENT, "Carol", project_id="P")
    assert _anchors(out) == {rel_q: None, rel_p: in_p}, out
    in_q_view = await associations.traverse(AGENT, "Carol")
    assert _anchors(in_q_view) == {rel_q: in_q, rel_p: in_p}, in_q_view


@pytest.mark.asyncio
async def test_bug_920_anchor_in_another_channel_is_not_listed():
    in_y = await _mem("frank met gina", channel="y")
    rel = await _relate_on(in_y, "Frank", "Gina", channel="x")

    out = await associations.traverse(AGENT, "Frank", channel="x")
    assert _anchors(out) == {rel: None}, out
    whole = await associations.traverse(AGENT, "Frank")
    assert _anchors(whole) == {rel: in_y}, whole


@pytest.mark.asyncio
async def test_bug_920_episode_anchor_follows_the_episode_rule():
    """An episode is readable only without a source filter, or with a channel (as recall)."""
    out = await M.do_archive_episode(AGENT, [{"role": "user", "content": "planning"}],
                                     summary="hana planning", keywords="", channel="c")
    ep = f"ep:{out['episode_id']}"
    rel = await _relate_on(ep, "Hana", "Ivan", channel="c")

    by_source = await associations.traverse(AGENT, "Hana", source_id="u-main")
    assert _anchors(by_source) == {rel: None}, by_source
    with_channel = await associations.traverse(AGENT, "Hana", source_id="u-main", channel="c")
    assert _anchors(with_channel) == {rel: ep}, with_channel
    whole = await associations.traverse(AGENT, "Hana")
    assert _anchors(whole) == {rel: ep}, whole
