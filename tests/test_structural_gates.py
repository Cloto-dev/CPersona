"""Structural-enforcement gates (2.5.0 stabilization).

These are NOT behavioural tests — they statically analyse the cpersona source with
the ``ast`` module and fail CI when a load-bearing invariant is violated. They exist
because the two most damaging bug classes found in the 2.4.37/2.4.39 audits are
*structural consistency* failures that a plain test never catches: a single writer
that forgets the shared-connection write lock (bug-042/043), or a single agent-scoped
query that forgets its isolation predicate (bug-044/045/047/055/058). One missed call
site is enough; grep is too blunt (SQL spans lines, ``async with`` nests), so the gate
walks the AST.

2.5.0 C-seam: the write-lock gate was tightened into the seam-ownership pair — the
commit/rollback boundary lives only in database.py (connection()/transaction()), and a
transaction() body performs no network I/O (bug-072 class). See Gate 1 / Gate 1b.

Run as part of the normal ``uv run pytest`` CI gate (no ci.yml change needed).

Waiver protocol (seam gates only): a reviewed exception to Gate 1/1b is granted inline
with a ``# seam-waiver: <reason>`` comment on the statement. The isolation gates (2/4)
accept NO waivers as of 2.5.0: a deliberately global operation is spelled
out in code as ``isolation_where(agent_id=None)`` — a typed, greppable decision —
instead of a comment the analyser trusts blindly.
"""

import ast
import importlib.util
import os
import pathlib
import re

PKG = pathlib.Path(__file__).parent.parent / "cpersona"

# Agent-scoped tables: every runtime DML statement touching one of these MUST filter by
# agent_id (the mandatory isolation axis). DDL/schema/index statements are exempt (they
# are structural, not per-agent), as are statements carrying an inline isolation-waiver.
AGENT_SCOPED_TABLES = {"memories", "episodes", "profiles", "pending_memory_tasks"}

def _iter_module_files():
    for p in sorted(PKG.glob("*.py")):
        yield p


def _source_lines(path):
    return path.read_text(encoding="utf-8").splitlines()


def _has_inline_waiver(lines, lineno, marker):
    """A waiver comment may sit on the statement line or the line just above it."""
    for ln in (lineno - 1, lineno - 2):
        if 0 <= ln < len(lines) and marker in lines[ln]:
            return True
    return False


# --------------------------------------------------------------------------------------
# Gate 1 (C-seam, 2.5.0): the commit/rollback boundary lives ONLY in database.py.
#
# Every handler reaches the DB through the two seam CMs — connection() (reads) and
# transaction() (write_lock + commit + auto-rollback). Outside database.py there is
# therefore no legitimate call to .commit()/.rollback(), to the lock accessors, or to
# get_db() itself. This subsumes the old "every commit under write_lock" gate
# (bug-042/043): a handler that cannot commit cannot commit unserialised — and it also
# closes the bug-068 class (a committer without rollback-on-fault) because the only
# commit path rolls back automatically.
# --------------------------------------------------------------------------------------

# Call names whose presence outside database.py bypasses the seam.
_SEAM_OWNER_MODULE = "database.py"
_SEAM_BYPASS_ATTRS = {"commit", "rollback"}
_SEAM_BYPASS_NAMES = {"get_db", "write_lock", "maybe_write_lock"}


def _collect_seam_bypasses(tree):
    """Return 'lineno  detail' strings for seam-bypassing calls in a non-owner module."""
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr in _SEAM_BYPASS_ATTRS:
            out.append(f"{node.lineno}  .{node.func.attr}() outside database.py")
        elif isinstance(node.func, ast.Name) and node.func.id in _SEAM_BYPASS_NAMES:
            out.append(f"{node.lineno}  {node.func.id}() outside database.py")
    return out


def test_db_boundary_owned_by_seam():
    """No .commit()/.rollback()/get_db()/write_lock() outside database.py — all DB access
    goes through connection()/transaction() (the 2.5.0 C-seam). Inline `# seam-waiver:
    <reason>` is the reviewed escape hatch."""
    violations = []
    for path in _iter_module_files():
        if path.name == _SEAM_OWNER_MODULE:
            continue
        lines = _source_lines(path)
        tree = ast.parse("\n".join(lines), filename=str(path))
        for hit in _collect_seam_bypasses(tree):
            lineno = int(hit.split()[0])
            if _has_inline_waiver(lines, lineno, "seam-waiver"):
                continue
            violations.append(f"{path.name}:{hit}")
    assert not violations, (
        "DB-seam bypass — the commit/rollback boundary is owned by database.py "
        "(connection()/transaction(), bug-042/043/068 classes). Route the access through "
        "the seam CMs, or add a `# seam-waiver: <reason>` for a reviewed exception:\n  "
        + "\n  ".join(violations)
    )


# --------------------------------------------------------------------------------------
# Gate 1b (C-seam, 2.5.0): a transaction() body performs no network I/O (bug-072 class).
#
# transaction() holds the shared write lock; an embedding HTTP round-trip inside it
# stalls every other writer for the full network timeout. The seam makes the scope
# explicit, so the gate is a simple lexical check over each `async with transaction()`
# body: no reference to the embedding client, the embed() entry point, or httpx.
# (The behavioural twin, test_check_health_never_embeds_under_write_lock below, proves
# the same invariant end-to-end for the check registry, whose calls this static walk
# cannot follow.)
# --------------------------------------------------------------------------------------

_NETWORK_IDENTIFIERS = {"embed", "_embedding_client", "httpx", "_client"}


def _holds_transaction(node):
    """True if an `async with` item opens transaction() — directly or via the
    conditional-seam idiom `(transaction() if write else connection())`."""
    if not isinstance(node, ast.AsyncWith):
        return False
    for item in node.items:
        for n in ast.walk(item.context_expr):
            if isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Name) and n.func.id == "transaction")
                # 2.5.0b1 audit: module-prefixed calls (database.transaction())
                # are ast.Attribute — a Name-only match silently ungated them.
                or (isinstance(n.func, ast.Attribute) and n.func.attr == "transaction")
            ):
                return True
    return False


def _collect_network_in_transaction(tree):
    """Return 'lineno  identifier' strings for network-flavoured identifiers referenced
    inside a transaction()-holding `async with` body."""
    out = []

    def scan_body(node):
        for n in ast.walk(node):
            ident = None
            if isinstance(n, ast.Name) and n.id in _NETWORK_IDENTIFIERS:
                ident = n.id
            elif isinstance(n, ast.Attribute) and n.attr in _NETWORK_IDENTIFIERS:
                ident = n.attr
            if ident is not None:
                out.append(f"{n.lineno}  {ident} inside transaction()")

    for node in ast.walk(tree):
        if _holds_transaction(node):
            for stmt in node.body:
                scan_body(stmt)
    return out


def test_no_network_io_inside_transaction():
    """A transaction() body must not reference the embedding client / httpx (bug-072
    class: network I/O under the shared write lock stalls every writer). Pre-compute
    embeddings before entering the seam; inline `# seam-waiver: <reason>` for a
    reviewed exception."""
    violations = []
    for path in _iter_module_files():
        lines = _source_lines(path)
        tree = ast.parse("\n".join(lines), filename=str(path))
        for hit in _collect_network_in_transaction(tree):
            lineno = int(hit.split()[0])
            if _has_inline_waiver(lines, lineno, "seam-waiver"):
                continue
            violations.append(f"{path.name}:{hit}")
    assert not violations, (
        "Network I/O inside a transaction() body (bug-072 class — the shared write lock "
        "is held across the round-trip). Move the embed/HTTP work before the seam entry, "
        "or add a `# seam-waiver: <reason>`:\n  " + "\n  ".join(violations)
    )


# --------------------------------------------------------------------------------------
# Gate 2: every runtime DML on an agent-scoped table filters by agent_id (isolation).
# --------------------------------------------------------------------------------------

def _static_sql_repr(node):
    """Best-effort static reconstruction of a string expression, so f-strings and
    `"a" + "b"` concatenations are analysed too (most isolation-sensitive queries are
    f-strings like `f"... WHERE agent_id = ?{clause}"`). Dynamic parts become a `{?}`
    placeholder — if the agent_id predicate lives only inside a dynamic fragment the
    gate cannot see it and (correctly) demands a waiver or the shared helper."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else ""
    if isinstance(node, ast.JoinedStr):  # f-string
        out = []
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                out.append(part.value)
            else:
                out.append("{?}")
        return "".join(out)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _static_sql_repr(node.left) + _static_sql_repr(node.right)
    return ""


def _sql_string_constants(tree):
    """Yield (lineno, sql_text) for every string/f-string/concat expression that looks
    like SQL. Only top-level string expressions are yielded (not their inner Constant
    children) so an f-string is analysed as one reconstructed statement."""
    seen_children = set()

    def mark_children(n):
        for c in ast.iter_child_nodes(n):
            seen_children.add(id(c))
            mark_children(c)

    for node in ast.walk(tree):
        if id(node) in seen_children:
            continue
        if isinstance(node, (ast.JoinedStr, ast.BinOp)) or (
            isinstance(node, ast.Constant) and isinstance(node.value, str)
        ):
            v = _static_sql_repr(node)
            if v and any(kw in v.upper() for kw in ("SELECT ", "UPDATE ", "DELETE ", "INSERT ")):
                mark_children(node)
                yield node.lineno, v, node


# 2.5.0: a dynamically-assembled isolation predicate is accepted ONLY when it
# demonstrably comes from cpersona.isolation.isolation_where(). Two conditions, both
# required: (a) the f-string embeds an IsolationFilter accessor — an attribute named
# clause / and_clause / where — and (b) the enclosing function actually calls
# isolation_where(). This replaces the pre-2.5.0 variable-NAME heuristic
# (agent/clause/scope), whose documented hole — any fragment *named* `clause` passed,
# whatever it contained — is now a teeth-tested violation.
_ISO_FRAGMENT_ATTRS = {"clause", "and_clause", "where"}


def _isolation_call_spans(tree):
    """(lineno, end_lineno) spans of every function whose body calls isolation_where()
    OR declares an `iso` parameter (bug-120: a shared worker like _reembed_null_rows
    receives the IsolationFilter built by its gate-checked callers — the conduit
    parameter is the documented way to thread the helper through)."""
    spans = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        calls_helper = any(
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "isolation_where"
            for n in ast.walk(node)
        )
        takes_iso_param = any(
            a.arg == "iso" for a in node.args.args + node.args.kwonlyargs + node.args.posonlyargs
        )
        if calls_helper or takes_iso_param:
            spans.append((node.lineno, node.end_lineno))
    return spans


def _has_helper_fragment(node):
    """True if the string expression embeds an IsolationFilter accessor
    (``{iso.where}`` / ``{iso.and_clause}`` / ``{iso.clause}``)."""
    for n in ast.walk(node):
        if isinstance(n, ast.FormattedValue):
            for a in ast.walk(n.value):
                if isinstance(a, ast.Attribute) and a.attr in _ISO_FRAGMENT_ATTRS:
                    return True
    return False


def _uses_isolation_helper(node, spans):
    """True if the SQL expression embeds a helper fragment AND sits inside a function
    that calls isolation_where() — the accessor must be fed by the real helper, not a
    like-named attribute on some other object."""
    return _has_helper_fragment(node) and any(a <= node.lineno <= b for a, b in spans)


def _is_id_keyed(sql_upper):
    """True if the statement selects/mutates by primary key (`WHERE id = ?`, `id IN (`).
    The id was obtained from a prior agent-scoped read, so operating by it is
    provenance-safe (the row identity is already pinned)."""
    import re

    return bool(re.search(r"\bID\s*=\s*\?", sql_upper) or re.search(r"\bID\s+IN\s*\(", sql_upper))


def _dml_targets_agent_scoped(sql_upper):
    """Return the set of agent-scoped tables this statement performs DML against
    (SELECT ... FROM t / UPDATE t / DELETE FROM t / INSERT INTO t). Excludes pure DDL.

    bug-120 (C04): an interpolated table target (`f"DELETE FROM {table}"` reconstructs
    as `FROM {?}`) is returned as the pseudo-target '<interpolated>' — the analyser
    cannot prove it is NOT an agent-scoped table, so the statement must satisfy the
    same scoping rules instead of being silently skipped."""
    import re

    hit = set()
    for t in AGENT_SCOPED_TABLES:
        tu = t.upper()  # sql_upper is upper-cased; the table token must be too.
        # Match the table as a DML target, not as a substring (…_fts, comments).
        patterns = [
            rf"\bFROM\s+{tu}\b",
            rf"\bUPDATE\s+{tu}\b",
            rf"\bINTO\s+{tu}\b",
        ]
        if any(re.search(p, sql_upper) for p in patterns):
            hit.add(t)
    if re.search(r"\b(FROM|UPDATE|INTO)\s+\{\?\}", sql_upper):
        hit.add("<interpolated>")
    return hit


def _strip_sql_comments(sql):
    """Remove SQL line (`-- …`) and block (`/* … */`) comments so a commented
    `agent_id` can no longer satisfy the scoping check (bug-120 / C03)."""
    import re

    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    return re.sub(r"--[^\n]*", " ", sql)


def _where_scoped_by_agent_id(where_text):
    """True when the WHERE clause carries a real agent_id *conjunct* (bug-120 / C03):

    - the mention must be a comparison predicate (`AGENT_ID = …` / `AGENT_ID IN (…)`),
      not a bare substring (`OR agent_id IS NULL`, an unrelated column, a comment);
    - the clause must not contain a paren-depth-0 OR — a top-level disjunction voids
      conjunctive scoping (`WHERE agent_id = ? OR locked = 0` is unscoped for half its
      rows). Depth-limited on purpose: a lexical gate, not a SQL parser.
    """
    import re

    depth = 0
    depth0_chars = []
    for ch in where_text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            depth0_chars.append(ch)
    if re.search(r"\bOR\b", "".join(depth0_chars)):
        return False
    return bool(re.search(r"\bAGENT_ID\s*(=|IN\s*\()", where_text))


def _agent_dml_violations(tree):
    """Return 'lineno  detail' strings for agent-scoped DML that carries neither a
    visible agent_id predicate nor an isolation_where()-derived fragment.

    A statement is considered scoped (not a violation) when any of these hold:
      1. the static SQL text contains `agent_id` (predicate visible to the analyser);
      2. it is id-keyed (`WHERE id = ?` / `id IN (`) — provenance-safe, the id came from a
         prior agent-scoped read;
      3. it embeds an IsolationFilter accessor AND its enclosing function calls
         isolation_where() — the predicate (or the typed decision to omit it,
         `agent_id=None`) comes from the single helper.
    There is NO waiver escape (2.5.0): the residual fails the gate.
    """
    import re

    spans = _isolation_call_spans(tree)
    out = []
    for lineno, sql, node in _sql_string_constants(tree):
        up = _strip_sql_comments(sql).upper()  # bug-120: a commented agent_id is not scoping
        # Skip pure DDL / index / trigger / pragma statements.
        if re.search(r"\b(CREATE|DROP|ALTER|PRAGMA|REINDEX)\b", up):
            continue
        # Skip FTS5 self-referencing control commands (`INSERT INTO fts(fts)
        # VALUES('rebuild'/'integrity-check')`) — index maintenance, not row DML.
        if re.search(r"\bINTO\s+(\{\?\}|\w+)\s*\(\s*\1\s*[,)]", up):
            continue
        targets = _dml_targets_agent_scoped(up)
        if not targets:
            continue
        # (1) static predicate visible — 2.5.0b1 audit + bug-120 (C03): for
        # UPDATE/DELETE/SELECT the agent_id must be a real WHERE *conjunct*
        # (comparison predicate, no top-level OR), so `OR agent_id IS NULL`,
        # comments, and unrelated mentions no longer clear an unscoped
        # statement. INSERTs have no WHERE: agent_id in the column list IS
        # the scoping there.
        if up.lstrip().startswith("INSERT"):
            if re.search(r"\bAGENT_ID\b", up):
                continue
        else:
            where_idx = up.find("WHERE")
            if where_idx >= 0 and _where_scoped_by_agent_id(up[where_idx + len("WHERE"):]):
                continue
        if _is_id_keyed(up):                       # (2) provenance-safe by primary key
            continue
        if _uses_isolation_helper(node, spans):    # (3) predicate from isolation_where()
            continue
        out.append(f"{lineno}  DML on {sorted(targets)} without agent_id")
    return out


def test_agent_scoped_dml_carries_agent_id():
    """Any SELECT/UPDATE/DELETE/INSERT whose target is memories/episodes/profiles/
    pending_memory_tasks must reference agent_id (the mandatory isolation axis) — either
    statically, by primary key, or through isolation_where(). Guards against the
    missing-predicate class (bug-044/045/047/055/058)."""
    violations = []
    for path in _iter_module_files():
        # database.py is schema/migration/DDL + deliberate cross-agent maintenance.
        # isolation.py is the helper itself (it holds fragments, not statements).
        if path.name in ("database.py", "isolation.py"):
            continue
        lines = _source_lines(path)
        tree = ast.parse("\n".join(lines), filename=str(path))
        for hit in _agent_dml_violations(tree):
            violations.append(f"{path.name}:{hit}")
    assert not violations, (
        "Agent-scoped DML missing the agent_id isolation predicate (bug-044/045/047/055/"
        "058 class). Add agent_id to the WHERE, or build the predicate with "
        "isolation_where() — a deliberate global scan is spelled isolation_where("
        "agent_id=None); comment waivers are not accepted:\n  " + "\n  ".join(violations)
    )


# --------------------------------------------------------------------------------------
# Gate 3 (dynamic): check_health(fix=True) must never perform embedding network I/O
# while holding the shared write lock (bug-072/083 class).
# --------------------------------------------------------------------------------------

# The round-3 audit found that the bug-072 fix (prefetch outside the lock) left three
# in-lock embed paths open: the dimension-probe embed, the reembed live-fallback on a
# cache miss, and rows NULLed DURING the locked run (dimension mismatch / content
# rewrites) that prefetch could not have covered. A static gate cannot see this class —
# the embed call sites live in helpers reached through the check registry — so this gate
# is BEHAVIOURAL: it drives the real do_check_health(fix=True) through a DB state that
# exercises every embed path, with a client that records whether the lock was held at
# embed time.


import pytest  # noqa: E402  (kept close to the dynamic gate that needs it)


@pytest.mark.asyncio
async def test_check_health_never_embeds_under_write_lock():
    from conftest import FakeEmbeddingClient, fake_embed_one
    from cpersona import database, maintenance_handlers, session, vector
    from cpersona.database import get_db

    session.reset_pauses_for_tests()
    db = await get_db()
    for table in ("memories", "episodes", "profiles", "pending_memory_tasks"):
        await db.execute(f"DELETE FROM {table}")

    embeds_under_lock: list[str] = []

    class LockAwareClient(FakeEmbeddingClient):
        async def embed(self, texts):
            if database._write_lock.locked():
                embeds_under_lock.extend(texts)
            return [fake_embed_one(t) for t in texts]

    old_client = vector._embedding_client
    vector._embedding_client = LockAwareClient()
    try:
        # (a) a pre-existing NULL row — the round-1 prefetch path.
        await db.execute(
            "INSERT INTO memories (agent_id, content, timestamp) VALUES ('gate', 'plain null row', '')"
        )
        # (b) a dimension-mismatched blob — NULLed by check_embedding_dimension DURING
        # the locked run; absent from prefetch by construction.
        import struct

        await db.execute(
            "INSERT INTO memories (agent_id, content, timestamp, embedding) VALUES ('gate', 'wrong dim row', '', ?)",
            (struct.pack("<4f", 1.0, 2.0, 3.0, 4.0),),
        )
        # (c) an annotation row — content rewritten + embedding NULLed by a sibling
        # fixer DURING the locked run (the bug-077 stale-cache scenario).
        await db.execute(
            "INSERT INTO memories (agent_id, content, timestamp) VALUES ('gate', '[Memory from X] gate hello', '')"
        )
        # (d) a NULL-embedding episode — the episode arm of the same paths.
        await db.execute("INSERT INTO episodes (agent_id, summary) VALUES ('gate', 'gate episode')")
        await db.commit()

        await maintenance_handlers.do_check_health(agent_id="gate", fix=True)

        assert not embeds_under_lock, (
            "embedding network I/O while the shared write lock was held (bug-072/083 "
            f"class — this stalls every writer for the round-trip): {embeds_under_lock}"
        )
        # Convergence: one fix run repairs every row (the unlocked second pass) with a
        # vector coherent with the FINAL content (the bug-077 content revalidation).
        rows = await db.execute_fetchall(
            "SELECT content, embedding FROM memories WHERE agent_id = 'gate'"
        )
        for content, blob in rows:
            assert blob is not None, f"row {content!r} left unrepaired after one fix run"
            assert bytes(blob) == FakeEmbeddingClient.pack_embedding(fake_embed_one(content)), (
                f"row {content!r} carries a vector that does not match its final content"
            )
        ep = await db.execute_fetchall("SELECT embedding FROM episodes WHERE agent_id = 'gate'")
        assert ep[0][0] is not None
    finally:
        vector._embedding_client = old_client


# --------------------------------------------------------------------------------------
# Gate 4 (static): identity/dedup probes carry the γ isolation axes (bug-076 class).
# --------------------------------------------------------------------------------------

# Row identity on the agent-scoped tables is defined by the composite UNIQUE indexes
# (idx_memories_dedup_content = (agent_id, project_id, channel, content);
# idx_memories_dedup_msg_id = (agent_id, project_id, msg_id)) and, for episodes (which
# have no uniqueness constraint), by the same convention. A dedup pre-check that matches
# an identity column but omits the axes collapses distinct γ-bucketed rows into one —
# the bug-044/047/057 class on memories, and bug-076 (episode summary probe) where the
# omission became silent permanent data loss under merge mode='move'. Gate 2 cannot
# catch this (agent_id was present); this gate checks the axes.
_IDENTITY_AXES = [
    # (identity predicate in the WHERE clause, axes that must ride along)
    (r"\bCONTENT\s*=\s*\?", ("PROJECT_ID", "CHANNEL")),
    (r"\bSUMMARY\s*=\s*\?", ("PROJECT_ID", "CHANNEL")),
    (r"\bMSG_ID\s*=\s*\?", ("PROJECT_ID",)),
]


def _identity_probe_violations(tree, lines=None):
    """Return 'lineno:detail' strings for identity probes missing their γ axes."""
    import re

    out = []
    for lineno, sql, _node in _sql_string_constants(tree):
        up = sql.upper()
        if re.search(r"\b(CREATE|DROP|ALTER|PRAGMA|REINDEX)\b", up):
            continue
        if not _dml_targets_agent_scoped(up):
            continue
        # Only the predicate side defines identity — `SET content = ?` is a write,
        # not a probe.
        where = up.split(" WHERE ", 1)[1] if " WHERE " in up else ""
        if not where:
            continue
        for predicate, axes in _IDENTITY_AXES:
            if re.search(predicate, where):
                missing = [a for a in axes if a not in where]
                if missing:
                    out.append(f"{lineno}  identity probe missing {missing}")
    return out


def test_identity_probes_carry_isolation_axes():
    """Any WHERE-side content=?/summary=?/msg_id=? probe against an agent-scoped table
    must carry the γ axes that define row identity (project_id, and channel for the
    content/summary probes). Guards the bug-044/047/057/076 class. No waiver escape
    (2.5.0) — a cross-bucket probe that is genuinely wanted is a gate-design
    conversation, not a comment."""
    violations = []
    for path in _iter_module_files():
        if path.name == "database.py":
            continue
        lines = _source_lines(path)
        tree = ast.parse("\n".join(lines), filename=str(path))
        for hit in _identity_probe_violations(tree):
            violations.append(f"{path.name}:{hit}")
    assert not violations, (
        "Identity/dedup probe missing its γ isolation axes (bug-044/047/057/076 class) — "
        "match the composite UNIQUE-index identity:\n  " + "\n  ".join(violations)
    )


# --------------------------------------------------------------------------------------
# Teeth tests: prove the analysers actually catch violations. A static gate that silently
# stops matching (e.g. the case-mismatch bug where an upper-cased table pattern never hit
# an upper-cased SQL string) is worse than no gate — it reports false confidence. These
# feed known-bad snippets and assert the detectors flag them.
# --------------------------------------------------------------------------------------

def test_seam_gate_has_teeth():
    # The full pre-seam committer idiom — every call in it must flag.
    src = (
        "async def bad():\n"
        "    db = await get_db()\n"
        "    async with write_lock():\n"
        "        await db.execute('INSERT INTO memories VALUES (1)')\n"
        "        await db.commit()\n"
        "    await db.rollback()\n"
    )
    hits = _collect_seam_bypasses(ast.parse(src))
    assert len(hits) == 4, f"seam gate missed a bypass call (got {hits})"

    # The seam idiom itself must NOT flag.
    ok = (
        "async def good():\n"
        "    async with transaction() as db:\n"
        "        await db.execute('INSERT INTO memories VALUES (1)')\n"
        "    async with connection() as db:\n"
        "        await db.execute_fetchall('SELECT 1')\n"
    )
    assert not _collect_seam_bypasses(ast.parse(ok)), "seam gate false-positived the seam CMs"


def test_transaction_network_gate_has_teeth():
    # An embed under the write seam — the literal bug-072 shape — must flag,
    # including through the conditional-seam idiom.
    bad = (
        "async def bad(fix):\n"
        "    async with (transaction() if fix else connection()) as db:\n"
        "        embeddings = await vector._embedding_client.embed(['x'])\n"
    )
    assert _collect_network_in_transaction(ast.parse(bad)), (
        "transaction-network gate failed to flag an embed under the write seam"
    )

    # The same call under the read seam must NOT flag (no lock held).
    ok = (
        "async def good():\n"
        "    async with connection() as db:\n"
        "        embeddings = await vector._embedding_client.embed(['x'])\n"
        "    async with transaction() as db:\n"
        "        await db.execute('INSERT INTO memories VALUES (?)', (1,))\n"
    )
    assert not _collect_network_in_transaction(ast.parse(ok)), (
        "transaction-network gate false-positived a read-seam embed / clean write body"
    )


def test_isolation_gate_has_teeth():
    # An agent-scoped SELECT with no agent_id, not id-keyed, no helper → must flag.
    bad = ast.parse('q = "SELECT content FROM memories WHERE content = ?"')
    assert _agent_dml_violations(bad), (
        "isolation gate failed to flag an unscoped agent-table query"
    )

    # A statically-scoped query must NOT flag.
    good = ast.parse('q = "SELECT content FROM memories WHERE agent_id = ?"')
    assert not _agent_dml_violations(good), (
        "isolation gate false-positived an agent_id-scoped query"
    )

    # The documented hole in the pre-2.5.0 varname heuristic: an ad-hoc fragment merely
    # NAMED `clause` (contents unknown to the analyser) must now flag.
    adhoc = ast.parse(
        "async def f(clause):\n"
        "    q = f\"SELECT content FROM memories WHERE 1=1 {clause}\"\n"
    )
    assert _agent_dml_violations(adhoc), (
        "isolation gate still passes an ad-hoc clause-named fragment (isolation hole)"
    )

    # The helper idiom must pass — including the typed global scan (agent_id=None).
    helper = ast.parse(
        "async def f(agent_id):\n"
        "    iso = isolation_where(agent_id=agent_id)\n"
        "    q = f\"SELECT COUNT(*) FROM memories{iso.where}\"\n"
    )
    assert not _agent_dml_violations(helper), (
        "isolation gate false-positived the isolation_where() idiom"
    )

    # A helper-LOOKING accessor with no isolation_where() call in the enclosing
    # function must flag (the accessor alone proves nothing about its origin).
    impostor = ast.parse(
        "async def f(other):\n"
        "    q = f\"SELECT COUNT(*) FROM memories{other.where}\"\n"
    )
    assert _agent_dml_violations(impostor), (
        "isolation gate trusts a .where accessor without an isolation_where() call"
    )

    # A waiver comment must no longer rescue an unscoped statement. _agent_dml_violations
    # never consults comments, but pin the end-to-end behaviour anyway: the marker text
    # appears nowhere in the decision path.
    waived = ast.parse(
        'q = "SELECT content FROM memories WHERE content = ?"  # isolation-waiver: nope'
    )
    assert _agent_dml_violations(waived), (
        "isolation gate resurrects the abolished isolation-waiver escape"
    )


def test_identity_probe_gate_has_teeth():
    # The literal pre-fix bug-076 probe: agent-scoped but γ-blind — must flag.
    bad = ast.parse('q = "SELECT id FROM episodes WHERE agent_id = ? AND summary = ? LIMIT 1"')
    assert _identity_probe_violations(bad), (
        "identity-probe gate failed to flag the pre-fix bug-076 episode dedup probe"
    )
    # The fixed probe carries both axes — must not flag.
    good = ast.parse(
        'q = "SELECT id FROM episodes WHERE agent_id = ? AND project_id = ? AND channel = ?'
        ' AND summary = ? LIMIT 1"'
    )
    assert not _identity_probe_violations(good), (
        "identity-probe gate false-positived the γ-scoped episode dedup probe"
    )
    # A SET-side content=? (a write, not a probe) must not flag.
    setter = ast.parse('q = "UPDATE memories SET content = ? WHERE id = ? AND agent_id = ?"')
    assert not _identity_probe_violations(setter), (
        "identity-probe gate false-positived a SET-side content assignment"
    )


# --------------------------------------------------------------------------------------
# Gate 6 (bug-124): no orphaning re-point of the connection singletons.
#
# Every aiosqlite connection owns a NON-daemon worker thread, so re-pointing
# database._db / database._read_db without first closing (or stashing) the old object
# leaks a thread that blocks interpreter exit forever: the suite passes in seconds and
# the process then hangs until the CI job limit (bug-124 — 2.5.0b2 was merged with its
# test jobs still pending because of exactly this). The doctrine lives on
# database.close_db(); this gate makes the orphaning shape structurally unwritable.
#
# The analyser recognises the two safe idioms in the enclosing scope BEFORE the
# assignment, so routine fixtures need no waiver:
#   - a close: `await <conn>.close()` / `await database.close_db()`
#   - a stash: `saved = database._db` (the old object stays referenced for restore)
# Anything else needs an inline `# orphan-waiver: <reason>`.
# --------------------------------------------------------------------------------------

TESTS_DIR = pathlib.Path(__file__).parent
_ORPHAN_ATTRS = {"_db", "_read_db", "_bg_read_db", "_side_read_db"}
_CLOSE_NAMES = {"close", "close_db"}


def _enclosing_scope(tree, lineno):
    """Innermost function whose span contains lineno, else the module itself."""
    scope = tree
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= lineno <= (node.end_lineno or node.lineno):
                if scope is tree or node.lineno > scope.lineno:
                    scope = node
    return scope


def _scope_has_safeguard(scope, before_lineno):
    """A close call or a stash of the old connection object, earlier in the scope."""
    for node in ast.walk(scope):
        if (node.lineno if hasattr(node, "lineno") else before_lineno) >= before_lineno:
            continue
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr in _CLOSE_NAMES:
                return True
            if isinstance(f, ast.Name) and f.id in _CLOSE_NAMES:
                return True
        if isinstance(node, ast.Assign):
            for sub in ast.walk(node.value):
                if isinstance(sub, ast.Attribute) and sub.attr in _ORPHAN_ATTRS:
                    return True
    return False


def _collect_orphan_repoints(tree):
    """Return 'lineno  detail' strings for unsafeguarded singleton re-points."""
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if not (isinstance(target, ast.Attribute) and target.attr in _ORPHAN_ATTRS):
                continue
            scope = _enclosing_scope(tree, node.lineno)
            if _scope_has_safeguard(scope, node.lineno):
                continue
            out.append(
                f"{node.lineno}  .{target.attr} re-pointed with no prior close()/stash"
            )
    return out


def test_no_orphaning_connection_repoint():
    """Re-pointing database._db / _read_db without closing or stashing the old object
    leaks a non-daemon aiosqlite thread that blocks interpreter exit (bug-124). Route
    the teardown through database.close_db(), stash the old object for restore, or add
    an inline `# orphan-waiver: <reason>` for a reviewed exception."""
    violations = []
    scanned = list(sorted(PKG.glob("*.py"))) + list(sorted(TESTS_DIR.glob("*.py")))
    assert len(scanned) > 20, "orphan gate glob collapsed — scanning almost nothing"
    for path in scanned:
        if path.name == _SEAM_OWNER_MODULE:
            continue  # database.py owns the singletons; close_db() re-points by design
        lines = _source_lines(path)
        tree = ast.parse("\n".join(lines), filename=str(path))
        for hit in _collect_orphan_repoints(tree):
            lineno = int(hit.split()[0])
            if _has_inline_waiver(lines, lineno, "orphan-waiver"):
                continue
            violations.append(f"{path.name}:{hit}")
    assert not violations, (
        "connection-orphaning re-point — every aiosqlite connection owns a non-daemon "
        "thread; a None/other assignment that drops the last reference hangs interpreter "
        "exit (bug-124). Close via database.close_db(), stash the old object, or add a "
        "`# orphan-waiver: <reason>`:\n  " + "\n  ".join(violations)
    )


def test_orphan_gate_has_teeth():
    # The literal bug-124 shape — a bare re-point with no close and no stash — must flag.
    bad = ast.parse(
        "async def bad():\n"
        "    database._db = None\n"
    )
    assert _collect_orphan_repoints(bad), (
        "orphan gate failed to flag a bare connection re-point"
    )

    # close-then-repoint must NOT flag.
    ok_close = ast.parse(
        "async def good():\n"
        "    await database._db.close()\n"
        "    database._db = None\n"
    )
    assert not _collect_orphan_repoints(ok_close), (
        "orphan gate false-positived the close-then-repoint idiom"
    )

    # close_db()-then-repoint must NOT flag.
    ok_close_db = ast.parse(
        "async def good():\n"
        "    await database.close_db()\n"
        "    database._db = None\n"
    )
    assert not _collect_orphan_repoints(ok_close_db), (
        "orphan gate false-positived the close_db()-then-repoint idiom"
    )

    # stash-then-repoint must NOT flag (the old object stays referenced for restore).
    ok_stash = ast.parse(
        "async def good():\n"
        "    saved = database._db\n"
        "    database._db = None\n"
    )
    assert not _collect_orphan_repoints(ok_stash), (
        "orphan gate false-positived the stash-then-repoint idiom"
    )

    # A safeguard in a DIFFERENT function must not sanctify this one.
    cross_scope = ast.parse(
        "async def other():\n"
        "    await database.close_db()\n"
        "async def bad():\n"
        "    database._db = None\n"
    )
    assert _collect_orphan_repoints(cross_scope), (
        "orphan gate accepts a close() from an unrelated scope"
    )

    # A close AFTER the re-point is too late — the old object is already dropped.
    too_late = ast.parse(
        "async def bad():\n"
        "    database._db = None\n"
        "    await database.close_db()\n"
    )
    assert _collect_orphan_repoints(too_late), (
        "orphan gate accepts a close that happens after the re-point"
    )


# --------------------------------------------------------------------------------------
# Gate 7 (C26 doc-drift class, 2.5.2b1): a rendered contract cannot go stale.
#
# The deep_check tool description tells callers which checks honour fix=True. It used to
# say so in prose and named two of the four report-only checks — a caller passing
# fix=True to the other two got a silent no-op. The description is now rendered from
# checks.DEEP_FIX_CAPABLE, which moves the drift risk into that set: this gate pins the
# set against what the functions actually do, so a check that gains (or loses) a repair
# path fails CI until the set follows.
# --------------------------------------------------------------------------------------


def _deep_checks_referencing_fix():
    """Names of deep checks whose body reads the ``fix`` parameter at all."""
    from cpersona import checks as checks_module

    tree = ast.parse((PKG / "checks.py").read_text(encoding="utf-8"), filename="checks.py")
    reads_fix = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        if not node.name.startswith("deep_"):
            continue
        body_names = {
            n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
        }
        if "fix" in body_names:
            reads_fix.add(node.name)
    # Map function names back to registry keys (the registry is the public vocabulary).
    return {
        key
        for key, fn in checks_module.DEEP_CHECKS.items()
        if fn.__name__ in reads_fix
    }


def test_deep_fix_capable_matches_the_implementations():
    from cpersona import checks as checks_module

    actual = _deep_checks_referencing_fix()
    declared = set(checks_module.DEEP_FIX_CAPABLE)
    assert declared == actual, (
        "checks.DEEP_FIX_CAPABLE disagrees with the code: it drives the deep_check tool "
        "description, so a stale set publishes a false contract (audit C26).\n"
        f"  declared but does not act on fix: {sorted(declared - actual)}\n"
        f"  acts on fix but not declared:     {sorted(actual - declared)}"
    )
    assert declared, "gate collapsed — no deep check is declared fix-capable"


def test_deep_fix_gate_has_teeth():
    """The gate must fail when the declared set drifts from the implementations."""
    actual = _deep_checks_referencing_fix()
    drifted = actual | {"near_duplicate"}  # the historical wrong claim
    assert drifted != actual, "fixture no longer represents drift"
    assert "near_duplicate" not in actual, (
        "near_duplicate started honouring fix — update DEEP_FIX_CAPABLE and this fixture"
    )


# --------------------------------------------------------------------------------------
# Gate 8 (C26 doc-drift class, 2.5.2b1): pause_persistence names every gated handler.
#
# The description tells an operator which tools go quiet under a pause. It listed eight
# and the code gated fourteen, so four write tools were silently in scope and the
# check_health / deep_check fix-downgrade was undocumented. The gate cannot verify the
# prose is TRUE, but it can verify it is COMPLETE: every handler that consults
# no_persist.is_paused() must be named.
# --------------------------------------------------------------------------------------


def _handlers_consulting_no_persist():
    names = set()
    for path in _iter_module_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            if not node.name.startswith("do_"):
                continue
            if "is_paused" in ast.dump(node):
                tool = node.name[len("do_"):]
                for suffix in ("_or_queue", "_boundary"):
                    if tool.endswith(suffix):
                        tool = tool[: -len(suffix)]
                names.add(tool)
    return names


def test_pause_persistence_description_names_every_gated_tool():
    from cpersona import server

    description = next(
        t.description for t in server.registry._tools if t.name == "pause_persistence"
    )
    gated = _handlers_consulting_no_persist()
    assert len(gated) >= 14, f"gate collapsed — only found {sorted(gated)}"
    # A tool registered only under a setting is named only then: the test below
    # checks those with the setting on.
    missing = sorted(name for name in gated if name not in description and name not in server.SETTING_GATED_TOOLS)
    assert not missing, (
        "pause_persistence's description does not mention every tool whose handler "
        f"consults no_persist.is_paused() (audit C26): {missing}"
    )

    # A substring match lets one name stand in for another: "lock_memory" is inside
    # "unlock_memory", so dropping lock_memory from the prose would still read as named.
    unnamed = sorted(
        name
        for name in gated
        if name not in server.SETTING_GATED_TOOLS
        and not re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", description)
    )
    assert not unnamed, (
        "pause_persistence's description mentions these gated tools only inside other "
        f"names, never as a tool of their own: {unnamed}"
    )

    # The write tools that no-op under a pause are the comma-separated list. A tool
    # mentioned only in a later aside, such as "(store, archive_episode)", is not
    # listed among the tools that go quiet, and an operator reading the list misses it.
    runs = re.findall(r"(?<![A-Za-z0-9_])[a-z_]+(?:, [a-z_]+){4,}", description)
    assert len(runs) == 1, f"expected one list of write tools in the description, found {runs}"
    listed = set(runs[0].split(", "))
    unlisted = sorted(gated - listed - _PAUSE_DOWNGRADED_TOOLS - set(server.SETTING_GATED_TOOLS))
    assert not unlisted, (
        "pause_persistence's description leaves these gated write tools out of its list "
        f"of tools that go quiet: {unlisted}"
    )


#: Gated tools that keep running under a pause in a reduced form (fix downgraded to
#: false) instead of answering with the no-op body; the description names them in
#: their own sentence, not in the list of write tools.
_PAUSE_DOWNGRADED_TOOLS = {"check_health", "deep_check"}


def test_a_setting_gated_tool_passes_the_registry_gates_with_its_setting_on(tmp_path):
    """The gates above exempt a setting-gated tool from the registry they read with
    the settings off. With its setting on, the tool is registered, pause_persistence
    names it when it consults the pause, and its project_id documents @auto when its
    boundary resolves it."""
    import json
    import os
    import subprocess
    import sys

    from cpersona import server

    assert server.SETTING_GATED_TOOLS, "no setting-gated tool — drop the exemptions above"
    paused = _handlers_consulting_no_persist()
    tree = ast.parse((PKG / "server.py").read_text(encoding="utf-8"), filename="server.py")
    resolving = {
        node.name[len("do_"):-len("_boundary")]
        for node in ast.walk(tree)
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and node.name.endswith("_boundary")
        and "check_project_id" in ast.dump(node)
    }
    code = (
        "import json; from cpersona import server; "
        "t = {x.name: x for x in server.registry._tools}; "
        "print(json.dumps({'names': sorted(t), 'pause': t['pause_persistence'].description, "
        "'project': {n: x.inputSchema.get('properties', {}).get('project_id', {}).get('description', '') "
        "for n, x in t.items()}}))"
    )
    for tool, setting in sorted(server.SETTING_GATED_TOOLS.items()):
        env = {**os.environ, "CPERSONA_DB_PATH": str(tmp_path / "x.db"), setting: "true"}
        out = subprocess.run([sys.executable, "-c", code], cwd=PKG.parent, env=env,
                             capture_output=True, text=True, check=True)
        live = json.loads(out.stdout.strip().splitlines()[-1])
        assert tool in live["names"], tool
        if tool in paused:
            assert tool in live["pause"], tool
        if tool in resolving:
            assert "@auto" in live["project"][tool], tool


# --------------------------------------------------------------------------------------
# Gate 9 (C26 doc-drift class, 2.5.2b1): every tool that RESOLVES @auto documents it.
#
# The sentinel is implemented in the six *_boundary wrappers, but only store's schema
# mentioned it — so five tools accepted a value their published contract did not admit
# existed. The gate ties the two together: a tool wired to a boundary that calls
# operating_context.check_project_id must say so in its project_id description.
# --------------------------------------------------------------------------------------


def test_every_auto_resolving_tool_documents_the_sentinel():
    from cpersona import server

    tree = ast.parse((PKG / "server.py").read_text(encoding="utf-8"), filename="server.py")
    boundaries_resolving_auto = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef))
        and node.name.endswith("_boundary")
        and "check_project_id" in ast.dump(node)
    }
    assert len(boundaries_resolving_auto) >= 6, sorted(boundaries_resolving_auto)

    documented = {
        tool.name
        for tool in server.registry._tools
        if "@auto"
        in tool.inputSchema.get("properties", {}).get("project_id", {}).get("description", "")
    }
    expected = {name[len("do_"):-len("_boundary")] for name in boundaries_resolving_auto}
    # A tool registered only under a setting is checked with the setting on (below).
    missing = sorted(expected - documented - set(server.SETTING_GATED_TOOLS))
    assert not missing, (
        "these tools resolve the @auto sentinel but their project_id description does "
        f"not mention it (audit C26): {missing}"
    )


# --------------------------------------------------------------------------------------
# Gate 10 (C26 doc-drift class, 2.5.2b1): the shipped agent skill lists every tool.
#
# plugin/skills/cpersona-memory/SKILL.md is installed on the user's disk with the package, so
# its tool table is a published contract like the JSON Schemas are — and it had drifted
# (it claimed 28 tools against 29 registered and omitted get_operating_context). Counts
# were removed from the prose; the table itself is gated here.
# --------------------------------------------------------------------------------------


def test_shipped_skill_lists_every_registered_tool():
    import re

    from cpersona import server

    skill = (PKG.parent / "plugin" / "skills" / "cpersona-memory" / "SKILL.md").read_text(encoding="utf-8")
    table = skill.split("## Tool reference")[1].split("Argument details")[0]
    listed = set(re.findall(r"`([a-z_]+)`", table))
    registered = {tool.name for tool in server.registry._tools}
    assert len(registered) >= 25, "gate collapsed — registry looks empty"
    missing = sorted(registered - listed)
    assert not missing, (
        "the shipped agent skill's tool table omits registered tools (audit C26 class): "
        f"{missing}"
    )


# --------------------------------------------------------------------------------------
# Gate 10b: the skill's own relative links resolve on the user's disk.
#
# The skill moved its repair walkthrough into a reference file the agent loads on demand,
# and nothing else watches that link. The documentation site's anchor check reads the
# built site, and plugin/skills/ is not part of it, so a renamed or unshipped reference file
# would leave SKILL.md pointing at nothing with every gate still green — the same defect
# class as the bootstrap script the skill used to tell readers to run.
#
# Every page of a skill is read, not SKILL.md alone: a reference links to other
# references and to their sections, and an agent follows those links as well. A page no
# link reaches is one no agent opens.
#
# Checked on the source tree; that the tree is what ships is a packaging claim, held by
# the force-include of plugin/skills/ into the wheel.
# --------------------------------------------------------------------------------------


def _shipped_skill_dirs():
    skills = sorted(p.parent for p in (PKG.parent / "plugin" / "skills").glob("*/SKILL.md"))
    # Both shipped skills must be in the scan; a glob that silently matched fewer
    # would turn every check below into a pass over nothing.
    assert {p.name for p in skills} >= {"cpersona-memory", "cpersona-setup"}, skills
    return skills


def _skill_links(page):
    """The relative links of a skill's page, as (file, section), the file resolved from
    the page itself and the section None when the link names none."""
    import re

    text = re.sub(r"^```.*?^```", "", page.read_text(encoding="utf-8"), flags=re.S | re.M)
    links = []
    for name, section in re.findall(r"\]\(([^)#:]*)(?:#([^)]+))?\)", text):
        if not name.startswith(("http", "/")):
            links.append(((page.parent / name).resolve() if name else page.resolve(), section or None))
    return links


def _heading_slugs(page):
    """The anchors GitHub and an agent's own search give a page's headings."""
    import re

    text = re.sub(r"^```.*?^```", "", page.read_text(encoding="utf-8"), flags=re.S | re.M)
    titles = re.findall(r"^#+ (.+)$", text, re.M)
    return {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-") for title in titles}


def test_shipped_skill_relative_links_resolve():
    broken, found = [], 0
    for skill_dir in _shipped_skill_dirs():
        for page in sorted(skill_dir.rglob("*.md")):
            for target, section in _skill_links(page):
                found += 1
                where = f"{page.relative_to(skill_dir.parent)} -> {target.name}"
                # A skill is copied by its folder, so a link that leaves it is broken there.
                if not target.is_file() or skill_dir.resolve() not in target.parents:
                    broken.append(where)
                elif section and section not in _heading_slugs(target):
                    broken.append(f"{where}#{section}")
    assert found, "gate collapsed — no relative links found in the shipped skills"
    assert not broken, (
        "a shipped agent skill links to files or sections that do not exist beside it, so a "
        f"reader following them lands nowhere: {broken}"
    )


def test_every_page_of_a_shipped_skill_is_linked_from_its_entry():
    pages = 0
    for skill_dir in _shipped_skill_dirs():
        linked = {target for target, _ in _skill_links(skill_dir / "SKILL.md")}
        for page in sorted((skill_dir / "references").glob("*")):
            pages += 1
            assert page.resolve() in linked, f"{page.relative_to(skill_dir.parent)}: SKILL.md never names it"
    assert pages >= 8, "gate collapsed — the shipped skills' references were not found"


def test_the_docs_facts_check_reads_every_page_of_the_shipped_skills():
    """The skills name commands, settings and tools; a page the check does not read keeps
    a stale one with every gate green."""
    cdf = _docs_facts()
    pages = {p.resolve() for d in _shipped_skill_dirs() for p in d.rglob("*.md")}
    assert len(pages) >= 10, pages
    assert not pages - {p.resolve() for p in cdf.DOC_FILES}


# Gate 10c: every shipped skill's frontmatter stays inside the limits the skill format
# documents (name: at most 64 characters, lowercase letters, digits and hyphens, no
# reserved words; description: non-empty, at most 1,024 characters, no XML tags).
# Only name and description reach the agent before a skill loads, so a description past
# the limit, or a name the host rejects, is a skill that is never chosen — and no other
# gate reads the frontmatter.
def test_shipped_skill_frontmatter_is_within_the_documented_limits():
    import re

    for skill_dir in _shipped_skill_dirs():
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        assert text.startswith("---\n"), skill_dir.name
        frontmatter = text.split("---\n", 2)[1]
        name = re.search(r"^name:\s*(\S+)\s*$", frontmatter, re.M).group(1)
        folded = re.search(r"^description:\s*>-\n((?:[ ]{2}.*\n?)+)", frontmatter, re.M)
        assert folded, f"{skill_dir.name}: description is not the folded block this gate reads"
        description = " ".join(line.strip() for line in folded.group(1).splitlines())
        assert name == skill_dir.name, (name, skill_dir.name)
        assert len(name) <= 64 and re.fullmatch(r"[a-z0-9-]+", name), name
        assert not re.search(r"anthropic|claude", name), name
        assert description, skill_dir.name
        assert len(description) <= 1024, (skill_dir.name, len(description))
        assert not re.search(r"<[A-Za-z/][^>]*>", description), skill_dir.name


# --------------------------------------------------------------------------------------
# Gate 11 (C23, 2.5.2b1): every tool-level failure answers in one shape.
#
# The surface used to fail two ways: five sites returned {"ok": False, "error": ...} and
# twenty-nine returned a bare {"error": ...}. A caller branching on `ok` — the obvious
# field — got None for most failures, the same defect b1-1 fixed inside store. The gate
# holds the line: a dict literal RETURNED with an "error" key must also carry "ok"
# (utils.error_response() is the intended way to produce one).
# --------------------------------------------------------------------------------------


# bug-164: the gate had TWO blind spots, and fixing either one alone catches
# nothing. The scan was PKG.glob("*.py") — non-recursive, so _vendored_mcp_common/
# was never opened — and the rule only matched a dict RETURNED literally, so a dict
# serialised on the way out (`return [TextContent(text=json.dumps({...}))]`, which is
# exactly how the outermost MCP dispatch answers) stayed invisible even to a
# recursive scan. With both closed, five vendored sites surface.
#
# Those five are in the shared helpers that other servers copy from
# _vendored_mcp_common/, so changing their error shape is a change for every copy,
# not a local fix; they are waived by exact inventory rather than by narrowing the
# scan back down. The inventory is deliberately strict — a new violation in
# cpersona's own modules fails, and so does any CHANGE to the shared counts, which
# should come with a deliberate update of this inventory.
_VENDORED_ERROR_SHAPE_WAIVER = {
    # unknown tool name; escaped handler exception (the two bug-164 sites,
    # pinned behaviourally in tests/test_mcp_dispatch.py)
    "_vendored_mcp_common/mcp_utils.py": 2,
    # provider transport failures
    "_vendored_mcp_common/llm_provider.py": 3,
}


def _iter_package_files():
    """Every module in the package, vendored tree included (bug-164)."""
    for p in sorted(PKG.rglob("*.py")):
        yield p


def _returned_error_dicts_without_ok(tree):
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Return) or node.value is None:
            continue
        dicts = []
        if isinstance(node.value, ast.Dict):
            dicts.append(node.value)
        elif isinstance(node.value, ast.Tuple):
            dicts += [e for e in node.value.elts if isinstance(e, ast.Dict)]
        # A dict handed to json.dumps() anywhere inside the returned expression is
        # still a response body — it just leaves the process as text.
        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "dumps"
            ):
                dicts += [a for a in sub.args if isinstance(a, ast.Dict)]
        for d in dicts:
            keys = {k.value for k in d.keys if isinstance(k, ast.Constant)}
            if "error" in keys and "ok" not in keys:
                hits.append(node.lineno)
    return hits


def test_error_responses_carry_ok():
    violations = []
    vendored_inventory: dict[str, int] = {}
    for path in _iter_package_files():
        rel = path.relative_to(PKG).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        lines = _returned_error_dicts_without_ok(tree)
        if not lines:
            continue
        if rel in _VENDORED_ERROR_SHAPE_WAIVER:
            vendored_inventory[rel] = len(lines)
        else:
            violations += [f"{rel}:{line}" for line in lines]
    assert not violations, (
        "a returned error dict omits `ok` — a caller that branches on ok reads None and "
        "cannot tell failure from success (audit C23). Build it with "
        "utils.error_response():\n  " + "\n  ".join(violations)
    )
    assert vendored_inventory == _VENDORED_ERROR_SHAPE_WAIVER, (
        "the vendored error-shape inventory moved (bug-164). These sites belong upstream "
        "in clotohub-servers' common, so the fix is NOT to edit them here: re-check what "
        "the re-vendor changed, update the waiver, and invert the pins in "
        f"tests/test_mcp_dispatch.py if the shape was corrected.\n  found: {vendored_inventory}"
        f"\n  waived: {_VENDORED_ERROR_SHAPE_WAIVER}"
    )


def test_error_shape_gate_has_teeth():
    bad = ast.parse('def f():\n    return {"error": "nope"}\n')
    assert _returned_error_dicts_without_ok(bad) == [2]
    good = ast.parse('def f():\n    return {"ok": False, "error": "nope"}\n')
    assert _returned_error_dicts_without_ok(good) == []


def test_error_shape_gate_sees_a_serialised_body():
    """bug-164: the shape that escaped the gate was a dict serialised on the way
    out, not one returned literally."""
    bad = ast.parse('def f():\n    return [T(text=json.dumps({"error": "nope"}))]\n')
    assert _returned_error_dicts_without_ok(bad) == [2]
    good = ast.parse('def f():\n    return [T(text=json.dumps({"ok": False, "error": "nope"}))]\n')
    assert _returned_error_dicts_without_ok(good) == []


def test_error_shape_gate_reaches_the_vendored_tree():
    """The other half of bug-164: the scan must open the subdirectory the two
    waived sites live in, or the inventory assertion is vacuous."""
    scanned = {p.relative_to(PKG).as_posix() for p in _iter_package_files()}
    assert _VENDORED_ERROR_SHAPE_WAIVER.keys() <= scanned, sorted(scanned)
    tupled = ast.parse('def f():\n    return None, {"error": "nope"}\n')
    assert _returned_error_dicts_without_ok(tupled) == [2], "tuple returns must be scanned too"


# --------------------------------------------------------------------------------------
# Gate 12 (C26 doc-drift class): README's advertised test count stays honest.
#
# It counts test FUNCTIONS, which is what a source scan can verify; the README states
# the parametrised case count beside it for the reader, and the badge carries that.
#
# It sat at 435 while the suite grew past 600 — the same drift as the tool descriptions,
# in the first thing a visitor reads. An exact match would fail on every commit that adds
# a test, which would train people to edit the number without looking; a 10 % band fails
# only once the claim is actually misleading.
# --------------------------------------------------------------------------------------


def test_readme_test_count_is_not_stale():
    import re

    readme = (PKG.parent / "README.md").read_text(encoding="utf-8")
    # ~ prefix: since the docs-facts CI gate (scripts/check-docs-facts.py) the
    # README states volatile counts as rounded approximations; this gate stays
    # the single owner of the test-function claim (the script deliberately
    # does not check it — one invariant, one implementation).
    claimed = int(
        re.search(r"\*\*~?([\d,]+) test functions\*\*", readme).group(1).replace(",", "")
    )

    collected = 0
    for path in sorted((PKG.parent / "tests").glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                collected += 1

    drift = abs(collected - claimed) / max(collected, 1)
    assert drift <= 0.10, (
        f"README claims {claimed} tests; {collected} are defined ({drift:.0%} off). "
        "Re-measure before shipping — this is the badge a visitor reads first."
    )


# Gate 13 (bug-181, 2.5.2): nothing the wheel drops may be reachable from cpersona.
#
# The wheel excludes the vendored modules no cpersona module imports. That exclusion is
# safe only while it stays true: if a future import reaches one of them, the suite would
# still pass (the repo has the file) and the failure would surface as an ImportError on a
# user's machine. So the excluded set is checked against the ACTUAL import graph, computed
# by walking from cpersona's own imports through the vendored modules' imports of each
# other. The gate is one-directional on purpose — a newly unreachable module is not an
# error, it just keeps shipping until someone excludes it.
# --------------------------------------------------------------------------------------


def _vendored_refs(path):
    """Vendored module names referenced by one file (import + from-import)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "_vendored_mcp_common" in node.module:
            tail = node.module.split(".")[-1]
            if tail != "_vendored_mcp_common":
                out.add(tail)
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if "_vendored_mcp_common" in alias.name:
                    out.add(alias.name.split(".")[-1])
    return out


def test_excluded_vendored_modules_are_unreachable():
    import tomllib

    vendored_dir = PKG / "_vendored_mcp_common"
    modules = {p.stem for p in vendored_dir.glob("*.py")} - {"__init__"}

    reachable = set()
    frontier = set()
    # bug-841: recursive, so subpackages such as cpersona/dashboard/ are roots too. The
    # vendored tree is not a root: its modules count only when reached from cpersona.
    for path in sorted(PKG.rglob("*.py")):
        if vendored_dir in path.parents:
            continue
        frontier |= _vendored_refs(path) & modules
    frontier |= _vendored_refs(vendored_dir / "__init__.py") & modules
    while frontier:
        name = frontier.pop()
        if name in reachable:
            continue
        reachable.add(name)
        module_path = vendored_dir / f"{name}.py"
        if module_path.exists():
            frontier |= (_vendored_refs(module_path) & modules) - reachable

    config = tomllib.loads((PKG.parent / "pyproject.toml").read_text(encoding="utf-8"))
    excluded_paths = config["tool"]["hatch"]["build"]["targets"]["wheel"]["exclude"]
    excluded = {p.rsplit("/", 1)[-1].removesuffix(".py") for p in excluded_paths}

    missing = {p for p in excluded_paths if not (PKG.parent / p).exists()}
    assert not missing, f"the wheel excludes paths that do not exist: {sorted(missing)}"

    leaked = excluded & reachable
    assert not leaked, (
        f"the wheel excludes {sorted(leaked)}, which cpersona imports — the published "
        "package would raise ImportError where the test suite (running from the repo) "
        "cannot see it. Drop it from the exclude list, or remove the import."
    )


def test_every_runtime_dependency_carries_an_upper_bound():
    """Gate: no runtime requirement may be published with an open-ended ceiling.

    bug-190's class. The locked jobs in CI cannot see this: uv.lock pins exact
    versions, so an upstream major that breaks the package resolves for nobody
    here and for everybody installing from PyPI. The asymmetry that makes it a
    gate rather than a review note is that a wheel's ``requires_dist`` is frozen
    at upload — by the time the breakage is observed, the only repair is a new
    release, and every existing one stays broken.

    The bound the gate demands is a ``<`` specifier, not a specific number:
    picking the ceiling is a judgement (see the comments in pyproject), keeping
    one is not. ``!=`` exclusions and ``~=`` compatible-release pins do not
    count — the first bounds nothing above it, and the second is a floor with a
    prefix, not a stated maximum.
    """
    import tomllib

    config = tomllib.loads((PKG.parent / "pyproject.toml").read_text(encoding="utf-8"))
    deps = config["project"]["dependencies"]
    assert deps, "pyproject declares no runtime dependencies — did the table move?"

    unbounded = [d for d in deps if "<" not in d]
    assert not unbounded, (
        f"runtime dependencies with no upper bound: {unbounded}. A published wheel's "
        "requires_dist cannot be edited, so an unbounded floor hands every future "
        "install to whatever upstream ships next. Add a ceiling (and say in a comment "
        "what it is betting on); widen it deliberately when the next major is tested."
    )


# The newest release of each runtime dependency that a published advisory affects, where
# the fix needs a floor this package states itself. A transitive requirement cannot be
# relied on for it: `mcp` accepts older PyJWT, and `pip install -U cpersona` only upgrades
# what the new requirements no longer allow.
_LAST_VULNERABLE = {
    # Key-confusion and token-parsing advisories against 2.13.0 and earlier, fixed in 2.14.0.
    "pyjwt": "2.13.0",
    # Session accumulation in stateful Streamable HTTP (1.8.0 to 1.29.1), fixed in 1.30.0.
    # The transport here is stateless, so the advisory does not reach it, but the floor has
    # to clear 1.28.1 regardless: that is the last release without the
    # max_request_body_size argument the transport passes (bug-805), and pip keeps an
    # installed mcp that satisfies the floor.
    "mcp": "1.29.1",
}


def test_runtime_dependency_floors_exclude_known_vulnerable_releases():
    """Gate: a declared floor never admits a release with a known, fixed advisory.

    The locked jobs cannot see this either: uv.lock pins the fixed version, so a floor
    lowered by accident still tests green here while every upgrade in the field keeps the
    vulnerable release it already had.
    """
    import tomllib

    from packaging.requirements import Requirement

    config = tomllib.loads((PKG.parent / "pyproject.toml").read_text(encoding="utf-8"))
    declared = {Requirement(d).name.lower(): Requirement(d) for d in config["project"]["dependencies"]}
    for name, last_bad in _LAST_VULNERABLE.items():
        assert name in declared, f"{name} is no longer declared — drop it from _LAST_VULNERABLE or restore it"
        assert not declared[name].specifier.contains(last_bad, prereleases=True), (
            f"{declared[name]} still admits {name} {last_bad}, which a published advisory affects. "
            "Raise the floor to the first fixed release."
        )


# --------------------------------------------------------------------------------------
# Gate 14 (doc-claim class, 2.5.6): the background queue stays unwired in production.
#
# docs/architecture.md tells the operator "In the current line, nothing enqueues onto it",
# and reads an empty get_queue_status as the expected reading rather than a symptom. That
# is a claim about ABSENCE, and absence is the one thing a behavioural test cannot settle:
# a spy on enqueue() only proves the paths a fixture happened to walk did not call it,
# while the claim quantifies over every path. So the instrument has to be the source.
#
# The gate also pushes in the useful direction. Re-wiring the queue is a legitimate
# change; shipping it while the architecture page still tells operators that an empty
# queue is the healthy reading is not. Whoever adds the first call site gets a red test
# whose fix is to update the page.
#
# Limit, stated so the green is not over-read: this sees syntactic ``.enqueue(...)`` call
# sites. A dynamic dispatch (``getattr(q, "enqueue")()``) would pass. That is an honest
# floor for a claim about ordinary wiring, not a proof of unreachability.
# --------------------------------------------------------------------------------------

_QUEUE_CLAIM_DOC = "docs/architecture.md ('Background task queue')"


def _collect_enqueue_calls(tree):
    """Return linenos of syntactic ``.enqueue(...)`` call sites in a module tree."""
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "enqueue"
    ]


#: The modules allowed to enqueue, which is what the architecture page names:
#: the overflow tree's node construction (docs/OVERFLOW_TREE_DESIGN.md §3),
#: when a deployment opts in, block construction (docs/BLOCK_REACH_DESIGN.md §6),
#: and the fill of records stored without a vector.
_QUEUE_PRODUCERS = {"nodes.py", "blocks.py", "block_index.py", "vector_backfill.py"}


def _iter_package_files():
    """Every shipped module, sub-packages included (cpersona/dashboard/ is in the wheel)."""
    return sorted(PKG.rglob("*.py"))


def test_background_queue_has_only_the_documented_producers():
    """Gate: the package enqueues only from the producers the docs name."""
    hits = []
    scanned = _iter_package_files()
    # A scan of the top level alone never opens the dashboard sub-package, so an
    # enqueue() wired in there would leave the page's claim false and this gate green.
    assert PKG / "dashboard" / "store.py" in scanned, "the scan does not reach sub-packages"
    for path in scanned:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        # The relative path, not the bare name: a sub-package module named nodes.py is
        # not the documented producer.
        name = path.relative_to(PKG).as_posix()
        hits.extend((name, lineno) for lineno in _collect_enqueue_calls(tree))

    undocumented = [f"{name}:{lineno}" for name, lineno in hits if name not in _QUEUE_PRODUCERS]
    assert not undocumented, (
        f"{_QUEUE_CLAIM_DOC} names node construction as the only thing that enqueues onto "
        f"pending_memory_tasks, but the package also calls enqueue() at {undocumented}. "
        "Either the wiring is unintended, or the claim is now stale — update the section "
        "(and _QUEUE_PRODUCERS with it) rather than relaxing the gate."
    )
    # The other direction: a producer the page names that no longer enqueues leaves the
    # page describing a queue depth nothing can cause.
    assert {name for name, _ in hits} == _QUEUE_PRODUCERS, (
        f"{_QUEUE_CLAIM_DOC} names {sorted(_QUEUE_PRODUCERS)} as producers, but only "
        f"{sorted({name for name, _ in hits})} enqueue."
    )

    # The claim is only worth guarding while the queue it describes still exists.
    from cpersona import tasks as tasks_module

    assert hasattr(tasks_module.MemoryTaskQueue, "enqueue"), (
        "MemoryTaskQueue.enqueue is gone, yet the architecture page still describes a "
        "queue that drains and retries. Re-read the section instead of deleting this gate."
    )


def test_background_queue_gate_has_teeth():
    """The gate must flag a re-wired queue, and must not flag the drain side."""
    wired = (
        "async def do_archive_episode(payload):\n"
        "    queue = get_queue()\n"
        "    await queue.enqueue('archive_episode', 'agent-1', payload)\n"
    )
    assert _collect_enqueue_calls(ast.parse(wired)) == [3], (
        "queue gate failed to flag a production enqueue() call site"
    )

    # The drain side is what the docs say survives; it must stay green.
    drain_only = (
        "async def drain(queue):\n"
        "    for task in await queue.pending():\n"
        "        await queue.complete(task.id)\n"
        "    return await queue.status()\n"
    )
    assert not _collect_enqueue_calls(ast.parse(drain_only)), (
        "queue gate false-positived the drain/status side the docs describe as live"
    )


# --------------------------------------------------------------------------------------
# Gate 15 (doc-claim class, 2.5.6): the embed response's `dimensions` field is never read.
#
# docs/embedding-server.md publishes the contract a third-party embedding backend has to
# satisfy, and tells its author "CPersona reads **`embeddings`** and nothing else —
# `dimensions` is part of the reference server's response and is ignored by the client, so
# a backend that omits it still works." Someone acts on that sentence by shipping a server
# without the field. If a later change starts reading `dimensions`, their backend breaks
# at a distance, and nothing in this repository's tests would notice: the reference server
# and every fixture send the field, so every test keeps passing.
#
# That makes this a claim about ABSENCE over every path — the class Gate 14 is in — and a
# behavioural test is the wrong instrument twice over: it can only observe the paths a
# fixture walks, and the fixture that would reveal the problem is the one nobody writes
# (a response with the field left out).
#
# The vendored client is scanned alongside the package because the sentence names it. Only
# key reads count: `["dimensions"]` and `.get("dimensions")`. A string that merely says the
# word — checks.py reports "mixed embedding dimensions" as a skip reason — is not a read,
# and flagging it would push the fix toward rewording an unrelated message.
#
# Limit, stated so the green is not over-read: this sees literal key access. A read via a
# variable key (`resp[field]`) would pass. That is an honest floor for ordinary access, not
# a proof that the field is unreachable.
# --------------------------------------------------------------------------------------

_EMBED_CONTRACT_DOC = "docs/embedding-server.md ('The contract')"
_VENDORED = PKG / "_vendored_mcp_common"


def _iter_shipped_files():
    """Package modules plus the vendored client the contract sentence names."""
    yield from _iter_module_files()
    yield from sorted(_VENDORED.rglob("*.py"))
    # Sub-packages ship too: a dashboard module that read `dimensions` would break the
    # same third-party backend as a top-level one.
    yield from (
        p for p in _iter_package_files() if p.parent != PKG and _VENDORED not in p.parents
    )


def _collect_dimensions_reads(tree):
    """Linenos where the literal key ``dimensions`` is read off a mapping."""
    hits = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == "dimensions"
        ):
            hits.append(node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "dimensions"
        ):
            hits.append(node.lineno)
    return sorted(hits)


def test_embed_response_dimensions_is_never_read():
    """Gate: nothing shipped reads `dimensions` off an embedding response."""
    hits = []
    scanned = list(_iter_shipped_files())
    # Without the dashboard in the scan, a read there leaves the published contract
    # false while this gate stays green.
    assert PKG / "dashboard" / "store.py" in scanned, "the scan does not reach sub-packages"
    for path in scanned:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        hits.extend(
            f"{path.relative_to(PKG).as_posix()}:{lineno}"
            for lineno in _collect_dimensions_reads(tree)
        )

    assert not hits, (
        f"{_EMBED_CONTRACT_DOC} tells backend authors that `dimensions` is ignored and a "
        f"server that omits it still works, but the shipped code reads it at {hits}. "
        "Someone's backend does not send that field. Either drop the read, or change the "
        "published contract and say so in the release notes — the people affected are not "
        "reading this repository's diffs."
    )


def test_dimensions_gate_has_teeth():
    """The gate must flag a real key read, and must not flag the word in prose."""
    reading = (
        "async def embed(self, texts):\n"
        "    payload = await self._post(texts)\n"
        "    if payload['dimensions'] != self.dim:\n"
        "        raise ValueError('dimension drift')\n"
        "    return payload.get('embeddings')\n"
    )
    assert _collect_dimensions_reads(ast.parse(reading)) == [3], (
        "dimensions gate failed to flag a subscript read of the field"
    )

    via_get = "def check(payload):\n    return payload.get('dimensions', 0)\n"
    assert _collect_dimensions_reads(ast.parse(via_get)) == [2], (
        "dimensions gate failed to flag a .get() read of the field"
    )

    # The false positive that would push the fix in the wrong direction: a message
    # that merely contains the word. checks.py ships exactly this shape.
    prose = 'def skip():\n    return {"skipped": "mixed embedding dimensions"}\n'
    assert not _collect_dimensions_reads(ast.parse(prose)), (
        "dimensions gate flagged a string that only mentions the word, which would send "
        "the next reader to reword a skip message instead of examining a contract break"
    )


# ---------------------------------------------------------------------------
# Gate: the docs-facts release-claim patterns reach every claim they cover.
#
# The patterns are a hit list, and a hit list cannot report what it never saw.
# Measured once already: README wraps the 2.4 sentence across a line, so a
# pattern expecting a single space found the 2.5 claim, missed the 2.4 one, and
# the gate printed green over an unchecked version. Widening the separator fixed
# that instance; nothing stopped the next rewording from doing it again, because
# nothing compared the patterns against an independent reading of the corpus.
#
# So the corpus is read a second way here — keyed on the word "latest" and a
# version token near it, indifferent to the separator and the words between —
# and the two readings must agree. A claim phrased in a way the gate cannot see
# shows up as a difference, not as silence.
# ---------------------------------------------------------------------------


def _docs_facts():
    path = PKG.parent / "scripts" / "check-docs-facts.py"
    spec = importlib.util.spec_from_file_location("check_docs_facts", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Deliberately looser than the production patterns: it keys on the word and a
# nearby version, so any rewording that keeps the meaning still registers.
_CLAIM_SITE = re.compile(r"(?i)\blatest\b.{0,40}?\bv?(\d+\.\d+\.\d+)\b", re.S)


def _unwrapped(text: str) -> str:
    """Join blockquote line breaks — the wrap is what hid the 2.4 claim."""
    return re.sub(r"\n>?[ \t]*", " ", text)


def test_release_claim_patterns_reach_every_claim():
    cdf = _docs_facts()
    seen_by_pattern = {label: 0 for _, label in cdf.RELEASE_CLAIMS}

    for doc in cdf.DOC_FILES:
        text = doc.read_text(encoding="utf-8")
        independent = sorted(_CLAIM_SITE.findall(_unwrapped(text)))
        matched = []
        for pattern, label in cdf.RELEASE_CLAIMS:
            hits = [m.group(1) for m in pattern.finditer(text)]
            seen_by_pattern[label] += len(hits)
            matched.extend(hits)

        assert sorted(matched) == independent, (
            f"{doc.name}: reading the page for 'latest <version>' finds "
            f"{independent}, but the docs-facts patterns find {sorted(matched)}. "
            "A claim the patterns cannot see is a claim the gate reports green "
            "without checking — widen RELEASE_CLAIMS to reach it."
        )

    dead = [label for label, hits in seen_by_pattern.items() if hits == 0]
    assert not dead, (
        f"release-claim pattern(s) {dead} match nothing in the checked docs. "
        "Either the claim they were written for is gone (drop the pattern) or "
        "it was reworded past them (fix the pattern) — as written they are "
        "coverage the gate does not actually have."
    )


def test_the_independent_reading_is_broader_than_the_patterns():
    """The comparison above is only meaningful if this side can see more.

    A detector no wider than the thing it audits agrees with it unconditionally
    and would pass over the exact regression it exists to catch.
    """
    cdf = _docs_facts()
    reworded = "> the current line (latest release v9.9.9) is where fixes land"

    assert _CLAIM_SITE.findall(_unwrapped(reworded)) == ["9.9.9"]
    assert not [m for p, _ in cdf.RELEASE_CLAIMS for m in p.finditer(reworded)], (
        "the production patterns already reach this phrasing, so the gate above "
        "cannot demonstrate that it would catch a reworded claim"
    )


# ---------------------------------------------------------------------------
# Gate 16 (cost class, 2.5.7): the translation helper ships no tool schemas.
#
# `--allowed-tools ""` is a permission filter, so it leaves every built-in
# schema in the request and only forbids calling them; `--tools ""` is what
# empties the roster. Getting this wrong costs tokens on every translated page
# and changes nothing a test could otherwise notice: the model still answers,
# the edits still apply, every gate in this repository still passes. A
# regression here is invisible except on a bill, which is precisely why it needs
# a gate rather than a comment.
# ---------------------------------------------------------------------------

_TRANSLATOR = PKG.parent / "scripts" / "translate-i18n-drift.py"


def _cli_argv(source: str) -> list[str]:
    """The string literals of the `claude` argv built in this source.

    Read from the syntax tree rather than by grepping, so a flag that appears in
    prose — this file argues about `--allowed-tools` at length — cannot be
    mistaken for a flag that is passed.
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.List) or not node.elts:
            continue
        first = node.elts[0]
        if isinstance(first, ast.Constant) and first.value == "claude":
            return [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    raise AssertionError("no `claude` argv list found in the source")


def _tool_roster_is_emptied(source: str) -> bool:
    argv = _cli_argv(source)
    if "--allowed-tools" in argv:
        return False
    return "--tools" in argv and argv[argv.index("--tools") + 1] == ""


def test_translation_helper_disables_tools_rather_than_denying_them():
    assert _tool_roster_is_emptied(_TRANSLATOR.read_text(encoding="utf-8")), (
        f"{_TRANSLATOR.name} must pass `--tools \"\"` to run without tool "
        "schemas. `--allowed-tools \"\"` only denies the calls: the schemas are "
        "still sent and still paid for, on every page, every time the workflow "
        "runs."
    )


def test_tool_roster_gate_has_teeth():
    """The gate must reject the form it exists to keep out."""
    denied = _TRANSLATOR.read_text(encoding="utf-8").replace('"--tools",', '"--allowed-tools",')
    assert not _tool_roster_is_emptied(denied)

    dropped = _TRANSLATOR.read_text(encoding="utf-8").replace('                "--tools",\n                "",\n', "")
    assert not _tool_roster_is_emptied(dropped)


# ---------------------------------------------------------------------------
# Gate 17 (2.5.7, stage 2 of docs/SESSION_IDENTITY_DESIGN.md): the no-persist
# pause has exactly one implementation.
#
# The pause used to be a process-global flag inside the vendored no_persist
# module. Stage 2 replaced it with a per-session map in cpersona/session.py.
# Routing the keyless bucket through the old global and declared keys through
# the new map would have been two implementations of one invariant, and the one
# nobody exercises is the one that drifts: a caller left on the vendored switch
# consults a flag nothing arms any more, so it reads "not paused" forever — a
# write tool that silently stopped honouring the pause, with no error, no
# response-shape change, and no failing behavioural test unless someone happened
# to cover that one tool.
#
# So the instrument is the source, for the same reason Gate 14's is: this is a
# claim about ABSENCE over every path, and a behavioural test can only report on
# the paths its fixtures walk. cpersona/session.py is exempt because it IS the
# one implementation, and it still borrows the vendored module's constants and
# response builder (its own tests pin both).
#
# The searched-for names are assembled rather than written out, so the gate's own
# source cannot satisfy the pattern it looks for.
# ---------------------------------------------------------------------------

_VENDORED_PKG = "_vendored" + "_mcp_common"
_PAUSE_MODULE = "no_" + "persist"
# The four functions session.py replaced. The constants (DEFAULT_TTL_SECONDS /
# MAX_TTL_SECONDS) and make_skipped_response are deliberately NOT here: they are
# still the vendored module's to own, and server.py reads the constants directly.
_PAUSE_SWITCH = frozenset({"is_" + "paused", "pau" + "se", "res" + "ume", "sta" + "tus"})
_PAUSE_SEAM = "session.py"


def _pause_switch_call_sites(tree, module_alias=None):
    """Call sites of the vendored pause switch in one parsed module.

    Two spellings reach it: attribute access on the imported module, and a
    direct name bound by ``from ... import is_paused``. The second is the one a
    grep for the module name would miss.
    """
    aliases = {module_alias} if module_alias else set()
    direct = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.endswith(_PAUSE_MODULE):
                for alias in node.names:
                    if alias.name in _PAUSE_SWITCH:
                        direct[alias.asname or alias.name] = alias.name
            elif node.module.endswith(_VENDORED_PKG):
                for alias in node.names:
                    if alias.name == _PAUSE_MODULE:
                        aliases.add(alias.asname or alias.name)

    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in aliases
            and func.attr in _PAUSE_SWITCH
        ):
            hits.append((node.lineno, f"{func.value.id}.{func.attr}"))
        elif isinstance(func, ast.Name) and func.id in direct:
            hits.append((node.lineno, direct[func.id]))
    return hits


def _pause_seam_files(root=None):
    """Every shipped module the gate applies to (the vendored tree is exempt).

    Both exemptions are decided on the path *relative to the package root*, not on
    a bare file name: the seam is one specific file, and a ``session.py`` added
    inside a sub-package later is a second implementation, which is the exact thing
    this gate exists to catch. Exempting it by name would drop it from the scan
    silently (bug-273). ``root`` is a seam for the reach test to walk a synthetic
    tree; production callers pass nothing.
    """
    root = PKG if root is None else root
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if _VENDORED_PKG in rel.parts or rel.as_posix() == _PAUSE_SEAM:
            continue
        yield path


def test_no_second_pause_implementation():
    hits = []
    for path in _pause_seam_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        hits.extend(f"{path.name}:{lineno} ({name})" for lineno, name in _pause_switch_call_sites(tree))

    assert not hits, (
        "these call sites still drive the vendored process-global pause switch instead "
        f"of the per-session seam in cpersona/{_PAUSE_SEAM}: {hits}. That flag is no "
        "longer armed by anything, so each of these silently stopped honouring "
        "no-persist. Use session.is_paused_for(key) / pause_for / resume_for / "
        "pause_status_for."
    )

    # The gate is only worth having while the seam it points at exists.
    from cpersona import session as session_module

    for name in ("is_paused_for", "pause_for", "resume_for", "pause_status_for"):
        assert hasattr(session_module, name), (
            f"cpersona/{_PAUSE_SEAM} no longer provides {name}; re-read the seam instead "
            "of deleting this gate"
        )


def test_pause_seam_gate_has_teeth():
    """Both spellings must be caught, and the legitimate uses must not be."""
    attribute_form = (
        f"from cpersona.{_VENDORED_PKG} import {_PAUSE_MODULE}\n"
        "async def do_thing():\n"
        f"    if {_PAUSE_MODULE}.is_paused():\n"
        "        return None\n"
    )
    assert _pause_switch_call_sites(ast.parse(attribute_form)) == [(3, f"{_PAUSE_MODULE}.is_paused")]

    aliased_form = (
        f"from cpersona.{_VENDORED_PKG} import {_PAUSE_MODULE} as np2\n"
        "def do_thing():\n"
        "    return np2.resume()\n"
    )
    assert _pause_switch_call_sites(ast.parse(aliased_form)) == [(3, "np2.resume")]

    direct_form = (
        f"from cpersona.{_VENDORED_PKG}.{_PAUSE_MODULE} import is_paused\n"
        "def do_thing():\n"
        "    return is_paused()\n"
    )
    assert _pause_switch_call_sites(ast.parse(direct_form)) == [(3, "is_" + "paused")]

    # What the package still legitimately does with that module: read the TTL
    # constants, and (inside the seam) call the response builder. Flagging either
    # would send the next reader to re-implement something that must not be copied.
    permitted = (
        f"from cpersona.{_VENDORED_PKG} import {_PAUSE_MODULE}\n"
        f"CEILING = {_PAUSE_MODULE}.MAX_TTL_SECONDS\n"
        f"def build(body):\n"
        f"    return {_PAUSE_MODULE}.make_skipped_response(body, 'store')\n"
    )
    assert not _pause_switch_call_sites(ast.parse(permitted))

    # An unrelated object with same-named methods is not the vendored switch.
    unrelated = "def f(client):\n    return client.status()\n"
    assert not _pause_switch_call_sites(ast.parse(unrelated))


def test_pause_seam_gate_reaches_the_whole_package():
    """The scan must be package-wide, and must exempt exactly two things."""
    scanned = {p.relative_to(PKG).as_posix() for p in _pause_seam_files()}
    assert "server.py" in scanned and "tasks.py" in scanned
    assert _PAUSE_SEAM not in scanned, "the seam itself must be exempt, or the gate flags its own owner"
    assert not any(part.startswith("_vendored") for name in scanned for part in name.split("/")), (
        "the vendored tree is re-synced from another repository and is not this gate's to police"
    )
    # A sub-package added later must be in scope, which glob('*.py') would miss.
    assert len(scanned) >= len({p.name for p in PKG.glob("*.py")}) - 1


def test_the_seam_exemption_is_one_path_not_a_file_name(tmp_path):
    """bug-273: only cpersona/session.py is exempt — not every file so named.

    Asserted on a synthetic tree because the real package has no sub-package
    ``session.py``, which is the point: the defect was invisible in-tree and would
    have stayed invisible until the day someone added one. A name-based exemption
    passes the assertions above unchanged, so this is the case that separates them.
    """
    (tmp_path / _PAUSE_SEAM).write_text("", encoding="utf-8")
    (tmp_path / "server.py").write_text("", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "__init__.py").write_text("", encoding="utf-8")
    (sub / _PAUSE_SEAM).write_text("", encoding="utf-8")
    vendored = tmp_path / _VENDORED_PKG
    vendored.mkdir()
    (vendored / _PAUSE_SEAM).write_text("", encoding="utf-8")

    scanned = {p.relative_to(tmp_path).as_posix() for p in _pause_seam_files(tmp_path)}

    assert f"sub/{_PAUSE_SEAM}" in scanned, (
        "a session.py inside a sub-package is a second pause implementation, not the "
        "seam; exempting it by file name drops it from the scan silently"
    )
    assert scanned == {"server.py", "sub/__init__.py", f"sub/{_PAUSE_SEAM}"}, (
        f"exactly the top-level seam and the vendored tree are exempt; got {sorted(scanned)}"
    )


# Gate 18 (2.5.8): every surface that names a version names the same one, and the
# version a running instance reports is the version its own source carries.
#
# The instrument is the source and the shipped manifests, not a running server,
# because the failure this gate exists for is invisible at runtime: a production
# instance was measured reporting a version four releases behind the code that was
# actually serving requests. The root `server.py` shim puts the repository root
# first on sys.path, so a checkout serves every request while an older installed
# distribution can sit in site-packages unnoticed — and `importlib.metadata`, which
# the version reporter used to consult, answers for the install.
#
# The repair moved the string into cpersona/__init__.py and had the build derive
# the distribution metadata from it (`[tool.hatch.version]`). That makes the wheel
# case true by construction, which is why the wheel half of this claim is asserted
# in CI's `wheel-smoke` job instead of here: only an installed artifact can show
# that the derivation actually took. What is left for the source to police is the
# manifests, which are hand-written and cannot be derived — server.json is read by
# the MCP registry, not by the build.
#
# uv.lock is deliberately NOT in this list: with a dynamic version it no longer
# records one, so the surface that used to rot silently (measured two releases
# behind, gated by nothing) is gone rather than guarded.
_VERSION_MANIFEST = pathlib.Path(__file__).parent.parent / "server.json"


def _declared_versions(manifest: dict) -> dict[str, str]:
    """Every version string `server.json` carries, keyed by where it lives."""
    found = {"$.version": manifest.get("version")}
    for i, package in enumerate(manifest.get("packages") or []):
        found[f"$.packages[{i}].version"] = package.get("version")
    return {where: value for where, value in found.items() if value is not None}


def _version_disagreements(manifest: dict, source_version: str) -> list[str]:
    return [
        f"{where} says {value!r}, cpersona.__version__ says {source_version!r}"
        for where, value in _declared_versions(manifest).items()
        if value != source_version
    ]


def test_every_manifest_version_matches_the_package():
    """A hand-written manifest that disagrees with the code ships a false version."""
    import json

    import cpersona

    manifest = json.loads(_VERSION_MANIFEST.read_text())
    declared = _declared_versions(manifest)
    assert declared, "server.json carried no version at all — the gate would pass vacuously"
    assert not _version_disagreements(manifest, cpersona.__version__), (
        "server.json disagrees with cpersona/__init__.py: "
        + "; ".join(_version_disagreements(manifest, cpersona.__version__))
    )


def test_version_gate_has_teeth():
    """The comparison must fail on a disagreement, and must not pass vacuously."""
    good = {"version": "9.9.9", "packages": [{"identifier": "cpersona", "version": "9.9.9"}]}
    assert _version_disagreements(good, "9.9.9") == []

    # One surface left behind is the whole failure mode — a bump that missed a file.
    stale_top = {"version": "9.9.8", "packages": [{"identifier": "cpersona", "version": "9.9.9"}]}
    assert len(_version_disagreements(stale_top, "9.9.9")) == 1

    stale_package = {"version": "9.9.9", "packages": [{"identifier": "cpersona", "version": "9.9.8"}]}
    assert len(_version_disagreements(stale_package, "9.9.9")) == 1

    # A manifest that names no version must not read as agreement.
    assert _declared_versions({}) == {}


def test_no_workflow_reads_the_version_from_pyproject():
    """The version literal moved into the package; a reader left behind fails at release.

    This is the gate's own origin story. When 2.5.8 moved the string and made
    pyproject derive it, one consumer was updated because it went red and said so
    — and a second, the publish workflow's tag guard, was not. It greps the literal
    out of pyproject, fires only on a tag push, and so stayed green through every
    PR and failed at the one moment a release depends on it, resolving the version
    to the empty string.

    The lesson is not "check that file" but "enumerate the readers": a literal that
    moves leaves its consumers behind, and the ones that run rarely are exactly the
    ones no ordinary run will find.
    """
    workflows = sorted((pathlib.Path(__file__).parent.parent / ".github" / "workflows").glob("*.yml"))
    assert workflows, "no workflows found — this gate would pass vacuously"
    offenders = [
        w.name
        for w in workflows
        if re.search(r"""grep[^\n]*\^version = [^\n]*pyproject\.toml""", w.read_text())
    ]
    assert not offenders, (
        "these workflows still read the version literal out of pyproject.toml, which no "
        f"longer carries one: {offenders}"
    )


# The published-site checker's own unit: it must distinguish the two findings it
# reports, and must refuse to pass on an empty comparison.
#
# The checker itself runs against the network on a schedule, so nothing in this
# suite exercises its fetching. What is pinned here is the part that decides — the
# URL mapping and the comparison — because a checker that mapped pages to the
# wrong URLs, or that treated "nothing to compare" as agreement, would report a
# green that means nothing. That is the failure mode it was written to end.


def _docs_live_module():
    spec = importlib.util.spec_from_file_location(
        "check_docs_live", pathlib.Path(__file__).parent.parent / "scripts" / "check-docs-live.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_built_pages_map_to_their_published_urls(tmp_path):
    """Directory-style URLs, and the root page at the base itself."""
    live = _docs_live_module()
    (tmp_path / "index.html").write_text("root")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "index.html").write_text("tools")
    (tmp_path / "ja" / "tools").mkdir(parents=True)
    (tmp_path / "ja" / "tools" / "index.html").write_text("ja tools")
    (tmp_path / "2.5" / "tools").mkdir(parents=True)
    (tmp_path / "2.5" / "tools" / "index.html").write_text("2.5 tools")

    urls = {url for url, _, _ in live.page_urls(tmp_path, "https://example.test/CPersona/")}
    assert urls == {
        "https://example.test/CPersona/",
        "https://example.test/CPersona/tools/",
        "https://example.test/CPersona/ja/tools/",
        "https://example.test/CPersona/2.5/tools/",
    }
    # A base without its trailing slash must not produce "…CPersonatools/".
    urls_no_slash = {url for url, _, _ in live.page_urls(tmp_path, "https://example.test/CPersona")}
    assert urls_no_slash == urls


def test_an_empty_site_is_not_agreement(tmp_path, monkeypatch, capsys):
    """Comparing nothing must fail, not pass — the vacuous-green class."""
    live = _docs_live_module()
    assert live.page_urls(tmp_path, "https://example.test/") == []

    # A tree that declares a line to compare but holds no page for it. Without its own
    # check, the run compares zero pages, finds no difference, and reports OK.
    (tmp_path / live.MANIFEST_NAME).write_text(
        '{"current": "2.5", "versions": [{"id": "2.5"}]}', encoding="utf-8"
    )
    fetched = []

    def fake_fetch(url):
        fetched.append(url)
        # No manifest on the site: every declared line is compared strictly.
        return None, "HTTP 404"

    monkeypatch.setattr(live, "fetch", fake_fetch)
    rc = live.main(["--site", str(tmp_path), "--base", "https://example.test/"])
    out, err = capsys.readouterr()
    assert fetched == [f"https://example.test/{live.MANIFEST_NAME}"]
    assert rc == 2, f"an empty comparison exited {rc}:\n{out}\n{err}"
    assert "no pages for line(s) 2.5" in err
    assert "docs live check: OK" not in out


def test_a_page_the_site_does_not_have_is_missing_not_unreachable(tmp_path):
    """Three findings, not two: behind, missing, and could-not-see.

    404 used to land in "could not be fetched", which reads as a network fault
    and sends the reader to check the host. It is the opposite: the host
    answered, and answered that it does not have a page this tree builds. With
    one tree per version line that distinction decides whether a whole line was
    never published or whether the check was blind.
    """
    live = _docs_live_module()
    for name, body in (("same", b"identical"), ("stale", b"new content"), ("gone", b"whatever"),
                       ("down", b"whatever")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "index.html").write_bytes(body)

    def fake_fetch(url):
        if url.endswith("/same/"):
            return b"identical", None
        if url.endswith("/stale/"):
            return b"old content", None
        if url.endswith("/gone/"):
            return None, "HTTP 404"
        return None, "URLError: timed out"

    found = live.compare(
        tmp_path, "https://example.test/", jobs=2,
        line_verdicts={"2.5": live.STRICT}, current="2.5", fetcher=fake_fetch,
    )

    assert len(found["checked"]) == 4
    assert found["drifted"] == ["https://example.test/stale/"]
    assert found["missing"] == ["https://example.test/gone/"]
    assert found["unreachable"] == ["https://example.test/down/ (URLError: timed out)"]
    # The matching page appears in none of them — a finding must name a real page.
    assert not any("/same/" in entry for bucket in ("drifted", "missing", "unreachable")
                   for entry in found[bucket])


def test_the_fetcher_is_replaceable_at_call_time(tmp_path):
    """Replacing the module attribute has to reach `compare`.

    A default argument would bind the real fetch at definition, so a test that
    swapped the attribute would go on measuring the live network while reporting
    that it had not.
    """
    live = _docs_live_module()
    (tmp_path / "index.html").write_bytes(b"page")
    calls = []

    def fake_fetch(url):
        calls.append(url)
        return b"page", None

    live.fetch = fake_fetch
    found = live.compare(tmp_path, "https://example.test/", jobs=1,
                         line_verdicts={"2.5": live.STRICT}, current="2.5")
    assert calls == ["https://example.test/"], "compare did not use the replaced fetcher"
    assert not found["drifted"]


def test_a_lagging_line_is_not_fetched_at_all(tmp_path):
    """The clock-delay false positive, closed at the source.

    Publishing runs on a schedule, so between two runs the site is *supposed* to
    be behind the branches. Fetching a lagging line's pages would report that
    ordinary interval as drift every morning. The line is named once instead.
    """
    live = _docs_live_module()
    (tmp_path / "2.6" / "tools").mkdir(parents=True)
    (tmp_path / "2.6" / "tools" / "index.html").write_bytes(b"unpublished")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "index.html").write_bytes(b"current")

    def fake_fetch(url):
        return b"current", None

    found = live.compare(
        tmp_path, "https://example.test/", jobs=2,
        line_verdicts={"2.5": live.STRICT, "2.6": live.LAGGING}, current="2.5",
        fetcher=fake_fetch,
    )
    assert found["checked"] == ["https://example.test/tools/"]
    assert not found["drifted"] and not found["missing"]


def test_which_line_a_page_belongs_to(tmp_path):
    """The root serves the current line; every other subtree is named by its id."""
    live = _docs_live_module()
    ids = {"2.5", "2.6"}
    assert live.line_of("", ids, "2.5") == "2.5"
    assert live.line_of("tools", ids, "2.5") == "2.5"
    assert live.line_of("ja/tools", ids, "2.5") == "2.5"
    assert live.line_of("2.6/tools", ids, "2.5") == "2.6"
    assert live.line_of("2.6/ja/tools", ids, "2.5") == "2.6"


def test_both_gates_place_a_page_in_the_same_line(tmp_path):
    """The selector gate answers the same question and must answer it the same way.

    Two gates disagreeing about which line a page is in would each be coherent
    about a different page: one would assert the selector of a page it thinks is
    2.6 while the other suppressed comparison for 2.5.
    """
    live = _docs_live_module()
    spec = importlib.util.spec_from_file_location(
        "check_version_selector",
        pathlib.Path(__file__).parent.parent / "scripts" / "check-version-selector.py",
    )
    selector = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(selector)

    ids, current = {"2.5", "2.6"}, "2.5"
    for relative in ("index.html", "tools/index.html", "ja/tools/index.html",
                     "2.6/index.html", "2.6/ja/tools/index.html"):
        page = tmp_path / relative
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text("x")
        where = page.parent.relative_to(tmp_path).as_posix()
        theirs = selector.line_of(page, tmp_path, ids, current)
        mine = live.line_of("" if where == "." else where, ids, current)
        assert mine == theirs, f"{relative}: docs-live says {mine}, selector says {theirs}"


def test_provenance_decides_lag_rather_than_the_clock(tmp_path):
    """Every verdict `verdicts()` can reach, and the reason for each.

    This is the part no pull request exercises — the workflow has no
    pull_request trigger by design — so it is pinned here or nowhere.
    """
    live = _docs_live_module()
    local = {"current": "2.5", "versions": [
        {"id": "2.5", "commit": "aaa"}, {"id": "2.6", "commit": "bbb"}]}

    same = {"versions": [{"id": "2.5", "commit": "aaa"}, {"id": "2.6", "commit": "bbb"}]}
    assert live.verdicts(local, same, {}, 48) == {"2.5": live.STRICT, "2.6": live.STRICT}

    behind = {"versions": [{"id": "2.5", "commit": "aaa"}, {"id": "2.6", "commit": "old"}]}
    assert live.verdicts(local, behind, {"2.6": 3.0}, 48)["2.6"] == live.LAGGING
    assert live.verdicts(local, behind, {"2.6": 90.0}, 48)["2.6"] == live.STALLED
    # An age this clone cannot compute must not decide the gate either way.
    assert live.verdicts(local, behind, {"2.6": None}, 48)["2.6"] == live.LAGGING

    without = {"versions": [{"id": "2.5", "commit": "aaa"}]}
    assert live.verdicts(local, without, {}, 48)["2.6"] == live.ABSENT

    # No manifest on the site at all: the pre-provenance behaviour, not a pass.
    assert live.verdicts(local, None, {}, 48) == {"2.5": live.STRICT, "2.6": live.STRICT}
    # A published entry carrying no commit is the same legacy case, per line.
    legacy = {"versions": [{"id": "2.5", "commit": ""}, {"id": "2.6", "commit": "bbb"}]}
    assert live.verdicts(local, legacy, {}, 48)["2.5"] == live.STRICT


def test_the_published_check_assembles_every_line_the_way_the_publisher_does(tmp_path):
    """It builds with the shared assembler, into the directory it then reads.

    A plain `mkdocs build` here would be the right tree for at most one line and
    would report every other line as entirely drifted; a second copy of the
    assembly would drift from the one that publishes and report the difference
    between two builders as drift in the site.
    """
    text = (pathlib.Path(__file__).parent.parent
            / ".github" / "workflows" / "docs-live.yml").read_text(encoding="utf-8")
    # Comments stripped first: this workflow explains in prose why it does not
    # run a single build, so a search over the whole file matches the sentence
    # saying so and fails on the explanation rather than on the command.
    executed = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    assert "mkdocs build" not in executed, (
        "docs-live builds a single tree again: it can only match one line that way"
    )
    written = re.search(r"build-all-versions\.py\s*\n?\s*--out (?P<dir>\S+)", text)
    read_back = re.search(r"check-docs-live\.py --site (?P<dir>\S+)", text)
    assert written and read_back, "the assemble/compare pair is no longer wired"
    assert written.group("dir") == read_back.group("dir")
    assert "fetch-depth: 0" in text, (
        "a shallow checkout carries neither the branches the assembly builds nor the "
        "commit dates the lag bound reads"
    )


# --------------------------------------------------------------------------------------
# Gate 16 (stale-double class): every embedding-client double offers what production calls.
#
# The recall path grew `embed_with_outcome()` so the failure side could ask whether a call
# was attempted. The test fixture's double followed; two benchmark doubles did not, and
# nothing said so until each harness was run and died with an AttributeError inside the
# very arm it exists to measure — one of them the equivalence gate that is supposed to
# certify the contiguous index. A double that offers less than the client is a harness
# that measures nothing, and it fails only when someone runs it by hand.
#
# The required surface is derived from production's own calls on `_embedding_client`,
# so the gate moves when the contract moves instead of listing a snapshot of it.
# --------------------------------------------------------------------------------------


# The request paths a double stands in for. server.py owns the client's lifecycle
# (initialize at startup, close at shutdown) and a harness installs its double after
# that boundary, so those two calls are not part of the surface a double must offer.
_EMBEDDING_REQUEST_PATH_MODULES = (
    "vector.py", "memory_handlers.py", "admin_handlers.py", "checks.py", "vector_backfill.py",
)


def _embedding_client_methods_production_calls() -> set[str]:
    names: set[str] = set()
    for source in (PKG / m for m in _EMBEDDING_REQUEST_PATH_MODULES):
        for match in re.finditer(r"_embedding_client\.([A-Za-z_]\w*)\s*\(", source.read_text(encoding="utf-8")):
            names.add(match.group(1))
    return names


def _embedding_client_doubles(paths):
    """(path, class name, method names) for every class that defines `embed`."""
    found = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            methods = {
                item.name
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            if "embed" in methods:
                found.append((path, node.name, methods))
    return found


def _embedding_double_paths():
    root = PKG.parent
    return sorted(root.glob("benchmarks/**/*.py")) + [root / "tests" / "conftest.py"]


def test_embedding_client_doubles_offer_what_production_calls():
    required = _embedding_client_methods_production_calls()
    assert "embed_with_outcome" in required, (
        "gate collapsed — production no longer calls embed_with_outcome, re-derive the class"
    )
    doubles = _embedding_client_doubles(_embedding_double_paths())
    assert len(doubles) >= 3, f"gate collapsed — expected the known doubles, found {doubles}"
    missing = {
        f"{path.relative_to(PKG.parent)}::{name}": sorted(required - methods)
        for path, name, methods in doubles
        if required - methods
    }
    assert not missing, (
        "an embedding-client double lacks a method production calls, so the harness that "
        f"uses it dies before reaching the path it measures: {missing}"
    )


def test_embedding_double_gate_has_teeth(tmp_path):
    stale = tmp_path / "stale_double.py"
    stale.write_text(
        "class Stale:\n"
        "    async def embed(self, texts):\n"
        "        return [[0.0]]\n",
        encoding="utf-8",
    )
    (path, name, methods), = _embedding_client_doubles([stale])
    assert name == "Stale"
    assert "embed_with_outcome" not in methods, "the gate must see a double that lacks the method"
    assert _embedding_client_methods_production_calls() - methods, (
        "the gate must report the missing surface for a double that offers only embed()"
    )


# ---------------------------------------------------------------------------
# Gate 16b (stale-double class, vector arm): every replacement of _search_vector
# accepts what the recall paths pass it.
#
# The benchmark accelerator rebinds `memory_handlers._search_vector` to its own
# coroutine. When the recall paths grew a keyword (`far_out`, the vector reach
# past the scan window) the production signature moved and the replacement did
# not: every `--fast` Track B run died on the first query with a TypeError, in
# the harness that exists to measure the recall path. Same class as Gate 16 —
# a double that no longer offers the surface production calls dies before the
# measurement — pinned at the signature so the drift is caught before a run.
# ---------------------------------------------------------------------------


def _function_param_names(fn: ast.AST) -> tuple[set[str], bool]:
    """Names a def accepts by keyword, and whether it takes **kwargs."""
    a = fn.args
    names = {p.arg for p in a.args + a.kwonlyargs}
    return names, a.kwarg is not None


def _production_search_vector_params() -> set[str]:
    tree = ast.parse((PKG / "vector.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_search_vector":
            names, _ = _function_param_names(node)
            return names - {"db"}
    raise AssertionError("gate collapsed — cpersona/vector.py no longer defines _search_vector")


def _search_vector_doubles(paths):
    found = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in (
                "search_vector",
                "_search_vector",
            ):
                names, has_kwargs = _function_param_names(node)
                found.append((path, node.name, names, has_kwargs))
    return found


def test_search_vector_doubles_accept_what_recall_passes():
    required = _production_search_vector_params()
    assert "far_out" in required, (
        "gate collapsed — production _search_vector no longer takes far_out, re-derive the class"
    )
    doubles = _search_vector_doubles(_embedding_double_paths())
    assert doubles, "gate collapsed — no _search_vector replacement found under benchmarks/"
    missing = {
        f"{path.relative_to(PKG.parent)}::{name}": sorted(required - names)
        for path, name, names, has_kwargs in doubles
        if not has_kwargs and required - names
    }
    assert not missing, (
        "a _search_vector replacement lacks a parameter the recall paths pass, so the "
        f"harness dies on its first query instead of measuring the path: {missing}"
    )


def test_search_vector_double_gate_has_teeth(tmp_path):
    stale = tmp_path / "stale_accel.py"
    stale.write_text(
        "class Stale:\n"
        "    async def search_vector(self, db, agent_id, query, limit, min_similarity=None):\n"
        "        return []\n",
        encoding="utf-8",
    )
    ((_, name, names, has_kwargs),) = _search_vector_doubles([stale])
    assert name == "search_vector" and not has_kwargs
    assert _production_search_vector_params() - names, (
        "the gate must report the missing surface for a double frozen at the old signature"
    )


# ---------------------------------------------------------------------------
# Gate 19: one place decides what becomes a stored vector.
#
# Callers used to each write `if embeddings and embeddings[0]:
# EmbeddingClient.pack_embedding(embeddings[0])`. That is a truthiness test, and
# it accepts a vector of NaNs. A NaN that reaches a BLOB is not recoverable by
# reading the row back: it scores against every query, and because the similarity
# floor is a `<` comparison a NaN does not fall below it, so the bad row stays and
# pushes good rows out. Five call sites each deciding this for themselves is five
# chances to get it wrong and one more with every caller added, which is the shape
# the 2.4.38 audit named — an invariant with no single place that enforces it.
# ---------------------------------------------------------------------------

_PACKER = "pack_" + "embedding"
_STORAGE_SEAM = "vector.py"


def _packer_call_sites(tree):
    """Every call to the float32 packer, by either spelling."""
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == _PACKER:
            owner = func.value.id if isinstance(func.value, ast.Name) else "?"
            hits.append((node.lineno, f"{owner}.{_PACKER}"))
        elif isinstance(func, ast.Name) and func.id == _PACKER:
            hits.append((node.lineno, _PACKER))
    return hits


def _storage_seam_files(root=None):
    """Every shipped module the gate applies to.

    Exemptions are decided on the path relative to the package root, for the same
    reason the pause gate does it: a ``vector.py`` added inside a sub-package later
    would be a second implementation, which is what this gate exists to catch.
    """
    root = PKG if root is None else root
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if _VENDORED_PKG in rel.parts or rel.as_posix() == _STORAGE_SEAM:
            continue
        yield path


def test_no_caller_packs_its_own_vector():
    hits = []
    for path in _storage_seam_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        hits.extend(f"{path.name}:{lineno} ({name})" for lineno, name in _packer_call_sites(tree))

    assert not hits, (
        f"these call sites pack a vector themselves instead of going through the "
        f"storage seam in cpersona/{_STORAGE_SEAM}: {hits}. Packing directly skips "
        "the check that the vector is non-empty, numeric, finite and float32-"
        "representable, and a vector that fails any of those is not recoverable "
        "once it is a BLOB. Use vector.pack_for_storage(v), which returns None when "
        "the vector must not be stored."
    )

    # The gate is only worth having while the seam it points at exists.
    from cpersona import vector as vector_module

    assert hasattr(vector_module, "pack_for_storage"), (
        f"cpersona/{_STORAGE_SEAM} no longer provides pack_for_storage; re-read the "
        "seam instead of deleting this gate"
    )


def test_packer_gate_has_teeth():
    """Both spellings are caught, and unrelated calls are not."""
    attribute_form = (
        f"from cpersona.{_VENDORED_PKG}.embedding_client import EmbeddingClient\n"
        "def store(v):\n"
        f"    return EmbeddingClient.{_PACKER}(v)\n"
    )
    assert _packer_call_sites(ast.parse(attribute_form)) == [(3, f"EmbeddingClient.{_PACKER}")]

    direct_form = (
        f"from cpersona.{_VENDORED_PKG}.embedding_client import {_PACKER}\n"
        "def store(v):\n"
        f"    return {_PACKER}(v)\n"
    )
    assert _packer_call_sites(ast.parse(direct_form)) == [(3, _PACKER)]

    # The one the finding is actually about: a new caller reintroducing the
    # truthiness test alongside its own pack.
    reintroduced = (
        "async def store(client, content):\n"
        "    e = await client.embed([content])\n"
        f"    return client.{_PACKER}(e[0]) if e and e[0] else None\n"
    )
    assert _packer_call_sites(ast.parse(reintroduced)) == [(3, f"client.{_PACKER}")]

    # Unpacking is a read; it is not this gate's business.
    unrelated = "def load(blob):\n    return EmbeddingClient.unpack_embedding(blob)\n"
    assert not _packer_call_sites(ast.parse(unrelated))

    # Going through the seam is what the gate is asking for.
    permitted = "def store(v):\n    return vector.pack_for_storage(v)\n"
    assert not _packer_call_sites(ast.parse(permitted))


def test_packer_gate_reaches_the_whole_package():
    """The scan is package-wide and exempts exactly the seam and the vendored tree."""
    scanned = {p.relative_to(PKG).as_posix() for p in _storage_seam_files()}
    assert "memory_handlers.py" in scanned and "checks.py" in scanned
    assert _STORAGE_SEAM not in scanned, "the seam itself must be exempt, or the gate flags its owner"
    assert not any(part.startswith("_vendored") for name in scanned for part in name.split("/")), (
        "the vendored tree is re-synced from another repository and is not this gate's to police"
    )
    assert len(scanned) >= len({p.name for p in PKG.glob("*.py")}) - 1


def test_the_storage_seam_exemption_is_one_path_not_a_file_name(tmp_path):
    """Only cpersona/vector.py is exempt — not every file so named.

    Asserted on a synthetic tree because the real package has no sub-package
    ``vector.py``, which is the point: a name-based exemption is invisible in-tree
    and stays invisible until the day someone adds one.
    """
    (tmp_path / "sub").mkdir()
    (tmp_path / _STORAGE_SEAM).write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "sub" / _STORAGE_SEAM).write_text("y = 2\n", encoding="utf-8")

    scanned = {p.relative_to(tmp_path).as_posix() for p in _storage_seam_files(tmp_path)}
    assert scanned == {f"sub/{_STORAGE_SEAM}"}, (
        "a second module named like the seam must stay in scope; it is a candidate "
        "second implementation, which is what the gate is for"
    )


# ---------------------------------------------------------------------------
# Gate: file creation goes through the permission seam (bug-289)
#
# Every file this package writes is either the corpus (the database and the
# -wal / -shm sidecars SQLite derives from it, an export, the embedding index)
# or something that decides who reaches it (the alias ledger, the calibration
# sidecar). Created through a bare open(path, "w") each lands at 0o666 & ~umask
# -- 0o644 under the default -- so on a shared host every local account can
# read the whole corpus. Measured on a live deployment before the fix: the
# database and both sidecars were 0o644.
#
# One call site out of eight got this right, which is exactly the shape of
# invariant a gate exists for: the rule was known, and seven writers did not
# know it. This is the same seam-ownership pattern as Gate 1 (the write lock)
# and the storage seam -- the fix is not "remember the mode", it is "there is
# one place that creates files".
# ---------------------------------------------------------------------------

_FILEPERMS_SEAM = "fileperms.py"

# tempfile.mkstemp / mkdtemp are 0600 / 0700 by their own documented contract,
# so a caller reaching for them is not bypassing anything and is not flagged.
_CREATION_CALLS = {"makedirs", "mkdir"}
_PATH_WRITE_METHODS = {"write_text", "write_bytes"}


def _writes_a_new_path(tree):
    """Every call that can bring a file or directory into existence.

    Read modes are not this gate's business: ``open(p)`` and ``open(p, "rb")``
    create nothing.
    """
    hits = []

    def mode_arg(node):
        if len(node.args) >= 2:
            return node.args[1]
        for kw in node.keywords:
            if kw.arg == "mode":
                return kw.value
        return None

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func

        if isinstance(func, ast.Name) and func.id == "open":
            arg = mode_arg(node)
            spelling = arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else ""
            if any(ch in spelling for ch in "wax"):
                hits.append((node.lineno, f'open(..., {spelling!r})'))
            continue

        if isinstance(func, ast.Attribute):
            owner = func.value.id if isinstance(func.value, ast.Name) else None
            if owner == "os" and func.attr in _CREATION_CALLS:
                hits.append((node.lineno, f"os.{func.attr}"))
            elif owner == "os" and func.attr == "open":
                hits.append((node.lineno, "os.open"))
            elif func.attr in _PATH_WRITE_METHODS:
                hits.append((node.lineno, f"Path.{func.attr}"))

    return hits


def _fileperms_seam_files(root=None):
    """Every shipped module the gate applies to.

    Exemptions are decided on the path relative to the package root, the way the
    pause and storage gates do it: a second ``fileperms.py`` under a sub-package
    would be a second implementation, which is what the gate is for.
    """
    root = PKG if root is None else root
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if _VENDORED_PKG in rel.parts or rel.as_posix() == _FILEPERMS_SEAM:
            continue
        yield path


def test_no_caller_creates_a_file_at_the_ambient_umask(tmp_path, monkeypatch):
    hits = []
    for path in _fileperms_seam_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        hits.extend(f"{path.name}:{lineno} ({name})" for lineno, name in _writes_a_new_path(tree))

    assert not hits, (
        f"these call sites create a file or directory without going through the "
        f"permission seam in cpersona/{_FILEPERMS_SEAM}: {hits}. A bare open(p, 'w') "
        "takes its mode from whichever shell started the process -- 0o644 under the "
        "default umask -- and everything this package writes is either the corpus or "
        "something that decides who reaches it. Use fileperms.open_private(p, mode) "
        "for a file this process writes, fileperms.create_private(p) for one another "
        "library will open by name, and fileperms.makedirs_private(d) for the "
        "directory either needs."
    )

    # The gate is only worth having while the seam it points at exists.
    from cpersona._vendored_mcp_common import fileperms as seam

    for name in ("open_private", "create_private", "makedirs_private"):
        assert hasattr(seam, name), (
            f"cpersona/{_FILEPERMS_SEAM} no longer provides {name}; re-read the seam "
            "instead of deleting this gate"
        )

    # The scan above cannot see a file that SQLite brings into existence: a
    # sqlite3.connect on a new path is not a spelling it flags, so a writer that
    # stops pre-creating its database stays green there while the file lands at
    # 0o644. The recall log opens a SQLite file of its own by name, so it is driven
    # for real under the default umask and its file mode is read back.
    if os.name == "posix":
        import stat

        from cpersona import config, recall_log

        monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "store.db"))
        log = pathlib.Path(recall_log.log_path())
        assert not log.exists()

        previous = os.umask(0o022)
        try:
            written = recall_log.write(
                tool="recall", agent_id="gate", project_id=None, channel="", deep=False,
                query="q", args={}, returned=[], ms=1.0, trace={},
            )
        finally:
            os.umask(previous)

        # A write that failed would leave no file, and the mode below would be unread.
        assert written is True, "the recall log write itself failed; no mode was measured"
        mode = stat.S_IMODE(log.stat().st_mode)
        assert mode == 0o600, (
            f"the recall log was created at {oct(mode)} under umask 022; it carries "
            "every query this server answered and must be owner-only"
        )


def test_fileperms_gate_has_teeth():
    """Each creating spelling is caught, and reads are not."""
    assert _writes_a_new_path(ast.parse('f = open(p, "w")\n')) == [(1, "open(..., 'w')")]
    assert _writes_a_new_path(ast.parse('f = open(p, "wb")\n')) == [(1, "open(..., 'wb')")]
    assert _writes_a_new_path(ast.parse('f = open(p, mode="a")\n')) == [(1, "open(..., 'a')")]
    assert _writes_a_new_path(ast.parse("os.makedirs(d, exist_ok=True)\n")) == [(1, "os.makedirs")]
    assert _writes_a_new_path(ast.parse("os.mkdir(d)\n")) == [(1, "os.mkdir")]
    assert _writes_a_new_path(ast.parse("fd = os.open(p, flags, 0o600)\n")) == [(1, "os.open")]
    assert _writes_a_new_path(ast.parse("Path(p).write_text(body)\n")) == [(1, "Path.write_text")]
    assert _writes_a_new_path(ast.parse("Path(p).write_bytes(blob)\n")) == [(1, "Path.write_bytes")]

    # Reads create nothing.
    assert not _writes_a_new_path(ast.parse('f = open(p)\n'))
    assert not _writes_a_new_path(ast.parse('f = open(p, "rb")\n'))
    assert not _writes_a_new_path(ast.parse('f = open(p, encoding="utf-8")\n'))

    # The one the finding is actually about: a new export-shaped writer that
    # remembers the temp-file dance and forgets the mode.
    reintroduced = (
        "def dump(rows, dest):\n"
        "    tmp = dest + '.tmp'\n"
        '    with open(tmp, "w", encoding="utf-8") as f:\n'
        "        f.write(rows)\n"
        "    os.replace(tmp, dest)\n"
    )
    assert _writes_a_new_path(ast.parse(reintroduced)) == [(3, "open(..., 'w')")]

    # Going through the seam is what the gate is asking for. So is mkstemp,
    # which is 0600 by its own contract -- the alias ledger has always used it.
    permitted = (
        'with fileperms.open_private(tmp, "w") as f:\n'
        "    f.write(payload)\n"
        "fileperms.makedirs_private(d)\n"
        "fileperms.create_private(db)\n"
        "fd, tmp = tempfile.mkstemp(dir=d, prefix='.x.')\n"
        "os.fchmod(fd, fileperms.PRIVATE_FILE_MODE)\n"
    )
    assert not _writes_a_new_path(ast.parse(permitted))


def test_fileperms_gate_reaches_the_whole_package():
    """The scan is package-wide and exempts exactly the seam and the vendored tree."""
    scanned = {p.relative_to(PKG).as_posix() for p in _fileperms_seam_files()}
    assert "database.py" in scanned and "admin_handlers.py" in scanned
    assert "vector_index.py" in scanned and "update_check.py" in scanned
    assert _FILEPERMS_SEAM not in scanned, (
        "the seam itself must be exempt, or the gate flags its own owner"
    )
    assert not any(part.startswith("_vendored") for name in scanned for part in name.split("/")), (
        "the vendored tree is re-synced from another repository and is not this gate's to police"
    )
    assert len(scanned) >= len({p.name for p in PKG.glob("*.py")}) - 1


# --------------------------------------------------------------------------------------
# Gate 10c: the CLAUDE.md policy block stays inside the budget its own standard sets.
#
# docs/CLAUDE_MD_POLICY_STANDARD.md rule 4 caps the block at 40 lines between the markers,
# and rule 5 requires a version on the BEGIN marker. Neither was measured anywhere: plugin/skills/
# is outside the documentation site, so no docs gate reads this file, and the block had
# reached 51 lines under a standard that says 40 — the drift a budget with no instrument
# always gets. The number is the point of the rule, not decoration: this block is pasted
# into a user's CLAUDE.md and paid for in every session they run.
#
# The version is checked here too, because an edited block that keeps its old vN is
# invisible to the skill's own upgrade path — it replaces a block only when it recognises
# the marker as older than what it ships.
# --------------------------------------------------------------------------------------


POLICY_BLOCK_MAX_LINES = 40


def _policy_block():
    import re

    page = PKG.parent / "plugin" / "skills" / "cpersona-setup" / "references" / "policy-block.md"
    skill = page.read_text(encoding="utf-8")
    begin = re.search(r"<!-- BEGIN cpersona-policy (v\d+)[^>]*-->", skill)
    assert begin, "the shipped skill no longer contains a cpersona-policy BEGIN marker"
    end = skill.index("<!-- END cpersona-policy -->", begin.end())
    return begin.group(1), skill[begin.end():end].strip("\n").split("\n")


def test_policy_block_fits_the_budget_its_standard_sets():
    version, lines = _policy_block()
    assert version.startswith("v") and version[1:].isdigit(), (
        f"the BEGIN marker must carry a version the skill can compare: {version!r}"
    )
    assert len(lines) <= POLICY_BLOCK_MAX_LINES, (
        f"the CLAUDE.md policy block is {len(lines)} lines between its markers, over the "
        f"{POLICY_BLOCK_MAX_LINES} that docs/CLAUDE_MD_POLICY_STANDARD.md rule 4 allows. "
        "Every line is paid for in every session of every user who pastes it: move the "
        "explanation into the skill and leave a pointer, rather than raising this number."
    )
    assert lines, "gate collapsed — the policy block is empty"


# ---------------------------------------------------------------------------
# Gate 20: one place decides how far ahead of the clock is too far (N-03).
#
# A caller-supplied `timestamp` is judged at two write seams and again by a
# health check, and each of them could spell out its own comparison against the
# clock. They must not, for the reason Gate 19 exists: an invariant that every
# call site restates is an invariant with no single place that enforces it, and
# the restatements drift one at a time. Here the drift is silent in a specific
# way — a seam using a slightly different allowance does not fail, it just
# accepts rows the check then reports, or reports rows the seam accepted.
#
# The claim is narrow enough to be exact: the ALLOWANCE is readable in one
# module. `utils.future_timestamp_issue` and `utils.future_timestamp_boundary`
# are the two answers built from it — one for callers comparing in Python, one
# for callers comparing in SQL — and everything else asks them.
#
# Names are matched as AST identifiers rather than as text, so the prose that
# explains this invariant (which necessarily names the setting) cannot trip it.
# The first draft of this gate scanned string literals and matched its own
# docstrings.
# ---------------------------------------------------------------------------

_ALLOWANCE = "FUTURE_TIMESTAMP_" + "SKEW_SECONDS"
_ALLOWANCE_OWNERS = ("config.py", "utils.py")


def _allowance_reads(tree):
    """Every identifier reference to the allowance, by either spelling."""
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == _ALLOWANCE:
            hits.append((node.lineno, _ALLOWANCE))
        elif isinstance(node, ast.Attribute) and node.attr == _ALLOWANCE:
            owner = node.value.id if isinstance(node.value, ast.Name) else "?"
            hits.append((node.lineno, f"{owner}.{_ALLOWANCE}"))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == _ALLOWANCE:
                    hits.append((node.lineno, f"from {node.module} import {_ALLOWANCE}"))
    return hits


def test_only_one_module_reads_the_future_timestamp_allowance():
    offenders = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(PKG)
        if _VENDORED_PKG in rel.parts or rel.as_posix() in _ALLOWANCE_OWNERS:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(
            f"{rel.as_posix()}:{lineno} ({name})" for lineno, name in _allowance_reads(tree)
        )

    assert not offenders, (
        f"these sites read {_ALLOWANCE} themselves instead of asking the seam that "
        f"owns it: {offenders}. A seam with its own copy of the allowance drifts "
        "silently — it accepts rows the health check then reports, or reports rows "
        "it accepted. Call utils.future_timestamp_issue(ts) when comparing in "
        "Python, or utils.future_timestamp_boundary() when comparing in SQL."
    )

    # The gate is only worth having while the seam it points at exists.
    from cpersona import utils as utils_module

    for name in ("future_timestamp_issue", "future_timestamp_boundary"):
        assert hasattr(utils_module, name), (
            f"cpersona/utils.py no longer provides {name}; re-read the seam instead "
            "of deleting this gate"
        )


def test_allowance_gate_has_teeth():
    """Known positives for each spelling, and a known negative.

    Without this, a gate that silently stopped matching would look exactly like a
    codebase with no offenders — the state it is supposed to certify.
    """
    imported = (
        f"from cpersona.config import {_ALLOWANCE}\n"
        "def judge(ahead):\n"
        f"    return ahead > {_ALLOWANCE}\n"
    )
    assert _allowance_reads(ast.parse(imported)) == [
        (1, f"from cpersona.config import {_ALLOWANCE}"),
        (3, _ALLOWANCE),
    ]

    qualified = (
        "from cpersona import config\n"
        "def judge(ahead):\n"
        f"    return ahead > config.{_ALLOWANCE}\n"
    )
    assert _allowance_reads(ast.parse(qualified)) == [(3, f"config.{_ALLOWANCE}")]

    # The shape that must NOT be reported: asking the seam.
    asking = (
        "from cpersona.utils import future_timestamp_issue\n"
        "def judge(ts):\n"
        "    return future_timestamp_issue(ts) is not None\n"
    )
    assert _allowance_reads(ast.parse(asking)) == []

    # And prose naming the setting is not a read.
    prose = f'"""The allowance is {_ALLOWANCE}, in seconds."""\n'
    assert _allowance_reads(ast.parse(prose)) == []


# --------------------------------------------------------------------------------------
# Gate 8b (bug-306): pause_persistence's description says the right thing, not just
# enough things.
#
# Gate 8 above is a COMPLETENESS check and says so in its own comment: "The gate cannot
# verify the prose is TRUE, but it can verify it is COMPLETE." That was measured to be
# exactly as weak as it sounds -- inverting the blast-radius sentence, so the text claims
# a keyless pause reaches nobody else when in fact every keyless caller shares one
# bucket, left the whole suite green. The tool names were untouched, so Gate 8 had
# nothing to say.
#
# Truth in general is not mechanically checkable, but THIS claim is: the description
# names the two scope values a caller branches on, and `session._scope` decides them.
# So the two can be read against each other. The pairing is what carries the meaning --
# which word goes with a declared key and which with an omitted one -- and pairing is
# what an inversion breaks while leaving both words present.
# --------------------------------------------------------------------------------------


def _pause_description() -> str:
    from cpersona import server

    return next(t.description for t in server.registry._tools if t.name == "pause_persistence")


def test_pause_description_pairs_each_scope_with_the_key_that_produces_it():
    from cpersona import session

    keyed_scope = session.pause_status_for("some-declared-key", True)["scope"]
    keyless_scope = session.pause_status_for("", False)["scope"]
    assert keyed_scope != keyless_scope, (
        "the implementation no longer distinguishes the two cases, so the description "
        "cannot be checked against it — this gate has lost its subject"
    )

    description = _pause_description()
    for scope in (keyed_scope, keyless_scope):
        assert f'`scope: "{scope}"`' in description, (
            f"pause_persistence's description never names the scope value {scope!r} that "
            "pause_status_for returns, so a caller cannot learn which value to branch on"
        )

    # The sentence that tells an operator what happens when they DO NOT declare a key
    # must name the keyless scope, and must not name the keyed one: that inversion is
    # the whole defect, and both halves are needed to catch it in either direction.
    omit_sentence = description[description.index("Omit") :]
    omit_sentence = omit_sentence[: omit_sentence.index("Under stdio")]
    assert f'`scope: "{keyless_scope}"`' in omit_sentence, (
        "the description's 'Omit it and ...' sentence does not name the scope an omitted "
        f"key actually produces ({keyless_scope!r}); it tells an operator the opposite of "
        "what pause_status_for will report"
    )
    assert f'`scope: "{keyed_scope}"`' not in omit_sentence, (
        f"the 'Omit it and ...' sentence claims the {keyed_scope!r} scope, which is what a "
        "DECLARED key produces — the two cases are swapped"
    )


# --------------------------------------------------------------------------------------
# Gate 8c (bug-307): store's `content` description states the refusal contract, and the
# handler is what decides whether that statement is true.
#
# The wording was corrected once (bug-162: empty content is refused, not stored) and then
# left unpinned. Rewriting it to say the opposite -- "Empty content is accepted and stored
# as an empty row" -- was measured against the full suite and passed. A tool description is
# the only contract an MCP caller reads, so a false one is not a documentation problem: it
# is the published behaviour disagreeing with the real one, discovered by the caller.
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_store_content_description_matches_what_empty_content_actually_does():
    from cpersona import memory_handlers, server, session

    session.reset_pauses_for_tests()
    refusal = await memory_handlers.do_store("agent.gate8c", {"content": "   "})
    assert refusal["ok"] is False and refusal["result"] == "rejected", (
        "the handler no longer refuses whitespace-only content, so the description this "
        f"gate checks is describing something else: {refusal}"
    )

    store_tool = next(t for t in server.registry._tools if t.name == "store")
    # 2.6.6: the described content is the top-level one; message.content is typed only.
    content_desc = store_tool.inputSchema["properties"]["content"]["description"]
    assert "refused" in content_desc, (
        "store's content description no longer says the input is REFUSED, but do_store "
        "still refuses it — a caller reading the schema expects a row that never appears"
    )
    for token in ("ok:false", "result:'rejected'"):
        assert token in content_desc, (
            f"store's content description does not name {token!r}, which is the field a "
            "caller has to branch on to notice the refusal"
        )


# ---------------------------------------------------------------------------
# bug-410 — nothing tied a tool's declared schema to the args it is built from.
# ---------------------------------------------------------------------------
#
# The registry builds a handler's positional arguments from the `params` list
# alone, while the `schema` beside it is a separate hand-written artifact, so an
# entry can be dropped from one and stay advertised in the other. Every
# session_key test calls its handler directly with the keyword and no test
# dispatches a real tool call carrying the argument, so: delete session_key from
# store's params and a client that armed a keyed pause keeps sending it, the
# handler receives the empty default, and the write lands in the shared bucket
# during a pause that still reports itself as session-scoped -- with the whole
# suite green.
#
# The two lists are read where they are written. The registry keeps the Tool but
# not the params, so an inspection of the live registry can only see one half;
# the pairs exist together only at the registration sites in server.py.


def _registration_sites():
    """(tool name, schema property names, params keys) for every registration."""
    import ast

    tree = ast.parse((PKG / "server.py").read_text(encoding="utf-8"))
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
            continue
        if call.func.attr not in ("auto_tool", "tool"):
            continue
        assert len(call.args) > 4, ast.dump(call)[:200]
        name = call.args[0].value
        schema, params = call.args[2], call.args[4]
        assert isinstance(schema, ast.Dict) and isinstance(params, ast.List), (
            f"{name}: this gate reads the literals at the registration site; one of "
            "them is no longer a literal, so the gate has stopped seeing this tool"
        )
        properties: list[str] = []
        for key, value in zip(schema.keys, schema.values):
            if isinstance(key, ast.Constant) and key.value == "properties":
                assert isinstance(value, ast.Dict), name
                properties = [k.value for k in value.keys if isinstance(k, ast.Constant)]
        keys = [e.elts[0].value for e in params.elts if isinstance(e, ast.Tuple)]
        assert len(keys) == len(params.elts), f"{name}: a params entry is not a literal tuple"
        yield name, properties, keys


def test_every_declared_property_is_actually_extracted():
    """A property advertised with no params entry is an argument silently dropped."""
    for name, properties, keys in _registration_sites():
        undelivered = sorted(set(properties) - set(keys))
        assert not undelivered, (
            f"{name} declares {undelivered} in its schema but does not extract them: a "
            "client sending one gets the handler's default instead, with no error"
        )


def test_every_extracted_argument_is_actually_declared():
    """The other direction: an argument no caller can discover from the schema."""
    for name, properties, keys in _registration_sites():
        undeclared = sorted(set(keys) - set(properties))
        assert not undeclared, (
            f"{name} extracts {undeclared} but declares neither in its schema, so no "
            "client can learn to send them"
        )


def test_the_gate_sees_every_registered_tool():
    """Otherwise a tool could pass by being invisible to the reader above."""
    from cpersona import server

    seen = {name for name, _p, _k in _registration_sites()}
    registered = {tool.name for tool in server.registry._tools}
    # A tool registered only under a setting is in the source either way; with its
    # setting off it is absent from the registry by design (checked on, below).
    seen -= set(server.SETTING_GATED_TOOLS) - registered

    assert seen == registered, (
        f"registration sites and the live registry disagree: only-in-source="
        f"{sorted(seen - registered)}, only-in-registry={sorted(registered - seen)}"
    )


# --------------------------------------------------------------------------------------
# Gate 21 (evidence records): an invalid measurement run says so in its data, and only
# an invalid run does.
#
# benchmarks/measurements/README.md keeps invalid runs on purpose and puts the warning
# in the data, not in the directory name: a suffix does not survive a file being copied,
# and `jq .mean_ndcg_at_10 **/LongMemEval.json` returns a valid figure and an invalid one
# with nothing to tell them apart. That rule was held by whoever committed the next
# invalid run remembering it, and it was not always remembered: a run committed under an
# `.INVALID-` name carried none of the three fields.
#
# The gate ties the name to the data in both directions:
# - every JSON file under a directory whose name marks the run invalid (`.INVALID-*` /
#   `.CLAMPED-*`) carries `invalid: true`, a non-empty `invalid_reason` and a
#   `superseded_by` key -- at the top level and on every object inside it that carries a
#   score, so a reader who flattens a summary's per-task list still meets the warning
#   beside the figure;
# - `superseded_by` names a run directory that exists here and is not itself invalid, or
#   is null when nothing has replaced the run yet;
# - no JSON file anywhere else here carries `invalid`, so a run cannot be invalid in its
#   data while its name presents it as a result.
# --------------------------------------------------------------------------------------

MEASUREMENTS = pathlib.Path(__file__).parent.parent / "benchmarks" / "measurements"
_INVALID_RUN_NAME = re.compile(r"\.(INVALID|CLAMPED)-")
_SCORE_KEYS = ("mean_ndcg_at_10", "overall_mean")
_INVALID_FIELDS = ("invalid", "invalid_reason", "superseded_by")


def _score_bearing_objects(doc):
    """The top-level object, then every object below it that carries a score."""
    found = []

    def walk(node, where):
        if isinstance(node, dict):
            if where == "$" or any(key in node for key in _SCORE_KEYS):
                found.append((where, node))
            for key, value in node.items():
                walk(value, f"{where}.{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{where}[{index}]")

    walk(doc, "$")
    return found


def _is_invalid_run(path, root):
    return any(_INVALID_RUN_NAME.search(part) for part in path.relative_to(root).parts[:-1])


def _invalid_run_violations(root):
    """Every place under ``root`` where a run's name and its data disagree."""
    import json

    violations = []
    for path in sorted(root.rglob("*.json")):
        rel = path.relative_to(root).as_posix()
        doc = json.loads(path.read_text(encoding="utf-8"))
        marked = _is_invalid_run(path, root)
        for where, obj in _score_bearing_objects(doc):
            if not marked:
                if "invalid" in obj:
                    violations.append(
                        f"{rel} {where}: carries `invalid` but its directory name does not "
                        "mark the run invalid"
                    )
                continue
            missing = [field for field in _INVALID_FIELDS if field not in obj]
            if missing:
                violations.append(f"{rel} {where}: missing {missing}")
                continue
            if obj["invalid"] is not True:
                violations.append(f"{rel} {where}: `invalid` is {obj['invalid']!r}, not true")
            reason = obj["invalid_reason"]
            if not isinstance(reason, str) or not reason.strip():
                violations.append(f"{rel} {where}: `invalid_reason` is empty")
            target = obj["superseded_by"]
            if target is None:
                continue
            target_dir = root / target if isinstance(target, str) and target else None
            if target_dir is None or not target_dir.is_dir():
                violations.append(
                    f"{rel} {where}: `superseded_by` {target!r} is not a run directory here"
                )
            elif _INVALID_RUN_NAME.search(target):
                violations.append(
                    f"{rel} {where}: `superseded_by` {target!r} is itself an invalid run"
                )
    return violations


def test_invalid_runs_say_so_in_their_data():
    marked_dirs = sorted(
        d for d in MEASUREMENTS.rglob("*") if d.is_dir() and _INVALID_RUN_NAME.search(d.name)
    )
    # A gate that found no invalid run would pass for the same reason it passes on a
    # repository with nothing to check.
    assert marked_dirs, f"no `.INVALID-*` / `.CLAMPED-*` directory found under {MEASUREMENTS}"
    for d in marked_dirs:
        assert any(d.rglob("*.json")), f"{d.name} is marked invalid but holds no JSON record"

    violations = _invalid_run_violations(MEASUREMENTS)
    assert not violations, (
        "a run's name and its data disagree about whether it is valid "
        "(benchmarks/measurements/README.md, 'Why invalid runs are kept'):\n  "
        + "\n  ".join(violations)
    )


def test_invalid_run_gate_has_teeth(tmp_path):
    """Known positives for each rule, and the complete shapes that must pass."""
    import json

    def write(rel, doc):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf-8")

    marker = {"invalid": True, "invalid_reason": "why", "superseded_by": "run_a"}
    write("run_a/Task.json", {"mean_ndcg_at_10": 80.0})
    write("run_a.INVALID-x/Task.json", {"mean_ndcg_at_10": 40.0, **marker})
    write(
        "run_a.INVALID-x/summary.json",
        {"overall_mean": 40.0, **marker, "tasks": [{"mean_ndcg_at_10": 40.0, **marker}]},
    )
    write("run_b.CLAMPED-y/Task.json", {"mean_ndcg_at_10": 40.0, **marker, "superseded_by": None})
    assert _invalid_run_violations(tmp_path) == []

    # A field missing at the top level.
    write("run_a.INVALID-x/Task.json", {"mean_ndcg_at_10": 40.0, "invalid": True,
                                        "invalid_reason": "why"})
    assert _invalid_run_violations(tmp_path) == [
        "run_a.INVALID-x/Task.json $: missing ['superseded_by']"
    ]
    write("run_a.INVALID-x/Task.json", {"mean_ndcg_at_10": 40.0, **marker})

    # Present at the top of a summary, absent beside a per-task figure.
    write("run_a.INVALID-x/summary.json",
          {"overall_mean": 40.0, **marker, "tasks": [{"mean_ndcg_at_10": 40.0}]})
    assert _invalid_run_violations(tmp_path) == [
        "run_a.INVALID-x/summary.json $.tasks[0]: missing "
        "['invalid', 'invalid_reason', 'superseded_by']"
    ]
    write("run_a.INVALID-x/summary.json",
          {"overall_mean": 40.0, **marker, "tasks": [{"mean_ndcg_at_10": 40.0, **marker}]})

    # Present but not saying what it must.
    write("run_a.INVALID-x/Task.json", {"mean_ndcg_at_10": 40.0, **marker, "invalid": "yes",
                                        "invalid_reason": " "})
    assert _invalid_run_violations(tmp_path) == [
        "run_a.INVALID-x/Task.json $: `invalid` is 'yes', not true",
        "run_a.INVALID-x/Task.json $: `invalid_reason` is empty",
    ]

    # Superseded by a run that does not exist, or by another invalid run.
    write("run_a.INVALID-x/Task.json", {"mean_ndcg_at_10": 40.0, **marker,
                                        "superseded_by": "run_z"})
    write("run_b.CLAMPED-y/Task.json", {"mean_ndcg_at_10": 40.0, **marker,
                                        "superseded_by": "run_a.INVALID-x"})
    assert _invalid_run_violations(tmp_path) == [
        "run_a.INVALID-x/Task.json $: `superseded_by` 'run_z' is not a run directory here",
        "run_b.CLAMPED-y/Task.json $: `superseded_by` 'run_a.INVALID-x' is itself an "
        "invalid run",
    ]
    write("run_a.INVALID-x/Task.json", {"mean_ndcg_at_10": 40.0, **marker})
    write("run_b.CLAMPED-y/Task.json", {"mean_ndcg_at_10": 40.0, **marker})

    # The other direction: a run whose name presents it as a result.
    write("run_a/Task.json", {"mean_ndcg_at_10": 80.0, "invalid": True})
    assert _invalid_run_violations(tmp_path) == [
        "run_a/Task.json $: carries `invalid` but its directory name does not mark the "
        "run invalid"
    ]
