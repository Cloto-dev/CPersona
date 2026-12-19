"""2.7.0b1: what a connection granted one agent may start on a store others share.

bug-962: check_health ran the two whole-store scans (the FTS5 integrity-check
over both indexes, and PRAGMA quick_check over the file) for any connection
that could read the agent it named. Both read every agent's rows whatever agent
the call names, and the FTS integrity-check holds the database's write lock for
as long as it reads, so one agent's reader could stop every other agent's
writes by asking for its own health. They now run only for a connection that
may read every agent; any other connection is told which checks it did not get.

bug-1069: creating ~/.cpersona/services on a new account left ~/.cpersona at the
default mode, open to every local account, since os.makedirs applies its mode
to the leaf only; and the permission check neither reported nor narrowed that
folder. Every folder the package creates is now owner-only, and the check
names the per-user folder and narrows it while the package places files there.
"""

import contextlib
import ntpath
import os
import stat
import types

import pytest
import pytest_asyncio

from cpersona import acl, maintenance_handlers, session
from cpersona import checks as checks_registry
from cpersona._vendored_mcp_common import fileperms
from cpersona.database import get_db

AGENT = "agent.b1.shared"
SCANS = ["fts_integrity", "sqlite_integrity"]  # registry order
_CLIENT = "b1-client"
_OAUTH_CLIENT = "oauth:https://auth.example.com:b1-client"
_PER_SUBJECT = "per-subject"


@pytest_asyncio.fixture
async def db():
    session.reset_pauses_for_tests()
    yield await get_db()
    session.reset_pauses_for_tests()


@pytest.fixture
def scans_run(monkeypatch):
    """The whole-store scans the run reached, in order, each replaced by a recorder."""
    reached = []
    for name in SCANS:
        check = checks_registry._CHECKS_BY_NAME[name]

        async def record(db, agent_id, fix, *args, _name=name, **kwargs):
            reached.append(_name)
            return []

        monkeypatch.setattr(check, "runner", record)
    return reached


@contextlib.contextmanager
def _acting_as(grants):
    """Activate an ACL holding exactly ``grants`` for one client, and act as that client.

    With ``grants`` = _PER_SUBJECT, act as a signed-in subject of a per-subject
    client whose row grants every agent: the boundary confines the subject to its
    own alias, so it never holds every agent.
    """
    if grants == _PER_SUBJECT:
        acl.activate(
            acl.AclConfig(
                grants_by_client={_OAUTH_CLIENT: {"*": acl.PERM_WRITE}},
                token_entries=(),
                per_subject_clients=frozenset({_OAUTH_CLIENT}),
            )
        )
        principal = acl.Principal(client_id=_OAUTH_CLIENT, issuer="https://auth.example.com", subject="s")
    else:
        acl.activate(acl.AclConfig(grants_by_client={_CLIENT: grants}, token_entries=(("token-b1", _CLIENT),)))
        principal = acl.Principal(_CLIENT)
    token = acl.set_principal(principal)
    try:
        yield
    finally:
        acl.reset_principal(token)
        acl.activate(None)


NARROW = [
    pytest.param({AGENT: acl.PERM_WRITE}, id="one-agent"),
    # A wildcard with an exception is not every agent (the sweep rule of acl.effective_permission).
    pytest.param({"*": acl.PERM_WRITE, "prod": acl.PERM_NONE}, id="wildcard-with-an-exception"),
    pytest.param(_PER_SUBJECT, id="per-subject"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("grants", NARROW)
@pytest.mark.parametrize("fix", [False, True], ids=["report", "fix"])
async def test_bug_962_a_connection_short_of_every_agent_runs_no_whole_store_scan(db, scans_run, grants, fix):
    with _acting_as(grants):
        result = await maintenance_handlers.do_check_health(agent_id=AGENT, fix=fix)
    assert scans_run == []
    assert result["checks_withheld"] == SCANS
    assert "every agent" in result["checks_withheld_reason"]
    assert not set(SCANS) & set(result["checks_run"])
    # The rest of the run is still this connection's.
    assert len(result["checks_run"]) == len(checks_registry.HEALTH_CHECK_NAMES) - len(SCANS)


@pytest.mark.asyncio
@pytest.mark.parametrize("fix", [False, True], ids=["report", "fix"])
async def test_bug_962_a_connection_holding_every_agent_runs_them(db, scans_run, fix):
    with _acting_as({"*": acl.PERM_WRITE}):
        result = await maintenance_handlers.do_check_health(agent_id=AGENT, fix=fix, checks=SCANS)
    # A fix run reads the report-only scan twice: before the repairs and after them.
    assert scans_run == (["sqlite_integrity", "fts_integrity", "fts_integrity", "sqlite_integrity"] if fix else SCANS)
    assert "checks_withheld" not in result
    assert result["checks_run"] == SCANS


@pytest.mark.asyncio
async def test_bug_962_without_an_access_table_every_scan_runs(db, scans_run):
    result = await maintenance_handlers.do_check_health(agent_id=AGENT, checks=SCANS)
    assert scans_run == SCANS
    assert "checks_withheld" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("fix", [False, True], ids=["report", "fix"])
async def test_bug_962_a_run_left_with_no_check_runs_none(db, scans_run, monkeypatch, fix):
    """An empty selection means every check to the runner, so it must not reach it as one."""
    runs = []
    real = checks_registry.run_health_checks

    async def spy(db, *args, **kwargs):
        runs.append(kwargs.get("checks"))
        return await real(db, *args, **kwargs)

    monkeypatch.setattr(checks_registry, "run_health_checks", spy)
    with _acting_as({AGENT: acl.PERM_WRITE}):
        result = await maintenance_handlers.do_check_health(agent_id=AGENT, fix=fix, checks=["fts_integrity"])
    assert runs == []
    assert scans_run == []
    assert result["checks_run"] == []
    assert result["checks_withheld"] == ["fts_integrity"]


# ---------------------------------------------------------------- bug-1069

posix_modes = pytest.mark.skipif(not fileperms.mode_bits_are_enforced(), reason="mode bits are not the access control here")


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@posix_modes
def test_bug_1069_every_folder_the_package_creates_is_owner_only(tmp_path):
    previous = os.umask(0o022)
    try:
        fileperms.makedirs_private(str(tmp_path / "home" / ".cpersona" / "services"))
    finally:
        os.umask(previous)
    for created in ("home", "home/.cpersona", "home/.cpersona/services"):
        assert _mode(tmp_path / created) == 0o700, created


@posix_modes
def test_bug_1069_a_folder_that_exists_keeps_its_mode(tmp_path):
    chosen = tmp_path / "chosen"
    chosen.mkdir()
    os.chmod(chosen, 0o755)
    fileperms.makedirs_private(str(chosen / "inside"))
    fileperms.makedirs_private(str(chosen))
    assert _mode(chosen) == 0o755
    assert _mode(chosen / "inside") == 0o700


@pytest.fixture
def default_home(tmp_path, monkeypatch):
    """A home whose ~/.cpersona holds the services and the list of stores, as by default."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CPERSONA_SERVICE_DIR", raising=False)
    monkeypatch.delenv("CPERSONA_DASHBOARD_STORES_PATH", raising=False)
    home = tmp_path / ".cpersona"
    (home / "services").mkdir(parents=True)
    os.chmod(home, 0o755)
    os.chmod(home / "services", 0o755)
    yield home
    # A repair that narrowed the folder too far (to a file's 0600) leaves the
    # owner unable to search it, and pytest could not clean it up.
    os.chmod(home, 0o700)


def _findings(issues, path):
    return [issue for issue in issues if issue.get("path") == str(path)]


@posix_modes
@pytest.mark.asyncio
async def test_bug_1069_the_check_names_the_per_user_folder_and_narrows_it(db, default_home):
    assert (str(default_home), "private_dir") in [(owned.path, owned.kind) for owned in checks_registry.owned_paths()]
    found = _findings(await checks_registry.check_file_permissions(db, "", fix=False), default_home)
    assert [(f["type"], f["repairable"]) for f in found] == [("directory_reachable_by_other_accounts", 1)]
    assert _mode(default_home) == 0o755

    fixed = _findings(await checks_registry.check_file_permissions(db, "", fix=True), default_home)
    assert [f.get("fixed") for f in fixed] == [True]
    assert _mode(default_home) == 0o700
    # The services folder is a plain directory: reported, never narrowed.
    assert _mode(default_home / "services") == 0o755


@posix_modes
@pytest.mark.asyncio
async def test_bug_1069_a_folder_the_package_places_nothing_in_is_left_alone(db, default_home, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(elsewhere / "services"))
    monkeypatch.setenv("CPERSONA_DASHBOARD_STORES_PATH", str(elsewhere / "stores.json"))
    assert str(default_home) not in [owned.path for owned in checks_registry.owned_paths()]
    await checks_registry.check_file_permissions(db, "", fix=True)
    assert _mode(default_home) == 0o755


def test_bug_1069_a_folder_another_process_makes_meanwhile_is_taken_as_made(tmp_path, monkeypatch):
    target = tmp_path / "home" / ".cpersona"
    real_mkdir = os.mkdir

    def racing_mkdir(path, *args, **kwargs):
        if path == str(tmp_path / "home"):
            real_mkdir(path)  # the other process wins the race
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(fileperms.os, "mkdir", racing_mkdir)
    fileperms.makedirs_private(str(target))
    assert target.is_dir()


def test_bug_1069_a_file_another_process_makes_meanwhile_is_refused(tmp_path, monkeypatch):
    target = tmp_path / ".cpersona"
    real_mkdir = os.mkdir

    def racing_mkdir(path, *args, **kwargs):
        if path == str(target):
            target.write_text("")  # not a folder: the caller's error, as for os.makedirs
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(fileperms.os, "mkdir", racing_mkdir)
    with pytest.raises(FileExistsError):
        fileperms.makedirs_private(str(target))
    assert target.is_file()


def test_bug_1069_a_drive_that_does_not_exist_is_refused_at_its_root(monkeypatch):
    """Windows path rules: the walk up stops at the drive's root and the creation fails there."""
    looked, made = [], []

    def isdir(path):
        looked.append(path)
        if len(looked) > 10:
            raise AssertionError(f"the walk went past the root of the drive: {looked}")
        return False

    def mkdir(path, mode):
        made.append(path)
        raise FileNotFoundError(2, "The system cannot find the path specified", path)

    fake_path = types.SimpleNamespace(abspath=ntpath.abspath, dirname=ntpath.dirname, isdir=isdir)
    monkeypatch.setattr(fileperms, "os", types.SimpleNamespace(path=fake_path, mkdir=mkdir))
    with pytest.raises(FileNotFoundError):
        fileperms.makedirs_private("Q:\\home\\.cpersona")
    assert looked == ["Q:\\home\\.cpersona", "Q:\\home", "Q:\\"]
    assert made == ["Q:\\"]


def test_bug_1069_a_path_on_another_drive_is_not_within_the_folder(monkeypatch):
    """Windows path rules: os.path.commonpath refuses paths on two drives."""
    monkeypatch.setattr(checks_registry, "os", types.SimpleNamespace(path=ntpath))
    home = "C:\\Users\\a\\.cpersona"
    assert checks_registry._within("D:\\stores.json", home) is False
    assert checks_registry._within("C:\\Users\\a\\.cpersona\\services", home) is True
    assert checks_registry._within("C:\\Users\\a\\.cpersona-old", home) is False


@posix_modes
@pytest.mark.asyncio
async def test_bug_1069_the_folder_kind_is_compared_by_value(db, tmp_path, monkeypatch):
    """A kind spelled at run time names the per-user folder as the literal does."""
    folder = tmp_path / "home"
    folder.mkdir()
    os.chmod(folder, 0o755)
    kind = "".join(["private", "_dir"])  # equal to the literal, not the same object
    monkeypatch.setattr(checks_registry, "owned_paths", lambda: [checks_registry.OwnedPath(str(folder), kind, "x")])
    try:
        found = await checks_registry.check_file_permissions(db, "", fix=True)
        assert [(f["type"], f["fixed"]) for f in found] == [("directory_reachable_by_other_accounts", True)]
        assert "narrows this to 0700" in found[0]["hint"]
        assert _mode(folder) == 0o700
    finally:
        os.chmod(folder, 0o700)


def test_bug_1069_a_folder_spelled_with_a_leading_double_slash_holds_its_own_files():
    # POSIX abspath keeps a leading "//" that commonpath folds to "/".
    assert checks_registry._within("//h/.cpersona/services", "//h/.cpersona") is True
    assert checks_registry._within("//h/.cpersona-old", "//h/.cpersona") is False


def test_bug_1069_the_per_user_folder_under_a_home_spelled_with_a_leading_double_slash(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/" + str(tmp_path))
    monkeypatch.delenv("CPERSONA_SERVICE_DIR", raising=False)
    monkeypatch.delenv("CPERSONA_DASHBOARD_STORES_PATH", raising=False)
    home = os.path.dirname(os.path.expanduser("~/.cpersona/services"))
    assert home.startswith("//")
    assert home in [o.path for o in checks_registry.owned_paths() if o.kind == "private_dir"]


def test_bug_1069_a_folder_spelled_in_another_case_holds_its_own_files_on_windows(monkeypatch):
    """Windows path rules: names compare without case."""
    monkeypatch.setattr(checks_registry, "os", types.SimpleNamespace(path=ntpath))
    assert checks_registry._within("c:\\users\\a\\.cpersona\\services", "C:\\Users\\a\\.cpersona") is True
