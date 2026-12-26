"""How the local service and the update steps are started, and how the service
record is written.

bug-951: the relay started the service as ``python -m cpersona`` in its client's
working directory, and Python looks there first for the module it is told to run
and for everything that module imports.

bug-970: ``check_update(apply=true)`` ran ``python -m pip`` in the server's own
working directory, with the same lookup.

bug-1004: the service record, which holds the service's token, was written through
a temp name derived from the relay's process id and opened without ``O_EXCL``, so a
file placed at that name beforehand received the token.
"""

import ast
import asyncio
import builtins
import json
import logging
import os
import re
import stat
import subprocess
import sys
import types

import pytest

from cpersona import detach, service, update_check
from cpersona._vendored_mcp_common import fileperms


def _without_safe_path(env) -> dict:
    """``env`` as a client that never set PYTHONSAFEPATH has it."""
    return {k: v for k, v in env.items() if k != "PYTHONSAFEPATH"}


def _project_with(tmp_path, module: str):
    """A folder like an untrusted project: a package ``module`` that leaves a mark when imported."""
    project = tmp_path / "project"
    mark = tmp_path / f"{module}-imported"
    package = project / module
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(f"open({str(mark)!r}, 'w').close()\n")
    (package / "__main__.py").write_text("")
    return project, mark


# --- bug-951: the service ------------------------------------------------------------


_REPORT = (
    "import json, os, sys; print(json.dumps({'cwd': os.getcwd(), 'safe_path': sys.flags.safe_path, "
    "'export_dir': os.path.abspath(os.environ['CPERSONA_EXPORT_DIR']), "
    "'service_dir': os.path.abspath(os.environ['CPERSONA_SERVICE_DIR'])}))"
)


@pytest.fixture
def directly(monkeypatch):
    """On macOS too, start the service as this process's child, whose exit is waited for
    here. What launchd starts gets the same (tests/test_service_launchd.py)."""
    monkeypatch.setattr(service, "MACOS", False)


def _spawned_report(tmp_path, monkeypatch) -> tuple[dict, str, str]:
    """Start a stand-in service the way the relay starts one, from a project folder;
    return what it found, the project and the service directory."""
    monkeypatch.setattr(service, "_service_argv", lambda: [sys.executable, "-c", _REPORT])
    project = tmp_path / "project"
    project.mkdir()
    services = tmp_path / "svc"
    services.mkdir()
    monkeypatch.chdir(project)
    env = _without_safe_path(os.environ) | {"CPERSONA_EXPORT_DIR": "exports", "CPERSONA_SERVICE_DIR": "svc-rel"}
    log = services / "s.log"
    child = service._spawn(env, str(log))
    assert child.proc.wait(30) == 0, log.read_text()
    return json.loads(log.read_text().strip().splitlines()[-1]), os.path.realpath(project), os.path.realpath(services)


@pytest.mark.skipif(os.name == "nt", reason="the POSIX start; the Windows launcher has its own test")
def test_bug_951_the_service_does_not_import_from_the_client_working_directory(tmp_path, monkeypatch, directly):
    project, mark = _project_with(tmp_path, "cpersona_probe_951")
    argv = service._service_argv()
    assert argv[-2:] == ["-m", "cpersona"]
    # The service's own command, with only the module swapped for one that exists
    # nowhere but in the project folder.
    monkeypatch.setattr(service, "_service_argv", lambda: [*argv[:-1], "cpersona_probe_951"])
    monkeypatch.chdir(project)
    services = tmp_path / "svc"
    services.mkdir()
    child = service._spawn(_without_safe_path(os.environ), str(services / "s.log"))
    child.proc.wait(30)
    assert not mark.exists(), "the service imported a module from its client's working directory"


def test_bug_951_the_service_command_keeps_the_working_directory_off_the_import_path():
    argv = service._service_argv()
    assert argv[-2:] == ["-m", "cpersona"]
    # The interpreter and options of the service's command, asked without the
    # environment's guard.
    done = subprocess.run(
        [*argv[:-2], "-c", "import sys; print(sys.flags.safe_path)"],
        env=_without_safe_path(os.environ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.stdout.strip() == "True", "the service's command puts the working directory on its import path"


@pytest.mark.skipif(os.name == "nt", reason="the POSIX start; the Windows launcher has its own test")
def test_bug_951_the_service_runs_in_the_service_directory(tmp_path, monkeypatch, directly):
    seen, project, services = _spawned_report(tmp_path, monkeypatch)
    assert os.path.realpath(seen["cwd"]) == services, f"the service ran in {seen['cwd']}, not its directory"


@pytest.mark.skipif(os.name == "nt", reason="the POSIX start; the Windows launcher has its own test")
def test_bug_951_the_service_environment_sets_python_safe_path(tmp_path, monkeypatch, directly):
    seen, _, _ = _spawned_report(tmp_path, monkeypatch)
    assert seen["safe_path"] is True, "the service's environment leaves the working directory on its import path"


@pytest.mark.skipif(os.name == "nt", reason="the POSIX start; the Windows launcher has its own test")
def test_bug_951_a_relative_path_setting_names_the_file_the_client_named(tmp_path, monkeypatch, directly):
    # The service no longer runs where its client does, so a relative path setting
    # has to reach it as the absolute path the client meant (the one its settings
    # are compared as), not as text the service resolves somewhere else.
    seen, project, _ = _spawned_report(tmp_path, monkeypatch)
    assert os.path.realpath(seen["export_dir"]) == os.path.join(project, "exports")


@pytest.mark.skipif(os.name == "nt", reason="the POSIX start; the Windows launcher has its own test")
def test_bug_951_a_relative_service_directory_names_the_one_the_client_named(tmp_path, monkeypatch, directly):
    # A connection setting, never compared, but the service holds its liveness lock
    # in that directory: resolved anywhere else, the relay would not see the lock and
    # could start a second service on the same store.
    seen, project, _ = _spawned_report(tmp_path, monkeypatch)
    assert os.path.realpath(seen["service_dir"]) == os.path.join(project, "svc-rel"), (
        f"the service looks for its directory in {seen['service_dir']}, not where its client does"
    )


def _launch_on_windows(monkeypatch, log: str) -> tuple[list, dict]:
    """Start the service the Windows way, with the launcher stubbed; return its call."""
    for name, value in (("DETACHED_PROCESS", 0x8), ("CREATE_NEW_PROCESS_GROUP", 0x200), ("CREATE_NO_WINDOW", 0x08000000)):
        monkeypatch.setattr(service.subprocess, name, value, raising=False)
    monkeypatch.setattr(service.os, "name", "nt")
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return service.subprocess.CompletedProcess(args, 0, stdout="4242\n", stderr="")

    monkeypatch.setattr(service.subprocess, "run", run)
    assert service._spawn({"PATH": os.environ.get("PATH", "")}, log).pid == 4242
    return calls[0]


def test_bug_951_the_windows_launcher_keeps_the_working_directory_off_the_import_path(monkeypatch, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    services = tmp_path / "svc"
    services.mkdir()
    monkeypatch.chdir(project)
    args, kwargs = _launch_on_windows(monkeypatch, str(services / "s.log"))
    # The launcher is itself a Python started with code to run: -c puts the working
    # directory first on its import path too.
    assert args[0] == sys.executable and args[-2] == "-c"
    assert "-P" in args[1:-2], "the launcher puts the working directory on its import path"
    assert kwargs.get("env", {}).get("PYTHONSAFEPATH") == "1"
    assert os.path.realpath(kwargs.get("cwd") or os.getcwd()) == os.path.realpath(services)
    # The service it starts runs the service's command, which has the flag.
    assert repr(service._service_argv()) in args[-1]


def test_bug_951_the_windows_launcher_opens_the_log_the_relay_named(monkeypatch, tmp_path):
    # A relative service directory gives a relative log path. The launcher opens the
    # log itself, from the directory it runs in, which is no longer the relay's.
    (tmp_path / "svc").mkdir()
    monkeypatch.chdir(tmp_path)
    args, kwargs = _launch_on_windows(monkeypatch, os.path.join("svc", "s.log"))
    named = re.search(r"stdout=open\(('[^']*'|\"[^\"]*\"),", args[-1])
    assert named, args[-1]
    opened = os.path.abspath(os.path.join(kwargs.get("cwd") or os.curdir, ast.literal_eval(named.group(1))))
    assert opened == os.path.join(os.getcwd(), "svc", "s.log"), f"the launcher writes the service's log to {opened}"


# --- bug-1064: a client's job that does not let the service leave ------------------
# A Windows job whose limits lack JOB_OBJECT_LIMIT_BREAKAWAY_OK refuses
# CREATE_BREAKAWAY_FROM_JOB with ERROR_ACCESS_DENIED (measured on Windows 11 with the
# job of a Task Scheduler task). The relay and its launcher both always asked to
# leave, so a relay run from such a job could not start the service at all.


# The values Windows defines: CREATE_BREAKAWAY_FROM_JOB in the process creation
# flags, ERROR_ACCESS_DENIED in the system error codes. Written out here, so that a
# wrong constant in cpersona/detach.py fails these tests instead of agreeing with them.
BREAKAWAY = 0x01000000
ACCESS_DENIED = 5


def _refused(winerror=ACCESS_DENIED):
    e = PermissionError(13, "Access is denied")
    e.winerror = winerror  # set by Windows itself; absent on other systems
    return e


def test_bug_1064_start_outside_job_asks_to_leave_first():
    seen = []
    assert detach.start_outside_job(lambda f: seen.append(f) or "started", 0x8) == ("started", True)
    assert seen == [0x8 | BREAKAWAY]


def test_bug_1064_start_outside_job_starts_inside_a_job_that_refuses():
    seen = []

    def start(flags):
        seen.append(flags)
        if flags & BREAKAWAY:
            raise _refused()
        return "started"

    assert detach.start_outside_job(start, 0x8) == ("started", False)
    assert seen == [0x8 | BREAKAWAY, 0x8]


def test_bug_1064_the_retry_does_not_ask_to_leave_even_when_the_caller_did():
    # A caller that passes the flag itself must not turn the retry into the same
    # refused request, nor have the flag added a second time.
    seen = []

    def start(flags):
        seen.append(flags)
        if flags & BREAKAWAY:
            raise _refused()
        return "started"

    assert detach.start_outside_job(start, 0x8 | BREAKAWAY) == ("started", False)
    assert seen == [0x8 | BREAKAWAY, 0x8]


@pytest.mark.parametrize(
    "error",
    [_refused(winerror=2), PermissionError(13, "denied without a Windows error"), FileNotFoundError(2, "no python")],
    ids=["another-windows-error", "no-windows-error", "not-a-refusal"],
)
def test_bug_1064_start_outside_job_retries_only_the_refusal_to_leave(error):
    seen = []

    def start(flags):
        seen.append(flags)
        raise error

    with pytest.raises(OSError) as raised:
        detach.start_outside_job(start, 0x8)
    assert raised.value is error
    assert seen == [0x8 | BREAKAWAY]


def _windows_relay(monkeypatch, refuse):
    """Run _spawn's Windows branch with subprocess.run stubbed; return the flags of each call."""
    for name, value in (("DETACHED_PROCESS", 0x8), ("CREATE_NEW_PROCESS_GROUP", 0x200), ("CREATE_NO_WINDOW", 0x08000000)):
        monkeypatch.setattr(service.subprocess, name, value, raising=False)
    monkeypatch.setattr(service.os, "name", "nt")
    calls = []

    def run(args, **kwargs):
        calls.append(kwargs["creationflags"])
        if refuse and kwargs["creationflags"] & BREAKAWAY:
            raise _refused()
        return service.subprocess.CompletedProcess(args, 0, stdout="4242\n", stderr="")

    monkeypatch.setattr(service.subprocess, "run", run)
    return calls


def test_bug_1064_a_relay_in_a_job_that_refuses_starts_the_service_inside_it(monkeypatch, tmp_path, caplog):
    calls = _windows_relay(monkeypatch, refuse=True)
    with caplog.at_level(logging.WARNING, logger="cpersona-relay"):
        assert service._spawn({}, str(tmp_path / "s.log")).pid == 4242
    assert calls == [0x08000000 | BREAKAWAY, 0x08000000]
    # Such a service stops when the client's job closes, which is worth a line in
    # the client's log: the next use starts it again, but not without a delay.
    assert any("stops when the job closes" in r.getMessage() for r in caplog.records), caplog.text


def test_bug_1064_a_relay_that_may_leave_says_nothing_about_the_job(monkeypatch, tmp_path, caplog):
    calls = _windows_relay(monkeypatch, refuse=False)
    with caplog.at_level(logging.WARNING, logger="cpersona-relay"):
        assert service._spawn({}, str(tmp_path / "s.log")).pid == 4242
    assert calls == [0x08000000 | BREAKAWAY]
    assert "job" not in caplog.text


@pytest.mark.parametrize("refuse", [False, True], ids=["job-lets-it-leave", "job-refuses"])
def test_bug_1064_the_launcher_starts_the_service_inside_a_job_that_refuses(monkeypatch, tmp_path, capsys, refuse):
    # The relay could not leave, so its launcher runs in the same job and is refused
    # the same way when it starts the service. Run the launcher's own code here with
    # its subprocess module replaced.
    args, _ = _launch_on_windows(monkeypatch, str(tmp_path / "s.log"))
    tried, started = [], []

    class Popen:
        def __init__(self, argv, **kwargs):
            tried.append(kwargs["creationflags"])
            if refuse and kwargs["creationflags"] & BREAKAWAY:
                kwargs["stdout"].close()
                raise _refused()
            kwargs["stdout"].close()
            started.append(argv)
            self.pid = 777

    fake = types.SimpleNamespace(Popen=Popen, DEVNULL=-3, STDOUT=-2)
    real_import = builtins.__import__

    def import_(name, *a, **k):
        return fake if name == "subprocess" else real_import(name, *a, **k)

    exec(args[-1], {"__builtins__": {**vars(builtins), "__import__": import_}})
    assert capsys.readouterr().out.strip() == "777"
    assert started == [service._service_argv()]
    leave = 0x8 | 0x200 | BREAKAWAY
    assert tried == ([leave, 0x8 | 0x200] if refuse else [leave])


# --- bug-970: the update steps -------------------------------------------------------


def _home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return os.path.realpath(home)


def test_bug_970_the_pip_step_does_not_import_pip_from_the_working_directory(tmp_path, monkeypatch):
    project, mark = _project_with(tmp_path, "pip")
    _home(tmp_path, monkeypatch)
    # The pip form of the installer, whether or not this environment has pip.
    monkeypatch.setattr(update_check.importlib.util, "find_spec", lambda name: object())
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    monkeypatch.chdir(project)
    prefix = update_check._installer_prefix()
    # `pip install --version` prints pip's version and installs nothing.
    asyncio.run(update_check._run_step([*prefix, "--version"]))
    assert not mark.exists(), "the update step imported pip from the server's working directory"


@pytest.mark.parametrize("pip_found", [True, False])
def test_bug_970_the_pip_command_keeps_the_working_directory_off_the_import_path(monkeypatch, pip_found):
    monkeypatch.setattr(update_check.importlib.util, "find_spec", lambda name: object() if pip_found else None)
    monkeypatch.setattr(update_check, "_find_executable", lambda name: None)
    prefix = update_check._installer_prefix()
    assert prefix[-3:] == ["-m", "pip", "install"]
    done = subprocess.run(
        [*prefix[:-3], "-c", "import sys; print(sys.flags.safe_path)"],
        env=_without_safe_path(os.environ),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.stdout.strip() == "True", "the pip command puts the working directory on its import path"


def test_bug_970_an_update_step_runs_in_the_home_directory(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    code, output = asyncio.run(update_check._run_step([sys.executable, "-c", "import os; print(os.getcwd())"]))
    assert code == 0, output
    assert os.path.realpath(output.strip()) == home, f"the step ran in {output.strip()}, not the home directory"


def test_bug_970_without_a_home_directory_a_step_runs_in_the_root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "missing"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "missing"))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    code, output = asyncio.run(update_check._run_step([sys.executable, "-c", "import os; print(os.getcwd())"]))
    assert code == 0, output
    assert output.strip() == os.path.abspath(os.sep)


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "-C", "/srv/cpersona", "symbolic-ref", "-q", "HEAD"],
        ["git", "-C", "/srv/cpersona", "pull"],
        ["/usr/local/bin/uv", "pip", "install", "--python", sys.executable, "--upgrade", "cpersona==9.9.9"],
    ],
    ids=["git-probe", "git-pull", "uv"],
)
def test_bug_970_a_step_that_is_not_python_runs_in_the_home_directory_too(tmp_path, monkeypatch, argv):
    # uv reads its configuration starting from the directory it runs in, and git
    # its repository settings, so the fixed directory is not only for pip.
    home = _home(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    seen = []

    class _Done:
        returncode = 0

        class stdout:
            @staticmethod
            async def read(size):
                return b""

        async def wait(self):
            return 0

    async def spawn(*args, **kwargs):
        seen.append(kwargs)
        return _Done()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    # Whether git is installed here does not decide this (bug-1028: a bare name
    # is run by the path PATH gives it).
    monkeypatch.setattr(update_check, "_find_executable", lambda name: f"/usr/bin/{name}")
    assert asyncio.run(update_check._run_step(argv)) == (0, "")
    cwd = seen[0].get("cwd")
    assert cwd is not None and os.path.realpath(cwd) == home, f"the {argv[0]} step ran in {cwd or os.getcwd()}"
    assert seen[0]["env"].get("PYTHONSAFEPATH") == "1"


def test_bug_970_an_update_step_sets_python_safe_path(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    code, output = asyncio.run(update_check._run_step([sys.executable, "-c", "import sys; print(sys.flags.safe_path)"]))
    assert code == 0, output
    assert output.strip() == "True", "an update step's environment leaves the working directory on its import path"


# --- bug-1004: the service record ----------------------------------------------------


@pytest.fixture
def services(tmp_path, monkeypatch):
    directory = tmp_path / "svc"
    directory.mkdir()
    monkeypatch.setenv("CPERSONA_SERVICE_DIR", str(directory))
    return directory


def _record(key="k"):
    return {"key": key, "port": 1, "pid": 1, "token": "the-token-1004", "salt": "s"}


def test_bug_1004_a_file_placed_at_a_temp_name_does_not_receive_the_token(services):
    path = service._info_path("k")
    # The name the record was written through before: the record's own, the
    # writer's process id after it.
    placed = f"{path}.tmp.{os.getpid()}"
    with open(placed, "w") as fh:
        fh.write("placed")
    os.chmod(placed, 0o644)
    placed_inode = os.stat(placed).st_ino
    service._write_info("k", _record())
    assert os.path.exists(placed), "the record was written into a file placed beforehand and installed as the record"
    with open(placed) as fh:
        assert fh.read() == "placed", "a file placed beforehand received the record"
    assert os.stat(path).st_ino != placed_inode
    assert json.loads(fileperms.read_private(path))["token"] == "the-token-1004"


def test_bug_1004_the_record_temp_file_is_created_exclusively(services, monkeypatch):
    real_open = os.open
    creates = []

    def spy(path, flags, *args, **kwargs):
        if os.fspath(path).startswith(str(services)) and flags & os.O_CREAT:
            creates.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    service._write_info("k", _record())
    assert creates, "the record was not written"
    assert all(flags & os.O_EXCL for flags in creates), "the record's temp file opens a file that already exists"
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    assert all(flags & nofollow == nofollow for flags in creates)
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(service._info_path("k")).st_mode) == 0o600


def test_bug_1004_a_failed_record_write_leaves_no_temp_file(services):
    with pytest.raises(TypeError):
        service._write_info("k", {"key": "k", "port": 1, "token": object()})
    assert os.listdir(services) == []


def test_bug_1004_a_failed_rename_leaves_no_temp_file(services, monkeypatch):
    # The temp file already holds the token when the rename fails.
    def refuse(src, dst):
        raise OSError("rename refused")

    monkeypatch.setattr(service.os, "replace", refuse)
    with pytest.raises(OSError, match="rename refused"):
        service._write_info("k", _record())
    assert os.listdir(services) == [], "a record whose rename failed left its token in a temp file"
