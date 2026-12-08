"""Host details stay with the callers whose grant covers every agent.

Three answers told a caller holding one agent something about the whole host:

* check_health scoped to one agent reported the size of the database file, which
  holds every agent's records (bug-992);
* the update notice on recall, and the update finding in check_health, carried the
  install command, which spells out the interpreter's and the checkout's paths
  (bug-1002);
* get_operating_context, while dormant, named the sidecar's full path and repeated
  the OS error that carries it (bug-1011).

Each test also pins the other half. The whole-store check_health keeps the file
size and the update command, the latter also when the dashboard runs it without
a principal. A caller that reads every agent, and a process with no ACL (one
operator), keep the update command and the sidecar path.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os

import pytest

from cpersona import acl, checks, config, database, maintenance_handlers, server, update_check

AGENT = "u14-agent"
HOST_DIR = "u14-host-dir"
CHECKOUT = f"/srv/{HOST_DIR}/cpersona"
PYTHON = f"/opt/{HOST_DIR}/bin/python"
RUNNING = "2.7.0a1"


@contextlib.contextmanager
def _acting_as(grants: dict):
    """Activate an ACL holding exactly ``grants`` for one client, and act as that client."""
    acl.activate(acl.AclConfig(grants_by_client={"u14": grants}, token_entries=(("token-u14", "u14"),)))
    token = acl.set_principal(acl.Principal("u14"))
    try:
        yield
    finally:
        acl.reset_principal(token)
        acl.activate(None)


ONE_AGENT = {AGENT: acl.PERM_READ}
ONE_AGENT_WRITER = {AGENT: acl.PERM_WRITE}
EVERY_AGENT = {acl.WILDCARD: acl.PERM_READ}


# ---------------------------------------------------------------------------
# bug-992: the database file's size
# ---------------------------------------------------------------------------


async def _file_size() -> int:
    async with database.connection() as db:
        pages = (await db.execute_fetchall("PRAGMA page_count"))[0][0]
        size = (await db.execute_fetchall("PRAGMA page_size"))[0][0]
    return pages * size


@contextlib.asynccontextmanager
async def _agent_holds_a_record():
    """The checked agent holds data, as it does when its size is worth reading: a report
    on an agent with no rows says nothing about one with rows."""
    db = await database.get_db()
    cursor = await db.execute(
        "INSERT INTO memories (agent_id, content, source, timestamp) "
        "VALUES (?, 'u14 record', '{}', '2026-12-08T00:00:00+00:00')",
        (AGENT,),
    )
    await db.commit()
    try:
        yield
    finally:
        await db.execute("DELETE FROM memories WHERE id = ?", (cursor.lastrowid,))
        await db.commit()


def _numbers(value) -> set:
    """Every number in a report, under whatever key."""
    if isinstance(value, bool):
        return set()
    if isinstance(value, (int, float)):
        return {value}
    if isinstance(value, dict):
        return set().union(*(_numbers(v) for v in value.values()))
    if isinstance(value, (list, tuple)):
        return set().union(*(_numbers(v) for v in value))
    return set()


@pytest.mark.asyncio
@pytest.mark.parametrize("grants", [None, ONE_AGENT], ids=["no-acl", "one-agent"])
@pytest.mark.parametrize("selected", [["schema_version"], None], ids=["one-check", "every-check"])
async def test_bug_992_an_agent_scoped_check_health_does_not_report_the_file_size(grants, selected):
    """The file holds every agent's records, so its size is a figure about all of
    them; a report scoped to one agent carries that agent's figures alone, whoever
    asks and however many checks run."""
    async with _agent_holds_a_record():
        with _acting_as(grants) if grants else contextlib.nullcontext():
            scoped = await maintenance_handlers.do_check_health(agent_id=AGENT, checks=selected)
        size = await _file_size()
    assert "db_size_bytes" not in scoped["stats"], scoped["stats"]
    assert size not in _numbers(scoped), f"the report carries the file's size ({size}) under another key"
    # The agent's own figures are still there.
    assert scoped["stats"]["agent_memories"] == scoped["stats"]["memories"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("grants", [None, ONE_AGENT_WRITER], ids=["no-acl", "one-agent-writer"])
async def test_bug_992_an_agent_scoped_repair_run_does_not_report_the_file_size(grants):
    """A repair run is a caller of its own: when no selected repair reaches other
    agents, the guard admits it on write to the named agent alone, so its report
    is scoped the same way."""
    asked = {"agent_id": AGENT, "fix": True, "checks": ["schema_version"]}
    assert acl._health_demands(asked) == [(AGENT, acl.PERM_WRITE)]
    async with _agent_holds_a_record():
        with _acting_as(grants) if grants else contextlib.nullcontext():
            scoped = await maintenance_handlers.do_check_health(agent_id=AGENT, fix=True, checks=["schema_version"])
        size = await _file_size()
    assert scoped["fixed"] is True
    assert "db_size_bytes" not in scoped["stats"], scoped["stats"]
    assert size not in _numbers(scoped), f"the report carries the file's size ({size}) under another key"
    assert scoped["stats"]["agent_memories"] == scoped["stats"]["memories"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fix", [False, True], ids=["check", "repair"])
@pytest.mark.parametrize("grants", [None, EVERY_AGENT], ids=["no-acl", "every-agent"])
async def test_bug_992_the_whole_store_check_health_keeps_the_file_size(grants, fix):
    with _acting_as(grants) if grants else contextlib.nullcontext():
        whole = await maintenance_handlers.do_check_health(agent_id="", fix=fix, checks=["schema_version"])
    expected = await _file_size()
    assert expected > 0
    assert whole["stats"]["db_size_bytes"] == expected


# ---------------------------------------------------------------------------
# bug-1002: the update command names the host's paths
# ---------------------------------------------------------------------------


YANK_REASON = "u14 withdrawn"
# The two held verdicts that carry an install command, and the check_health finding
# each one becomes.
HELD = {
    update_check.KIND_NEWER: (update_check.STATE_NEWER, None, "update_available"),
    update_check.KIND_YANKED: (update_check.STATE_YANKED, YANK_REASON, "version_yanked"),
}
KINDS = pytest.mark.parametrize("kind", list(HELD))


@pytest.fixture
def newer_release(monkeypatch, tmp_path):
    """A held "newer" verdict (or a "yanked" one), with the install detection
    pinned to host paths."""
    update_check._reset()
    monkeypatch.setattr(update_check, "__version__", RUNNING)
    monkeypatch.setattr(config, "UPDATE_CHECK_ENABLED", True)
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "corpus.sqlite3"))
    monkeypatch.setattr(update_check, "_installer_prefix", lambda: [PYTHON, "-m", "pip", "install"])
    monkeypatch.setattr(update_check.sys, "prefix", f"/opt/{HOST_DIR}")

    def method(name: str, kind: str = update_check.KIND_NEWER) -> None:
        state, reason, _ = HELD[kind]
        monkeypatch.setattr(update_check, "_verdict", update_check._verdict_dict(state, RUNNING, kind, "2.7.1", reason))
        if name == "pip":
            monkeypatch.setattr(
                update_check, "__file__", f"/opt/{HOST_DIR}/lib/python3.12/site-packages/cpersona/update_check.py"
            )
        else:
            monkeypatch.setattr(update_check, "__file__", f"{CHECKOUT}/cpersona/update_check.py")

    yield method
    update_check._reset()


def _update_issue(result: dict) -> dict:
    found = [i for i in result["issues"] if i.get("check") == "update_status"]
    assert len(found) == 1, result["issues"]
    return found[0]


@pytest.mark.asyncio
@KINDS
@pytest.mark.parametrize("method", ["pip", "checkout"])
async def test_bug_1002_the_recall_notice_names_no_host_path_for_a_one_agent_caller(newer_release, method, kind):
    newer_release(method, kind)
    with _acting_as(ONE_AGENT):
        payload = update_check.notice("u14-session", True)
    assert payload is not None and payload["kind"] == kind
    assert HOST_DIR not in json.dumps(payload), payload
    # What it is still told: that there is a release, how the server was installed,
    # and that a restart follows.
    assert payload["install"]["method"] == method
    assert payload["install"]["restart_required"] is True
    assert "2.7.1" in payload["message"] and "restarted" in payload["message"]
    assert payload.get("reason") == HELD[kind][1]


# Each way a caller holding one agent reaches check_health: one check, the full run,
# and a repair run, which the guard admits on write to that one agent when no
# selected repair reaches other agents.
ONE_AGENT_CALLS = pytest.mark.parametrize(
    ("grants", "fix", "selected"),
    [
        (ONE_AGENT, False, ["schema_version"]),
        (ONE_AGENT, False, None),
        (ONE_AGENT_WRITER, True, ["schema_version"]),
    ],
    ids=["one-check", "every-check", "repair-run"],
)


@pytest.mark.asyncio
@ONE_AGENT_CALLS
@KINDS
@pytest.mark.parametrize("method", ["pip", "checkout"])
async def test_bug_1002_check_health_names_no_host_path_for_a_one_agent_caller(
    newer_release, method, kind, grants, fix, selected
):
    asked = {"agent_id": AGENT, "fix": fix, "checks": selected}
    assert acl._health_demands(asked) == [(AGENT, acl.PERM_WRITE if fix else acl.PERM_READ)]
    newer_release(method, kind)
    with _acting_as(grants):
        result = await maintenance_handlers.do_check_health(agent_id=AGENT, fix=fix, checks=selected)
    issue = _update_issue(result)
    assert HOST_DIR not in json.dumps(issue), issue
    assert issue["install_method"] == method
    assert issue["type"] == HELD[kind][2]
    assert "2.7.1" in issue["detail"] and "restarted" in issue["detail"]


@pytest.mark.asyncio
@KINDS
@pytest.mark.parametrize("grants", [None, EVERY_AGENT], ids=["no-acl", "every-agent"])
async def test_bug_1002_a_caller_reading_every_agent_keeps_the_command(newer_release, grants, kind):
    newer_release("checkout", kind)
    with _acting_as(grants) if grants else contextlib.nullcontext():
        payload = update_check.notice("u14-session", True)
        result = await maintenance_handlers.do_check_health(agent_id=AGENT, checks=["schema_version"])
    assert payload["install"]["command"].startswith(f"git -C {CHECKOUT} pull && ")
    assert payload["install"]["command"] in payload["message"]
    issue = _update_issue(result)
    assert issue["type"] == HELD[kind][2]
    assert issue["hint"].startswith(f"git -C {CHECKOUT} pull && ")
    assert payload["install"]["command"] in issue["detail"]


@pytest.mark.asyncio
async def test_bug_1002_the_dashboard_health_report_keeps_the_command(newer_release):
    # The dashboard runs the whole-store check_health with no principal, and only
    # for a viewer who reads every agent; under an ACL that viewer is the operator.
    # Over MCP the same call is admitted only on read on every agent.
    assert acl._health_demands({"agent_id": ""}) == [(acl.WILDCARD, acl.PERM_READ)]
    newer_release("checkout")
    acl.activate(acl.AclConfig(grants_by_client={"u14": ONE_AGENT}, token_entries=(("token-u14", "u14"),)))
    try:
        assert acl.current_principal() is None
        report = server._dashboard_health(asyncio.get_running_loop())
        shown = await asyncio.to_thread(report)
    finally:
        acl.activate(None)
    found = [i for i in shown["issues"] if i.get("check") == "update_status"]
    assert len(found) == 1, shown["issues"]
    assert found[0]["hint"].startswith(f"git -C {CHECKOUT} pull && "), found[0]


# ---------------------------------------------------------------------------
# bug-1011: the dormant operating context's reason
# ---------------------------------------------------------------------------


@pytest.fixture
def sidecar_path(tmp_path, monkeypatch):
    directory = tmp_path / HOST_DIR
    directory.mkdir()
    path = directory / "operating-context.toml"
    monkeypatch.setenv("CPERSONA_OPERATING_CONTEXT", "on")
    monkeypatch.setenv("CPERSONA_OPERATING_CONTEXT_PATH", str(path))
    return path


@pytest.mark.asyncio
async def test_bug_1011_an_absent_sidecar_is_not_located_for_a_one_agent_caller(sidecar_path):
    with _acting_as(ONE_AGENT):
        result = await server.do_get_operating_context()
    assert result["ok"] is False and "no sidecar file" in result["error"]
    assert HOST_DIR not in result["error"], result["error"]
    assert str(sidecar_path.parent) not in result["error"]
    assert sidecar_path.name in result["error"]


@pytest.mark.asyncio
async def test_bug_1011_an_os_error_is_told_without_its_path_to_a_one_agent_caller(sidecar_path):
    # A link to itself cannot be stat'ed: unusable rather than absent (bug-830).
    os.symlink(sidecar_path, sidecar_path)
    with _acting_as(ONE_AGENT):
        result = await server.do_get_operating_context()
    assert result["ok"] is False and "sidecar unusable" in result["error"]
    assert HOST_DIR not in result["error"], result["error"]
    assert str(sidecar_path.parent) not in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("grants", [None, EVERY_AGENT], ids=["no-acl", "every-agent"])
async def test_bug_1011_a_caller_reading_every_agent_keeps_the_path(sidecar_path, grants):
    with _acting_as(grants) if grants else contextlib.nullcontext():
        absent = await server.do_get_operating_context()
        os.symlink(sidecar_path, sidecar_path)
        unusable = await server.do_get_operating_context()
    assert absent["error"].endswith(f"no sidecar file at {sidecar_path}")
    assert f"'{sidecar_path}'" in unusable["error"] and "sidecar unusable" in unusable["error"]


# An OS error quotes the file name it failed on with repr(), which doubles every
# backslash: the separator of every Windows path, and legal in a POSIX directory name.
QUOTED_DIR = f"{HOST_DIR}\\home"


@pytest.fixture
def quoted_sidecar(tmp_path, monkeypatch):
    """The sidecar's path, in a directory whose name holds a backslash."""
    directory = tmp_path / QUOTED_DIR
    directory.mkdir()
    path = directory / "operating-context.toml"
    monkeypatch.setenv("CPERSONA_OPERATING_CONTEXT", "on")
    monkeypatch.setenv("CPERSONA_OPERATING_CONTEXT_PATH", str(path))
    return path


@pytest.fixture
def looping_quoted_sidecar(quoted_sidecar):
    """That sidecar as a link to itself, which cannot be stat'ed."""
    os.symlink(quoted_sidecar, quoted_sidecar)
    return quoted_sidecar


@pytest.mark.asyncio
async def test_bug_1011_an_absent_sidecar_in_a_quoted_directory_is_not_located(quoted_sidecar):
    # The absent-file reason writes the path plainly, so the plain spelling is cut too.
    with _acting_as(ONE_AGENT):
        result = await server.do_get_operating_context()
    assert result["ok"] is False and "no sidecar file" in result["error"]
    assert HOST_DIR not in result["error"], result["error"]
    assert result["error"].endswith(f"no sidecar file at {quoted_sidecar.name}")


@pytest.mark.asyncio
async def test_bug_1011_a_path_the_os_error_quotes_is_cut_for_a_one_agent_caller(looping_quoted_sidecar):
    with _acting_as(ONE_AGENT):
        result = await server.do_get_operating_context()
    assert result["ok"] is False and "sidecar unusable" in result["error"]
    assert HOST_DIR not in result["error"], result["error"]
    assert looping_quoted_sidecar.name in result["error"]


@pytest.mark.asyncio
async def test_bug_1011_an_agent_scoped_check_health_cuts_a_quoted_path_too(looping_quoted_sidecar):
    # check_health's own finding goes through the same helper.
    health = await maintenance_handlers.do_check_health(agent_id=AGENT, checks=["operating_context_parse"])
    found = [i for i in health["issues"] if i.get("type") == "operating_context_parse_error"]
    assert len(found) == 1, health["issues"]
    assert HOST_DIR not in json.dumps(found[0]), found[0]
    assert looping_quoted_sidecar.name in found[0]["detail"]


def test_bug_1011_a_windows_home_is_cut_from_an_os_error():
    # The shape of the default sidecar path on Windows: expanduser joins the home
    # directory, which names the account, to the rest with a forward slash.
    path = f"C:\\Users\\{HOST_DIR}/.cpersona/operating-context.toml"
    text = "sidecar unusable: " + str(PermissionError(13, "Permission denied", path))
    cut = checks._without_server_path(text, path, AGENT)
    assert HOST_DIR not in cut, cut
    assert cut == "sidecar unusable: [Errno 13] Permission denied: 'operating-context.toml'"
    # The whole-store report keeps the operator's view.
    assert checks._without_server_path(text, path, "") == text
