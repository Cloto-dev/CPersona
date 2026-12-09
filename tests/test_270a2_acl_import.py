"""Regression tests for the ACL guard's reading of files in the export directory.

  bug-984   With CPERSONA_EXPORT_DIR set, the guard read and parsed the whole
            import file to compute what it demands before it checked any grant,
            and the denial details asked the demands again, so one refused call
            read the file up to three times. A caller that may not write the
            target agent now has its call refused before the file is opened,
            and a call that gets past that reads the file once.
  bug-997   A denial raised by the file at the path named the agent the file
            belongs to, though the caller may not read that agent. The denial
            keeps its error code and the level required, and no longer names
            an agent the caller cannot read.
"""

import json

import pytest

from cpersona import acl, admin_handlers, aliases, config

ALPHA = "u11.alpha"
BETA = "u11.beta"
ISSUER = "https://auth.example.com"
SUBJECT_CLIENT = f"oauth:{ISSUER}:u11-client"


@pytest.fixture(autouse=True)
def _reset_acl():
    yield
    acl.activate(None)
    acl.activate_ledger(None)


@pytest.fixture
def exports(tmp_path, monkeypatch):
    root = tmp_path / "exports"
    root.mkdir()
    monkeypatch.setattr(config, "EXPORT_DIR", str(root))
    return root


@pytest.fixture
def reads(monkeypatch):
    """Count the guard's reads of an import file."""
    calls = []
    real = admin_handlers.import_file_agents

    def counting(input_path):
        calls.append(input_path)
        return real(input_path)

    monkeypatch.setattr(admin_handlers, "import_file_agents", counting)
    return calls


def _write_export(path, header_agent, record_agent):
    path.write_text(
        json.dumps({"_type": "header", "agent_id": header_agent, "memory_count": 1})
        + "\n"
        + json.dumps({"_type": "memory", "agent_id": record_agent, "content": "x"})
        + "\n",
        encoding="utf-8",
    )
    return str(path)


def _activate_static():
    acl.activate(
        acl.AclConfig(
            grants_by_client={
                "ca": {ALPHA: acl.PERM_WRITE},
                "reader": {ALPHA: acl.PERM_WRITE, BETA: acl.PERM_READ},
            },
            token_entries=(("tok-ca", "ca"), ("tok-reader", "reader")),
        )
    )


def _activate_per_subject(tmp_path):
    acl.activate(
        acl.AclConfig(
            grants_by_client={SUBJECT_CLIENT: {"*": acl.PERM_WRITE}},
            token_entries=(),
            per_subject_clients=frozenset({SUBJECT_CLIENT}),
        )
    )
    acl.activate_ledger(aliases.AliasLedger(str(tmp_path / "alias_ledger.json")))


async def _stub_handler(arguments):
    return {"ok": True}


async def _call(principal, tool, arguments):
    guarded = acl._wrap(tool, _stub_handler)
    token = acl.set_principal(principal)
    try:
        return await guarded(arguments)
    finally:
        acl.reset_principal(token)


def _subject(name="user-1"):
    return acl.Principal(client_id=SUBJECT_CLIENT, issuer=ISSUER, subject=name)


# ---------------------------------------------------------------------------
# bug-984: the agent scope is authorized before the file is read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_984_a_client_with_no_grant_table_entry_does_not_make_the_guard_read_the_file(exports, reads):
    path = _write_export(exports / "backup.jsonl", BETA, BETA)
    _activate_static()

    denied = await _call(acl.Principal("stranger"), "import_memories", {"input_path": path, "target_agent_id": ALPHA})

    assert denied["ok"] is False and denied["error"] == "permission_denied", denied
    assert reads == [], f"the guard read the import file {len(reads)} time(s) for a client with no grants"


@pytest.mark.asyncio
async def test_bug_984_a_target_the_client_may_not_write_is_refused_before_the_file_is_read(exports, reads):
    path = _write_export(exports / "backup.jsonl", BETA, BETA)
    _activate_static()

    denied = await _call(acl.Principal("ca"), "import_memories", {"input_path": path, "target_agent_id": "u11.other"})

    assert denied["ok"] is False and denied["error"] == "permission_denied", denied
    assert denied.get("agent_id") == "u11.other" and denied.get("required") == "read-write", denied
    assert reads == [], f"the guard read the import file {len(reads)} time(s) before refusing the target"


@pytest.mark.asyncio
async def test_bug_984_a_per_subject_target_outside_the_subjects_space_is_refused_before_the_file_is_read(
    tmp_path, exports, reads
):
    path = _write_export(exports / "backup.jsonl", BETA, BETA)
    _activate_per_subject(tmp_path)

    denied = await _call(_subject(), "import_memories", {"input_path": path, "target_agent_id": "u11.other"})

    assert denied["ok"] is False and denied["error"] == "permission_denied", denied
    assert '"@me"' in denied["detail"], "the refusal of a foreign target still advises the caller's own space"
    assert reads == [], f"the guard read the import file {len(reads)} time(s) before refusing the target"


@pytest.mark.asyncio
async def test_bug_984_a_refusal_the_file_raises_reads_the_file_once(exports, reads):
    """An export of every agent: the denial's details ask the demands twice more."""
    path = _write_export(exports / "everyone.jsonl", "", BETA)
    _activate_static()

    denied = await _call(acl.Principal("ca"), "import_memories", {"input_path": path, "target_agent_id": ALPHA})

    assert denied["ok"] is False and denied.get("agent_id") == acl.WILDCARD, denied
    assert "belongs to every agent" in denied["detail"], denied["detail"]
    assert len(reads) == 1, f"one refused call read the import file {len(reads)} times"


@pytest.mark.asyncio
async def test_bug_984_a_per_subject_refusal_the_file_raises_reads_the_file_once(tmp_path, exports, reads):
    path = _write_export(exports / "backup.jsonl", BETA, BETA)
    _activate_per_subject(tmp_path)

    denied = await _call(_subject(), "import_memories", {"input_path": path, "target_agent_id": "@me"})

    assert denied["ok"] is False and denied["error"] == "permission_denied", denied
    assert "file at the path" in denied["detail"], denied["detail"]
    assert len(reads) == 1, f"one refused call read the import file {len(reads)} times"


@pytest.mark.asyncio
async def test_bug_984_an_authorized_target_still_has_the_file_checked(exports, reads):
    """Control: authorizing the scope first does not skip what the file demands."""
    own = _write_export(exports / "own.jsonl", ALPHA, ALPHA)
    foreign = _write_export(exports / "backup.jsonl", BETA, BETA)
    _activate_static()

    allowed = await _call(acl.Principal("ca"), "import_memories", {"input_path": own, "target_agent_id": ALPHA})
    assert allowed == {"ok": True}, allowed
    assert len(reads) == 1

    denied = await _call(acl.Principal("ca"), "import_memories", {"input_path": foreign, "target_agent_id": ALPHA})
    assert denied["ok"] is False and denied["error"] == "permission_denied", denied
    assert denied.get("required") == "read", denied
    assert len(reads) == 2


# ---------------------------------------------------------------------------
# bug-997: a denial the file raises does not name an agent the caller cannot read
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_997_an_import_denial_does_not_name_the_files_agent(exports):
    path = _write_export(exports / "backup.jsonl", BETA, BETA)
    _activate_static()

    denied = await _call(
        acl.Principal("ca"), "import_memories", {"input_path": path, "target_agent_id": ALPHA, "dry_run": True}
    )

    assert denied["ok"] is False and denied["error"] == "permission_denied", denied
    assert denied.get("required") == "read", denied
    assert BETA not in json.dumps(denied), f"the denial names an agent the caller cannot read: {denied}"
    assert "file at the path" in denied["detail"], denied["detail"]


@pytest.mark.asyncio
async def test_bug_997_an_export_denial_does_not_name_the_owner_of_the_file_it_would_replace(exports):
    path = _write_export(exports / "backup.jsonl", BETA, BETA)
    _activate_static()

    denied = await _call(acl.Principal("ca"), "export_memories", {"agent_id": ALPHA, "output_path": path})

    assert denied["ok"] is False and denied["error"] == "permission_denied", denied
    assert denied.get("required") == "read-write", denied
    assert BETA not in json.dumps(denied), f"the denial names an agent the caller cannot read: {denied}"
    assert "file at the path" in denied["detail"], denied["detail"]


@pytest.mark.asyncio
async def test_bug_997_an_export_denial_still_names_an_owner_the_caller_can_read(exports):
    """Control: an agent the caller may read is no secret to it."""
    path = _write_export(exports / "backup.jsonl", BETA, BETA)
    _activate_static()

    denied = await _call(acl.Principal("reader"), "export_memories", {"agent_id": ALPHA, "output_path": path})

    assert denied["ok"] is False and denied["error"] == "permission_denied", denied
    assert denied.get("agent_id") == BETA and denied.get("required") == "read-write", denied


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("import_memories", {"target_agent_id": "@me", "input_path": "backup.jsonl"}),
        ("export_memories", {"agent_id": "@me", "output_path": "backup.jsonl"}),
    ],
)
async def test_bug_997_a_per_subject_denial_does_not_name_the_files_agent(tmp_path, exports, tool, arguments):
    path_key = "input_path" if "input_path" in arguments else "output_path"
    arguments = {**arguments, path_key: _write_export(exports / arguments[path_key], BETA, BETA)}
    _activate_per_subject(tmp_path)

    denied = await _call(_subject(), tool, arguments)

    assert denied["ok"] is False and denied["error"] == "permission_denied", denied
    assert BETA not in json.dumps(denied), f"the denial names an agent outside the subject's space: {denied}"
    assert "@me" not in denied["detail"], denied["detail"]
    assert "file at the path" in denied["detail"], denied["detail"]
