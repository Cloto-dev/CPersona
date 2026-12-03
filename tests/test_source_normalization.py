"""Source-contract normalization (2.5.2).

Three surfaces move together on the canonical ``source = {type,id,name}``
contract:

1. ``normalize_source`` (utils) — the pure mapping table shared by the write
   path and the health-check fixer. Unit tests below pin every branch it
   commits to (canonical fast-path, case-insensitive vocabulary, Rust serde
   externally-tagged shape, bare-string shorthand, and the deliberate
   *unmapped* verdict for shapes we don't understand).
2. ``do_store`` — the write seam MUST call the normalizer before ``json.dumps``
   so newly-written rows land canonical. Unknown shapes are stored verbatim so
   ``check_invalid_source_type`` still surfaces them for human review.
3. ``check_invalid_source_type(fix=True)`` — replaces the pre-2.5.2 blanket
   overwrite that stamped every offending row with an anonymous
   ``{"type":"User","id":"","name":""}`` sentinel (lossy: destroyed attribution
   wholesale). The mapping-based fixer rewrites only rows we recognise,
   preserves id / name from the legacy shape, and returns residual
   ``mapped`` / ``unmapped`` counts.
"""

import json
import types

import pytest
import pytest_asyncio

from cpersona import session
from cpersona import checks, maintenance_handlers, memory_handlers
from cpersona.database import get_db
from cpersona.utils import normalize_source


# ---------------------------------------------------------------------------
# unit: normalize_source
# ---------------------------------------------------------------------------


class TestNormalizeSourceUnit:
    """Every branch of the mapping table lives here.

    The invariant: ``mapped=False`` MUST leave the input identical (``is``
    identity for dicts / str, so a caller can persist it verbatim without
    fabricating anything).
    """

    # (1) already canonical — the 2.5.x fast path
    def test_canonical_user_untouched(self):
        src = {"type": "User", "id": "u1", "name": "Alice"}
        out, mapped = normalize_source(src)
        assert mapped is False
        assert out is src

    def test_canonical_agent_untouched(self):
        src = {"type": "Agent", "id": "a1", "name": "Bot"}
        out, mapped = normalize_source(src)
        assert mapped is False
        assert out is src

    def test_canonical_system_untouched(self):
        src = {"type": "System", "id": "profile", "name": ""}
        out, mapped = normalize_source(src)
        assert mapped is False
        assert out is src

    # (2) case-insensitive vocabulary variants
    def test_lowercase_user_maps_and_preserves_id_name(self):
        out, mapped = normalize_source({"type": "user", "id": "u1", "name": "Alice"})
        assert mapped is True
        # id / name MUST survive — the blanket-User fixer was lossy here.
        assert out == {"type": "User", "id": "u1", "name": "Alice"}

    def test_lowercase_agent_maps(self):
        out, mapped = normalize_source({"type": "agent", "id": "a"})
        assert mapped is True and out["type"] == "Agent" and out["id"] == "a"

    def test_lowercase_system_maps(self):
        out, mapped = normalize_source({"type": "system"})
        assert mapped is True and out["type"] == "System"

    def test_assistant_folds_to_agent(self):
        # The enum stays 3-valued; Assistant does not become a fourth type
        # (marketplace / ClotoCore serde alignment).
        out, mapped = normalize_source({"type": "assistant", "id": "sonnet"})
        assert mapped is True
        assert out == {"type": "Agent", "id": "sonnet"}

    def test_ai_folds_to_agent(self):
        out, mapped = normalize_source({"type": "ai", "name": "gpt"})
        assert mapped is True and out["type"] == "Agent" and out["name"] == "gpt"

    def test_session_folds_to_system(self):
        out, mapped = normalize_source({"type": "session", "id": "sess1"})
        assert mapped is True and out["type"] == "System" and out["id"] == "sess1"

    def test_unknown_vocabulary_untouched(self):
        # 'migration' etc. — we won't guess a discriminator.
        src = {"type": "migration", "id": "m1"}
        out, mapped = normalize_source(src)
        assert mapped is False and out is src

    # (3) Rust serde externally-tagged dict
    def test_serde_user_string_inner(self):
        # {"User": "u1"} — ClotoCore's historical wire shape.
        out, mapped = normalize_source({"User": "u1"})
        assert mapped is True
        assert out == {"type": "User", "id": "u1", "name": "u1"}

    def test_serde_system_string_inner(self):
        # System has always carried a bare label like 'profile' / 'episode'.
        out, mapped = normalize_source({"System": "episode"})
        assert mapped is True
        assert out == {"type": "System", "id": "episode", "name": ""}

    def test_serde_agent_dict_inner(self):
        out, mapped = normalize_source({"Agent": {"id": "a1", "name": "Bot"}})
        assert mapped is True
        assert out["type"] == "Agent" and out["id"] == "a1" and out["name"] == "Bot"

    def test_serde_two_key_dict_not_matched(self):
        # Only single-key externally-tagged dicts are the serde shape.
        src = {"User": "u1", "extra": 1}
        out, mapped = normalize_source(src)
        assert mapped is False and out is src

    # (4) bare-string sources
    def test_bare_string_user_maps(self):
        out, mapped = normalize_source("user")
        assert mapped is True
        assert out == {"type": "User", "id": "", "name": ""}

    def test_bare_string_assistant_folds_to_agent(self):
        out, mapped = normalize_source("Assistant")
        assert mapped is True and out["type"] == "Agent"

    def test_bare_string_ai_folds_to_agent(self):
        out, mapped = normalize_source("AI")
        assert mapped is True and out["type"] == "Agent"

    def test_bare_string_unknown_untouched(self):
        # 'claude-code' / arbitrary agent-ids stay for the human-reviewed
        # migration path (1a) — never guessed at.
        out, mapped = normalize_source("claude-code")
        assert mapped is False and out == "claude-code"

    # (5) unmapped fallthroughs
    def test_empty_dict_untouched(self):
        src = {}
        out, mapped = normalize_source(src)
        assert mapped is False and out is src

    def test_dict_without_type_key_untouched(self):
        src = {"id": "u1", "name": "Alice"}
        out, mapped = normalize_source(src)
        assert mapped is False and out is src

    def test_none_untouched(self):
        out, mapped = normalize_source(None)
        assert mapped is False and out is None


# ---------------------------------------------------------------------------
# integration: write path (do_store) applies the normalizer before persist
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def clean_db():
    """Truncate + sequence reset — same shape as the other 2.5.2 fixtures."""
    session.reset_pauses_for_tests()
    db = await get_db()
    for table in ("memories", "episodes", "profiles", "pending_memory_tasks"):
        await db.execute(f"DELETE FROM {table}")
    await db.execute(
        "DELETE FROM sqlite_sequence WHERE name IN "
        "('memories','episodes','profiles','pending_memory_tasks')"
    )
    await db.commit()
    return db


@pytest.mark.asyncio
async def test_store_normalizes_lowercase_type_word(clean_db):
    """A ``{"type":"user"}`` write MUST land canonical. This was a bug: the
    write path json.dumps'd whatever the caller passed with zero validation,
    which is how ~75 % of production rows drifted."""
    db = clean_db
    res = await memory_handlers.do_store(
        "a1",
        {"content": "lowercase-type row", "source": {"type": "user", "id": "u1", "name": "Alice"}},
    )
    assert res["result"] == "stored", res
    row = await db.execute_fetchall("SELECT source FROM memories WHERE id = ?", (res["id"],))
    parsed = json.loads(row[0][0])
    # Discriminator canonicalised, id / name preserved (would be destroyed by
    # the pre-2.5.2 blanket-User fixer even if it caught this row later).
    assert parsed == {"type": "User", "id": "u1", "name": "Alice"}


@pytest.mark.asyncio
async def test_store_normalizes_bare_string_assistant(clean_db):
    """A bare-string ``"assistant"`` source folds to Agent (the enum stays
    3-valued), with empty id / name because the shorthand carries neither."""
    db = clean_db
    res = await memory_handlers.do_store(
        "a1", {"content": "bare assistant row", "source": "assistant"}
    )
    assert res["result"] == "stored", res
    row = await db.execute_fetchall("SELECT source FROM memories WHERE id = ?", (res["id"],))
    assert json.loads(row[0][0]) == {"type": "Agent", "id": "", "name": ""}


@pytest.mark.asyncio
async def test_store_leaves_unknown_source_verbatim(clean_db):
    """An unknown ``{"type":"migration"}`` shape MUST be stored as-is. Silent
    fabrication of a discriminator would corrupt attribution AND hide the row
    from ``check_invalid_source_type`` — the whole point of item (1) is that
    the health check stays the single detector."""
    db = clean_db
    unknown = {"type": "migration", "id": "m1", "name": "seed"}
    res = await memory_handlers.do_store(
        "a1", {"content": "unknown-type row", "source": unknown}
    )
    assert res["result"] == "stored", res
    row = await db.execute_fetchall("SELECT source FROM memories WHERE id = ?", (res["id"],))
    assert json.loads(row[0][0]) == unknown


# ---------------------------------------------------------------------------
# integration: check_invalid_source_type fix path is mapping-based, not lossy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fix_maps_known_legacy_shapes_preserving_id_and_name(clean_db):
    """The core (1b) regression: the pre-2.5.2 fix path blanket-overwrote
    every offending row to ``{"type":"User","id":"","name":""}``. This test
    seeds legacy shapes, runs fix=True, and asserts that:

    - Each legacy shape lands on its correct canonical discriminator.
    - id / name from the legacy row survive (would be destroyed by the
      blanket-User overwrite — the whole reason we rewrote the fixer).
    - Locked rows and unknown shapes stay byte-identical.
    """
    db = clean_db
    # Insert directly — bypassing do_store — so we can seed shapes the new
    # write path would normalize on the way in. The fixer under test is what
    # we're exercising, not the write path.
    seeds = [
        # id 1: lowercase 'user' with id/name — MUST become User + preserve.
        ('{"type":"user","id":"u1","name":"Alice"}', 0),
        # id 2: assistant → Agent, preserve name.
        ('{"type":"assistant","id":"sonnet","name":"Sonnet"}', 0),
        # id 3: serde externally-tagged System.
        ('{"System":"episode"}', 0),
        # id 4: bare string 'user' (whole source is a JSON string).
        ('"user"', 0),
        # id 5: unknown vocabulary — MUST stay verbatim so the check still fires.
        ('{"type":"migration","id":"m1"}', 0),
        # id 6: locked row with a mappable legacy shape — MUST NOT be touched.
        ('{"type":"user","id":"locked-uid","name":"Do Not Rewrite"}', 1),
    ]
    for idx, (src, locked) in enumerate(seeds, start=1):
        # Distinct content per row so the v12 (agent_id, project_id, channel,
        # content) UNIQUE index doesn't collide two seeds whose truncated
        # source strings happen to prefix-match.
        await db.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp, locked) "
            "VALUES (?, ?, ?, ?, ?)",
            ("fix", f"seed-row-{idx}", src, "2026-07-22T00:00:00+00:00", locked),
        )
    await db.commit()

    # Snapshot the two rows that MUST NOT change (locked + unknown).
    before = {
        row_id: src
        for row_id, src in await db.execute_fetchall(
            "SELECT id, source FROM memories WHERE agent_id = 'fix' ORDER BY id"
        )
    }

    res = await maintenance_handlers.do_check_health(agent_id="fix", fix=True)

    # After fix, run again with fix=False to read the residual issue (bug-059
    # pattern from the surrounding fixers): the fix run's own return is the
    # first-pass finding, and we want the second-pass surface for the count.
    rows = {
        row_id: src
        for row_id, src in await db.execute_fetchall(
            "SELECT id, source FROM memories WHERE agent_id = 'fix' ORDER BY id"
        )
    }

    # id 1: lowercase user → User, preserving id/name.
    assert json.loads(rows[1]) == {"type": "User", "id": "u1", "name": "Alice"}
    # id 2: assistant → Agent, preserving id/name.
    assert json.loads(rows[2]) == {"type": "Agent", "id": "sonnet", "name": "Sonnet"}
    # id 3: serde System → canonical System with the label lifted into id.
    assert json.loads(rows[3]) == {"type": "System", "id": "episode", "name": ""}
    # id 4: bare string "user" → canonical empty-id User (the shorthand carries no id).
    assert json.loads(rows[4]) == {"type": "User", "id": "", "name": ""}
    # id 5: unknown — untouched, still surfaces on the next health check.
    assert rows[5] == before[5]
    # id 6: locked — byte-identical to the seed even though its shape is mappable.
    assert rows[6] == before[6]

    # And the issue dict carries the additive mapped / unmapped counts.
    findings = [
        i for i in res["issues"] if i.get("type") == "invalid_source_type"
    ]
    assert len(findings) >= 1, res["issues"]
    # The first pass ran the fixer; the second pass's finding (bug-059
    # residual re-run) is what do_check_health returns. Either surface MUST
    # carry the additive counters somewhere in the response tree, so search.
    ran = None
    # do_check_health calls the runner twice: once with fix=True (issue dict
    # gets the additive counters), then re-runs fix=False to derive the
    # residual issues in the response. Pull the counters off the fix-time
    # log instead by calling the check directly.
    from cpersona.database import transaction

    async with transaction() as db_tx:
        # Re-insert one mappable row so the fixer has something to count.
        await db_tx.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) "
            "VALUES ('fix2', 'x', '{\"type\":\"user\",\"id\":\"u2\"}', 't')"
        )
        await db_tx.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) "
            "VALUES ('fix2', 'y', '{\"type\":\"migration\"}', 't')"
        )
        ran = await checks.check_invalid_source_type(db_tx, "fix2", fix=True)
    assert ran and ran[0]["type"] == "invalid_source_type"
    assert ran[0]["mapped"] == 1 and ran[0]["unmapped"] == 1, ran

    # Nothing in the fixed corpus lost id/name to a blanket-User sentinel
    # (the (1b) anti-regression: any row landing on empty id AND empty name
    # AND type=User where we had an id to preserve would be the old bug).
    for row_id in (1, 2):
        parsed = json.loads(rows[row_id])
        assert parsed["id"] != "" or parsed["name"] != "", (
            f"row {row_id} lost attribution to a blanket-User overwrite"
        )


@pytest.mark.asyncio
async def test_fix_reports_locked_rows_it_cannot_touch(clean_db):
    """bug-139: ``count`` spans every offending row, but the fixer only sees
    ``locked = 0`` (bug-098 invariant). The additive ``locked`` counter
    reconciles the arithmetic (count == mapped + unmapped + locked) so a
    locked-heavy corpus doesn't read as "found N, processed 0"."""
    from cpersona.database import transaction

    async with transaction() as db_tx:
        # Locked mappable offender — counted, never rewritten.
        await db_tx.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp, locked) "
            "VALUES ('lockfix', 'a', '{\"type\":\"user\",\"id\":\"u1\"}', 't', 1)"
        )
        # Unlocked mappable offender — rewritten by the fixer.
        await db_tx.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) "
            "VALUES ('lockfix', 'b', '{\"type\":\"assistant\"}', 't')"
        )
        ran = await checks.check_invalid_source_type(db_tx, "lockfix", fix=True)

    assert ran and ran[0]["type"] == "invalid_source_type"
    assert ran[0]["count"] == 2, ran
    assert ran[0]["mapped"] == 1
    assert ran[0]["unmapped"] == 0
    assert ran[0]["locked"] == 1
    assert (
        ran[0]["mapped"] + ran[0]["unmapped"] + ran[0]["locked"] == ran[0]["count"]
    )


# ---------------------------------------------------------------------------
# 2.5.2b1: one definition of the enum, three surfaces
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_check_reads_the_shared_enum_not_its_own_literal(clean_db, monkeypatch):
    """The check MUST derive its ``NOT IN`` set from ``CANONICAL_SOURCE_TYPES``.

    Proof by substitution: widen the shared tuple at runtime and a row whose
    type is only canonical under the widened tuple stops being an offender.
    Against the pre-b1 code — which carried its own ``('User', 'Agent',
    'System')`` SQL literal — the row stays flagged, so this test is red
    exactly when the two definitions can drift apart again.
    """
    from cpersona import utils

    db = clean_db
    await db.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp) "
        "VALUES ('enum1', 'ghost row', '{\"type\":\"Ghost\"}', 't')"
    )
    await db.commit()

    flagged = await checks.check_invalid_source_type(db, "enum1", fix=False)
    assert flagged and flagged[0]["count"] == 1, "baseline: Ghost is not canonical"

    monkeypatch.setattr(
        utils, "CANONICAL_SOURCE_TYPES", ("User", "Agent", "System", "Ghost")
    )
    assert await checks.check_invalid_source_type(db, "enum1", fix=False) == []


def _store_source_type_schema():
    from cpersona import server

    # 2.6.6: the described source is the top-level one; message.source is typed only.
    store_tool = next(t for t in server.registry._tools if t.name == "store")
    source_schema = store_tool.inputSchema["properties"]["source"]
    return source_schema["properties"]["type"]


def test_store_schema_publishes_the_shared_vocabulary_without_an_enum():
    """bug-233: the canonical list is published as PROSE, never as an ``enum``.

    The MCP SDK validates every call against ``inputSchema`` before dispatch, so an
    enum of the canonical spellings rejected exactly the legacy producers the adjacent
    sentence promises to fold — the write was lost at the schema instead of normalized,
    with no ``result:'rejected'`` envelope and no row for check_health to migrate later.
    The vocabulary still has to be visible (that is why b1 published it at all), and the
    alias prose is still generated from the mapping the seam applies, so a new alias
    cannot be added without the description following it.
    """
    from cpersona import utils

    type_schema = _store_source_type_schema()
    assert "enum" not in type_schema, (
        "the enum is back — it pre-empts normalize_source and the fold becomes unreachable"
    )
    for canonical in utils.CANONICAL_SOURCE_TYPES:
        assert f"'{canonical}'" in type_schema["description"]
    assert utils.source_type_alias_summary() in type_schema["description"]


def test_store_schema_accepts_the_legacy_shapes_the_seam_folds():
    """bug-233: the published schema must let the documented legacy calls through."""
    jsonschema = pytest.importorskip("jsonschema")
    from cpersona import server

    store_schema = next(t for t in server.registry._tools if t.name == "store").inputSchema
    legacy = {"agent_id": "a", "message": {"content": "hi", "source": {"type": "user", "id": "u1"}}}
    jsonschema.validate(instance=legacy, schema=store_schema)  # raised before the fix
    folded, mapped = normalize_source(legacy["message"]["source"])
    assert mapped and folded["type"] == "User"

    # bug-398: the same gap one level up. This test validated only the
    # lowercase-type dict, so the parent field kept the object-only declaration
    # while the description promised two more shapes — a bare role word and a
    # null — that the seam folds and the boundary refused before dispatch.
    for bare in ("user", "assistant"):
        call = {"agent_id": "a", "message": {"content": "hi", "source": bare}}
        jsonschema.validate(instance=call, schema=store_schema)
        folded, mapped = normalize_source(bare)
        assert mapped and folded["type"] == ("User" if bare == "user" else "Agent"), (bare, folded)

    call = {"agent_id": "a", "message": {"content": "hi", "source": None}}
    jsonschema.validate(instance=call, schema=store_schema)
    # normalize_source leaves a null alone (case 5); the write seam is what
    # persists it as the anonymous {} (memory_handlers.py), which is the shape
    # the description promises and the schema now admits.
    assert normalize_source(None) == (None, False)


def test_alias_summary_tracks_the_mapping_table(monkeypatch):
    """Adding an alias changes the generated sentence — the C26 doc-drift
    class (prose stating a rule the code stopped implementing) cannot recur
    for this surface without the generator itself being bypassed."""
    from cpersona import utils

    baseline = utils.source_type_alias_summary()
    assert "'assistant'" in baseline and "'Agent'" in baseline
    assert "'user'" not in baseline  # case variants are implied, not enumerated

    # Every folded spelling in the live table is named in the sentence. A
    # summary that skips an alias tells callers a legacy spelling is rejected
    # when the write seam actually folds it.
    for alias, canon in utils._TYPE_ALIASES.items():
        if alias != canon.lower():
            assert f"'{alias}'" in baseline, (alias, baseline)

    # Adding an alias to the table must reach the sentence. A summary that is
    # a frozen copy of today's output still contains every substring above,
    # but it keeps describing the old table after the mapping grows.
    monkeypatch.setitem(utils._TYPE_ALIASES, "bot", "Agent")
    grown = utils.source_type_alias_summary()
    assert grown != baseline
    assert "'ai' / 'assistant' / 'bot' are normalized to 'Agent'" in grown, grown

    # Removing an alias must drop it from the sentence too, or the prose keeps
    # promising a fold the seam no longer performs.
    monkeypatch.delitem(utils._TYPE_ALIASES, "session")
    shrunk = utils.source_type_alias_summary()
    assert "'session'" not in shrunk, shrunk
    assert "'System'" not in shrunk, shrunk


# ---------------------------------------------------------------------------
# Audit C24: the 2.5.2 branches that had no regression coverage
#
# Two paths shipped in a1 without a test: the fixer's per-row JSON-parse guard,
# and the serde branch's non-dict / non-str inner value. Both are "leave it
# alone" verdicts, which is exactly the kind of behaviour a later refactor
# silently converts into "fabricate something".
# ---------------------------------------------------------------------------


def test_serde_inner_list_is_left_untouched():
    """A single enum key whose value is neither dict nor str is NOT the serde
    shape we recognise — normalising it would require inventing an id."""
    src = {"Agent": ["a", "b"]}
    out, mapped = normalize_source(src)
    assert mapped is False and out is src


def test_serde_inner_int_is_left_untouched():
    src = {"User": 42}
    out, mapped = normalize_source(src)
    assert mapped is False and out is src


@pytest.mark.asyncio
async def test_fix_counts_unparseable_source_as_unmapped_not_mapped(clean_db, monkeypatch):
    """A row whose source is valid JSON to SQLite but not a JSON *object* the
    mapper understands must land in `unmapped` and stay byte-identical —
    check_invalid_json owns that row, and counting it as mapped would claim a
    repair that never happened."""
    from cpersona.database import transaction

    async with transaction() as db_tx:
        # A JSON number: json_valid() passes, json_extract('$.type') is NULL, so
        # the check selects it — and normalize_source declines it (not dict/str).
        await db_tx.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) "
            "VALUES ('c24', 'numeric source', '17', 't')"
        )
        ran = await checks.check_invalid_source_type(db_tx, "c24", fix=True)

    assert ran and ran[0]["count"] == 1, ran
    assert ran[0]["mapped"] == 0 and ran[0]["unmapped"] == 1, ran
    rows = await clean_db.execute_fetchall(
        "SELECT source FROM memories WHERE agent_id = 'c24'"
    )
    assert rows[0][0] == "17", "an unrecognised source must survive the fixer verbatim"

    # The per-row parse guard itself. SQLite's json_valid() filter means no
    # stored value reaches Python unparseable as a JSONDecodeError (the nesting
    # depth gap raises RecursionError and is tested below), so a decoder that rejects
    # one row stands in for a parser disagreement. The row holds a source the
    # mapper WOULD fold if it were read; a guard that counted the parse
    # failure as a repair reports mapped=1 and overwrites the row with a
    # fabricated value instead of leaving it for check_invalid_json.
    unreadable = '{"type":"user","id":"u-parse"}'
    real_loads = json.loads

    def _loads(raw, *args, **kwargs):
        if raw == unreadable:
            raise json.JSONDecodeError("rejected for this test", raw, 0)
        return real_loads(raw, *args, **kwargs)

    monkeypatch.setattr(
        checks,
        "json",
        types.SimpleNamespace(
            loads=_loads, dumps=json.dumps, JSONDecodeError=json.JSONDecodeError
        ),
    )
    async with transaction() as db_tx:
        await db_tx.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) "
            "VALUES ('c24-parse', 'unreadable source', ?, 't')",
            (unreadable,),
        )
        ran = await checks.check_invalid_source_type(db_tx, "c24-parse", fix=True)

    assert ran and ran[0]["count"] == 1, ran
    assert ran[0]["mapped"] == 0 and ran[0]["unmapped"] == 1, ran
    rows = await clean_db.execute_fetchall(
        "SELECT source FROM memories WHERE agent_id = 'c24-parse'"
    )
    assert rows[0][0] == unreadable, "a source that failed to parse must not be rewritten"


@pytest.mark.asyncio
async def test_deeply_nested_source_is_unmapped_not_a_crashed_check(clean_db, monkeypatch):
    """bug-928: SQLite's json_valid() accepts nesting up to 1000 levels, while
    on Python 3.11 json.loads raises RecursionError (not JSONDecodeError)
    somewhat before that. Such a row passes the check's json_valid(source)
    filter, so the per-row parse must treat the RecursionError like any other
    unparseable source: count the row as unmapped, leave it as it is, and keep
    classifying the rest. Letting it escape turned the whole check into
    check_crashed and hid every other offending row behind it. From Python 3.12
    json.loads reads 1000 levels, so there the parse is made to raise for this
    one value as 3.11's does."""
    from cpersona.database import transaction

    depth = 1000
    deep = '{"a":' * depth + "1" + "}" * depth
    try:
        json.loads(deep)
    except RecursionError:
        pass
    else:
        real = json.loads

        def loads(s, *args, **kwargs):
            if s == deep:
                raise RecursionError("maximum recursion depth exceeded while decoding a JSON object from a unicode string")
            return real(s, *args, **kwargs)

        monkeypatch.setattr(json, "loads", loads)
    with pytest.raises(RecursionError):
        json.loads(deep)
    rows = await clean_db.execute_fetchall("SELECT json_valid(?)", (deep,))
    assert rows[0][0] == 1, "the row must be one SQLite calls valid JSON"

    mappable = '{"type":"user","id":"u-beside-deep"}'
    async with transaction() as db_tx:
        await db_tx.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) "
            "VALUES ('b928', 'deep source', ?, 't')",
            (deep,),
        )
        await db_tx.execute(
            "INSERT INTO memories (agent_id, content, source, timestamp) "
            "VALUES ('b928', 'mappable source', ?, 't')",
            (mappable,),
        )
        dry = await checks.check_invalid_source_type(db_tx, "b928", fix=False)
        assert dry and dry[0]["count"] == 2, dry
        assert dry[0]["repairable"] == 1, dry

        issues, _summary = await checks.run_health_checks(
            db_tx, "b928", False, checks=["invalid_source_type"]
        )
        assert not [i for i in issues if i.get("type") == "check_crashed"], issues
        assert [i["count"] for i in issues if i.get("type") == "invalid_source_type"] == [2], issues

        ran = await checks.check_invalid_source_type(db_tx, "b928", fix=True)

    assert ran and ran[0]["count"] == 2, ran
    assert ran[0]["mapped"] == 1 and ran[0]["unmapped"] == 1, ran
    assert ran[0]["remaining"] == 1, ran
    rows = await clean_db.execute_fetchall(
        "SELECT content, source FROM memories WHERE agent_id = 'b928' ORDER BY id"
    )
    assert rows[0] == ("deep source", deep), "the deep row must be left as it is"
    assert json.loads(rows[1][1]) == {"type": "User", "id": "u-beside-deep"}, rows[1]
